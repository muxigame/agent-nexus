"""Route latency control: delayed fixture only, no network scanning or live peers."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

import pytest

from agent_nexus.peer_transport import PeerService
from agent_nexus.peer_trust import PeerError

DIRECT = ["anx+tls://old.invalid:1234", "anx+tls://healthy.invalid:1234"]


def test_staggered_route_setup_cancels_loser_and_sends_once(monkeypatch):
    async def scenario():
        service = PeerService(None, None)
        exchanges = []
        cancelled = asyncio.Event()

        @asynccontextmanager
        async def dial(url, target):
            if url == DIRECT[0]:
                try:
                    await asyncio.sleep(1.05)
                    raise TimeoutError
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            await asyncio.sleep(0.02)
            yield None, url

        async def exchange(_, writer, network, target, action, data):
            exchanges.append(writer)
            raise PeerError("simulated remote refusal")

        monkeypatch.setattr(service, "connect", dial)
        monkeypatch.setattr(service, "_exchange", exchange)
        started = time.perf_counter()
        for url in DIRECT:  # original sequential route setup, same timing inputs
            try:
                async with dial(url, "target"):
                    break
            except TimeoutError:
                continue
        sequential = time.perf_counter() - started
        started = time.perf_counter()
        with pytest.raises(PeerError, match="peer request not completed"):
            await service._request("test", "target", DIRECT, "call", {"service": "fixture"})
        raced = time.perf_counter() - started
        print(f"synthetic stale-first contact: sequential {sequential * 1000:.0f}ms; staggered {raced * 1000:.0f}ms")
        assert cancelled.is_set()
        assert raced < sequential / 2
        assert exchanges == [DIRECT[1]]

    asyncio.run(scenario())


def test_stop_cancels_setup_before_request(monkeypatch):
    async def scenario():
        service = PeerService(None, None)
        opened = asyncio.Event()
        cancelled = asyncio.Event()
        invoked = []

        @asynccontextmanager
        async def dial(_url, _target):
            try:
                opened.set()
                await asyncio.sleep(5)
                yield None, None
            finally:
                cancelled.set()

        async def exchange(*args):
            invoked.append(args)

        monkeypatch.setattr(service, "connect", dial)
        monkeypatch.setattr(service, "_exchange", exchange)
        task = asyncio.create_task(service._request("test", "target", DIRECT, "call", {}))
        await opened.wait()
        await asyncio.wait_for(service.stop(), 1)
        with pytest.raises(PeerError, match="no authenticated route"):
            await asyncio.wait_for(task, 1)
        assert cancelled.is_set() and not service.dialing and not invoked

    asyncio.run(scenario())



def test_definite_failure_does_not_wait_out_the_backup_stagger(monkeypatch):
    from agent_nexus import peer_transport

    async def scenario():
        service = PeerService(None, None)
        dialed = []
        exchanged = []

        @asynccontextmanager
        async def dial(url, _target):
            dialed.append(url)
            if url == DIRECT[0]:
                raise ConnectionRefusedError("test listener turned off")
            yield None, url

        async def exchange(_reader, writer, *_args):
            exchanged.append(writer)
            return "fixture-ok"

        monkeypatch.setattr(peer_transport, "ROUTE_STAGGER", 45)
        monkeypatch.setattr(service, "connect", dial)
        monkeypatch.setattr(service, "_exchange", exchange)
        result = await asyncio.wait_for(service._request("test", "target", DIRECT, "call", {}), 1)
        assert result == "fixture-ok"
        assert dialed == DIRECT and exchanged == [DIRECT[1]]

    asyncio.run(scenario())
