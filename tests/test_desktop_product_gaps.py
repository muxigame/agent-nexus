"""Virtual-clock, in-memory verification only; no app, screen, or socket."""

import json
import os
import unittest
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from agent_nexus import vnc
from agent_nexus.vnc_product_media_trace import JUMP_NS, MAX_ROWS, ProductMediaTrace


class Clock:
    def __init__(self):
        self.ns = 0

    def __call__(self):
        return self.ns

    def at(self, ms):
        self.ns = ms * 1_000_000


def sent(trace, *, au=50, ahead=0, changed=True):
    return trace.inline_sent(au, au - 1, au - 2, au - 3, ahead, changed)


class GapClockTests(unittest.TestCase):
    def test_two_second_stalls_every_five_seconds(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        results = []
        for cycle in range(4):
            start = cycle * 5000
            for i in range(1, 7):
                clock.at(start + i * 500)
                self.assertIsNone(sent(trace, au=100 + cycle * 12 + i))
            clock.at(start + 3000)
            trace.observe_capture(100 + cycle, True)
            trace.stamp("candidate_age_ns", 100 + cycle, 8, 90_000_000)
            clock.at(start + 5000)
            results.append(sent(trace, au=200 + cycle))
        self.assertEqual([r["state"] for r in results], ["pending-change"] * 4)
        self.assertEqual([r["gap_ms"] for r in results], [2000] * 4)
        self.assertEqual([r["pending_ms"] for r in results], [2000] * 4)

    def test_motion_gaps_near_one_second_and_unrecovered_lower_bound(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        detected = []
        for i, gap in enumerate((995, 1001, 2000)):
            clock.at(i * 5000)
            trace.leave_inline()
            sent(trace, au=100 + i * 10)
            clock.at(i * 5000 + 1)
            trace.observe_capture(500 + i, True)
            clock.at(i * 5000 + gap)
            report = sent(trace, au=101 + i * 10)
            detected.append((report["state"], report["gap_ms"]))
        self.assertEqual(detected, [("pending-change", x) for x in (995, 1001, 2000)])
        clock.at(12021)
        trace.observe_capture(777, True)
        clock.at(14021)
        before = trace.snapshot()
        report = trace.summary()
        self.assertEqual(report["completed"]["pending-change"], {"count": 3, "longest_ms": 2000})
        self.assertEqual(report["unrecovered"], {"state": "pending-change",
                                                "gap_at_least_ms": 2021,
                                                "pending_at_least_ms": 2000})
        self.assertEqual(trace.snapshot(), before)
        self.assertEqual(trace.summary(), report)

    def test_unrecovered_still_screen_is_not_a_motion_hitch(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        for i in range(1, 21):
            clock.at(i * 100)
            trace.observe_capture(i, False)
        self.assertEqual(trace.summary()["unrecovered"],
                         {"state": "observed-still", "gap_at_least_ms": 2000, "pending_at_least_ms": None})
        self.assertEqual(trace.summary()["completed"]["pending-change"]["count"], 0)

    def test_static_then_moving_is_not_a_confirmed_hitch(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        for i in range(1, 22):
            clock.at(i * 100)
            trace.observe_capture(i, False)
        clock.at(2180)
        trace.observe_capture(22, True)
        clock.at(2200)
        result = sent(trace)
        self.assertEqual((result["state"], result["gap_ms"], result["pending_ms"]),
                         ("observed-still", 2200, 20))

    def test_existing_motion_is_not_proof_of_change_during_capture_stall(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        trace.stamp("screen_grab_begin", 48)
        clock.at(1980)
        trace.stamp("screen_grab_end", 48)
        trace.observe_capture(48, True)
        clock.at(2000)
        result = sent(trace)
        self.assertEqual((result["state"], result["gap_ms"]), ("unknown", 2000))
        self.assertTrue(result["prior_frame_changed"])
        self.assertEqual(result["pending_ms"], 20)
        self.assertIn("screen_grab_begin", {e.kind for e in result["events"]})

    def test_only_exact_changed_lookahead_carries_across_writer_boundary(self):
        for ahead, state in ((7, "pending-change"), (6, "unknown"), (0, "unknown")):
            with self.subTest(ahead=ahead):
                clock = Clock()
                trace = ProductMediaTrace(clock=clock)
                trace.observe_capture(7, True)
                sent(trace, ahead=ahead)
                clock.at(1000)
                observe = sent(trace)
                self.assertEqual((observe["state"], observe["gap_ms"]), (state, 1000))

    def test_bounded_ring_rows_serialization_and_report_rate(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        reports = []
        for i in range(1, 20):
            clock.at(i * 1000)
            for j in range(1100):
                trace.stamp("writer_enter", j, 1234567, 500)
                trace.stamp("input_received", 99999999)
            r = sent(trace, au=2500+i)
            if r:
                reports.append(r)
        self.assertLessEqual(len(reports), 5)
        self.assertTrue(reports)
        self.assertEqual(len(trace.snapshot()), 1024)
        for r in reports:
            encoded = json.dumps(r)
            self.assertLessEqual(len(r["events"]), MAX_ROWS)
            self.assertLess(len(encoded), 12_000)
            self.assertNotIn("input_received", encoded)
            self.assertNotIn("1234567", encoded)

    def test_report_total_is_bounded_independently_of_clock_jumps(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        sent(trace)
        total = 0
        for i in range(1, 20):
            clock.at(i * 5000)
            result = sent(trace)
            total += int(result is not None)
        self.assertEqual(total, 6)

    def test_clock_discontinuities_and_backend_switch_do_not_create_hitches(self):
        clock = Clock()
        trace = ProductMediaTrace(clock=clock)
        clock.at(500)
        sent(trace)
        trace.observe_capture(12, True)
        clock.at(200)
        self.assertIsNone(sent(trace))
        self.assertIn("clock_reset", {e.kind for e in trace.snapshot()})
        clock.ns += JUMP_NS + 1
        self.assertIsNone(sent(trace))
        trace.leave_inline()
        clock.ns += 10_000_000_000
        self.assertIsNone(sent(trace))
        trace.observe_capture(13, True)
        clock.ns += 1_200_000_000
        r = sent(trace)
        self.assertEqual((r["state"], r["gap_ms"]), ("pending-change", 1200))


class ProductWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_writer_phases_do_not_change_bytes_and_are_not_mislabeled_as_encode(self):
        for stall in ("resume", "cursor", "drain"):
            with self.subTest(stall=stall):
                clock = Clock()
                trace = ProductMediaTrace(clock=clock)
                writes = []

                async def drain():
                    if stall == "drain":
                        clock.at(2200)

                host = SimpleNamespace(
                    on_lane=False, continuous=False, ahead=None,
                    flow=SimpleNamespace(enabled=False),
                    writer=SimpleNamespace(write=writes.append), _drain=drain,
                    _interval=lambda: 1/60, stats=vnc.SessionStats(),
                    _trace_last_raw_id=20, _trace_pace_id=21,
                    _media_trace=trace, _product_media_trace=trace,
                )
                host._send = MethodType(vnc.Session._send, host)
                sent(trace, au=2)
                clock.at(10)
                trace.observe_capture(20, True)
                trace.stamp("candidate_age_ns", 19, 21, 95_000_000)
                trace.stamp("capture_replaced_old", 19, 21, 1)
                trace.stamp("capture_selected", 20, 21)
                trace.stamp("encode_queued", 22, 20)
                trace.stamp("encode_worker_end", 22)
                if stall == "resume":
                    clock.at(2100)
                trace.stamp("encode_resume", 22)
                trace.stamp("cursor_wait_begin", 22)
                if stall == "cursor":
                    clock.at(2100)
                trace.stamp("cursor_wait_end", 22)
                with self.assertLogs(vnc.log, level="INFO") as got:
                    await vnc.Session._write_h264_au(
                        host, b"TEST", (64, 32), True, 1.0, None,
                        trace=trace, encode_id=22, observed_change=True)
                self.assertEqual(writes, [vnc._framebuffer_update_body([
                    bytes.fromhex("0000000000400020000000320000000400000001") + b"TEST"])])
                gaps = [record for record in got.records if record.msg == "remote desktop media gap: %s"]
                handoffs = [record for record in got.records if record.msg == "remote desktop media handoff: %s"]
                self.assertEqual(len(gaps), 1)
                self.assertEqual(len(handoffs), int(stall != "drain"))
                report = json.loads(gaps[0].args[0])
                self.assertEqual(report["state"], "pending-change")
                self.assertEqual((report["capture"], report["encode"], report["pace"]), (20, 22, 21))
                rows = {x[0]: x for x in report["events"]}
                self.assertIn("capture_replaced_old", rows)
                self.assertEqual(rows["inline_au_assembly_begin"][3], 22)
                edges = {"resume": ("encode_worker_end", "encode_resume"),
                         "cursor": ("cursor_wait_begin", "cursor_wait_end"),
                         "drain": ("writer_return", "drain_return")}
                before, after = edges[stall]
                self.assertGreater(rows[after][1] - rows[before][1], 2_000_000_000)
                self.assertNotIn("TEST", got.records[0].getMessage())

    async def test_default_does_not_create_trace_and_product_input_does_not_use_local_ids(self):
        def session():
            obj = vnc.Session(None, None, "not used")
            for executor in (obj.capture, obj.encoding, obj.injecting):
                self.addCleanup(executor.shutdown)
            return obj
        with patch.dict(os.environ, {"ANX_DESKTOP_MEDIA_GAPS": "0"}):
            with patch("agent_nexus.vnc_product_media_trace.ProductMediaTrace",
                       side_effect=AssertionError("default must not construct a trace")):
                obj = session()
                self.assertFalse(hasattr(obj, "_media_trace"))
        with patch.dict(os.environ, {"ANX_DESKTOP_MEDIA_GAPS": "1"}):
            obj = session()
            trace = obj._product_media_trace
            self.assertEqual(trace.next_id(), 1)
            obj._queue_input("key", True, 40)
            self.assertEqual(trace.next_id(), 2)
            self.assertFalse(hasattr(obj, "_trace_input_id"))
            self.assertEqual(trace.snapshot(), ())
