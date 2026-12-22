"""Opt-in ASGI routes for live Workspace audit; no default registration.

The mounting application supplies its existing authenticated actor dependency,
a read-only live-handle resolver, and its target device permission predicate.
"""
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .live_exec_audit import LiveExecAudit


class _Scope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: str = Field(min_length=1, max_length=200)
    workspace_id: str = Field(min_length=1, max_length=200)


class _Open(_Scope):
    task_kind: str = Field(min_length=1, max_length=32)
    ttl: int = Field(default=300, strict=True, ge=1, le=480)


class _Close(_Scope):
    session_id: str = Field(min_length=1, max_length=80)


def build_live_exec_router(
    audit: LiveExecAudit, *, authenticated_actor: Callable,
    live_handle: Callable[[str], dict | None], may_view_device: Callable[[str, str], bool],
) -> APIRouter:
    router = APIRouter(prefix="/api/exec-audit")

    def check(actor: str | None, scope: _Scope) -> str:
        if not actor:
            raise HTTPException(401, "authentication required")
        record = live_handle(scope.workspace_id)
        if (not record or record.get("client_id") != actor or record.get("agent_id") != scope.device_id
                or not may_view_device(actor, scope.device_id)):
            raise HTTPException(404, "audit scope unavailable")
        return actor

    @router.post("/open", status_code=201)
    def open_session(body: _Open, actor: str | None = Depends(authenticated_actor)):
        owner = check(actor, body)
        try:
            ident = audit.open(actor=owner, device=body.device_id, workspace=body.workspace_id,
                               label=body.task_kind, ttl=body.ttl)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"session_id": ident}

    @router.post("/list")
    def list_sessions(body: _Scope, actor: str | None = Depends(authenticated_actor)):
        owner = check(actor, body)
        return {"sessions": audit.live(actor=owner, device=body.device_id, workspace=body.workspace_id)}

    @router.post("/close", status_code=204)
    def close_session(body: _Close, actor: str | None = Depends(authenticated_actor)):
        owner = check(actor, body)
        if not audit.close(actor=owner, device=body.device_id, workspace=body.workspace_id, session=body.session_id):
            raise HTTPException(404, "audit scope unavailable")

    return router
