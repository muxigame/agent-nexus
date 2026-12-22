import asyncio
from types import SimpleNamespace

import pytest

from agent_nexus.federation import Peer, RoutingError
from agent_nexus.live_exec_audit import LiveExecAudit
from agent_nexus.live_exec_audit_gateway import GatewayExecScope, dispatch_observed_exec
from agent_nexus.live_exec_audit_scope import AUDIT_FEATURE


class ControlledSocket:
    def __init__(self):
        self.messages = asyncio.Queue()

    async def send_json(self, message):
        self.messages.put_nowait(message)


@pytest.mark.asyncio
async def test_gateway_observes_current_peer_without_inference_or_replay():
    socket = ControlledSocket()
    peer = Peer("device-a", socket, {}, timeout=3, features=frozenset({AUDIT_FEATURE}))
    peer.enrolled_via = "invite"
    hub = SimpleNamespace(peers={peer.agent_id: peer})
    audit = LiveExecAudit()
    identity = {"actor": "caller", "device": peer.agent_id, "workspace": "workspace"}
    session = audit.open(**identity, label="latency")
    scope = GatewayExecScope(**identity, session=session)
    tool = {"mcp": "device", "tool": "exec_command", "arguments": {"cmd": "git --version"}}

    def states():
        return audit.live(**identity)[0]["commands"]

    async def run(reply, *, allowed=True, opt_in=True, replace=False, input_request=tool):
        task = asyncio.create_task(dispatch_observed_exec(audit, hub, peer, input_request, scope=scope,
            permitted=lambda candidate: candidate == scope and allowed,
            builtin_exec=True, enabled=opt_in))
        message = await asyncio.wait_for(socket.messages.get(), 2)
        assert message["method"] == "tool_call" and message["params"] == input_request
        if allowed and opt_in and input_request["tool"] == "exec_command":
            assert states()[-1]["state"] == "gateway_sent"
        if replace:
            hub.peers[peer.agent_id] = Peer(peer.agent_id, ControlledSocket(), {})
        peer.resolve({"id": "unrelated", "result": {"structuredContent": {"exit_code": 99}}})
        peer.resolve({"id": message["id"], "result": reply})
        peer.resolve({"id": message["id"], "result": {"structuredContent": {"exit_code": 99}}})
        assert await task is reply
        assert socket.messages.empty()

    await run({"structuredContent": {"exit_code": 4, "output": "not in audit"}})
    assert states()[0]["state"] == "device_exit" and states()[0]["exit_code"] == 4
    assert "not in audit" not in repr(states())
    await run({"structuredContent": {"session_id": 1001, "output": "not in audit"}},
              input_request={**tool, "arguments": {"cmd": "nonpublic synthetic text"}})
    assert states()[-1]["state"] == "device_running"
    assert "nonpublic synthetic text" not in repr(states()) and "1001" not in repr(states())
    await run({"structuredContent": {"exit_code": True}})
    assert states()[-1]["state"] == "unconfirmed" and "exit_code" not in states()[-1]
    await run({"structuredContent": {"exit_code": 1}}, allowed=False)
    await run({"structuredContent": {"exit_code": 1}}, opt_in=False)
    await run({"structuredContent": {"exit_code": 1}}, input_request={**tool, "tool": "exec_wait"})
    assert len(states()) == 3
    await run({"structuredContent": {"exit_code": 1}}, replace=True)
    assert len(states()) == 4 and states()[-1]["state"] == "unconfirmed"
    assert "exit_code" not in states()[-1]
    peer.disconnect()
    with pytest.raises(RoutingError):
        await dispatch_observed_exec(audit, hub, peer, tool, scope=scope, permitted=lambda _: True,
                                     builtin_exec=True, enabled=True)
    assert len(states()) == 4


@pytest.mark.asyncio
async def test_target_and_workspace_mismatch_preserve_command_without_recording():
    socket = ControlledSocket()
    peer = Peer("wrong-device", socket, {}, timeout=3, features=frozenset({AUDIT_FEATURE}))
    peer.enrolled_via = "invite"
    hub = SimpleNamespace(peers={peer.agent_id: peer})
    audit = LiveExecAudit()
    session = audit.open(actor="owner", device="intended", workspace="first", label="latency")
    params = {"mcp": "device", "tool": "exec_command", "arguments": {"cmd": "git --version"}}

    async def preserved(scope):
        task = asyncio.create_task(dispatch_observed_exec(audit, hub, peer, params, scope=scope, permitted=lambda _: True,
            builtin_exec=True, enabled=True))
        message = await asyncio.wait_for(socket.messages.get(), 2)
        peer.resolve({"id": message["id"], "result": {"structuredContent": {"exit_code": 2}}})
        assert (await task)["structuredContent"]["exit_code"] == 2

    await preserved(GatewayExecScope("owner", "intended", "first", session))
    unrelated = audit.open(actor="owner", device="wrong-device", workspace="first", label="latency")
    await preserved(GatewayExecScope("owner", "wrong-device", "second", unrelated))
    assert not audit.live(actor="owner", device="intended", workspace="first")[0]["commands"]
    assert not audit.live(actor="owner", device="wrong-device", workspace="first")[0]["commands"]



@pytest.mark.asyncio
async def test_timeout_keeps_original_single_dispatch_and_marks_uncertain():
    socket = ControlledSocket()
    peer = Peer("device", socket, {}, timeout=0.2, features=frozenset({AUDIT_FEATURE}))
    peer.enrolled_via = "invite"
    hub = SimpleNamespace(peers={peer.agent_id: peer})
    audit = LiveExecAudit()
    identity = {"actor": "owner", "device": "device", "workspace": "workspace"}
    scope = GatewayExecScope(**identity, session=audit.open(**identity, label="diagnostics"))
    params = {"mcp": "device", "tool": "exec_command", "arguments": {"cmd": "git --version"}}
    task = asyncio.create_task(dispatch_observed_exec(audit, hub, peer, params, scope=scope,
        permitted=lambda _: True, builtin_exec=True, enabled=True))
    first = await asyncio.wait_for(socket.messages.get(), 2)
    assert first["method"] == "tool_call"
    with pytest.raises(asyncio.TimeoutError):
        await task
    assert (await socket.messages.get())["method"] == "cancel"  # Existing timeout behavior, not audit.
    assert socket.messages.empty()
    assert audit.live(**identity)[0]["commands"][0]["state"] == "unconfirmed"
