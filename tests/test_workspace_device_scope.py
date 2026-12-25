"""Authenticated reverse-envelope and workspace authority fixtures on the local filesystem."""
from pathlib import Path
import os
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP

from agent_nexus import accounts
from agent_nexus.agent import LocalGateway
from agent_nexus.storage_policy import Storage, StorageError
from agent_nexus.workspace_storage import Authority


@pytest.fixture
def work(tmp_path):
    paths = [tmp_path / name for name in ("manager", "recommended", "recommended/chosen", "outside", "cache")]
    for p in paths:
        p.mkdir()
    root, recommended, chosen, outside, cache = (p.resolve() for p in paths)
    (outside / "example.txt").write_text("outside readable", encoding="utf-8")
    (chosen / "example.txt").write_text("chosen content", encoding="utf-8")
    Storage(root).save({"work_directory": str(recommended), "cache_directory": str(cache)})
    return root, recommended, chosen, outside, cache


@pytest.mark.asyncio
async def test_external_reverse_read_then_bound_write_and_scope_rollover(work, monkeypatch):
    root, recommended, chosen, outside, cache = work
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    epoch = ["gateway-generation-one"]
    auth = Authority(Storage(root), lambda: epoch[0], device_id="test-device")
    plugin = FastMCP("real test device MCP")
    unity = FastMCP("independent test Unity")
    writes_reaching_plugin = []
    independent_calls = []
    acl = [None]

    @plugin.tool
    def file_stat(path: str) -> dict:
        p = Path(path).resolve()
        if acl[0] is not None and not p.is_relative_to(acl[0]):
            return {"status": "error", "error": "fixture plugin refuses this path"}
        return {"path": str(p), "status": "ok", "exists": p.exists(), "type": "dir" if p.is_dir() else "file"}

    @plugin.tool
    def file_read(path: str) -> dict:
        return {"status": "ok", "content": Path(path).read_text(encoding="utf-8")}

    @plugin.tool
    def file_write(path: str, content: str, mode: str = "overwrite") -> dict:
        # A leased native write must use the pinned worker, never the old
        # unconstrained device implementation.
        writes_reaching_plugin.append((path, content, mode))
        raise AssertionError("legacy pathname write called")

    @plugin.tool
    def exec_command(cmd: str, workdir: str | None = None) -> dict:
        return {"cmd": cmd, "workdir": workdir, "session_id": 111, "job": "trusted-fixture-job"}

    @plugin.tool
    def exec_wait(session_id: int, job: str | None = None) -> dict:
        assert session_id == 111 and job == "trusted-fixture-job"
        return {"exit_code": 0}

    @plugin.tool
    def exec_list(session_jobs: dict[str, str] | None = None) -> dict:
        return {"sessions": sorted(session_jobs or {})}

    @plugin.tool
    def exec_kill(session_id: int, job: str | None = None) -> dict:
        assert session_id == 111 and job == "trusted-fixture-job"
        return {"exit_code": 1}

    @plugin.tool
    def write_stdin(session_id: int, chars: str, job: str | None = None) -> dict:
        assert session_id == 111 and job == "trusted-fixture-job"
        return {"chars": chars}

    @plugin.tool
    def edit_file(path: str, old_string: str, new_string: str) -> dict:
        raise AssertionError("legacy text edit called")

    @unity.tool
    def exec_command(command: str, opts: dict) -> dict:
        independent_calls.append((command, opts))
        return {"ok": True}

    gw = LocalGateway(root, {"workspaces": {"default": {"path": str(recommended), "mcp": "device"}}},
                      transports={"device": plugin, "unity": unity})
    gw.workspace_authority = auth
    gw.storage_device_names = {"device"}
    gw.targets = {"device": plugin, "unity": unity}
    gw.catalog["workspaces"] = gw.configured_workspaces()

    async def call(tool, args, scope="scope-000001", token=None, mcp="device", generation=None):
        envelope = {"mcp": mcp, "tool": tool, "scope": scope, "arguments": args}
        if token is not None:
            envelope["storage_lease"] = token
        return await gw.dispatch_from_connection("tool_call", envelope, generation or epoch[0])

    try:
        # No use_workspace: real plugin and real text from another folder.
        assert (await call("file_read", {"path": str(outside / "example.txt")}))["structuredContent"]["content"] == "outside readable"
        old = str(outside / "example.txt")
        edited = await call("edit_file", {"path": old, "old_string": "outside", "new_string": "still outside"})
        assert not edited["isError"] and (outside / "example.txt").read_text() == "still outside readable"
        missing = outside / "missing.txt"
        assert (await call("edit_file", {"path": str(missing), "old_string": "x", "new_string": "y"}))["isError"]
        assert not missing.exists()
        assert (await call("edit_file", {"path": old, "old_string": "still outside readable", "new_string": ""}))["isError"]
        assert (await call("edit_file", {"path": old, "old_string": "still outside", "new_string": "blocked"},
                           generation="invalid-generation"))["isError"]
        assert (await call("file_write", {"path": str(missing), "content": "no"}))["isError"]
        forged = await call("file_write", {"path": str(chosen / "example.txt"), "content": "forged",
                                          "workdir": str(chosen), "permission": "full", "scope": "scope-000001",
                                          "storage_lease": "user-fabricated"})
        assert forged["isError"] and "use_workspace" in forged["content"][0]["text"]
        assert (await call("exec_command", {"cmd": "mkdir blocked"}))["isError"]
        launched = (await call("exec_command", {"cmd": "pwd"}))["structuredContent"]
        assert launched["session_id"] == 111
        assert (await call("exec_list", {}))["structuredContent"]["sessions"] == ["111"]
        assert (await call("exec_list", {}, scope="scope-000002"))["structuredContent"]["sessions"] == []
        assert (await call("exec_wait", {"session_id": 111}, scope="scope-000002"))["isError"]
        assert (await call("exec_wait", {"session_id": 111, "job": "client-fake"}))["structuredContent"]["exit_code"] == 0
        assert (await call("write_stdin", {"session_id": 111, "chars": "hello"}))["structuredContent"]["chars"] == "hello"
        independent = {"path": "read/write policy is independent", "mode": "original", "scope": "original"}
        out = await call("exec_command", {"command": "ordinary Unity request", "opts": independent}, mcp="unity")
        assert out["structuredContent"]["ok"] and independent_calls == [("ordinary Unity request", independent)]

        # Existing configured selection limit allows its own descendants.
        grant = await gw.dispatch_from_connection("workspace_write_open",
                  {"workdir": str(chosen), "scope": "scope-000001"}, epoch[0])
        assert grant["workdir"] == str(chosen)
        assert Path(grant["cache_dir"]).is_relative_to(cache)
        token = grant["lease_id"]
        assert (await call("exec_command", {"cmd": "mkdir example"}))["isError"]
        assert (await call("exec_command", {"cmd": "mkdir example"}, token=token))["structuredContent"]["workdir"] == str(chosen)
        assert (await call("exec_command", {"cmd": "pwd", "workdir": str(outside)}, token=token))["structuredContent"]["workdir"] == str(outside)
        assert (await call("edit_file", {"path": old, "old_string": "still", "new_string": "blocked"}))["isError"]
        assert (await call("edit_file", {"path": old, "old_string": "still", "new_string": "blocked"}, token=token))["isError"]
        assert (await call("file_write", {"path": "nested/new.txt", "content": "allowed"}, token=token))["structuredContent"]["size"] == 7
        assert (chosen / "nested" / "new.txt").read_text() == "allowed"
        own = Path(grant["cache_dir"]) / "owned.txt"
        assert not (await call("file_write", {"path": str(own), "content": "private output"}, token=token))["isError"]
        assert own.read_text() == "private output"
        assert (await call("file_write", {"path": str(outside / "example.txt"), "content": "forged"}, token=token))["isError"]
        assert (await call("file_write", {"path": "../outside/example.txt", "content": "forged"}, token=token))["isError"]
        assert (await call("file_write", {"path": "example.txt", "content": "forged"},
                           token=token, scope="scope-000002"))["isError"]
        assert (await call("file_read", {"path": str(outside / "example.txt")}, token=token))["structuredContent"]["content"] == "still outside readable"

        # A target replaced by an independent MCP cannot receive the
        # previously signed native lease as an ordinary plugin write.
        gw.storage_device_names.clear()
        assert (await call("file_write", {"path": "legacy.txt", "content": "skip"}, token=token))["isError"]
        gw.storage_device_names.add("device")
        assert not writes_reaching_plugin

        # Existing actual Device Policy (independent administrator restriction) remains authoritative.
        acl[0] = outside
        assert (await call("file_write", {"path": "example.txt", "content": "no"}, token=token))["isError"]
        acl[0] = None
        closed = await gw.dispatch_from_connection("workspace_write_close",
                            {"lease_id": token, "scope": "scope-000001"}, epoch[0])
        assert (await call("exec_command", {"cmd": "pwd"}, token=token))["isError"]
        assert (await call("exec_kill", {"session_id": 111}))["structuredContent"]["exit_code"] == 1
        assert closed["ok"] and (await call("file_write", {"path": "example.txt", "content": "no"}, token=token))["isError"]

        replacement = await gw.dispatch_from_connection("workspace_write_open",
                            {"workdir": str(chosen), "scope": "scope-000003"}, epoch[0])
        epoch[0] = "gateway-generation-two"
        assert (await call("exec_wait", {"session_id": 111}))["isError"]
        newtoken = replacement["lease_id"]
        assert (await call("file_write", {"path": "example.txt", "content": "no"}, token=newtoken,
                           scope="scope-000003"))["isError"]
        assert (await call("file_write", {"path": "example.txt", "content": "no"}, token=newtoken,
                           scope="scope-000003", generation="gateway-generation-one"))["isError"]
        assert not writes_reaching_plugin
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_account_and_actual_root_replace_are_denied(work, monkeypatch):
    root, recommended, chosen, outside, cache = work
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    edge = Authority(Storage(root), lambda: "epoch", device_id="test-device")
    async def prove(path, *, require_dir):
        if require_dir:
            assert Path(path).is_dir()

    grant = await edge.open({"workdir": str(chosen), "scope": "scope-000001"}, "epoch", prove)
    token = grant["lease_id"]
    async def write():
        return await edge.write("file_write", {"path": "example.txt", "content": "not allowed"},
                                requested=token, scope="scope-000001", actual="epoch", prove=prove)

    with monkeypatch.context() as old:
        old.setattr(accounts, "switching_supported", lambda: True)
        old.setattr(accounts, "effective", lambda *_: None)
        assert (await write())["isError"]
    moved = chosen.with_name("moved")
    chosen.rename(moved)
    chosen.mkdir()
    (chosen / "example.txt").write_text("replacement", encoding="utf-8")
    assert (await write())["isError"]
    assert (chosen / "example.txt").read_text() == "replacement"
    assert (moved / "example.txt").read_text() == "chosen content"


@pytest.mark.asyncio
async def test_configured_limit_is_an_allowed_workspace(work, monkeypatch):
    root, recommended, chosen, outside, cache = work
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    edge = Authority(Storage(root), lambda: "epoch", device_id="test-device")
    async def prove(path, *, require_dir):
        assert path == str(recommended) and require_dir
    with pytest.raises(StorageError):
        await edge.open({"workdir": "", "scope": "scope-000001"}, "untrusted", prove)
    actual = await edge.open({"workdir": "", "scope": "scope-000001"}, "epoch", prove)
    assert actual["workdir"] == str(recommended)


def test_workspace_write_is_optional_in_real_hello_serializer():
    from agent_nexus.features import WORKSPACE_EDIT_EXISTING, WORKSPACE_WRITE, agent_anx, parse_features

    assert WORKSPACE_WRITE not in parse_features(agent_anx())
    assert WORKSPACE_WRITE in parse_features(agent_anx([WORKSPACE_WRITE]))
    assert WORKSPACE_EDIT_EXISTING in parse_features(agent_anx([WORKSPACE_EDIT_EXISTING]))
    assert "random-unknown/1" not in parse_features(agent_anx(["random-unknown/1"]))


@pytest.mark.asyncio
async def test_stable_workspace_cache_does_not_reuse_lease(work, monkeypatch):
    import os

    root, _, chosen, outside, _ = work
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    epoch = ["generation-1"]

    async def prove(path, *, require_dir):
        assert Path(path).is_dir() and require_dir

    edge = Authority(Storage(root), lambda: epoch[0], device_id="device-one")

    async def open_at(path, n, authority=edge):
        return await authority.open({"workdir": str(path), "scope": f"scope-{n:06d}"}, epoch[0], prove)

    first = await open_at(chosen, 1)
    spelling = chosen.with_name(chosen.name.swapcase()) if os.name == "nt" else chosen
    second = await open_at(spelling, 2)
    assert first["cache_dir"] == second["cache_dir"]
    assert first["lease_id"] != second["lease_id"]
    await edge.close({"lease_id": first["lease_id"], "scope": "scope-000001"}, epoch[0])
    assert first["lease_id"] not in edge.leases and second["lease_id"] in edge.leases

    epoch[0] = "generation-2"
    reconnected = await open_at(chosen, 3)
    assert reconnected["cache_dir"] == first["cache_dir"]
    assert reconnected["lease_id"] not in {first["lease_id"], second["lease_id"]}
    assert second["lease_id"] not in edge.leases
    with pytest.raises(StorageError, match="子文件夹"):
        await open_at(outside, 4)
    assert (await open_at(chosen.parent, 4))["cache_dir"] != first["cache_dir"]

    another_device = Authority(Storage(root), lambda: epoch[0], device_id="device-two")
    assert (await open_at(chosen, 5, another_device))["cache_dir"] != first["cache_dir"]
    if os.name == "nt":
        from agent_nexus import winsession

        real_logon = winsession.process_logon_scope()
        assert real_logon
        with monkeypatch.context() as m:
            # A different SID must partition even when cache base and home
            # have the same path. No account is created or impersonated.
            m.setattr(winsession, "process_logon_scope", lambda: ("fixture-other-sid", *real_logon[1:]))
            assert (await open_at(chosen, 6))["cache_dir"] != first["cache_dir"]

    chosen.rename(chosen.with_name("old-chosen"))
    chosen.mkdir()
    assert (await open_at(chosen, 7))["cache_dir"] != first["cache_dir"]
    assert Path(first["cache_dir"]).is_dir()


@pytest.mark.asyncio
async def test_target_creates_authorized_subdir_and_rejects_home_root_and_swap(work, monkeypatch):
    root, limit, chosen, outside, cache = work
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    edge = Authority(Storage(root), lambda: "epoch", device_id="test-device")
    target = chosen / "new" / "nested"
    approved = []

    async def prove(path, *, require_dir):
        approved.append((Path(path), require_dir))

    async def open_at(path, n, check=prove, authority=edge):
        return await authority.open({"workdir": str(path), "scope": f"scope-{n:06d}"}, "epoch", check)

    new = await open_at(target, 1)
    assert target.is_dir() and Path(new["workdir"]) == target
    assert approved == [(chosen, True), (target, False)]
    assert (await open_at(target, 2))["cache_dir"] == new["cache_dir"]

    with pytest.raises(StorageError, match="子文件夹"):
        await open_at(outside / "must-not-create", 3)
    assert not (outside / "must-not-create").exists()

    Storage(root).save({"work_directory": ""})
    unrestricted = Authority(Storage(root), lambda: "epoch", device_id="test-device")
    for n, forbidden in enumerate((Path.home(), Path(Path.home().anchor)), 4):
        with pytest.raises(StorageError, match="请选"):
            await open_at(forbidden, n, authority=unrestricted)
    assert Path((await open_at(outside, 6, authority=unrestricted))["workdir"]) == outside

    pending = chosen / "never"
    async def swap(path, *, require_dir):
        if not require_dir:
            chosen.rename(chosen.with_name("prior"))
            chosen.mkdir()
    with pytest.raises(StorageError, match="实体|父目录"):
        await open_at(pending, 7, check=swap)
    assert not pending.exists() and not (chosen.with_name("prior") / "never").exists()

    limit.rename(limit.with_name("prior-limit"))
    (limit / "chosen").mkdir(parents=True)
    with pytest.raises(StorageError, match="实体"):
        await open_at(limit / "chosen" / "must-not-create", 8)
    assert not (limit / "chosen" / "must-not-create").exists()
