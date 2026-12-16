"""UDP lane connectivity checks (lane_punch.py): candidates, the pair chosen, the switch to a better one."""
from __future__ import annotations

import asyncio
import socket

import pytest
from lane_harness import Pair, loopback_aliases
from net_impair import UdpImpairProxy

from agent_nexus import lane_punch as lp
from agent_nexus import lane_wire as lw

aliases = pytest.mark.skipif(not loopback_aliases(), reason="needs 127.0.0.2/3 (Linux loopback)")


def test_candidates_are_checked_and_sorted():
    cands = lp.parse_candidates([
        ["srflx", "203.0.113.5", 40000, 2000],
        ["host", "192.168.1.9", 5000, 4200],
        ["host", "::1", 5000, 4300],            # host must be IPv4
        ["host6", "2001:db8::1", 5001, 3000],
        ["relay", "198.51.100.1", 45760, 1000],
        ["bogus", "1.2.3.4", 1, 1], ["host", "224.0.0.1", 9, 9], ["host", "0.0.0.0", 9, 9],
        ["host", "10.0.0.1", 0, 1], ["host", "10.0.0.1", 70000, 1], ["host", "x", 1, 1], "junk", [1, 2],
        ["host", "10.0.0.2", True, 5],
    ])
    assert [(c.kind, c.ip) for c in cands] == [("host", "192.168.1.9"), ("host6", "2001:db8::1"),
                                               ("srflx", "203.0.113.5"), ("relay", "198.51.100.1")]
    lan = lp.parse_candidates([["srflx", "203.0.113.5", 1, 2000], ["host", "8.8.8.8", 1, 4000],
                               ["host", "10.1.2.3", 1, 4100]], mode="lan")
    assert [c.ip for c in lan] == ["10.1.2.3"]
    assert lp.parse_candidates("nope") == []
    assert len(lp.parse_candidates([["host", "10.0.0.1", 1000 + i, 4000] for i in range(40)])) == lp.MAX_CANDIDATES


def test_host_candidates_rank_private_first_and_skip_loopback():
    addrs = [(socket.AF_INET, "8.8.4.4"), (socket.AF_INET, "192.168.0.4"), (socket.AF_INET, "169.254.3.3"),
             (socket.AF_INET6, "2001:db8::5")]
    cands = sorted(lp.host_candidates(4000, 4001, addrs), key=lambda c: -c.priority)
    assert [c.ip for c in cands] == ["192.168.0.4", "8.8.4.4", "169.254.3.3", "2001:db8::5"]
    assert cands[-1].kind == "host6" and cands[-1].port == 4001
    assert all(c.kind == "host" for c in lp.host_candidates(4000, None, addrs))
    assert lp.reflector_addresses(["gw.example.com", "1.2.3.4:45701", "[2001:db8::1]:5", "", 7, "gw.example.com"]) \
        == ["gw.example.com", "1.2.3.4", "2001:db8::1"]


def test_srflx_from_the_reflector_and_symmetric_nat(monkeypatch):
    class Endpoint:
        port, port6 = 5000, None

        def __init__(self, answers):
            self.answers = answers

        async def reflect(self, addr, timeout):
            return self.answers[addr[1]]

    monkeypatch.setattr(lp, "local_addresses", lambda include_loopback=False: [(socket.AF_INET, "192.168.1.2")])

    async def scenario():
        same = await lp.gather(Endpoint({45701: ("203.0.113.9", 6000), 45702: ("203.0.113.9", 6000)}), "on",
                               ["127.0.0.1"])
        assert [(c.kind, c.ip, c.port) for c in same] == [("host", "192.168.1.2", 5000), ("srflx", "203.0.113.9", 6000)]
        sym = await lp.gather(Endpoint({45701: ("203.0.113.9", 6000), 45702: ("203.0.113.9", 6007)}), "on",
                              ["127.0.0.1"])
        assert [c.kind for c in sym] == ["host", "srflx-sym", "srflx-sym"]
        lan = await lp.gather(Endpoint({45701: ("203.0.113.9", 6000), 45702: None}), "lan", ["127.0.0.1"])
        assert [c.kind for c in lan] == ["host"]
        none = await lp.gather(Endpoint({45701: None, 45702: None}), "on", ["127.0.0.1"])
        assert [c.kind for c in none] == ["host"]

    asyncio.run(scenario())


def test_the_reflector_protocol_on_a_real_socket():
    """LaneEndpoint.reflect speaks MUXI-REFLECT/1 to the gateway's reflector."""
    from agent_nexus import lane

    class Reflector(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            nonce = data.split(b" ", 1)[1].decode()
            import json
            self.transport.sendto(json.dumps({"nonce": nonce, "ip": "198.51.100.4", "port": addr[1]}).encode(), addr)

    async def scenario():
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(Reflector, local_addr=("127.0.0.1", 0))
        endpoint = await lane.LaneEndpoint.create("127.0.0.1", 0, v6=False)
        try:
            got = await endpoint.reflect(transport.get_extra_info("sockname"), 1.0)
            assert got == ("198.51.100.4", endpoint.port)
            transport.close()
            assert await endpoint.reflect(("127.0.0.1", 9), 0.2) is None
        finally:
            endpoint.close()

    asyncio.run(scenario())


def test_checker_validates_only_authentic_pongs_and_prefers_priority():
    keys = lw.keys(b"\x01" * 32, lw.ticket_digest("t"))
    viewer = lw.LaneCipher(5, lw.VIEWER, *keys)
    host = lw.LaneCipher(5, lw.HOST, *keys)
    remote = [lp.Candidate("host", "10.0.0.1", 1, 4200), lp.Candidate("srflx", "203.0.113.1", 2, 2000)]
    checker = lp.Checker(viewer.seal_msg, 3, remote, 0.0, window=1.0, interval=0.05, recheck=0.5)
    probes = checker.poll(0.0)
    assert [addr for _, addr in probes] == [("10.0.0.1", 1), ("203.0.113.1", 2)]
    assert checker.poll(0.01) == []  # not before the interval
    opened = [host.open_msg(p)[1] for p, _ in probes]
    pong = lambda probe, token=None, gen=None: lw.Pong(probe.gen if gen is None else gen, probe.pair,
                                                        probe.token if token is None else token, probe.ts_us, 0)
    assert not checker.on_pong(pong(opened[1], token=opened[1].token ^ 1), 0.03)  # someone else's token
    assert not checker.on_pong(pong(opened[1], gen=9), 0.03)  # an old negotiation
    assert checker.on_pong(pong(opened[1]), 0.04) and checker.best() == 1
    assert checker.valid[1].rtt == pytest.approx(0.04, abs=1e-3)
    assert checker.on_pong(pong(opened[0]), 0.06) and checker.best() == 0  # better priority wins
    assert not checker.on_pong(pong(opened[0]), 0.07)  # not new
    # after the window only better unvalidated candidates are probed again: none left
    assert checker.poll(1.5) == []


@aliases
def test_the_best_working_pair_is_chosen_and_a_better_one_taken_mid_stream():
    """Candidates on 127.0.0.1, 127.0.0.2 and a blackholed relay-like proxy (ranked best): the lane picks
    127.0.0.2, carries video, and moves to the proxy's pair when that starts to answer -- no frame lost."""

    async def scenario():
        pair = Pair()
        proxy = None
        try:
            await pair.open()
            proxy = await UdpImpairProxy.start(("127.0.0.3", 0), ("127.0.0.1", pair.host_ep.port))
            proxy.blackhole = True
            await pair.start(lambda port: [
                lp.Candidate("host", "127.0.0.3", proxy.addr[1], 4300),
                lp.Candidate("host", "127.0.0.2", port, 4200),
                lp.Candidate("host", "127.0.0.1", port, 4100),
            ])
            await pair.until(lambda: pair.host.usable, 4.0)
            assert pair.uses() == [1], "127.0.0.2: the best one that answers"
            assert pair.viewer.link.dest == ("127.0.0.2", pair.host_ep.port)
            await pair.until(lambda: len(pair.received) > 30, 3.0)
            proxy.blackhole = False
            await pair.until(lambda: pair.uses() == [1, 0], 4.0)  # rechecked after the window
            await pair.until(lambda: pair.host.link.pair == 0, 1.0)
            count = len(pair.received)
            await pair.until(lambda: len(pair.received) > count + 30, 3.0)
            pair.check_frames()
            assert pair.received[0].key
            numbers = [f.frame for f in pair.received]
            assert numbers == list(range(numbers[0], numbers[0] + len(numbers))), "no frame lost in the switch"
            assert pair.host.link.dest[0] == "127.0.0.3"  # the proxy's upstream socket
        finally:
            await pair.close()
            if proxy is not None:
                proxy.close()

    asyncio.run(scenario())


def test_many_adapters_leave_room_for_the_reflexive_candidate(monkeypatch):
    """A PC with a dozen virtual adapters (Hyper-V, WSL, VPN, containers): seen on a real device, where
    the host candidates filled every slot and the server-reflexive one never reached the peer."""
    addrs = [(socket.AF_INET, f"172.{16 + i}.0.1") for i in range(14)] + [(socket.AF_INET, "192.168.1.20")]
    monkeypatch.setattr(lp, "local_addresses", lambda include_loopback=False: addrs)

    class Endpoint:
        port, port6 = 5000, None

        async def reflect(self, addr, timeout):
            return ("203.0.113.9", 6000)

    async def fake_getaddrinfo(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("198.51.100.1", 0))]

    async def run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
        return await lp.gather(Endpoint(), "on", ["reflector.example"])

    cands = asyncio.run(run())
    assert len(cands) <= lp.MAX_CANDIDATES
    assert sum(c.kind == "host" for c in cands) == lp.MAX_HOST_CANDIDATES
    assert [c.addr for c in cands if c.kind == "srflx"] == [("203.0.113.9", 6000)]
    # the first address (the default route's) survives the cap even when it ranks lower
    assert ("172.16.0.1", 5000) in [c.addr for c in cands]


def test_host_candidates_keep_the_first_address():
    addrs = [(socket.AF_INET, "203.0.113.7")] + [(socket.AF_INET, f"10.0.0.{i}") for i in range(1, 12)]
    cands = lp.host_candidates(4000, None, addrs)
    assert len(cands) == lp.MAX_HOST_CANDIDATES
    assert cands[0].ip == "203.0.113.7"
