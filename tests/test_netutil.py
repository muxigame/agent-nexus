"""Outbound sockets race IPv6 and IPv4 (agent_nexus/netutil.py): a fake-IP proxy's unrouted IPv6 answer
must not cost a whole open_timeout per attempt."""
import asyncio
import socket
import sys

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from agent_nexus.netutil import HAPPY_EYEBALLS


def _first_address_hangs(monkeypatch, options):
    async def main():
        # a listener that never accepts stands in for the black-holed fake IPv6: its first address hangs
        hole = socket.socket()
        hole.bind(("127.0.0.1", 0))
        hole.listen(0)
        filler = socket.create_connection(hole.getsockname())  # fills the backlog: later connects stall
        async with serve(lambda ws: ws.send("hi"), "127.0.0.1", 0) as server:
            good = server.sockets[0].getsockname()[1]
            loop = asyncio.get_running_loop()

            async def addresses(host, port, *args, **kwargs):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", hole.getsockname()),  # never completes
                        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", good))]

            monkeypatch.setattr(loop, "getaddrinfo", addresses)
            async with connect(f"ws://gateway.test:{good}", proxy=None, open_timeout=3, **options) as ws:
                assert await ws.recv() == "hi"
        filler.close()
        hole.close()

    asyncio.run(asyncio.wait_for(main(), 6))


def test_happy_eyeballs_skips_an_address_that_never_answers(monkeypatch):
    _first_address_hangs(monkeypatch, HAPPY_EYEBALLS)


# Linux drops SYNs to a full backlog (the connect hangs, as at a black-holed address); Windows and macOS refuse it
@pytest.mark.skipif(sys.platform != "linux", reason="a full backlog hangs only on Linux")
def test_without_it_the_hanging_address_costs_the_whole_timeout(monkeypatch):
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        _first_address_hangs(monkeypatch, {})


def test_every_long_lived_client_socket_races_the_address_families():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "agent_nexus"
    for name in ("agent.py", "remote.py", "term_cli.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "**HAPPY_EYEBALLS" in text, name
    assert HAPPY_EYEBALLS["happy_eyeballs_delay"] <= 0.3
