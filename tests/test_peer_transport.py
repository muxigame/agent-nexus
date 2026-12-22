"""Real TLS sockets, with managed device MCP calls isolated by fixtures."""
from __future__ import annotations

import asyncio

import pytest

from agent_nexus import peer_transport as wire
from agent_nexus import peer_trust as trust


def test_join_refresh_invoke_revocation_and_non_compatibility(tmp_path):
    async def scenario():
        a, b = trust.PeerStore(tmp_path / "a"), trust.PeerStore(tmp_path / "b")
        ca, cb, calls = [], [], []
        locked = False

        async def target(service):
            calls.append(service)
            return {"service": service}

        p = wire.PeerService(a, target, contacts=lambda: ca, locked=lambda: locked)
        q = wire.PeerService(b, target, contacts=lambda: cb)
        try:
            ah, ap = await p.start()
            bh, bp = await q.start()
            ca.append(f"anx+tls://{ah}:{ap}")
            cb.append(f"anx+tls://{bh}:{bp}")
            network = await asyncio.to_thread(a.create)
            aid, bid = trust.peer_id(a.identity()), trust.peer_id(b.identity())
            invite = a.invite(network, ca)
            assert await q.join(invite) == network
            with pytest.raises(trust.PeerError, match="not completed"):
                await q.call(network, aid, "mcp.device_info")
            assert calls == []
            a.grant(network, bid, ["mcp.device_info"])
            b.grant(network, aid, ["mcp.device_time"])
            assert await q.call(network, aid, "mcp.device_info") == {"service": "mcp.device_info"}
            assert await p.call(network, bid, "mcp.device_time") == {"service": "mcp.device_time"}
            with pytest.raises(trust.PeerError, match="unsupported"):
                await q.call(network, aid, "mcp.exec_command")
            locked = True
            with pytest.raises(trust.PeerError, match="not completed"):
                await q.call(network, aid, "mcp.device_info")
            locked = False
            a.revoke(network, bid)
            with pytest.raises(trust.PeerError, match="not completed"):
                await q.call(network, aid, "mcp.device_info")
            assert calls == ["mcp.device_info", "mcp.device_time"]
            assert not (tmp_path / "a" / ".anx" / "cloud.json").exists()
        finally:
            await q.stop()
            await p.stop()

    asyncio.run(scenario())


def test_wrong_peer_certificate_fails_before_credentials(tmp_path):
    async def scenario():
        a, b, c = (trust.PeerStore(tmp_path / n) for n in ("a", "b", "c"))

        async def rejected(_service):
            pytest.fail("untrusted peer reached the tool")

        p = wire.PeerService(c, rejected)
        q = wire.PeerService(b, rejected)
        try:
            ch, cp = await p.start()
            invite = a.invite(a.create(), [f"anx+tls://{ch}:{cp}"])
            with pytest.raises(trust.PeerError, match="no authenticated route"):
                await q.join(invite)
            assert not b.status()["networks"]
            assert not c.status()["networks"]
        finally:
            await p.stop()
    asyncio.run(scenario())
