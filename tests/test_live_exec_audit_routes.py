from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from agent_nexus.live_exec_audit import LiveExecAudit
from agent_nexus.live_exec_audit_routes import build_live_exec_router


def test_authentic_asgi_actor_device_workspace_and_close():
    app = FastAPI()
    audit = LiveExecAudit()
    # These opaque values are registered fixture credentials, never accepted
    # as caller-supplied identity claims or installed in the gateway.
    credentials = {"fixture-one": "alice", "fixture-two": "bob"}
    handles = {"alice-a": {"client_id": "alice", "agent_id": "a"},
               "alice-alt": {"client_id": "alice", "agent_id": "a"},
               "alice-b": {"client_id": "alice", "agent_id": "b"},
               "bob-a": {"client_id": "bob", "agent_id": "a"},
               "legacy": {"agent_id": "a"}}
    allowed = {("alice", "a"), ("bob", "a")}

    def authenticate(request: Request):
        return credentials.get(request.headers.get("Authorization", ""))

    app.include_router(build_live_exec_router(audit, authenticated_actor=authenticate, live_handle=handles.get,
                                            may_view_device=lambda actor, device: (actor, device) in allowed))
    with TestClient(app) as client:
        def call(action, scope, token="fixture-one", **extra):
            return client.post(f"/api/exec-audit/{action}", json={**scope, **extra},
                               headers={"Authorization": token} if token else {})

        a = {"device_id": "a", "workspace_id": "alice-a"}
        alt = {"device_id": "a", "workspace_id": "alice-alt"}
        bob = {"device_id": "a", "workspace_id": "bob-a"}
        both = [
            (a, "fixture-two"),
            ({"device_id": "b", "workspace_id": "alice-a"}, "fixture-one"),
            ({"device_id": "b", "workspace_id": "alice-b"}, "fixture-one"),
            ({"device_id": "a", "workspace_id": "legacy"}, "fixture-one"),
        ]
        assert call("open", a, "", task_kind="latency").status_code == 401
        assert call("open", bob, "fixture-one", task_kind="latency", actor="bob").status_code == 422
        session = call("open", a, task_kind="latency")
        assert session.status_code == 201
        ident = session.json()["session_id"]
        assert len(call("list", a).json()["sessions"]) == 1
        assert call("list", alt).json() == {"sessions": []}
        assert call("list", bob, "fixture-two").json() == {"sessions": []}
        assert call("close", alt, session_id=ident).status_code == 404
        for scope, token in both:
            assert call("open", scope, token, task_kind="latency").status_code == 404
            assert call("list", scope, token).status_code == 404
            assert call("close", scope, token, session_id=ident).status_code == 404
        allowed.clear()
        assert call("list", a).status_code == 404
        allowed.add(("alice", "a"))
        assert call("close", a, session_id=ident).status_code == 204
        assert call("list", a).json() == {"sessions": []}
