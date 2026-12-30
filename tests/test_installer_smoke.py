"""scripts/installer_smoke.py's checks, against a stand-in core (CI's installer-smoke job runs the real app)."""
from __future__ import annotations

import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "installer_smoke", Path(__file__).resolve().parents[1] / "scripts" / "installer_smoke.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)

FAKE_CORE = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path
    root = Path(sys.argv[2])
    stop = root / "stop"
    if sys.argv[3] == "shutdown":
        stop.write_text("1")
        sys.exit(0)
    port = json.loads((root / "agent-nexus.json").read_text())["manager"]["port"]
    class Ping(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({{"frozen": {frozen}, "root": str(root), "pid": os.getpid()}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", port), Ping)
    server.timeout = 0.2
    while not stop.exists():
        server.handle_request()
''')


def fake_core(tmp_path, frozen=True):
    core = tmp_path / "core" / "anx"
    core.parent.mkdir(parents=True)
    core.write_text(FAKE_CORE.format(python=sys.executable, frozen="True" if frozen else "False"))
    core.chmod(0o755)
    return core


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in core is a script with a shebang")
def test_serve_waits_for_a_frozen_ping_for_this_root_and_shuts_down(tmp_path):
    core = fake_core(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    (root / "agent-nexus.json").write_text('{"cloud": {"enabled": false}}')
    checked = []
    ping = smoke.serve(core, root, timeout=30, check=lambda port: checked.append(port))
    assert ping["frozen"] is True and len(checked) == 1 and checked[0] > 0
    assert (root / "stop").exists()  # shutdown ran


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in core is a script with a shebang")
def test_a_source_core_fails_the_smoke(tmp_path):
    core = fake_core(tmp_path, frozen=False)
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(smoke.SmokeError, match="frozen core"):
        smoke.serve(core, root, timeout=3)


def test_a_python_environment_anywhere_fails_and_uv_dirs_for_plugins_may_be_skipped(tmp_path):
    smoke.no_environment(tmp_path)
    for path in ("runtime/0.9.0-x/.venv/bin", "tools/python", "runtime/0.9.0-x/pyvenv.cfg"):
        target = tmp_path / "case" / path
        target.mkdir(parents=True)
        with pytest.raises(smoke.SmokeError):
            smoke.no_environment(tmp_path / "case")
        import shutil
        shutil.rmtree(tmp_path / "case")
    (tmp_path / "late" / ".anx" / "uv-cache").mkdir(parents=True)
    smoke.no_environment(tmp_path / "late", skip=(".anx", "plugins"))
    with pytest.raises(smoke.SmokeError):
        smoke.no_environment(tmp_path / "late")


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in core is a script with a shebang")
def test_serve_through_the_ubuntu_launcher_passes_the_root_in_anx_root(tmp_path):
    core = fake_core(tmp_path)
    launcher = tmp_path / "agent-nexus"
    launcher.write_text(f'#!/bin/sh\nexec "{core}" --root "$ANX_ROOT" serve\n')
    launcher.chmod(0o755)
    root = tmp_path / "root"
    root.mkdir()
    ping = smoke.serve(core, root, timeout=30, command=[str(launcher), "--serve"])
    assert ping["frozen"] is True and Path(ping["root"]) == root


@pytest.mark.skipif(sys.platform == "win32", reason="modes and links")
def test_the_program_snapshot_sees_any_write(tmp_path):
    program = tmp_path / "program"
    (program / "core").mkdir(parents=True)
    (program / "core/anx").write_bytes(b"\x7fELF")
    (program / "core/lib.so").symlink_to("anx")
    before = smoke.snapshot(program)
    assert smoke.snapshot(program) == before
    (program / "builtins/device/logs").mkdir(parents=True)
    assert smoke.snapshot(program) != before
    (program / "builtins").rename(tmp_path / "gone")
    assert smoke.snapshot(program) == before
    (program / "core/anx").chmod(0o700)
    assert smoke.snapshot(program) != before


def test_ubuntu_refuses_a_package_without_the_frozen_core(tmp_path):
    with pytest.raises(smoke.SmokeError, match="no frozen Linux core"):
        smoke.ubuntu(tmp_path, timeout=1)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in core is a script with a shebang")
def test_the_app_must_start_the_expected_core(tmp_path):
    """start_app: the app's bootstrap starts the core; the ping's process must be that core, and both end after."""
    core = fake_core(tmp_path)
    app = tmp_path / "app"
    app.write_text(f'#!/bin/sh\n"{core}" --root "$ANX_ROOT" serve &\nwait\n')
    app.chmod(0o755)
    root = tmp_path / "root"
    root.mkdir()
    smoke.set_port(root, smoke.free_port())
    ping = smoke.start_app([str(app)], root, core, timeout=30)
    assert ping["frozen"] is True and (root / "stop").exists()
    other = tmp_path / "other" / "anx"
    with pytest.raises(smoke.SmokeError, match="is not"):
        (root / "stop").unlink()
        smoke.start_app([str(app)], root, other, timeout=30)


def test_windows_only_installs_the_service_on_a_throwaway_machine(tmp_path, monkeypatch):
    monkeypatch.delenv("ANX_EPHEMERAL_INSTALLER_SMOKE", raising=False)
    monkeypatch.setattr(smoke.subprocess, "run", lambda *a, **k: pytest.fail("ran something"))
    with pytest.raises(smoke.SmokeError, match="throwaway"):
        smoke.windows(tmp_path / "setup.exe", timeout=1)
