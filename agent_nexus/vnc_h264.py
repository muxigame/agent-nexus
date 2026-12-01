"""H.264 for the built-in VNC (:mod:`agent_nexus.vnc`): the encoder, and the size a picture is sent at.

Split out of ``vnc.py`` so the encoder (candidates, options, rate control) changes on its own; ``vnc``
re-exports every name here (``vnc.H264Encoder``, ``vnc.h264_available``, ``vnc.encoded_size``), which is
what the session and the tests use.
"""
from __future__ import annotations

import contextlib
import os
import sys
import time

#: below the best quality the picture is sent at no more than about 1920x1200
MAX_SCALED_PIXELS = 1920 * 1200


class H264Encoder:
    """PyAV (FFmpeg) H.264, the first encoder that opens here; Annex B access units out.

    ``width``/``height`` are the encoded size: the screen is scaled to it in the same pass that
    converts BGRA to the encoder's pixel format. The encoder that worked is remembered for the
    process, so the next session opens it once, without trying the others first."""

    CANDIDATES = {
        "win32": ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"),
        "linux": ("h264_nvenc", "h264_vaapi", "h264_qsv", "libx264"),
    }
    OPTIONS = {
        "h264_nvenc": {"preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "cbr", "delay": "0", "forced-idr": "1"},
        "h264_qsv": {"preset": "veryfast", "async_depth": "1", "look_ahead": "0", "forced_idr": "1"},
        "h264_amf": {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr", "forced_idr": "1"},
        "h264_mf": {"scenario": "display_remoting", "rate_control": "cbr", "hw_encoding": "1"},
        "h264_vaapi": {"rc_mode": "CBR"},
        "libx264": {"preset": "ultrafast", "tune": "zerolatency"},
    }
    #: these follow a new ``bit_rate`` on the next frame (FFmpeg reconfigures them); the others reopen
    DYNAMIC_BITRATE = frozenset({"h264_nvenc", "libx264"})
    #: the encoder that worked in this process (tried first, and without a probe)
    working: str | None = None

    def __init__(self, width: int, height: int, bitrate: int):
        import av
        self.av = av
        self.width, self.height = width - width % 2, height - height % 2
        self.bitrate = bitrate
        self.context = None
        self.name = None
        self._source = None  # the reused BGRA frame
        platform = "win32" if sys.platform == "win32" else "linux"
        errors = []
        # ANX_DESKTOP_ENCODER=h264_mf (etc.) pins one encoder: troubleshooting, or a driver to avoid.
        pinned = os.environ.get("ANX_DESKTOP_ENCODER", "").strip()
        names = [pinned] if pinned else list(self.CANDIDATES[platform])
        known = type(self).working
        if known in names:
            names.remove(known)
            names.insert(0, known)
        for name in names:
            try:
                if name != known:
                    self.context = self._open(name)
                    self._probe()
                    # The probe used up the stream's first IDR frame: start the real stream fresh,
                    # so the viewer's decoder gets a key frame first.
                self.context = self._open(name)
                self.name = name
                type(self).working = name
                break
            except Exception as exc:  # no such GPU / driver: try the next one
                errors.append(f"{name}: {type(exc).__name__}")
                self.context = None
                if name == known:
                    type(self).working = None
        if self.context is None:
            raise RuntimeError("no H.264 encoder: " + ", ".join(errors))
        self.started = time.monotonic()
        self.pts = -1

    def _open(self, name: str):
        context = self.av.CodecContext.create(name, "w")
        context.width, context.height = self.width, self.height
        context.pix_fmt = "yuv420p" if name == "libx264" else "nv12"
        context.time_base = __import__("fractions").Fraction(1, 1000)
        context.framerate = 60
        context.bit_rate = self.bitrate
        if name == "libx264":
            # x264 takes a new rate at run time only with VBV on from the start (plain ABR ignores it)
            context.max_bit_rate = self.bitrate
            context.rc_buffer_size = max(1, self.bitrate // 2)
        # no periodic key frames: the stream is reliable, a viewer that needs one asks (a full request)
        context.gop_size = 100000
        context.max_b_frames = 0
        context.options = dict(self.OPTIONS.get(name, {}))
        context.open()
        return context

    def _probe(self) -> None:
        frame = self.av.VideoFrame(self.width, self.height, self.context.pix_fmt)
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        frame.pts = 0
        list(self.context.encode(frame))

    def _frame(self, raw: bytes, size: tuple[int, int]):
        """The screen's BGRA bytes as a frame of the encoder's format and size (scaled if need be)."""
        width, height = size
        source = self._source
        if source is None or (source.width, source.height) != (width, height):
            source = self._source = self.av.VideoFrame(width, height, "bgra")
        plane = source.planes[0]
        if plane.line_size == width * 4 and plane.buffer_size == len(raw):
            plane.update(raw)
        else:  # padded rows: through PIL
            from PIL import Image
            image = Image.frombytes("RGB", size, raw, "raw", "BGRX")
            source = self.av.VideoFrame.from_image(image)
        return source.reformat(width=self.width, height=self.height, format=self.context.pix_fmt,
                               interpolation="BILINEAR" if (width, height) != (self.width, self.height) else None)

    def encode(self, raw: bytes, size: tuple[int, int], keyframe: bool = False) -> bytes:
        frame = self._frame(raw, size)
        # real time stamps: the rate control spends the bits over real time, whatever the frame rate
        self.pts = max(self.pts + 1, int((time.monotonic() - self.started) * 1000))
        frame.pts = self.pts
        if keyframe:
            frame.pict_type = self.av.video.frame.PictureType.I
        return b"".join(bytes(packet) for packet in self.context.encode(frame))

    def set_bitrate(self, bitrate: int) -> bool:
        """Change the bit rate in place; False when this encoder must be reopened for it."""
        if self.name not in self.DYNAMIC_BITRATE:
            return False
        self.bitrate = bitrate
        self.context.bit_rate = bitrate
        if self.name == "libx264":
            self.context.max_bit_rate = bitrate
            self.context.rc_buffer_size = max(1, bitrate // 2)
        return True

    def close(self) -> None:
        context, self.context = self.context, None
        close = getattr(context, "close", None)  # PyAV >= 14 frees the encoder with the object
        if close is not None:
            with contextlib.suppress(Exception):
                close()


def h264_available() -> tuple[bool, str]:
    try:
        import av  # noqa: F401
    except ImportError:
        return False, "PyAV not installed"
    return True, ""


def encoded_size(width: int, height: int, quality: int) -> tuple[int, int]:
    """The size the picture is sent at: the screen's, down to about 1920x1200 below the best quality
    (a 4K screen is four times the bits, and the viewer scales it down to its window anyway)."""
    if quality < 9 and width * height > MAX_SCALED_PIXELS:
        factor = (MAX_SCALED_PIXELS / (width * height)) ** 0.5
        width, height = round(width * factor), round(height * factor)
    return max(2, width - width % 2), max(2, height - height % 2)
