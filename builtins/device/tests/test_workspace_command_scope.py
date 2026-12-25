"""Exercise real builtin shell processes behind the Manager's native gateway route."""
import os
from pathlib import Path

import pytest

from conftest import device_server


@pytest.mark.asyncio
async def test_workspace_soft_guard_and_real_command_lifecycle(tmp_path, monkeypatch):
    pytest.importorskip("psutil", reason="this integration requires both Manager and Device dependencies")
    from agent_nexus import accounts
    from agent_nexus.agent import LocalGateway
    from agent_nexus.storage_policy import Storage
    from agent_nexus.workspace_storage import Authority

    root = tmp_path.resolve()
    project, cache = root / "project", root / "cache"
    project.mkdir()
    cache.mkdir()
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    Storage(root).save({"work_directory": str(project), "cache_directory": str(cache)})
    device = device_server(root)
    gw = LocalGateway(root, {"workspaces": {"default": {"path": str(project), "mcp": "device"}}},
                      transports={"device": device.mcp})
    epoch = ["fixture-epoch"]
    gw.workspace_authority = Authority(Storage(root), lambda: epoch[0], device_id="fixture-device")
    gw.storage_device_names = {"device"}
    gw.targets = {"device": device.mcp}
    gw.catalog["workspaces"] = gw.configured_workspaces()

    windows = os.name == "nt"
    shell = "powershell" if windows else "bash"
    pwd = "Get-Location" if windows else "pwd"
    wait_cmd = "Start-Sleep -Milliseconds 900; Write-Output managed-finish" if windows else "sleep .9; echo managed-finish"
    keep = "Start-Sleep -Seconds 60" if windows else "sleep 60"
    ask = "[Console]::WriteLine([Console]::ReadLine())" if windows else 'read -r value; printf "%s" "$value"'
    mkdir = "New-Item -ItemType Directory managed-fixture" if windows else "mkdir managed-fixture"
    scope = "fixture-scope-one"

    async def call(tool, args, *, token=None, actor_scope=scope):
        params = {"mcp": "device", "tool": tool, "scope": actor_scope, "arguments": args}
        if token is not None:
            params["storage_lease"] = token
        return await gw.dispatch_from_connection("tool_call", params, epoch[0])

    async def run(cmd, *, token=None, wait=None):
        return await call("exec_command", {"cmd": cmd, "shell": shell, "login": False,
                                          "yield_time_ms": wait}, token=token)

    try:
        assert (await run(pwd))["structuredContent"]["exit_code"] == 0
        assert (await run(mkdir))["isError"]
        assert not (project / "managed-fixture").exists()

        started = (await run(wait_cmd, wait=250))["structuredContent"]
        sid = started["session_id"]
        assert (await call("exec_list", {}))["structuredContent"]["sessions"][0]["session_id"] == sid
        assert (await call("exec_list", {}, actor_scope="fixture-other-scope"))["structuredContent"]["sessions"] == []
        assert (await call("exec_wait", {"session_id": sid}, actor_scope="fixture-other-scope"))["isError"]
        waited = (await call("exec_wait", {"session_id": sid, "timeout_ms": 3000}))["structuredContent"]
        assert waited["exit_code"] == 0 and "managed-finish" in waited["output"]

        stdin = (await run(ask, wait=250))["structuredContent"]["session_id"]
        written = (await call("write_stdin", {"session_id": stdin, "chars": "fixture-in\n", "yield_time_ms": 3000}))["structuredContent"]
        assert written["exit_code"] == 0 and "fixture-in" in written["output"]

        running = (await run(keep, wait=250))["structuredContent"]["session_id"]
        grant = await gw.dispatch_from_connection("workspace_write_open",
                    {"scope": scope, "workdir": str(project)}, epoch[0])
        token = grant["lease_id"]
        assert (await run(mkdir, token=token))["structuredContent"]["exit_code"] == 0
        assert (project / "managed-fixture").is_dir()
        await gw.dispatch_from_connection("workspace_write_close", {"scope": scope, "lease_id": token}, epoch[0])
        assert (await run(pwd, token=token))["isError"]
        assert "terminated" in (await call("exec_kill", {"session_id": running}))["structuredContent"]["note"]
        epoch[0] = "fixture-reconnect"
        assert (await call("exec_wait", {"session_id": running}))["isError"]
    finally:
        await gw.close()
        await device.exec_manager.close()
