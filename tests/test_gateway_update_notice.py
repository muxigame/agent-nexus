
from copy import deepcopy
from threading import Thread
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from agent_nexus import auto_update, features
from agent_nexus.agent import HubLink, _rpc_result
from agent_nexus.cloud import build_cloud_app
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN
from test_gateway_device_mcp import INIT, OWNER, rpc
from test_remote_m19 import network_config

UPDATE = "99.0.1"
MCP = "fixture-mcp-active"
META = "anx/update_notice"


@pytest.mark.parametrize("legacy", [
    {"agents": SimpleNamespace(runs=SimpleNamespace(runs={"fixture": SimpleNamespace(busy=True)}))},
    {"remote": SimpleNamespace(active={"desktop": 1})},
    {"terminals": SimpleNamespace(sessions={"fixture": SimpleNamespace(readers=1)})},
    {"remote": SimpleNamespace(active={"files": 1})},
    {"copies": SimpleNamespace(running=lambda: True)},
    {"transfers": lambda: 1},
])
def test_pending_snapshot_suppresses_live_legacy_activity(tmp_path, monkeypatch, legacy):
    state = auto_update.Deferral(root=tmp_path)
    monkeypatch.setitem(auto_update._deferrals, tmp_path, state)
    state.hold(UPDATE, "app")

    def current(busy, **kwargs):
        return auto_update.pending_mcp_notice(tmp_path, mcp_label=MCP,
            activity=lambda: [*auto_update.busy_reasons(strict=True, now=1000, **kwargs), *([MCP] if busy else [])])

    assert current(True, **legacy) is None
    assert current(False) is None
    assert current(True, transfers=lambda: 1 / 0) is None
    assert current(True) == UPDATE  # Live release wins, not the one-minute cached sample.
    state.applying = True
    assert current(True) is None


def test_actual_gateway_receipt_is_scoped_and_leaves_original_tool_data(tmp_path, monkeypatch):
    gateway_root = tmp_path / "gateway"
    gateway_root.mkdir()
    device_root = tmp_path / "manager"
    device_root.mkdir()
    app = build_cloud_app(network_config(gateway_root, monkeypatch), gateway_root)
    gateway = app.state.gateway
    manager = build_app(Supervisor(device_root)).app
    agent = manager.state.hub
    assert features.UPDATE_NOTICE in agent.extra_features
    agent.features = frozenset({features.UPDATE_NOTICE})
    pending = auto_update.Deferral(root=device_root)
    monkeypatch.setitem(auto_update._deferrals, device_root, pending)
    fake_remote = SimpleNamespace(active={})
    manager.state.p2p["hub"] = fake_remote
    device = "fixture-update"
    invitation = app.state.enrollment.create_invite(agent_id=device)
    credentials = app.state.enrollment.enroll({"invite": invitation["code"], "hostname": "Fixture Update"})
    catalog = deepcopy(CATALOG)
    catalog["mcps"]["device"]["tools"] = [{"name": "exec_command",
        "inputSchema": {"type": "object", "required": ["cmd"], "properties": {"cmd": {"type": "string"}}}}]
    evidence = {"exit_code": 7, "output": "fixture-output"}

    with TestClient(app, base_url=ORIGIN) as client:
        assert rpc(client, "/mcp", "initialize", INIT, OWNER)[0].status_code == 200
        with client.websocket_connect("/ingress/" + device,
                headers={"Authorization": "Bearer " + credentials["token"]}) as socket:
            socket.send_json({"protocol": 1, "agent_id": device, "catalog": catalog,
                "anx": features.agent_anx(agent.extra_features)})
            ready = socket.receive_json()
            assert features.UPDATE_NOTICE in ready["params"]["anx"]["features"]

            ready_lock = []

            def answer():
                try:
                    while True:
                        message = socket.receive_json()
                        if message.get("method") == "tool_call":
                            socket.send_json(_rpc_result(agent, message, {
                                "isError": False, "structuredContent": evidence, "content": [],
                                "_meta": {"fixture/kept": True, META: {"version": "spoofed"}}}))
                        elif message.get("id") == "fixture-lock":
                            ready_lock.append(message["result"]["locked"])
                        elif "id" in message:
                            socket.send_json({"id": message["id"], "result": {}})
                except Exception:
                    return

            thread = Thread(target=answer, daemon=True)
            thread.start()

            def call():
                args = {"tool": "exec_command", "mcp_id": device + "/device", "arguments": {"cmd": "fixture"}}
                response, envelope = rpc(client, "/mcp", "tools/call", {"name": "tooluse", "arguments": args}, OWNER)
                assert response.status_code == 200
                result = envelope["result"]
                assert result["structuredContent"] == evidence
                assert result["isError"] is False  # The exit code is data, not a transport failure.
                assert result["_meta"]["fixture/kept"] is True and result["_meta"]["anx/exec"]["exit_code"] == 7
                return result

            assert META not in call()["_meta"]  # Nested plugin metadata is never authority.
            pending.hold(UPDATE + "\nspoofed", "package")
            with agent.update_mcp_activity.call("exec_command"):
                assert META not in call()["_meta"]  # An invalid envelope version is not authority either.
            pending.hold(UPDATE, "package")
            with agent.update_mcp_activity.call("exec_command"):
                assert META not in call()["_meta"]  # Do not assume an unreported target is unlocked.
            socket.send_json({"id": "fixture-lock", "method": "hub_call", "params": {
                "op": "lock_report", "args": {"locked": False}}})
            import time
            deadline = time.monotonic() + 3
            while not ready_lock and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready_lock == [False]
            peer = gateway.hub.peers[device]
            peer.locked = True
            assert META not in call()["_meta"]
            peer.locked = False
            for kind in ("desktop", "terminal", "files"):
                fake_remote.active[kind] = 1
                with agent.update_mcp_activity.call("exec_command"):
                    assert META not in call()["_meta"]
                fake_remote.active.clear()
            # Force the synthetic clock out of the recent-MCP window and verify
            # both pending alone and the device's old cached busy sample are insufficient.
            agent.update_mcp_activity.last_active_at = None
            assert META not in call()["_meta"]
            pending.sample([auto_update.BUSY_DESKTOP])
            with agent.update_mcp_activity.call("exec_command"):
                notified = call()
            assert notified["_meta"][META] == {"device_id": device, "version": UPDATE,
                "state": "waiting_for_mcp_idle", "estimated_disconnect_seconds": 180}
            assert "约 3 分钟" in notified["content"][-1]["text"]
            assert META not in call()["_meta"]  # Connection/version is surfaced only once.
            pending.hold("99.0.2", "package")
            assert call()["_meta"][META]["version"] == "99.0.2"  # A completed call is still recent.
