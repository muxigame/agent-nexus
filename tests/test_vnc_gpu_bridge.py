"""Pure fake media; no GUI, driver, or desktop is opened."""
import concurrent.futures
import unittest
from unittest.mock import patch

from agent_nexus import vnc_dxgi as dxgi
from agent_nexus.vnc_gpu_bridge import (
    BGRA8, NV12, CpuFrame, GpuRejected, MediaHandoff, NativeAU, RetryCpu, Stamp,
    SurfaceInfo, TextureBorrow,
)

SIZE = 4, 2
ST = Stamp(1, 7, 120, SIZE)
BGRA = bytes((0, 0, 255, 255)) * (SIZE[0] * SIZE[1])


def expected_cpu():
    return bytearray(BGRA)


def forbidden_cpu():
    raise AssertionError("GPU-only branch did a CPU image read")


def loan(*, device=7, luid=2, format=BGRA8, size=SIZE):
    return TextureBorrow(SurfaceInfo(device, luid, format, size), 15)


class Surface:
    def __init__(self):
        self.reads = 0
        self.releases = 0
        self.lost = False

    def readback(self):
        if self.lost:
            raise GpuRejected("device is gone")
        self.reads += 1
        return BGRA

    def release(self):
        self.releases += 1


class Encoder:
    device = 7
    luid = 2
    inputs = frozenset((BGRA8,))

    def __init__(self):
        self.copies = 0
        self.retires = 0
        self.surface = Surface()
        self.safe_readbacks = 0
        self.pending = []
        self.submits = []
        self.fail_at = None

    def copy(self, native):
        assert native.pointer == 15
        if self.fail_at == "copy":
            raise GpuRejected("copy failed")
        self.copies += 1
        return self.surface

    def submit(self, surf, stamp, idr):
        assert surf is self.surface
        self.submits.append((stamp, idr))
        if self.fail_at == "submit":
            raise GpuRejected("submit failed")

    def poll(self):
        if self.fail_at == "poll":
            raise GpuRejected("poll failed")
        return self.pending.pop(0) if self.pending else None

    def prepare_readback(self, surface):
        assert surface is self.surface
        if surface.lost:
            raise GpuRejected("the backend cannot prove this surface is available")
        self.safe_readbacks += 1

    def retire(self):
        self.retires += 1


class BridgeTests(unittest.TestCase):
    def bridge(self):
        impl = Encoder()
        return MediaHandoff(impl, enabled=True), impl

    def test_default_off_uses_existing_bgra_only(self):
        impl = Encoder()
        touch = loan()
        touch.expire()
        actual = MediaHandoff(impl).offer(ST, touch, expected_cpu, output=SIZE)
        self.assertEqual(actual, CpuFrame(ST, BGRA, True))
        self.assertEqual(impl.copies, 0)

    def test_only_supported_size_chroma_format_and_same_device(self):
        variants = [
            (loan(device=3), SIZE, "420"), (loan(luid=3), SIZE, "420"),
            (loan(format=NV12), SIZE, "420"), (loan(size=(6, 2)), SIZE, "420"),
            (loan(), (8, 4), "420"), (loan(), SIZE, "444"), (None, SIZE, "420"),
        ]
        for native, output, chroma in variants:
            with self.subTest(native=native, output=output, chroma=chroma):
                handoff, impl = self.bridge()
                self.assertEqual(handoff.offer(ST, native, expected_cpu, output=output, chroma=chroma),
                                 CpuFrame(ST, BGRA, True))
                self.assertEqual(impl.copies, 0)

    def test_owned_surface_outlives_source_expiry_and_empty_output(self):
        handoff, impl = self.bridge()
        original = loan()
        self.assertIsNone(handoff.offer(ST, original, forbidden_cpu, output=SIZE))
        original.expire()
        with self.assertRaises(GpuRejected):
            _ = original.pointer
        self.assertIsNone(handoff.poll())
        impl.pending.append(NativeAU(ST, b"", False))
        self.assertIsNone(handoff.poll())
        with self.assertRaises(RuntimeError):
            handoff.offer(Stamp(1, 8, 130, SIZE), loan(), forbidden_cpu, output=SIZE)
        actual = NativeAU(ST, b"H264-mock", True)
        impl.pending.append(actual)
        self.assertEqual(handoff.poll(), actual)
        self.assertEqual(impl.submits, [(ST, True)])
        self.assertEqual((impl.surface.releases, impl.surface.reads), (1, 0))

    def test_failed_copy_or_submit_falls_back_on_the_still_held_picture(self):
        for stage in ("copy", "submit"):
            with self.subTest(stage=stage):
                handoff, impl = self.bridge()
                impl.fail_at = stage
                native = loan()
                def cpu():
                    self.assertEqual(native.pointer, 15)
                    return BGRA
                self.assertEqual(handoff.offer(ST, native, cpu, output=SIZE), CpuFrame(ST, BGRA, True))
                self.assertEqual(impl.retires, 1)
                self.assertEqual(impl.surface.releases, int(stage == "submit"))

    def test_wrong_id_or_pts_uses_same_frame_owned_readback_and_forces_idr(self):
        for stamp in (Stamp(1, 8, 120, SIZE), Stamp(2, 7, 120, SIZE), Stamp(1, 7, 121, SIZE)):
            with self.subTest(stamp=stamp):
                handoff, impl = self.bridge()
                original = loan()
                self.assertIsNone(handoff.offer(ST, original, forbidden_cpu, output=SIZE))
                original.expire()
                impl.pending.append(NativeAU(stamp, b"stale", True))
                self.assertEqual(handoff.poll(), CpuFrame(ST, BGRA, True))
                self.assertEqual((impl.surface.releases, impl.safe_readbacks, impl.surface.reads, impl.retires), (1, 1, 1, 1))

    def test_lost_gpu_requires_a_new_real_cpu_frame_in_new_epoch(self):
        handoff, impl = self.bridge()
        handoff.offer(ST, loan(), forbidden_cpu, output=SIZE)
        impl.fail_at = "poll"
        impl.surface.lost = True
        self.assertEqual(handoff.poll(), RetryCpu(2, ST))
        with self.assertRaises(GpuRejected):
            handoff.offer(Stamp(1, 8, 140, SIZE), None, expected_cpu, output=SIZE)
        now = Stamp(2, 8, 140, SIZE)
        self.assertEqual(handoff.offer(now, None, expected_cpu, output=SIZE), CpuFrame(now, BGRA, True))
        self.assertEqual((impl.surface.releases, impl.safe_readbacks, impl.surface.reads, impl.retires), (1, 0, 0, 1))

    def test_mode_change_retires_pending_au_and_switches_to_cpu_keyframe(self):
        handoff, impl = self.bridge()
        handoff.offer(ST, loan(), forbidden_cpu, output=SIZE)
        impl.pending.append(NativeAU(ST, b"old", True))
        handoff.resize_or_replace_device(2)
        self.assertIsNone(handoff.poll())
        size = (6, 4)
        now = Stamp(2, 1, 0, size)
        bgra = BGRA[:4] * (size[0] * size[1])
        self.assertEqual(handoff.offer(now, None, lambda: bgra, output=size), CpuFrame(now, bgra, True))
        self.assertEqual((impl.surface.releases, impl.retires), (1, 1))

    def test_requested_idr_missing_goes_back_to_cpu(self):
        handoff, impl = self.bridge()
        handoff.offer(ST, loan(), forbidden_cpu, output=SIZE, idr=True)
        impl.pending.append(NativeAU(ST, b"non-IDR", False))
        self.assertEqual(handoff.poll(), CpuFrame(ST, BGRA, True))

    def test_handoff_rejects_calls_on_encoding_executor(self):
        handoff, _ = self.bridge()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            with self.assertRaises(RuntimeError):
                pool.submit(handoff.poll).result()

    def test_unused_dxgi_lending_seam_releases_com_reference_and_expires_borrow(self):
        dup = object.__new__(dxgi.Duplication)
        dup.resource, dup.device, dup.adapter_luid, dup.in_system_memory = 11, 7, 2, False
        def fill(_ptr, _fn, _types, out, **_opts):
            out._obj.Format = dxgi.DXGI_FORMAT_B8G8R8A8_UNORM
            out._obj.Width, out._obj.Height = SIZE
        with patch.object(dxgi, "_query", return_value=15) as query, \
             patch.object(dxgi, "_call", side_effect=fill), \
             patch.object(dxgi, "_release") as release:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                with dup.lend_held_texture() as native:
                    self.assertEqual(native.pointer, 15)
                    self.assertEqual(native.info, SurfaceInfo(7, 2, BGRA8, SIZE))
                    raise RuntimeError("stop")
            query.assert_called_once_with(11, dxgi.IID_ID3D11Texture2D)
            release.assert_called_once_with(15)
            self.assertEqual(dup.resource, 11)
        with self.assertRaises(GpuRejected):
            _ = native.pointer


if __name__ == "__main__":
    unittest.main()
