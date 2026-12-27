from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_nexus import cli
from agent_nexus.registry import load_manager_config
from agent_nexus.supervisor_root import RootOwnerUnavailable, exclusive_root


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows root lease")


@pytest.fixture
def held(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "agent-nexus.json").write_text(
        json.dumps({"manager":{"host":"127.0.0.1","port":49152},"scan":[],"builtins":False}), encoding="utf-8")
    code = """
import sys
from pathlib import Path
from agent_nexus.supervisor_owner import owner_lease
with owner_lease(Path(sys.argv[1])):
    print('held',flush=True)
    sys.stdin.buffer.read(1)
"""
    with subprocess.Popen([sys.executable, "-B", "-c", code, str(root)],stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE) as p:
        try:
            # communicate is bounded on cleanup; assertion does not manipulate any other process.
            import threading
            ready = []
            thread = threading.Thread(target=lambda: ready.append(p.stdout.readline()),daemon=True)
            thread.start()
            thread.join(5)
            assert ready == [b"held\r\n"] or ready == [b"held\n"]
            yield load_manager_config(root)
        finally:
            if p.poll() is None:
                p.stdin.close()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.terminate()
                    p.wait(timeout=5)
            assert p.returncode == 0
    # Same byte becomes immediately available after the exact owning child exits.
    with exclusive_root(root):
        assert (root / ".anx" / "supervisor-owner.lock").is_file()


@pytest.mark.parametrize(("action","args"), [
    ("cmd_serve", {}),
    ("cmd_status", {"json":True}),
    ("cmd_lifecycle", {"cmd":"start","service":"fixture"}),
    ("cmd_port", {"service":"fixture","port":49153}),
    ("cmd_shutdown", {}),
    ("cmd_plugin", {"plugin_cmd":"enable","name":"fixture"}),
    ("cmd_plugin", {"plugin_cmd":"uninstall","name":"fixture","purge":False}),
])
def test_manager_and_offline_cli_do_not_treat_missed_ping_as_ownership(held,monkeypatch,action,args):
    from agent_nexus.plugins import installer
    monkeypatch.setattr(cli.Api,"alive",lambda _:False)
    def never(*a,**kw):
        pytest.fail("mutation attempted before root ownership")
    monkeypatch.setattr(cli,"_serve_owned",never)
    monkeypatch.setattr(cli,"Supervisor",never)
    monkeypatch.setattr(cli,"discover",never)
    monkeypatch.setattr(installer,"update_entry",never)
    monkeypatch.setattr(installer,"Installer",never)
    with pytest.raises(RootOwnerUnavailable):
        getattr(cli,action)(SimpleNamespace(**args),held)


def test_formal_serve_holds_lease_from_admission_through_owned_body(tmp_path,monkeypatch):
    cfg=load_manager_config(tmp_path)
    monkeypatch.setattr(cli.Api,"alive",lambda _:False)
    def entered(*_):
        with pytest.raises(RootOwnerUnavailable):
            with exclusive_root(cfg.root):
                pass
        raise ValueError("synthetic initialization failure")
    monkeypatch.setattr(cli,"_serve_owned",entered)
    with pytest.raises(ValueError,match="synthetic initialization"):
        cli.cmd_serve(SimpleNamespace(),cfg)
    with exclusive_root(cfg.root):
        pass


def test_existing_manager_gets_request_rather_than_trying_offline(held,monkeypatch):
    monkeypatch.setattr(cli.Api,"alive",lambda _:True)
    seen=[]
    def call(self,method,path,**kw):
        seen.append((method,path))
        return 200,{"message":"accepted"}
    monkeypatch.setattr(cli.Api,"call",call)
    assert cli.cmd_lifecycle(SimpleNamespace(cmd="restart",service="fixture"),held)==0
    assert seen==[("POST","/api/services/fixture/restart")]


def test_legacy_live_record_blocks_without_touching_process_or_record(tmp_path):
    import psutil
    root=tmp_path / "legacy"
    state=root / ".anx" / "run"
    state.mkdir(parents=True)
    record=state / "anx-manager.state"
    with subprocess.Popen([sys.executable,"-B","-c","import sys; sys.stdin.buffer.read(1)"],
                          stdin=subprocess.PIPE) as child:
        try:
            before=json.dumps({"pid":child.pid,"create_time":psutil.Process(child.pid).create_time()})
            record.write_text(before,encoding="utf-8")
            with pytest.raises(RootOwnerUnavailable,match="previous Manager"):
                with exclusive_root(root):
                    pytest.fail("legacy owner was ignored")
            assert child.poll() is None
            assert record.read_text(encoding="utf-8")==before
        finally:
            child.stdin.close()
            child.wait(timeout=5)
    with exclusive_root(root):
        pass


def test_legacy_record_from_prior_boot_or_access_denied_or_corrupt_does_not_brick_startup(tmp_path, monkeypatch):
    import psutil
    from agent_nexus import supervisor_root as sr

    root = tmp_path / "stale"
    run_dir = root / ".anx" / "run"
    run_dir.mkdir(parents=True)
    record = run_dir / "anx-manager.state"

    # 1. Truncated/corrupt legacy state file after crash
    record.write_text("{", encoding="utf-8")
    with exclusive_root(root):
        pass

    # 2. PID recorded before current OS boot (even if PID 4 System exists and denies access)
    record.write_text(json.dumps({"pid": 4, "create_time": psutil.boot_time() - 3600}), encoding="utf-8")
    with exclusive_root(root):
        pass

    # 3. Same-boot PID recycled by a protected process (psutil.AccessDenied)
    record.write_text(json.dumps({"pid": 999998, "create_time": psutil.boot_time() + 10}), encoding="utf-8")

    class DeniedProc:
        def __init__(self, _pid):
            pass

        def create_time(self):
            raise psutil.AccessDenied(999998)

    monkeypatch.setattr(psutil, "Process", DeniedProc)
    monkeypatch.setattr(sr, "_win_process_create_time", lambda _pid: None)
    with exclusive_root(root):
        pass


def test_standalone_agent_without_api_does_not_compete_for_supervision(held,monkeypatch):
    from agent_nexus import agent, supervisor
    monkeypatch.setattr(cli.Api,"alive",lambda _:False)
    monkeypatch.setattr(agent,"connection_settings",lambda *_:None)
    def never(*a,**kw):
        pytest.fail("offline agent should not construct a second Supervisor")
    monkeypatch.setattr(supervisor,"Supervisor",never)
    monkeypatch.setattr(agent,"run_agent",never)
    assert agent.main(["--root",str(held.root),"--no-autostart"])==2
