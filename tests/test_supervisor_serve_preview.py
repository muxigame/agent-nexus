"""Real Windows serve CLI, exclusive owner worker, no production state."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import psutil
import pytest

from agent_nexus.supervisor_root import RootOwnerUnavailable, exclusive_root

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows preview")


def test_formal_preview_falls_closed_after_owner_death():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as folder:
        root = Path(folder).resolve()
        cfg = {x: {"enabled": False} for x in ("terminal", "desktop", "files", "agents")}
        cfg.update(manager={"port": port}, builtins=False, relay={"mode": "off"})
        (root / "agent-nexus.json").write_text(json.dumps(cfg))
        command = [sys.executable, "-B", "-m", "agent_nexus.cli", "--root", str(root), "serve",
                   "--no-autostart", "--preview-supervisor-process"]
        invalid = subprocess.run(command + ["--open"], capture_output=True, timeout=15)
        assert invalid.returncode != 0
        assert not (root / ".anx" / "run" / "anx-manager.state").exists()
        with (root / "preview.log").open("wb") as output:
            manager = subprocess.Popen(command, stdout=output, stderr=output)
            real_manager = None
            owner = None
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=1) as browser:
                    deadline = time.monotonic() + 15
                    while manager.poll() is None and time.monotonic() < deadline:
                        try:
                            if browser.get("/api/services").status_code == 200:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(.08)
                    else:
                        pytest.fail("preview did not serve from a READY owner: " +
                            (root / "preview.log").read_text(errors="replace")[-1800:])
                    record = root / ".anx" / "run" / "anx-manager.state"
                    manager_pid = json.loads(record.read_text())["pid"]
                    launcher = psutil.Process(manager.pid)
                    real_manager = psutil.Process(manager_pid)
                    assert real_manager == launcher or real_manager.parent() == launcher
                    children = real_manager.children(recursive=True)
                    workers = [proc for proc in children if "__qa-supervisor-owner" in proc.cmdline()
                               and os.path.samefile(proc.exe(), sys._base_executable)]
                    assert len(workers) == 1, "expected one real worker executable, excluding venv shim"
                    owner = workers[0]
                    assert owner != real_manager
                    with pytest.raises(RootOwnerUnavailable):
                        with exclusive_root(root):
                            pytest.fail("second writer took lease")
                    assert browser.get("/api/accounts").status_code == 503
                    assert browser.get("/api/peer-network").status_code == 503
                    assert browser.get("/api/ping").status_code == 200

                    owner.kill()  # only the owned fixture worker, no service processes
                    owner.wait(5)
                    assert browser.get("/api/services").status_code == 503
                    assert browser.post("/api/services/fixture/start", headers={"X-ANX":"1"}).status_code == 503
                    assert browser.get("/api/ping").status_code == 200
                    with pytest.raises(RootOwnerUnavailable):
                        with exclusive_root(root):
                            pytest.fail("live preview allowed offline takeover after worker loss")

                assert manager.wait(timeout=37) == 0
                assert json.loads(record.read_text())["state"] == "exited"
                with exclusive_root(root):
                    pass
            finally:
                # A Windows launcher can outlive or precede the real PID.
                # Reap the owned tree, not just Popen's redirector.
                candidates = [proc for proc in (real_manager, owner) if proc is not None]
                if manager.poll() is None:
                    launcher = psutil.Process(manager.pid)
                    candidates.extend(launcher.children(recursive=True))
                    candidates.append(launcher)
                for proc in reversed(list(dict.fromkeys(candidates))):
                    try:
                        if proc.is_running():
                            proc.kill()
                    except psutil.NoSuchProcess:
                        pass
                _, alive = psutil.wait_procs(candidates, timeout=5)
                assert not alive
                manager.wait(timeout=5)
    assert not root.exists()


def test_preview_tray_excludes_global_actions_and_no_window(monkeypatch):
    pytest.importorskip("pystray")
    from agent_nexus import tray as tray_module

    def forbidden():
        pytest.fail("preview must not ask about installed-app autostart")

    monkeypatch.setattr(tray_module, "autostart_enabled", forbidden)
    tray = object.__new__(tray_module.Tray)
    tray._owner_preview = True
    tray._owner_unavailable = True
    tray.services = []
    tray.request_exit = lambda: None
    items = tray._items()
    assert len(items) == 5
    assert "预览" in items[0].text and not items[0].enabled
    assert "不可用" in items[2].text and not items[2].enabled
    assert all(not entry.default for entry in items)


def test_owner_watch_rejects_wrong_epoch_and_tracks_real_worker():
    from agent_nexus.supervisor_pipe import WorkerUnavailable
    from agent_nexus.supervisor_trial import _OwnerWatch

    command = [sys.executable, "-B", "-c",
               "import json,psutil,sys; p=psutil.Process(); "
               "print(json.dumps(dict(pid=p.pid,born=p.create_time())),flush=True); sys.stdin.read()"]
    with subprocess.Popen(command, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        watch = None
        real = None
        try:
            epoch = json.loads(proc.stdout.readline())
            real = psutil.Process(epoch["pid"])
            with pytest.raises(WorkerUnavailable):
                _OwnerWatch(proc.pid, {**epoch, "born": epoch["born"] + 1})
            watch = _OwnerWatch(proc.pid, epoch)
            assert watch.live()
            if sys.prefix != sys.base_prefix:
                assert real.pid != proc.pid and real.ppid() == proc.pid
            real.kill()
            real.wait(timeout=5)
            assert not watch.live()
        finally:
            if watch is not None:
                watch.close()
            proc.stdin.close()
            if real is not None and real.is_running():
                real.kill()
                real.wait(timeout=5)
            if proc.poll() is None:
                proc.wait(timeout=5)
