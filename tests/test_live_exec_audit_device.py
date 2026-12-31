"""Real device child lifecycle through a synthetic authenticated ASGI handoff."""
import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from agent_nexus.live_exec_audit import LiveExecAudit
from agent_nexus.live_exec_audit_routes import build_live_exec_router


@pytest.mark.asyncio
async def test_real_device_process_with_isolated_audit(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "builtins/device"))
    from src.exec_runtime import ExecAuditBinding, UnifiedExecManager
    from src.policy import Policy
    from src.settings import Config

    config = Config(project_root=str(tmp_path), allowed_roots=[str(tmp_path)])
    manager = UnifiedExecManager(config, Policy(config))
    registry = LiveExecAudit()
    app = FastAPI()

    def authenticate(request: Request):
        return "fixture-actor" if request.headers.get("Authorization") == "fixture-client" else None

    scope = {"device_id": "fixture-device", "workspace_id": "fixture-workspace"}
    app.include_router(build_live_exec_router(
        registry, authenticated_actor=authenticate,
        live_handle=lambda wid: {
            "client_id": "fixture-actor", "agent_id": scope["device_id"]
        } if wid == scope["workspace_id"] else None,
        may_view_device=lambda actor, device: (actor, device) == ("fixture-actor", scope["device_id"]),
    ))
    shell = "powershell" if sys.platform == "win32" else "bash"
    delayed = ("Start-Sleep -Milliseconds 1800; Write-Output fixture-private-text; exit 3"
               if sys.platform == "win32" else "sleep 1.8; printf fixture-private-text; exit 3")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test",
                                 headers={"Authorization": "fixture-client"}) as client:
        async def call(action, **values):
            return await client.post(f"/api/exec-audit/{action}", json={**scope, **values})

        async def opened():
            response = await call("open", task_kind="diagnostics")
            assert response.status_code == 201
            return response.json()["session_id"]

        async def observe_start(queue, session):
            event = await asyncio.wait_for(queue.get(), 5)
            assert event["event"] == "started" and event["session_id"] == session
            # This is an explicit fixture for the device trust seam, not a
            # default authenticated production message handler.
            execution = registry.started(actor="fixture-actor", device=scope["device_id"],
                                         workspace=scope["workspace_id"], session=session,
                                         command=event["summary"] or "")
            assert execution
            return event, execution

        async def observe_finish(queue, session, start, execution, *, visible=True):
            event = await asyncio.wait_for(queue.get(), 5)
            assert set(event) == {"event", "session_id", "execution", "exit_code", "duration_ms"}
            assert event["event"] == "finished" and event["session_id"] == session
            assert event["execution"] == start["execution"]
            assert registry.finished(device=scope["device_id"], session=session, execution=execution,
                                     exit_code=event["exit_code"], duration_ms=event["duration_ms"]) == visible
            assert queue.empty()
            return event

        session = await opened()
        queue = asyncio.Queue(maxsize=8)
        binding = ExecAuditBinding(session, queue)
        result = await manager.exec_command("git --version", workdir=str(tmp_path), shell=shell, login=False,
                                            yield_time_ms=45000, audit=binding)  # a busy machine starts PowerShell slowly
        assert result["exit_code"] == 0 and "session_id" not in result
        start, execution = await observe_start(queue, session)
        assert start["summary"] == "git --version"
        assert (await observe_finish(queue, session, start, execution))["exit_code"] == 0

        result = await manager.exec_command(delayed, workdir=str(tmp_path), shell=shell, login=False,
                                            yield_time_ms=250, audit=binding)
        assert "session_id" in result
        start, execution = await observe_start(queue, session)
        assert start["summary"] is None
        assert "fixture-private-text" not in repr(start)
        listed = (await call("list")).json()["sessions"][0]["commands"]
        assert [entry["state"] for entry in listed] == ["finished", "running"]
        assert "fixture-private-text" not in repr(listed)
        assert (await call("close", session_id=session)).status_code == 204
        assert (await call("list")).json() == {"sessions": []}
        completed = await manager.exec_wait(result["session_id"], timeout_ms=7000)
        assert completed["exit_code"] == 3 and "fixture-private-text" in completed["output"]
        finish = await observe_finish(queue, session, start, execution, visible=False)
        assert finish["exit_code"] == 3 and finish["duration_ms"] >= 900

        saturated = asyncio.Queue(maxsize=1)
        saturated.put_nowait({"fixture_full": True})
        actual = await manager.exec_command("git --version", workdir=str(tmp_path), shell=shell, login=False,
                                            yield_time_ms=45000, audit=ExecAuditBinding(await opened(), saturated))
        assert actual["exit_code"] == 0 and saturated.get_nowait() == {"fixture_full": True}
        assert saturated.empty()
