"""Product native adapter/control contract, with mocked OS and codec."""
import ctypes as C
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager

from agent_nexus.vnc_dxgi import DxgiScreen
from agent_nexus.vnc_gpu_bridge import BGRA8, GpuRejected, SurfaceInfo, TextureBorrow
from agent_nexus.vnc_nvenc_native import AU, NativeEncoder, Frame

SIZE = (2560, 1440)
INFO = SurfaceInfo(12, 17, BGRA8, SIZE)


class NativeABI:
    def __init__(self):
        self.releases = []
        self.events = []
        self.pic = None
        self.idle = 0
        self.wrong = False
        self.buf = C.create_string_buffer(b"unit")

    def bind(self):
        return {k: getattr(self, k) for k in ("open", "try_submit", "poll", "release", "repeat", "close", "error")}

    def open(self, cfg, out):
        out._obj.value = 99
        return 0

    def try_submit(self, _session, f):
        assert isinstance(f._obj, Frame)
        picture = f._obj
        self.pic = picture.id, picture.pts, picture.idr
        self.events.append("submit")
        return 0

    def poll(self, _session, a):
        if self.idle:
            self.idle -= 1
            return 1
        assert isinstance(a._obj, AU)
        target = a._obj
        target.id, target.pts, target.flags = self.pic
        if self.wrong:
            target.pts += 1
        target.payload = C.addressof(self.buf)
        target.n = 4
        target.lease = target.id
        return 0

    def release(self, _session, lease):
        self.releases.append(lease)
        return 0

    def repeat(self, _session, id_, pts, idr):
        self.pic = id_, pts, idr
        self.events.append("repeat")
        return 0

    def close(self, _session):
        self.events.append("close")
        return 0

    def error(self):
        return b"mock"


class FakeDup:
    def __init__(self, events):
        self.events = events

    @contextmanager
    def lend_held_texture(self):
        native = TextureBorrow(INFO, 7)
        self.events.append("borrow")
        try:
            yield native
        finally:
            native.expire()
            self.events.append("expire")

    def release(self):
        self.events.append("release-dxgi")


class NativeAdapterTests(unittest.TestCase):
    def test_poll_again_keeps_identity_and_repeat_gets_idr_and_owned_bytes(self):
        abi = NativeABI()
        enc = NativeEncoder(INFO, 60, 6_000_000, bind=abi.bind)
        loan = TextureBorrow(INFO, 7)
        enc.queue(loan, keyframe=False, started=1.0)
        loan.expire()
        abi.idle = 2
        self.assertEqual(enc.finish(), (b"unit", True))
        self.assertEqual(abi.releases, [1])
        enc.queue(None, keyframe=True, started=2.0)
        data, idr = enc.finish()
        abi.buf[0] = b"x"
        self.assertEqual((data, idr), (b"unit", True))
        self.assertEqual(abi.releases, [1, 2])
        enc.close()
        self.assertEqual(abi.events, ["submit", "repeat", "close"])

    def test_nonmatching_pts_is_rejected_but_releases_au(self):
        abi = NativeABI()
        enc = NativeEncoder(INFO, 60, 6_000_000, bind=abi.bind)
        enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=1.0)
        abi.wrong = True
        with self.assertRaises(GpuRejected):
            enc.finish()
        self.assertEqual(abi.releases, [1])
        enc.close()

    def test_native_completion_wait_is_bounded_and_keeps_id(self):
        abi = NativeABI()
        enc = NativeEncoder(INFO, 60, 6_000_000, bind=abi.bind)
        enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=1.0)
        abi.idle = 2
        with patch("agent_nexus.vnc_nvenc_native.time.monotonic", side_effect=[1.0, 1.5]):
            with self.assertRaisesRegex(GpuRejected, "bounded"):
                enc.finish()
        self.assertEqual(enc.pending, (1, 1_000_000, True))
        self.assertEqual(abi.releases, [])
        enc.close()

    def make_screen(self, events):
        screen = object.__new__(DxgiScreen)
        screen.dup = FakeDup(events)
        screen.fresh = False
        screen.held = True
        screen._power_tick = lambda: None
        screen._drop = lambda: events.append("drop-dup")
        return screen

    def test_source_ref_expires_and_dxgi_releases_before_finish(self):
        events = []
        screen = self.make_screen(events)
        abi = NativeABI()
        encoder = NativeEncoder(INFO, 60, 6000000, bind=abi.bind)
        real_finish = encoder.finish

        def finish():
            events.append("finish")
            return real_finish()

        encoder.finish = finish
        with patch("agent_nexus.vnc_nvenc_native.NativeEncoder", return_value=encoder):
            state, data, _, changed, reset = screen.gpu_h264_step(SIZE, 60, 6000000, False, False, 0)
        self.assertEqual((state, data, changed, reset), ("frame", b"unit", True, True))
        self.assertEqual(events, ["borrow", "expire", "release-dxgi", "finish"])
        self.assertFalse(screen.held)
        screen.stop_gpu_h264()

    def test_native_started_timestamp_uses_session_clock_domain(self):
        events = []
        screen = self.make_screen(events)
        abi = NativeABI()
        encoder = NativeEncoder(INFO, 30, 6000000, bind=abi.bind)
        session_clock = SimpleNamespace(monotonic=lambda: 123.456)
        with patch("agent_nexus.vnc.time", session_clock), \
                patch("agent_nexus.vnc_nvenc_native.NativeEncoder", return_value=encoder):
            state, _, started, _, _ = screen.gpu_h264_step(SIZE, 30, 6000000, True, False, 0)
        self.assertEqual((state, started), ("frame", 123.456))
        self.assertEqual(abi.pic[1], 123456000)
        screen.stop_gpu_h264()

    def test_rejected_before_queue_keeps_same_frame_held_for_cpu(self):
        events = []
        screen = self.make_screen(events)
        with patch("agent_nexus.vnc_nvenc_native.NativeEncoder", side_effect=GpuRejected("probe")):
            state, _, _, changed, reset = screen.gpu_h264_step(SIZE, 60, 6000000, False, False, 0)
        self.assertEqual((state, changed, reset), ("legacy", False, True))
        self.assertEqual(events, ["borrow", "expire"])
        self.assertTrue(screen.held)

    def test_loss_after_release_retires_gpu_and_forces_fresh_cpu_capture(self):
        events = []
        screen = self.make_screen(events)
        screen.frame = b"previous CPU frame"
        abi = NativeABI()
        encoder = NativeEncoder(INFO, 60, 6000000, bind=abi.bind)
        encoder.finish = lambda: (_ for _ in ()).throw(GpuRejected("device lost"))
        with patch("agent_nexus.vnc_nvenc_native.NativeEncoder", return_value=encoder):
            state, _, _, changed, reset = screen.gpu_h264_step(SIZE, 60, 6000000, False, False, 0)
        self.assertEqual((state, changed, reset), ("legacy", False, True))
        self.assertEqual(events, ["borrow", "expire", "release-dxgi", "drop-dup"])
        self.assertIsNone(screen.frame)
        self.assertEqual(abi.events, ["submit", "close"])


    def test_missing_optional_dll_is_reported_without_loading(self):
        from agent_nexus.vnc_nvenc_native import bindings
        bindings.cache_clear()
        with patch("agent_nexus.vnc_nvenc_native.Path.is_file", return_value=False), \
             patch("agent_nexus.vnc_nvenc_native.C.CDLL") as load:
            with self.assertRaisesRegex(GpuRejected, "not installed"):
                bindings()
            load.assert_not_called()

    def test_stop_then_reopen_uses_fresh_owner_session_and_idr(self):
        events = []
        screen = self.make_screen(events)
        abis = [NativeABI(), NativeABI()]
        encoders = [NativeEncoder(INFO, 60, 6000000, bind=abi.bind) for abi in abis]
        with patch("agent_nexus.vnc_nvenc_native.NativeEncoder", side_effect=encoders):
            first = screen.gpu_h264_step(SIZE, 60, 6000000, False, False, 0)
            screen.stop_gpu_h264(refresh=False)
            screen.held = True
            second = screen.gpu_h264_step(SIZE, 60, 6000000, False, False, 0)
        screen.stop_gpu_h264(refresh=False)
        self.assertTrue(first[-1] and second[-1])
        self.assertEqual([abi.events for abi in abis], [["submit", "close"], ["submit", "close"]])

if __name__ == "__main__":
    unittest.main()
