"""Real Gateway MCP authentication and device ingress, with isolated receipts."""
from copy import deepcopy
from threading import Thread
from types import SimpleNamespace

import pytest

from starlette.testclient import TestClient

from agent_nexus.features import WORKSPACE_COMMAND
from agent_nexus.cloud import build_cloud_app
from agent_nexus.live_exec_audit_gateway import GatewayExecObserver
from agent_nexus.live_exec_audit_scope import AUDIT_FEATURE
from agent_nexus.live_exec_owner_share import owner_exec_share_route
from agent_nexus.inbox_web import COOKIE, InboxWeb
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN
from test_gateway_device_mcp import INIT, OWNER, rpc
from test_remote_m19 import network_config


def test_explicit_gateway_auth_enters_one_workspace_observation(tmp_path, monkeypatch):
    config = network_config(tmp_path, monkeypatch)
    app = build_cloud_app(config, tmp_path)
    gateway = app.state.gateway
    assert gateway._exec_observer is None
    device_id = "fixture-audit"
    seen_actors = set()
    allowed = {device_id}

    def allow(actor, device):
        seen_actors.add(actor)
        return device in allowed

    gateway._exec_observer = GatewayExecObserver(gateway, may_observe=allow, enabled=True)

    inbox = InboxWeb(gateway, app.state.mcp, config)
    console = SimpleNamespace(facade=gateway, owner=inbox.owner)
    with pytest.raises(ValueError):
        owner_exec_share_route(SimpleNamespace(facade=object(), owner=inbox.owner), gateway._exec_observer)
    app.router.routes.insert(0, owner_exec_share_route(console, gateway._exec_observer))
    owner_path = f"/api/owner/active-exec/{device_id}"

    @app.state.mcp.tool
    def fixture_audit(action: str, device: str, workspace: str, task_kind: str | None = None,
                      session: str | None = None):
        """Fixture-only entry to the actual Gateway authentication seam."""
        return gateway._exec_observation_action(action, device=device, workspace=workspace,
                                                task_kind=task_kind, session=session)

    invite = app.state.enrollment.create_invite(agent_id=device_id)
    credentials = app.state.enrollment.enroll({"invite": invite["code"], "hostname": "Fixture Audit"})
    catalog = deepcopy(CATALOG)
    catalog["mcps"]["device"]["tools"] = [{"name": "exec_command", "inputSchema": {
        "type": "object", "required": ["cmd"], "properties": {"cmd": {"type": "string"}}
    }}]
    received = []

    with TestClient(app, base_url=ORIGIN) as client:
        assert rpc(client, "/mcp", "initialize", INIT, OWNER)[0].status_code == 200
        with client.websocket_connect(f"/ingress/{device_id}",
                                      headers={"Authorization": f"Bearer {credentials['token']}"}) as socket:
            socket.send_json({"protocol": 1, "agent_id": device_id, "catalog": catalog,
                              "anx": {"features": [AUDIT_FEATURE, WORKSPACE_COMMAND], "version": "0.8.67"}})
            assert socket.receive_json()["method"] == "ready"

            def answer():
                try:
                    while True:
                        message = socket.receive_json()
                        if message.get("method") == "tool_call":
                            received.append(message["params"])
                            socket.send_json({"id": message["id"], "result": {"isError": False,
                                              "structuredContent": {"exit_code": 0, "output": "fixture-output"},
                                              "content": []}})
                        elif "id" in message:
                            socket.send_json({"id": message["id"], "result": {}})
                except Exception:
                    return

            thread = Thread(target=answer, daemon=True)
            thread.start()

            def call(name, arguments, headers=OWNER, path="/mcp", error=False):
                response, envelope = rpc(client, path, "tools/call", {"name": name, "arguments": arguments}, headers)
                assert response.status_code == 200
                result = envelope["result"]
                assert bool(result.get("isError")) == error, result
                return result.get("structuredContent") or {}

            def select():
                return call("use_device", {"device_id": device_id})["workspace_id"]

            one, two = select(), select()

            def observe(action, workspace=one, **extra):
                return call("fixture_audit", {"action": action, "device": device_id, "workspace": workspace, **extra})

            def run(workspace, command="git --version"):
                return call("tooluse", {"tool": "exec_command", "mcp_id": f"{device_id}/device",
                                        "workspace_id": workspace, "arguments": {"cmd": command}})

            assert observe("list") == {"sessions": []}
            run(one)  # Old/no opt-in behavior.
            assert observe("list") == {"sessions": []}
            session = observe("open", task_kind="diagnostics")["session_id"]
            assert len(seen_actors) == 1 and None not in seen_actors
            call("fixture_audit", {"action": "open", "device": device_id, "workspace": one,
                                  "task_kind": "diagnostics"}, error=True)
            outsider = {"Authorization": f"Bearer {credentials['token']}", "X-ANX-Device": device_id}
            assert rpc(client, "/mcp/device", "initialize", INIT, outsider)[0].status_code == 200
            call("fixture_audit", {"action": "list", "device": device_id, "workspace": one},
                 headers=outsider, path="/mcp/device", error=True)
            run(two)
            assert observe("list", workspace=two) == {"sessions": []}
            assert observe("list")["sessions"][0]["commands"] == []
            run(one)
            commands = observe("list")["sessions"][0]["commands"]
            assert len(commands) == 1 and commands[0]["state"] == "device_exit" and commands[0]["exit_code"] == 0
            assert "fixture-output" not in repr(commands)
            assert client.get(owner_path, headers=OWNER).json() == {"sessions": []}
            share = observe("open_shared", workspace=two, task_kind="diagnostics")["session_id"]
            run(two)
            run(two, "synthetic fixture-secret marker")
            assert client.get(owner_path).status_code == 401
            assert client.get(owner_path, headers=outsider).status_code == 401
            client.cookies.set(COOKIE, OWNER["Authorization"].removeprefix("Bearer "))
            response = client.get(owner_path)
            assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
            rows = response.json()["sessions"]
            assert [row["id"] for row in rows] == [share]
            assert rows[0]["commands"][0]["summary"] == "git --version"
            assert "fixture-output" not in repr(rows) and one not in repr(rows) and two not in repr(rows)
            assert "fixture-secret" not in repr(rows)
            assert rows[0]["commands"][1]["summary"] != "synthetic fixture-secret marker"
            assert client.get("/api/owner/active-exec/unrelated").json() == {"sessions": []}
            client.cookies.clear()  # Simulate logged-out viewer, not a change to the actor.
            assert client.get(owner_path).status_code == 401
            assert client.get(owner_path, headers=OWNER).json()["sessions"][0]["id"] == share
            # Revoking then re-granting must not revive the old shared scope.
            allowed.clear()
            assert client.get(owner_path, headers=OWNER).json() == {"sessions": []}
            allowed.add(device_id)
            assert client.get(owner_path, headers=OWNER).json() == {"sessions": []}
            share = observe("open_shared", workspace=two, task_kind="diagnostics")["session_id"]
            actor = gateway.store.handle_record(two)["client_id"]
            binding = dict(actor=actor, device=device_id, workspace=two, session=share)
            pending = gateway._exec_observer.audit.requested(**binding, command="git status")
            assert pending and client.get(owner_path, headers=OWNER).json()["sessions"]
            assert observe("close", workspace=two, session=share) == {"closed": True}
            gateway._exec_observer.audit.request_status(**binding, request=pending, state="device_exit", exit_code=0)
            assert client.get(owner_path, headers=OWNER).json() == {"sessions": []}
            allowed.clear()
            call("fixture_audit", {"action": "list", "device": device_id, "workspace": one}, error=True)
            run(one)  # Observation revocation is not a business command cancellation.
            allowed.add(device_id)
            assert observe("list") == {"sessions": []}  # Retracted access does not revive a lease.
            assert observe("close", session=session) == {"closed": False}
            session = observe("open", task_kind="diagnostics")["session_id"]
            assert observe("close", session=session) == {"closed": True}
            assert observe("list") == {"sessions": []}
            assert len(received) == 6
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_configured_oauth_share_through_public_tool_and_dashboard(tmp_path, monkeypatch):
    from test_console_m16 import login, oauth_config

    device_id = "fixture-shared"
    actor, stranger = "fixture-sharer", "fixture-stranger"
    config = oauth_config(tmp_path, monkeypatch,
                          gateway={"active_exec_shares": {actor: [device_id]}})
    app = build_cloud_app(config, tmp_path)
    gateway = app.state.gateway
    provider = InboxWeb(gateway, app.state.mcp, config).provider
    auth = {"Authorization": "Bearer " + provider.issue(actor, ["tools"]).access_token}
    other = {"Authorization": "Bearer " + provider.issue(stranger, ["tools"]).access_token}
    invite = app.state.enrollment.create_invite(agent_id=device_id)
    credential = app.state.enrollment.enroll({"invite": invite["code"], "hostname": "Audit Fixture"})
    catalog = deepcopy(CATALOG)
    catalog["mcps"]["device"]["tools"] = [{"name": "exec_command", "inputSchema": {
        "type": "object", "required": ["cmd"], "properties": {"cmd": {"type": "string"}}
    }}]
    with TestClient(app, base_url=ORIGIN) as client:
        for headers in (auth, other):
            assert rpc(client, "/mcp", "initialize", INIT, headers)[0].status_code == 200
        with client.websocket_connect("/ingress/" + device_id,
                                      headers={"Authorization": "Bearer " + credential["token"]}) as socket:
            socket.send_json({"protocol": 1, "agent_id": device_id, "catalog": catalog,
                              "anx": {"features": [AUDIT_FEATURE, WORKSPACE_COMMAND], "version": "0.8.67"}})
            assert socket.receive_json()["method"] == "ready"

            def answer():
                try:
                    while True:
                        item = socket.receive_json()
                        if item.get("method") == "tool_call":
                            socket.send_json({"id": item["id"], "result": {
                                "isError": False, "content": [],
                                "structuredContent": {"exit_code": 0, "output": "not shared"}}})
                except Exception:
                    return

            thread = Thread(target=answer, daemon=True)
            thread.start()

            def call(name, args, headers=auth, error=False):
                res, env = rpc(client, "/mcp", "tools/call", {"name": name, "arguments": args}, headers)
                assert res.status_code == 200
                result = env["result"]
                assert bool(result.get("isError")) == error, result
                return result.get("structuredContent") or {}

            one = call("use_device", {"device_id": device_id})["workspace_id"]
            two = call("use_device", {"device_id": device_id}, headers=other)["workspace_id"]
            open_args = {"action": "open", "task_kind": "maintenance", "device_id": device_id, "workspace_id": one}
            call("active_exec_share", open_args, headers=other, error=True)
            call("active_exec_share", {**open_args, "workspace_id": two}, headers=other, error=True)
            session = call("active_exec_share", open_args)["session_id"]
            call("tooluse", {"tool": "exec_command", "mcp_id": f"{device_id}/device",
                             "workspace_id": one, "arguments": {"cmd": "git --version"}})
            route = "/api/owner/active-exec/" + device_id
            page = "/devices/" + device_id + "/active-exec"
            assert client.get(route).status_code == 401 and client.get(page).status_code == 401
            assert login(client).status_code == 303
            assert client.get("/api/devices").json()["active_exec_shares"] is True
            assert client.get(page).status_code == 200
            assert "/console/owner-exec.js" in client.get(page).text
            assert client.get("/console/owner-exec.js").status_code == 200
            live = client.get(route).json()["sessions"]
            assert live[0]["id"] == session and live[0]["commands"][0]["summary"] == "git --version"
            assert "not shared" not in repr(live)
            assert client.post("/auth/logout", headers={"X-ANX": "1"}).status_code == 204
            assert client.get(route).status_code == 401
            call("active_exec_share", {"action": "close", "device_id": device_id,
                                       "workspace_id": one, "session_id": session})
            assert login(client).status_code == 303
            assert client.get(route).json() == {"sessions": []}
            reopen = call("active_exec_share", open_args)["session_id"]
            assert client.get(route).json()["sessions"][0]["id"] == reopen
            import asyncio
            async def revoke_access():
                verified = await provider.load_access_token(auth["Authorization"].removeprefix("Bearer "))
                await provider.revoke_token(verified)
            asyncio.run(revoke_access())
            assert client.get(route).json() == {"sessions": []}
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_owner_sharing_rejects_static_shared_actor(tmp_path, monkeypatch):
    from agent_nexus.cloud import ConfigError
    config = network_config(tmp_path, monkeypatch)
    config["gateway"] = {"active_exec_shares": {"local-bearer": ["fixture"]}}
    with pytest.raises(ConfigError):
        build_cloud_app(config, tmp_path)
