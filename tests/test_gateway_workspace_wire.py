"""Real OAuth HTTP ↔ authenticated Manager WebSocket ↔ native Windows storage worker.

Only the pre-registered plugin discovery seam is injected: the test provides a
Device read/stat MCP and an unrelated Unity MCP. The production Manager and its
actual-account write worker do not use the fixture plugin's legacy write function.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from agent_nexus import accounts, agent
from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from agent_nexus.storage_policy import Storage
from test_connectors_m10 import free_listener
from test_console_m16 import oauth_config


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="native same-account Windows wire assurance")
async def test_gateway_oauth_to_registered_manager_workspace(tmp_path, monkeypatch):
    listener = free_listener()
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    cfg = oauth_config(tmp_path, monkeypatch, stateless=True, public_url=origin)
    cfg["agents"]["pc-other"] = "AGENT_TOKEN"
    app = build_cloud_app(cfg, tmp_path)
    provider = InboxWeb(app.state.gateway, app.state.mcp, cfg).provider
    oauth = provider.issue("wire-fixture", ["tools"]).access_token
    outsider = provider.issue("unrelated-wire-fixture", ["tools"]).access_token
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", log_level="error", access_log=False))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    root, second_root, recommended, outside, cache = (
        tmp_path / name for name in ("manager", "manager-other", "upper", "outside", "cache")
    )
    chosen, other = recommended / "chosen", recommended / "other"
    for directory in (root, second_root, recommended, chosen, other, outside, cache):
        directory.mkdir()
    sensitive = outside / "fixture-readable.txt"
    sensitive.write_text("read outside both writable roots", encoding="utf-8")
    Storage(root).save({"work_directory": str(recommended), "cache_directory": str(cache)})
    Storage(second_root).save({"work_directory": "", "cache_directory": str(cache)})

    plugin = FastMCP("Fixture Device Read and Stat")
    unity = FastMCP("Fixture independent Unity")
    outer_calls = []
    legacy_writes = []
    observed_scopes = []
    shell_calls = []
    held = {}
    desktop_calls = []
    desktop_approved = [False]
    manager_instances = []

    @plugin.tool
    def device_info() -> dict:
        return {"contract": "anx.device/1", "platform": "windows", "capabilities": {
            name: {"v": 1} for name in ("info", "screen", "input", "time", "files", "exec", "edit")}}

    @plugin.tool
    def file_stat(path: str) -> dict:
        path = Path(path).resolve()
        return {"path": str(path), "status": "ok", "exists": path.exists(),
                "type": "dir" if path.is_dir() else "file"}

    @plugin.tool
    def file_read(path: str) -> dict:
        return {"status": "ok", "content": Path(path).read_text(encoding="utf-8")}

    @plugin.tool
    def file_write(path: str, content: str, mode: str = "overwrite") -> dict:
        legacy_writes.append((path, content, mode))
        raise AssertionError("the old unscoped writer must never be reached")

    @plugin.tool
    def edit_file(path: str, old_string: str, new_string: str) -> dict:
        legacy_writes.append((path, old_string, new_string))
        raise AssertionError("the old unscoped editor must never be reached")

    @plugin.tool
    async def exec_command(cmd: str, workdir: str | None = None, yield_time_ms: int = 10000) -> dict:
        shell_calls.append((cmd, Path(workdir) if workdir else None))
        process = await asyncio.create_subprocess_exec(
            os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", cmd, cwd=workdir,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        if yield_time_ms == 1:
            identifier = len(held) + 1
            held[identifier] = process
            return {"status": "running", "session_id": identifier, "job": f"wire-job-{identifier}",
                    "output": "", "exit_code": None}
        output, _ = await asyncio.wait_for(process.communicate(), 10)
        return {"status": "exited", "output": output.decode(errors="replace"), "exit_code": process.returncode}

    @plugin.tool
    async def exec_wait(session_id: int, timeout_ms: int = 30000, job: str | None = None) -> dict:
        assert job == f"wire-job-{session_id}"
        process = held[session_id]
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(process.wait(), timeout_ms / 1000)
        return {"status": "running" if process.returncode is None else "exited",
                "session_id": session_id, "output": "", "exit_code": process.returncode}

    @plugin.tool
    async def exec_kill(session_id: int, job: str | None = None) -> dict:
        assert job == f"wire-job-{session_id}"
        process = held[session_id]
        if process.returncode is None:
            process.terminate()
            await process.wait()
        return {"status": "killed", "session_id": session_id, "exit_code": process.returncode}

    @plugin.tool
    def exec_list(session_jobs: dict[str, str] | None = None) -> dict:
        return {"sessions": [{"session_id": key} for key, process in held.items()
                             if process.returncode is None and (session_jobs or {}).get(str(key)) == f"wire-job-{key}"]}

    @plugin.tool
    async def write_stdin(session_id: int, chars: str, job: str | None = None) -> dict:
        assert job == f"wire-job-{session_id}"
        process = held[session_id]
        process.stdin.write(chars.encode())
        await process.stdin.drain()
        return {"status": "running", "session_id": session_id, "output": ""}

    @plugin.tool
    def screenshot(screen: int | None = None) -> dict:
        desktop_calls.append(("screenshot", screen, None))
        return {"status": "ok" if desktop_approved[0] else "original_approval_required", "path": None}

    @plugin.tool
    def sleep(duration_ms: int) -> dict:
        return {"status": "ok", "duration_ms": duration_ms}

    @plugin.tool
    def mouse(action: str) -> dict:
        desktop_calls.append(("mouse", action))
        return {"status": "ok" if desktop_approved[0] else "original_approval_required"}

    @plugin.tool
    def fixture_unknown() -> dict:
        pytest.fail("unknown bundled tool must never reach the plugin")

    @unity.tool
    def mouse(action: str) -> dict:
        return {"unchanged": action}

    @unity.tool
    def scene_change(payload: dict) -> dict:
        outer_calls.append(payload)
        return {"unchanged": payload}

    real_manager = agent.LocalGateway

    class FixtureDeviceRegistration(real_manager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Production learns the same designation from bundled manifest +
            # loopback service ownership. The test isn't installing a service.
            self.storage_device_names = {"device"}
            manager_instances.append(self)

        async def dispatch_from_connection(self, method, params, epoch):
            if method in ("workspace_write_open", "workspace_write_close"):
                observed_scopes.append((method, params.get("scope"), epoch))
            return await super().dispatch_from_connection(method, params, epoch)

    monkeypatch.setattr(agent, "LocalGateway", FixtureDeviceRegistration)
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    link = agent.HubLink()
    manager = None

    async def start_manager(device_id="pc-main", manager_root=root, manager_link=link):
        nonlocal manager
        ready = asyncio.Event()
        manager = asyncio.create_task(agent.run_agent(
            manager_root, {"agent_id": device_id, "url": origin.replace("http:", "ws:"), "token_env": "AGENT_TOKEN",
                           "refresh_interval_s": 60}, transports={"device": plugin, "unity": unity},
            ready=ready, hub=manager_link))
        await asyncio.wait_for(ready.wait(), 15)
        assert {FEATURE, "workspace-edit-existing/1", "workspace-command/1"} <= set(app.state.hub.peers[device_id].features)

    async def stop_manager():
        nonlocal manager
        if manager:
            manager.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await manager
            manager = None

    FEATURE = "workspace-write/1"

    async def invoke(client, name, args):
        return await client.call_tool_mcp(name, args)

    async def native(client, name, handle, **args):
        return await invoke(client, "tooluse", {"mcp_id": "pc-main/device", "tool": name,
                                               "arguments": args, "workspace_id": handle})

    async def select(client, device_id="pc-main"):
        result = await invoke(client, "use_device", {"device_id": device_id})
        assert not result.is_error, result
        return result.structured_content

    async def choose(client, handle, folder):
        result = await invoke(client, "use_workspace", {"workspace_id": handle, "workdir": str(folder)})
        assert not result.is_error, result
        return result.structured_content

    try:
        for _ in range(120):
            if server.started:
                break
            await asyncio.sleep(.05)
        assert server.started
        await start_manager()
        epoch = link.connection_id
        async with Client(StreamableHttpTransport(origin + "/mcp", auth=oauth)) as client, \
                Client(StreamableHttpTransport(origin + "/mcp", auth=outsider)) as foreign, \
                Client(StreamableHttpTransport(origin + "/mcp", auth=oauth)) as parallel:
            selected = await select(client)
            assert Path(selected["path"]) == recommended and selected["access"] == "device_read"
            read_handle = selected["workspace_id"]
            read = await native(client, "file_read", read_handle, path=str(sensitive))
            assert read.structured_content["content"] == "read outside both writable roots"
            screen = await native(client, "screenshot", read_handle, screen=0)
            assert not screen.is_error, screen
            assert screen.structured_content["status"] == "original_approval_required"
            pause = await native(client, "sleep", read_handle, duration_ms=5)
            assert pause.structured_content == {"status": "ok", "duration_ms": 5}
            no_path = await native(client, "screenshot", read_handle, screen=0, path=str(outside / "no.png"))
            assert no_path.is_error and ("in-memory" in no_path.content[0].text or "path" in no_path.content[0].text)
            assert (await native(client, "fixture_unknown", read_handle)).is_error
            assert (await native(client, "mouse", read_handle, action="position")).is_error
            independent = await invoke(client, "tooluse", {"mcp_id": "pc-main/unity", "tool": "mouse",
                                                            "arguments": {"action": "unchanged"}, "workspace_id": read_handle})
            assert independent.structured_content == {"unchanged": "unchanged"}
            assert desktop_calls == [("screenshot", 0, None)]
            before_create = await native(client, "file_write", read_handle, path=str(sensitive), content="blocked")
            assert before_create.is_error and "请选择工作区" in before_create.content[0].text
            assert selected["existing_file_edit"] is True
            existing = await native(client, "edit_file", read_handle, path=str(sensitive),
                                    old_string="read outside both writable roots", new_string="small unbound edit")
            assert not existing.is_error, existing
            assert sensitive.read_text() == "small unbound edit"
            assert selected["shell_execution"] is True and "sandbox" in selected["shell_policy"]
            no_scope = await invoke(client, "tooluse", {"mcp_id": "pc-main/device", "tool": "exec_command",
                                                       "arguments": {"cmd": "cd"}})
            assert no_scope.is_error and "use_device" in no_scope.content[0].text
            peek = await native(client, "exec_command", read_handle, cmd="cd")
            assert not peek.is_error and shell_calls[-1] == ("cd", recommended)
            count = len(shell_calls)
            for blocked_cmd in ("mkdir preselect-blocked", "echo x > preselect-blocked.txt"):
                refused_shell = await native(client, "exec_command", read_handle, cmd=blocked_cmd)
                assert refused_shell.is_error and "use_workspace" in refused_shell.content[0].text
            assert len(shell_calls) == count
            assert not (recommended / "preselect-blocked").exists() and not (recommended / "preselect-blocked.txt").exists()
            missing = outside / "must-not-be-created.txt"
            cannot_create = await native(client, "edit_file", read_handle, path=str(missing),
                                         old_string="needle", new_string="not allowed")
            assert cannot_create.is_error and not missing.exists()
            invalid = outside / "outside-parent" / "outside-child"
            refused = await invoke(client, "use_workspace", {"workspace_id": read_handle, "workdir": str(invalid)})
            assert refused.is_error and not invalid.parent.exists()

            parallel_read = (await select(parallel))["workspace_id"]
            a, parallel_grant = await asyncio.gather(choose(client, read_handle, chosen),
                                                     choose(parallel, parallel_read, chosen))
            handle = a["workspace_id"]
            parallel_handle = parallel_grant["workspace_id"]
            assert a["cache_dir"] == parallel_grant["cache_dir"] and handle != parallel_handle
            assert ("workspace_write_open", handle, epoch) in observed_scopes
            assert ("workspace_write_open", parallel_handle, epoch) in observed_scopes
            assert Path(a["workdir"]) == chosen and Path(a["cache_dir"]).is_relative_to(cache)
            result = await native(client, "mouse", handle, action="position")
            assert result.structured_content["status"] == "original_approval_required"
            desktop_approved[0] = True
            screen = await native(client, "screenshot", handle, screen=0)
            assert screen.structured_content["status"] == "ok" and screen.structured_content["path"] is None
            assert (await native(client, "mouse", handle, action="position")).structured_content["status"] == "ok"
            assert (await native(client, "screenshot", handle, path=str(chosen / "still-no.png"))).is_error
            assert (await native(client, "fixture_unknown", handle)).is_error
            assert (await native(foreign, "mouse", handle, action="position")).is_error
            manager_instance = manager_instances[-1]
            lease_id = next(key for key, lease in manager_instance.workspace_authority.leases.items()
                            if lease.scope == handle)
            # Prove the receiving endpoint independently rejects a misplaced valid lease
            # and path-style arguments, even if an older gateway were to forward them.
            wrong_scope = await manager_instance.dispatch_from_connection("tool_call", {
                "mcp": "device", "tool": "mouse", "arguments": {"action": "position"},
                "scope": parallel_handle, "storage_lease": lease_id}, epoch)
            assert wrong_scope["isError"]
            path_injection = await manager_instance.dispatch_from_connection("tool_call", {
                "mcp": "device", "tool": "screenshot", "arguments": {"path": str(chosen / "still-no.png")},
                "scope": handle, "storage_lease": lease_id}, epoch)
            assert path_injection["isError"]
            assert desktop_calls == [("screenshot", 0, None), ("mouse", "position"),
                                     ("screenshot", 0, None), ("mouse", "position")]
            assert not (chosen / "still-no.png").exists()
            write = await native(client, "file_write", handle, path="sub/sample.txt", content="original")
            assert not write.is_error, write
            edited = await native(client, "edit_file", handle, path="sub/sample.txt",
                                  old_string="original", new_string="updated")
            assert not edited.is_error, edited
            assert (chosen / "sub" / "sample.txt").read_text() == "updated"
            assert not (Path(a["cache_dir"]) / "sub" / "sample.txt").exists()
            cache_file = Path(a["cache_dir"]) / "draft.txt"
            assert not (await native(client, "file_write", handle, path=str(cache_file), content="cached")).is_error
            assert cache_file.read_text() == "cached"
            assert (await native(client, "file_write", handle, path=str(sensitive), content="blocked")).is_error
            assert (await native(client, "file_write", handle, path=str(other / "no.txt"), content="blocked")).is_error
            assert (await native(foreign, "file_write", handle, path=str(cache_file), content="blocked")).is_error
            refused_edit = await native(client, "edit_file", handle, path=str(sensitive),
                                        old_string="small unbound edit", new_string="must not fall back")
            assert refused_edit.is_error and sensitive.read_text() == "small unbound edit"
            assert not (other / "no.txt").exists()

            third_party = await invoke(client, "tooluse", {"mcp_id": "pc-main/unity", "tool": "scene_change",
                                        "workspace_id": handle, "arguments": {"payload": {"untouched": "value"}}})
            assert third_party.structured_content["unchanged"] == {"untouched": "value"}
            assert outer_calls == [{"untouched": "value"}] and not legacy_writes
            cmd = await native(client, "exec_command", handle, cmd="echo real-shell > command-created.txt")
            assert not cmd.is_error, cmd
            assert shell_calls[-1] == ("echo real-shell > command-created.txt", chosen)
            assert (chosen / "command-created.txt").read_text().strip() == "real-shell"
            assert not (Path(a["cache_dir"]) / "command-created.txt").exists()

            pending = await native(client, "exec_command", handle, cmd="set /p fixture_read=", yield_time_ms=1)
            assert not pending.is_error and len(held) == 1
            process_id = next(iter(held))
            wrong_scope = await native(parallel, "exec_kill", parallel_handle, session_id=process_id)
            assert wrong_scope.is_error and held[process_id].returncode is None
            listed_other = await native(parallel, "exec_list", parallel_handle)
            assert not listed_other.is_error and listed_other.structured_content["sessions"] == []

            chosen_again = await choose(client, handle, str(chosen).swapcase())
            assert chosen_again["cache_dir"] == a["cache_dir"]
            assert (await native(client, "file_write", handle, path=str(cache_file), content="retired")).is_error
            assert ("workspace_write_close", handle, epoch) in observed_scopes
            assert ("workspace_write_close", parallel_handle, epoch) not in observed_scopes
            stale_mouse = await native(client, "mouse", handle, action="position")
            assert stale_mouse.is_error and desktop_calls.count(("mouse", "position")) == 2
            stale_spawn = await native(client, "exec_command", handle, cmd="mkdir not-on-retired")
            assert stale_spawn.is_error and not (chosen / "not-on-retired").exists()
            stale_stdin = await native(client, "write_stdin", handle, session_id=process_id, chars="unchanged")
            assert stale_stdin.is_error
            listed_retired = await native(client, "exec_list", handle)
            assert not listed_retired.is_error and listed_retired.structured_content["sessions"] == [{"session_id": process_id}]
            waited = await native(client, "exec_wait", handle, session_id=process_id, timeout_ms=1)
            assert not waited.is_error
            assert not (await native(client, "exec_kill", handle, session_id=process_id)).is_error
            assert held[process_id].returncode is not None
            parallel_file = Path(parallel_grant["cache_dir"]) / "parallel.txt"
            assert not (await native(parallel, "file_write", parallel_handle, path=str(parallel_file), content="independent")).is_error
            assert parallel_file.read_text() == "independent"
            created = other / "new" / "nested"
            assert not created.exists()
            b = await choose(client, chosen_again["workspace_id"], created)
            assert Path(b["workdir"]) == created and created.is_dir()
            assert b["cache_dir"] != a["cache_dir"]
            assert not (await native(client, "file_write", b["workspace_id"], path="project.txt",
                                     content="new project")).is_error
            assert (created / "project.txt").read_text() == "new project"
            assert (await native(client, "file_write", b["workspace_id"],
                                 path=str(chosen / "sub" / "sample.txt"), content="outside")).is_error
            await stop_manager()
            await start_manager()
            assert link.connection_id != epoch
            stale = await native(client, "file_write", b["workspace_id"], path=str(other / "stale.txt"), content="stale")
            assert stale.is_error and not (other / "stale.txt").exists()
            stale_edit = await native(client, "edit_file", b["workspace_id"], path=str(sensitive),
                                      old_string="small unbound edit", new_string="cannot downgrade")
            assert stale_edit.is_error and sensitive.read_text() == "small unbound edit"
            fresh = await choose(client, (await select(client))["workspace_id"], chosen)
            assert fresh["cache_dir"] == a["cache_dir"]
            assert (Path(fresh["cache_dir"]) / "draft.txt").read_text() == "cached"
            await stop_manager()
            await start_manager("pc-other", second_root, agent.HubLink())
            unbounded = (await select(client, "pc-other"))["workspace_id"]
            for forbidden in (Path.home(), Path(chosen.anchor)):
                refused = await invoke(client, "use_workspace", {"workspace_id": unbounded, "workdir": str(forbidden)})
                assert refused.is_error and "子" in refused.content[0].text, refused
            second_device = await choose(client, unbounded, chosen)
            assert second_device["cache_dir"] != fresh["cache_dir"]
            assert not (Path(second_device["cache_dir"]) / "draft.txt").exists()
            outside_old_limit = await choose(client, second_device["workspace_id"], outside)
            assert Path(outside_old_limit["workdir"]) == outside
            assert not legacy_writes
    finally:
        await stop_manager()
        for process in held.values():
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        server.should_exit = True
        await asyncio.wait_for(server_task, 10)
        listener.close()
