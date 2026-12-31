"""HubLink.wait_available: P2P requests ride out a short gateway reconnect."""
import asyncio

from agent_nexus import features
from agent_nexus.agent import HubLink



async def _noop_send(message):
    return None


def test_wait_available_returns_at_once_when_attached():
    async def run():
        hub = HubLink()
        hub.attach(_noop_send, features.gateway_anx("gw"))
        return await hub.wait_available(0.01)
    assert asyncio.run(run()) is True


def test_wait_available_rides_out_a_reconnect():
    async def run():
        hub = HubLink()
        hub.attach(_noop_send, features.gateway_anx("gw"))
        hub.detach()
        assert not hub.available

        async def reconnect():
            await asyncio.sleep(0.05)
            hub.attach(_noop_send, features.gateway_anx("gw"))
        task = asyncio.create_task(reconnect())
        ok = await hub.wait_available(2)
        await task
        return ok
    assert asyncio.run(run()) is True


def test_wait_available_gives_up_after_timeout():
    async def run():
        hub = HubLink()
        return await hub.wait_available(0.05)
    assert asyncio.run(run()) is False


def test_the_gateway_id_outlives_the_connection_but_not_the_enrollment():
    hub = HubLink()
    attach = lambda origin, me: hub.attach(_noop_send, features.gateway_anx("gw"), url=origin, agent_id=me)  # noqa: E731
    assert hub.gateway_id is None
    attach("wss://hub.example", "pc")
    first, connection = hub.gateway_id, hub.connection_id
    hub.detach()
    assert hub.connection_id is None and hub.gateway_id == first
    attach("wss://hub.example", "pc")
    assert hub.gateway_id == first and hub.connection_id != connection
    for origin, me in (("wss://hub.example", "other"), ("wss://other.example", "pc")):
        attach(origin, me)
        assert hub.gateway_id != first
    hub.forget()
    assert hub.gateway_id is None and not hub.available


def test_a_restarting_gateway_is_told_from_a_broken_line(monkeypatch):
    from types import SimpleNamespace

    from websockets.exceptions import ConnectionClosedError, InvalidStatus
    from websockets.frames import Close

    from agent_nexus import agent

    clock = [1000.0]
    monkeypatch.setattr(agent, "time", SimpleNamespace(time=lambda: clock[0]))
    status = {}
    agent._note_outage(status, ConnectionClosedError(None, None))
    assert status == {"down_since": 1000.0, "updating": False} and agent._retry_pause(status, 16) == 16
    for gone in (ConnectionClosedError(Close(1012, "service restart"), None),
                 InvalidStatus(SimpleNamespace(status_code=502))):
        status = {}
        agent._note_outage(status, gone)
        assert status["updating"] and agent._retry_pause(status, 16) == agent.GATEWAY_UPDATE_RETRY_S
        assert agent._retry_pause(status, 1) == 1
    clock[0] += 30  # whatever the attempts meanwhile run into, it is still that update
    agent._note_outage(status, OSError())
    assert status["updating"] and status["down_since"] == 1000.0
    clock[0] += agent.GATEWAY_UPDATE_S  # but an update does not last this long
    agent._note_outage(status, InvalidStatus(SimpleNamespace(status_code=502)))
    assert not status["updating"]
    denied = {}
    agent._note_outage(denied, InvalidStatus(SimpleNamespace(status_code=401)))
    assert not denied["updating"]
