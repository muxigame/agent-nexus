"""Unwired media handoff for the Windows capture owner.

No graphics library is loaded. Explicit opt-in and a same-device native
implementation would be required; existing capture and PyAV do not call this.
"""
from dataclasses import dataclass
from threading import get_ident
from typing import Protocol

BGRA8 = "DXGI_FORMAT_B8G8R8A8_UNORM"
NV12 = "DXGI_FORMAT_NV12"


class GpuRejected(Exception):
    """The native backend could not safely fulfill this request."""


@dataclass(frozen=True)
class Stamp:
    generation: int
    frame_id: int
    pts_us: int
    size: tuple[int, int]


@dataclass(frozen=True)
class SurfaceInfo:
    device: int
    luid: int
    format: str
    size: tuple[int, int]


class TextureBorrow:
    """Valid only inside the DXGI owner callback that created it."""
    def __init__(self, info: SurfaceInfo, pointer: int):
        self.info = info
        self._pointer = pointer
        self._thread = get_ident()

    @property
    def pointer(self):
        if not self._pointer or get_ident() != self._thread:
            raise GpuRejected("capture texture lease is unavailable")
        return self._pointer

    def expire(self):
        self._pointer = 0


@dataclass(frozen=True)
class NativeAU:
    stamp: Stamp
    data: bytes
    idr: bool


@dataclass(frozen=True)
class CpuFrame:
    stamp: Stamp
    bgra: bytes
    force_idr: bool


@dataclass(frozen=True)
class RetryCpu:
    """The next actual CPU frame starts a new decoder epoch."""
    minimum_generation: int
    failed_stamp: Stamp


class OwnedSurface(Protocol):
    def readback(self) -> bytes: ...
    def release(self) -> None: ...


class NativeCodec(Protocol):
    device: int
    luid: int
    inputs: frozenset[str]

    def copy(self, source: TextureBorrow) -> OwnedSurface: ...
    def submit(self, surface: OwnedSurface, stamp: Stamp, idr: bool) -> None: ...
    def poll(self) -> NativeAU | None: ...
    def prepare_readback(self, surface: OwnedSurface) -> None:
        """Make this owned texture safe for CPU readback, or raise GpuRejected."""

    def retire(self) -> None:
        """Invalidate completions and arrange safe device-owned cleanup."""


@dataclass
class _InFlight:
    stamp: Stamp
    surface: OwnedSurface
    idr: bool


class MediaHandoff:
    """Owner-thread-only; one raw or submitted frame may be in flight."""
    def __init__(self, backend: NativeCodec | None = None, *, enabled=False, generation=1):
        self._owner = get_ident()
        self._codec = backend if enabled else None
        self._generation = generation
        self._latest = self._last_pts = -1
        self._active: _InFlight | None = None
        self._first = True
        self._cpu_stream = False

    def _owner_check(self):
        if get_ident() != self._owner:
            raise RuntimeError("GPU media must stay on its capture-owner thread")

    def resize_or_replace_device(self, generation: int):
        """No old completions can enter the new generation."""
        self._owner_check()
        if generation <= self._generation:
            raise ValueError("device generation must advance")
        try:
            self._dispose_native()
        finally:
            self._generation, self._latest, self._last_pts, self._first = generation, -1, -1, True
            self._cpu_stream = False

    def offer(self, stamp: Stamp, native, cpu, *, output, chroma="420", idr=False):
        """Called while the source is held; cpu() reads this exact source.

        A successful native submit outlives source release on a separate,
        backend-owned surface. None on return means native completion is pending.
        """
        self._owner_check()
        if self._active is not None:
            raise RuntimeError("the in-flight media output is still pending")
        if (stamp.generation != self._generation or stamp.frame_id <= self._latest or
                stamp.pts_us <= self._last_pts or stamp.frame_id < 0 or stamp.pts_us < 0):
            raise GpuRejected("stale or duplicate capture stamp")
        self._latest, self._last_pts = stamp.frame_id, stamp.pts_us
        codec = self._codec
        if (codec is None or native is None or chroma != "420" or stamp.size != output or
                native.info.size != stamp.size or native.info.format != BGRA8 or
                BGRA8 not in codec.inputs or native.info.device != codec.device or
                native.info.luid != codec.luid or any(i <= 0 or i % 2 for i in stamp.size)):
            return self._cpu(stamp, cpu(), idr or not self._cpu_stream)
        try:
            owned = codec.copy(native)
        except GpuRejected:
            self._dispose_native()
            return self._cpu(stamp, cpu(), True)
        self._active = _InFlight(stamp, owned, idr or self._first or self._cpu_stream)
        try:
            codec.submit(owned, stamp, self._active.idr)
        except GpuRejected:
            # DXGI still holds the original while submit is running here.
            self._dispose_native()
            return self._cpu(stamp, cpu(), True)
        return None

    def _cpu(self, stamp, bgra, idr) -> CpuFrame:
        if not isinstance(bgra, (bytes, bytearray)) or len(bgra) != stamp.size[0] * stamp.size[1] * 4:
            raise GpuRejected("CPU fallback did not produce a whole BGRA8 image")
        self._cpu_stream, self._first = True, False
        return CpuFrame(stamp, bytes(bgra), idr)

    def _dispose_native(self):
        codec, self._codec = self._codec, None
        active, self._active = self._active, None
        try:
            if codec is not None:
                codec.retire()
        finally:
            if active is not None:
                active.surface.release()

    def poll(self) -> NativeAU | CpuFrame | RetryCpu | None:
        self._owner_check()
        active = self._active
        if active is None:
            return None
        try:
            au = self._codec.poll()
            if au is None:
                return None
            if au.stamp != active.stamp:
                raise GpuRejected("native output stamp does not match input")
            if not au.data:
                return None
            if type(au.data) is not bytes:
                raise GpuRejected("native AU must own its immutable bytes")
            if active.idr and not au.idr:
                raise GpuRejected("native output is missing the requested keyframe")
        except GpuRejected:
            try:
                self._codec.prepare_readback(active.surface)
                same_frame = self._cpu(active.stamp, active.surface.readback(), True)
            except GpuRejected:
                self._generation += 1
                self._latest, self._last_pts, self._first = -1, -1, True
                same_frame = RetryCpu(self._generation, active.stamp)
            finally:
                self._dispose_native()
            return same_frame
        self._active = None
        active.surface.release()
        self._cpu_stream, self._first = False, False
        return au
