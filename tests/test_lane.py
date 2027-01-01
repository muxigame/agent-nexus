"""The UDP media lane (lane.py): frames under loss / bursts / reordering (simulated, seeded, virtual
time), the fallback to the RFB stream and back (real loopback UDP), the RFB splice in the viewer core,
the remote desktop end to end over the lane, and the feature gate (older peers never see lane-*)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import struct
import time
from types import SimpleNamespace

import pytest
from lane_harness import Pair, loopback_aliases
from lane_sim import Sim
from net_impair import Impairment, UdpImpairProxy

from agent_nexus import lane, rfb_splice
from agent_nexus import lane_punch as lp
from agent_nexus import lane_wire as lw

aliases = pytest.mark.skipif(not loopback_aliases(), reason="needs 127.0.0.2/3 (Linux loopback)")


@pytest.mark.skipif(not hasattr(asyncio, "ProactorEventLoop"), reason="Windows UDP/IOCP only")
@pytest.mark.parametrize("ipv6", [False, True])
def test_an_unused_udp_candidate_does_not_stop_a_live_endpoint_receiving(ipv6):
    """Probe an ephemeral port we just closed, then confirm valid loopback UDP still arrives."""
    async def scenario():
        family, loopback = (socket.AF_INET6, "::1") if ipv6 else (socket.AF_INET, "127.0.0.1")
        endpoint = await lane.LaneEndpoint.create("0.0.0.0", v6=ipv6)
        port = endpoint.port6 if ipv6 else endpoint.port
        if port is None:
            endpoint.close()
            pytest.skip("IPv6 unavailable")
        captured = asyncio.Event()
        sid = 0x1234
        keys = lw.keys(b"\x01" * 32, lw.ticket_digest("loopback-test"))
        sender = lw.LaneCipher(sid, lw.VIEWER, *keys)
        receiver = lw.LaneCipher(sid, lw.HOST, *keys)

        def receive(data, source):
            if receiver.open_msg(data):
                captured.set()

        endpoint.register(sid, receiver.rx_dir, receive)
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as peer:
                peer.sendto(sender.seal_msg(lw.Probe(1, 1, 0, 0)), (loopback, port))
                await asyncio.wait_for(captured.wait(), 0.4)
                captured.clear()
                with socket.socket(family, socket.SOCK_DGRAM) as unused:
                    unused.bind((loopback, 0))
                    refused = unused.getsockname()[1]
                endpoint.sendto(b"probe", (loopback, refused))
                await asyncio.sleep(.08)  # localhost returns ICMP before the next live packet
                peer.sendto(sender.seal_msg(lw.Probe(1, 1, 0, 1)), (loopback, port))
                await asyncio.wait_for(captured.wait(), 0.4)
        finally:
            endpoint.close()

    with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
        runner.run(scenario())


# --------------------------------------------------------------------------- simulated loss

def test_5_percent_loss_at_40_ms_rtt_keeps_99_percent_of_frames_on_time():
    sim = Sim(Impairment(11, loss=0.05, delay=0.02, rate_bps=20_000_000), Impairment(12, loss=0.05, delay=0.02),
              rate=4_000_000)
    sim.run(10.0)
    sim.check_integrity()
    assert sim.on_time(0.5) >= 0.99
    assert sim.receiver.stats["recovered"] > 0 and sim.sender.stats["rtx"] > 0  # FEC and NACK both at work
    assert sim.sender.ctl.fec_level() == 2


def test_a_30_percent_burst_asks_for_a_key_frame_and_passes_no_corrupt_delta():
    link = Impairment(5, delay=0.02, rate_bps=20_000_000)
    sim = Sim(link, Impairment(6, delay=0.02), rate=4_000_000)

    def burst(s, t):
        if abs(t - 3.0) < 1e-9:
            link.burst = (0.12, 0.28)  # Gilbert: about 30 % of packets, in bursts
        if abs(t - 3.5) < 1e-9:
            link.burst, link.bad = None, False

    sim.run(6.0, hook=burst)
    assert link.dropped > 50
    assert sim.plis and 3.0 <= sim.plis[0] <= 3.5, "a PLI during the burst"
    keys = [t for _, _, key, t in sim.delivered if key and t > 3.0]
    assert keys and keys[0] <= 3.5 + 0.3, "a key frame within 300 ms of the link clearing"
    sim.check_integrity()  # every delta passed on follows the frame before it
    assert sim.on_time(4.0) > 0.99


def test_10_percent_reordering_keeps_nacks_below_twice_the_loss():
    link = Impairment(7, delay=0.02, rate_bps=20_000_000, loss=0.01, reorder=0.10, reorder_delay=0.012)
    sim = Sim(link, Impairment(8, delay=0.02), rate=4_000_000)
    sim.run(10.0)
    sim.check_integrity()
    nack_rate = sim.receiver.stats["nacked"] / link.sent
    loss_rate = link.dropped / link.sent
    assert nack_rate < 2 * loss_rate
    assert sim.on_time(0.5) >= 0.99


def test_the_pacer_flush_keeps_the_key_frame_and_asks_once():
    keys = lw.keys(b"\x02" * 32, lw.ticket_digest("t"))
    asked = []
    sender = lane.LaneSender(lw.LaneCipher(1, lw.HOST, *keys), rate=1_000_000, now=0.0, on_key=lambda: asked.append(1))
    sender.submit(bytes(3000), False, now=0.0)
    sender.submit(bytes(3000), False, now=0.01)
    sender.poll(0.2)  # nothing sent yet? the bucket starts empty: the first packets go
    assert sender.stats["flushes"] == 1 and asked == [1], "a stale delta queue goes, and a key frame is asked for"
    sender.submit(bytes(200_000), True, now=0.3)
    sender.poll(0.6)
    assert sender.queue and all(m.flags & lw.F_KEY for _, m, _ in sender.queue), "the key frame stays"
    assert asked == [1]


def test_the_pacer_flush_keeps_the_deltas_after_the_key_frame():
    keys = lw.keys(b"\x02" * 32, lw.ticket_digest("t"))
    asked = []
    sender = lane.LaneSender(lw.LaneCipher(1, lw.HOST, *keys), rate=500_000, now=0.0, on_key=lambda: asked.append(1))
    sender.submit(bytes(3000), False, now=0.0)         # frame 0: older than the key frame, goes
    sender.submit(bytes(100_000), True, now=0.01)      # frame 1: the key frame
    sender.submit(bytes(2000), False, now=0.02)        # frames 2, 3 reference it: they stay with it
    sender.submit(bytes(2000), False, now=0.03)
    sender.poll(0.2)
    assert sender.stats["flushes"] == 1 and asked == []
    frames = {m.frame for _, m, _ in sender.queue}
    assert 0 not in frames and {2, 3} <= frames


def test_probes_leave_no_gap_in_the_sequence_the_receiver_measures():
    """A connectivity check to a candidate that never answers is no media loss (its own pseq space)."""
    keys = lw.keys(b"\x05" * 32, lw.ticket_digest("t"))
    host, viewer = lw.LaneCipher(1, lw.HOST, *keys), lw.LaneCipher(1, lw.VIEWER, *keys)
    sender = lane.LaneSender(host, rate=4_000_000, now=0.0)
    rx = lane.LaneReceiver(viewer, gen=0, now=0.0)
    t = 0.0
    for frame in range(30):
        t += 1 / 60
        sender.seal(lw.Probe(0, 3, 1, int(t * 1e6)), t)  # to a dead candidate: never arrives
        sender.submit(bytes(2000), frame == 0, now=t)
        for packet in sender.poll(t):
            opened = viewer.open_msg(packet)
            assert opened is not None
            rx.on_packet(opened[0], opened[1], len(packet), t)
        rx.poll(t)
    assert rx.loss() == 0.0 and rx.stats["nacked"] == 0 and rx.feedback(t).lost_pkts == 0
    assert host.next_check_pseq == 30 and rx.stats["delivered"] == 30


def test_the_host_sends_video_to_a_new_source_only_after_it_answers_a_probe():
    sent = []
    endpoint = SimpleNamespace(sendto=lambda data, addr: sent.append((data, addr)))
    keys = lw.keys(b"\x06" * 32, lw.ticket_digest("t"))
    remote = [lp.Candidate("srflx", "203.0.113.20", 5000, 1000)]
    host = lane.LaneLink(endpoint, lw.HOST, 9, *keys, 1, remote)
    viewer = lw.LaneCipher(9, lw.VIEWER, *keys)
    old, new, victim = ("203.0.113.20", 5000), ("203.0.113.20", 6000), ("192.0.2.1", 80)
    host.pair_src[0] = old
    assert host.use(0) and host.dest == old
    def fb():
        return viewer.seal_msg(lw.Feedback(0, 0, 0, 0, 0, ()))
    captured = fb()
    host._datagram(captured, victim)  # an injected copy from another source address
    assert host.dest == old
    probe = next((viewer.open_msg(d) for d, a in sent if a == victim), None)
    assert probe is not None and isinstance(probe[1], lw.Probe)  # the victim never answers it: no move
    # the viewer itself moved (NAT rebinding): its packets from there, then its answer to the probe
    host._datagram(fb(), new)
    assert host.dest == old
    probe = next(viewer.open_msg(d) for d, a in reversed(sent) if a == new)[1]
    host._datagram(viewer.seal_msg(lw.Pong(probe.gen, probe.pair, probe.token, probe.ts_us, 0)), new)
    assert host.dest == new
    # a late packet through the old path (older than one already seen) does not pull it back
    late = viewer.seal_msg(lw.Feedback(0, 0, 0, 0, 0, ()))
    host._datagram(fb(), new)
    host.consented.add(old)
    host._datagram(late, old)
    assert host.dest == new


def test_pli_for_a_key_frame_still_in_flight_is_not_answered_with_another():
    keys = lw.keys(b"\x03" * 32, lw.ticket_digest("t"))
    asked = []
    sender = lane.LaneSender(lw.LaneCipher(1, lw.HOST, *keys), rate=4_000_000, now=0.0, on_key=lambda: asked.append(1))
    sender.set_rtt(0.04)
    sender.submit(bytes(500), False, now=0.0)       # frame 0
    sender.submit(bytes(20_000), True, now=1.0)     # frame 1: the key frame
    sender.on_message(lw.Pli(1, 0), 1.03)           # sent before frame 1 got there
    assert asked == []
    sender.on_message(lw.Pli(2, 0), 1.2)            # it has not even left yet
    assert asked == []
    for step in range(20):
        sender.poll(1.2 + step / 50)
    assert not sender.queue
    sender.submit(bytes(500), False, now=1.6)       # frame 2
    sender.on_message(lw.Pli(2, 0), 1.6)            # long after: it was lost
    assert asked == [1]
    assert not sender.queue and not sender.queued, "a delta the viewer cannot decode is not in the key frame's way"
    sender.on_message(lw.Pli(3, 1), 2.0)            # it has frame 1 and lost something after it
    assert asked == [1, 1]


def test_receiver_drops_until_a_key_frame_and_jumps_to_it():
    keys = lw.keys(b"\x04" * 32, lw.ticket_digest("t"))
    host = lw.LaneCipher(2, lw.HOST, *keys)
    rx = lane.LaneReceiver(lw.LaneCipher(2, lw.VIEWER, *keys), now=0.0)

    def push(frame, key, t, skip=()):
        for frag in lw.fragment(bytes([frame]) * 3000, frame, 0, key=key):
            if frag.idx in skip:
                host.next_pseq += 1  # lost on the way
                continue
            packet = host.seal_msg(frag)
            rx.on_packet(host.next_pseq - 1, frag, len(packet), t)

    push(0, True, 0.00)
    push(1, False, 0.02, skip={1})  # incomplete: waits for its deadline
    push(2, False, 0.04)
    assert [f.frame for f in rx.pop_frames()] == [0]
    rx._advance(0.5)  # frame 1's deadline passed
    assert rx.need_key and rx.key_wanted and rx.stats["missed"] == 1
    push(3, False, 0.52)
    assert rx.pop_frames() == [], "deltas after a lost frame are never passed on"
    assert any(isinstance(lw.decode(*_type_body(p, host)), lw.Pli) for p in rx.poll(0.53))
    push(4, True, 0.6)
    assert [f.frame for f in rx.pop_frames()] == [4]
    push(5, False, 0.62)
    assert [f.frame for f in rx.pop_frames()] == [5]


def test_complete_key_supersedes_an_incomplete_reference_chain_without_waiting():
    rx = lane.LaneReceiver(now=0.0)

    def push(n, key, t):
        for frag in lw.fragment(b"ok", n, 0, key=key):
            rx.on_packet(n, frag, 80, t)

    push(0, True, 0)
    push(2, False, .02)  # missing 1: no delta may cross this gap
    assert [f.frame for f in rx.pop_frames()] == [0]
    parts = lw.fragment(b"x" * 1600, 3, 0, key=True)
    rx.on_packet(3, parts[0], 1200, .03)
    assert not rx.pop_frames()  # not until the key is complete
    rx.on_packet(4, parts[1], 500, .04)
    assert [f.frame for f in rx.pop_frames()] == [3]
    assert not rx.key_wanted and not rx.need_key and not rx.meta
    push(1, False, .045)  # late arrival from before the reset
    push(4, False, .05)
    assert [f.frame for f in rx.pop_frames()] == [4]
    # A long interruption exceeds the 256-frame hole tracker: a delta must still trigger
    # recovery instead of leaving "next" without a timer until a periodic safety IDR.
    push(310, False, .06)
    rx._advance(.3)
    assert not rx.pop_frames() and rx.key_wanted
    push(311, True, .31)
    assert [f.frame for f in rx.pop_frames()] == [311]


def _type_body(packet, host_cipher):
    opened = host_cipher.open(packet)
    return opened[0], opened[2]


# --------------------------------------------------------------------------- fallback (real UDP)

@aliases
def test_a_blackholed_path_falls_back_within_3_5_s_and_the_lane_comes_back():
    async def scenario():
        pair = Pair()
        proxy = None
        try:
            await pair.open()
            proxy = await UdpImpairProxy.start(("127.0.0.3", 0), ("127.0.0.1", pair.host_ep.port))
            proxy.blackhole = True
            loop = asyncio.get_running_loop()
            started = loop.time()
            await pair.start(lambda port: [lp.Candidate("host", "127.0.0.3", proxy.addr[1], 4300)],
                             retry_every=0.3)
            await pair.until(lambda: any(m.get("t") == "lane-close" for _, m in pair.messages), 4.0)
            assert loop.time() - started <= 3.5, "no pair checked: given up within 3.5 s"
            assert not pair.host.usable and pair.viewer.history[0] == "no-pair"
            proxy.blackhole = False  # the path is back: the retry gets the lane
            await pair.until(lambda: pair.host.usable, 3.0)
            await pair.until(lambda: len(pair.received) > 20, 3.0)
            # silence on a working lane: both ends give up within 3.5 s
            proxy.blackhole = True
            cut = loop.time()
            await pair.until(lambda: not pair.host.usable, 3.5)
            assert loop.time() - cut <= 3.5
            assert pair.host.link is None or pair.host.link.why in ("silent", "viewer")
            proxy.blackhole = False
            await pair.until(lambda: pair.host.usable, 4.0)  # and back once more
            pair.check_frames()
        finally:
            await pair.close()
            if proxy is not None:
                proxy.close()

    asyncio.run(scenario())


def test_the_viewer_gives_up_after_the_retries():
    async def scenario():
        pair = Pair()
        try:
            await pair.start(lambda port: [lp.Candidate("host", "127.0.0.1", 9, 4300)], check_window=0.2,
                             retry_every=0.05, retry_max=3)
            await asyncio.sleep(2.0)
            hellos = [m for side, m in pair.messages if side == "viewer" and m.get("t") == "lane-hello"]
            assert len(hellos) == 3 and [m["gen"] for m in hellos] == [1, 2, 3]
        finally:
            await pair.close()

    asyncio.run(scenario())


def test_host_refuses_a_bad_hello_and_a_lane_that_is_off():
    async def scenario():
        sent = []
        host = lane.HostLane({"digest": "00" * 32, "mode": "on"}, sent.append)
        await host.on_message({"t": "lane-hello", "gen": 1, "pub": "AAAA", "cands": []})
        assert sent[-1] == {"t": "lane-close", "gen": 1, "why": "bad-hello"}
        await host.on_message({"t": "lane-hello", "gen": 0})  # not a gen
        await host.on_message({"t": "lane-hello", "gen": 2, "pub": "x" * 300})
        assert sent[-1]["why"] == "busy"  # at most one hello a second
        off = lane.HostLane({"digest": "00" * 32, "mode": "off"}, sent.append)
        await off.on_message({"t": "lane-hello", "gen": 4})
        assert sent[-1] == {"t": "lane-close", "gen": 4, "why": "off"}
        assert lane.narrower("on", "lan") == "lan" and lane.narrower("bogus", "on") == "off"

    asyncio.run(scenario())


# --------------------------------------------------------------------------- the RFB splice

def _server_init(w=64, h=48, name=b"host"):
    return struct.pack(">HH", w, h) + bytes(16) + struct.pack(">I", len(name)) + name


def _ext(message):
    data = json.dumps(message).encode()
    return struct.pack(">B3xI", 251, len(data)) + data


def test_the_splice_finds_message_boundaries_takes_lane_messages_out_and_injects_in_order():
    seen, hellos = [], []
    splice = rfb_splice.Splice(on_lane=seen.append, on_hello=hellos.append)
    up = b"RFB 003.008\n" + b"\x01" + b"\x01"
    encodings = [50, -239, rfb_splice.ANX_EXT]
    up += struct.pack(">BxH", 2, 3) + struct.pack(">3i", *encodings)
    assert b"".join(splice.up(up[i:i + 3]) for i in range(0, len(up), 3)) == up  # byte-split: same bytes
    assert splice.can_post
    h264 = struct.pack(">BxH", 0, 2) + struct.pack(">HHHHi", 0, 0, 64, 48, 50) + struct.pack(">II", 5, 1) + b"abcde" \
        + struct.pack(">HHHHi", 1, 0, 2, 2, -239) + bytes(2 * 2 * 4) + bytes(2)
    tight = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, 8, 8, 7) + b"\x90" + bytes([0x85, 0x01]) + bytes(133)
    fence = struct.pack(">BxxxIB", 248, 1 << 31, 8) + b"0000000a"
    down = (b"RFB 003.008\n" + b"\x01\x01" + b"\0\0\0\0" + _server_init() + b"\x96"
            + _ext({"t": "hello", "video": ["kf", "lane"]}) + _ext({"t": "lane-offer", "gen": 1}) + h264 + tight
            + fence + struct.pack(">BxxxI", 3, 2) + b"hi" + b"\x02")
    chunks = []
    for i in range(0, len(down), 7):
        chunks += splice.down(down[i:i + 7])
    out = b"".join(chunks)
    assert hellos == [["kf", "lane"]] and seen == [{"t": "lane-offer", "gen": 1}]
    assert out == down.replace(_ext({"t": "lane-offer", "gen": 1}), b""), "only the lane message is gone"
    assert not splice.passthrough
    # a lane frame before the marker waits for it; from the marker on, from its first key frame
    early = lw.Frame(10, 0, struct.pack(">HH", 64, 48) + b"KEY", lw.F_KEY | lw.F_RESET_CTX, 1)
    assert splice.frame(early) is None
    chunks = splice.down(_ext({"t": "lane-video", "on": True, "gen": 1, "frame": 10}) + b"\x02")
    assert chunks[0] == rfb_splice.h264_update(64, 48, b"KEY", True) and chunks[1] == b"\x02"
    assert splice.frame(lw.Frame(11, 0, struct.pack(">HH", 64, 48) + b"P", 0, 1)) == rfb_splice.h264_update(64, 48, b"P", False)
    asked = []
    splice.request_key = lambda: asked.append(1)
    assert splice.frame(lw.Frame(12, 0, struct.pack(">HH", 32, 24) + b"P", 0, 1)) is None and asked == [1]
    assert splice.frame(lw.Frame(13, 0, struct.pack(">HH", 64, 48) + b"P", 0, 1)) is None, "a key frame first again"
    splice.down(_ext({"t": "lane-video", "on": False, "gen": 1}))
    assert splice.frame(lw.Frame(14, 0, struct.pack(">HH", 64, 48) + b"K", lw.F_KEY, 1)) is None


def test_the_splice_passes_through_what_it_does_not_know():
    splice = rfb_splice.Splice()
    splice.up(b"RFB 003.008\n\x01\x01" + struct.pack(">BxH", 2, 1) + struct.pack(">i", rfb_splice.ANX_EXT))
    head = b"RFB 003.008\n\x01\x01\0\0\0\0" + _server_init()
    assert b"".join(splice.down(head)) == head
    odd = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, 4, 4, 16) + b"zlibdata"
    assert b"".join(splice.down(odd[:10])) == b""  # incomplete: held
    assert b"".join(splice.down(odd[10:] + b"more")) == odd + b"more"  # unknown encoding: through, from then on
    assert splice.passthrough and splice.frame(lw.Frame(0, 0, b"\0\0\0\0", lw.F_KEY, 1)) is None
    assert splice.down(b"anything") == [b"anything"] and splice.up(b"x") == b"x"
    # a viewer without the extension: nothing may be put into its stream
    plain = rfb_splice.Splice()
    plain.up(b"RFB 003.008\n\x01\x01" + struct.pack(">BxH", 2, 1) + struct.pack(">i", 50))
    assert plain.passthrough and not plain.can_post


# --------------------------------------------------------------------------- end to end

class Browser:
    """The noVNC side of the viewer core's WebSocket."""

    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_bytes(self, data):
        self.reader.feed_data(data)

    async def send_text(self, text):
        pass

    async def receive(self):
        return await self.inbox.get()

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.reader.feed_eof()

    def write(self, data: bytes):
        self.inbox.put_nowait({"type": "websocket.receive", "bytes": data})

    def leave(self):
        self.inbox.put_nowait({"type": "websocket.disconnect"})


class FakePath:
    resume = relayed = False
    label, relay_id, target = "test", "", "host"

    def __init__(self, port):
        self.port = port

    async def open(self, service, ticket, **extra):
        return await asyncio.open_connection("127.0.0.1", self.port)


async def _browser(browser: Browser, log: list, until):
    """Handshake, ask for H.264 with the extension, then read messages into ``log`` until ``until()``."""
    from agent_nexus import vnc
    r = browser.reader
    await r.readexactly(12)
    browser.write(b"RFB 003.008\n")
    await r.readexactly(2)
    browser.write(b"\x01")
    await r.readexactly(4)
    browser.write(b"\x01")
    await r.readexactly(20)
    await r.readexactly(struct.unpack(">I", await r.readexactly(4))[0])
    encodings = [vnc.H264, vnc.ANX_EXT, vnc.CONTINUOUS_UPDATES]
    browser.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
    while not until():
        kind = (await asyncio.wait_for(r.readexactly(1), 10))[0]
        if kind == 150:
            browser.write(struct.pack(">BBHHHH", 150, 1, 0, 0, 64, 48))
        elif kind == 251:
            length = struct.unpack(">3xI", await r.readexactly(7))[0]
            log.append(("ext", json.loads(await r.readexactly(length))))
        elif kind == 0:
            for _ in range(struct.unpack(">xH", await r.readexactly(3))[0]):
                _x, _y, w, h, encoding = struct.unpack(">HHHHi", await r.readexactly(12))
                if encoding == vnc.H264:
                    length, flags = struct.unpack(">II", await r.readexactly(8))
                    log.append(("h264", flags, await r.readexactly(length)))
                elif encoding == vnc.CURSOR:
                    await r.readexactly(w * h * 4 + ((w + 7) // 8) * h)
        elif kind == 248:
            head = await r.readexactly(8)
            await r.readexactly(head[7])
        else:
            raise AssertionError(f"server message {kind}")


def _desktop_env(monkeypatch):
    from test_desktop_ext import SCREENS
    from test_desktop_video import NoisyScreen, _push_session

    from agent_nexus import desktop_clipboard as dc
    vnc = _push_session(monkeypatch, NoisyScreen)
    monkeypatch.setattr(vnc, "list_screens", lambda platform=None: [dict(SCREENS[0])])
    monkeypatch.setattr(dc, "open_clipboard", lambda platform=None: None)
    monkeypatch.setattr(lp, "local_addresses", lambda include_loopback=False: [(socket.AF_INET, "127.0.0.1")])
    monkeypatch.setattr(lane, "physical_bind_ipv4", lambda: "0.0.0.0")
    monkeypatch.setattr(lane.LaneEndpoint, "_shared", {})
    return vnc


async def _desktop(vnc, *, host_lane, viewer_mode, until, seconds=8.0, picture=""):
    from agent_nexus import remote
    from agent_nexus import remote_hub as rh
    sessions = []

    async def serve(reader, writer):
        writer.write(rh.frame(rh.READY, {"service": "desktop"}))
        await writer.drain()
        session = vnc.Session(reader, writer, "host", lane=host_lane)
        sessions.append(session)
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            await session.run()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    viewer = remote.DesktopSession(FakePath(server.sockets[0].getsockname()[1]), "the ticket", lane_mode=viewer_mode, picture=picture)
    browser = Browser()
    log: list = []
    running = asyncio.create_task(viewer.run(browser))
    try:
        await asyncio.wait_for(_browser(browser, log, lambda: until(viewer, sessions, log)), seconds)
    finally:
        browser.leave()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(running, 5)
        server.close()
        for endpoint in [e for e in lane.LaneEndpoint._shared.values() if isinstance(e, lane.LaneEndpoint)]:
            endpoint.close()
    return viewer, sessions, log


def test_the_desktop_video_goes_over_the_lane_end_to_end(monkeypatch):
    """A host offering the lane and a viewer core asking for it: after the punch the video arrives through
    UDP (spliced into the browser's stream as the same H.264 rectangles), starting with a key frame; the
    browser never sees a lane message."""
    vnc = _desktop_env(monkeypatch)
    from agent_nexus import lane_wire as wire
    host_lane = {"digest": wire.ticket_digest("the ticket").hex(), "mode": "lan"}

    def until(viewer, sessions, log):
        return viewer.splice is not None and viewer.splice.injected >= 30

    async def scenario():
        viewer, sessions, log = await _desktop(vnc, host_lane=host_lane, viewer_mode="lan", until=until)
        session = sessions[0]
        assert session.lane is not None and session.on_lane
        assert viewer.lane is not None and viewer.splice.injected >= 30
        exts = [m for kind, m, *_ in log if kind == "ext"]
        assert "lane" in exts[0]["video"]
        assert not any(str(m.get("t", "")).startswith("lane-") for m in exts), "lane messages stay in the cores"
        frames = [item for item in log if item[0] == "h264"]
        assert len(frames) >= 30
        assert session.lane.sender.stats["frames"] >= 30  # they went through the lane's sender
        # the first lane frame is a key frame (flag 1: reset the decoder); every AU arrived whole
        lane_frames = frames[-viewer.splice.injected:]
        assert lane_frames[0][1] == 1 and lane_frames[0][2].startswith(b"\x00\x00\x00\x01\x65")
        assert all(f[2].startswith(b"\x00\x00\x00\x01") for f in frames)

    asyncio.run(scenario())


def test_the_desktops_sound_goes_over_the_lane_too(monkeypatch):
    """The browser asks for it and gets one and the same message, whichever way the packet came."""
    from agent_nexus import lane_wire as wire
    from agent_nexus import sound
    vnc = _desktop_env(monkeypatch)
    shared = sound.Sound()
    shared._run = lambda loop, stop: None
    monkeypatch.setattr(sound, "sound", shared)
    monkeypatch.setattr(sound, "available", lambda: True)
    host_lane = {"digest": wire.ticket_digest("the ticket").hex(), "mode": "lan"}
    asked = []

    def until(viewer, sessions, log):
        if not asked and viewer.splice is not None and viewer.splice.injected:
            session = sessions[0]
            session._hear(True)
            asked.append(session)
            for number in range(1, 6):
                shared._spread(shared.stop, number, b"opus%d" % number)
            assert session.sounding is None, "none through the stream"
        return [m["n"] for kind, m, *_ in log if kind == "ext" and m["t"] == "sound"] == [1, 2, 3, 4, 5]

    _viewer, _sessions, log = asyncio.run(_desktop(vnc, host_lane=host_lane, viewer_mode="lan", until=until))
    assert next(m for kind, m, *_ in log if kind == "ext" and m["t"] == "sound") == sound.message(1, b"opus1")
    assert not shared.listeners, "the session is over"


def test_feature_gate_older_peers_never_see_lane_messages(monkeypatch):
    """A host without the lane (desktop/3, or remote.udp_lane off) offers none and the viewer core asks for
    none; a viewer core with the lane off never asks a host that offers it -- no lane-* message anywhere."""
    vnc = _desktop_env(monkeypatch)
    from agent_nexus import lane_wire as wire
    host_lane = {"digest": wire.ticket_digest("the ticket").hex(), "mode": "on"}
    posted = []
    original = vnc.Session._ext_send

    async def recording(self, message):
        posted.append(message)
        return await original(self, message)

    monkeypatch.setattr(vnc.Session, "_ext_send", recording)

    def until(viewer, sessions, log):
        return len([item for item in log if item[0] == "h264"]) >= 10

    async def scenario():
        # a host without the lane, a viewer core that would take it
        viewer, sessions, log = await _desktop(vnc, host_lane=None, viewer_mode="on", until=until)
        exts = [m for kind, m, *_ in log if kind == "ext"]
        assert "lane" not in exts[0]["video"] and viewer.lane is None
        assert not any(str(m.get("t", "")).startswith("lane-") for m in posted)
        # a host with the lane, a viewer core without it (an older one, or udp_lane off): plain bytes
        posted.clear()
        viewer, sessions, log = await _desktop(vnc, host_lane=host_lane, viewer_mode="off", until=until)
        exts = [m for kind, m, *_ in log if kind == "ext"]
        assert "lane" in exts[0]["video"] and viewer.splice is None
        assert sessions[0].lane is None and not sessions[0].on_lane
        assert not any(str(m.get("t", "")).startswith("lane-") for m in posted)
        assert not any(str(m.get("t", "")).startswith("lane-") for m in exts)

    asyncio.run(scenario())


def test_a_host_without_lane_config_ignores_lane_messages():
    from agent_nexus import vnc
    session = vnc.Session(None, None, "host")
    session._ext_message(b'{"t":"lane-hello","gen":1,"pub":"AAAA","cands":[]}')
    assert session.lane is None and not session.ext_tasks
    assert vnc.Session(None, None, "host", lane={"mode": "off"}).lane_config is None


def test_the_hub_gives_the_desktop_the_lane_only_on_end_to_end_streams():
    from agent_nexus import remote_hub as rh
    hub = rh.RemoteHub({})
    request = {"service": "desktop", "_lane": {"digest": "forged"}}
    assert "_lane" not in hub._lane_request(request, "tk", True), "off by default; never the caller's"
    hub.lane_mode, hub.lane_reflectors = "on", ["gw.example.com", 5]
    lane_cfg = hub._lane_request(request, "tk", True)["_lane"]
    assert lane_cfg == {"digest": lw.ticket_digest("tk").hex(), "mode": "on", "reflectors": ["gw.example.com"]}
    assert "_lane" not in hub._lane_request(request, "tk", False), "a plain (not end-to-end) stream: no lane"


def test_udp_lane_setting_and_features(tmp_path):
    from agent_nexus import features, registry
    assert registry.load_manager_config(tmp_path).remote_udp_lane == "on"
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"remote": {"udp_lane": "lan"}}), encoding="utf-8")
    assert registry.load_manager_config(tmp_path).remote_udp_lane == "lan"
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"remote": {"udp_lane": "yes"}}), encoding="utf-8")
    assert registry.load_manager_config(tmp_path).remote_udp_lane == "off"
    assert {"lane/1", "desktop/4"} <= set(features.AGENT_OPTIONAL_FEATURES)
    assert lane.FEATURE == "lane/1"


def test_physical_bind_ipv4_bypasses_vpn_and_honors_override(monkeypatch):
    # Pure selector: prefers wired > Wi-Fi with gateway when VPN interface is UP
    ifaces = [
        ("Meta", ["10.18.0.1"]),
        ("vEthernet (WSLCore)", ["172.30.128.1"]),
        ("WLAN 3", ["192.168.110.200"]),
        ("Ethernet", ["192.168.1.50"]),
    ]
    chosen, vpn = lane._select_physical_ipv4(ifaces, {"192.168.110.200", "192.168.1.50"})
    assert vpn == "Meta" and chosen == "192.168.1.50"
    # Wi-Fi only when no Ethernet
    chosen2, vpn2 = lane._select_physical_ipv4(ifaces[:-1], {"192.168.110.200"})
    assert vpn2 == "Meta" and chosen2 == "192.168.110.200"
    # No VPN UP -> None (binds 0.0.0.0)
    chosen3, vpn3 = lane._select_physical_ipv4(ifaces[1:], {"192.168.110.200"})
    assert vpn3 is None and chosen3 is None
    # Explicit env override
    monkeypatch.setenv("ANX_LANE_BIND_ADDRESS", "any")
    assert lane.physical_bind_ipv4() == "0.0.0.0"
    monkeypatch.setenv("ANX_LANE_BIND_ADDRESS", "10.0.0.2")
    assert lane.physical_bind_ipv4() == "10.0.0.2"


def test_a_lane_reported_closed_by_both_ends_is_asked_for_once():
    """Its own silence and the host's lane-close both report one dead lane: one re-ask, not two hellos racing
    (the host refuses the newer as busy, the viewer drops the older, and the retries run out)."""
    from agent_nexus import lane

    async def scenario():
        viewer = lane.ViewerLane("auto", b"\0" * 32, lambda message: None, retry_every=0.05, retry_max=3)
        starts = []
        viewer.start = lambda: (starts.append(1), setattr(viewer, "retry_timer", None))
        viewer._retry()
        viewer._retry()  # the second report of the same close
        await asyncio.sleep(0.15)
        assert starts == [1]
        viewer.close()

    asyncio.run(scenario())


def test_gf256_rs_fec_recovers_arbitrary_multi_packet_losses_and_10pct_220ms_stays_smooth():
    au = bytes((i * 53 + 7) & 0xFF for i in range(11_123))
    frags = lw.fragment(au, 7, 1234, key=True)
    fecs = lw.rs_fec_for(frags, group=10, parities=8)
    # Round-trip pack/decode through wire format and drop 8 arbitrary fragments (including the last)
    reasm = lw.Reassembler()
    dropped = {0, 1, 3, 4, 6, 7, 8, len(frags) - 1}
    out = None
    for pkt in [f for f in frags if f.idx not in dropped] + fecs:
        decoded = lw.decode(pkt.ptype, pkt.pack())
        assert decoded is not None
        out = reasm.push(decoded)
    assert out is not None and out.data == au and out.recovered == len(dropped)

    # 10% random loss + 220ms RTT: RS FEC eliminates freezes and keeps >=95% on-time delivery
    sim = Sim(Impairment(101, loss=0.10, delay=0.11, rate_bps=10_900_000),
              Impairment(102, loss=0.10, delay=0.11, rate_bps=10_900_000), rate=4_000_000)
    sim.run(10.0)
    sim.check_integrity()
    assert sim.on_time(2.0) >= 0.95
    assert sim.receiver.stats["freezes"] == 0
    assert sim.sender.rate >= 2_500_000


# ---------------------------------------------------------------- long paths (208 ms: the work PC and the Mac mini)

def _long_path(loss: float, burst=None, seed: int = 5) -> Sim:
    from net_impair import Impairment
    kw = dict(delay=0.104, rate_bps=20_000_000, jitter=0.004)
    sim = Sim(Impairment(seed, loss=loss, burst=burst, **kw), Impairment(seed + 1, loss=0.002, **kw),
              rate=6_000_000, srtt=0.208, key_bytes=130_000)
    sim.run(20)
    return sim


@pytest.mark.parametrize("loss,fps", [(0.0, 55), (0.01, 55), (0.03, 55), (0.05, 50), (0.09, 27), (0.15, 25)])
def test_a_208_ms_path_stays_smooth_at_any_usual_loss(loss, fps):
    """1-5% loss used to give 20-25 fps with a freeze a second and 40 key frames: no parity for a delta frame
    below 1%, one XOR parity up to 3%, and never a retransmission (150 ms deadline, 208 ms round trip)."""
    sim = _long_path(loss)
    at = [d[3] for d in sim.delivered if d[3] > 5]
    gaps = [b - a for a, b in zip(at, at[1:])]
    assert len(at) / 15 >= fps
    assert sum(g > 0.1 for g in gaps) <= 5 and max(gaps) < 0.4
    assert sum(1 for d in sim.submitted.values() if d[1]) <= 6, "loss must not cost key frames"


def test_a_208_ms_path_gets_its_retransmissions():
    assert _long_path(0.03).sender.stats["nacked"] > 0


def test_parities_grow_with_loss_and_group_and_short_paths_are_unchanged():
    assert lane.parities_for(1, 0.0) == 1
    assert [lane.parities_for(10, p) for p in (0.01, 0.05, 0.09)] == sorted(
        lane.parities_for(10, p) for p in (0.01, 0.05, 0.09))
    assert lane.parities_for(10, 0.9) == lane.FEC_PARITIES_MAX
    assert lane.deadline_max(0.02) == lane.DEADLINE_MAX
    assert 0.208 < lane.deadline_max(0.208) < 0.3 and lane.deadline_max(5.0) == lane.DEADLINE_LONG


def _checked(rtts: dict) -> lane.LaneLink:
    """A viewer link whose candidates answered with these round trips (kind -> seconds; "tunnel" the bridge,
    "raw" the bridge as plain UDP)."""
    lp = lane.lp
    ranks = {"tunnel": lp.TUNNEL_RANK, "raw": lp.RAW_TUNNEL_RANK}
    cands = [lp.Candidate("host", "127.0.0.1", 5555, ranks[kind]) if kind in ranks else
             lp.Candidate(kind, "203.0.113.7", 1000 + i, lp.KIND_RANK[kind]) for i, kind in enumerate(rtts)]
    endpoint = SimpleNamespace(sendto=lambda *a: None, register=lambda *a: None, unregister=lambda *a: None)
    link = lane.LaneLink(endpoint, lw.VIEWER, 1, b"k" * 32, b"v" * 32, 1, cands, tunnel=("127.0.0.1", 5555) if "tunnel" in rtts else None)
    for i, rtt in enumerate(rtts.values()):
        link.checker.valid[i] = lp.Valid(cands[i].addr, rtt, 0.0)
    link._consider()
    return link


def test_the_tunnel_bridge_never_beats_a_direct_pair_nor_carries_video_far():
    assert _checked({"tunnel": 0.01, "srflx": 0.02}).dest == ("203.0.113.7", 1001)
    assert _checked({"tunnel": 0.01, "srflx-sym": 0.02}).dest == ("203.0.113.7", 1001)
    assert _checked({"tunnel": 0.01, "relay": 0.02}).dest == ("127.0.0.1", 5555)
    assert _checked({"tunnel": 0.208}).state == "checking", "far away the ordinary stream is better"
    assert _checked({"tunnel": 0.208, "relay": 0.21}).dest == ("203.0.113.7", 1001)


def test_a_plain_udp_bridge_carries_the_video_at_any_distance():
    assert _checked({"raw": 0.23, "srflx": 0.2}).dest == ("127.0.0.1", 5555)
    assert _checked({"raw": 0.23}).dest == ("127.0.0.1", 5555)
    assert _checked({"raw": 0.01, "host": 0.001}).dest == ("203.0.113.7", 1001), "the same network is better"


def test_the_viewer_learns_from_the_tunnel_whether_its_bridge_is_plain_udp(monkeypatch):
    made = []

    class Link:
        def __init__(self, endpoint, role, sid, tx, rx, gen, remote, **kwargs):
            made.append((remote[0], kwargs["tunnel"]))

        def start(self):
            pass
    monkeypatch.setattr(lane, "LaneLink", Link)

    async def run(found):
        viewer = lane.ViewerLane("on", b"d" * 32, lambda m: None, p2p_udp_fn=lambda: found)
        viewer.private = lw.keypair()[0]
        viewer.on_message({"t": "lane-offer", "gen": 0, "sid": "0" * 15 + "1", "pub": lane._b64(lw.keypair()[1]),
                           "cands": [["srflx", "203.0.113.7", 1000, 2000]]})
    asyncio.run(run((5555, True)))
    asyncio.run(run((5555, False)))
    asyncio.run(run(None))
    (raw, raw_far), (old, old_far), (none, none_far) = made
    assert (raw.port, raw.priority, raw_far) == (5555, lane.lp.RAW_TUNNEL_RANK, None)
    assert old.port == 1000 and old_far == ("127.0.0.1", 5555)
    assert none.port == 1000 and none_far is None


def test_the_hole_says_what_the_video_may_send():
    endpoint = lane.LaneEndpoint()
    said = b'{"hole":{"coded":true,"room":8000000,"queue_ms":3.5,"loss":0.09}}'
    endpoint.received(said, ("127.0.0.1", 5555))
    endpoint.received(said, ("203.0.113.7", 5555))
    assert endpoint.hole(("127.0.0.1", 5555)) == lane.HoleState(True, 8_000_000.0, 0.0035, 0.09)
    assert endpoint.hole(("203.0.113.7", 5555)) is None, "only this machine's own tunnel is heard"
    assert endpoint.hole(("127.0.0.1", 5556)) is None
    endpoint.received(b'{"hole":{"coded":true,"room":0}}', ("127.0.0.1", 5555))
    assert endpoint.hole(("127.0.0.1", 5555)).room is None, "no limit"
    for bad in (b'{"hole":7}', b'{"hole":{"coded":"yes","room":"x","loss":-1}}', b'{"hole":'):
        endpoint.received(bad, ("127.0.0.1", 5557))
    assert endpoint.hole(("127.0.0.1", 5557)) in (None, lane.HoleState())
    state, at = endpoint.holes[("127.0.0.1", 5555)]
    endpoint.holes[("127.0.0.1", 5555)] = (state, at - lane.HOLE_STATE_LIFE - 1)
    assert endpoint.hole(("127.0.0.1", 5555)) == lane.HoleState(True), "an old limit counts no longer"


def test_a_tunnel_that_is_back_takes_the_video_at_once(monkeypatch):
    async def run():
        found = []
        viewer = lane.ViewerLane("on", b"d" * 32, lambda m: None, p2p_udp_fn=lambda: found[0] if found else None)
        starts, cancelled = [], []
        monkeypatch.setattr(viewer, "start", lambda: starts.append(1))
        viewer.retry_timer = SimpleNamespace(cancel=lambda: cancelled.append(1))
        viewer.recheck()
        assert not starts, "no hole to go through"
        found.append((5555, True))
        viewer.recheck()
        assert starts == [1] and cancelled == [1] and viewer.retry_timer is None
        viewer.link = SimpleNamespace(add=lambda c: starts.append(c.port), recheck=lambda: starts.append("look"))
        viewer.recheck()
        assert starts == [1, 5555, "look"]
    asyncio.run(run())


def test_in_the_hole_the_video_brings_no_parities_of_its_own_and_keeps_to_the_room():
    sender = lane.LaneSender(lw.LaneCipher(1, lw.HOST, *lw.keys(b"\x05" * 32, lw.ticket_digest("t"))), rate=4_000_000,
                             now=0.0)
    sender.set_rtt(0.208)
    sender.ctl.loss = sender.ctl.last_loss = 0.12
    assert sender._fec_params(False)[1] >= 3
    sender.set_hole(lane.HoleState(True, None, 0.0, 0.12), 0.1)
    assert sender._fec_params(False)[1] == sender._fec_params(True, 50)[1] == 0
    assert sender.media_rate() == int(0.9 * sender.rate)
    sender.set_hole(lane.HoleState(True, 1_000_000.0), 0.2)
    assert sender.rate == int(lane.RateController.ROOM_SHARE * 1_000_000), "less room counts at once"
    sender.submit(bytes(60_000), True, now=0.2)
    assert sender._pace_rate(0.2) <= 1_000_000
    sender.set_hole(lane.HoleState(False, 1_000_000.0), 0.3)
    assert sender.ctl.hole is None and sender._fec_params(False)[1] >= 3, "an older peer: the lane's own ways"


@pytest.mark.parametrize("hole", [True, False])
def test_a_video_in_the_hole_punches_no_second_one(monkeypatch, hole):
    asked, posted = [], []

    async def gather(endpoint, mode, reflectors):
        asked.append((mode, tuple(reflectors)))
        return [lane.lp.Candidate("host", "192.168.1.5", 4000, 2000)]

    async def relay():
        asked.append("relay")

    async def run():
        endpoint = await lane.LaneEndpoint.create(host="127.0.0.1", v6=False)
        viewer = lane.ViewerLane("on", b"d" * 32, posted.append, reflectors=("203.0.113.9:1",), endpoint=endpoint,
                                 gather_fn=gather, relay_fn=relay, p2p_udp_fn=lambda: (5555, hole))
        viewer.start()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if posted:
                break
        viewer.close()
        host_posts = []
        host = lane.HostLane({"mode": "on", "digest": (b"d" * 32).hex(), "reflectors": ["203.0.113.9:1"]},
                             host_posts.append, endpoint=endpoint, gather_fn=gather)
        asked_before = len(asked)
        await host.on_message({**posted[0], "cands": [] if hole else posted[0]["cands"]})
        offer = next(m for m in host_posts if m["t"] == "lane-offer")
        host.close()
        endpoint.close()
        return offer, asked[asked_before:]
    offer, host_asked = asyncio.run(run())
    if hole:
        assert posted[0]["hole"] == 1 and "relay" not in asked and asked == [("lan", ())]
        assert offer["cands"] == [] and host_asked == []
    else:
        assert "hole" not in posted[0] and "relay" in asked and ("on", ("203.0.113.9:1",)) in asked
        assert offer["cands"] and host_asked


def test_a_hole_that_lets_nothing_through_is_left_for_a_path_of_its_own(monkeypatch):
    async def run():
        viewer = lane.ViewerLane("on", b"d" * 32, lambda m: None, p2p_udp_fn=lambda: (5555, True))
        starts = []
        monkeypatch.setattr(viewer, "start", lambda: starts.append(viewer.hole_failed))
        viewer.in_hole = True
        viewer.link = link = SimpleNamespace(state="closed", why="no-pair", gen=1)
        viewer._changed(link)
        wait = viewer.retry_timer.when() - asyncio.get_running_loop().time()
        assert viewer.hole_failed and 1.0 < wait < 1.2, "at once, but the host refuses a second hello within a second"
        await asyncio.sleep(wait + 0.05)
        assert starts == [True]
        viewer.close()
        viewer.link = link = SimpleNamespace(state="ready", why="", gen=1)
        viewer._changed(link)
        assert not viewer.hole_failed
    asyncio.run(run())


def test_a_large_frame_is_waited_for_while_it_is_still_coming_in():
    keys = lw.keys(b"\x04" * 32, lw.ticket_digest("t"))
    host = lw.LaneCipher(2, lw.HOST, *keys)
    rx = lane.LaneReceiver(lw.LaneCipher(2, lw.VIEWER, *keys), now=0.0)

    def feed(frags, t, step):
        for frag in frags:
            packet = host.seal_msg(frag)
            rx.on_packet(host.next_pseq - 1, frag, len(packet), t)
            t += step
        return t
    t = feed(lw.fragment(bytes(3000), 0, 0, key=True), 0.0, 0.001)
    t = feed(lw.fragment(bytes(110_000), 1, 0, key=False), t, 0.02)  # two seconds of it
    assert t > 1.8 and [f.frame for f in rx.pop_frames()] == [0, 1] and rx.stats["plis"] == rx.stats["missed"] == 0
    feed(lw.fragment(bytes(110_000), 2, 0, key=False)[:20], t, 0.01)  # and one that stops half way
    rx.poll(t + 1.5)
    assert rx.stats["missed"] == 1 and rx.key_wanted


def test_a_lane_that_keeps_dying_young_is_asked_for_less_and_less(monkeypatch):
    delays = []

    async def run():
        viewer = lane.ViewerLane("on", b"d" * 32, lambda m: None)
        monkeypatch.setattr(asyncio.get_running_loop(), "call_later",
                            lambda delay, fn, *a: delays.append(delay) or SimpleNamespace(cancel=lambda: None),
                            raising=False)
        for _ in range(7):
            viewer.link = link = SimpleNamespace(state="ready", why="silent", gen=1)
            viewer._changed(link)
            link.state = "closed"
            viewer._changed(link)
            viewer.retry_timer = None
        viewer.link = link = SimpleNamespace(state="ready", why="silent", gen=1)
        viewer._changed(link)
        viewer.ready_at -= lane.WORKED_AFTER + 1
        link.state = "closed"
        viewer._changed(link)
    asyncio.run(run())
    assert delays == [30, 60, 120, 240, 480, 600, 600, 30]


def test_the_video_stays_on_the_lane_however_slow_it_is():
    from agent_nexus import vnc
    session = vnc.Session(SimpleNamespace(), SimpleNamespace(write=lambda data: written.append(data)), "host",
                          lane={"mode": "on", "digest": "00" * 32})
    written = []
    session.ext, session._want_h264 = True, lambda: True
    session.flow.rtts.append((time.monotonic(), 0.005))
    session.lane = SimpleNamespace(usable=True, gen=1, sender=SimpleNamespace(frame=7), link=SimpleNamespace(srtt=0.8))
    session._lane_switch()
    assert session.on_lane and len(written) == 1 and b'"on":true' in written[0]
    session._lane_switch()
    assert session.on_lane and len(written) == 1, "no going back and forth"
    session.lane.usable = False  # nothing gets through any more: now the stream takes over
    session._lane_switch()
    assert not session.on_lane and b'"on":false' in written[1]


def test_more_updates_in_flight_on_a_long_path_only_while_it_does_not_queue():
    from agent_nexus import vnc
    import time
    flow = vnc.Flow()
    assert flow.count_limit() == vnc.MAX_INFLIGHT
    now = time.monotonic()
    flow.rtts.append((now, 0.01))
    assert flow.count_limit() == vnc.MAX_INFLIGHT
    flow.rtts.clear()
    flow.rtts.append((now, 0.208))
    assert flow.count_limit() == 18
    flow.rtts.extend([(now, 0.95)] * 4)
    assert flow.count_limit() == vnc.MAX_INFLIGHT, "the link queues: no more on top"
