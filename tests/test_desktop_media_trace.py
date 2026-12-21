"""Only synthetic bytes, fake codecs, and mock stream/capture objects."""

import asyncio
import struct
import unittest
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_nexus import vnc
from agent_nexus.vnc_h264 import H264Encoder
from agent_nexus.vnc_media_trace import MediaTrace


VIRTUAL_PHASE_NS = {"loop": 104_006_000, "cursor": 87_000_000, "pack": 82_000_000}


class MediaTraceTests(unittest.IsolatedAsyncioTestCase):
    def test_ring_bound_and_relative_clock(self):
        with patch("agent_nexus.vnc_media_trace.perf_counter_ns", side_effect=[100, 110, 120, 130]):
            trace = MediaTrace(2)
            for _ in range(3):
                trace.stamp("test", trace.next_id())
        self.assertEqual([(e.job, e.ns) for e in trace.snapshot()], [(2, 20), (3, 30)])
        with self.assertRaises(ValueError):
            MediaTrace(4097)

    async def test_ahead_job_keeps_id_through_age_rejection_and_fresh_selection(self):
        host = object.__new__(vnc.Session)
        host._media_trace = trace = MediaTrace()
        host._trace_pace_id = trace.next_id()
        host.ahead, host.last_capture, host.capture_cost = None, 0.0, 0.015625
        host.capture, host.last_raw = object(), b"previous"
        host._interval = lambda: 0.015625
        host.stats = SimpleNamespace(captures=[])
        host.screen = SimpleNamespace(grab_raw=Mock(side_effect=[(b"older", (1, 1), True), (b"newer", (1, 1), False)]))
        now = [0.0]

        async def bounded(future, _what):
            return await future

        def execute(_pool, worker, *args):
            future = asyncio.get_running_loop().create_future()
            future.set_result(worker(*args))
            return future

        host._bounded = bounded
        loop = SimpleNamespace(run_in_executor=execute)
        with patch.object(vnc, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)), \
                patch.object(vnc, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _s: None)):
            host._schedule()
            now[0] = 1.0
            self.assertEqual(await host._grab_raw(0.0), (b"newer", (1, 1), True))
        events = trace.snapshot()
        ahead, fresh = [next(e.job for e in events if e.kind == stage)
                        for stage in ("capture_queued_ahead", "capture_queued_fresh")]
        self.assertNotEqual(ahead, fresh)
        for kind in ("candidate_wait_begin", "candidate_wait_end", "candidate_age_ns",
                     "candidate_limit_ns", "capture_replaced_old"):
            self.assertEqual(next(e.job for e in events if e.kind == kind), ahead)
        self.assertEqual({e.job for e in events if e.kind == "screen_grab_end"}, {ahead, fresh})
        self.assertEqual(next(e.job for e in events if e.kind == "capture_selected"), fresh)
        self.assertEqual(host._trace_selected_id, fresh)
        age = next(e.value for e in events if e.kind == "candidate_age_ns")
        limit = next(e.value for e in events if e.kind == "candidate_limit_ns")
        self.assertGreater(age, limit)
        self.assertEqual(limit, 50_000_000)

    async def _run_inline(self, trace, *, encoder_has_au=True, size=(1, 1), series=(None,), clock=None,
                          batches=None, keyframe=False, vt_retry=False):
        host = object.__new__(vnc.Session)
        if trace is not None:
            host._media_trace = trace
            host._trace_selected_id = trace.next_id()
        ctx = SimpleNamespace(pix_fmt="bgr0", encode=Mock(return_value=[b"AU_1", b"AU_2"] if encoder_has_au else []))
        if batches is not None:
            ctx.encode.side_effect = batches
        plane = SimpleNamespace(line_size=4, buffer_size=4, update=Mock())
        frame = SimpleNamespace(width=1, height=1, format=SimpleNamespace(name="bgr0"), planes=[plane],
                                reformat=Mock())
        encoder = object.__new__(H264Encoder)
        encoder._source, encoder.context = frame, ctx
        encoder.av = SimpleNamespace(video=SimpleNamespace(frame=SimpleNamespace(
            PictureType=SimpleNamespace(I=1, NONE=0))))
        encoder.width, encoder.height = size
        frame.reformat.return_value = frame
        encoder.started, encoder.pts, encoder.holds, encoder.name = 0.0, 1, True, "test_codec"
        encoder.reset, encoder.waiting_idr, encoder._vt_retry, encoder._vt_empty = False, 0, None, 0
        if vt_retry:
            encoder.name, encoder._vt_retry, encoder._vt_empty = "h264_videotoolbox", frozenset({"flags"}), 2
            replacement = SimpleNamespace(pix_fmt="nv12", encode=Mock(return_value=[b"\x00\x00\x01\x65new"]))
            encoder.close = Mock()
            encoder._open = Mock(return_value=replacement)
        host.encoding = object()
        host.screen = SimpleNamespace(width=1, height=1)
        host._known_screen, host._interval = (1, 1), lambda: 1 / 60
        host.on_lane = host.relayout = host.continuous = False
        host.full = keyframe
        host.settle = host.encode_failures = 0
        host._lane_switch = host._schedule = lambda: None
        host.pending = asyncio.Event()
        host.stats = SimpleNamespace(encodes=deque(), frame=Mock(), flow=Mock(), cadence=vnc.SessionStats().cadence)
        host.writer = SimpleNamespace(write=Mock())
        host.flow = vnc.Flow()
        host.flow.enabled = True

        async def encoder_get():
            return encoder

        async def grab(**_options):
            return b"fake", (1, 1), True

        async def no_value(*_args):
            pass

        async def await_job(future, _what):
            return await future

        def advance():
            clock[0] += VIRTUAL_PHASE_NS[stage]

        def execute(_pool, worker, *args):
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            if stage == "encode_timeout":
                return future  # a worker that never delivered, no thread is actually started
            result = worker(*args)

            def handoff():
                advance()
                future.set_result(result)

            if stage == "loop":
                loop.call_soon(handoff)  # worker has returned, but its result isn't visible to the awaiter
            else:
                future.set_result(result)
            return future

        def cursor_query():
            if stage not in ("cursor", "pack", "cursor_timeout"):
                return None
            future = asyncio.get_running_loop().create_future()
            if stage == "pack":
                future.set_result(b"fake_cursor")
            return future

        async def cursor_rect(future):
            if future is None:
                return None
            if stage == "cursor":
                def ready():
                    advance()
                    future.set_result(b"fake_cursor")
                asyncio.get_running_loop().call_soon(ready)
            return await future

        pack = vnc._framebuffer_update_body

        def pack_with_injection(rects):
            if stage == "pack":
                advance()
            return pack(rects)

        host._grab, host._encoder = grab, encoder_get
        host._pace = host._drain = no_value
        host._cursor_query, host._cursor_rect = cursor_query, cursor_rect
        host._bounded = await_job
        loop = SimpleNamespace(run_in_executor=execute, get_running_loop=lambda: loop, wait_for=asyncio.wait_for)
        with patch.object(vnc, "asyncio", loop), patch.object(vnc, "_framebuffer_update_body", pack_with_injection):
            for idx, stage in enumerate(series):
                if idx and trace is not None:
                    host._trace_selected_id = trace.next_id()
                if stage in ("encode_timeout", "cursor_timeout"):
                    if stage == "encode_timeout":
                        host._bounded = vnc.Session._bounded.__get__(host)
                    else:
                        host._cursor_rect = vnc.Session._cursor_rect.__get__(host)
                        host._bounded = vnc.Session._bounded.__get__(host)
                    with patch.object(vnc, "WORK_TIMEOUT", 0), self.assertRaises(vnc._Stuck):
                        await host._h264_update()
                else:
                    await host._h264_update()
        return host, plane, ctx

    async def test_codec_and_inline_writer_share_au_identity_without_changing_bytes(self):

        with patch("agent_nexus.vnc_media_trace.perf_counter_ns", side_effect=AssertionError("trace disabled")):
            disabled, _, disabled_ctx = await self._run_inline(None)
        trace = MediaTrace()
        enabled, plane, ctx = await self._run_inline(trace)
        events = trace.snapshot()
        self.assertEqual(enabled.writer.write.call_args_list, disabled.writer.write.call_args_list)
        self.assertEqual(enabled.pending.is_set(), disabled.pending.is_set())
        self.assertEqual(ctx.encode.call_count, disabled_ctx.encode.call_count)
        plane.update.assert_called_once_with(b"fake")
        stages = {e.kind: e for e in events}
        encode = stages["encode_queued"]
        self.assertEqual(encode.related, enabled._trace_selected_id)
        for name in ("source_copy_begin", "source_copy_end", "codec_api_begin", "codec_api_end",
                     "packet_bytes_end", "encode_worker_end", "encode_resume"):
            self.assertEqual(stages[name].job, encode.job)
        au = stages["inline_au_assembly_begin"]
        self.assertEqual(au.related, encode.job)
        for name in ("writer_enter", "writer_return", "drain_return"):
            self.assertEqual(stages[name].job, au.job)
            self.assertEqual(stages[name].related, enabled.flow.seq)
        ordering = [stages[name].ns for name in ("encode_queued", "pixel_prepare_begin", "source_copy_end",
                    "pixel_prepare_end", "codec_api_begin", "codec_api_end", "packet_bytes_end",
                    "encode_worker_end", "encode_resume", "inline_au_assembly_begin", "writer_enter",
                    "writer_return", "drain_return")]
        self.assertEqual(ordering, sorted(ordering))
        prefix = struct.pack(">BxH", 0, 1)
        self.assertTrue(enabled.writer.write.call_args.args[0].startswith(prefix))

        held_trace = MediaTrace()
        held, _, _ = await self._run_inline(held_trace, encoder_has_au=False)
        held.writer.write.assert_not_called()
        self.assertTrue(held.pending.is_set())
        self.assertNotIn("inline_au_assembly_begin", {e.kind for e in held_trace.snapshot()})

        scale_trace = MediaTrace()
        await self._run_inline(scale_trace, size=(2, 1))
        self.assertTrue({"reformat_begin", "reformat_end"} <= {e.kind for e in scale_trace.snapshot()})

    async def test_three_prewrite_stalls_stay_with_their_own_au(self):
        # All updates intentionally return identical bytes. Only local job/AU/Fence
        # identity, not payload equality or adjacent timestamps, can bind the phases.
        clock = [100]
        modes = (None, "loop", "cursor", "pack", None)
        with patch("agent_nexus.vnc_media_trace.perf_counter_ns", side_effect=lambda: clock[0]):
            trace = MediaTrace()
            host, _, _ = await self._run_inline(trace, series=modes, clock=clock)
        events = trace.snapshot()
        by_key = {(event.kind, event.job): event for event in events}
        writes = [event for event in events if event.kind == "writer_enter"]
        self.assertEqual(len(writes), len(modes))
        self.assertEqual(host.writer.write.call_count, len(modes))
        self.assertEqual([event.related for event in writes], list(range(1, len(modes) + 1)))
        self.assertEqual(len({event.job for event in writes}), len(modes))
        for writer, mode in zip(writes, modes):
            with self.subTest(mode=mode):
                au = by_key["inline_au_assembly_begin", writer.job]
                codec = au.related
                loop_gap = by_key["encode_resume", codec].ns - by_key["encode_worker_end", codec].ns
                cursor = by_key["cursor_wait_begin", codec]
                cursor_gap = by_key["cursor_wait_end", codec].ns - cursor.ns
                body_ready = by_key["message_body_ready", writer.job].ns
                pack_gap = body_ready - by_key["message_assembly_begin", writer.job].ns
                self.assertEqual((loop_gap, cursor_gap, pack_gap), tuple(
                    VIRTUAL_PHASE_NS[key] if mode == key else 0 for key in ("loop", "cursor", "pack")
                ))
                self.assertEqual(cursor.value, {"cursor": 1, "pack": 2}.get(mode, 0))
                self.assertEqual(writer.ns - body_ready, 0)  # no simulated Fence bookkeeping stall
                self.assertEqual(by_key["drain_return", writer.job].ns, writer.ns)
                self.assertEqual(by_key["writer_return", writer.job].related, writer.related)

    async def test_short_fresh_update_and_worker_timeouts_keep_old_writer_behavior(self):
        quick = MediaTrace()
        host, _, _ = await self._run_inline(quick)
        host.writer.write.assert_called_once()
        self.assertEqual([event.related for event in quick.snapshot() if event.kind == "writer_enter"], [1])
        for stage in ("encode_timeout", "cursor_timeout"):
            with self.subTest(stage=stage):
                for trace in (None, MediaTrace()):
                    stalled, _, _ = await self._run_inline(trace, series=(stage,))
                    self.assertTrue(stalled.stuck)
                    stalled.writer.write.assert_not_called()
                    self.assertEqual(stalled.flow.seq, 0)
                    if trace is not None:
                        phases = {event.kind for event in trace.snapshot()}
                        self.assertIn("encode_queued", phases)
                        self.assertNotIn("writer_enter", phases)
                        self.assertEqual("encode_resume" in phases, stage == "cursor_timeout")
                        if stage == "cursor_timeout":
                            self.assertIn("cursor_wait_begin", phases)
                            self.assertNotIn("cursor_wait_end", phases)

    async def test_released_idr_filter_does_not_mark_or_send_old_delta(self):
        old_delta, headers, real_idr = b"\x00\x00\x01\x61old", b"\x00\x00\x01\x67sps", b"\x00\x00\x01\x65new"
        writes = []
        for trace in (None, MediaTrace()):
            host, _, _ = await self._run_inline(trace, keyframe=True, series=(None, None),
                                                batches=[[old_delta], [old_delta, headers, real_idr]])
            host.writer.write.assert_called_once()
            sent = host.writer.write.call_args.args[0]
            length, flags = struct.unpack_from(">II", sent, 16)
            self.assertEqual(flags, 1)
            self.assertEqual(sent[24:24 + length], headers + real_idr)
            self.assertNotIn(old_delta, sent)
            if trace is not None:
                ids = [event.job for event in trace.snapshot() if event.kind == "encode_queued"]
                self.assertEqual([event.related for event in trace.snapshot()
                                  if event.kind == "inline_au_assembly_begin"], [ids[1]])
            writes.append(sent)
        self.assertEqual(*writes)

    async def test_released_videotoolbox_retry_has_separate_codec_boundaries(self):
        baseline, _, _ = await self._run_inline(None, vt_retry=True, encoder_has_au=False, keyframe=True)
        trace = MediaTrace()
        host, _, _ = await self._run_inline(trace, vt_retry=True, encoder_has_au=False, keyframe=True)
        self.assertEqual(host.writer.write.call_args_list, baseline.writer.write.call_args_list)
        host.writer.write.assert_called_once()
        events = trace.snapshot()
        phases = [event.kind for event in events]
        first, retry, output = [phases.index(phase) for phase in
                                ("codec_api_end", "codec_retry_api_begin", "packet_bytes_end")]
        self.assertLess(first, retry)
        self.assertLess(retry, output)
        self.assertEqual(events[first].job, events[retry].job)

    async def test_prior_write_keeps_later_capture_selection_serial(self):
        """A completed prefetched frame cannot pass an earlier update still awaiting its writer."""
        host = object.__new__(vnc.Session)
        trace = host._media_trace = MediaTrace()
        host._trace_pace_id = trace.next_id()
        old_raw_id = host._trace_ahead_id = trace.next_id()
        synthetic_previous_au = trace.next_id()
        ahead = host.ahead = asyncio.get_running_loop().create_future()
        host.capture, host.last_raw = object(), b"last"
        host.capture_cost, host.last_capture = 0.015625, 0.0
        host._interval = lambda: 1 / 60
        host.stats = SimpleNamespace(captures=[])
        host._want_h264 = lambda: True
        host.screen = SimpleNamespace(grab_raw=Mock(return_value=(b"fresh-raw", (1, 1), False)))
        host.flow = vnc.Flow()
        host.writer = SimpleNamespace(write=Mock())
        host.pending = asyncio.Event()
        host.pending.set()
        wait_started, release_previous, selected = asyncio.Event(), asyncio.Event(), asyncio.Event()
        now, cycles, raw_outcomes = [0.0], [], []

        async def no_value():
            pass

        async def await_job(future, _what):
            return await future

        async def update():
            cycles.append(len(cycles))
            if len(cycles) == 1:
                # Stand-in for the unassigned earlier wait, not a modeled Cursor or credit stall.
                wait_started.set()
                await release_previous.wait()
                await host._send([b"previous-au"], _trace_au=synthetic_previous_au)
            else:
                raw_outcomes.append(await host._grab_raw(0.0))
                host.pending.clear()
                selected.set()

        def execute(_pool, worker, *args):
            future = asyncio.get_running_loop().create_future()
            future.set_result(worker(*args))
            return future

        host._h264_update, host._drain, host._bounded = update, no_value, await_job
        loop = SimpleNamespace(run_in_executor=execute)
        with patch.object(vnc, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)), \
                patch.object(vnc, "time", SimpleNamespace(monotonic=lambda: now[0])):
            task = asyncio.create_task(host._updates())
            try:
                await wait_started.wait()
                now[0] = 0.025
                trace.stamp("capture_worker_end", old_raw_id)
                ahead.set_result((0.010, b"expired-raw", (1, 1), True, 0.015))
                self.assertEqual(cycles, [0])
                host.writer.write.assert_not_called()

                now[0] = 0.150
                release_previous.set()
                await selected.wait()
                self.assertEqual(cycles, [0, 1])
                self.assertEqual(raw_outcomes, [(b"fresh-raw", (1, 1), True)])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        events = trace.snapshot()
        by_stage = {e.kind: e for e in events}
        self.assertLess(events.index(by_stage["writer_return"]), events.index(by_stage["candidate_wait_begin"]))
        self.assertEqual(by_stage["candidate_wait_begin"].value, 1)  # the prefetched raw had already returned
        self.assertEqual(by_stage["capture_replaced_old"].job, old_raw_id)
        self.assertEqual(by_stage["capture_selected"].job, host._trace_selected_id)
        self.assertNotEqual(by_stage["capture_selected"].job, old_raw_id)
