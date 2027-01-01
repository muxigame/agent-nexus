"""What a computer plays, heard by the viewers of its screen (agent_nexus/sound.py, vnc.Session, lane.py, remote.py)."""
from __future__ import annotations

import asyncio
import base64
import math
import struct
import time

import pytest
from test_controlled import _said, _until, _viewer_of
from test_desktop_ext import _ext, _server_messages

from agent_nexus import lane, lane_wire, sound

TONE = b"".join(struct.pack("<hh", int(9000 * math.sin(2 * math.pi * 400 * n / 48000)), 0) for n in range(sound.FRAME))


def _decoded(packets) -> list[int]:
    """The left samples."""
    import av
    decoder = av.CodecContext.create("libopus", "r")
    decoder.sample_rate, decoder.layout = sound.RATE, "stereo"
    out = []
    for packet in packets:
        for frame in decoder.decode(av.Packet(packet)):
            assert frame.format.name == "s16"
            out += memoryview(bytes(frame.planes[0]))[:frame.samples * 4].cast("h")[::2]
    return out


def test_20_ms_packets_whatever_the_chunks_and_none_while_nothing_plays():
    pytest.importorskip("av")
    quiet = bytes(len(TONE))
    chunks = [TONE * 3, TONE[:400], TONE[400:], *[TONE] * 46, *[quiet] * 200, *[TONE] * 10]
    made = list(sound.packets(iter([("s16", chunk) for chunk in chunks]), 100))
    numbers = [number for number, _ in made]
    assert numbers[:50] == list(range(101, 151)), "counted on from where it was"
    assert numbers[-10:] == list(range(351, 361)), "the silence counts"
    assert len(made) == 60 + sound.SILENT_PACKETS
    assert max(len(packet) for _, packet in made) < 800
    heard = _decoded([packet for _, packet in made[:50]])[9600:19200]
    level = 2 / len(heard) * math.hypot(sum(v * math.cos(2 * math.pi * 400 * n / 48000) for n, v in enumerate(heard)),
                                        sum(v * math.sin(2 * math.pi * 400 * n / 48000) for n, v in enumerate(heard)))
    assert 8500 < level < 9500


def test_floats_side_by_side_as_the_mac_has_them():
    pytest.importorskip("av")
    left = struct.pack("<960f", *[0.5 * math.sin(2 * math.pi * 400 * n / 48000) for n in range(960)])
    made = list(sound.packets(iter([("fltp", left + bytes(len(left)))] * 30)))
    assert len(made) == 30
    assert 15000 < max(_decoded([packet for _, packet in made])[9600:]) < 17500


async def test_one_capture_for_all_who_listen_and_none_for_nobody(monkeypatch):
    runs = []

    def packets(chunks, number):
        runs.append(stop := chunks)
        while not stop.is_set():
            time.sleep(0.002)
            number += 1
            yield number, b"x"
    monkeypatch.setattr(sound, "packets", packets)
    for name in ("_mac", "_windows", "_linux"):
        monkeypatch.setattr(sound, name, lambda stop: stop)
    shared, a, b = sound.Sound(), [], []
    leave_a = shared.listen(lambda number, _: a.append(number))
    leave_b = shared.listen(lambda number, _: b.append(number))
    await _until(lambda: len(a) > 5 and len(b) > 5)
    assert len(runs) == 1
    leave_a()
    had = len(a)
    await _until(lambda: b[-1] > a[-1] + 5)
    assert len(a) == had and not runs[0].is_set()
    leave_b()
    assert runs[0].is_set()
    await asyncio.sleep(0.05)
    c = []
    leave = shared.listen(lambda number, _: c.append(number))
    await _until(lambda: c)
    assert c[0] > b[-1], "no number comes twice"
    leave()


async def test_a_capture_that_fails_is_tried_again(monkeypatch):
    monkeypatch.setattr(sound, "RETRY_S", 0.01)
    tries = []

    def source(stop):
        tries.append(stop)
        if len(tries) < 3:
            raise OSError("no device")
        yield "s16", TONE
        stop.wait()
    monkeypatch.setattr(sound, "packets", lambda chunks, number: ((n, data) for n, (_, data) in enumerate(chunks, number + 1)))
    for name in ("_mac", "_windows", "_linux"):
        monkeypatch.setattr(sound, name, source)
    shared, heard = sound.Sound(), []
    leave = shared.listen(lambda *packet: heard.append(packet))
    await _until(lambda: heard)
    assert len(tries) == 3 and heard == [(1, TONE)]
    leave()


async def test_a_viewer_hears_it_when_it_asks(monkeypatch, tmp_path):
    shared = sound.Sound()
    shared._run = lambda loop, stop: None
    monkeypatch.setattr(sound, "sound", shared)
    monkeypatch.setattr(sound, "available", lambda: True)
    start, _events = _viewer_of(monkeypatch, tmp_path)
    reader, writer, session, hello = await start()
    assert "sound" in hello["features"] and not shared.listeners, "only when asked"
    writer.write(_ext({"t": "sound", "on": True}))
    await _until(lambda: shared.listeners)
    shared._spread(shared.stop, 7, b"opus")
    message = (await _server_messages(reader, _said("sound")))[-1][1]
    assert message == {"t": "sound", "n": 7, "d": base64.b64encode(b"opus").decode()}
    room, drain = asyncio.Event(), session._drain
    session._drain = room.wait  # the link is behind
    for number in range(8, 23):
        shared._spread(shared.stop, number, b"opus")
        await asyncio.sleep(0)
    session._drain = drain
    room.set()
    came = []
    while 22 not in came:
        came.append((await _server_messages(reader, _said("sound")))[-1][1]["n"])
    assert came == [8, *range(13, 23)], "the newest 0.2 s, in order"

    class Lane:
        sent = []

        def sound(self, *packet):
            self.sent.append(packet)
            return True

        def close(self):
            pass
    session.lane = Lane()
    shared._spread(shared.stop, 23, b"lane")
    assert Lane.sent == [(23, b"lane")]
    session.lane = None
    writer.write(_ext({"t": "sound", "on": False}))
    await _until(lambda: not shared.listeners)
    writer.write(_ext({"t": "sound", "on": True}))
    await _until(lambda: shared.listeners)
    writer.close()
    await _until(lambda: not shared.listeners)


def test_the_packets_of_a_datagram():
    packets = tuple((number, bytes([number]) * 300) for number in (9, 8, 7))
    assert lane_wire.decode(lane_wire.SOUND, lane_wire.Sound(packets).pack()) == lane_wire.Sound(packets)
    large = tuple((number, bytes(600)) for number in (9, 8, 7))
    assert lane_wire.decode(lane_wire.SOUND, lane_wire.Sound(large).pack()).packets == large[:1], "the newest, and what fits"
    body = lane_wire.Sound(packets).pack()
    assert lane_wire.decode(lane_wire.SOUND, body[:-1]) is None and lane_wire.decode(lane_wire.SOUND, body + b"abc") is None


async def test_over_the_lane_a_lost_datagram_loses_nothing_and_nothing_comes_twice():
    private, public = lane_wire.keypair()
    theirs, their_public = lane_wire.keypair()
    digest = lane_wire.ticket_digest("ticket")
    keys = lane_wire.derive(private, their_public, digest)
    sent, heard = [], []

    class Endpoint:
        def sendto(self, data, addr):
            sent.append(data)
    host = lane.LaneLink(Endpoint(), lane_wire.HOST, 5, *keys, 1, [])
    viewer = lane.LaneLink(Endpoint(), lane_wire.VIEWER, 5, *lane_wire.derive(theirs, public, digest), 1, [], on_sound=lambda *packet: heard.append(packet))
    for number in range(1, 9):
        host.sound(number, b"%d" % number)
    for at, data in enumerate(sent):
        if at not in (2, 3, 6):
            viewer._datagram(data, ("127.0.0.1", 1))
            viewer._datagram(data, ("127.0.0.1", 1))
    assert heard == [(number, b"%d" % number) for number in range(1, 9)]
    sent.clear()
    host.sender.ctl.hole = object()  # the hole repairs what is lost
    host.sound(9, b"9")
    assert lane_wire.decode(lane_wire.SOUND, viewer.cipher.open(sent[0])[2]).packets == ((9, b"9"),)
