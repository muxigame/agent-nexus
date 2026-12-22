"""Single-use warm remote tickets, scoped to a live authenticated control link."""

from __future__ import annotations

import asyncio
import time

from .federation import RoutingError


class WarmTickets:
    """Keep the page/socket round trip optimization without reusing a detached link's ticket."""

    FRESH_S = 40.0

    def __init__(self, hub, clock=time.monotonic):
        self.hub = hub
        self.clock = clock
        self.binding: str | None = None
        self.pending: dict[tuple[str, str], asyncio.Future] = {}

    def _current(self) -> str | None:
        binding = self.hub.connection_id if self.hub.available else None
        if binding != self.binding:
            # Each background fetch already observes completion. Do not cancel a
            # caller that has popped a fetch and is waiting for its answer.
            self.pending.clear()
            self.binding = binding
        return binding

    async def fetch(self, device_id: str, service: str) -> dict:
        binding = self._current()
        if binding is None:
            raise RoutingError("the gateway is not connected")
        started = self.clock()
        ticket = await self.hub.call("remote_ticket", {"device_id": device_id, "service": service}, timeout=20)
        if binding != self._current():
            raise RoutingError("the gateway connection changed while requesting a remote ticket")
        return {**ticket, "_at": started}

    def prefetch(self, device_id: str, service: str) -> None:
        binding = self._current()
        key = device_id, service
        if binding is None or key in self.pending:
            return

        async def get():
            if binding != self._current():
                raise RoutingError("the gateway connection changed before requesting a remote ticket")
            return await self.fetch(device_id, service)

        task = asyncio.create_task(get())
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        self.pending[key] = task

    def stash(self, device_id: str, service: str, ticket: str, binding: str | None) -> None:
        if binding is None or binding != self._current():
            return
        future = asyncio.get_running_loop().create_future()
        future.set_result({"ticket": ticket, "server_id": device_id, "_at": self.clock()})
        self.pending[device_id, service] = future

    async def take(self, device_id: str, service: str) -> dict:
        binding = self._current()
        stashed = self.pending.pop((device_id, service), None)
        if stashed is not None:
            try:
                ticket = await stashed
                if binding == self._current() and self.clock() - ticket["_at"] < self.FRESH_S:
                    return ticket
            except Exception:
                pass
        return await self.fetch(device_id, service)
