"""Opt-in session routing tests; no screen, native DLL or transport is opened."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_nexus import vnc

SIZE = (2560, 1440)


class Screen:
    width, height = SIZE

    def __init__(self, results):
        self.results = list(results)
        self.steps = []
        self.stops = []

    def gpu_h264_step(self, size, fps, rate, keyframe, repeat, wait):
        self.steps.append((get_ident(), size, fps, rate, keyframe, repeat, wait))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def stop_gpu_h264(self, refresh):
        self.stops.append((get_ident(), refresh))


class Session(vnc.Session):
    def __init__(self, states):
        self.fb = self._known_screen = SIZE
        self.screen = Screen(states)
        self.capture = ThreadPoolExecutor(max_workers=1)
        self.encoding = ThreadPoolExecutor(max_workers=1)
        self.stats = SimpleNamespace(encodes=[])
        self.full = True
        self.relayout = False
        self.switch_to = None
        self.settle = self.settle_outputs = 0
        self.pending = asyncio.Event()
        self.pending.set()
        self.encoder = None
        self.chroma = "420"
        self.continuous = True
        self.announced = set()
        self.last_raw = b"old CPU picture"
        self.repeat_ok = True
        self.aus = []
        self.on_lane = False
        self.repeats = False
        self.full_during_lane_switch = False
        self.lane_switches = 0
        self.idle = 0

    def _encoder_fps(self):
        return 60

    def _bitrate(self):
        return 6_000_000

    def _lane_switch(self):
        self.lane_switches += 1
        if self.full_during_lane_switch and self.lane_switches == 2:
            self.full = True

    def _repeat_due(self, _owned_picture=False):
        return self.repeats

    async def _bounded(self, future, _description):
        return await future

    async def _cursor_rect(self):
        return b"cursor"

    async def _write_h264_au(self, data, size, idr, started, cursor):
        self.aus.append((data, size, idr, started, cursor))

    async def _heartbeat(self):
        return None

    async def _idle_wait(self):
        self.idle += 1
        return 0.04

    def shutdown(self):
        self.capture.shutdown()
        self.encoding.shutdown()


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def make(self, *states):
        s = Session(states)
        self.addCleanup(s.shutdown)
        return s

    async def test_default_off_and_opt_in_capability_gates(self):
        s = self.make()
        with patch.object(vnc.sys, "platform", "win32"), patch.dict(vnc.os.environ, {"ANX_DESKTOP_GPU_DIRECT": ""}):
            self.assertFalse(s._gpu_h264_eligible())
            with patch.dict(vnc.os.environ, {"ANX_DESKTOP_GPU_DIRECT": "1"}):
                self.assertTrue(s._gpu_h264_eligible())
                s.chroma = "444"
                self.assertFalse(s._gpu_h264_eligible())
                s.chroma = "420"
                s.fb = (1920, 1080)
                self.assertFalse(s._gpu_h264_eligible())
                s.fb = SIZE
                s.screen._native_fault = True
                self.assertFalse(s._gpu_h264_eligible())
        self.assertEqual(s.screen.steps, [])

    async def test_native_dispatch_reuses_existing_au_handler_and_one_capture_owner(self):
        s = self.make(("frame", b"au", 1.0, True, True))
        route_owner = get_ident()
        self.assertTrue(await s._gpu_h264_update())
        self.assertEqual(s.aus, [(b"au", SIZE, True, 1.0, b"cursor")])
        self.assertTrue(s._gpu_active)
        self.assertFalse(s.full)
        self.assertIsNone(s.last_raw)
        self.assertNotEqual(s.screen.steps[0][0], route_owner)
        await s._stop_gpu_h264()
        self.assertEqual(s.screen.stops, [(s.screen.steps[0][0], True)])
        self.assertTrue(s.full)

    async def test_h264_entry_selects_native_only_after_explicit_gate(self):
        s = self.make(("frame", b"au", 1.0, True, True))
        s.ahead = None
        async def pace():
            pass
        async def cpu_encoder():
            raise AssertionError("CPU encoder engaged despite compatible explicit native mode")
        s._pace, s._encoder = pace, cpu_encoder
        with patch.object(vnc.sys, "platform", "win32"), patch.dict(vnc.os.environ, {"ANX_DESKTOP_GPU_DIRECT": "1"}):
            await s._h264_update()
        self.assertEqual(s.aus[0][0], b"au")

    async def test_lane_switch_requests_idr_while_non_idr_in_flight(self):
        s = self.make(("frame", b"stale", 1.0, True, False),
                      ("frame", b"new IDR", 1.1, True, True))
        s.full = False
        s.full_during_lane_switch = True
        self.assertTrue(await s._gpu_h264_update())
        self.assertEqual(s.aus, [])
        self.assertTrue(s.full)
        self.assertTrue(await s._gpu_h264_update())
        self.assertEqual(s.aus[0][0], b"new IDR")
        self.assertTrue(s.screen.steps[1][4])

    async def test_repeat_preserves_content_intent_and_dim_switch_retires_old_mode(self):
        s = self.make(("frame", b"repeat", 2.0, False, True))
        s.full = True
        s._gpu_active = True
        s.repeats = True
        self.assertTrue(await s._gpu_h264_update())
        self.assertTrue(s.screen.steps[0][5])
        old = s.screen
        s.screen = Screen([("legacy", b"", 3.0, False, True)])
        s.relayout = True
        self.assertFalse(await s._gpu_h264_update())
        self.assertTrue(s.full)
        self.assertEqual(len(s.screen.stops), 1)
        self.assertEqual(len(old.stops), 0)  # old screen obeys existing replacement cleanup

    async def test_legacy_callback_resets_decoder_epoch_and_cpu_can_continue(self):
        s = self.make(("legacy", b"", 2.0, False, True))
        s._gpu_active = True
        self.assertFalse(await s._gpu_h264_update())
        self.assertFalse(s._gpu_active)
        self.assertTrue(s.full)
        self.assertIsNone(s.last_raw)
        self.assertEqual(s.aus, [])

    async def test_unexpected_worker_error_retires_on_owner_and_disables_optional_route(self):
        s = self.make(RuntimeError("mock driver state"))
        self.assertFalse(await s._gpu_h264_update())
        self.assertTrue(s._gpu_declined)
        self.assertTrue(s.full)
        self.assertEqual(s.screen.stops, [(s.screen.steps[0][0], True)])

    async def test_no_native_packet_on_idle_keeps_existing_wait_policy(self):
        s = self.make(("idle", b"", 1.0, False, False), ("frame", b"au", 1.08, True, True))
        async def no_cursor():
            return None
        s._cursor_rect = no_cursor
        self.assertTrue(await s._gpu_h264_update())
        self.assertEqual(s.idle, 1)
        self.assertEqual(s.screen.steps[0][-1], 0)
        self.assertEqual(s.screen.steps[1][-1], 0.04)
        self.assertEqual(len(s.aus), 1)

    async def test_shared_handler_keeps_existing_h264_rect_and_reset_flag(self):
        s = self.make()
        sent = []
        async def fake(rects):
            sent.extend(rects)
        s._send = fake
        s._interval = lambda: 1.0 / 60
        s.stats.frame = lambda *_: None
        await vnc.Session._write_h264_au(s, b"abc", SIZE, True, 1.0, None)
        import struct
        self.assertEqual(sent, [struct.pack(">HHHHiII", 0, 0, *SIZE, vnc.H264, 3, 1) + b"abc"])


if __name__ == "__main__":
    unittest.main()
