"""The lane's UDP forwarder on cloud relays (relay-udp/1, udp_relay.py): BIND auth, sid routing, rebinding,
limits, scope; the allocation through the gateway; a lane that starts on the relay and moves to a direct
pair mid-stream without losing a frame."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest
from lane_harness import Pair, loopback_aliases
from net_impair import Impairment, UdpImpairProxy

from agent_nexus import lane
from agent_nexus import lane_punch as lp
from agent_nexus import lane_wire as lw
from agent_nexus import udp_relay as ur
from agent_nexus.federation import Peer, RoutingError

aliases = pytest.mark.skipif(not loopback_aliases(), reason="needs 127.0.0.2/3 (Linux loopback)")

HOST_IP, VIEWER_IP = "198.51.100.10", "203.0.113.20"
HOST, VIEWER = (HOST_IP, 4000), (VIEWER_IP, 5000)
NOW, UNIX = 100.0, 1_800_000_000


def scope(host=(HOST_IP,), viewer=(VIEWER_IP,)):
    return ur.clean_scope({"host": list(host), "viewer": list(viewer)})


def media(sid: int, direction: int, pseq: int = 0, size: int = 200) -> bytes:
    """A lane packet as the relay sees it (sealed under a key it does not have: it only reads the header)."""
    return lw.HEADER.pack(lw.MAGIC | lw.MEDIA, direction, sid, pseq) + bytes(size)


def bound(core: ur.RelayCore, alloc, sid=7, now=NOW):
    assert core.on_datagram(lw.pack_bind(alloc.key, sid, lw.H2V, UNIX + 30), HOST, now, UNIX) == []
    assert core.on_datagram(lw.pack_bind(alloc.key, sid, lw.V2H, UNIX + 30), VIEWER, now, UNIX) == []
    return alloc


# --------------------------------------------------------------------------- the core (pure)

def test_bind_auth_expired_forged_and_far_future_binds_are_refused():
    core = ur.RelayCore()
    alloc = core.allocate(scope(), NOW)
    other_key = bytes(32)
    refused = [
        lw.pack_bind(alloc.key, 7, lw.H2V, UNIX - 1),                      # expired
        lw.pack_bind(other_key, 7, lw.H2V, UNIX + 30),                     # forged (another key)
        lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + ur.EXPIRY_AHEAD_MAX + 5),  # a token for too long
        lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + 30)[:-1] + b"\0",        # one byte off
    ]
    for packet in refused:
        assert core.on_datagram(packet, HOST, NOW, UNIX) == []
    assert alloc.sid is None and alloc.bound == {}
    assert core.stats["refused_binds"] == len(refused)
    # nothing is forwarded for an unbound sid, and junk gets no answer either
    assert core.on_datagram(media(7, lw.H2V), HOST, NOW, UNIX) == []
    assert core.on_datagram(b"\xff" * 40, HOST, NOW, UNIX) == []
    assert core.on_datagram(b"MUXI-REFLECT/1 x", HOST, NOW, UNIX) == []
    bound(core, alloc)
    assert alloc.sid == 7 and alloc.bound == {lw.H2V: HOST, lw.V2H: VIEWER}


def test_a_bind_from_outside_the_scope_is_refused():
    core = ur.RelayCore()
    alloc = core.allocate(scope(), NOW)
    stranger = ("192.0.2.66", 4000)
    assert core.on_datagram(lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + 30), stranger, NOW, UNIX) == []
    # the viewer's address is not the host's either: roles are scoped separately
    assert core.on_datagram(lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + 30), VIEWER, NOW, UNIX) == []
    assert alloc.bound == {}
    assert ur.clean_scope({"host": ["198.51.100.1"], "viewer": []}) is None  # nobody could bind
    assert ur.clean_scope({"host": ["nope", 5, "0.0.0.0"], "viewer": ["192.0.2.4"]}) is None
    assert ur.clean_scope({"host": ["::ffff:198.51.100.1"], "viewer": ["192.0.2.4"]})[lw.H2V] == {"198.51.100.1"}
    assert ur.clean_scope("x") is None


def test_packets_are_routed_by_sid_between_the_bound_addresses_only():
    core = ur.RelayCore()
    a = bound(core, core.allocate(scope(), NOW), sid=7)
    host2, viewer2 = ("198.51.100.11", 4100), ("203.0.113.21", 5100)
    b = core.allocate(scope((host2[0],), (viewer2[0],)), NOW)
    core.on_datagram(lw.pack_bind(b.key, 8, lw.H2V, UNIX + 30), host2, NOW, UNIX)
    core.on_datagram(lw.pack_bind(b.key, 8, lw.V2H, UNIX + 30), viewer2, NOW, UNIX)
    assert core.on_datagram(media(7, lw.H2V, 1), HOST, NOW, UNIX) == [(media(7, lw.H2V, 1), VIEWER)]
    assert core.on_datagram(media(7, lw.V2H, 1), VIEWER, NOW, UNIX) == [(media(7, lw.V2H, 1), HOST)]
    assert core.on_datagram(media(8, lw.H2V, 1), host2, NOW, UNIX) == [(media(8, lw.H2V, 1), viewer2)]
    # the wrong source for the direction, another lane's source, an unknown sid: dropped
    assert core.on_datagram(media(7, lw.H2V), VIEWER, NOW, UNIX) == []
    assert core.on_datagram(media(7, lw.H2V), host2, NOW, UNIX) == []
    assert core.on_datagram(media(9, lw.H2V), HOST, NOW, UNIX) == []
    # another allocation cannot take a sid that is bound (even from an address in its own scope)
    assert core.on_datagram(lw.pack_bind(b.key, 7, lw.H2V, UNIX + 30), host2, NOW, UNIX) == []
    assert a.bound[lw.H2V] == HOST and core.by_sid[7] is a
    assert core.summary()["lanes"] == 2 and a.forwarded == 2


def test_rebinding_from_a_new_port_moves_the_route():
    core = ur.RelayCore()
    alloc = bound(core, core.allocate(scope(), NOW))
    moved = (HOST_IP, 4999)  # the host's NAT gave it another port
    assert core.on_datagram(media(7, lw.H2V), moved, NOW, UNIX) == []  # not before it binds again
    # the BIND already taken, replayed from another port of the same address, moves nothing
    core.on_datagram(lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + 30), moved, NOW + 1, UNIX)
    assert alloc.bound[lw.H2V] == HOST
    # a later one (the end binds again after its NAT moved) does
    core.on_datagram(lw.pack_bind(alloc.key, 7, lw.H2V, UNIX + 31), moved, NOW + 1, UNIX)
    assert core.on_datagram(media(7, lw.H2V), moved, NOW + 1, UNIX) == [(media(7, lw.H2V), VIEWER)]
    assert core.on_datagram(media(7, lw.V2H), VIEWER, NOW + 1, UNIX) == [(media(7, lw.V2H), moved)]
    assert core.on_datagram(media(7, lw.H2V), HOST, NOW + 1, UNIX) == []  # the old port is gone
    # a new negotiation (another sid) on the same allocation starts over
    core.on_datagram(lw.pack_bind(alloc.key, 11, lw.H2V, UNIX + 30), HOST, NOW + 2, UNIX)
    assert alloc.sid == 11 and alloc.bound == {lw.H2V: HOST} and 7 not in core.by_sid
    # the same BIND again from the bound address only refreshes it
    core.on_datagram(lw.pack_bind(alloc.key, 11, lw.H2V, UNIX + 30), HOST, NOW + 3, UNIX)
    assert alloc.bound == {lw.H2V: HOST} and alloc.last == NOW + 3


def test_the_rate_caps_drop_what_is_over():
    core = ur.RelayCore(rate_pps=1000, rate_bps=8_000_000)
    alloc = bound(core, core.allocate(scope(), NOW))
    burst = int(1000 * ur.BURST)
    sent = [core.on_datagram(media(7, lw.H2V, i, 100), HOST, NOW, UNIX) for i in range(burst + 50)]
    assert sum(1 for s in sent if s) == burst  # the bucket holds BURST seconds of packets
    assert alloc.dropped == 50
    assert core.on_datagram(media(7, lw.H2V, 9999, 100), HOST, NOW + 0.01, UNIX)  # refilled: 10 more
    # bytes: 8 Mbit/s holds 250 kB; 1150-byte packets run out of bytes before packets
    core2 = ur.RelayCore(rate_pps=100_000, rate_bps=8_000_000)
    alloc2 = bound(core2, core2.allocate(scope(), NOW))
    ok = sum(1 for i in range(400) if core2.on_datagram(media(7, lw.H2V, i, 1150), HOST, NOW, UNIX))
    assert ok == int(8_000_000 / 8 * ur.BURST) // (1150 + lw.HEADER_LEN) and alloc2.dropped == 400 - ok
    assert ur.RATE_BPS == 40_000_000 and ur.RATE_PPS == 5000


def test_idle_allocations_expire_and_the_global_cap_holds():
    core = ur.RelayCore(max_allocs=2, idle_ttl=30)
    a = bound(core, core.allocate(scope(), NOW))
    b = core.allocate(scope(), NOW)
    with pytest.raises(ur.RelayFull):
        core.allocate(scope(), NOW + 1)
    core.on_datagram(media(7, lw.H2V), HOST, NOW + 20, UNIX)  # a keeps forwarding, b was never bound
    assert core.expire(NOW + 31) == 1 and b.id not in core.allocs and a.id in core.allocs
    c = core.allocate(scope(), NOW + 31)  # room again
    assert core.expire(NOW + 31 + ur.UNBOUND_TTL) == 1 and c.id not in core.allocs  # never bound: gone soon
    assert core.expire(NOW + 51) == 1 and 7 not in core.by_sid  # a idle for 30 s
    assert core.on_datagram(media(7, lw.H2V), HOST, NOW + 52, UNIX) == []


def test_binds_for_unknown_sids_are_rate_limited():
    core = ur.RelayCore()
    alloc = core.allocate(scope(), NOW)
    for i in range(ur.UNKNOWN_BINDS_PER_S + 50):
        core.on_datagram(lw.pack_bind(bytes(32), 1000 + i, lw.H2V, UNIX + 30), HOST, NOW, UNIX)
    assert core.stats["refused_binds"] == ur.UNKNOWN_BINDS_PER_S + 50
    assert core.unknown[HOST_IP][0] < 1  # the last 50 cost no HMAC at all
    # the budget is the source's own: the viewer's first BIND still gets through
    core.on_datagram(lw.pack_bind(alloc.key, 7, lw.V2H, UNIX + 30), VIEWER, NOW, UNIX)
    assert alloc.bound == {lw.V2H: VIEWER}


def test_a_flood_from_outside_every_scope_costs_nothing_and_blocks_nobody():
    core = ur.RelayCore()
    alloc = core.allocate(scope(), NOW)
    for i in range(5000):  # random sids from an address no allocation is scoped to
        core.on_datagram(lw.pack_bind(bytes(32), 1000 + i, lw.H2V, UNIX + 30), ("192.0.2.66", 1000 + i), NOW, UNIX)
    assert core.unknown == {}  # refused before any budget (or HMAC) was spent
    bound(core, alloc)
    assert alloc.bound == {lw.H2V: HOST, lw.V2H: VIEWER}


def test_unbound_allocations_go_soon_and_one_caller_holds_a_few():
    core = ur.RelayCore()
    mine = [core.allocate(scope(), NOW, owner="dev-a") for _ in range(ur.PER_OWNER)]
    with pytest.raises(ur.RelayFull):
        core.allocate(scope(), NOW, owner="dev-a")
    core.allocate(scope(), NOW, owner="dev-b")  # another caller is not held up
    bound(core, mine[0])
    assert core.expire(NOW + ur.UNBOUND_TTL) == ur.PER_OWNER  # every unbound one, not the bound one
    assert mine[0].id in core.allocs
    core.allocate(scope(), NOW + ur.UNBOUND_TTL, owner="dev-a")


# --------------------------------------------------------------------------- the forwarder on a socket

def test_allocate_needs_a_public_address_and_a_scope():
    async def scenario():
        relay = await ur.UdpRelay.start("127.0.0.1", 0)
        try:
            with pytest.raises(LookupError):
                relay.allocate({"host": ["127.0.0.1"], "viewer": ["127.0.0.1"]})
            relay.public = ("127.0.0.1", relay.port)
            with pytest.raises(ValueError):
                relay.allocate({"host": ["127.0.0.1"]})
            got = relay.allocate({"host": ["127.0.0.1"], "viewer": ["127.0.0.1"]})
            assert got["ip"] == "127.0.0.1" and got["port"] == relay.port and got["ttl"] == 30
            assert len(base64.b64decode(got["key"])) == 32
            assert lp.parse_relay(got) == lp.Relay("127.0.0.1", relay.port, base64.b64decode(got["key"]))
        finally:
            relay.close()

    asyncio.run(scenario())


def test_discover_offers_only_a_port_preserving_mapping():
    class Reflector(asyncio.DatagramProtocol):
        def __init__(self, port_shift):
            self.port_shift = port_shift

        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            nonce = data.split(b" ", 1)[1].decode()
            self.transport.sendto(json.dumps({"nonce": nonce, "ip": "198.51.100.9",
                                              "port": addr[1] + self.port_shift}).encode(), addr)

    async def scenario(shift, local):
        loop = asyncio.get_running_loop()
        relay = await ur.UdpRelay.start("127.0.0.1", 0)
        transports = []
        try:
            for port in lp.REFLECTOR_PORTS:
                try:
                    transport, _ = await loop.create_datagram_endpoint(lambda: Reflector(shift),
                                                                       local_addr=("127.0.0.1", port))
                except OSError:
                    pytest.skip("reflector ports in use")
                transports.append(transport)
            return await relay.discover(["127.0.0.1"], local_ips=local), relay.on_public_interface, relay.port
        finally:
            relay.close()
            for transport in transports:
                transport.close()

    public, on_iface, port = asyncio.run(scenario(0, ["198.51.100.9"]))
    assert public == ("198.51.100.9", port) and on_iface
    assert asyncio.run(scenario(7, []))[0] is None  # a NAT that changes the port: not offered


def test_lane_message_relay_parsing():
    key = base64.b64encode(bytes(range(32))).decode()
    assert lp.parse_relay({"ip": "198.51.100.1", "port": 45760, "key": key}).addr == ("198.51.100.1", 45760)
    for bad in ({"ip": "2001:db8::1", "port": 1, "key": key}, {"ip": "0.0.0.0", "port": 1, "key": key},
                {"ip": "198.51.100.1", "port": 0, "key": key}, {"ip": "198.51.100.1", "port": True, "key": key},
                {"ip": "198.51.100.1", "port": 1, "key": "AAAA"}, {"ip": "198.51.100.1", "port": 1, "key": "!!"},
                {"ip": "x", "port": 1, "key": key}, None, "x"):
        assert lp.parse_relay(bad) is None


class ImpairedRelay(ur.UdpRelay):
    """The forwarder with loss and delay on what it sends (the relay's own links)."""

    impair: Impairment = None

    def received(self, data, addr):
        if data[:1] == b"{":
            return super().received(data, addr)
        loop = asyncio.get_running_loop()
        for packet, dest in self.core.on_datagram(data, addr, time.monotonic()):
            now = loop.time()
            for when in self.impair.schedule(len(packet), now):
                loop.call_later(max(0.0, when - now), self._out, packet, dest)

    def _out(self, packet, dest):
        if not self.transport.is_closing():
            self.transport.sendto(packet, dest)


@aliases
def test_a_lane_over_an_impaired_relay_moves_to_direct_mid_stream_without_losing_a_frame(monkeypatch):
    """The host's only direct candidate is blackholed (a symmetric NAT, say): the lane starts on the relay
    (2% loss and 20 ms on what it forwards), carries video, and when the direct path opens the viewer's recheck finds it
    and moves the lane there -- pseq continuing, every frame arriving -- and the relay is released."""
    monkeypatch.setattr(lane, "RELAY_RELEASE", 0.5)

    async def scenario():
        pair = Pair()
        proxy = relay = None
        try:
            await pair.open()
            relay = await ImpairedRelay.start("127.0.0.1", 0)
            relay.impair = Impairment(3, loss=0.02, delay=0.02)
            relay.public = ("127.0.0.1", relay.port)
            proxy = await UdpImpairProxy.start(("127.0.0.3", 0), ("127.0.0.1", pair.host_ep.port))
            proxy.blackhole = True
            allocations = []

            async def relay_fn():
                got = relay.allocate({"host": ["127.0.0.1"], "viewer": ["127.0.0.1"]})
                allocations.append(got)
                return got
            await pair.start(lambda port: [lp.Candidate("host", "127.0.0.3", proxy.addr[1], 4300)],
                             relay_fn=relay_fn)
            await pair.until(lambda: pair.host.usable, 4.0)
            hello = next(m for side, m in pair.messages if side == "viewer" and m.get("t") == "lane-hello")
            offer = next(m for side, m in pair.messages if side == "host" and m.get("t") == "lane-offer")
            assert hello["relay"]["port"] == relay.port and hello["cands"][-1][0] == "relay"
            assert offer["relay"] == 1 and offer["cands"][-1] == ["relay", "127.0.0.1", relay.port, 1000]
            assert pair.uses() == [1], "the relay pair first"
            assert pair.viewer.link.on_relay and pair.host.link.on_relay
            await pair.until(lambda: len(pair.received) > 40, 4.0)
            assert relay.core.summary()["lanes"] == 1 and relay.core.stats["forwarded"] > 40
            relay.impair.loss = 0.0  # the frames in flight at the switch are not lost on the way (still 20 ms)
            await asyncio.sleep(0.2)
            before = len(pair.received)
            proxy.blackhole = False
            pair.viewer.recheck()  # what the direct tunnel getting through does (web.migrate_desktops)
            await pair.until(lambda: pair.uses() == [1, 0], 1.0)
            await pair.until(lambda: pair.host.link.pair == 0, 1.0)
            count = len(pair.received)
            await pair.until(lambda: len(pair.received) > count + 40, 3.0)
            await pair.until(lambda: pair.viewer.link.relay_released and pair.host.link.relay_released, 2.0)
            forwarded = relay.core.stats["forwarded"]
            await asyncio.sleep(0.3)
            assert relay.core.stats["forwarded"] - forwarded <= 2, "nothing goes through the relay any more"
            pair.check_frames()
            assert pair.received[0].key
            numbers = [f.frame for f in pair.received[before - 1:]]
            assert numbers == list(range(numbers[0], numbers[0] + len(numbers))), "no frame lost in the switch"
            assert len(allocations) == 1
            assert pair.viewer.link.summary()["relay"] == "released"
        finally:
            await pair.close()
            for item in (proxy, relay):
                if item is not None:
                    item.close()

    asyncio.run(scenario())


def test_an_older_host_ignores_the_relay_and_nobody_binds_there():
    """A host without relay support drops the hello's ``relay``: its offer has no ``relay``, so the viewer
    does not bind either, and the lane runs on the direct pair as before."""

    async def scenario():
        pair = Pair()
        relay = None
        try:
            await pair.open()
            relay = await ur.UdpRelay.start("127.0.0.1", 0)
            relay.public = ("127.0.0.1", relay.port)

            async def relay_fn():
                return relay.allocate({"host": ["127.0.0.1"], "viewer": ["127.0.0.1"]})

            def old_host(message):
                message.pop("relay", None)
                return message
            await pair.start(lambda port: [lp.Candidate("host", "127.0.0.1", port, 4100)], relay_fn=relay_fn,
                             to_host_filter=old_host)
            await pair.until(lambda: pair.host.usable, 4.0)
            offer = next(m for side, m in pair.messages if side == "host" and m.get("t") == "lane-offer")
            assert "relay" not in offer and all(c[0] != "relay" for c in offer["cands"])
            assert pair.viewer.link.relay is None and pair.host.link.relay is None
            await asyncio.sleep(0.2)
            assert relay.core.stats["binds"] == 0 and relay.core.summary()["lanes"] == 0
        finally:
            await pair.close()
            if relay is not None:
                relay.close()

    asyncio.run(scenario())


def test_the_viewer_says_hello_without_a_relay_when_the_allocation_fails(monkeypatch):
    monkeypatch.setattr(lane, "RELAY_WAIT", 0.2)

    async def scenario():
        sent = []

        async def gather_fn(endpoint, mode, reflectors):
            return [lp.Candidate("host", "127.0.0.1", 9, 4100)]

        async def failing():
            raise RoutingError("no_udp")

        async def slow():
            await asyncio.sleep(5)

        for fn, mode in ((failing, "on"), (slow, "on"), (None, "on")):
            viewer = lane.ViewerLane(mode, bytes(32), sent.append, endpoint=SimpleNamespace(), gather_fn=gather_fn,
                                     relay_fn=fn)
            await viewer._hello()
            viewer.close()
            assert "relay" not in sent[-1] and [c[0] for c in sent[-1]["cands"]] == ["host"]
        called = []

        async def never():
            called.append(1)
            return {"ip": "198.51.100.1", "port": 1, "key": base64.b64encode(bytes(32)).decode()}
        viewer = lane.ViewerLane("lan", bytes(32), sent.append, endpoint=SimpleNamespace(), gather_fn=gather_fn,
                                 relay_fn=never)
        await viewer._hello()
        viewer.close()
        assert not called and "relay" not in sent[-1]  # lan mode: never through a relay

    asyncio.run(scenario())


def test_a_host_in_lan_mode_ignores_a_relay():
    async def scenario():
        sent = []
        key = base64.b64encode(bytes(range(32))).decode()

        async def gather_fn(endpoint, mode, reflectors):
            return [lp.Candidate("host", "192.168.1.5", 4000, 4100)]
        host = lane.HostLane({"digest": "00" * 32, "mode": "lan"}, sent.append, endpoint=SimpleNamespace(
            register=lambda *a: None, unregister=lambda *a: None, sendto=lambda *a: None), gather_fn=gather_fn)
        _, public = lw.keypair()
        await host.on_message({"t": "lane-hello", "gen": 1, "pub": base64.b64encode(public).decode(), "mode": "on",
                               "cands": [["host", "192.168.1.9", 5000, 4100]],
                               "relay": {"ip": "198.51.100.1", "port": 45760, "key": key}})
        assert sent[-1]["t"] == "lane-offer" and "relay" not in sent[-1]
        assert host.link.relay is None
        host.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- the gateway's allocation

def _gateway(tmp_path, peers, *, refuse=None, tier="cloud", ips=None):
    from agent_nexus.p2p_gateway import P2PGateway
    hub = SimpleNamespace(peers={p.agent_id: p for p in peers})
    gateway = P2PGateway({"public_url": "https://gw.example"}, tmp_path, hub=hub, store=None,
                         device_credential=None, owner=None)
    gateway.relay_check = lambda relay_id, caller: refuse
    gateway.relay_tier_of = lambda relay_id: tier
    known = ips if ips is not None else {"viewer": ["203.0.113.20"], "host": ["198.51.100.10"]}
    gateway.scope_ips = lambda peer: known.get(peer.agent_id, [])
    return gateway


def _relay_peer(calls, udp=True):
    peer = Peer(agent_id="relay", socket=None, catalog={}, features=frozenset({"relay/2", ur.FEATURE}))
    peer.relay_facts = {"mode": "auto", "udp": {"ip": "198.51.100.99", "port": 45760}} if udp else {"mode": "auto"}

    async def call(method, params):
        calls.append((method, params))
        return {"ip": "198.51.100.99", "port": 45760, "key": "k" * 44, "ttl": 30, "alloc": "a1"}
    peer.call = call
    return peer


def test_the_gateway_allocates_over_the_relays_link_scoped_to_both_devices(tmp_path):
    calls = []
    viewer = Peer(agent_id="viewer", socket=None, catalog={})
    host = Peer(agent_id="host", socket=None, catalog={})
    gateway = _gateway(tmp_path, [viewer, host, _relay_peer(calls)])
    got = asyncio.run(gateway.udp_alloc(viewer, {"relay_id": "relay", "device_id": "host"}))
    assert got == {"ip": "198.51.100.99", "port": 45760, "key": "k" * 44, "ttl": 30, "relay_id": "relay"}
    assert calls == [("relay_udp_alloc", {"scope": {"viewer": ["203.0.113.20"], "host": ["198.51.100.10"]},
                                          "ttl": 30, "owner": "viewer"})]


def test_the_gateway_caps_how_often_one_caller_allocates(tmp_path):
    from agent_nexus.p2p_gateway import UDP_ALLOC_QUOTA
    calls = []
    viewer = Peer(agent_id="viewer", socket=None, catalog={})
    host = Peer(agent_id="host", socket=None, catalog={})
    gateway = _gateway(tmp_path, [viewer, host, _relay_peer(calls)])
    for _ in range(UDP_ALLOC_QUOTA):
        asyncio.run(gateway.udp_alloc(viewer, {"relay_id": "relay", "device_id": "host"}))
    with pytest.raises(RoutingError):
        asyncio.run(gateway.udp_alloc(viewer, {"relay_id": "relay", "device_id": "host"}))
    assert len(calls) == UDP_ALLOC_QUOTA


@pytest.mark.parametrize("case", ["policy", "home", "no_udp", "no_scope", "offline", "locked", "self"])
def test_the_gateway_refuses_an_allocation(tmp_path, case):
    calls = []
    viewer = Peer(agent_id="viewer", socket=None, catalog={})
    host = Peer(agent_id="host", socket=None, catalog={})
    peers = [viewer, host, _relay_peer(calls, udp=case != "no_udp")]
    args = {"relay_id": "relay", "device_id": "host"}
    if case == "offline":
        peers.remove(host)
    if case == "locked":
        viewer.locked = True
    if case == "self":
        args["device_id"] = "viewer"
    gateway = _gateway(tmp_path, peers, refuse="relay_denied: no" if case == "policy" else None,
                       tier="home" if case == "home" else "cloud",
                       ips={"viewer": ["203.0.113.20"]} if case == "no_scope" else None)
    with pytest.raises(RoutingError):
        asyncio.run(gateway.udp_alloc(viewer, args))
    assert calls == []


def test_scope_ips_are_the_tunnel_registration_and_a_public_link_address(tmp_path, monkeypatch):
    from agent_nexus.p2p_gateway import P2PGateway
    gateway = P2PGateway({"public_url": "https://gw.example"}, tmp_path, hub=SimpleNamespace(peers={}), store=None,
                         device_credential=None, owner=None)
    monkeypatch.setattr(P2PGateway, "device_ip", staticmethod(lambda agent_id: "198.51.100.10"))
    peer = SimpleNamespace(agent_id="d", socket=SimpleNamespace(client=SimpleNamespace(host="8.8.4.4")))
    assert gateway.scope_ips(peer) == ["198.51.100.10", "8.8.4.4"]
    peer.socket.client.host = "127.0.0.1"  # a reverse proxy in front of the gateway: not the device's address
    assert gateway.scope_ips(peer) == ["198.51.100.10"]
    monkeypatch.setattr(P2PGateway, "device_ip", staticmethod(lambda agent_id: None))
    assert gateway.scope_ips(SimpleNamespace(agent_id="d", socket=None)) == []


def test_the_hub_call_op_and_the_relay_facts(tmp_path):
    from agent_nexus.relay_policy import clean_report, udp_address
    assert clean_report({"udp": {"ip": "198.51.100.99", "port": 45760}})["udp"] == {"ip": "198.51.100.99",
                                                                                   "port": 45760}
    for bad in ({"ip": "::1", "port": 1}, {"ip": "198.51.100.99", "port": 0}, {"ip": "x", "port": 1}, "x",
                {"ip": "198.51.100.99", "port": True}):
        assert "udp" not in clean_report({"udp": bad})
    relay = _relay_peer([])
    assert udp_address(relay) == ("198.51.100.99", 45760)
    relay.features = frozenset({"relay/2"})  # an older relay that reported nothing UDP
    assert udp_address(relay) is None
    from agent_nexus.features import AGENT_OPTIONAL_FEATURES, GATEWAY_FEATURES, RELAY_UDP
    assert RELAY_UDP == ur.FEATURE and RELAY_UDP in GATEWAY_FEATURES and RELAY_UDP in AGENT_OPTIONAL_FEATURES
    from agent_nexus.gateway import Gateway
    seen = []

    async def udp_alloc(caller, args):
        seen.append((caller, args))
        return {"ok": 1}
    facade = SimpleNamespace(p2p=SimpleNamespace(udp_alloc=udp_alloc))
    caller = SimpleNamespace(agent_id="viewer")
    assert asyncio.run(Gateway.hub_call(facade, caller, {"op": "relay_udp_alloc", "args": {"relay_id": "r"}})) \
        == {"ok": 1}
    assert seen == [(caller, {"relay_id": "r"})]
    with pytest.raises(RoutingError):
        asyncio.run(Gateway.hub_call(SimpleNamespace(p2p=None), caller, {"op": "relay_udp_alloc"}))


def test_the_device_list_says_which_cloud_relays_forward_udp():
    from test_relay_policy import device, network
    server = device("srv", form="server", nat="公网 IPv4")
    server.features = frozenset({*server.features, ur.FEATURE})
    server.relay_facts["udp"] = {"ip": "198.51.100.99", "port": 45760}
    home = device("pc", nat="NAT3 端口限制锥形")
    home.features = frozenset({*home.features, ur.FEATURE})
    home.relay_facts["udp"] = {"ip": "203.0.113.5", "port": 45760}
    devices, _ = network(server, home)
    devices.relays.set("pc", {"mode": "auto"})
    rows = {d["device_id"]: d for d in devices.console_list()}
    assert rows["srv"]["relay_udp"] is True
    assert rows["pc"]["relay_udp"] is False  # a home relay (when it relays at all) gets no lane relaying


def test_relay_udp_settings(tmp_path):
    from agent_nexus.registry import load_manager_config
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"relay": {"mode": "on", "udp_port": 46000,
                                                                     "udp_max": 8}}), encoding="utf-8")
    cfg = load_manager_config(tmp_path)
    assert cfg.relay_udp is True and cfg.relay_udp_port == 46000 and cfg.relay_udp_max == 8
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"relay": {"udp": False, "udp_port": "x"}}),
                                               encoding="utf-8")
    cfg = load_manager_config(tmp_path)
    assert cfg.relay_udp is False and cfg.relay_udp_port == ur.PORT


def test_one_late_packet_at_the_start_is_no_loss_cut_and_an_app_limited_cut_keeps_the_rate():
    """At a relayed lane's start a direct probe can overtake the relay's packets: the first report then shows
    1 of 3 packets "lost". That alone must not cut the rate (to 0.85 x the few bytes received so far: the
    floor, where a small stream then sticks); a real loss rate over enough packets still does."""
    ctl = lane.RateController(3_000_000, 0.0)
    rate, _ = ctl.on_feedback(lane.FbSample((0.0, 20.0), 300, 2, 1, 0.05, sent_bps=300_000), 0.05)
    assert rate == 3_000_000 and ctl.last != "decrease"
    # 30 % loss over 40 packets while sending little: a cut, from the rate (not from the 10 kbit/s received)
    rate, _ = ctl.on_feedback(lane.FbSample((0.0,), 2000, 28, 12, 0.5, sent_bps=300_000), 0.6)
    assert ctl.last == "decrease" and rate == int(0.85 * 3_000_000)
    busy = lane.RateController(3_000_000, 0.0)
    rate, _ = busy.on_feedback(lane.FbSample((0.0,), 150_000, 28, 12, 0.5, sent_bps=2_800_000), 0.6)
    assert busy.last == "decrease" and rate == int(0.85 * 150_000 * 8 / 0.5)  # what got through, when busy


# --------------------------------------------------------------------------- the viewer core (web.py)

@pytest.fixture
def lane_app(tmp_path, monkeypatch):
    from agent_nexus import remote
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    from test_remote_m19 import _free_port
    (tmp_path / "agent-nexus.json").write_text(json.dumps({
        "manager": {"port": _free_port()}, "builtins": False, "scan": [], "cloud": {"enabled": False},
        "remote": {"udp_lane": "on"}}), encoding="utf-8")
    monkeypatch.setattr(remote, "credentials", lambda root: ("https://gw.example", "me", "t" * 40))
    return build_app(Supervisor(tmp_path))


@pytest.mark.parametrize("gateway_has_it", [True, False])
def test_warming_a_desktop_preallocates_on_the_first_cloud_relay_with_udp(lane_app, gateway_has_it):
    from starlette.testclient import TestClient
    from test_relay_tier import FakeConnector
    app = lane_app.app
    calls = []
    with TestClient(lane_app, base_url=app.state.sup.cfg.base_url) as client:
        app.state.p2p["connector"] = FakeConnector({"cloud-1": 41001, "home-1": 41002}, 0.05)
        app.state.p2p["mesh"] = None
        hub = app.state.hub

        async def call(method, params, timeout=None):
            calls.append((method, params))
            if method == "remote_ticket":
                return {"ticket": "t", "server_id": params["device_id"]}
            if method == "device_admin":
                return {"devices": [
                    {"device_id": "home-1", "relay": True, "online": True, "relay_tier": "home", "relay_udp": True},
                    {"device_id": "cloud-1", "relay": True, "online": True, "relay_tier": "cloud", "relay_udp": False},
                    {"device_id": "cloud-2", "relay": True, "online": True, "relay_tier": "cloud", "relay_udp": True},
                    {"device_id": "pc-b", "relay": False, "online": True}]}
            if method == "relay_udp_alloc":
                return {"ip": "198.51.100.99", "port": 45760, "key": "k", "ttl": 30, "relay_id": params["relay_id"]}
            raise RoutingError(method)

        features = ["hub_call/1", "p2p/1"] + (["relay-udp/1"] if gateway_has_it else [])
        hub.attach(lambda message: None, {"features": features})
        hub.call = call
        answer = client.post("/api/remote/devices/pc-b/warm?service=desktop", headers={"X-ANX": "1"})
        assert answer.status_code == 200 and answer.json()["warming"] is True
        time.sleep(0.3)
    allocs = [params for method, params in calls if method == "relay_udp_alloc"]
    if gateway_has_it:
        assert allocs == [{"relay_id": "cloud-2", "device_id": "pc-b"}]  # cloud, with a forwarder (not home-1)
    else:
        assert allocs == []  # an older gateway: no allocation asked for


def test_the_link_binds_every_10_s_faster_when_the_relay_pair_goes_quiet_and_stops_after_a_switch(monkeypatch):
    sent = []
    endpoint = SimpleNamespace(sendto=lambda data, addr: sent.append((lw.parse_header(data), addr)))
    relay = lp.Relay("198.51.100.99", 45760, bytes(range(32)))
    keys = lw.keys(b"\x02" * 32, lw.ticket_digest("t"))
    remote = [lp.Candidate("host", "192.168.1.9", 5000, 4100), relay.candidate()]
    link = lane.LaneLink(endpoint, lw.VIEWER, 9, *keys, 1, remote, relay=relay)
    t = link.started
    assert link._relay_tick(t) == t + lane.REBIND_CHECKING and sent[-1][0].ptype == lw.BIND \
        and sent[-1][1] == relay.addr
    assert sent[-1][0].dir == lw.V2H and sent[-1][0].sid == 9
    link._relay_tick(t + 0.1)
    assert len(sent) == 1  # not yet
    link._relay_tick(t + lane.REBIND_CHECKING)  # still checking: a lost first BIND must not cost the window
    assert len(sent) == 2
    link.checker.valid[1] = lp.Valid(relay.addr, 0.02, t + 0.3)  # the relay pair answered
    link.state, link.dest = "ready", relay.addr
    link.last_rx = t + 5
    link._relay_tick(t + 5)
    assert len(sent) == 2  # on the relay and hearing from it: every 10 s
    link.last_rx = t + 10.25
    link._relay_tick(t + 10.25)
    assert len(sent) == 3
    link._relay_tick(t + 11)  # quiet for 0.75 s on the relay pair (a NAT that rebound?): every 0.5 s
    assert len(sent) == 4
    link._relay_tick(t + 11.5)
    assert len(sent) == 5
    link.dest = ("192.168.1.9", 5000)  # moved to the direct pair
    link._relay_tick(t + 12)
    assert len(sent) == 5 and not link.relay_released  # direct and quiet: no hurry for the relay
    assert link._relay_tick(t + 12 + lane.RELAY_RELEASE) == float("inf") and link.relay_released
    link._relay_tick(t + 40)
    assert len(sent) == 5 and link.summary()["relay"] == "released"
