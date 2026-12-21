"""Source handoff and codec-affinity probes with synthetic objects and clocks only."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_nexus import vnc
from agent_nexus.vnc_product_media_trace import HANDOFF_REPORTS, ProductMediaTrace

DELAY = 104_006_000
RATE_GAP = 2_000_000_000


class Clock:
    ns = 0

    def __call__(self):
        return self.ns

    def add(self, ns):
        self.ns += ns


@pytest.mark.parametrize("stage", [
    "codec_tail", "worker_to_loop_callback", "loop_callback_to_resume",
    "cursor_future", "cursor_pack", "body", "drain", "codec_reopen",
])
def test_real_writer_only_attributes_same_au_prewrite_delay(stage, caplog):
    clock = Clock()
    trace = ProductMediaTrace(clock=clock)
    writes = []
    expected = vnc._framebuffer_update_body([
        bytes.fromhex("0000000000400020000000320000000400000001") + b"DATA"])
    original = vnc._framebuffer_update_body

    def pack(rects):
        if stage == "body":
            clock.add(DELAY)
        return original(rects)

    async def drain():
        if stage == "drain":
            clock.add(DELAY)

    async def scenario():
        host = object.__new__(vnc.Session)
        host.on_lane = host.continuous = False
        host.ahead = None
        host.flow = SimpleNamespace(enabled=False)
        host.writer = SimpleNamespace(write=writes.append)
        host._drain = drain
        host._interval = lambda: 1 / 60
        host.stats = vnc.SessionStats()
        host._media_trace = host._product_media_trace = trace
        host._trace_last_raw_id, host._trace_pace_id = 1, 2
        trace.next_id(); trace.next_id()
        # Even with a preceding 2 s reopen, the next encode/writer may be fast.
        if stage == "codec_reopen":
            trace.stamp("rate_close_begin", 2)
            clock.add(100_000_000)
            trace.stamp("rate_close_end", 2)
            trace.stamp("codec_open_worker_begin", 2)
            clock.add(RATE_GAP - 100_000_000)
            trace.stamp("codec_open_worker_end", 2)

        for n in range(3):  # equal payload; only the middle AU has an injected delay
            active = n == 1
            encode = trace.next_id()
            for name, delay_before in (
                ("codec_api_end", None), ("encode_worker_end", "codec_tail"),
                ("encode_ready_callback", "worker_to_loop_callback"),
                ("encode_resume", "loop_callback_to_resume"),
                ("cursor_wait_begin", None), ("cursor_future_done", "cursor_future"),
                ("cursor_pack_begin", None), ("cursor_pack_end", "cursor_pack"), ("cursor_wait_end", None),
            ):
                if active and delay_before == stage:
                    clock.add(DELAY)
                trace.stamp(name, encode)
            with patch.object(vnc, "_framebuffer_update_body", pack if active else original):
                await host._write_h264_au(b"DATA", (64, 32), True, 0.0, None, trace=trace, encode_id=encode)
            clock.add(10_000_000)

    with caplog.at_level("INFO", logger=vnc.log.name):
        asyncio.run(scenario())
    assert writes == [expected] * 3
    reports = [json.loads(rec.args[0]) for rec in caplog.records if rec.msg == "remote desktop media handoff: %s"]
    if stage in ("drain", "codec_reopen"):
        assert reports == []
    else:
        assert len(reports) == 1
        report, = reports
        assert report["encode"] == 5 and report["au"] == 6 and report["pace"] == 2
        assert report["anchor"] == "codec_api_end" and report["handoff_ns"] == DELAY
        assert report["phase_ns"][stage] == DELAY
        if stage != "body":
            assert report["phase_ns"]["body"] == 0
        assert not report["rate_context"]


def test_cursor_worker_result_and_synchronous_pixel_packing_have_separate_markers():
    from PIL import Image

    clock = Clock()
    trace = ProductMediaTrace(clock=clock)
    host = object.__new__(vnc.Session)
    host.fb, host.screen, host.cursor_key = (64, 32), SimpleNamespace(width=64), None
    image = Image.new("RGBA", (3, 2), (1, 2, 3, 255))
    expected_fmt = vnc.PixelFormat()

    def raw(pixel):
        clock.add(31_000_000)
        return expected_fmt.raw(pixel)

    host.format = SimpleNamespace(raw=raw)

    async def scenario():
        async def wait_for_shape(future, _reason):
            assert not future.done()
            clock.add(73_006_000)
            future.set_result((1, (1, 1), image))
            return await future

        host._bounded = wait_for_shape
        future = asyncio.get_running_loop().create_future()
        trace.stamp("cursor_wait_begin", 7, value=1)
        result = await host._cursor_rect(future, _observation=(trace, 7))
        trace.stamp("cursor_wait_end", 7, value=int(bool(result)))
        return result

    rect = asyncio.run(scenario())
    parts = {e.kind: e.ns for e in trace.snapshot()}
    assert parts["cursor_future_done"] - parts["cursor_wait_begin"] == 73_006_000
    assert parts["cursor_pack_end"] - parts["cursor_pack_begin"] == 31_000_000
    assert parts["cursor_wait_end"] - parts["cursor_wait_begin"] == DELAY
    assert rect[-2:] == b"\xe0\xe0"


class Codec:
    width, height, fps, chroma = 64, 32, None, "420"

    def __init__(self, name, clock, rate=20_000_000):
        self.name, self.bitrate, self.clock = name, rate, clock
        self.changes, self.closed = [], 0

    def set_bitrate(self, value):
        self.changes.append(value)
        if self.name != "h264_nvenc":
            return False
        self.bitrate = value
        return True

    def close(self):
        self.closed += 1
        self.clock.add(DELAY)


def test_five_second_nvenc_floor_is_permission_not_a_timer():
    clock = Clock()
    trace = ProductMediaTrace(clock=clock)
    host = object.__new__(vnc.Session)
    host._product_media_trace, host._trace_pace_id, host.retuned_at = trace, 1, 100.0
    encoder = host.encoder = Codec("h264_nvenc", clock)
    host._cap = lambda: 30_000_000
    rate = [20_000_000]
    host._bitrate = lambda: rate[0]
    for i in range(1, 15):
        clock.ns = i * 1_000_000_000
        host._retune(100 + i)
    assert not encoder.changes and not trace.snapshot()
    rate[0] = 16_000_000  # outside hysteresis, but a small drop with 1.25 ratio
    host._retune(104.999)
    assert [e.kind for e in trace.snapshot()] == ["rate_idr_held"]
    host._retune(105.0)
    assert encoder.changes == [16_000_000] and host.retuned_at == 105.0
    assert [e.kind for e in trace.snapshot()][-2:] == ["rate_set_begin", "rate_set_end"]
    assert trace.snapshot()[-1].ns == trace.snapshot()[-2].ns  # no fake periodic sleep
    assert encoder.closed == 0


def test_fixed_rate_reopen_is_earlier_than_the_new_au():
    clock = Clock()
    trace = ProductMediaTrace(clock=clock)
    host = object.__new__(vnc.Session)
    host._product_media_trace, host._trace_pace_id, host.reopened_at = trace, 1, 100.0
    host.fb, host.warm, host.announced, host.ext = (64, 32), None, {"h264"}, False
    host._cap, host._bitrate = lambda: 30_000_000, lambda: 10_000_000
    original = host.encoder = Codec("h264_qsv", clock)

    def new(width, height, rate):
        assert original.closed == 1 and (width, height, rate) == (64, 32, 10_000_000)
        clock.add(RATE_GAP - DELAY)
        return Codec("h264_qsv", clock, rate)

    host._new_encoder = new
    host._retune(105.0)  # existing fixed encoder comparison is strict > 5 s
    assert host.encoder is original and original.closed == 0
    assert trace.snapshot()[-1].kind == "rate_reopen_held"
    host._retune(105.001)
    assert host.encoder is None and host.reopened_at == 105.001

    async def run():
        def execute(_pool, worker, *args):
            future = asyncio.get_running_loop().create_future()
            future.set_result(worker(*args))
            return future

        loop = SimpleNamespace(run_in_executor=execute)
        with patch.object(vnc, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)):
            return await host._encoder()

    replacement = asyncio.run(run())
    assert replacement is host.encoder and host.full and replacement is not original
    entries = {e.kind: e.ns for e in trace.snapshot()}
    assert entries["rate_close_end"] - entries["rate_close_begin"] == DELAY
    assert entries["codec_open_worker_end"] - entries["codec_open_worker_begin"] == RATE_GAP - DELAY
    assert entries["codec_open_resume"] == RATE_GAP
    trace.stamp("codec_api_end", 2)
    trace.stamp("encode_worker_end", 2)
    trace.stamp("inline_au_assembly_begin", 3, 2)
    trace.stamp("writer_enter", 3)
    assert trace.handoff_report(3, 2, 1) is None  # a long earlier reopen is not post-encode delay
    trace.stamp("codec_api_end", 4)
    trace.stamp("encode_worker_end", 4)
    clock.add(DELAY)
    trace.stamp("encode_resume", 4)
    trace.stamp("inline_au_assembly_begin", 5, 4)
    trace.stamp("writer_enter", 5)
    report = trace.handoff_report(5, 4, 1)
    assert report["handoff_ns"] == report["phase_ns"]["worker_to_resume"] == DELAY
    assert "codec_open_resume" in {e.kind for e in report["rate_context"]}


def test_bounded_report_rate_link_and_clock_reset():
    clock = Clock()
    trace = ProductMediaTrace(clock=clock)

    def build(i, related=None):
        trace.stamp("encode_worker_end", i)
        clock.add(DELAY)
        trace.stamp("inline_au_assembly_begin", i + 1, i if related is None else related)
        trace.stamp("writer_enter", i + 1, 987654)  # no fence identifiers exported
        return trace.handoff_report(i + 1, i, 7)

    assert build(100, 99) is None
    first = build(102)
    assert first["anchor"] == "encode_worker_end" and "987654" not in json.dumps(first)
    assert build(104) is None  # per-session rate limiter
    emitted = 1
    for i in range(110, 150, 2):
        clock.add(1_000_000_000)
        emitted += int(build(i) is not None)
    assert emitted == HANDOFF_REPORTS
    clock.ns = 1
    assert build(152) is None
