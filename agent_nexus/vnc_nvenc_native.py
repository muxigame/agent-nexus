"""Opt-in Windows NVENC backend. All entrypoints run on the DXGI owner."""
import ctypes as C
import os
import logging
from functools import lru_cache
from pathlib import Path
from threading import get_ident
import time

from .vnc_gpu_bridge import GpuRejected
from .vnc_h264 import av1_starts_key, hevc_starts_key

U, L, P = C.c_uint32, C.c_uint64, C.c_void_p
ABI, OK, AGAIN, GPU_BGRA8 = 1, 0, 1, 1
#: cfg.profile (anx_media_abi_v1.h)
PROFILES = {"h264": 1, "av1": 2, "hevc": 3}
MAX_CODED_BYTES = 16 * 1024 * 1024
#: a picture that is not out by then: the module is given up for the session. Another encoder being opened on the
#: card (a second viewer, a recorder, our own vnc_h264.better_codecs) holds ours up for 0.3 s (measured, RTX 4060).
OUTPUT_WAIT_S = 1.0
log = logging.getLogger(__name__)


def live_rate_enabled():
    return os.environ.get("ANX_DESKTOP_GPU_LIVE_RATE", "").strip().lower() not in ("0", "false", "off", "no")


def _has_random_access_au(data, codec="h264"):
    # A decoder reset requires real Annex-B SPS, PPS and IDR, not just driver
    # keyframe metadata. Emulation prevention makes this start-code walk safe.
    # (AV1: a sequence header; HEVC: a VPS, which NVENC writes with the SPS and PPS.)
    if codec == "av1":
        return av1_starts_key(data) is True
    if codec == "hevc":
        return data[:6] == b"\0\0\0\1\x40\1" and hevc_starts_key(data) is True
    if not data.startswith((b"\0\0\1", b"\0\0\0\1")):
        return False
    kinds, at = set(), 0
    while True:
        at = data.find(b"\0\0\1", at)
        if at < 0 or at + 3 >= len(data):
            return False
        at += 3
        header = data[at]
        if header & 0x80:
            return False
        kind = header & 31
        if 1 <= kind <= 5:
            # SPS/PPS must precede the first VCL NAL of this access unit.
            return kind == 5 and {7, 8} <= kinds
        kinds.add(kind)


class Config(C.Structure):
    _fields_ = [("size", U), ("abi", U), ("luid", L), ("device", P), ("width", U), ("height", U),
                ("profile", U), ("bitrate", U), ("fps_num", U), ("fps_den", U),
                ("max_inflight", U), ("input_format", U)]


class Frame(C.Structure):
    _fields_ = [("size", U), ("abi", U), ("luid", L), ("id", L), ("pts", L), ("texture", P),
                ("width", U), ("height", U), ("input_format", U), ("idr", U)]


class AU(C.Structure):
    _fields_ = [("size", U), ("abi", U), ("id", L), ("pts", L), ("payload", P),
                ("n", U), ("flags", U), ("lease", L)]


@lru_cache(maxsize=1)
def bindings():
    if (C.sizeof(Config), C.sizeof(Frame), C.sizeof(AU)) != (56, 56, 48):
        raise GpuRejected("NVENC direct requires the Windows x64 ABI")
    path = Path(__file__).resolve().parent / "native" / "anx_dxgi_nvenc.dll"
    if not path.is_file():
        raise GpuRejected("optional built DXGI/NVENC module is not installed")
    try:
        library = C.CDLL(str(path), winmode=0x00000900)  # DLL load dir + System32
        signatures = {"open": (P, P), "try_submit": (P, P), "poll": (P, P),
                      "release": (P, L), "repeat": (P, L, L, U), "close": (P,), "error": ()}
        output = {}
        for name, args in signatures.items():
            fn = getattr(library, "anx_media_" + name + "_v1")
            fn.argtypes, fn.restype = args, C.c_char_p if name == "error" else C.c_int32
            output[name] = fn
        # Additive v1 symbol, absent on older DLLs. Existing mandatory ABI is
        # unchanged, so old installations keep the ordinary reopen path.
        fn = getattr(library, "anx_media_reconfigure_bitrate_v1", None)
        if fn is not None:
            fn.argtypes, fn.restype = (P, U), C.c_int32
            output["reconfigure_bitrate"] = fn
        return output
    except (OSError, AttributeError) as exc:
        raise GpuRejected("optional built DXGI/NVENC module cannot load") from exc


class NativeEncoder:
    def __init__(self, info, fps, bitrate, codec="h264", *, bind=bindings):
        self.info, self.fps, self.bitrate, self.codec = info, fps, bitrate, codec
        self.owner = get_ident()
        self.pending = None
        self.session = P()
        self.serial = 0
        self.last_pts = -1
        self.api = bind()
        cfg = Config(C.sizeof(Config), ABI, info.luid, info.device, *info.size,
                     PROFILES[codec], bitrate, fps, 1, 1, GPU_BGRA8)
        self._check("open", self.api["open"](C.byref(cfg), C.byref(self.session)))
        if not self.session:
            raise GpuRejected("native module returned an empty session")
        self.has_image = False
        self._live_rate = live_rate_enabled() and "reconfigure_bitrate" in self.api
        self._retune_failed = False

    def _owner(self):
        if self.owner != get_ident() or not self.session:
            raise GpuRejected("native NVENC requires its live capture-owner thread")

    def _check(self, stage, status):
        if status != OK:
            detail = (self.api["error"]() or b"").decode("ascii", errors="replace")
            raise GpuRejected(f"native NVENC {stage}: {status} {detail}".strip())

    def reconfigure_bitrate(self, bitrate):
        """False requests the existing reopen; never update bitrate on failure."""
        self._owner()
        if self.pending is not None:
            raise GpuRejected("previous native picture still pending")
        if not self._live_rate or self._retune_failed or not 0 < bitrate <= 100_000_000:
            return False
        fn = self.api.get("reconfigure_bitrate")
        if fn is None:
            return False
        if bitrate == self.bitrate:
            return True
        status = fn(self.session, bitrate)
        if status == OK:
            self.bitrate = bitrate
            return True
        if status == -2:  # INCOMPATIBLE: no supported live bitrate capability
            return False
        if status == -3:  # RESOURCE: uncertain driver state; close before reuse
            self._retune_failed = True
            detail = (self.api["error"]() or b"").decode("ascii", errors="replace")
            log.info("remote desktop: native bitrate reconfigure failed; reopening (%s)", detail)
            return False
        self._check("reconfigure_bitrate", status)  # BUSY/INVALID is a contract failure
        return False

    def queue(self, native, *, keyframe, started):
        """Put work in the GPU ring while the source is held; release it before finish()."""
        self._owner()
        if self.pending is not None:
            raise GpuRejected("previous native picture still pending")
        if self._retune_failed:
            raise GpuRejected("native rate failure requires reopen")
        self.serial += 1
        pts = max(self.last_pts + 1, int(started * 1_000_000))
        self.last_pts = pts
        idr = bool(keyframe or not self.has_image)
        if native is not None:
            if native.info != self.info:
                raise GpuRejected("capture device/size/format changed")
            frame = Frame(C.sizeof(Frame), ABI, self.info.luid, self.serial, pts,
                          native.pointer, *self.info.size, GPU_BGRA8, idr)
            self._check("submit", self.api["try_submit"](self.session, C.byref(frame)))
        else:
            if not self.has_image:
                raise GpuRejected("no retained native image to repeat")
            self._check("repeat", self.api["repeat"](self.session, self.serial, pts, idr))
        self.pending = (self.serial, pts, idr)

    def finish(self):
        """Poll one id, give callers owned AU bytes, and return the native lease."""
        self._owner()
        if self.pending is None:
            raise GpuRejected("no pending GPU picture")
        frame_id, pts, forced_idr = self.pending
        expires = time.monotonic() + OUTPUT_WAIT_S
        au = AU(C.sizeof(AU), ABI)
        while True:
            status = self.api["poll"](self.session, C.byref(au))
            if status != AGAIN:
                self._check("poll", status)
                break
            if time.monotonic() >= expires:
                raise GpuRejected("bounded NVENC completion wait expired")
            time.sleep(0.001)  # bounded continuation; yield the capture core between polls
        try:
            if (au.id != frame_id or au.pts != pts or not au.payload or
                    not 0 < au.n <= MAX_CODED_BYTES or (forced_idr and not au.flags & 1)):
                raise GpuRejected("native AU did not match the submitted picture")
            data = C.string_at(au.payload, au.n)
            if self._live_rate and forced_idr and not _has_random_access_au(data, self.codec):
                raise GpuRejected("native reset AU lacks its sequence headers or key picture")
            output = data, bool(au.flags & 1)
        finally:
            self._check("release", self.api["release"](self.session, au.lease))
        self.pending = None
        self.has_image = True
        return output

    def close(self):
        if self.session:
            self._owner()
            handle, self.session = self.session, P()
            self._check("close", self.api["close"](handle))
