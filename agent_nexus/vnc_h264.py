"""Video for the built-in VNC (:mod:`agent_nexus.vnc`): the encoders (H.264 everywhere; HEVC and AV1 on the
graphics cards that have them), and the size a picture is sent at.

Split out of ``vnc.py`` so the encoder (candidates, options, rate control) changes on its own; ``vnc``
re-exports every name here (``vnc.H264Encoder``, ``vnc.h264_available``, ``vnc.encoded_size``), which is
what the session and the tests use.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time

from . import paths

log = logging.getLogger(__name__)

#: below 自动 (quality 8) the picture is sent at no more than about 1920x1200
MAX_SCALED_PIXELS = 1920 * 1200
#: 自动 (quality 8) sends the screen's own pixels up to this many (2560x1600, a 1440p / 1600p monitor at its
#: native size: no scaled text); only a larger screen (4K, a wide 5K) is scaled down to about this
MAX_AUTO_PIXELS = 2560 * 1600
#: the swscale filter for a picture that is scaled down: area averaging (each target pixel the mean of the
#: source pixels it covers) keeps thin text readable where bilinear (4 taps, whatever the factor) aliases it
SCALE_FILTER = "AREA"
#: the colours' standard (ITU-R BT.709: H.273's and FFmpeg's number); swscale would take BT.601
BT709 = 1
#: the rate-control (VBV) buffer, in seconds of the bit rate (x264 and NVENC; NVENC's FFmpeg default is 2
#: s). Not the plan's 1.5 frames: measured on a Windows test machine (NVENC, 2560x1440 small text, 8 Mbit/s, 60 fps,
#: the decoded picture against the source) a 1.5-frame buffer gives the frame after a big change 19 dB
#: PSNR (0.25 s: 26, 0.5 s: 33, 2 s: 34) and, worse, the still picture stops refining at ~25 dB (the
#: encoder's output drops to ~120-byte frames, which also ends the session's settle frames): text stays
#: blurry at rest (0.5 s: 35 dB, 2 s: 35.5). x264 the same way (rest ~22 vs ~28 dB). What it buys is a
#: smaller key frame (NVENC 80 KB vs 310 KB at 0.5 s) -- the same bits, spread over the next frames.
#: 0.5 s keeps x264's old buffer and NVENC's quality, with NVENC's worst frame bounded (310 vs 335 KB).
VBV_SECONDS = 0.5
#: ``ANX_DESKTOP_VBV_FRAMES=1.5`` (etc.): the buffer in frames at the session's frame rate instead -- low
#: latency for a big change, at the picture quality above (for a link where the delay matters more)
VBV_FRAMES_ENV = "ANX_DESKTOP_VBV_FRAMES"
#: x264: the very first frame of a stream (the picture a viewer starts from) gets at least this much
#: buffer, then the configured one: a one-off at connect. Only the first one -- x264's buffer fill does
#: not come back mid-stream. Not NVENC: FFmpeg reconfigures NVENC with a forced IDR for any rate-control
#: change (measured on a Windows test machine: a VBV or bit-rate change -> an IDR on the next frame).
FIRST_VBV_SECONDS = 0.5

#: PCI vendor ids of the GPUs that have their own encoder
NVIDIA, INTEL, AMD = 0x10DE, 0x8086, 0x1002
#: the GPU a vendor-specific encoder needs (h264_vaapi: Intel or AMD); the others (Media Foundation,
#: VideoToolbox, x264) run anywhere
ENCODER_VENDORS = {
    "h264_nvenc": (NVIDIA,), "hevc_nvenc": (NVIDIA,), "av1_nvenc": (NVIDIA,), "h264_qsv": (INTEL,), "h264_amf": (AMD,), "h264_vaapi": (INTEL, AMD),
}
_vendors_cache: tuple[int, ...] | None = None


def _windows_vendors(adapters=None) -> tuple[int, ...]:
    """The hardware adapters' PCI vendors, from DXGI (``EnumAdapters1``, the adapter with the primary
    display first). DXGI lists every hardware adapter, the render-only ones too (an Optimus/MSHybrid
    laptop's NVIDIA or AMD dGPU has no display of its own -- ``EnumDisplayDevices`` misses it); the
    software one (Basic Render Driver) is skipped. ``adapters``: a test's [(vendor, flags), ...]."""
    if adapters is None:
        adapters = _dxgi_adapters()
    return tuple(dict.fromkeys(vendor for vendor, flags in adapters if vendor and not flags & 2))


def _dxgi_adapters() -> list[tuple[int, int]]:
    """(VendorId, Flags) of each DXGI adapter, in DXGI's order (Windows only; the COM helpers are Track
    D's, :mod:`agent_nexus.vnc_dxgi`). Raises when DXGI is not there."""
    import ctypes

    from . import vnc_dxgi as dx
    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long
    factory = ctypes.c_void_p()
    dx._check(dxgi.CreateDXGIFactory1(ctypes.byref(dx._guid(dx.IID_IDXGIFactory1)), ctypes.byref(factory)),
              "CreateDXGIFactory1")
    found = []
    try:
        for index in range(64):
            adapter = ctypes.c_void_p()
            hr = dx._call(factory, dx.FACTORY1_ENUM_ADAPTERS1, (dx.U32, ctypes.c_void_p), index,
                          ctypes.byref(adapter))
            if hr & 0xFFFFFFFF == dx.DXGI_ERROR_NOT_FOUND:
                break
            dx._check(hr, "EnumAdapters1")
            try:
                desc = dx._ADAPTER_DESC1()
                dx._check(dx._call(adapter, dx.ADAPTER1_GET_DESC1, (ctypes.c_void_p,), ctypes.byref(desc)),
                          "GetDesc1")
                found.append((desc.VendorId, desc.Flags))
            finally:
                dx._release(adapter)
    finally:
        dx._release(factory)
    return found


def _linux_vendors(root: str = "/sys/bus/pci/devices") -> tuple[int, ...]:
    """The PCI display controllers' vendors (class 0x03xxxx), in bus order. Every PCI GPU, whether or not
    a DRM driver is loaded (``/sys/class/drm`` has no NVIDIA card without nvidia-drm: a headless server
    with an ASPEED BMC would have looked like it had no NVIDIA). () with no PCI bus (ARM SoCs)."""
    import glob
    found = []
    for device in sorted(glob.glob(os.path.join(root, "*"))):
        with contextlib.suppress(OSError, ValueError):
            with open(os.path.join(device, "class")) as handle:
                if int(handle.read().strip(), 16) >> 16 != 0x03:
                    continue
            with open(os.path.join(device, "vendor")) as handle:
                found.append(int(handle.read().strip(), 16))
    return tuple(dict.fromkeys(found))


def gpu_vendors(platform: str | None = None, refresh: bool = False) -> tuple[int, ...]:
    """The PCI vendor ids of this machine's GPUs, render-only ones included; () when unknown (macOS, an
    error, nothing visible): then nothing is skipped. Asked once per process (one DXGI factory / a few
    sysfs reads)."""
    global _vendors_cache
    if _vendors_cache is not None and not refresh and platform is None:
        return _vendors_cache
    platform = platform or sys.platform
    vendors: tuple[int, ...] = ()
    try:
        if platform == "win32":
            vendors = _windows_vendors()
        elif platform.startswith("linux"):
            vendors = _linux_vendors()
    except Exception:  # never in the way of opening an encoder
        vendors = ()
    if platform == sys.platform:
        _vendors_cache = vendors
    return vendors


def order_candidates(names, vendors) -> list[str]:
    """``names`` without the vendor encoders whose GPU is not here (an NVIDIA-only PC no longer spends
    0.4-0.6 s probing Quick Sync and AMF on the first connect), otherwise in their usual order (NVENC
    first: it follows a new bit rate in place; an Optimus laptop keeps it over the Intel that drives the
    display). Unknown vendors (``()``): unchanged. ``vendors`` must list every GPU (see gpu_vendors)."""
    names = list(names)
    if not vendors:
        return names
    return [name for name in names
            if name not in ENCODER_VENDORS or any(v in vendors for v in ENCODER_VENDORS[name])]


def _starts_idr(data: bytes) -> bool | None:
    """Whether the first Annex B slice is an IDR, or None for a packet of headers.
    Stop at the first slice: no scan of the picture itself on the normal path."""
    pos = 0
    while (start := data.find(b"\x00\x00\x01", pos)) >= 0 and start + 3 < len(data):
        kind = data[start + 3] & 31
        if 1 <= kind <= 5:
            return kind == 5
        pos = start + 4
    return None


def hevc_starts_key(data: bytes) -> bool | None:
    """:func:`_starts_idr` for HEVC: whether the first slice is one a decoder can start at."""
    pos = 0
    while (start := data.find(b"\x00\x00\x01", pos)) >= 0 and start + 3 < len(data):
        kind = data[start + 3] >> 1 & 63
        if kind < 32:
            return 16 <= kind <= 21
        pos = start + 4
    return None


def av1_starts_key(data: bytes) -> bool | None:
    """:func:`_starts_idr` for AV1: a sequence header before the first frame (written with every key frame)."""
    pos = 0
    while pos < len(data):
        header = data[pos]
        kind = header >> 3 & 15
        if kind == 1:
            return True
        if kind in (3, 6) or not header & 2:  # a frame (header), or a unit without its size
            return False
        pos += 2 if header & 4 else 1
        size = shift = 0
        while pos < len(data):
            byte = data[pos]
            pos += 1
            size |= (byte & 127) << shift
            shift += 7
            if not byte & 128:
                break
        pos += size
    return None


#: the NAL units an HEVC picture of ours can begin with (desktop-codecs.js HEVC_UNITS)
_HEVC_UNITS = frozenset((0, 1, 19, 20, 32, 33, 34, 35, 39))


def starts_key(data: bytes) -> bool:
    """Whether a decoder can start at this picture, in any of the three codecs (desktop-codecs.js pictureKind tells
    them apart the same way)."""
    if data[:2] == b"\x12\x00":
        return av1_starts_key(data) is True
    at = 3 if data[2:3] == b"\x01" else 4
    hevc = len(data) > at + 1 and not data[at] & 1 and data[at + 1] == 1 and data[at] >> 1 in _HEVC_UNITS
    return (hevc_starts_key if hevc else _starts_idr)(data) is True


def strip_annexb_filler(data: bytes) -> bytes:
    """Remove only complete H.264 Annex B filler_data_rbsp NALs (type 12).

    NVENC's CBR emits padding even when a screen does not change. Keep the
    encoder's rate control intact, but don't spend the remote link on it.
    Valid filler is header 0x0c, zero or more 0xff bytes and rbsp_trailing_bits
    0x80 (plus optional Annex B trailing zero bytes). Every other NAL is
    copied verbatim; malformed/uncertain input and non-picture AUs pass through.
    The no-filler path returns the original bytes without allocation.
    """
    code = b"\x00\x00\x01"
    start = data.find(code, 0, 4)
    if start not in (0, 1) or (start == 1 and data[0] != 0):
        return data
    nal_start = 0
    header = start + 3
    filler_spans = []
    has_vcl = False
    while header < len(data):
        following = data.find(code, header + 1)
        end = len(data) if following < 0 else following - int(data[following-1] == 0)
        if end <= header + 1:
            return data
        h = data[header]
        kind = h & 31
        if h & 128 or not 1 <= kind <= 23:
            return data
        if 1 <= kind <= 5 or kind in (19, 20, 21):
            has_vcl = True
        if kind == 12:
            # Conservatively validate the complete filler RBSP. In particular
            # don't strip unknown/length-prefixed payloads based on a type alone.
            stop = data.find(b"\x80", header + 1, end)
            if (h != 0x0c or stop < 0 or
                    data.count(b"\xff", header + 1, stop) != stop - header - 1 or
                    data.count(b"\0", stop + 1, end) != end - stop - 1):
                return data
            filler_spans.append((nal_start, end))
        if following < 0:
            break
        nal_start, header = end, following + 3
        if header >= len(data):
            return data
    if not filler_spans or not has_vcl:
        return data
    # The usual CBR AU has one trailing filler NAL; one slice/copy at most.
    if len(filler_spans) == 1 and filler_spans[0][1] == len(data):
        return data[:filler_spans[0][0]]
    keep = []
    pos = 0
    view = memoryview(data)
    for first, last in filler_spans:
        if pos < first:
            keep.append(view[pos:first])
        pos = last
    if pos < len(data):
        keep.append(view[pos:])
    return b"".join(keep)


class H264Encoder:
    """PyAV (FFmpeg) H.264, the first encoder that opens here; Annex B access units out.

    ``width``/``height`` are the encoded size: the screen is scaled to it in the same pass that
    converts BGRA to the encoder's pixel format (NVENC can take the BGRA itself, see ``RGB_FORMATS``). The
    encoder that worked is remembered for the process (with the variant that opened and whether it
    holds frames), so the next session opens it once, without trying the others first.

    ``fps`` is the session's frame rate: ``context.framerate`` follows it (and the rate-control buffer
    when it is set in frames, ``VBV_FRAMES_ENV``). ``holds`` says whether the encoder keeps frames back
    (the probe: a blank frame in, nothing out; the asynchronous hardware ones always; and any encoder
    that later gives nothing back for a frame); the session needs output from settle frames before it
    stops sending them to those."""

    #: what comes out, as the viewer names it ({"t":"codec"}), and how its key frames are told (_starts_idr)
    codec = "h264"
    starts_key = staticmethod(_starts_idr)
    CANDIDATES = {
        "win32": ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"),
        "linux": ("h264_nvenc", "h264_vaapi", "h264_qsv", "libx264"),
        "darwin": ("h264_videotoolbox", "libx264"),
    }
    OPTIONS = {
        # intra-refresh: refresh by columns instead of IDR frames; with the endless GOP it changes little
        # today (measured: same frame sizes), it is there for a finite GOP later. forced-idr turns an
        # asked-for I frame into an IDR (a viewer's decoder reset; verified with intra-refresh on).
        "h264_nvenc": {"preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "cbr", "delay": "0",
                       "forced-idr": "1", "intra-refresh": "1"},
        "h264_qsv": {"preset": "veryfast", "async_depth": "1", "look_ahead": "0", "forced_idr": "1"},
        "h264_amf": {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr", "forced_idr": "1"},
        "h264_mf": {"scenario": "display_remoting", "rate_control": "cbr", "hw_encoding": "1"},
        "h264_vaapi": {"rc_mode": "CBR"},
        # VideoToolbox: realtime alone can hold one input frame and emit an SPS without VUI, so
        # hardware decoders can hold several *more*. FFmpeg's low_delay requests Apple's low-latency
        # rate control (requires bit_rate): one-in/one-out with an explicit no-reordering VUI on
        # supported Macs. Keep the settle frames for older hardware/FFmpeg and the fallback variants.
        "h264_videotoolbox": {"realtime": "1", "prio_speed": "1", "allow_sw": "0", "profile": "high",
                              "flags": "+low_delay"},
        # a better preset than H.264's: about 0.5 ms more for a 1080p picture, and they are there for the picture
        "hevc_nvenc": {"preset": "p4", "tune": "ull", "zerolatency": "1", "rc": "cbr", "delay": "0", "forced-idr": "1"},
        "av1_nvenc": {"preset": "p4", "tune": "ull", "zerolatency": "1", "rc": "cbr", "delay": "0", "forced-idr": "1"},
        "hevc_videotoolbox": {"realtime": "1", "prio_speed": "1", "allow_sw": "0", "flags": "+low_delay"},
        "libx264": {"preset": "ultrafast", "tune": "zerolatency", "intra-refresh": "1"},
    }
    #: Optional NVENC setting. VideoToolbox has its own fallback sequence in _variants.
    OPTIONAL = frozenset({"intra-refresh"})
    #: Apple's low-latency rate control can drop consecutive changes after a large IDR when
    #: bandwidth is tight (1080p text at 0.4-2 Mbps). Below 3 Mbps at 1080p, scaled by area,
    #: keep the ordinary hardware rate controller. Never raise the link's bit-rate target.
    VT_LOW_DELAY_1080P = 3_000_000
    #: these follow a new ``bit_rate`` (and VBV buffer) on the next frame (FFmpeg reconfigures them);
    #: the others reopen. VideoToolbox: FFmpeg has no run-time reconfiguration for it, so it reopens.
    DYNAMIC_BITRATE = frozenset({"h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264"})
    #: of those, the ones whose in-place change costs a key frame (FFmpeg forces an IDR on any NVENC
    #: rate-control reconfiguration): the session spaces such changes out (vnc.IDR_RAISE_GAP)
    RECONFIG_IDR = frozenset({"h264_nvenc", "hevc_nvenc", "av1_nvenc"})
    #: encoders that can encode full-chroma 4:4:4 (``chroma="444"``; High 4:4:4 Predictive, profile_idc 244)
    #: and the options that ask for it; the others stay at 4:2:0 whatever is asked
    CHROMA444 = {"libx264": {"profile": "high444"}, "h264_nvenc": {"profile": "high444p"}}
    #: encoders whose rate control gets the VBV buffer (``rc_buffer_size``)
    VBV = frozenset({"h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264"})
    #: ... and those that start with FIRST_VBV_SECONDS of it (see there)
    FIRST_ROOM = frozenset({"libx264"})
    #: encoders that can be fed the screen's BGRA as is (``bgr0``: the alpha byte ignored), first try, with
    #: NV12 the second: no swscale pass on the CPU when the picture is not scaled. OFF unless
    #: ``ANX_DESKTOP_RGB_INPUT=1``: measured on a Windows test machine (RTX 3080, 1440p, PyAV 19's FFmpeg) the
    #: BGRA->NV12 pass is only 1.8 ms (1.0 ms CPU), while NVENC with bgr0 input takes 13.7 ms a frame
    #: instead of 6.8 (four bytes a pixel uploaded, not 1.5): 13.7 vs 8.6 ms in all, and worse scaled.
    #: Worth it once the frame is already on the GPU (DXGI -> D3D11 frames, Track D's later phase).
    RGB_FORMATS = {"h264_nvenc": "bgr0"}
    #: hold frames whatever the probe says: VideoToolbox (see above), and the asynchronous hardware
    #: encoders, whose output for a frame comes back on the same call or not depending on timing (a blank
    #: probe frame is fast; a real 1440p frame under load may not be ready yet -- MF measured both ways)
    FORCED_HOLDS = frozenset({"h264_videotoolbox", "hevc_videotoolbox", "h264_mf", "h264_qsv", "h264_amf"})
    #: the encoder that worked in this process (tried first, and without a probe)
    working: str | None = None
    #: what worked for it: (pixel format, options left out, holds, VT rate-limited).
    #: Re-probe on crossing the VT threshold: a slow link must not pin the next one to legacy mode.
    _working_variant: tuple[str, frozenset, bool, bool] | None = None
    #: (encoder, pixel format) that failed mid-stream in this process: not tried again (an RGB input that
    #: opens and probes fine but fails later would otherwise be chosen again by every new encoder)
    _failed_formats: set = set()

    def __init__(self, width: int, height: int, bitrate: int, fps: int = 60, chroma: str = "420"):
        import av
        self.av = av
        self.width, self.height = width - width % 2, height - height % 2
        self.bitrate = bitrate
        self.fps = max(1, int(fps or 60))
        self.context = None
        self.name = None
        self.holds = True
        #: the chroma actually encoded: "444" only when asked and the encoder that opened can (CHROMA444)
        self.chroma = "420"
        self._name = None
        self._source = None  # the reused BGRA frame
        self.rgb_input = self.RGB_FORMATS if os.environ.get("ANX_DESKTOP_RGB_INPUT", "").strip() == "1" else {}
        platform = sys.platform if sys.platform in self.CANDIDATES else "linux"
        errors = []
        # ANX_DESKTOP_ENCODER=h264_mf (etc.) pins one encoder: troubleshooting, or a driver to avoid.
        pinned = os.environ.get("ANX_DESKTOP_ENCODER", "").strip()
        names = order_candidates(self.CANDIDATES[platform], gpu_vendors())
        if pinned:
            names = [pinned] if self.codec == "h264" else [name for name in names if name == pinned]
        known = type(self).working
        variant = type(self)._working_variant
        if known in names:
            names.remove(known)
            names.insert(0, known)
        self._vt_retry = None
        self._vt_empty = 0
        for name in names:
            self._vt_limited = (name.endswith("_videotoolbox") and
                                bitrate * 1920 * 1080 < self.VT_LOW_DELAY_1080P * self.width * self.height)
            if chroma == "444" and self._open_444(name):
                break
            try:
                if name == known and variant is not None and variant[3] == self._vt_limited:
                    pix_fmt, dropped, holds, _ = variant
                    self.context = self._open(name, pix_fmt, dropped)
                else:
                    pix_fmt, dropped, holds = self._first_open(name)
                    # The probe used up the stream's first IDR frame: start the real stream fresh,
                    # so the viewer's decoder gets a key frame first.
                    self.context = self._open(name, pix_fmt, dropped)
                self.name = name
                self.holds = holds
                type(self).working = name
                type(self)._working_variant = (pix_fmt, dropped, holds, self._vt_limited)
                if name.endswith("_videotoolbox") and "flags" not in dropped:
                    self._vt_retry = dropped | {"flags"}
                break
            except Exception as exc:  # no such GPU / driver: try the next one
                errors.append(f"{name}: {type(exc).__name__}")
                self.context = None
                if name == known:
                    type(self).working = type(self)._working_variant = None
        if self.context is None:
            raise RuntimeError(f"no {self.codec} encoder: " + ", ".join(errors))
        self.started = time.monotonic()
        self.pts = -1
        self.reset = False  # the returned picture (not the input) starts the requested decoder context
        self.waiting_idr = 0

    def _open_444(self, name: str) -> bool:
        """``name`` at 4:4:4 (yuv444p and its High 4:4:4 profile), probed; False (nothing open) when it cannot.
        Not remembered as the working variant: the next 4:2:0 session opens as before."""
        if name not in self.CHROMA444 or (name, "yuv444p") in self._failed_formats:
            return False
        extra = self.CHROMA444[name]
        try:
            self.context = self._open(name, "yuv444p", frozenset(), extra)
            holds = self._probe() or name in self.FORCED_HOLDS
            self.close()
            self.context = self._open(name, "yuv444p", frozenset(), extra)
        except Exception:
            self.close()
            type(self)._failed_formats.add((name, "yuv444p"))
            return False
        self.name, self.holds, self.chroma = name, holds, "444"
        return True

    def _variants(self, name: str):
        """(pixel format, options left out) to try for ``name``: the best first, then the plain one."""
        plain = "yuv420p" if name == "libx264" else "nv12"
        if name.endswith("_videotoolbox"):
            # Older drivers can reject low-latency rate control; older FFmpeg may not take
            # prio_speed. Try both independently before giving up on hardware. Never allow_sw.
            ordinary = [("flags",), ("flags", "prio_speed")]
            variants = ordinary if self._vt_limited else [(), ("prio_speed",), *ordinary]
            return [(plain, frozenset(drop)) for drop in variants]
        optional = self.OPTIONAL & set(self.OPTIONS.get(name, {}))
        first = (getattr(self, "rgb_input", {}).get(name, plain), frozenset())
        second = (plain, frozenset(optional))
        if (name, first[0]) in self._failed_formats and first[0] != plain:
            first = (plain, frozenset())
        return [first] if first == second else [first, second]

    def _first_open(self, name: str) -> tuple[str, frozenset, bool]:
        """Open and probe ``name``, the best variant first; (pixel format, options left out, holds)."""
        error = None
        for pix_fmt, dropped in self._variants(name):
            try:
                self.context = self._open(name, pix_fmt, dropped)
                holds = self._probe() or name in self.FORCED_HOLDS
                self.close()
                return pix_fmt, dropped, holds
            except Exception as exc:
                error = exc
                self.close()
        raise error

    def _vbv(self, first: bool = False) -> int:
        """The rate-control buffer in bits: ``VBV_SECONDS`` (or ``VBV_FRAMES_ENV`` frames), at least the
        first frame's allowance for x264's first frame."""
        frames = 0.0
        with contextlib.suppress(ValueError):
            frames = float(os.environ.get(VBV_FRAMES_ENV, "") or 0)
        bits = self.bitrate / self.fps * frames if frames > 0 else self.bitrate * VBV_SECONDS
        if first and self._name in self.FIRST_ROOM:
            bits = max(bits, self.bitrate * FIRST_VBV_SECONDS)
        return max(1, int(bits))

    def _set_vbv(self, bits: int) -> None:
        """A new buffer size, only when it changed (NVENC reconfigures, with an IDR, on a change)."""
        if self.context.rc_buffer_size != bits:
            self.context.rc_buffer_size = bits

    @classmethod
    def forget(cls, name: str | None = None, pix_fmt: str | None = None) -> None:
        """``name`` (any when None) failed: the next encoder probes every candidate again, and
        ``pix_fmt`` (an RGB input) is not tried for it again in this process."""
        if name is None or cls.working == name:
            cls.working = cls._working_variant = None
        if name and pix_fmt and pix_fmt != ("yuv420p" if name == "libx264" else "nv12"):
            cls._failed_formats.add((name, pix_fmt))

    def _open(self, name: str, pix_fmt: str | None = None, dropped: frozenset = frozenset(), extra: dict | None = None):
        self._name = name  # the one being opened (self.name is set once one worked)
        context = self.av.CodecContext.create(name, "w")
        context.width, context.height = self.width, self.height
        context.pix_fmt = pix_fmt or ("yuv420p" if name == "libx264" else "nv12")
        context.time_base = __import__("fractions").Fraction(1, 1000)
        context.framerate = self.fps
        # said in the stream, and what _frame converts to (viewers take an HD picture without it for BT.709 too)
        context.colorspace = context.color_primaries = context.color_trc = BT709
        context.bit_rate = self.bitrate
        if name in self.VBV:
            # x264 takes a new rate at run time only with VBV on from the start (plain ABR ignores it);
            # NVENC's CBR keeps to it. x264's first frame gets at least FIRST_VBV_SECONDS (encode()).
            context.max_bit_rate = self.bitrate
            context.rc_buffer_size = self._vbv(first=True)
        # no periodic key frames: the stream is reliable, a viewer that needs one asks (a full request)
        context.gop_size = 100000
        context.max_b_frames = 0
        options = {key: value for key, value in self.OPTIONS.get(name, {}).items() if key not in dropped}
        context.options = {**options, **(extra or {})}
        context.open()
        return context

    def _probe(self) -> bool:
        """Two blank frames through the fresh encoder (an unusable one raises here, not mid-session);
        True when one of them gave nothing back: the encoder holds frames (Media Foundation, Quick
        Sync, AMF as measured), and the session sends settle frames after a change."""
        frame = self.av.VideoFrame(self.width, self.height, self.context.pix_fmt)
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        held = False
        for pts in (0, 16):
            frame.pts = pts
            held = not list(self.context.encode(frame)) or held
        return held

    def _frame(self, raw: bytes, size: tuple[int, int], *, _trace=None):
        """The screen's BGRA bytes as a frame of the encoder's format and size (scaled if need be).

        RGB input (NVENC ``bgr0``) at the encoded size is the reused frame itself, no conversion: the
        encoder copies it into its own input surface while encoding, before the next frame overwrites it
        (encodes run one at a time, on the session's encode thread)."""
        width, height = size
        rgb = self.context.pix_fmt in ("bgr0", "bgra")
        layout = self.context.pix_fmt if rgb else "bgra"
        source = self._source
        if source is None or (source.width, source.height, source.format.name) != (width, height, layout):
            source = self._source = self.av.VideoFrame(width, height, layout)
        plane = source.planes[0]
        direct_copy = plane.line_size == width * 4 and plane.buffer_size == len(raw)
        if _trace is not None:
            trace, job = _trace
            trace.stamp("source_copy_begin", job, value=int(direct_copy))
        if direct_copy:
            plane.update(raw)
        else:  # padded rows: through PIL
            from PIL import Image
            image = Image.frombytes("RGB", size, raw, "raw", "BGRX")
            source = self.av.VideoFrame.from_image(image)
        if _trace is not None:
            trace.stamp("source_copy_end", job)
        if rgb and (width, height) == (self.width, self.height) and source.format.name == layout:
            return source
        if _trace is not None:
            trace.stamp("reformat_begin", job)
        result = source.reformat(width=self.width, height=self.height, format=self.context.pix_fmt, dst_colorspace=BT709,
                                 interpolation=SCALE_FILTER if (width, height) != (self.width, self.height) else None)
        if _trace is not None:
            trace.stamp("reformat_end", job)
        return result

    def _trace_codec_packets(self, frame, observation, *, retry: bool = False) -> list[bytes]:
        trace, job = observation
        label = "codec_retry_api" if retry else "codec_api"
        trace.stamp(label + "_begin", job)
        try:
            packets = self.context.encode(frame)
        finally:
            trace.stamp(label + "_end", job)
        materialized = [bytes(packet) for packet in packets]
        trace.stamp(label + "_packets", job, value=len(materialized))
        return materialized

    def encode(self, raw: bytes, size: tuple[int, int], keyframe: bool = False, *, _trace=None) -> bytes:
        if _trace is None:
            frame = self._frame(raw, size)
        else:
            trace, job = _trace
            trace.stamp("pixel_prepare_begin", job)
            frame = self._frame(raw, size, _trace=_trace)
            trace.stamp("pixel_prepare_end", job)
        first = self.pts < 0
        # real time stamps: the rate control spends the bits over real time, whatever the frame rate
        self.pts = max(self.pts + 1, int((time.monotonic() - self.started) * 1000))
        frame.pts = self.pts
        self.reset = False
        if keyframe:
            frame.pict_type = self.av.video.frame.PictureType.I
            if not self.waiting_idr:
                self.waiting_idr = 1
        try:
            if _trace is None:
                packets = [bytes(packet) for packet in self.context.encode(frame)]
            else:
                packets = self._trace_codec_packets(frame, _trace)
            if self._vt_retry is not None:
                self._vt_empty = 0 if packets else self._vt_empty + 1
                if self._vt_empty >= 3 or self.waiting_idr >= 4:
                    # Some complex IDRs exhaust even the nominally adequate rate budget.
                    # Before the settle attempts run out, switch this encoder once to ordinary
                    # VideoToolbox. Re-submit the current picture and verify a real reset below.
                    self.close()
                    self.context = self._open(self.name, "nv12", self._vt_retry)
                    self._vt_retry = None
                    self.waiting_idr = 1
                    frame.pict_type = self.av.video.frame.PictureType.I
                    if _trace is None:
                        packets = [bytes(packet) for packet in self.context.encode(frame)]
                    else:
                        packets = self._trace_codec_packets(frame, _trace, retry=True)
            if self.waiting_idr:
                # A buffered encoder can give back an OLD delta on the call asking for an IDR,
                # or no bytes until a later call. Neither is a reset; never leak the old chain
                # across a path switch. If it ignores the request reopen it via the session.
                start = 0
                for i, packet in enumerate(packets):
                    idr = self.starts_key(packet)
                    if idr is False:
                        start = i + 1  # drop the old picture, but not the next one's SPS/PPS
                    elif idr:
                        packets = packets[start:]
                        self.reset = True
                        self.waiting_idr = 0
                        break
                else:
                    if self.waiting_idr >= 5:
                        raise RuntimeError("no IDR after key frame request")
                    self.waiting_idr += 1
                    packets = []
            data = b"".join(packets)
            if _trace is not None:
                trace.stamp("packet_bytes_end", job, value=len(data))
        except Exception:
            # vnc.py clears ``working`` too; this also drops the remembered variant and its pixel format
            type(self).forget(self.name, self.context.pix_fmt if self.context is not None else None)
            raise
        finally:
            if keyframe:  # the reused frame: the next one is not a key frame unless asked
                frame.pict_type = self.av.video.frame.PictureType.NONE
            if first and self.name in self.FIRST_ROOM and self.context is not None:
                self._set_vbv(self._vbv())  # the start had its room: the configured buffer from now on
        if not data and not self.holds:
            # the probe said "frame in, frame out", but this frame stayed in: holds after all (the
            # session reads ``holds`` each frame, so its settle frames bring this one out), remembered
            self.holds = True
            if type(self).working == self.name and type(self)._working_variant is not None:
                pix_fmt, dropped, _, limited = type(self)._working_variant
                type(self)._working_variant = (pix_fmt, dropped, True, limited)
        # The session's settle/repeat decisions use the original coded size.
        # Transport-only cleanup is on this encoder worker, never the UI/event loop.
        self.encoded_bytes_before_transport = len(data)
        if self.name == "h264_nvenc":
            data = strip_annexb_filler(data)
        self.transport_filler_bytes_removed = self.encoded_bytes_before_transport - len(data)
        return data

    def set_bitrate(self, bitrate: int) -> bool:
        """Change the bit rate in place; False when this encoder must be reopened for it. NVENC: FFmpeg
        forces an IDR with the change (measured; a full picture's worth with the 0.5 s buffer), so the
        session's 15 % hysteresis matters there."""
        if self.name not in self.DYNAMIC_BITRATE:
            return False
        self.bitrate = bitrate
        self.context.bit_rate = bitrate
        if self.name in self.VBV:
            self.context.max_bit_rate = bitrate
            self._set_vbv(self._vbv(first=self.pts < 0))
        return True

    def set_fps(self, fps: int) -> bool:
        """A new session frame rate in place; False when the encoder must be reopened for it.
        ``context.framerate`` cannot change on an open codec, but the time stamps are real time, so only
        the buffer matters: unchanged with the buffer in seconds (the default: no reconfiguration, no
        NVENC IDR); in frames (``VBV_FRAMES_ENV``) FFmpeg reconfigures x264 and NVENC (NVENC with an IDR)."""
        fps = max(1, int(fps or 60))
        if self.name not in self.DYNAMIC_BITRATE:
            return False
        self.fps = fps
        if self.name in self.VBV:
            self._set_vbv(self._vbv(first=self.pts < 0))
        return True

    def close(self) -> None:
        context, self.context = self.context, None
        close = getattr(context, "close", None)  # PyAV >= 14 frees the encoder with the object
        if close is not None:
            with contextlib.suppress(Exception):
                close()


class HevcEncoder(H264Encoder):
    """HEVC, on the graphics cards it was measured on. Nothing else here (Media Foundation, x265) is worth it."""

    codec = "hevc"
    starts_key = staticmethod(hevc_starts_key)
    CANDIDATES = {"win32": ("hevc_nvenc",), "linux": ("hevc_nvenc",), "darwin": ("hevc_videotoolbox",)}
    working = _working_variant = None


class Av1Encoder(H264Encoder):
    """AV1: NVIDIA cards from the RTX 40 series on."""

    codec = "av1"
    starts_key = staticmethod(av1_starts_key)
    CANDIDATES = {"win32": ("av1_nvenc",), "linux": ("av1_nvenc",), "darwin": ()}
    working = _working_variant = None


#: the codecs a viewer that decodes them in hardware is better off with than H.264, best first. 1080p60, a window
#: dragged over a picture, text scrolled -- RTX 4060: H.264 43.2 dB at 27 Mbit/s, AV1 43.4 and HEVC 42.4 at 15; Mac
#: (M6): H.264 42.3 dB at 27 (its worst picture 37.3), HEVC 44.7 at 15 (44.0), in the same time.
BETTER = {"av1": Av1Encoder, "hevc": HevcEncoder}


def try_out() -> int:
    """``anx __encoders``: those of ``BETTER`` that open here, as JSON."""
    found = []
    for codec, encoder in BETTER.items():
        with contextlib.suppress(Exception):
            encoder(640, 360, 2_000_000).close()
            found.append(codec)
    print(json.dumps(found))
    return 0


#: how long trying them out may take (a cold start of the program; a driver that hangs)
TRY_TIMEOUT_S = 60
_better: tuple[str, ...] = ()
_trying = threading.Lock()


def better_codecs(wait: bool = True) -> tuple[str, ...]:
    """Those of ``BETTER`` this computer's graphics card encodes; without ``wait`` what is known of it by now. Tried
    out in a process that ends again (its libraries would keep 30-40 MB here), until something was found."""
    global _better
    if wait:
        with _trying:
            if not _better and any(order_candidates(encoder.CANDIDATES.get(sys.platform, ()), gpu_vendors())
                                   for encoder in BETTER.values()):
                try:
                    done = subprocess.run([*paths.self_argv(), "__encoders"], stdin=subprocess.DEVNULL, capture_output=True,
                                          check=True, timeout=TRY_TIMEOUT_S, env=paths.clean_env(),
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    _better = tuple(codec for codec in json.loads(done.stdout) if codec in BETTER)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    log.warning("the better video encoders could not be tried out: %s", exc)
    return _better


def warm() -> None:
    """Find that out now: at the start of the process that shares this computer's screen, so that a viewer's first
    picture is in the best codec already."""
    threading.Thread(target=better_codecs, name="encoders", daemon=True).start()


def h264_available() -> tuple[bool, str]:
    try:
        import av  # noqa: F401
    except ImportError:
        return False, "PyAV not installed"
    return True, ""


def encoded_size(width: int, height: int, quality: int) -> tuple[int, int]:
    """The size the picture is sent at: 原画 (9) the screen's own; 自动 (8) the screen's own up to
    MAX_AUTO_PIXELS (2560x1600), a larger one scaled down to about that; the lower qualities down to about
    MAX_SCALED_PIXELS (1920x1200: a 4K screen is four times the bits, and the viewer scales it anyway)."""
    limit = None if quality >= 9 else MAX_AUTO_PIXELS if quality == 8 else MAX_SCALED_PIXELS
    if limit is not None and width * height > limit:
        factor = (limit / (width * height)) ** 0.5
        width, height = round(width * factor), round(height * factor)
    return max(2, width - width % 2), max(2, height - height % 2)
