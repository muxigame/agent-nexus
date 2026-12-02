"""The P2P tunnel agent's stable path and firewall rule on Windows (agent_nexus/p2p_firewall.py, docs/design.md 9.10)."""
import os
import sys

import pytest
from starlette.testclient import TestClient

from agent_nexus import p2p_firewall as fw


@pytest.fixture(autouse=True)
def no_override(monkeypatch):
    monkeypatch.delenv("ANX_MUXI_P2P", raising=False)
    monkeypatch.delenv("ANX_SYSTEM_SERVICE", raising=False)


def runtime(root, tag, agent=b"agent v1", quic=b"quic"):
    tools = root / "runtime" / tag / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / fw.EXE).write_bytes(agent)
    if quic is not None:
        (tools / "msquic.dll").write_bytes(quic)
    (tools / "uv.exe").write_bytes(b"not the agent's")
    return tools / fw.EXE


def test_other_systems_start_the_runtimes_agent(tmp_path):
    exe = str(runtime(tmp_path, "0.8.41-a"))
    for platform in ("linux", "darwin"):
        assert fw.launch_path(exe, tmp_path, platform=platform) == exe
    assert not (tmp_path / "tools").exists()
    assert fw.launch_path(None, tmp_path, platform="win32") is None
    assert fw.launch_path(exe, None, platform="win32") == exe


def test_windows_runs_the_agent_from_one_path_across_updates(tmp_path):
    first = runtime(tmp_path, "0.8.41-a")
    path = fw.launch_path(str(first), tmp_path, platform="win32", system=False)
    stable = tmp_path / "tools" / "p2p" / fw.EXE
    assert path == str(stable) and stable.read_bytes() == b"agent v1"
    assert (stable.parent / "msquic.dll").read_bytes() == b"quic"
    assert sorted(p.name for p in stable.parent.iterdir()) == ["msquic.dll", fw.EXE], "only the agent and its library"
    # the next update: another runtime folder, the same program path (Windows Firewall keys on it)
    second = runtime(tmp_path, "0.8.42-b", agent=b"agent v2")
    assert fw.launch_path(str(second), tmp_path, platform="win32", system=False) == str(stable)
    assert stable.read_bytes() == b"agent v2"
    assert sorted(p.name for p in stable.parent.iterdir()) == ["msquic.dll", fw.EXE], "no .new / .old left"


def test_unchanged_content_is_not_copied_again(tmp_path, monkeypatch):
    exe = runtime(tmp_path, "0.8.41-a")
    target, copied = fw.sync(exe, fw.stable_dir(tmp_path))
    assert copied == [fw.EXE, "msquic.dll"]
    assert fw.sync(exe, fw.stable_dir(tmp_path))[1] == []
    # the same bytes extracted again (a newer mtime): still the same file, not replaced
    os.utime(exe, (1, 1))
    assert fw.same_file(exe, target)
    assert fw.sync(exe, fw.stable_dir(tmp_path))[1] == []
    exe.write_bytes(b"agent v1+")  # another size
    assert not fw.same_file(exe, target)
    assert fw.sync(exe, fw.stable_dir(tmp_path))[1] == [fw.EXE]


def test_a_running_agent_is_renamed_aside_then_replaced(tmp_path, monkeypatch):
    exe = runtime(tmp_path, "0.8.41-a")
    folder = fw.stable_dir(tmp_path)
    fw.sync(exe, folder)
    exe.write_bytes(b"agent v2")
    real = os.replace
    held = {"first": True}

    def windows_replace(src, dst):  # Windows: a running .exe cannot be replaced, only renamed
        if str(dst).endswith(fw.EXE) and str(src).endswith(".new") and held["first"]:
            held["first"] = False
            raise PermissionError("in use")
        return real(src, dst)

    monkeypatch.setattr(fw.os, "replace", windows_replace)
    assert fw.sync(exe, folder)[1] == [fw.EXE]
    assert (folder / fw.EXE).read_bytes() == b"agent v2"
    assert (folder / (fw.EXE + ".old")).read_bytes() == b"agent v1", "the running one keeps running from its new name"
    monkeypatch.setattr(fw.os, "replace", real)
    fw.sync(exe, folder)
    assert not (folder / (fw.EXE + ".old")).exists(), "swept once free"


def test_an_old_copy_still_in_use_goes_aside_under_another_name(tmp_path, monkeypatch):
    exe = runtime(tmp_path, "0.8.41-a")
    folder = fw.stable_dir(tmp_path)
    fw.sync(exe, folder)
    exe.write_bytes(b"agent v3")
    (folder / (fw.EXE + ".old")).mkdir()  # cannot be deleted: still "in use"
    (folder / (fw.EXE + ".old") / "held").write_bytes(b"agent v1")
    real = os.replace
    held = {"first": True}

    def windows_replace(src, dst):
        if str(dst).endswith(fw.EXE) and str(src).endswith(".new") and held["first"]:
            held["first"] = False
            raise PermissionError("in use")
        return real(src, dst)

    monkeypatch.setattr(fw.os, "replace", windows_replace)
    monkeypatch.setattr(fw, "_sweep", lambda folder: None)
    assert fw.sync(exe, folder)[1] == [fw.EXE]
    assert (folder / fw.EXE).read_bytes() == b"agent v3", "still the stable path, not the runtime's"
    assert (folder / f"{fw.EXE}.{os.getpid()}.old").is_file()


def test_a_failed_copy_still_starts_the_agent(tmp_path, monkeypatch):
    exe = str(runtime(tmp_path, "0.8.41-a"))

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(fw, "sync", broken)
    assert fw.launch_path(exe, tmp_path, platform="win32", system=False) == exe


def test_the_service_uses_the_folder_only_once_setup_vouched_for_it(tmp_path):
    exe = str(runtime(tmp_path, "0.8.41-a"))
    assert fw.launch_path(exe, tmp_path, platform="win32", system=True, trusted=lambda: False) == exe
    assert not fw.stable_dir(tmp_path).exists(), "nothing created where a standard user might have planted files"
    assert fw.launch_path(exe, tmp_path, platform="win32", system=True, trusted=lambda: True) == str(fw.stable_dir(tmp_path) / fw.EXE)


def test_an_explicit_agent_is_started_as_given(tmp_path, monkeypatch):
    exe = str(runtime(tmp_path, "0.8.41-a"))
    monkeypatch.setenv("ANX_MUXI_P2P", exe)
    assert fw.launch_path(exe, tmp_path, platform="win32", system=False) == exe
    monkeypatch.delenv("ANX_MUXI_P2P")
    stable = fw.launch_path(exe, tmp_path, platform="win32", system=False)
    assert fw.launch_path(stable, tmp_path, platform="win32", system=False) == stable, "already the stable copy"


def test_rule_status_script_and_its_answer():
    script = fw.status_script(r"C:\Users\user\O'Neil\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe")
    assert r"$p='C:\Users\user\O''Neil\AppData\Local\AgentNexus\tools\p2p\muxi-p2p-agent.exe'" in script
    assert "$n='Agent Nexus P2P'" in script and "HNetCfg.FwPolicy2" in script
    assert "$_.Direction -eq 1" in script and "OrdinalIgnoreCase" in script and "UTF8" in script
    assert fw.parse_status("") == (False, [])
    assert fw.parse_status("allow\r\n") == (True, [])
    assert fw.parse_status("block\tmuxi-p2p-agent\nblock\tmuxi-p2p-agent\nallow\n") == (True, ["muxi-p2p-agent"])


def test_the_elevated_command_names_this_root():
    assert fw.verb_args(r"C:\Users\user\AppData\Local\AgentNexus", True) == r'--allow-firewall --root "C:\Users\user\AppData\Local\AgentNexus"'
    assert fw.verb_args("D:/Data/AgentNexus/", False) == '--remove-firewall --root "D:/Data/AgentNexus/"'
    # backslashes before the closing quote are doubled (CommandLineToArgvW): a drive root stays a drive root
    assert fw.verb_args("C:\\", True) == '--allow-firewall --root "C:\\\\"'
    assert fw.verb_args("D:\\Data\\", True) == '--allow-firewall --root "D:\\Data\\\\"'


def test_powershell_literals_double_the_unicode_quotes_too():
    assert fw.ps_literal("O'Neil") == "'O''Neil'"
    assert fw.ps_literal("a\u2019b\u2018c\u201ad\u201be") == "'a\u2019\u2019b\u2018\u2018c\u201a\u201ad\u201b\u201be'"
    script = fw.status_script("C:\\Users\\user\\李\u2019s\\x.exe")
    assert "$p='C:\\Users\\user\\李\u2019\u2019s\\x.exe';" in script


def test_an_elevation_still_running_is_pending_not_failed(monkeypatch):
    from agent_nexus import desktop
    monkeypatch.setattr(fw.sys, "platform", "win32")
    monkeypatch.setattr(desktop, "desktop_app", lambda: "agent-nexus.exe")
    monkeypatch.setattr(fw, "run_elevated", lambda *args: fw.PENDING)
    answer = fw.request("C:/Users/user/AppData/Local/AgentNexus", True)
    assert answer["code"] == "pending" and not answer["ok"] and "259" not in answer["error"]
    monkeypatch.setattr(fw, "run_elevated", lambda *args: 1)
    assert fw.request("C:/Users/user/AppData/Local/AgentNexus", True)["code"] == "failed"


@pytest.mark.skipif(sys.platform == "win32", reason="the non-Windows answer")
def test_api_elsewhere_says_unsupported_and_never_elevates(tmp_path, monkeypatch):
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app

    asked = []
    monkeypatch.setattr(fw, "run_elevated", lambda *args: asked.append(args))
    client = TestClient(build_app(Supervisor(tmp_path)), base_url="http://127.0.0.1:8399")
    assert client.get("/api/p2p/firewall").json() == {"supported": False}
    assert client.post("/api/p2p/firewall", json={"action": "allow"}).status_code == 403, "a page elsewhere cannot ask"
    headers = {"X-ANX": "1"}
    assert client.post("/api/p2p/firewall", json={"action": "bogus"}, headers=headers).status_code == 400
    answer = client.post("/api/p2p/firewall", json={"action": "allow"}, headers=headers)
    assert answer.status_code == 409 and answer.json()["code"] == "unsupported"
    assert asked == []


def test_the_service_never_asks_for_uac(monkeypatch):
    monkeypatch.setattr(fw.sys, "platform", "win32")
    monkeypatch.setenv("ANX_SYSTEM_SERVICE", "1")
    monkeypatch.setattr(fw, "run_elevated", lambda *args: pytest.fail("no UAC from the service"))
    assert fw.request("C:/ProgramData/AgentNexus", True)["code"] == "system"
