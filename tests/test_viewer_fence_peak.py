import json
import logging
from unittest import TestCase

from agent_nexus import session_cadence_log as sink
from agent_nexus.vnc_cadence import CADENCE_MESSAGE, FENCE_ROWS_CAP, FenceCadence, SendCadence


class PeakFenceTests(TestCase):
    def test_largest_local_is_not_largest_round_trip(self):
        c = FenceCadence()
        c.confirmed(2, .098, 2)
        c.confirmed(2.5, 3.394, 3)
        c.viewer_probe([2, 0, [2, 37, 0, 1, 37]])
        self.assertEqual(c.report(3)["viewer_fence_peak"], [3, 3394, None])
        c.viewer_rows([[2, 37, 0, 1, 37], [3, 4, 0, 0, 0]])
        r = c.report(3)
        self.assertEqual(r["viewer_fence"]["max_local_example"], [2, 37, 0, 1, 37, 98])
        self.assertEqual(r["viewer_fence_peak"], [3, 3394, [4, 0, 0, 0]])
        self.assertEqual(r["max_rtt_ms"], 3394)
        logged = SendCadence().report(3)
        logged["fence"] = r
        record = logging.LogRecord(sink.LOGGER, logging.INFO, "", 0, CADENCE_MESSAGE,
                                   (json.dumps(logged, separators=(",", ":")),), None)
        self.assertTrue(sink._allow(record))

    def test_absent_old_viewer_timeout_and_boundaries_are_unknown(self):
        c = FenceCadence()
        c.confirmed(2, 3.2, 11)
        c.boundary()
        c.viewer_rows([[11, 1, 0, 0, 0]])
        self.assertEqual(c.report(2)["viewer_fence_peak"], [11, 3200, None])
        c.confirmed(5, 3.3, 12)
        for value in (None, [], [[12, 1, 0, 0, 0]] * (FENCE_ROWS_CAP + 1),
                      [[12, 1, 0, 0, 0], [12, 0, 0, 0, 0]], [[12, 1, 0, 1, 2]],
                      [[12, 1, 0, 2, 0]], [[12, True, 0, 0, 0]], [[12, 1, 0, 4, 1]]):
            c.viewer_rows(value)
            self.assertEqual(c.report(5)["viewer_fence_peak"], [12, 3300, None])
        for i in range(256):
            c.confirmed(6 + i / 1000, .01, 100 + i)
        c.viewer_rows([[12, 1, 0, 0, 0]])
        self.assertEqual(c.report(7)["viewer_fence_peak"], [12, 3300, None])

    def test_new_peak_drops_old_association_and_no_decoder_budget_changes(self):
        c = FenceCadence()
        c.confirmed(1, 2, 1)
        c.viewer_rows([[1, 10, 0, 2, 10]])
        self.assertEqual(c.report(1)["viewer_fence_peak"], [1, 2000, [10, 0, 2, 10]])
        c.confirmed(4, 3, 2)
        c.viewer_rows([[1, 10, 0, 2, 10]])
        self.assertEqual(c.report(4)["viewer_fence_peak"], [2, 3000, None])
        c.pressure(False, 1.2)
        c.pressure(True, .6)
        c.close_wait(1.8)
        r = c.report(4)
        self.assertEqual((r["max_rtt_ms"], r["frame_wait_ms"], r["byte_wait_ms"], r["wait_max_ms"]),
                         (3000, 1200, 600, 1800))

    def test_helper_rejects_extra_keys_and_private_content(self):
        c = FenceCadence()
        c.confirmed(4, 2, 0xffffffff)
        r = SendCadence().report(4)
        r["fence"] = c.report(4)
        for bad in ([1, 2000, "private"], [0xffffffff + 1, 2000, None], [1, 2000, [1, 0, 1, 2]]):
            r["fence"]["viewer_fence_peak"] = bad
            record = logging.LogRecord(sink.LOGGER, logging.INFO, "", 0, CADENCE_MESSAGE,
                                       (json.dumps(r, separators=(",", ":")),), None)
            self.assertFalse(sink._allow(record))
