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
        with patch("agent_nexus.vnc_nvenc_native.time.monotonic", side_effect=[1.0, 2.5]):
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


class LiveRateABI(NativeABI):
    KEY = b"\0\0\0\1\x67x\0\0\1\x68y\0\0\0\1\x65z"
    PICTURE = b"\0\0\1\x41p"
    def __init__(self, status=0):
        super().__init__()
        self.status = status
        self.rates = []
        self.malformed = False

    def bind(self):
        api = super().bind()
        api["reconfigure_bitrate"] = self.reconfigure_bitrate
        return api

    def reconfigure_bitrate(self, session, bitrate):
        assert session.value == 99
        self.rates.append(bitrate)
        self.events.append("retune")
        return self.status

    def poll(self, session, a):
        status = super().poll(session, a)
        if status == 0:
            payload = self.PICTURE if self.malformed or not self.pic[2] else self.KEY
            self.buf = C.create_string_buffer(payload)
            a._obj.payload = C.addressof(self.buf)
            a._obj.n = len(payload)
        return status


class LiveRateTests(unittest.TestCase):
    def make(self, abi):
        from agent_nexus import vnc_nvenc_native as nv
        with patch.dict(nv.os.environ, {"ANX_DESKTOP_GPU_LIVE_RATE": "1"}):
            return NativeEncoder(INFO, 60, 6_000_000, bind=abi.bind)

    def initial(self, enc):
        enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=1)
        self.assertTrue(enc.finish()[1])

    def test_success_keeps_serial_and_real_requested_idr(self):
        abi = LiveRateABI()
        enc = self.make(abi)
        self.initial(enc)
        self.assertTrue(enc.reconfigure_bitrate(9_000_000))
        self.assertEqual(enc.bitrate, 9_000_000)
        enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=2)
        self.assertEqual(enc.finish(), (abi.PICTURE, False))
        self.assertEqual(abi.pic[:2], (2, 2_000_000))
        enc.queue(None, keyframe=True, started=3)
        self.assertEqual(enc.finish(), (abi.KEY, True))
        enc.close()
        self.assertEqual(abi.rates, [9_000_000])
        self.assertEqual(abi.releases, [1, 2, 3])

    def test_failed_driver_status_retires_session_without_fake_success(self):
        abi = LiveRateABI(-3)
        enc = self.make(abi)
        self.initial(enc)
        self.assertFalse(enc.reconfigure_bitrate(9_000_000))
        self.assertEqual(enc.bitrate, 6_000_000)
        self.assertFalse(enc.reconfigure_bitrate(9_000_000))
        with self.assertRaisesRegex(GpuRejected, "requires reopen"):
            enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=2)
        enc.close()
        self.assertEqual(abi.rates, [9_000_000])
        self.assertEqual(abi.events, ["submit", "retune", "close"])

    def test_pending_invalid_and_incompatible_are_not_success(self):
        abi = LiveRateABI(-2)
        enc = self.make(abi)
        enc.queue(TextureBorrow(INFO, 7), keyframe=False, started=1)
        with self.assertRaisesRegex(GpuRejected, "pending"):
            enc.reconfigure_bitrate(9_000_000)
        self.assertEqual(abi.rates, [])
        enc.finish()
        self.assertFalse(enc.reconfigure_bitrate(0))
        self.assertFalse(enc.reconfigure_bitrate(100_000_001))
        self.assertFalse(enc.reconfigure_bitrate(9_000_000))
        self.assertEqual(enc.bitrate, 6_000_000)
        self.assertEqual(abi.rates, [9_000_000])
        enc.close()

    def test_busy_is_contract_failure_not_reopen_success(self):
        abi = LiveRateABI(2)
        enc = self.make(abi)
        self.initial(enc)
        with self.assertRaisesRegex(GpuRejected, "reconfigure_bitrate: 2"):
            enc.reconfigure_bitrate(9_000_000)
        self.assertEqual(enc.bitrate, 6_000_000)
        enc.close()

    def test_each_codec_has_its_profile_and_its_own_key_picture(self):
        keys = {"av1": (2, b"\x12\0\x0a\1s\x32\1x"), "hevc": (3, b"\0\0\0\1\x40\1v\0\0\0\1\x42\1s\0\0\0\1\x26\1x")}
        for codec, (profile, key) in keys.items():
            for data in (key, LiveRateABI.KEY):  # its own, and H.264's
                abi, asked = LiveRateABI(), []
                abi.KEY = data
                plain = abi.open
                abi.open = lambda cfg, out, go=plain, asked=asked: asked.append(cfg._obj.profile) or go(cfg, out)
                enc = NativeEncoder(INFO, 60, 6_000_000, codec, bind=abi.bind)
                self.assertEqual((asked, enc.codec), ([profile], codec))
                enc.queue(TextureBorrow(INFO, 7), keyframe=True, started=1)
                if data is key:
                    self.assertEqual(enc.finish(), (key, True))
                else:
                    with self.assertRaisesRegex(GpuRejected, "lacks its sequence headers"):
                        enc.finish()
                enc.close()

    def test_another_codec_is_another_encoder(self):
        from agent_nexus import vnc_nvenc_native as nv
        made = []

        def make(info, fps, bitrate, codec):
            abi = LiveRateABI()
            abi.KEY = {"h264": abi.KEY, "av1": b"\x12\0\x0a\1s\x32\1x"}[codec]
            made.append((codec, abi))
            return NativeEncoder(info, fps, bitrate, codec, bind=abi.bind)
        screen = NativeAdapterTests().make_screen([])
        with patch.object(nv, "NativeEncoder", side_effect=make):
            for codec in ("h264", "av1", "av1"):
                screen.held = True
                state, data, _, _, idr = screen.gpu_h264_step(SIZE, 60, 6_000_000, False, False, 0, codec)
                self.assertEqual(state, "frame")
        self.assertEqual([codec for codec, _ in made], ["h264", "av1"])
        self.assertIn("close", made[0][1].events)
        self.assertFalse(idr, "the second AV1 picture goes on from the first")

    def test_false_keyflag_must_not_reach_viewer(self):
        abi = LiveRateABI()
        enc = self.make(abi)
        abi.malformed = True
        enc.queue(TextureBorrow(INFO, 7), keyframe=True, started=1)
        with self.assertRaisesRegex(GpuRejected, "lacks its sequence headers"):
            enc.finish()
        self.assertEqual(abi.releases, [1])
        enc.close()

    def test_random_access_order_and_annexb_required(self):
        from agent_nexus.vnc_nvenc_native import _has_random_access_au
        self.assertTrue(_has_random_access_au(LiveRateABI.KEY))
        for invalid in (b"\0\0\1\x65x\0\0\1\x67a\0\0\1\x68b",
                        b"x"+LiveRateABI.KEY, b"\0\0\1\xe7x"+LiveRateABI.KEY,
                        b"\0\0\1\x67x\0\0\1\x68y\0\0\1\x41z"+LiveRateABI.KEY):
            self.assertFalse(_has_random_access_au(invalid))

    def test_old_dll_optional_export_and_opt_out(self):
        from agent_nexus import vnc_nvenc_native as nv
        old = NativeABI()
        with patch.dict(nv.os.environ, {"ANX_DESKTOP_GPU_LIVE_RATE": "1"}):
            enc = NativeEncoder(INFO, 60, 6_000_000, bind=old.bind)
        self.assertFalse(enc.reconfigure_bitrate(9_000_000))
        enc.close()
        abi = LiveRateABI()
        with patch.dict(nv.os.environ, {"ANX_DESKTOP_GPU_LIVE_RATE": "0"}):
            enc = NativeEncoder(INFO, 60, 6_000_000, bind=abi.bind)
        self.assertFalse(enc.reconfigure_bitrate(9_000_000))
        self.assertEqual(abi.rates, [])
        enc.close()

    def test_optional_symbol_loading_keeps_all_old_exports(self):
        from agent_nexus import vnc_nvenc_native as nv
        class Fn:
            pass
        names = ("open", "try_submit", "poll", "release", "repeat", "close", "error")
        for include in (False, True):
            library = SimpleNamespace(**{"anx_media_"+name+"_v1": Fn() for name in names})
            if include:
                library.anx_media_reconfigure_bitrate_v1 = Fn()
            nv.bindings.cache_clear()
            with patch.object(nv.Path, "is_file", return_value=True), patch.object(nv.C, "CDLL", return_value=library):
                got = nv.bindings()
                self.assertEqual(set(got), set(names)|({"reconfigure_bitrate"} if include else set()))
                if include:
                    self.assertEqual(got["reconfigure_bitrate"].argtypes, (nv.P, nv.U))
            nv.bindings.cache_clear()

    def test_dxgi_success_reuses_same_encoder_and_failure_reopens(self):
        from agent_nexus import vnc_nvenc_native as nv
        for status in (0, -2, -3):
            with self.subTest(status=status):
                screen = NativeAdapterTests().make_screen([])
                first, second = LiveRateABI(status), LiveRateABI()
                enc1, enc2 = self.make(first), self.make(second)
                with patch.dict(nv.os.environ, {"ANX_DESKTOP_GPU_LIVE_RATE": "1"}), \
                     patch.object(nv, "NativeEncoder", side_effect=(enc1, enc2)) as factory:
                    a = screen.gpu_h264_step(SIZE, 60, 6_000_000, False, False, 0)
                    screen.held = True
                    b = screen.gpu_h264_step(SIZE, 60, 9_000_000, False, False, 0)
                    self.assertTrue(a[-1])
                    self.assertEqual(b[0], "frame")
                    self.assertEqual(b[-1], status != 0)
                    self.assertEqual(factory.call_count, 1 if status == 0 else 2)
                    self.assertEqual(first.rates, [9_000_000])
                    self.assertIs(screen._native_encoder, enc1 if status == 0 else enc2)
                    screen.stop_gpu_h264()
                if status != 0:
                    self.assertEqual(first.events, ["submit", "retune", "close"])
                    self.assertEqual(second.events, ["submit", "close"])
                else:
                    self.assertEqual(first.events, ["submit", "retune", "submit", "close"])
                    enc2.close()

    def test_fps_change_and_opt_out_keep_ordinary_reopen(self):
        from agent_nexus import vnc_nvenc_native as nv
        for enable, fps in (("1", 30), ("0", 60)):
            screen = NativeAdapterTests().make_screen([])
            abi1, abi2 = LiveRateABI(), LiveRateABI()
            enc1, enc2 = self.make(abi1), self.make(abi2)
            with patch.dict(nv.os.environ, {"ANX_DESKTOP_GPU_LIVE_RATE": enable}), \
                 patch.object(nv, "NativeEncoder", side_effect=(enc1, enc2)):
                self.assertTrue(screen.gpu_h264_step(SIZE, 60, 6_000_000, False, False, 0)[-1])
                screen.held = True
                self.assertTrue(screen.gpu_h264_step(SIZE, fps, 9_000_000, False, False, 0)[-1])
                screen.stop_gpu_h264()
            self.assertEqual(abi1.rates, [])
            self.assertEqual(abi1.events, ["submit", "close"])

if __name__ == "__main__":
    unittest.main()
