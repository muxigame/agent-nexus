"""Opt-in Windows NVENC backend. All entrypoints run on the DXGI owner."""
import ctypes as C
from functools import lru_cache
from pathlib import Path
from threading import get_ident
import time

from .vnc_gpu_bridge import GpuRejected

U, L, P = C.c_uint32, C.c_uint64, C.c_void_p
ABI, OK, AGAIN, GPU_BGRA8, H264_420 = 1, 0, 1, 1, 1
MAX_CODED_BYTES = 16 * 1024 * 1024
OUTPUT_WAIT_S = 0.120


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
        return output
    except (OSError, AttributeError) as exc:
        raise GpuRejected("optional built DXGI/NVENC module cannot load") from exc


class NativeEncoder:
    def __init__(self, info, fps, bitrate, *, bind=bindings):
        self.info, self.fps, self.bitrate = info, fps, bitrate
        self.owner = get_ident()
        self.pending = None
        self.session = P()
        self.serial = 0
        self.last_pts = -1
        self.api = bind()
        cfg = Config(C.sizeof(Config), ABI, info.luid, info.device, *info.size,
                     H264_420, bitrate, fps, 1, 1, GPU_BGRA8)
        self._check("open", self.api["open"](C.byref(cfg), C.byref(self.session)))
        if not self.session:
            raise GpuRejected("native module returned an empty session")
        self.has_image = False

    def _owner(self):
        if self.owner != get_ident() or not self.session:
            raise GpuRejected("native NVENC requires its live capture-owner thread")

    def _check(self, stage, status):
        if status != OK:
            detail = (self.api["error"]() or b"").decode("ascii", errors="replace")
            raise GpuRejected(f"native NVENC {stage}: {status} {detail}".strip())

    def queue(self, native, *, keyframe, started):
        """Put work in the GPU ring while the source is held; release it before finish()."""
        self._owner()
        if self.pending is not None:
            raise GpuRejected("previous native picture still pending")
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
                raise GpuRejected("native H.264 AU did not match the submitted picture")
            output = C.string_at(au.payload, au.n), bool(au.flags & 1)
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
