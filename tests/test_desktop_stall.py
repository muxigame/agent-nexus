"""Remote desktop: input that blocks does not stall the picture, stuck threads and a wedged link end the
session (the viewer reconnects), and the per-session numbers in the log (docs/design.md §22)."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import struct
import threading
import time

import pytest
from test_desktop_video import (
    NoisyScreen,
    _handshake,
    _messages,
    _push_session,
    _session_pair,
)


class SlowInput:
    """Like SendInput behind a slow low-level hook: every event takes ``delay``; the first ``block`` one
    takes ``block_for`` (a secure desktop)."""

    def __init__(self, screen, delay=0.0, block_for=0.0):
        self.screen, self.delay, self.block_for = screen, delay, block_for
        self.events = []

    def pointer(self, mask, x, y):
        if self.block_for and not self.events:
            time.sleep(self.block_for)
        time.sleep(self.delay)
        self.events.append(("pointer", mask, x, y))

    def key(self, down, keysym):
        self.events.append(("key", down, keysym))


def _with_input(monkeypatch, vnc, **kwargs):
    made = []
    monkeypatch.setattr(vnc, "make_input", lambda screen: made.append(SlowInput(screen, **kwargs)) or made[-1])
    return made


@pytest.mark.parametrize("kwargs", [{"delay": 0.03}, {"block_for": 2.0}])
def test_slow_or_blocked_input_does_not_stop_the_picture(monkeypatch, kwargs):
    """Before: input was injected inline in the message reader, so the fence answers behind it waited --
    30 ms injections against 10 ms pointer moves cut 60 fps to a few, and one injection that blocked
    stopped the picture until the stall timeout ended the session."""
    vnc = _push_session(monkeypatch, NoisyScreen)
    made = _with_input(monkeypatch, vnc, **kwargs)
    monkeypatch.setattr(vnc, "FRAME_INTERVAL", 1 / 30)

    async def scenario():
        server, reader, writer = await _session_pair(
            vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.QUALITY_BASE + 9])
        await _messages(reader, writer, 0.3)

        async def moves():
            for i in range(150):  # a drag: a move every 10 ms, the button held
                writer.write(struct.pack(">BBHH", 5, 1, i % 64, 10))
                await asyncio.sleep(0.01)
        mover = asyncio.create_task(moves())
        log = []
        await _messages(reader, writer, 1.5, log)
        await mover
        frames = [at for at, kind, _ in log if kind == "update"]
        gaps = [b - a for a, b in itertools.pairwise(frames)]
        assert len(frames) >= 25, len(frames)  # ~30 fps throughout
        assert max(gaps) < 0.3, max(gaps)
        await asyncio.sleep(kwargs.get("block_for", 0) + 0.3)
        events = made[0].events
        assert events and events[-1][:2] == ("pointer", 1)
        assert len(events) < 150 if kwargs.get("block_for") else True  # moves waiting were merged
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_input_queue_merges_moves_keeps_clicks_and_keys_in_order(monkeypatch):
    from agent_nexus import vnc
    session = vnc.Session(None, None, "host")
    session._queue_input("pointer", 0, 1, 1)
    session._queue_input("pointer", 0, 2, 2)  # merged into the one before
    session._queue_input("pointer", 1, 2, 2)  # a press: kept
    session._queue_input("pointer", 1, 5, 5)
    session._queue_input("pointer", 1, 9, 9)  # a drag: one move
    session._queue_input("key", True, 0x61)
    session._queue_input("pointer", 1, 10, 10)  # after a key: not merged across it
    session._queue_input("pointer", 0, 10, 10)  # the release
    assert [(kind, args) for kind, args, _ in session.inputs] == [
        ("pointer", (0, 2, 2)), ("pointer", (1, 2, 2)), ("pointer", (1, 9, 9)),  # the press keeps its place
        ("key", (True, 0x61)), ("pointer", (1, 10, 10)), ("pointer", (0, 10, 10))]
    assert session.stats.merged == 2 and session.input_ready.is_set()
    monkeypatch.setattr(vnc, "INPUT_QUEUE_MAX", 6)
    session._queue_input("pointer", 0, 11, 11)  # full: a move is dropped, counted
    assert len(session.inputs) == 6 and session.stats.dropped == 1
    session._queue_input("key", False, 0x61)  # full: a release takes the place of the oldest move
    assert [(kind, args) for kind, args, _ in session.inputs] == [
        ("pointer", (1, 2, 2)), ("pointer", (1, 9, 9)), ("key", (True, 0x61)), ("pointer", (1, 10, 10)),
        ("pointer", (0, 10, 10)), ("key", (False, 0x61))]
    assert session.stats.dropped == 2


def test_a_full_queue_never_drops_a_release(monkeypatch):
    """Before: at INPUT_QUEUE_MAX the newest event was dropped whatever it was -- a key held through a
    blocked injection filled the queue with autorepeats and its key-up was lost: the key stayed down."""
    from agent_nexus import vnc
    monkeypatch.setattr(vnc, "INPUT_QUEUE_MAX", 8)
    session = vnc.Session(None, None, "host")
    session._queue_input("pointer", 1, 5, 5)
    session._queue_input("key", True, 0x61)
    for _ in range(40):  # autorepeat
        session._queue_input("key", True, 0x61)
    session._queue_input("key", False, 0x61)
    session._queue_input("pointer", 0, 5, 5)
    kept = [(kind, args) for kind, args, _ in session.inputs]
    assert len(kept) == 8 and kept[:2] == [("pointer", (1, 5, 5)), ("key", (True, 0x61))]
    assert kept[-2:] == [("key", (False, 0x61)), ("pointer", (0, 5, 5))]
    # nothing to make room with: a new press is dropped, a release still goes in (up to the hard cap)
    session.inputs.clear()
    for keysym in range(0x61, 0x69):
        session._queue_input("key", True, keysym)
    session._queue_input("key", True, 0x70)
    session._queue_input("key", False, 0x61)
    assert [args for _, args, _ in session.inputs][-1] == (False, 0x61) and len(session.inputs) == 9
    assert (True, 0x70) not in [args for _, args, _ in session.inputs]


def test_a_held_key_through_a_blocked_injection_is_released(monkeypatch):
    """A key held (autorepeat) while injection is blocked: once it resumes, the key-up still arrives."""
    vnc = _push_session(monkeypatch, NoisyScreen)
    made = _with_input(monkeypatch, vnc, block_for=1.0)
    monkeypatch.setattr(vnc, "INPUT_QUEUE_MAX", 16)

    async def scenario():
        server, reader, writer = await _session_pair(
            vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.QUALITY_BASE + 9])
        await _messages(reader, writer, 0.2)
        writer.write(struct.pack(">BBHH", 5, 0, 3, 3))  # injection blocks on this one
        for _ in range(100):
            writer.write(struct.pack(">BBxxI", 4, 1, 0x61))
        writer.write(struct.pack(">BBxxI", 4, 0, 0x61))
        await _messages(reader, writer, 1.6)
        writer.close()
        server.close()

    asyncio.run(scenario())
    keys = [event for event in made[0].events if event[0] == "key"]
    assert keys[0] == ("key", True, 0x61) and keys[-1] == ("key", False, 0x61), keys[-3:]
    assert len(keys) <= 16


def test_keys_and_buttons_down_when_the_session_ends_are_released(monkeypatch):
    """The viewer left between a press and its release (or the release still waited): before, the key or
    the button stayed down on that machine."""
    vnc = _push_session(monkeypatch, NoisyScreen)
    made = _with_input(monkeypatch, vnc, block_for=0.6)

    async def scenario():
        server, reader, writer = await _session_pair(
            vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.QUALITY_BASE + 9])
        await _messages(reader, writer, 0.2)
        writer.write(struct.pack(">BBHH", 5, 1, 7, 8))  # a press: injected (blocking a while)
        writer.write(struct.pack(">BBHH", 5, 0, 7, 8))  # its release, still waiting when the viewer leaves
        await _messages(reader, writer, 0.2)
        writer.close()
        server.close()
        await asyncio.sleep(1.0)

    asyncio.run(scenario())
    events = made[0].events
    assert events[0][:2] == ("pointer", 1) and events[-1][:2] == ("pointer", 0), events

    from agent_nexus import vnc as module
    session = module.Session(None, None, "host")
    session.input = SlowInput(None)
    session._held("key", (True, 0x61))
    session._held("key", (True, 0xFFE1))
    session._held("key", (False, 0xFFE1))
    session._release_held()
    session.injecting.shutdown(wait=True)
    assert session.input.events == [("key", False, 0x61)]


def test_the_heartbeat_goes_on_while_the_capture_fails(monkeypatch):
    """Lock screen / UAC: the capture fails and is retried. Before, the host sent nothing meanwhile, and
    the viewer (linkStuck, 10 s of silence) took the session for wedged and reconnected over and over."""
    failing = {"on": False}

    class LockedScreen(NoisyScreen):
        def grab_raw(self):
            if failing["on"]:
                raise OSError("the secure desktop")
            return super().grab_raw()

    vnc = _push_session(monkeypatch, LockedScreen)

    async def scenario():
        server, reader, writer = await _session_pair(
            vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE, vnc.ANX_KEEPALIVE, vnc.QUALITY_BASE + 6])
        await _messages(reader, writer, 0.4)
        failing["on"] = True
        await _messages(reader, writer, 0.5)
        updates, fences = await _messages(reader, writer, 2.0)
        writer.close()
        server.close()
        return updates, fences

    updates, fences = asyncio.run(scenario())
    assert updates == 0 and fences >= 3, (updates, fences)


def test_a_stuck_capture_ends_the_session(monkeypatch, caplog):
    """A capture thread that never comes back held the session on one picture for good; now the session
    ends after WORK_TIMEOUT and the viewer reconnects (with fresh threads)."""
    release = threading.Event()

    class StuckScreen(NoisyScreen):
        def grab_raw(self):
            self.n += 1
            if self.n > 3:
                release.wait(5)
            return super().grab_raw()

    vnc = _push_session(monkeypatch, StuckScreen)
    monkeypatch.setattr(vnc, "WORK_TIMEOUT", 0.4)

    async def scenario():
        ended = asyncio.Event()

        async def serve(reader, writer):  # as the remote hub: the stream closes when the session ends
            await vnc.Session(reader, writer, "host").run()
            writer.close()
            ended.set()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [vnc.H264, vnc.FENCE]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        started = time.monotonic()
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):  # the session closes
            for _ in range(30):  # requests: the frames come until the capture sticks
                writer.write(struct.pack(">BBHHHH", 3, 1, 0, 0, 64, 48))
                await _messages(reader, writer, 0.1)
        await asyncio.wait_for(ended.wait(), 3)
        assert time.monotonic() - started < 3  # not when the capture comes back (5 s)
        release.set()
        server.close()

    with caplog.at_level(logging.INFO, logger="agent_nexus.vnc"):
        asyncio.run(scenario())
    assert "screen capture did not come back" in caplog.text
    assert "remote desktop session ended (the screen capture is stuck)" in caplog.text


def test_a_link_that_takes_nothing_ends_the_send(monkeypatch):
    from agent_nexus import vnc
    monkeypatch.setattr(vnc, "STALL_TIMEOUT", 0.2)

    class Wedged:
        def write(self, data):
            pass

        async def drain(self):
            await asyncio.sleep(60)

    session = vnc.Session(None, Wedged(), "host")

    async def scenario():
        started = time.monotonic()
        with pytest.raises(ConnectionError, match="took nothing"):
            await session._send([b""])
        assert time.monotonic() - started < 1

    asyncio.run(scenario())


def test_session_stats_line(monkeypatch):
    from agent_nexus import vnc
    stats = vnc.SessionStats(now=100.0)
    t = 100.0
    for gap in [1 / 60] * 50 + [0.2] + [1 / 60] * 10 + [5.0] + [1 / 60] * 5:  # a hitch; a still pause
        t += gap
        stats.frame(1000, 1 / 60, now=t)
    stats.captures += [0.01, 0.02, 0.09]
    stats.inputs += [0.001, 0.4]
    stats.merged, stats.input_queue_max = 7, 3
    flow = vnc.Flow()
    line = stats.line(flow, 8_000_000, now=t)
    assert "67 frames" in line and "1 hitches" in line and "max 200 ms" in line
    assert "capture p95 90 / max 90 ms" in line and "input 2 (p95 400 / max 400 ms, queue max 3, merged 7" in line
    assert "no fences" in line
    assert stats.frames == 0 and stats.intervals == [] and stats.total_frames == 67  # a new window
    assert stats.summary(now=t) .startswith("0h00m") and "1 hitches, longest gap while moving 200 ms" in stats.summary(now=t)


def test_the_session_logs_its_numbers(monkeypatch, caplog):
    vnc = _push_session(monkeypatch, NoisyScreen)
    monkeypatch.setattr(vnc, "STATS_INTERVAL", 0.3)

    async def scenario():
        server, reader, writer = await _session_pair(vnc, [vnc.H264, vnc.CONTINUOUS_UPDATES, vnc.FENCE])
        await _messages(reader, writer, 0.8)
        writer.close()
        await asyncio.sleep(0.2)
        server.close()

    with caplog.at_level(logging.INFO, logger="agent_nexus.vnc"):
        asyncio.run(scenario())
    assert "remote desktop stats:" in caplog.text and "fps while moving" in caplog.text
    assert "fence RTT min" in caplog.text and "loop lag max" in caplog.text
    assert "remote desktop session ended (the viewer left)" in caplog.text
