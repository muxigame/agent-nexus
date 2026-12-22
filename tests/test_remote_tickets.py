"""Control-plane reconnect must not reuse a ticket from a previous attached link."""

import asyncio

import pytest

from agent_nexus import remote_tickets
from agent_nexus.federation import RoutingError


class Hub:
    def __init__(self):
        self.connection_id = "first"
        self.calls = []
        self.wait = asyncio.Event()
        self.wait.set()

    @property
    def available(self):
        return self.connection_id is not None

    async def call(self, operation, arguments, *, timeout):
        assert operation == "remote_ticket" and timeout == 20
        assert self.available
        bound = self.connection_id
        self.calls.append((bound, arguments))
        await self.wait.wait()
        return {"server_id": arguments["device_id"], "ticket": (bound, len(self.calls))}


@pytest.mark.asyncio
async def test_completed_prefetch_is_not_reused_after_reconnect():
    hub = Hub()
    cache = remote_tickets.WarmTickets(hub)
    cache.prefetch("saved-device", "terminal")
    await asyncio.sleep(0)
    hub.connection_id = None
    with pytest.raises(RoutingError, match="not connected"):
        await cache.take("saved-device", "terminal")
    hub.connection_id = "reattached"
    ready = await cache.take("saved-device", "terminal")
    assert ready["ticket"] == ("reattached", 2)
    assert [i[0] for i in hub.calls] == ["first", "reattached"]


@pytest.mark.asyncio
async def test_inflight_prefetch_and_desktop_prepare_dont_cross_binding():
    hub = Hub()
    hub.wait.clear()
    cache = remote_tickets.WarmTickets(hub)
    cache.prefetch("saved-device", "terminal")
    waiter = asyncio.create_task(cache.take("saved-device", "terminal"))
    await asyncio.sleep(0)
    hub.connection_id = "reattached"
    cache.stash("saved-device", "desktop", "old prepared ticket", "first")
    hub.wait.set()
    assert (await waiter)["ticket"] == ("reattached", 2)
    assert (await cache.take("saved-device", "desktop"))["ticket"] == ("reattached", 3)


@pytest.mark.asyncio
async def test_still_attached_tickets_are_fast_single_use_and_time_bounded():
    hub = Hub()
    t = [10.0]
    cache = remote_tickets.WarmTickets(hub, clock=lambda: t[0])
    cache.prefetch("saved-device", "terminal")
    await asyncio.sleep(0)
    assert (await cache.take("saved-device", "terminal"))["ticket"] == ("first", 1)
    assert len(hub.calls) == 1
    assert (await cache.take("saved-device", "terminal"))["ticket"] == ("first", 2)
    cache.stash("saved-device", "desktop", "fresh prepared ticket", "first")
    assert (await cache.take("saved-device", "desktop"))["ticket"] == "fresh prepared ticket"
    cache.stash("saved-device", "desktop", "expired ticket", "first")
    t[0] += cache.FRESH_S
    assert (await cache.take("saved-device", "desktop"))["ticket"] == ("first", 3)
