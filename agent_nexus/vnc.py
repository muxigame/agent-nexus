"""A small built-in VNC (RFB 3.8) server for remote desktop over the P2P tunnel.

It serves one viewer per stream that :class:`~agent_nexus.remote_hub.RemoteHub` hands it after
the ticket check, so it needs no VNC password ("None" security). The screen is captured by the
platform's backend (:func:`open_screen`: ``vnc_mac`` / ``vnc_dxgi`` when shipped), else with ``mss``
(Windows GDI, X11). The pointer is never drawn into the picture -- the viewer shows its
own, local pointer at once, and the server only sends the pointer's *shape* (RFB Cursor
pseudo-encoding) when it changes on this machine (arrow, I-beam, hand...).

Video: H.264 (RFB encoding 50, noVNC decodes it with WebCodecs -- in hardware) from the first
encoder that works here: NVENC, Quick Sync, AMF, Media Foundation (Windows), VAAPI (Linux),
then libx264 -- all low latency (no B-frames, zero-latency tuning, no periodic key frames), a
frame only when the screen or the pointer changed (the encoder is in :mod:`agent_nexus.vnc_h264`). Fences pace the frames to what the link carries
and the bit rate follows it (:class:`Flow`), and the viewer's own reports (:class:`Feedback`: its decode
backlog) between control steps; 自动 sends the native size up to 2560x1600, the lower qualities scale a
large screen to about 1920x1200. 4:4:4 when the viewer asks and the encoder can. A viewer without H.264 gets Tight/JPEG of the changed area, or
Raw. Input goes in with ``SendInput`` on Windows, Quartz events on macOS (``vnc_mac``, which also
gates on the 屏幕录制 / 辅助功能 permissions) and XTEST on X11 (``python-xlib``); without an input
backend the session is view-only.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import math
import logging
import os
import struct
import sys
import time
from collections import deque
from threading import local

from . import gamepad, sound
from .nested import nested
from .vnc_cadence import CADENCE_MESSAGE, FenceCadence, SendCadence

# The encoder lives in vnc_h264; these names stay importable (and patchable) here.
from .vnc_h264 import BETTER, MAX_SCALED_PIXELS, H264Encoder, better_codecs, encoded_size, h264_available  # noqa: F401

if sys.platform == "win32" and sys.version_info < (3, 13):
    class _FineTime:
        """``time`` with a fine ``monotonic()``: before Python 3.13 it is GetTickCount64 on Windows, which moves
        in 15.6 ms steps. The input re-checks (INPUT_RECHECKS: 4, 12 and 25 ms after an input) compare such
        times: an input and the last look fell into one step, the re-checks counted as done, and the first
        move after a pause waited for the end of the hot window (~0.2 s; seen in Windows CI). perf_counter is
        QueryPerformanceCounter (what 3.13's monotonic uses). Tests patch ``vnc.time.monotonic`` as before."""
        monotonic = staticmethod(time.perf_counter)

        def __getattr__(self, name):
            return getattr(_time_module, name)

    _time_module = time
    time = _FineTime()

log = logging.getLogger(__name__)
RAW, TIGHT, H264 = 0, 7, 50
DESKTOP_SIZE = -223
CURSOR = -239
#: ContinuousUpdates: the server pushes frames instead of waiting for each request (one fewer
#: round trip per frame -- the frame rate no longer depends on the network latency)
CONTINUOUS_UPDATES = -313
JPEG_QUALITY = {0: 30, 1: 40, 2: 50, 3: 60, 4: 65, 5: 70, 6: 75, 7: 80, 8: 85, 9: 92}
#: noVNC's quality levels (-32 .. -23 => 0 .. 9)
QUALITY_BASE = -32
FRAME_INTERVAL = 1 / 60
IDLE_POLL = 0.016
#: keep idle poll at 16ms so the first pointer/key event after a pause never pays a 33ms stall
IDLE_POLL_STILL = 0.016
#: the fast poll lasts this long after the last change, or after the last input
HOT_SECONDS = 2.0
#: after an input event, look at the screen again this long after it even when nothing changed yet:
#: the first is the app's repaint delay, the later ones catch a slow repaint (a menu, a caret blink)
INPUT_RECHECKS = (0.004, 0.012, 0.025)
#: After a change, at most this many more frames of the same picture. Two jobs: an encoder that keeps a
#: frame or two (``H264Encoder.holds``, measured by the probe; without the attribute an encoder counts as
#: holding) releases the last change only when more frames come in -- without these the picture stayed on
#: an old frame until the screen changed again; and every encoder refines a big change over the next
#: frames (its rate-control buffer caps that first frame: ~33 dB with the 0.5 s buffer, ~19 with a 1.5-frame
#: one -- measured on NVENC, 1440p text, vnc_h264.VBV_SECONDS). Settling stops at the first
#: small output (under SETTLE_SMALL: the picture is as good as it gets), for a holding encoder only once
#: SETTLE_OUTPUTS settle frames produced output (by then it has let the change out); a change whose own
#: frame is already small gets none from an encoder that holds nothing.
SETTLE_FRAMES = 2
SETTLE_OUTPUTS = 2
SETTLE_SMALL = 2048
#: keep-warm (the viewer offered ANX_KEEPALIVE): a lone fence this often while the screen is still --
#: ~20 bytes that keep the round-trip/rate samples fresh and Wi-Fi, NAT and the tunnel awake
KEEPALIVE_INTERVAL = 0.2
#: optional decoder keep-warm: after REPEAT_AFTER seconds still, the last picture again REPEAT_HZ times a
#: second while a repeat stays under REPEAT_MAX_BYTES (a settled picture's P frame is tens of bytes; x264's
#: "refinement" of a fresh one is 20-38 KB). 0 = off: the viewer then shows 静止 rather than a frame rate.
REPEAT_HZ = 0
REPEAT_AFTER = 1.0
REPEAT_MAX_BYTES = 2048
#: 自动 goes above 60 fps (to a 90 Hz+ monitor's rate) only after the link was clean (:meth:`Session._clean`)
#: for FAST_AFTER control steps in a row (CONTROL_PERIOD each: 3 s), and back after FAST_DROP unclean ones (2 s): the encoder is
#: told the rate (``set_fps``: nothing to redo with the buffer in seconds, the default; a reconfiguration
#: -- an IDR on NVENC -- with the buffer in frames, or a reopen on a fixed-rate encoder) -- not something to
#: flip every second
FAST_AFTER = 6
FAST_DROP = 4
#: a round-trip sample older than this says nothing about the link now: no raising the bit rate on it
FRESH_SAMPLE = 1.0
#: RFB Fence (flow control, :class:`Flow`): pseudo-encoding, and the "request" flag
FENCE = -312
FENCE_REQUEST = 1 << 31
#: updates in flight at most, and the bytes allowed before the first measure / at the least
MAX_INFLIGHT = 8
#: ... on a long path more: 8 in flight over a 208 ms round trip is 38 updates a second at the very most, in
#: bursts (8 frames, then nothing until the first answer). Enough for INFLIGHT_FPS over 1.5 round trips, and
#: the byte window still holds a link that queues (:meth:`Flow.count_limit`)
INFLIGHT_FPS = 60
INFLIGHT_LONG = 48
INITIAL_WINDOW = 512 * 1024
MIN_WINDOW = 96 * 1024
#: seconds of fence answers behind the round-trip minimum and the delivery rate
RTT_WINDOW = 10.0
RATE_WINDOW = 2.0
#: no answer to a fence for this long: the viewer (or the tunnel) is gone; also the longest a write may
#: wait for the link to take it (``drain``: a wedged tunnel stream held the sender there for good)
STALL_TIMEOUT = 20.0
#: a capture, an encode or a pointer-shape query that has not come back after this long: its thread is
#: stuck (a driver, a desktop switch) -- the session ends (the viewer reconnects, with fresh threads)
#: instead of showing one picture for ever
WORK_TIMEOUT = 15.0
#: Input is injected on its own thread, in order, never in the way of the messages behind it (the fence
#: answers: injection that took longer than the viewer's pointer interval -- SendInput behind a slow
#: low-level hook, a secure desktop -- held them back and the picture stalled for seconds, or for good).
#: Pointer moves waiting there are merged (the newest position wins; a button change is never merged);
#: at most INPUT_QUEUE_MAX events wait: beyond that a move or a key's autorepeat makes room (the oldest
#: one waiting, or the new one), another press is dropped (logged), a release is never dropped (a key
#: or a button would stay down on that machine) -- up to INPUT_QUEUE_HARD. Keys and buttons still down
#: when the session ends are released. An injection longer than INPUT_SLOW is logged.
INPUT_QUEUE_MAX = 512
INPUT_QUEUE_HARD = 1024
INPUT_SLOW = 0.25
#: per-session numbers in the log (:class:`SessionStats`): every STATS_INTERVAL seconds with frames in
#: it, and once when the session ends. A frame interval over MOTION_GAP is a still screen, not a hitch;
#: one over HITCH (and 3 frame intervals) during motion counts as a hitch.
STATS_INTERVAL = 60.0
MOTION_GAP = 1.0
HITCH = 0.1
#: the bit rate a session starts at (bits/s) below 自动; it climbs to the quality's ceiling
START_BITRATE = 3_000_000
#: 自动 and 原画 start here for a 1920x1080 picture, scaled with the picture's pixels (AUTO_START_SCALE: half
#: to twice as much) -- a 1440p desktop starts near 11 Mbit/s instead of crawling up from 3 for seconds
AUTO_START_BITRATE = 6_000_000
AUTO_START_SCALE = (0.5, 2.0)
MIN_BITRATE = 400_000
#: the rate control's step (:meth:`Session._control`): every CONTROL_PERIOD seconds it follows the link --
#: up by RAMP_PER_SECOND a second (multiplicative, compounded per step) while the viewer keeps up, down to
#: what got through as soon as it does not
CONTROL_PERIOD = 0.5
RAMP_PER_SECOND = 1.5
#: the viewer's feedback (``{"t":"fb"}``, every ~250 ms from a viewer of this release, :class:`Feedback`):
#: a report older than FEEDBACK_FRESH says nothing (a background tab's timers fire about once a second, so
#: well above that); BACKLOG_FRAMES pictures waiting in its decoder or render queue, or a decode slower than
#: DECODE_SLOW frame intervals, on BEHIND_REPORTS reports in a row, is a viewer that does not keep up: the
#: bit rate comes down at once, between two control steps -- once per backlog (a report that says it caught
#: up re-arms it: a decoder's backlog does not drain within one report of a cut). Still behind for
#: DECODER_BOUND_REPORTS more reports with the link calm (自动): the decoder is the limit, not the bits --
#: the frame rate comes down instead (by DECODER_FPS_STEP, to DECODER_FPS_MIN at the least), and climbs
#: back by 1 / DECODER_FPS_STEP after every DECODER_FPS_RECOVER seconds the viewer kept up
FEEDBACK_FRESH = 2.5
BACKLOG_FRAMES = 3
BEHIND_REPORTS = 2
DECODER_BOUND_REPORTS = 4
DECODER_FPS_STEP = 0.75
DECODER_FPS_MIN = 15
DECODER_FPS_RECOVER = 10.0
DECODE_SLOW = 2.0
FAST_LOWER_GAP = 0.25
#: a report's receive rate is a delivery sample only with at least this many pictures a second in it
DELIVERY_FPS = 5
#: a cut for round trips growing goes to what got through only when the sender was held up by the link (its
#: byte window full) or sent near the target (at least LINK_LIMITED of it); content that needed less
#: (a scroll at 2 of 20 Mbit/s) says nothing about the link: then 85 % of the current rate
LINK_LIMITED = 0.7
#: round trips this much (and 2 x the minimum) above the minimum: frames are queueing on the way -- the bit
#: rate comes down at once too (at most every FAST_LOWER_GAP)
QUEUE_DELAY = 0.15
#: an encoder whose in-place rate change costs a key frame (NVENC: H264Encoder.RECONFIG_IDR) is changed
#: at most this often: up every IDR_RAISE_GAP seconds, down every IDR_LOWER_GAP by IDR_LOWER_CHANGE x or
#: more (the reopen encoders' rule: a key frame is several P frames, the last thing a congested link needs
#: twice a second), a smaller cut after IDR_SMALL_LOWER_GAP
IDR_RAISE_GAP = 2.0
IDR_LOWER_GAP = 2.0
IDR_LOWER_CHANGE = 1.5
IDR_SMALL_LOWER_GAP = 5.0
#: an encoder that must be reopened for a new rate (Media Foundation, Quick Sync, AMF, VAAPI,
#: VideoToolbox): down at most every REOPEN_LOWER_GAP seconds (and by REOPEN_LOWER_CHANGE x), up at most every
#: REOPEN_RAISE_GAP -- each reopen is a key frame and a hitch, never repeated in a burst
REOPEN_LOWER_GAP = 5.0
REOPEN_LOWER_CHANGE = 1.5
REOPEN_RAISE_GAP = 15.0
DEFAULT_QUALITY = 6
#: Agent Nexus' own pseudo-encodings (private, negative, far from every registered one; an older host
#: ignores them: SetEncodings only tests membership). The viewer asks for a frame rate by sending
#: ``ANX_FPS_BASE - fps`` (fps 1..ANX_FPS_MAX; 0, or none sent, is 自动), and opts into idle
#: heartbeats (a lone fence while the screen is still) with ``ANX_KEEPALIVE``. Hosts that understand
#: them announce ``desktop/3``.
ANX_FPS_BASE = -0x414E5000
ANX_FPS_MAX = 240
ANX_KEEPALIVE = ANX_FPS_BASE + 1
#: a viewer of this release (it sends the ``{"t":"fb"}`` reports and prunes its render queue) lists
#: ANX_VIDEO: only such a viewer gets 自动's native size, high ceiling and fast ramp; an older one sending 8
#: keeps the old 自动 (about 1920x1200, LEGACY_AUTO_BITRATE, LEGACY_RAMP_PER_SECOND), which it was built for
ANX_VIDEO = ANX_FPS_BASE + 2
#: the codecs better than H.264 that the viewer wants, in its order: the first that this computer's graphics card
#: encodes (vnc_h264.better_codecs) is used, H.264 when none is. Sent again when the viewer's choice changes
ANX_CODECS = {ANX_FPS_BASE + 3: "av1", ANX_FPS_BASE + 4: "hevc"}
LEGACY_AUTO_BITRATE = 14_000_000
LEGACY_RAMP_PER_SECOND = 1.5 ** 0.5
#: The Agent Nexus RFB extension (docs/design.md §22.6): a viewer that lists ANX_EXT in SetEncodings may
#: exchange EXT_TYPE messages with the host, both ways -- u8 type 251, 3 bytes padding, u32 big-endian
#: length, that many bytes of UTF-8 JSON (at most EXT_MAX; more is a protocol error, as is a 251 from a
#: viewer that did not list ANX_EXT). Right after it sees ANX_EXT the host sends ``hello`` (features,
#: ``clip_dir``, ``host_os``), then ``screens``; the viewer sends ``screen`` (switch monitor) and ``clip``
#: (host clipboard), the host answers ``clip-ok`` / ``clip-error`` and sends ``clip`` when something is
#: copied on the host. ANX_EXT is -1095976960 (0xBEACB800); ANX_EXT_ALT, 0xBEAD0000 as a signed 32-bit int
#: (what the contract's hex said), is taken the same way. Both lie far from ANX_FPS_BASE's range.
ANX_EXT = -1095976960
ANX_EXT_ALT = -0x41530000
EXT_TYPE = 251
EXT_MAX = 24 * 1024 * 1024
EXT_VERSION = 1
#: how often the monitor layout is looked at for a change (a monitor plugged in, a new arrangement)
SCREENS_POLL = 2.0
#: H.264 bitrate ceiling (bits/s) per noVNC quality level 0..9 (8: 自动, at the native size up to 2560x1600;
#: 9: 原画) -- ceilings: the link decides how much of it is used (:meth:`Session._control`)
H264_BITRATE = {0: 1_500_000, 1: 2_000_000, 2: 3_000_000, 3: 4_000_000, 4: 5_000_000, 5: 6_000_000,
                6: 8_000_000, 7: 10_000_000, 8: 30_000_000, 9: 50_000_000}
#: the share of 自动's and 原画's ceilings that gives the same picture in a better codec (vnc_h264.BETTER); the
#: lower qualities keep their bits, for a better picture
BETTER_BITS = 0.6
#: the quality the warm encoder (opened during the handshake) is sized for: 自动, what a viewer of this
#: release asks for by default (an older viewer's 均衡 gets a new encoder, as before)
WARM_QUALITY = 8
#: video features a host of this release offers in its extension hello (``hello.video``; the ``features``
#: list stays what it was): ``feedback`` -- it takes the viewer's ``{"t":"fb"}`` reports; ``yuv444`` -- it
#: takes ``{"t":"chroma","mode":"444"}`` and answers with the chroma it encodes
#: ``kf`` -- it takes ``{"t":"kf"}`` (a key frame now: a viewer that skipped deltas behind a decoder backlog;
#: at most one per KF_GAP, one asked for sooner put off to then); ``stats`` -- it takes ``{"t":"stats"}`` (decode_q, render_lag ms, decoded,
#: dropped: a viewer more than STATS_QUEUE pictures or STATS_LAG behind gets at most STATS_FPS and no raise);
#: ``ping`` -- it answers ``{"t":"ping","id"}`` with ``{"t":"pong","id"}`` (the viewer's round-trip time).
#: After the hello ``{"t":"codecs","encodes":["av1","hevc"]}``: what the viewer can choose from (ANX_CODECS; not sent
#: when nothing). Which one a picture is in the viewer sees in the picture itself
VIDEO_FEATURES = ("feedback", "yuv444", "kf", "stats", "fence-join/1", "commit-gaps/1", "ping")
KF_GAP = 0.3
#: capture failing: the first retry after this long, doubling up to RECAPTURE_MAX (a lock screen or UAC prompt
#: comes back within that; a capture that cannot work is not reopened twice a second for hours)
RECAPTURE_FIRST = 0.5
RECAPTURE_MAX = 2.0
#: capture failing this long in a disconnected Windows session: the session ends (session_disconnected)
DISCONNECTED_GRACE = 3.0
STATS_QUEUE = 2
STATS_LAG = 0.1
STATS_FPS = 30


def start_bitrate(quality: int, size: tuple[int, int]) -> int:
    """The bit rate a session starts at: 自动 / 原画 AUTO_START_BITRATE scaled with the picture's pixels
    (against 1920x1080, within AUTO_START_SCALE), the others START_BITRATE; never above the ceiling."""
    cap = H264_BITRATE.get(quality, 8_000_000)
    if quality < 8:
        return min(cap, START_BITRATE)
    pixels = max(0, size[0]) * max(0, size[1])
    low, high = AUTO_START_SCALE
    scale = min(high, max(low, pixels / (1920 * 1080))) if pixels else 1.0
    return int(min(cap, AUTO_START_BITRATE * scale))


class Feedback:
    """The viewer's last report (``{"t":"fb"}``): ``rx`` bytes a second it received, ``q`` pictures in its
    decoder, ``rq`` in its render queue, ``dec`` the mean decode time (ms), ``drop`` / ``skip`` pictures
    dropped / not drawn since the previous report, ``fps`` pictures decoded a second; ``at`` when it came."""

    FIELDS = ("rx", "q", "rq", "dec", "drop", "skip", "fps")

    def __init__(self):
        self.at = 0.0
        self.reports = 0
        self.values = dict.fromkeys(self.FIELDS, 0.0)

    def update(self, message: dict, now: float | None = None) -> bool:
        values = {}
        for key in self.FIELDS:
            value = message.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 1e12:
                return False
            values[key] = float(value)
        self.values = values
        self.at = time.monotonic() if now is None else now
        self.reports += 1
        return True

    def fresh(self, now: float | None = None) -> bool:
        return self.reports > 0 and (time.monotonic() if now is None else now) - self.at <= FEEDBACK_FRESH

    def __getattr__(self, name):
        values = self.__dict__.get("values")
        if values is not None and name in values:
            return values[name]
        raise AttributeError(name)

    def behind(self, interval: float) -> bool:
        """The viewer does not keep up: pictures pile up in its decoder or render queue, or decoding one
        takes longer than DECODE_SLOW frame intervals (and 50 ms)."""
        v = self.values
        slow = v["dec"] > 50 and v["dec"] > DECODE_SLOW * interval * 1000
        return v["q"] >= BACKLOG_FRAMES or v["rq"] >= BACKLOG_FRAMES or slow


def available() -> tuple[bool, str, str]:
    """Whether this device has a desktop to share: (ok, why not, code).

    ``code`` is a short ASCII name of the reason (empty when ok): it goes to the viewer with the
    refusal (the ERROR frame's ``code``, then the WebSocket close reason ``code:<x>``, which is
    limited to 123 bytes -- too short for the Chinese text), and the viewer words it itself. On macOS
    the backend module (``vnc_mac``, when shipped) decides: the screen-recording permission."""
    try:
        import mss  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError as exc:
        return False, f"missing {exc.name}", "missing_dependency"
    if sys.platform.startswith("linux"):
        if not os.environ.get("DISPLAY"):
            return False, "no X11 display (a server without a desktop offers the shell only)", "no_display"
    if sys.platform == "win32":
        try:
            import ctypes
            if ctypes.windll.user32.GetDesktopWindow() == 0:
                return False, "no interactive desktop", "no_desktop"
        except Exception:
            return False, "no interactive desktop", "no_desktop"
    if sys.platform == "darwin":
        mac = _backend("vnc_mac")
        if mac is not None and hasattr(mac, "available"):
            return mac.available()
    return True, "", ""


def session_disconnected() -> bool:
    """Whether this process's Windows session is a disconnected one (its Remote Desktop client closed, nobody
    took it over at the console): nothing to capture there, by GDI or DXGI. False elsewhere, for session 0 (the
    service, whose session helpers capture) and whenever Windows does not say."""
    if sys.platform != "win32":
        return False
    try:
        from . import winsession
        return winsession.own_session_disconnected()
    except Exception:
        return False


#: refusals the owner fixes at the machine itself (a macOS privacy permission): the desktop service is
#: still offered, so a viewer gets the code and its guidance instead of no 远程桌面 at all
GRANTABLE = frozenset({"mac_screen_permission", "mac_accessibility_permission"})


def _backend(name: str):
    """``agent_nexus.<name>`` (a platform capture/input module), or None when it is not shipped or does
    not import here (a missing pyobjc, comtypes...): imported only when a session needs it."""
    import importlib
    try:
        return importlib.import_module(f"{__package__ or 'agent_nexus'}.{name}")
    except ImportError as exc:
        # From source a module that is not there is simply not shipped; a frozen build was meant to collect it,
        # so its absence is a packaging mistake worth a line in the log.
        from . import paths
        if paths.is_frozen() or getattr(exc, "name", None) != f"{__package__ or 'agent_nexus'}.{name}":
            log.warning("remote desktop: %s does not load here (%s)", name, exc)
        return None


# --------------------------------------------------------------------------- capture

class _NoMonitor(RuntimeError):
    """No physical or existing virtual display with usable capture geometry."""


class Screen:
    """The ``mss`` capture (GDI BitBlt on Windows, XGetImage on X11): the fallback of every platform.

    The capture interface a session uses (:func:`open_screen` picks the backend; ``vnc_mac.MacScreen``
    and ``vnc_dxgi.DxgiScreen`` implement the same):

    - ``left``, ``top``, ``width``, ``height``: the shared monitor, in the coordinates input goes in
      with; ``width``/``height`` become the captured pixel size after the first ``grab_raw``.
    - ``grab_raw() -> (bytes | buffer, (w, h), changed)``: BGRA rows of exactly ``w * 4`` bytes.
      ``changed`` is True/False when the backend knows whether anything changed since its previous
      grab (DXGI's accumulated frames, ScreenCaptureKit's frame status), None when it does not -- the
      session compares the bytes itself. (A two-item result counts as ``changed=None``.)
    - ``wait_change(timeout) -> bool`` (optional): block, on the capture thread, until the screen
      changes or ``timeout`` seconds pass; False: nothing changed (the session then skips the grab),
      True/None: grab. A backend without it is polled (every IDLE_POLL_STILL on a still screen, and right
      after input).
    - ``refresh_hz``: the monitor's refresh rate, the most frames per second worth capturing.
    - ``point_scale``: capture pixels per input coordinate unit (2.0 on a Retina Mac, whose input
      goes in in points; 1.0 elsewhere). The input backend divides by it.
    - ``grab()`` (an RGB image, the JPEG path), ``cursor(known)``, ``close()``.
    """

    #: input goes in in captured pixels (and there is no wait_change(): mss knows of a change only by looking)
    point_scale = 1.0

    def __init__(self, index: int | None = None, rect=None):
        """``index``: the monitor the viewer chose (a position in :func:`list_screens`: mss's ``monitors[1:]``);
        ``rect`` (left, top, width, height): the monitor showing it (another backend's choice, which this one
        stands in for). Neither, or none that matches: ``monitors[1]``, as always."""
        import mss
        self.mss = mss.mss()
        try:
            monitors = self.mss.monitors
            if not monitors:
                raise _NoMonitor("no active display")
        except Exception:
            self.close()
            raise
        self.monitor = monitors[1] if len(monitors) > 1 else monitors[0]
        if index is not None and 0 <= index < len(monitors) - 1:
            self.monitor = monitors[index + 1]
        elif rect is not None:
            shown = [m for m in monitors[1:] if (m["left"], m["top"], m["width"], m["height"]) == tuple(rect)] \
                or [m for m in monitors[1:] if (m["left"], m["top"]) == tuple(rect[:2])]
            if shown:
                self.monitor = shown[0]
        self.left, self.top = self.monitor["left"], self.monitor["top"]
        self.width, self.height = self.monitor["width"], self.monitor["height"]
        if self.width < 2 or self.height < 2:
            self.close()
            raise _NoMonitor("no active display with usable dimensions")
        self.refresh_hz = _refresh_hz()

    def grab(self):
        from PIL import Image
        shot = self.mss.grab(self.monitor)
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def grab_raw(self):
        """(BGRA bytes, (w, h), None) -- comparing bytes is far cheaper than comparing images, and the
        session does that (mss cannot tell a change)."""
        if sys.platform == "win32":
            try:
                from . import winsession
                if winsession.sync_input_desktop():
                    import mss
                    with contextlib.suppress(Exception):
                        self.mss.close()
                    self.mss = mss.mss()
            except Exception:
                pass
        shot = self.mss.grab(self.monitor)
        return shot.bgra, shot.size, None

    def close(self):
        with contextlib.suppress(Exception):
            self.mss.close()

    def cursor(self, known=None):
        """(key, (hot_x, hot_y), RGBA image) of the pointer's current shape, or None.

        ``key`` changes when the shape does; when it equals ``known`` the image is not read
        (it costs ~10 ms) and (key, None, None) comes back."""
        try:
            if sys.platform == "win32":
                return _windows_cursor(known)
            return _x11_cursor(self)
        except Exception:
            return None


#: the refresh rate assumed when the system does not say (and the most a GDI/X11 capture keeps up with)
DEFAULT_REFRESH_HZ = 60


def _refresh_hz(user32=None, gdi32=None) -> int:
    """The primary monitor's refresh rate (Windows: GetDeviceCaps VREFRESH); DEFAULT_REFRESH_HZ when
    unknown. ``user32``/``gdi32`` are for tests (fakes); otherwise loaded here, on Windows only."""
    if user32 is None and sys.platform != "win32":
        return DEFAULT_REFRESH_HZ
    try:
        if user32 is None:
            import ctypes
            from ctypes import wintypes
            user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
            user32.GetDC.argtypes, user32.GetDC.restype = [wintypes.HANDLE], wintypes.HANDLE
            user32.ReleaseDC.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            gdi32.GetDeviceCaps.argtypes = [wintypes.HANDLE, ctypes.c_int]
        dc = user32.GetDC(None)
        if not dc:
            return DEFAULT_REFRESH_HZ
        try:
            hz = int(gdi32.GetDeviceCaps(dc, 116))  # VREFRESH; 0 or 1: "the hardware's default"
        finally:
            user32.ReleaseDC(None, dc)
        return hz if 1 < hz <= 1000 else DEFAULT_REFRESH_HZ
    except Exception:
        return DEFAULT_REFRESH_HZ


def capture_hz(platform: str | None = None) -> int:
    """The most frames per second worth capturing on this device -- the main monitor's refresh rate, the
    same number a session's backend reports as ``refresh_hz`` -- without opening a capture: the device
    block's ``desktop_hz`` (agent.py), which the viewer shows as 主机上限 N fps. Windows: GetDeviceCaps;
    macOS: the main display's mode (vnc_mac); elsewhere DEFAULT_REFRESH_HZ (an X11/mss capture)."""
    platform = platform or sys.platform
    if platform == "win32":
        return _refresh_hz()
    if platform == "darwin":
        mac = _backend("vnc_mac")
        try:
            quartz = mac.Quartz()
            hz = quartz.mode(quartz.main_display())[2]
            return int(round(hz)) if 1 < hz <= 1000 else DEFAULT_REFRESH_HZ
        except Exception:
            return DEFAULT_REFRESH_HZ
    return DEFAULT_REFRESH_HZ


def _monitor_scale(left: int, top: int) -> float:
    """Windows: the monitor's DPI scale at that point (GetDpiForMonitor / 96); 1.0 elsewhere or unknown."""
    if sys.platform != "win32":
        return 1.0
    try:
        import ctypes
        from ctypes import wintypes
        dpi = _dpi_api()
        if dpi is None:
            return 1.0
        monitor_from_point, get_dpi = dpi
        monitor = monitor_from_point(wintypes.POINT(left, top), 2)  # MONITOR_DEFAULTTONEAREST
        x, y = wintypes.UINT(), wintypes.UINT()
        if get_dpi(monitor, 0, ctypes.byref(x), ctypes.byref(y)) != 0:  # MDT_EFFECTIVE_DPI
            return 1.0
        return round(x.value / 96, 3) or 1.0
    except Exception:
        return 1.0


_DPI_API: list = []


def _dpi_api():
    """(MonitorFromPoint, GetDpiForMonitor) with their prototypes set once (an HMONITOR is pointer-sized:
    ctypes' default int would refuse a handle above 2**31); None without shcore (before Windows 8.1)."""
    if not _DPI_API:
        try:
            import ctypes
            from ctypes import wintypes
            user32, shcore = ctypes.WinDLL("user32"), ctypes.WinDLL("shcore")
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            user32.MonitorFromPoint.restype = wintypes.HMONITOR
            shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                                ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
            shcore.GetDpiForMonitor.restype = ctypes.c_long  # HRESULT
            _DPI_API.append((user32.MonitorFromPoint, shcore.GetDpiForMonitor))
        except Exception:
            _DPI_API.append(None)
    return _DPI_API[0]


def describe_monitors(monitors: list[dict], scale=None) -> list[dict]:
    """mss monitors (``monitors[1:]``) as the screens message's entries: 0-based ``index`` in that order,
    ``name`` 显示器 N, ``primary`` the one at 0,0 (else the first)."""
    out = []
    origin = next((i for i, m in enumerate(monitors) if (m["left"], m["top"]) == (0, 0)), 0)
    for i, m in enumerate(monitors):
        out.append({"index": i, "name": f"显示器 {i + 1}", "width": int(m["width"]), "height": int(m["height"]),
                    "left": int(m["left"]), "top": int(m["top"]), "primary": i == origin,
                    "scale": scale(m["left"], m["top"]) if scale else 1.0})
    return out


def list_screens(platform: str | None = None) -> list[dict]:
    """This machine's monitors, in the OS's order, as the screens message lists them (ANX_EXT): macOS
    the active display list (``vnc_mac.list_displays``), elsewhere mss's ``monitors[1:]`` (EnumDisplayMonitors
    on Windows, XRandR on X11). A position in this list is the ``screen`` index a viewer chooses; every
    backend opens the same monitor for it (DXGI: the output showing that rectangle). Empty when unknown."""
    platform = platform or sys.platform
    if platform == "darwin":
        mac = _backend("vnc_mac")
        if mac is not None and hasattr(mac, "list_displays"):
            try:
                return mac.list_displays()
            except Exception as exc:
                log.debug("remote desktop: no display list (%s)", exc)
    try:
        import mss
        with mss.mss() as grabber:
            monitors = list(grabber.monitors[1:])
    except Exception as exc:
        log.debug("remote desktop: no monitor list (%s)", exc)
        return []
    return describe_monitors(monitors, _monitor_scale if platform == "win32" else None)


def open_screen(platform: str | None = None, index: int | None = None, *, passive: bool = False):
    """The capture backend for this platform (see :class:`Screen` for the interface).

    macOS: ``vnc_mac.MacScreen`` when that module is shipped (the permission check, points vs
    pixels). Windows: ``vnc_dxgi.DxgiScreen`` (Desktop Duplication) when shipped and turned on --
    ``ANX_DESKTOP_CAPTURE=dxgi``, or the module's own ``DEFAULT`` -- with the GDI :class:`Screen` as
    the fallback when it does not open. ``ANX_DESKTOP_CAPTURE=gdi`` pins the ``mss`` capture
    everywhere. Runs on the session's capture thread (mss keeps per-thread handles).

    ``index``: the monitor the viewer chose (a position in :func:`list_screens`); None: the main one,
    as before (and every backend is then built without arguments)."""
    platform = platform or sys.platform
    choice = os.environ.get("ANX_DESKTOP_CAPTURE", "").strip().lower()
    candidate = None
    if choice not in ("gdi", "mss"):
        if platform == "darwin":
            candidate = ("vnc_mac", "MacScreen", True)
        elif platform == "win32":
            candidate = ("vnc_dxgi", "DxgiScreen", choice == "dxgi")
    if candidate is not None:
        name, cls, wanted = candidate
        module = _backend(name)
        if module is not None and hasattr(module, cls) and (wanted or getattr(module, "DEFAULT", False)):
            try:
                options = {"wake": False, "manage_power": False} if passive and cls == "DxgiScreen" else {}
                if index is None:
                    return getattr(module, cls)(**options)
                if name == "vnc_mac":
                    return getattr(module, cls)(index=index)
                screens = list_screens(platform)
                if 0 <= index < len(screens):
                    chosen = screens[index]
                    return getattr(module, cls)(rect=(chosen["left"], chosen["top"], chosen["width"], chosen["height"]), **options)
                return getattr(module, cls)(**options)
            except _NoMonitor:
                raise  # DXGI already tried GDI: wait for the output instead of opening it twice
            except Exception as exc:  # no duplication here (RDP, a secure desktop), no permission...
                log.warning("remote desktop: %s.%s unavailable (%s); using the mss capture", name, cls, exc)
    return Screen() if index is None else Screen(index=index)


def _changed_hint(picture) -> tuple:
    """A backend's ``grab_raw`` result as (raw, size, changed): an older two-item one has changed=None."""
    if len(picture) == 2:
        return picture[0], picture[1], None
    return picture


def _changed_box(image, previous, hint=None):
    """The bounding box of what differs between two pictures of one size (None: nothing). ``hint`` -- the
    backend's own dirty rectangle (DXGI's dirty and move rects): ``()`` nothing changed (no compare at all),
    (l, t, r, b) only that part is compared, None the whole picture."""
    from PIL import ImageChops
    if hint == ():
        return None
    if hint:
        left, top, right, bottom = (max(0, hint[0]), max(0, hint[1]), min(image.width, hint[2]), min(image.height, hint[3]))
        if right <= left or bottom <= top:
            return None
        box = ImageChops.difference(image.crop((left, top, right, bottom)), previous.crop((left, top, right, bottom))).getbbox()
        return None if box is None else (box[0] + left, box[1] + top, box[2] + left, box[3] + top)
    return ImageChops.difference(image, previous).getbbox()


_windows_cursor_local = local()


def _windows_cursor_bindings():
    """Cache the configured Win32 wrappers and structure types on the calling capture thread."""
    bindings = getattr(_windows_cursor_local, "bindings", None)
    if bindings is not None:
        return bindings

    import ctypes
    from ctypes import wintypes

    user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    # 64-bit handles: every function needs its types declared
    H = wintypes.HANDLE
    user32.GetCursorInfo.argtypes = [ctypes.c_void_p]
    user32.GetIconInfo.argtypes = [H, ctypes.c_void_p]
    user32.GetDC.argtypes, user32.GetDC.restype = [H], H
    user32.ReleaseDC.argtypes = [H, H]
    user32.DrawIconEx.argtypes = [H, ctypes.c_int, ctypes.c_int, H, ctypes.c_int, ctypes.c_int, wintypes.UINT, H, wintypes.UINT]
    gdi32.GetObjectW.argtypes = [H, ctypes.c_int, ctypes.c_void_p]
    gdi32.DeleteObject.argtypes = [H]
    gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [H], H
    gdi32.CreateDIBSection.argtypes = [H, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, H, wintypes.DWORD]
    gdi32.CreateDIBSection.restype = H
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [H, H], H
    gdi32.DeleteDC.argtypes = [H]

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                    ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG), ("bmHeight", wintypes.LONG),
                    ("bmWidthBytes", wintypes.LONG), ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    bindings = user32, gdi32, CURSORINFO, ICONINFO, BITMAP, BITMAPINFOHEADER
    _windows_cursor_local.bindings = bindings
    return bindings


def _windows_cursor(known=None):
    import ctypes
    from PIL import Image

    user32, gdi32, CURSORINFO, ICONINFO, BITMAP, BITMAPINFOHEADER = _windows_cursor_bindings()
    info = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if not user32.GetCursorInfo(ctypes.byref(info)) or not info.flags & 1 or not info.hCursor:
        return None
    handle = info.hCursor
    key = int(handle)
    if key == known:
        return key, None, None
    icon = ICONINFO()
    if not user32.GetIconInfo(handle, ctypes.byref(icon)):
        return None
    try:
        bitmap = BITMAP()
        gdi32.GetObjectW(icon.hbmColor or icon.hbmMask, ctypes.sizeof(BITMAP), ctypes.byref(bitmap))
        width = bitmap.bmWidth
        height = bitmap.bmHeight if icon.hbmColor else bitmap.bmHeight // 2  # mask-only: AND + XOR halves
        width, height = max(1, min(width, 256)), max(1, min(height, 256))
        hot = (int(icon.xHotspot), int(icon.yHotspot))
    finally:
        for bm in (icon.hbmMask, icon.hbmColor):
            if bm:
                gdi32.DeleteObject(bm)

    # Draw the cursor on black and on white; the difference gives alpha, whatever its format.
    screen_dc = user32.GetDC(None)
    dc = gdi32.CreateCompatibleDC(screen_dc)
    header = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=width, biHeight=-height,
                              biPlanes=1, biBitCount=32, biCompression=0)
    bits = ctypes.c_void_p()
    dib = gdi32.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(dc, dib)
    size = width * height * 4
    try:
        planes = []
        for fill in (0x00, 0xFF):
            ctypes.memset(bits, fill, size)
            user32.DrawIconEx(dc, 0, 0, handle, width, height, 0, None, 0x0003)  # DI_NORMAL
            planes.append(ctypes.string_at(bits, size))
    finally:
        gdi32.SelectObject(dc, old)
        gdi32.DeleteObject(dib)
        gdi32.DeleteDC(dc)
        user32.ReleaseDC(None, screen_dc)
    on_black, on_white = planes
    rgba = bytearray(size)
    for i in range(0, size, 4):
        b0, g0, r0 = on_black[i], on_black[i + 1], on_black[i + 2]
        alpha = 255 - min(255, max(0, on_white[i + 1] - g0))
        rgba[i:i + 4] = bytes((r0, g0, b0, alpha))
    return key, hot, Image.frombytes("RGBA", (width, height), bytes(rgba))


def _x11_cursor(screen):
    from PIL import Image
    if not hasattr(screen, "_xdisplay"):
        from Xlib import display
        screen._xdisplay = display.Display()
        screen._xdisplay.xfixes_query_version()
    image = screen._xdisplay.xfixes_get_cursor_image(screen._xdisplay.screen().root)
    width, height = image.width, image.height
    data = bytearray()
    for argb in image.cursor_image[: width * height]:
        data += bytes(((argb >> 16) & 255, (argb >> 8) & 255, argb & 255, (argb >> 24) & 255))
    return image.cursor_serial, (image.xhot, image.yhot), Image.frombytes("RGBA", (width, height), bytes(data))


# --------------------------------------------------------------------------- input

# X11 keysyms -> Windows virtual keys (the ones that are not plain characters)
KEYSYM_VK = {
    0xFF08: 0x08, 0xFF09: 0x09, 0xFF0D: 0x0D, 0xFF1B: 0x1B, 0xFFFF: 0x2E, 0xFF63: 0x2D,
    0xFF50: 0x24, 0xFF57: 0x23, 0xFF55: 0x21, 0xFF56: 0x22,
    0xFF51: 0x25, 0xFF52: 0x26, 0xFF53: 0x27, 0xFF54: 0x28,
    0xFFE1: 0xA0, 0xFFE2: 0xA1, 0xFFE3: 0xA2, 0xFFE4: 0xA3, 0xFFE9: 0xA4, 0xFFEA: 0xA5,
    0xFFE7: 0x5B, 0xFFE8: 0x5C, 0xFFEB: 0x5B, 0xFFEC: 0x5C, 0xFF67: 0x5D,
    0xFFE5: 0x14, 0xFF7F: 0x90, 0xFF14: 0x91, 0xFF13: 0x13, 0xFF61: 0x2C,
    0xFF8D: 0x0D, 0xFFAA: 0x6A, 0xFFAB: 0x6B, 0xFFAD: 0x6D, 0xFFAE: 0x6E, 0xFFAF: 0x6F,
    **{0xFFBE + i: 0x70 + i for i in range(12)},  # F1..F12
    **{0xFFB0 + i: 0x60 + i for i in range(10)},  # keypad 0..9
}
EXTENDED_VK = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0xA3, 0xA5, 0x5B, 0x5C, 0x5D, 0x6F}


#: dwExtraInfo of the input Agent Nexus sends into Windows: not the person's own (notice_win.py). The device plugin's too.
INJECTED = 0x414E5849


class WindowsInput:
    def __init__(self, screen: Screen):
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.screen = screen
        self.buttons = 0
        self._mods: set[int] = set()
        ULONG_PTR = ctypes.c_size_t

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

        class UNION(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", UNION)]

        self.INPUT, self.MOUSEINPUT, self.KEYBDINPUT = INPUT, MOUSEINPUT, KEYBDINPUT
        self.vx = self.user32.GetSystemMetrics(76)
        self.vy = self.user32.GetSystemMetrics(77)
        self.vw = max(1, self.user32.GetSystemMetrics(78))
        self.vh = max(1, self.user32.GetSystemMetrics(79))

    def _send(self, *inputs):
        try:
            from . import winsession
            winsession.sync_input_desktop()
        except Exception:
            pass
        array = (self.INPUT * len(inputs))(*inputs)
        self.user32.SendInput(len(inputs), array, self.ctypes.sizeof(self.INPUT))

    def _mouse(self, flags, dx=0, dy=0, data=0):
        item = self.INPUT(type=0)
        item.u.mi = self.MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, INJECTED)
        return item

    def pointer(self, mask: int, x: int, y: int) -> None:
        sx = self.screen.left + x
        sy = self.screen.top + y
        ax = int((sx - self.vx) * 65535 / max(1, self.vw - 1))
        ay = int((sy - self.vy) * 65535 / max(1, self.vh - 1))
        events = [self._mouse(0x0001 | 0x8000 | 0x4000, ax, ay)]  # MOVE | ABSOLUTE | VIRTUALDESK
        for bit, down, up in ((1, 0x0002, 0x0004), (2, 0x0020, 0x0040), (4, 0x0008, 0x0010)):
            if (mask & bit) != (self.buttons & bit):
                events.append(self._mouse(down if mask & bit else up))
        if mask & 8 and not self.buttons & 8:
            events.append(self._mouse(0x0800, data=120))
        if mask & 16 and not self.buttons & 16:
            events.append(self._mouse(0x0800, data=-120))
        if mask & 32 and not self.buttons & 32:
            events.append(self._mouse(0x01000, data=-120))
        if mask & 64 and not self.buttons & 64:
            events.append(self._mouse(0x01000, data=120))
        self.buttons = mask
        self._send(*events)

    def key(self, down: bool, keysym: int) -> None:
        if keysym in (0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA):
            if down:
                self._mods.add(keysym)
            else:
                self._mods.discard(keysym)
        if down and keysym == 0xFFFF and (self._mods & {0xFFE3, 0xFFE4}) and (self._mods & {0xFFE9, 0xFFEA}):
            try:
                from . import winsession
                if winsession.send_sas():
                    return
            except Exception:
                pass
        flags = 0 if down else 0x0002
        vk = KEYSYM_VK.get(keysym)
        if vk is None and 0x20 <= keysym <= 0x7E:
            scan = self.user32.VkKeyScanW(keysym)
            if scan != -1 and (scan & 0xFF) != 0xFF:
                vk = scan & 0xFF
        if vk is not None:
            if vk in EXTENDED_VK:
                flags |= 0x0001
            item = self.INPUT(type=1)
            item.u.ki = self.KEYBDINPUT(vk, 0, flags, 0, INJECTED)
            self._send(item)
            return
        char = keysym - 0x01000000 if keysym >= 0x01000000 else keysym
        if 0 < char <= 0xFFFF:
            item = self.INPUT(type=1)
            item.u.ki = self.KEYBDINPUT(0, char, flags | 0x0004, 0, INJECTED)  # KEYEVENTF_UNICODE
            self._send(item)


class X11Input:
    def __init__(self, screen: Screen):
        from Xlib import X, display  # python-xlib
        from Xlib.ext import xtest

        self.X, self.xtest = X, xtest
        self.display = display.Display()
        self.screen = screen
        self.buttons = 0
        self._mods: set[int] = set()

    def pointer(self, mask: int, x: int, y: int) -> None:
        d, X = self.display, self.X
        self.xtest.fake_input(d, X.MotionNotify, x=self.screen.left + x, y=self.screen.top + y)
        for bit, button in ((1, 1), (2, 2), (4, 3), (8, 4), (16, 5), (32, 6), (64, 7)):
            if (mask & bit) != (self.buttons & bit):
                self.xtest.fake_input(d, X.ButtonPress if mask & bit else X.ButtonRelease, button)
        self.buttons = mask
        d.sync()

    def key(self, down: bool, keysym: int) -> None:
        code = self.display.keysym_to_keycode(keysym)
        if code:
            self.xtest.fake_input(self.display, self.X.KeyPress if down else self.X.KeyRelease, code)
            self.display.sync()


def make_input(screen: Screen, platform: str | None = None):
    """The input backend for this platform (``vnc_mac.MacInput`` on macOS, when shipped), or None:
    the session is view-only."""
    platform = platform or sys.platform
    try:
        if platform == "win32":
            return WindowsInput(screen)
        if platform == "darwin":
            mac = _backend("vnc_mac")
            if mac is None or not hasattr(mac, "MacInput"):
                raise RuntimeError("no macOS input backend in this build")
            return mac.MacInput(screen)
        return X11Input(screen)
    except Exception as exc:
        log.warning("remote desktop input unavailable (%s); view only", exc)
        return None


# --------------------------------------------------------------------------- RFB

def _compact_length(n: int) -> bytes:
    out = bytearray([n & 0x7F])
    if n > 0x7F:
        out[0] |= 0x80
        out.append((n >> 7) & 0x7F)
        if n > 0x3FFF:
            out[1] |= 0x80
            out.append((n >> 14) & 0xFF)
    return bytes(out)


def _cursor_mask(image) -> bytes:
    """Pack alpha >= 128 as MSB-first bits with zero padding at the end of each row."""
    alpha = image.getchannel("A").point(lambda a: 255 if a >= 128 else 0).convert("1")
    return alpha.tobytes("raw", "1")


def _framebuffer_update_body(rects: list[bytes]) -> bytes:
    header = struct.pack(">BxH", 0, len(rects))
    if len(rects) > 1 and all(type(rect) is bytes for rect in rects):
        # Join the header and rectangles together so a video+cursor update needs
        # no intermediate joined copy of the full AU. Fence is still appended later.
        return b"".join((header, *rects))
    return header + b"".join(rects)


class PixelFormat:
    def __init__(self, bpp=32, depth=24, big_endian=0, true_color=1, red_max=255, green_max=255, blue_max=255,
                 red_shift=16, green_shift=8, blue_shift=0):
        self.bpp, self.depth, self.big_endian, self.true_color = bpp, depth, big_endian, true_color
        self.red_max, self.green_max, self.blue_max = red_max, green_max, blue_max
        self.red_shift, self.green_shift, self.blue_shift = red_shift, green_shift, blue_shift

    def pack(self) -> bytes:
        return struct.pack(">BBBBHHHBBB3x", self.bpp, self.depth, self.big_endian, self.true_color,
                           self.red_max, self.green_max, self.blue_max, self.red_shift, self.green_shift, self.blue_shift)

    @classmethod
    def unpack(cls, data: bytes) -> "PixelFormat":
        return cls(*struct.unpack(">BBBBHHHBBB3x", data))

    def raw(self, image) -> bytes:
        """RGB image -> this pixel format (32 bpp true colour, 8 bits per channel)."""
        r, g, b = image.split()
        from PIL import Image
        alpha = Image.new("L", image.size, 0)
        order = sorted(((self.red_shift, r), (self.green_shift, g), (self.blue_shift, b), (24, alpha)), key=lambda x: x[0])
        planes = [plane for _, plane in order]
        if self.big_endian:
            planes.reverse()
        return Image.merge("RGBA", planes).tobytes()


class _NoH264(Exception):
    pass


class Flow:
    """Updates on their way to the viewer, acknowledged with RFB Fences.

    The tunnel agent takes what is written at loopback speed and queues it; with a link slower than
    the encoder (a relay, a weak uplink) seconds of frames piled up there, and the picture fell
    further and further behind -- it looked frozen. After every update the server sends a fence,
    which the viewer answers once it has processed everything before it. Only a few updates and
    about two bandwidth-delay products of bytes are in flight; the delivery rate measured from the
    answers drives the encoder's bit rate (:meth:`Session._control`)."""

    def __init__(self):
        self.enabled = False
        self.seq = 0
        self.inflight: deque = deque()  # (seq, size, sent at)
        self.bytes = 0
        self.event = asyncio.Event()
        self.rtts: deque = deque()  # (time, rtt)
        self.acked: deque = deque()  # (time, size)
        self.sent: deque = deque()  # (time, size) of the updates written (RATE_WINDOW)
        self.blocked = 0.0  # seconds spent waiting for answers since the last control step
        self.last_ack = time.monotonic()
        self.route_at = 0.0
        self.replayed = 0
        self.cadence = FenceCadence()
        self._wait_reason = None

    def new_path(self) -> None:
        """A resumed stream still owes all outstanding fences. Their round trips include
        replay and the old route, however, and must not tune the new link's video rate."""
        self.replayed = len(self.inflight)
        self.route_at = self.last_ack = time.monotonic()
        self.cadence.boundary()
        self.rtts.clear()
        self.acked.clear()
        self.sent.clear()
        self.blocked = 0.0
        self.event.set()
        if self._wait_reason is not None:
            self._wait_reason.row["flow_wait_path_swaps"] += 1

    def fence(self, size: int) -> bytes:
        self.seq = (self.seq + 1) % 0xFFFFFFFF
        now = time.monotonic()
        if not self.inflight:
            self.last_ack = now  # nothing was outstanding: no answer was late
        self.inflight.append((self.seq, size, now))
        self.bytes += size
        if size:
            self.sent.append((now, size))
        payload = b"%08x" % self.seq  # ASCII: noVNC echoes the payload as a string
        return struct.pack(">BxxxIB", 248, FENCE_REQUEST, len(payload)) + payload

    def ack(self, payload: bytes) -> None:
        try:
            seq = int(payload.decode("ascii"), 16)
        except ValueError:
            return
        if not any(entry[0] == seq for entry in self.inflight):
            return
        now = time.monotonic()
        reason = self._wait_reason
        if reason is not None:
            before_count, before_bytes = len(self.inflight), self.bytes
        while self.inflight:
            done, size, sent = self.inflight.popleft()
            self.bytes -= size
            if self.replayed:
                self.replayed -= 1
                if done == seq:
                    break
                continue
            if size:  # a heartbeat (a lone fence) carried no bytes: it is no delivery-rate sample
                self.acked.append((now, size))
            if done == seq:
                round_trip = now - sent
                self.rtts.append((now, round_trip))
                self.cadence.confirmed(now, round_trip, seq)
                break
        self.last_ack = now
        self._prune(now)
        if reason is not None:
            reason.ack(seq, before_count-len(self.inflight), before_bytes-self.bytes)
        self.event.set()

    def _prune(self, now: float | None = None) -> None:
        """Forget samples older than their windows -- also when no answer came in for a while (an idle
        screen sends nothing): the numbers then describe the link of seconds ago."""
        now = time.monotonic() if now is None else now
        while self.rtts and now - self.rtts[0][0] > RTT_WINDOW:
            self.rtts.popleft()
        while self.acked and now - self.acked[0][0] > RATE_WINDOW:
            self.acked.popleft()
        while self.sent and now - self.sent[0][0] > RATE_WINDOW:
            self.sent.popleft()

    def fresh(self, age: float = FRESH_SAMPLE) -> bool:
        """The newest round trip was measured within ``age`` seconds."""
        return bool(self.rtts) and time.monotonic() - self.rtts[-1][0] <= age

    def rtt_min(self) -> float:
        self._prune()
        return min((rtt for _, rtt in self.rtts), default=0.1)

    def rtt_recent(self) -> float:
        self._prune()
        recent = [rtt for _, rtt in list(self.rtts)[-4:]]
        return sum(recent) / len(recent) if recent else 0.1

    def rate(self) -> float | None:
        """Bytes per second the viewer took in over the last RATE_WINDOW (None: too few answers)."""
        self._prune()
        if len(self.acked) < 4:
            return None
        span = self.acked[-1][0] - self.acked[0][0]
        if span < 0.3:
            return None
        return sum(size for _, size in list(self.acked)[1:]) / span

    def sent_rate(self) -> float | None:
        """Bytes per second written over the last RATE_WINDOW (None: too few updates)."""
        self._prune()
        if len(self.sent) < 4:
            return None
        span = self.sent[-1][0] - self.sent[0][0]
        if span < 0.3:
            return None
        return sum(size for _, size in list(self.sent)[1:]) / span

    def count_limit(self) -> int:
        """Updates in flight at most: MAX_INFLIGHT, more on a long path that does not queue."""
        if not self.rtts or self.rtt_recent() - self.rtt_min() > 0.5:
            return MAX_INFLIGHT
        return min(INFLIGHT_LONG, max(MAX_INFLIGHT, int(self.rtt_min() * 1.5 * INFLIGHT_FPS)))

    def budget(self) -> int:
        rate = self.rate()
        severe_queue = bool(self.rtts) and self.rtt_recent() - self.rtt_min() > 0.5
        if rate is None:
            return MIN_WINDOW if severe_queue else INITIAL_WINDOW
        if severe_queue:
            return int(max(32 * 1024, rate * max(self.rtt_min(), 0.03)))
        return int(max(MIN_WINDOW, rate * max(self.rtt_min(), 0.03) * 2.5))

    async def wait(self, reason=None) -> None:
        """Until another update may go out; raises when the viewer stopped answering."""
        if not self.enabled:
            if reason is not None:
                reason.finish(self)
            return
        if reason is not None:
            self._wait_reason = reason
        try:
            while self.inflight:
                count_full = len(self.inflight) >= self.count_limit()
                # Keep the original short-circuit and separate pressure sample: the
                # delivered-rate window may expire between consecutive evaluations.
                gate_budget = None if count_full else self.budget()
                if not count_full and self.bytes < gate_budget:
                    break
                now = time.monotonic()
                if self.replayed and now - self.route_at > 2.5:
                    # Old-route fences lost across relay->direct migration must not wedge the new path.
                    while self.replayed and self.inflight:
                        _, old_size, _ = self.inflight.popleft()
                        self.bytes -= old_size
                        self.replayed -= 1
                    continue
                if now - self.last_ack > STALL_TIMEOUT:
                    raise ConnectionError("the viewer stopped answering")
                # only a full byte window says the link is the limit (a full frame count: just a long round trip)
                budget = self.budget()
                by_bytes = self.bytes >= budget
                if reason is not None:
                    reason.pressure(self, (1 if count_full else 0) |
                                    (2 if not count_full or by_bytes else 0),
                                    budget if gate_budget is None else gate_budget)
                if self.cadence.open_at is None:
                    self.cadence.open_at = now
                self.event.clear()
                timed_out = False
                try:
                    await asyncio.wait_for(self.event.wait(), 1.0)
                except asyncio.TimeoutError:
                    timed_out = True
                duration = time.monotonic() - max(now, self.route_at)
                if reason is not None:
                    reason.woke(timed_out, by_bytes, duration)
                self.cadence.pressure(by_bytes, duration)
                if by_bytes:
                    self.blocked += duration
        finally:
            if self.cadence.open_at is not None:
                self.cadence.close_wait(time.monotonic() - max(self.cadence.open_at, self.route_at))
            if reason is not None:
                reason.finish(self)
                self._wait_reason = None


class _Stuck(ConnectionError):
    """A capture / encode thread did not come back (WORK_TIMEOUT): the session ends."""


class _SessionDisconnected(ConnectionError):
    """The Windows session this capture runs in is disconnected (its Remote Desktop client closed): there is no
    picture until someone connects to it again, so the session ends and the viewer's reconnect is refused with
    ``session_disconnected`` (its guidance) until then."""


def _percentile(values, fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))] if ordered else 0.0


class SessionStats:
    """What a session did, for the log: the frame-interval distribution while the screen moves, the
    capture / encode costs, the link (fence round trips, bytes in flight, time the byte window was full),
    input injection, and how late the event loop ran. ``line()`` gives the numbers since the last line;
    ``summary()`` the whole session's."""

    def __init__(self, now: float | None = None):
        self.started = time.monotonic() if now is None else now
        self.frames = self.bytes = 0
        self.total_frames = self.total_bytes = self.total_hitches = 0
        self.worst_gap = 0.0
        self.last_frame = None
        self.cadence = SendCadence()
        self.reset(self.started)

    def reset(self, now: float) -> None:
        self.window_at = now
        self.frames = self.bytes = 0
        self.intervals: list[float] = []
        self.hitches = 0
        self.captures: list[float] = []
        self.encodes: list[float] = []
        self.inflight_max = (0, 0)
        self.blocked = 0.0
        self.inputs: list[float] = []
        self.input_queue_max = 0
        self.merged = self.dropped = 0
        self.loop_lag = 0.0

    def frame(self, size: int, interval: float, now: float | None = None) -> None:
        """A video frame went out (``interval``: the frame interval it was paced at)."""
        now = time.monotonic() if now is None else now
        self.frames += 1
        self.total_frames += 1
        self.bytes += size
        self.total_bytes += size
        if self.last_frame is not None:
            gap = now - self.last_frame
            if gap < MOTION_GAP:  # longer: the screen was still in between
                self.intervals.append(gap)
                self.worst_gap = max(self.worst_gap, gap)
                if gap > max(HITCH, 3 * interval):
                    self.hitches += 1
                    self.total_hitches += 1
        self.last_frame = now
        self.cadence.sent(now)

    def flow(self, flow: Flow) -> None:
        if flow.bytes > self.inflight_max[1] or len(flow.inflight) > self.inflight_max[0]:
            self.inflight_max = (max(len(flow.inflight), self.inflight_max[0]), max(flow.bytes, self.inflight_max[1]))

    def line(self, flow: Flow, bitrate: int, now: float | None = None) -> str:
        now = time.monotonic() if now is None else now
        span = max(1e-6, now - self.window_at)

        def ms(seconds: float) -> int:
            return round(seconds * 1000)

        moving = sum(self.intervals)
        parts = [
            f"{self.frames} frames in {span:.0f} s"
            + (f", {len(self.intervals) / moving:.1f} fps while moving" if moving > 0 else ""),
            (f"frame interval p50 {ms(_percentile(self.intervals, 0.5))} / p95 {ms(_percentile(self.intervals, 0.95))}"
             f" / max {ms(max(self.intervals, default=0.0))} ms, {self.hitches} hitches"),
            f"capture p95 {ms(_percentile(self.captures, 0.95))} / max {ms(max(self.captures, default=0.0))} ms",
            f"encode p95 {ms(_percentile(self.encodes, 0.95))} / max {ms(max(self.encodes, default=0.0))} ms",
            f"fence RTT min {ms(flow.rtt_min())} / recent {ms(flow.rtt_recent())} ms" if flow.enabled else "no fences",
            (f"in flight max {self.inflight_max[0]} updates / {self.inflight_max[1] // 1024} KB, "
             f"window full {self.blocked:.1f} s"),
            f"{self.bytes * 8 / span / 1e6:.1f} Mbps sent, encoder at {bitrate / 1e6:.1f} Mbps",
            (f"input {len(self.inputs)} (p95 {ms(_percentile(self.inputs, 0.95))} / max {ms(max(self.inputs, default=0.0))} ms,"
             f" queue max {self.input_queue_max}, merged {self.merged}, dropped {self.dropped})"),
            f"loop lag max {ms(self.loop_lag)} ms",
        ]
        self.reset(now)
        return "; ".join(parts)

    def summary(self, now: float | None = None) -> str:
        now = time.monotonic() if now is None else now
        span = now - self.started
        return (f"{int(span // 3600)}h{int(span % 3600 // 60):02d}m{int(span % 60):02d}s, {self.total_frames} frames, "
                f"{self.total_bytes / 1e6:.1f} MB, {self.total_hitches} hitches, longest gap while moving "
                f"{round(self.worst_gap * 1000)} ms")


@contextlib.contextmanager
def _timer_resolution(platform: str | None = None, winmm=None):
    """1 ms system timers for a session's lifetime on Windows (``timeBeginPeriod(1)``, undone with
    ``timeEndPeriod`` when it ends): the default 15.6 ms tick made every asyncio sleep and wait (the frame
    pacing, the idle poll, a wait after input) 15.6 ms long at least. It raises the whole system's timer
    rate -- and power use -- only while someone watches. ``winmm`` is for tests (a fake). Yields whether
    it took effect."""
    platform = platform or sys.platform
    took = False
    if platform == "win32":
        try:
            if winmm is None:
                import ctypes
                winmm = ctypes.WinDLL("winmm")
            took = winmm.timeBeginPeriod(1) == 0  # TIMERR_NOERROR
        except Exception:
            took = False
    try:
        yield took
    finally:
        if took:
            with contextlib.suppress(Exception):
                winmm.timeEndPeriod(1)


def _takes(factory, name: str) -> bool:
    """Whether ``factory`` (H264Encoder, or a test's stand-in) takes the keyword ``name``."""
    import inspect
    try:
        return name in inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return False


def _takes_fps(factory) -> bool:
    """Whether an encoder class takes the session's frame rate (``fps=``, for ``context.framerate`` and
    its rate-control buffer); an older one, or a test's fake, is opened without it."""
    import inspect
    try:
        params = inspect.signature(factory).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "fps" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def host_os(platform: str | None = None) -> str:
    """The hello's ``host_os``: windows, darwin or linux (the viewer's paste chord: Cmd+V on darwin)."""
    platform = platform or sys.platform
    return "windows" if platform == "win32" else "darwin" if platform == "darwin" else "linux"


class Session:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, name: str,
                 screen: int | None = None, lane: dict | None = None, *, passive: bool = False):
        self.reader, self.writer, self.name = reader, writer, name
        self.passive = bool(passive)
        #: the UDP media lane (lane.py, ``lane/1``): what the remote hub allows for this stream (the request's
        #: ``_lane``: the ticket's digest, the mode, the reflectors; None: no lane), the host end once the
        #: viewer core asked (``lane-hello``), and whether the video goes over it now
        self.lane_config = lane if isinstance(lane, dict) and lane.get("mode") in ("lan", "on") else None
        self.lane = None
        self.on_lane = False
        self.lane_gen = None
        #: the viewer hears this computer (sound.py): ends that; and what waits for the stream, 0.2 s at most
        self.unhear = None
        self.sounds: deque = deque(maxlen=10)
        self.sounding: asyncio.Task | None = None
        self.pads = gamepad.Pads(self._rumble)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.lane_fps: int | None = None
        # mss keeps per-thread handles: every capture call runs on this one thread (the capture thread:
        # it also sleeps to each capture's deadline and compares the picture, off the event loop).
        from concurrent.futures import ThreadPoolExecutor
        self.capture = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anx-vnc")
        self.screen = None
        self.input = None
        self.format = PixelFormat()
        self.encodings: list[int] = [RAW]
        self.quality = DEFAULT_QUALITY
        self.pending: asyncio.Event = asyncio.Event()
        self.full = True
        self.previous = None
        self.encoder: H264Encoder | None = None
        self.encoder_failed = False
        self.warm: asyncio.Future | None = None
        self.last_raw = None
        self.cursor_key = None
        self.announced = set()
        self.continuous = False
        #: the viewer's frame rate (ANX_FPS_BASE - n; 0: 自动) and whether it wants idle heartbeats
        self.fps = 0
        self.keepalive = False
        self.settle = 0
        self.encode_failures = 0
        self.flow = Flow()
        #: the framebuffer the viewer sees (the encoded size; the screen is scaled to it)
        self.fb = (0, 0)
        self.relayout = False
        self.target = START_BITRATE
        self.control_at = time.monotonic()
        self.raised_at = 0.0
        self.reopened_at = 0.0
        #: the last fast cut (:meth:`_fast_lower`) and the last in-place rate change of an encoder whose change
        #: costs a key frame (NVENC: IDR_RAISE_GAP / IDR_LOWER_GAP)
        self.lowered_at = 0.0
        self.retuned_at = 0.0
        #: the viewer's reports (``{"t":"fb"}``: decode backlog, receive rate; :class:`Feedback`): the last one
        #: looked at (its ``reports`` count), how many in a row said it lags, whether that backlog was cut for
        #: already, the frame rate a decoder-bound viewer is held to (None: not held) and since when it keeps up
        self.feedback = Feedback()
        self.feedback_seen = 0
        self.behind_reports = 0
        self.backlog_cut = False
        #: bit-rate cuts between control steps this session, by reason ("viewer", "link"): in the session's
        #: end line, and the first of each logged with what caused it (a smeared picture is then explained)
        self.fast_cuts: dict[str, int] = {}
        self.decoder_fps = None
        self.keeping_up_at = 0.0
        #: when the viewer's last ``{"t":"kf"}`` was taken (KF_GAP), and whether one is put off to its end
        self.kf_at = -1e9
        self.kf_deferred = False
        #: capture failing (_recapture): since when, and how many times in a row
        self.capture_failing_since = None
        self.recaptures = 0
        #: the viewer listed ANX_VIDEO (this release's 自动)
        self.video = False
        #: the chroma the viewer asked for (``{"t":"chroma"}``: "444" when its decoder takes High 4:4:4), and
        #: the one last told to it
        self.chroma = "420"
        self.chroma_told = None
        #: the better codecs the viewer wants (ANX_CODECS), and those this computer encodes (one that fails goes)
        self.wants: list[str] = []
        self.codecs = better_codecs(wait=False)
        #: the codec or the chroma changed
        self.reopen = False
        #: the JPEG path: the capture's dirty rectangle for the last grab (``dirty_box``; None: unknown)
        self.dirty_hint = None
        self.last_sent = 0.0
        #: the pacing slot of the last capture (a pipelined one counts as captured at its slot)
        self.last_capture = 0.0
        #: when the screen was last really looked at (a grab started; both paths): the input re-checks
        #: (:meth:`_recheck`) count from it, not from the slot
        self.looked_at = 0.0
        self.changed_at = 0.0
        #: 自动 above 60 fps (FAST_AFTER / FAST_DROP): the decision, and the clean / unclean steps in a row
        self.fast = False
        self.fast_steps = 0
        #: the next picture, captured on the capture thread while the current one is encoded and sent
        #: (the pipeline, :meth:`_schedule`): a future of :meth:`_capture_job`'s result
        self.ahead: asyncio.Future | None = None
        #: how long a capture takes (moving average): the next capture starts that much before it is due
        self.capture_cost = 0.02
        #: H.264 encodes run on their own thread, in order (never two at once on one encoder)
        self.encoding = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anx-vnc-enc")
        #: input wakes the idle look at the screen (:meth:`_idle_wait`): when it came, and the fast poll
        #: lasts until hot_until
        self.poke = asyncio.Event()
        self.input_at = 0.0
        self.hot_until = 0.0
        #: settle frames that produced output since the last change; the last heartbeat; keep-warm repeats
        self.settle_outputs = 0
        self.beat_at = 0.0
        self.repeat_at = 0.0
        self.repeat_ok = True
        self.last_size = (0, 0)
        self.rerate = False
        #: input waits here for its own thread (:meth:`_inject`): (kind, args) in order, pointer moves merged
        self.injecting = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anx-vnc-input")
        #: (kind, args, droppable: a pointer move -- merged -- or a key's autorepeat)
        self.inputs: deque = deque()
        self.input_mask = 0
        #: the person at this computer is using it (controlled.py): what the viewer sends is dropped meanwhile, and the
        #: buttons it held or pressed then count again only once they are let go
        self.yielding = False
        self.left_out = 0
        self.over = asyncio.Event()  # they ended the session
        self.keys_down: set[int] = set()  # as queued (an autorepeat is a down of a key already down)
        #: as injected: released when the session ends (a press whose release never came)
        self.held_keys: set[int] = set()
        self.held_mask = 0
        self.held_at = (0, 0)
        self.input_ready = asyncio.Event()
        self.input_slow_at = 0.0
        #: a capture / encode did not come back (WORK_TIMEOUT): the session ends without waiting for it
        self.stuck = False
        self.stats = SessionStats()
        if not self.passive and os.environ.get("ANX_DESKTOP_INPUT_TIMING", "").strip() == "1":
            from .vnc_input_timing import InputTiming
            self._input_timing = InputTiming()
        # Private diagnostics are process opt-in, and never start a session of their own.
        frame_trace_enabled = os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING", "").strip() == "1"
        if frame_trace_enabled:
            from .vnc_frame_wire_timing import FrameWireTiming
            self._frame_wire_timing = FrameWireTiming()
        if frame_trace_enabled or os.environ.get("ANX_DESKTOP_MEDIA_GAPS", "").strip() == "1":
            from .vnc_product_media_trace import ProductMediaTrace
            self._product_media_trace = self._media_trace = ProductMediaTrace()
        #: the monitor the viewer chose (the hello's ``screen``, ``{"t":"screen"}``; a position in
        #: list_screens), None: the main one; a switch asked for, applied before the next capture (_pace)
        self.screen_index = screen
        self.switch_to: int | None = None
        self._switching_screen = False
        #: the extension (ANX_EXT): negotiated; its tasks (hello, watches, clipboard writes); the clipboard
        #: (desktop_clipboard.ClipBridge, also for a legacy ClientCutText); the screens message last sent
        self.ext = False
        self.ext_tasks: set[asyncio.Task] = set()
        self.clip = None
        self.vdisplay = None
        self.screens_sent = None

    def _resumed(self) -> None:
        """The stream moved to another transport (resume.py): a key frame next, so the picture is current
        at once on the new path whatever the replay carried."""
        self.flow.new_path()
        self.stats.cadence.boundary()
        product_trace = getattr(self, "_product_media_trace", None)
        if product_trace is not None:
            product_trace.leave_inline()
        if not self.on_lane:
            self.feedback.at = -math.inf
            self.feedback_seen = self.feedback.reports
        self.full = True
        self.pending.set()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        hooks = getattr(self.reader, "resume_hooks", None)  # a resumable stream (remote_hub, resume/1)
        if isinstance(hooks, list):
            hooks.append(self._resumed)
        self.loop = loop
        self.screen = await loop.run_in_executor(self.capture, self._open_screen)
        if not self.passive:
            self.input = make_input(self.screen)
        self.fb = encoded_size(self.screen.width, self.screen.height, self._profile())
        # the size laid out: a backend that changes its own width/height (DXGI <-> GDI, a mode change) or
        # a re-opened capture of another size is laid out again by the next _pace()
        self._known_screen = (self.screen.width, self.screen.height)
        if h264_available()[0]:
            # Opening a hardware encoder takes a few hundred ms: meanwhile the handshake runs. Sized and rated
            # for 自动 (WARM_QUALITY), what a viewer of this release asks for; another size gets a new one.
            warm = encoded_size(self.screen.width, self.screen.height, WARM_QUALITY)
            self.warm = loop.run_in_executor(None, self._new_encoder, *warm, start_bitrate(WARM_QUALITY, warm))
            self.warm.add_done_callback(lambda f: f.cancelled() or f.exception())
        timers = _timer_resolution()
        timers.__enter__()  # 1 ms timers on Windows while the session lasts (asyncio sleeps, the pacing)
        ended = "the viewer left"
        try:
            await self._handshake()
            sender = asyncio.create_task(self._updates())
            sender.add_done_callback(self._sender_done)
            reader = asyncio.create_task(self._messages())
            over = asyncio.create_task(self.over.wait())
            helpers = [over, asyncio.create_task(self._watch())]
            if not self.passive:
                helpers.append(asyncio.create_task(self._inject()))
            try:
                # Either side ending ends the session: a stopped sender must not leave the
                # viewer on a frozen picture of a session that still looks connected.
                done, _ = await asyncio.wait({sender, reader, over}, return_when=asyncio.FIRST_COMPLETED)
                if over in done:
                    ended = "ended at this computer"
                    if self.ext:
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self._ext_send({"t": "ended"}), 2)
                if sender in done and not sender.cancelled() and sender.exception() is not None:
                    ended = str(sender.exception()) or type(sender.exception()).__name__
                if reader in done:
                    reader.result()  # the viewer left (IncompleteReadError etc.)
            finally:
                ext_tasks = list(self.ext_tasks)
                for task in (sender, reader, *helpers, *ext_tasks):
                    task.cancel()
                for task in (sender, reader, *helpers, *ext_tasks):
                    with contextlib.suppress(BaseException):
                        await task
        finally:
            timers.__exit__(None, None, None)
            input_timing = getattr(self, "_input_timing", None)
            if input_timing is not None:
                with contextlib.suppress(Exception):
                    log.info("remote desktop input timing: %s", json.dumps(input_timing.summary(), separators=(",", ":")))
            frame_wire = getattr(self, "_frame_wire_timing", None)
            if frame_wire is not None:
                with contextlib.suppress(Exception):
                    log.info("remote desktop frame wire timing: %s", json.dumps(frame_wire.summary(), separators=(",", ":")))
            product_trace = getattr(self, "_product_media_trace", None)
            if product_trace is not None:
                with contextlib.suppress(Exception):  # diagnostics do not own shutdown or writes
                    report = product_trace.summary()
                    if report is not None:
                        log.info("remote desktop media gap summary: %s", json.dumps(report, separators=(",", ":")))
            if self.lane is not None:
                with contextlib.suppress(Exception):
                    if self.lane.link is not None:
                        log.info("remote desktop UDP lane: %s", self.lane.link.summary())
                    self.lane.close()
            self._hear(False)
            self.pads.close()
            if self.clip is not None:  # the paste folder goes with the session
                self.clip.close()
            nested.viewers.discard(self._ext_send)
            if self.vdisplay is not None:
                self.vdisplay.close_all()
            if self._has_cadence():
                self._log_cadence(time.monotonic())
            if self.stats.total_frames:
                cuts = ", ".join(f"{k} {n}" for k, n in sorted(getattr(self, "fast_cuts", {}).items())) or "none"
                log.info("remote desktop session ended (%s): %s; last %s; fast cuts: %s", ended, self.stats.summary(),
                         self.stats.line(self.flow, self._bitrate()), cuts)
            self._release_held()
            self.injecting.shutdown(wait=False)
            if self.ahead is not None:
                self.ahead.cancel()
            if self.warm is not None:
                self.warm.add_done_callback(lambda f: f.cancelled() or f.exception() or f.result().close())
            if self.encoder is not None:  # after an encode still running on its thread, never during it
                with contextlib.suppress(Exception):
                    self.encoding.submit(self.encoder.close)
            self.encoding.shutdown(wait=False)
            with contextlib.suppress(Exception):
                closing = loop.run_in_executor(self.capture, self.screen.close)
                if self.stuck:  # behind a capture that does not come back: closed whenever it does
                    closing.add_done_callback(lambda f: f.cancelled() or f.exception())
                else:
                    await closing
            self.capture.shutdown(wait=False)

    def _open_screen(self):
        """The capture of the monitor the viewer chose (on the capture thread)."""
        # Windows can briefly enumerate nothing as the monitor wakes. Retry only a missing
        # output at connect. Do not retry permission failures or advertise a 0x0 framebuffer.
        delays = iter((0.1, 0.2, 0.4, 0.6, 0.8) if self.screen is None and sys.platform == "win32" else ())
        while True:
            try:
                if getattr(self, "passive", False):
                    return open_screen(index=self.screen_index, passive=True)
                return open_screen() if self.screen_index is None else open_screen(index=self.screen_index)
            except _NoMonitor:
                delay = next(delays, None)
                if delay is None:
                    raise
                time.sleep(delay)

    @staticmethod
    def _sender_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            exc = task.exception()
            if not isinstance(exc, (ConnectionError, asyncio.IncompleteReadError)):
                log.error("remote desktop: frame sender stopped", exc_info=exc)

    async def _handshake(self) -> None:
        w, r = self.writer, self.reader
        w.write(b"RFB 003.008\n")
        await w.drain()
        version = await r.readexactly(12)
        if not version.startswith(b"RFB 003."):
            raise ValueError("not an RFB client")
        minor = int(version[8:11] or b"8")
        if minor >= 7:
            w.write(b"\x01\x01")  # one security type: None
            await w.drain()
            await r.readexactly(1)
        else:
            w.write(struct.pack(">I", 1))
        if minor >= 8:
            w.write(struct.pack(">I", 0))  # SecurityResult OK
        await w.drain()
        await r.readexactly(1)  # ClientInit (shared flag)
        name = self.name.encode("utf-8")[:255]
        w.write(struct.pack(">HH", *self.fb) + self.format.pack() + struct.pack(">I", len(name)) + name)
        await w.drain()

    def _cap(self) -> int:
        """The quality's bit-rate ceiling, scaled with a frame rate the viewer chose (×fps/60, at most ×2:
        about the same bits per frame); 自动 keeps the quality's own."""
        cap = LEGACY_AUTO_BITRATE if self._legacy_auto() else H264_BITRATE.get(self.quality, 8_000_000)
        if self.quality >= 8 and self._codec() != "h264":
            cap = int(cap * BETTER_BITS)
        return int(cap * min(2.0, self.fps / 60)) if self.fps else cap

    def _codec(self) -> str:
        """What to encode: the first the viewer wants that is here; 4:4:4 is H.264's alone (no decoder for the
        others' in hardware)."""
        return next((codec for codec in self.wants if codec in self.codecs and self.chroma == "420"), "h264")

    def _legacy_auto(self) -> bool:
        """自动 (8) asked by a viewer without ANX_VIDEO (older: no feedback, no render-queue pruning)."""
        return self.quality == 8 and not self.video

    def _profile(self) -> int:
        """The quality whose size and start rate apply: an older viewer's 自动 those of the lower qualities."""
        return 7 if self._legacy_auto() else self.quality

    def _start_target(self) -> int:
        """The bit rate to start the current quality at (:func:`start_bitrate`, for the size it is sent at)."""
        screen = self.screen
        size = encoded_size(screen.width, screen.height, self._profile()) if screen is not None else self.fb
        return min(self._cap(), start_bitrate(self._profile(), size))

    def _bitrate(self) -> int:
        """The bit rate to encode at: the quality's ceiling, held down to what the link carries
        when the viewer answers fences (without them there is nothing to measure)."""
        cap = self._cap()
        return int(min(self.target, cap)) if self.flow.enabled or self.on_lane else cap

    def _screen_point(self, x: int, y: int) -> tuple[int, int]:
        """Viewer (framebuffer) coordinates -> screen pixels."""
        fw, fh = self.fb
        if (fw, fh) == (self.screen.width, self.screen.height) or not fw or not fh:
            return x, y
        return (min(self.screen.width - 1, round(x * self.screen.width / fw)),
                min(self.screen.height - 1, round(y * self.screen.height / fh)))

    async def _messages(self) -> None:
        r = self.reader
        while True:
            kind = (await r.readexactly(1))[0]
            if kind == 0:  # SetPixelFormat
                data = await r.readexactly(19)
                self.format = PixelFormat.unpack(data[3:19])
            elif kind == 2:  # SetEncodings
                head = await r.readexactly(3)
                count = struct.unpack(">H", head[1:3])[0]
                values = struct.unpack(f">{count}i", await r.readexactly(4 * count))
                self.encodings = list(values)
                codec, self.wants = self._codec(), [ANX_CODECS[v] for v in values if v in ANX_CODECS]
                if self._codec() != codec:
                    self._reopen()
                rates = [ANX_FPS_BASE - v for v in values if ANX_FPS_BASE - ANX_FPS_MAX <= v <= ANX_FPS_BASE]
                fps = rates[0] if rates else 0
                if fps != self.fps:  # a new frame rate: its pacing and bit-rate ceiling from the next frame
                    self.fps = fps
                    self._announce_fps()
                    self.target = min(max(self.target, self._start_target()), self._cap())
                    self.rerate = True  # applied before the next capture, never during an encode
                levels = [v for v in values if QUALITY_BASE <= v <= QUALITY_BASE + 9]
                profile, legacy = self._profile(), self._legacy_auto()
                self.video = ANX_VIDEO in values
                if levels and levels[0] - QUALITY_BASE != self.quality:
                    self.quality = levels[0] - QUALITY_BASE
                if (self._profile(), self._legacy_auto()) != (profile, legacy):
                    self.target = min(max(self.target, self._start_target()), self._cap())
                    self.relayout = True
                    self.pending.set()
                self.flow.enabled = FENCE in values
                self.keepalive = ANX_KEEPALIVE in values
                if not self.ext and (ANX_EXT in values or ANX_EXT_ALT in values):
                    self.ext = True
                    if not self.passive:
                        self._clipboard()
                    self._spawn(self._ext_start())
                if CONTINUOUS_UPDATES in values and "continuous" not in self.announced:
                    self.announced.add("continuous")
                    self.writer.write(b"\x96")  # EndOfContinuousUpdates: "this server can push"
                    await self.writer.drain()
            elif kind == 3:  # FramebufferUpdateRequest
                incremental, *_ = struct.unpack(">BHHHH", await r.readexactly(9))
                if not incremental:
                    self.full = True  # also how a viewer whose decoder failed asks for a key frame
                self.pending.set()
            elif kind == 4:  # KeyEvent
                timing = getattr(self, "_input_timing", None)
                header = timing.now() if timing is not None else None
                down, _, keysym = struct.unpack(">BHI", await r.readexactly(7))
                if self.input is not None:
                    wire = None
                    if timing is not None and getattr(r, "_wire_ranges", None) is not None:
                        from .host_wire_timing import receipt
                        wire = receipt(r, 8, timing.zero)
                    self._queue_input("key", bool(down), keysym, _header=header, _wire=wire)
            elif kind == 5:  # PointerEvent
                timing = getattr(self, "_input_timing", None)
                header = timing.now() if timing is not None else None
                mask, x, y = struct.unpack(">BHH", await r.readexactly(5))
                if self.input is not None:
                    wire = None
                    if timing is not None and getattr(r, "_wire_ranges", None) is not None:
                        from .host_wire_timing import receipt
                        wire = receipt(r, 6, timing.zero)
                    self._queue_input("pointer", mask, *self._screen_point(x, y), _header=header, _wire=wire)
            elif kind == 150:  # EnableContinuousUpdates
                enable, *_ = struct.unpack(">BHHHH", await r.readexactly(9))
                self.continuous = bool(enable)
                self.full = self.full or self.continuous
                self.pending.set()
            elif kind == 248:  # ClientFence: the answer to one of ours
                head = await r.readexactly(8)
                length = head[7]
                self.flow.ack(await r.readexactly(length))
            elif kind == 6:  # ClientCutText
                head = await r.readexactly(7)
                length = struct.unpack(">I", head[3:7])[0]
                if length > 1 << 20:
                    raise ValueError("clipboard too large")
                text = await r.readexactly(length)
                if not self.ext and not self.passive:  # a plain RFB viewer: Latin-1 text for the host clipboard (with the
                    # extension the viewer's clip messages carry the clipboard, and this is ignored)
                    self._spawn(self._clipboard().set_text(text.decode("latin-1")))
            elif kind == EXT_TYPE:
                head = await r.readexactly(7)
                length = struct.unpack(">I", head[3:7])[0]
                if not self.ext:
                    raise ValueError("an extension message from a viewer that did not offer ANX_EXT")
                if length > EXT_MAX:
                    raise ValueError("extension message too large")
                self._ext_message(await r.readexactly(length))
            else:
                raise ValueError(f"unknown RFB message {kind}")

    # ------------------------------------------------------------ the extension (ANX_EXT)

    def _spawn(self, coroutine) -> asyncio.Task:
        """A task of the session's extension: cancelled when the session ends; its failure is logged
        (a link that went away is not: the reader ends the session)."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self.ext_tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self.ext_tasks.discard(t)
            if not t.cancelled() and t.exception() is not None \
                    and not isinstance(t.exception(), (ConnectionError, asyncio.IncompleteReadError)):
                log.warning("remote desktop: extension task failed (%s)", t.exception())
        task.add_done_callback(done)
        return task

    def _clipboard(self):
        if self.passive:
            raise RuntimeError("clipboard unavailable in a passive desktop")
        if self.clip is None:
            from .desktop_clipboard import ClipBridge
            self.clip = ClipBridge()
        return self.clip

    async def _ext_send(self, message: dict) -> bool:
        """One extension message to the viewer (one write: never inside a framebuffer update)."""
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > EXT_MAX:
            log.info("remote desktop: %s message of %d bytes not sent (over %d)", message.get("t"), len(data), EXT_MAX)
            return False
        self.writer.write(struct.pack(">B3xI", EXT_TYPE, len(data)) + data)
        await self._drain()
        return True

    def _ext_message(self, body: bytes) -> None:
        """A viewer's extension message (read on the RFB reader: everything slow goes to a task)."""
        try:
            message = json.loads(body.decode("utf-8"))
        except ValueError:
            log.info("remote desktop: an extension message that is not JSON (ignored)")
            return
        if not isinstance(message, dict):
            return
        kind = message.get("t")
        if kind == "screen":
            index = message.get("index")
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < 64:
                self._request_screen(index)
        elif kind == "screen-add" and not self.passive:
            self._spawn(self._add_virtual_screen(message))
        elif kind == "clip" and not self.passive:
            self._spawn(self._clip_apply(message))
        elif kind == "nested-take" and not self.passive:
            nested.taken(message.get("id"))
        elif kind == "volume" and not self.passive:
            self._spawn(self._volume(message.get("level"), message.get("muted")))
        elif kind == "sound" and not self.passive:
            self._hear(message.get("on") is True)
        elif kind == "pad" and not self.passive:
            if not self.yielding or message.get("s") is None:
                self.pads.set(message.get("i"), message.get("s"))
        elif kind == "fb":
            # the viewer's report: acted on before the next frame (_pace -> _control), not here
            self.feedback.update(message)
            if "viewerFence" in message:
                self.flow.cadence.viewer_probe(message["viewerFence"])
            if "viewerFenceClock" in message:
                self.flow.cadence.clock_edges(message["viewerFenceClock"])
            if "viewerFenceRows" in message:
                self.flow.cadence.viewer_rows(message["viewerFenceRows"])
            if "commitGaps" in message:
                self.stats.cadence.commit_report(message["commitGaps"])
            if "cadence" in message:
                self.stats.cadence.viewer_report(message["cadence"], time.monotonic())
        elif kind == "kf":
            self._key_frame_asked()
        elif kind == "stats":
            self._stats_message(message)
        elif kind == "ping" and isinstance(message.get("id"), int):
            self._spawn(self._ext_send({"t": "pong", "id": message["id"]}))
        elif isinstance(kind, str) and kind.startswith("lane-"):
            if self.lane_config is not None:  # offered in the hello only then; otherwise ignored
                self._spawn(self._lane_message(message))
        elif kind == "chroma":
            mode = "444" if message.get("mode") == "444" else "420"
            if mode != self.chroma:
                self.chroma = mode
                self._reopen()

    def _reopen(self) -> None:
        """A new encoder (and key frame) before the next capture: _apply_rate."""
        self.reopen = self.rerate = True
        self.pending.set()

    async def _volume(self, level, muted) -> None:
        """This computer's volume, after the change the viewer asked for, if any."""
        from . import volume
        now = await asyncio.to_thread(volume.volume, level, muted)
        await self._ext_send({"t": "volume", **(now or {"level": None})})

    def _hear(self, on: bool) -> None:
        """``{"t":"sound","on"}``: what this computer plays goes to the viewer from now on, or no more."""
        if self.unhear is not None:
            self.unhear()
        self.unhear = sound.sound.listen(self._sound) if on else None

    def _sound(self, number: int, packet: bytes) -> None:
        if self.lane is not None and self.lane.sound(number, packet):
            return
        self.sounds.append((number, packet))
        if self.sounding is None or self.sounding.done():
            self.sounding = self._spawn(self._send_sounds())

    async def _send_sounds(self) -> None:
        while self.sounds:
            await self._ext_send(sound.message(*self.sounds.popleft()))

    def _rumble(self, index: int, strong: int, weak: int) -> None:
        """A game has pad ``index`` shake (on a thread of gamepad.py)."""
        with contextlib.suppress(RuntimeError):  # the loop is gone
            self.loop.call_soon_threadsafe(lambda: self._spawn(self._ext_send({"t": "rumble", "i": index, "s": [strong, weak]})))

    def _key_frame_asked(self) -> None:
        """``{"t":"kf"}``: a key frame now, at most one per KF_GAP. One asked for within the gap is put off to
        its end, not dropped: the viewer skips every delta until a key frame comes, so a dropped request (the
        viewer asks again only every KF_GAP_MS too, and network jitter puts two requests closer than that)
        left its picture standing still until something else forced a key frame."""
        now = time.monotonic()
        wait = KF_GAP - (now - self.kf_at)
        if wait <= 0:
            self.kf_deferred = False
            self.kf_at = now
            self.full = True
            self.pending.set()
            return
        if self.kf_deferred:
            return
        self.kf_deferred = True
        try:
            asyncio.get_running_loop().call_later(wait, self._key_frame_due, True)
        except RuntimeError:
            pass  # no loop (a test): _pace takes it when it is due

    def _key_frame_due(self, timer: bool = False) -> None:
        """A put-off ``{"t":"kf"}`` (_key_frame_asked) whose KF_GAP is over: the key frame now. ``timer``: called
        by the timer set for the gap's end -- no second look at KF_GAP then: asyncio runs a timer up to one
        clock tick early (15.6 ms on Windows), and the check would drop the key frame for good."""
        if not self.kf_deferred:
            return  # taken meanwhile
        if not timer and time.monotonic() - self.kf_at < KF_GAP:
            return
        self.kf_deferred = False
        self.kf_at = time.monotonic()
        self.full = True
        self.pending.set()

    def _stats_message(self, message: dict) -> None:
        """``{"t":"stats","decode_q","render_lag","decoded","dropped"}``: the viewer's decoder backlog. Into
        the Feedback as an fb report would be (q, drop), and a viewer behind (more than STATS_QUEUE pictures
        queued, or drawing STATS_LAG late) is held to STATS_FPS with the bit rate held (no raise for a control
        step); one keeping up again is let go by _control as a decoder-bound one is (DECODER_FPS_RECOVER)."""
        def number(key):
            value = message.get(key, 0)
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and 0 <= value < 1e9 else 0.0
        queue, lag = number("decode_q"), number("render_lag") / 1000
        self.feedback.update({"q": queue, "drop": number("dropped"), "rx": self.feedback.values.get("rx", 0)})
        if queue > STATS_QUEUE or lag > STATS_LAG:
            now = time.monotonic()
            self.decoder_fps = min(self.decoder_fps or STATS_FPS, STATS_FPS)
            self.keeping_up_at = now
            self.raised_at = now

    # ------------------------------------------------------------ the UDP media lane (lane.py)

    async def _lane_message(self, message: dict) -> None:
        if self.lane is None:
            from . import lane as lane_mod
            self.lane = lane_mod.HostLane(self.lane_config, self._lane_post, on_change=self._lane_changed,
                                          on_key=self._lane_key, rate=max(MIN_BITRATE, self._bitrate() / 0.9))
        await self.lane.on_message(message)

    def _lane_post(self, message: dict) -> None:
        self._spawn(self._ext_send(message))

    def _lane_key(self) -> None:
        """The lane asks for a key frame (a PLI, a flushed pacer, the safety IDR)."""
        self.full = True
        self.pending.set()

    def _lane_changed(self) -> None:
        """The lane became usable or stopped being so: the frame loop comes round to switch the video
        (:meth:`_lane_switch`), with a key frame on the new path."""
        self.pending.set()
        self.poke.set()

    def _lane_switch(self) -> None:
        """Before a frame: the video onto the lane (usable, H.264) or back into the RFB stream -- only when the
        lane does not get through, never for being slower: both go through the same hole, and a video that
        went to and fro between them was worse than either. The marker goes into the RFB stream right here,
        in order with the frames (rfb_splice.py), and the next frame is a key frame on its new path."""
        lane = self.lane
        want = lane is not None and lane.usable and self._want_h264() and self.ext
        if want == self.on_lane and (not want or self.lane_gen == lane.gen):
            return
        self.on_lane = want
        self.stats.cadence.boundary()
        self.lane_gen = lane.gen if want else None
        marker = {"t": "lane-video", "on": want, "gen": lane.gen if lane is not None else 0}
        if want:
            marker["frame"] = lane.sender.frame
        data = json.dumps(marker, separators=(",", ":")).encode("utf-8")
        self.writer.write(struct.pack(">B3xI", EXT_TYPE, len(data)) + data)
        log.info("remote desktop: video %s", "over the UDP lane" if want else "back in the stream")
        self.full = True
        self.lane_fps = None

    def _lane_control(self, now: float) -> None:
        """While the video is on the lane, its rate controller sets the bit rate and frame rate."""
        sender = self.lane.sender if self.lane is not None else None
        if sender is None:
            return
        self.target = max(MIN_BITRATE, min(self._cap(), sender.media_rate()))
        self.lane_fps = sender.fps
        self._retune(now)

    def _request_screen(self, index: int) -> None:
        """Switch the capture to monitor ``index`` before the next capture (:meth:`_pace`)."""
        self.switch_to = index
        self.relayout = True  # the frame loops come round to _pace even on a still screen
        self.pending.set()
        self.poke.set()

    async def _ext_start(self) -> None:
        """Right after the viewer offered ANX_EXT: hello, the screens, then the watches."""
        clip = None if self.passive else self._clipboard()
        if clip is not None:
            try:
                await clip.start()
            except Exception as exc:
                log.warning("remote desktop: no clipboard (%s)", exc)
        ours = () if self.passive else ("volume", "sound") if sound.available() else ("volume",)
        hello = {"t": "hello", "v": EXT_VERSION, "host_os": host_os(),
                 "features": ["screens", *(clip.features if clip is not None else ()), *ours],
                 "virtual_screen": not self.passive, "pads": "no" if self.passive else gamepad.offered(),
                 "video": list(VIDEO_FEATURES) + (["lane"] if self.lane_config is not None else [])}
        if clip is not None and clip.dir_ok:
            hello["clip_dir"] = str(clip.clip_dir.path)
        await self._ext_send(hello)
        await self._send_screens()
        self._spawn(self._screens_watch())
        self._spawn(self._offer_codecs())
        if clip is not None and clip.backend is not None:
            self._spawn(self._clip_watch())
        if not self.passive:
            nested.join(self._ext_send)
        if self.yielding:
            await self._ext_send({"t": "yield", "on": True})

    async def _offer_codecs(self) -> None:
        """What this computer encodes better than H.264: known since the program's start, as a rule (vnc_h264.warm)."""
        if not self.codecs:
            self.codecs = await asyncio.to_thread(better_codecs)
            if self._codec() != "h264":
                self._reopen()
        if self.codecs:
            await self._ext_send({"t": "codecs", "encodes": list(self.codecs)})

    def _current_screen(self, screens: list[dict]) -> int:
        """The index of the monitor captured now: the one at the capture's origin, else the one asked
        for, else the primary."""
        screen = self.screen
        if screen is not None:
            at = (getattr(screen, "left", None), getattr(screen, "top", None))
            for item in screens:
                if (item["left"], item["top"]) == at:
                    return item["index"]
        if self.screen_index is not None and 0 <= self.screen_index < len(screens):
            return self.screen_index
        return next((item["index"] for item in screens if item.get("primary")), 0)

    async def _send_screens(self, screens: list[dict] | None = None) -> None:
        if screens is None:
            screens = await asyncio.to_thread(list_screens)
        current = self._current_screen(screens)
        self.screens_sent = (screens, current)
        await self._ext_send({"t": "screens", "screens": screens, "current": current})

    async def _screens_watch(self) -> None:
        """A monitor plugged in or out, a new arrangement: the screens message again. The monitor
        captured gone: back to the primary."""
        while True:
            await asyncio.sleep(SCREENS_POLL)
            screens = await asyncio.to_thread(list_screens)
            if not screens or self.switch_to is not None or getattr(self, "_switching_screen", False):
                continue
            # the monitor captured is known by its origin, not its position in the list: one unplugged
            # before it shifts the indices, one unplugged in its place leaves the index in range
            at = (getattr(self.screen, "left", None), getattr(self.screen, "top", None))
            if None not in at and getattr(self.screen, "width", 0):  # (a capture not open yet has no rectangle)
                match = next((s["index"] for s in screens if (s["left"], s["top"]) == at), None)
                if match is None:
                    self._request_screen(next((s["index"] for s in screens if s.get("primary")), 0))
                    continue
                if self.screen_index is not None:
                    self.screen_index = match  # a recapture (by index) reopens this same monitor
            elif self.screen_index is not None and self.screen_index >= len(screens):
                self._request_screen(next((s["index"] for s in screens if s.get("primary")), 0))
                continue
            if (screens, self._current_screen(screens)) != self.screens_sent:
                await self._send_screens(screens)

    async def _switch_screen(self) -> None:
        """Capture monitor ``switch_to`` from now on (in :meth:`_pace`, between two captures): a new
        capture of it opened (the old one closed only when it opened), input mapped onto it, the
        framebuffer laid out again (DesktopSize when its size differs) and a new screens message."""
        self._switching_screen = True
        try:
            index, self.switch_to = self.switch_to, None
            screens = await asyncio.to_thread(list_screens)
            if screens and not 0 <= index < len(screens):
                await self._send_screens(screens)  # no such monitor (any more): the viewer sees what is current
                return
            if screens and self._current_screen(screens) == index:
                self.screen_index = index  # captured already
                await self._send_screens(screens)
                return
            if self.ahead is not None:
                self.ahead.cancel()
                self.ahead = None
            # Release the native GPU DXGI/NVENC session before switching outputs so opening the
            # target monitor never contends with the previous monitor's DXGI duplication handle.
            await self._stop_gpu_h264(force=True)
            loop = asyncio.get_running_loop()

            def swap():
                old = self.screen
                new = open_screen(index=index)
                with contextlib.suppress(Exception):
                    old.close()
                return new
            try:
                self.screen = await self._bounded(loop.run_in_executor(self.capture, swap), "screen switch")
            except _Stuck:
                raise
            except Exception as exc:
                log.warning("remote desktop: monitor %d does not open (%s); staying on this one", index, exc)
                await self._send_screens(screens or None)
                return
            self.screen_index = index
            if self.input is not None and hasattr(self.input, "screen"):
                self.input.screen = self.screen  # input maps onto the new monitor (its origin, its scale)
            log.info("remote desktop: now capturing monitor %d (%dx%d at %d,%d)", index, self.screen.width,
                     self.screen.height, self.screen.left, self.screen.top)
            self.full = True
            self.previous = None
            self.last_raw = None
            self.cursor_key = None
            self.changed_at = time.monotonic()
            await self._layout()  # DesktopSize first (a new size), then the screens message
            if self.switch_to is None:
                await self._send_screens(screens or None)
        finally:
            self._switching_screen = False

    async def _add_virtual_screen(self, message: dict) -> None:
        from .virtual_display import VirtualDisplayError, VirtualDisplayManager
        if self.vdisplay is None:
            self.vdisplay = VirtualDisplayManager()
        before = await asyncio.to_thread(list_screens)
        before_origins = {(s["left"], s["top"]) for s in before}
        width = message.get("width") or 1920
        height = message.get("height") or 1080
        try:
            await asyncio.to_thread(self.vdisplay.create, width, height)
        except VirtualDisplayError as exc:
            await self._ext_send({"t": "screen-add-result", "ok": False, "error": str(exc)})
            return
        except Exception as exc:
            await self._ext_send({"t": "screen-add-result", "ok": False, "error": f"创建虚拟屏失败：{exc}"})
            return
        new_index = None
        screens = before
        for _ in range(15):
            await asyncio.sleep(0.2)
            screens = await asyncio.to_thread(list_screens)
            added = [s for s in screens if (s["left"], s["top"]) not in before_origins]
            if added:
                new_index = added[-1]["index"]
                break
            if len(screens) > len(before):
                new_index = screens[-1]["index"]
                break
        if new_index is not None:
            self._request_screen(new_index)
        await self._send_screens(screens or None)
        await self._ext_send({"t": "screen-add-result", "ok": True, "index": new_index})

    async def _clip_watch(self) -> None:
        """A copy made on the host (not this session's own paste): to the viewer."""
        while True:
            await asyncio.sleep(self.clip.interval)
            message = await self.clip.poll()
            if message is not None:
                await self._ext_send(message)

    async def _clip_apply(self, message: dict) -> None:
        await self._ext_send(await self._clipboard().apply(message))

    def _queue_input(self, kind: str, *args, _header=None, _wire=None) -> None:
        """An input event for the input thread (:meth:`_inject`), in order. A pointer move behind another
        one with the same buttons takes its place (only the newest position matters); a click, a release
        and keys always keep theirs. Full (INPUT_QUEUE_MAX, injection blocked): a move or an autorepeat
        makes room, a release is never dropped."""
        if kind == "pointer":
            self.left_out = args[0] if self.yielding else self.left_out & args[0]
            args = (args[0] & ~self.left_out, *args[1:])
        if self.yielding:
            return
        trace = getattr(self, "_media_trace", None)
        if trace is not None and trace is not getattr(self, "_product_media_trace", None):
            self._trace_input_id = trace.next_id()
            trace.stamp("input_received", self._trace_input_id)
        timing = getattr(self, "_input_timing", None)
        row = timing.begin(_header, _wire) if timing is not None else None
        queue = self.inputs
        release = False
        if kind == "pointer":
            # a move: the buttons as they were (a press or a release changes them, and keeps its own position)
            droppable = args[0] == self.input_mask
            release = bool(self.input_mask & ~args[0])
            self.input_mask = args[0]
        else:
            down, keysym = args
            droppable = down and keysym in self.keys_down  # autorepeat: the key is down already
            release = not down
            (self.keys_down.add if down else self.keys_down.discard)(keysym)
        entry = (kind, args, droppable)
        if kind == "pointer" and droppable and queue and queue[-1][0] == "pointer" and queue[-1][2]:
            if timing is not None:
                timing.remove(queue[-1], "merged")
            queue[-1] = entry
            self.stats.merged += 1
        elif len(queue) >= INPUT_QUEUE_MAX:
            room = None if droppable else next((i for i, entry in enumerate(queue) if entry[2]), None)
            if room is not None:
                if timing is not None:
                    timing.remove(queue[room], "evicted")
                del queue[room]  # the oldest move / autorepeat waiting: the press or release keeps its place
            elif not release or len(queue) >= INPUT_QUEUE_HARD:
                self.stats.dropped += 1
                if "input_full" not in self.announced:
                    self.announced.add("input_full")
                    log.warning("remote desktop: %d input events wait for injection (it is stuck?); dropping "
                                "moves, autorepeats and presses (never a release)", len(queue))
                if timing is not None:
                    timing.mark(row, "dropped")
                return
            if room is not None:
                self.stats.dropped += 1
            queue.append(entry)
        else:
            queue.append(entry)
        if timing is not None:
            timing.admit(entry, row)
        self.stats.input_queue_max = max(self.stats.input_queue_max, len(queue))
        self.input_ready.set()

    def _held(self, kind: str, args) -> None:
        """What is down on that machine once this event is injected (released when the session ends)."""
        if kind == "key":
            (self.held_keys.add if args[0] else self.held_keys.discard)(args[1])
        else:
            self.held_mask, self.held_at = args[0], (args[1], args[2])

    def give_way(self, on: bool) -> None:
        """The person at this computer started (``on``) or stopped using it: they go first (controlled.py)."""
        self.yielding = on
        if on:
            self.left_out |= self.input_mask
            self.inputs.clear()
            self.keys_down.clear()
            self.input_mask = 0
            self._release_held()
            self.pads.rest()
        if self.ext:
            self._spawn(self._ext_send({"t": "yield", "on": on}))

    def end(self) -> None:
        """The person at this computer ended the session: the viewer is told, and does not come back by itself."""
        self.over.set()

    def _release_held(self) -> None:
        """The session ends, or gives way, with keys or buttons down (their release was still waiting, or never came):
        release them on the input thread, after whatever it is injecting."""
        keys, mask, at, target = sorted(self.held_keys), self.held_mask, self.held_at, self.input
        if target is None or not (keys or mask):
            return

        def release():
            for keysym in keys:
                with contextlib.suppress(Exception):
                    target.key(False, keysym)
            if mask:
                with contextlib.suppress(Exception):
                    target.pointer(0, *at)
        log.info("remote desktop: releasing %d key(s)%s still down", len(keys),
                 " and the mouse buttons" if mask else "")
        self.held_keys, self.held_mask = set(), 0
        with contextlib.suppress(RuntimeError):
            self.injecting.submit(release)

    async def _inject(self) -> None:
        """Inject the queued input on the input thread, one event at a time (SendInput can block: a slow
        low-level hook, a secure desktop) -- the messages behind it, the fence answers, are read meanwhile."""
        loop = asyncio.get_running_loop()
        while True:
            await self.input_ready.wait()
            self.input_ready.clear()
            while self.inputs:
                entry = self.inputs.popleft()
                kind, args, _droppable = entry
                timing = getattr(self, "_input_timing", None)
                row = timing.remove(entry, "dequeued") if timing is not None else None
                self._held(kind, args)
                target = self.input.key if kind == "key" else self.input.pointer
                started = time.monotonic()
                try:
                    if row is None:
                        await loop.run_in_executor(self.injecting, target, *args)
                    else:
                        timing.mark(row, "submit")
                        await loop.run_in_executor(self.injecting, timing.invoke, row, target, *args)
                except Exception as exc:
                    if "input_error" not in self.announced:
                        self.announced.add("input_error")
                        log.warning("remote desktop: input injection failed (%s)", exc)
                if row is not None:
                    timing.mark(row, "loop_resume")
                took = time.monotonic() - started
                self.stats.inputs.append(took)
                if took > INPUT_SLOW and time.monotonic() - self.input_slow_at > 10.0:
                    self.input_slow_at = time.monotonic()
                    log.warning("remote desktop: injecting one input event took %.0f ms (%d waiting)",
                                took * 1000, len(self.inputs))
                self._touched()

    def _has_cadence(self) -> bool:
        return bool(self.stats.total_frames or self.stats.cadence.viewer_at is not None
                    or self.flow.cadence.ack_count or self.flow.cadence.open_at is not None)

    def _log_cadence(self, now: float) -> None:
        report = self.stats.cadence.report(now)
        flow = self.flow
        oldest = flow.inflight[0][2] if flow.inflight and not flow.replayed else None
        report["fence"] = flow.cadence.report(now, oldest) if flow.enabled else None
        log.info(CADENCE_MESSAGE, json.dumps(report, separators=(",", ":")))

    async def _watch(self) -> None:
        """Every 0.1 s: how late the event loop ran (a GC pause, a blocking call), the bytes in flight; the
        per-session numbers in the log every STATS_INTERVAL seconds with frames in them."""
        tick = 0.1
        last = time.monotonic()
        while True:
            await asyncio.sleep(tick)
            now = time.monotonic()
            self.stats.loop_lag = max(self.stats.loop_lag, now - last - tick)
            timing = getattr(self, "_input_timing", None)
            if timing is not None:
                timing.tick(now - last - tick)
            last = now
            self.stats.flow(self.flow)
            if now - self.stats.window_at >= STATS_INTERVAL:
                if self._has_cadence():
                    self._log_cadence(now)
                if self.stats.frames:
                    log.info("remote desktop stats: %s", self.stats.line(self.flow, self._bitrate(), now))
                else:
                    self.stats.reset(now)

    async def _bounded(self, awaitable, what: str):
        """A capture / encode / pointer-shape query, which must come back within WORK_TIMEOUT."""
        try:
            return await asyncio.wait_for(awaitable, WORK_TIMEOUT)
        except TimeoutError:
            log.warning("remote desktop: the %s did not come back in %.0f s (its thread is stuck); ending the "
                        "session so the viewer reconnects", what, WORK_TIMEOUT)
            self.stuck = True
            raise _Stuck(f"the {what} is stuck") from None

    async def _drain(self) -> None:
        """Wait for the link to take what was written -- at most STALL_TIMEOUT."""
        try:
            await asyncio.wait_for(self.writer.drain(), STALL_TIMEOUT)
        except TimeoutError:
            raise ConnectionError(f"the link took nothing for {STALL_TIMEOUT:.0f} s") from None

    def _touched(self) -> None:
        """An input event went in: wake the idle look at the screen (the app repaints in a few ms -- the
        first move after a pause no longer waits for the next poll), and poll fast for a while."""
        now = time.monotonic()
        self.input_at = now
        self.hot_until = now + HOT_SECONDS
        self.poke.set()

    def _want_h264(self) -> bool:
        return H264 in self.encodings and not self.encoder_failed and h264_available()[0]

    def _refresh_hz(self) -> int:
        """The most frames per second worth capturing: the monitor's refresh rate (the backend's)."""
        hz = getattr(self.screen, "refresh_hz", None) or DEFAULT_REFRESH_HZ
        return max(1, min(ANX_FPS_MAX, int(hz)))

    def _clean(self) -> bool:
        """The link carries the quality's full ceiling, measured just now (自动 may go above 60 fps)."""
        return self.flow.enabled and self.flow.fresh() and self.target >= self._cap() and self.flow.blocked < 0.05

    def _interval(self) -> float:
        """The frame interval: the viewer's frame rate, else (自动) fewer, better frames on a thin link --
        up to 60 fps, up to the monitor's rate (90 Hz and more) on a clean link; never faster than the
        monitor refreshes."""
        hz = self._refresh_hz()
        if self.fps:
            return 1 / min(self.fps, hz)
        if not self._want_h264():
            return max(FRAME_INTERVAL, 1 / hz)
        return 1 / self._auto_fps()

    def _auto_fps(self) -> int:
        """自动 on H.264: 60/30/15 by the encoder's bit rate; the monitor's rate (90 Hz and more) once the link
        has stayed clean (``fast``, decided in :meth:`_control` with hysteresis); never above the monitor."""
        hz = self._refresh_hz()
        bitrate = self.encoder.bitrate if self.encoder is not None else self._bitrate()
        held = self.decoder_fps or ANX_FPS_MAX  # a decoder-bound viewer (_read_feedback)
        if self.on_lane and self.lane_fps:
            held = min(held, self.lane_fps)  # the lane's rate controller (60 / 30 / 15)
        if bitrate < 3_000_000:
            return min(hz, held, 30 if bitrate >= 1_200_000 else 15)
        if hz >= 90 and self.fast:
            return min(hz, held)
        return min(hz, held, round(1 / FRAME_INTERVAL))

    def _encoder_fps(self) -> int:
        """The frame rate the encoder is told (``context.framerate``, its rate-control buffer): the one the
        frames are paced at (:meth:`_interval`)."""
        return min(self.fps, self._refresh_hz()) if self.fps else self._auto_fps()

    def _follow_fast(self) -> None:
        """Once per control step: 自动 above 60 fps after FAST_AFTER clean steps, back after FAST_DROP not."""
        clean = self._clean()
        if clean == self.fast:
            self.fast_steps = 0
            return
        self.fast_steps += 1
        if self.fast_steps >= (FAST_AFTER if clean else FAST_DROP):  # steps of CONTROL_PERIOD
            self.fast, self.fast_steps = clean, 0

    def _announce_fps(self) -> None:
        hz = self._refresh_hz()
        if self.fps > hz:
            log.info("remote desktop: %d fps asked; the monitor refreshes at %d Hz, so at most %d", self.fps, hz, hz)
        else:
            log.info("remote desktop: %s fps (the monitor: %d Hz)", self.fps or "自动", hz)

    def _wanted(self, encoder) -> bool:
        """Whether ``encoder`` has the codec and the chroma the viewer asked for."""
        return (getattr(encoder, "codec", "h264"), getattr(encoder, "chroma", "420")) == (self._codec(), self.chroma)

    def _without(self, codec: str) -> None:
        """A better codec whose encoder failed is not tried again in this session."""
        self.codecs = tuple(one for one in self.codecs if one != codec)

    def _new_encoder(self, width: int, height: int, bitrate: int):
        """The encoder of the viewer's codec; of the next one when that does not open after all. An H264Encoder is
        told the frame rate when it takes one, at 4:4:4 when the viewer asked for it and the encoder takes it (on a
        worker thread: opening one takes time)."""
        while (codec := self._codec()) != "h264":
            try:
                return BETTER[codec](width, height, bitrate, fps=self._encoder_fps())
            except Exception as exc:
                log.warning("remote desktop: no %s after all (%s)", codec, exc)
                self._without(codec)
        if _takes_fps(H264Encoder):
            if self.chroma == "444" and _takes(H264Encoder, "chroma"):
                return H264Encoder(width, height, bitrate, fps=self._encoder_fps(), chroma="444")
            return H264Encoder(width, height, bitrate, fps=self._encoder_fps())
        return H264Encoder(width, height, bitrate)

    async def _send(self, rects: list[bytes], *, _trace_au: int = 0) -> None:
        """One FramebufferUpdate (and the fence that tracks it)."""
        trace = getattr(self, "_media_trace", None) if _trace_au else None
        if trace is not None:
            trace.stamp("message_assembly_begin", _trace_au)
        body = _framebuffer_update_body(rects)
        if trace is not None:
            trace.stamp("message_body_ready", _trace_au)
        if self.flow.enabled:
            body += self.flow.fence(len(body))
            self.stats.flow(self.flow)
        if trace is not None:
            fence = self.flow.seq if self.flow.enabled else -1
            trace.stamp("writer_enter", _trace_au, fence, len(body))
        frame_wire = getattr(self, "_frame_wire_timing", None) if _trace_au else None
        if frame_wire is not None:
            row, before = frame_wire.before(self.writer,len(body))
        self.writer.write(body)
        if frame_wire is not None:
            frame_wire.written(row,before)
        if trace is not None:
            trace.stamp("writer_return", _trace_au, fence)
        await self._drain()
        if frame_wire is not None:
            frame_wire.confirm(row,before)
            self._trace_wire_row = row
        if trace is not None:
            trace.stamp("drain_return", _trace_au, fence)
        self.last_sent = time.monotonic()

    async def _pace(self) -> None:
        """Before a capture: a request is due, the viewer has room, and the frame interval passed."""
        await self.pending.wait()
        trace = getattr(self, "_media_trace", None)
        if trace is not None:
            pace = trace.next_id()
            self._trace_pace_id = pace
            trace.stamp("flow_wait_begin", pace)
        reason = None
        if trace is not None and getattr(self, "_frame_wire_timing", None) is not None:
            from .vnc_frame_wire_timing import FlowWaitReason
            reason = FlowWaitReason()
            await self.flow.wait(reason)
        else:
            await self.flow.wait()
        if trace is not None:
            trace.stamp("flow_wait_end", pace)
        if getattr(self, "kf_deferred", False):
            self._key_frame_due()  # (its timer does it too; this is for a frame that comes first)
        self._control()
        if self.rerate:
            self.rerate = False
            self._apply_rate()
        # The interval counts from the last capture: a capture (~25 ms with GDI) and the encode are part
        # of it, not added to it.
        interval = self._interval()
        wait = interval - (time.monotonic() - self.last_capture)
        if getattr(self, "_frame_wire_timing", None) is not None:
            from .vnc_frame_wire_timing import pace_state
            state = pace_state(self,interval,wait)
            if reason is not None:
                state.update(reason.row)
            self._trace_frame_pace_state = (pace,state)
        # Again until it has passed: before Python 3.13 asyncio's clock moves in 15.6 ms steps on Windows, and a timer due
        # within one step runs with whatever wakes the loop -- each mouse message of a drag: 150 pictures a second at a
        # limit of 60, the extra ones settle frames of a picture already sent.
        while wait > 0:
            await asyncio.sleep(wait)
            wait = interval - (time.monotonic() - self.last_capture)
        # the lane's pre-encode skip: no capture while its pacer still holds more than a frame interval
        # (the pacer flushes what is older than lane.PACER_AGE, so this never waits long)
        for _ in range(20):
            if not (self.on_lane and self.lane is not None and self.lane.backlogged(self._interval())):
                break
            await asyncio.sleep(min(0.01, self._interval() / 2))
        if self.switch_to is not None:
            await self._switch_screen()
        if self.relayout or (self.screen.width, self.screen.height) != self._screen_size:
            await self._layout()

    @property
    def _screen_size(self) -> tuple[int, int]:
        return getattr(self, "_known_screen", (self.screen.width, self.screen.height))

    async def _layout(self) -> None:
        """The quality (above or below "best") or the screen changed: maybe a new framebuffer size."""
        self.relayout = False
        self.stats.cadence.boundary()
        self._known_screen = (self.screen.width, self.screen.height)
        size = encoded_size(self.screen.width, self.screen.height, self._profile())
        if size == self.fb or DESKTOP_SIZE not in self.encodings:
            # the same size (or a viewer that cannot resize: scaled into the old one): the picture again,
            # at the new quality's rate -- on a still screen nothing else would show the change
            self.full = True
            self.previous = None
            self._apply_rate()
            return
        self.fb = size
        self.cursor_key = None  # the pointer's shape is scaled with the picture
        self.full = True
        self.previous = None
        if self.encoder is not None:
            self.encoder.close()
            self.encoder = None
        await self._send([struct.pack(">HHHHi", 0, 0, *size, DESKTOP_SIZE)])

    def _apply_rate(self) -> None:
        """The encoder at the rate _bitrate() says now (a fixed-rate encoder is reopened on the next frame),
        and in the codec and chroma the viewer asked for (a new encoder for that)."""
        encoder = self.encoder
        if self.reopen:
            self.reopen = False
            if encoder is not None and not self._wanted(encoder):
                self.encoding.submit(encoder.close)
                self.encoder = None
                self.full = True
                return
        if encoder is None or abs(self._bitrate() - encoder.bitrate) < encoder.bitrate * 0.15:
            return
        trace = getattr(self, "_product_media_trace", None)
        pace = getattr(self, "_trace_pace_id", 0) if trace is not None else 0
        rate = self._bitrate()
        if trace is not None:
            trace.stamp("rate_explicit_begin", pace, value=rate)
        accepted = encoder.set_bitrate(rate)
        if trace is not None:
            trace.stamp("rate_explicit_end", pace, value=int(accepted))
        if not accepted:
            if trace is not None:
                trace.stamp("rate_close_begin", pace)
            encoder.close()
            if trace is not None:
                trace.stamp("rate_close_end", pace)
            self.encoder = None
            self.reopened_at = time.monotonic()

    def _control(self) -> None:
        """Before every frame: follow the link and the viewer.

        Between steps (every frame): a viewer whose reports say it does not keep up (``Feedback.behind`` on
        BEHIND_REPORTS new reports in a row: pictures piling up in its decoder or render queue, slow
        decoding) -- the bit rate comes down at once, once per backlog, and the frame rate after it when the
        backlog stays (:meth:`_read_feedback`); round trips growing (frames queueing on the way) -- down at
        once too (:meth:`_fast_lower`).

        Every CONTROL_PERIOD: congested (the byte window full, or round trips growing) -- down (:meth:`_cut`);
        clear (and the viewer keeping up) -- up by RAMP_PER_SECOND a second, compounded per step, to the
        quality's ceiling. The encoder follows (:meth:`_retune`). With the video on the UDP lane its rate
        controller decides instead (:meth:`_lane_control`)."""
        if self.on_lane:
            self._lane_control(time.monotonic())
            return
        if not self.flow.enabled:
            return
        now = time.monotonic()
        self._read_feedback(now)
        fast_reason = None
        if now - self.lowered_at >= FAST_LOWER_GAP:
            fast_reason = self._lagging(now)
            if fast_reason:
                self._fast_lower(now, fast_reason)
        span = now - self.control_at
        if span < CONTROL_PERIOD:
            return
        self.stats.blocked += self.flow.blocked
        blocked, self.flow.blocked = self.flow.blocked / span, 0.0
        self.control_at = now
        cap = self._cap()
        queued = self.flow.rtt_recent() - self.flow.rtt_min()
        target = self.target
        fresh_rtt = self.flow.fresh()
        congested = blocked > 0.3 or (fresh_rtt and queued > max(0.1, self.flow.rtt_min()))
        behind = self.feedback.fresh(now) and self.feedback.behind(self._interval())
        if congested and self._delivered() is not None:
            # The fast link cut above has already used this RTT and the same byte-window debt.
            if fast_reason != "link":
                target = min(target, self._cut(min(target, cap), blocked > 0.3))
        elif fresh_rtt and not behind and blocked < 0.05 \
                and queued < max(0.04, self.flow.rtt_min() * 0.5) and now - self.raised_at >= CONTROL_PERIOD:
            # (not before the first answer, nor on stale ones: an idle screen sent nothing to measure, and the
            # link of a minute ago says nothing about now) -- RAMP_PER_SECOND a second, at most a second's worth
            # (an older viewer's 自动: the old, slower climb -- it cannot say when its decoder falls behind)
            ramp = LEGACY_RAMP_PER_SECOND if self._legacy_auto() else RAMP_PER_SECOND
            target *= ramp ** min(1.0, now - self.raised_at)
            self.raised_at = now
        self.target = max(MIN_BITRATE, min(cap, target))
        if self.decoder_fps is not None and not self.behind_reports and now - self.keeping_up_at >= DECODER_FPS_RECOVER:
            # kept up for a while at the lower frame rate: try a step higher (held again if it lags again)
            self.keeping_up_at = now
            self.decoder_fps = round(self.decoder_fps / DECODER_FPS_STEP)
            if self.decoder_fps >= self._refresh_hz():
                self.decoder_fps = None
        self._follow_fast()
        self._retune(now)

    def _read_feedback(self, now: float) -> None:
        """A new report from the viewer (each looked at once): count the ones in a row that say it lags; one
        that says it keeps up re-arms the backlog cut. A backlog that stays DECODER_BOUND_REPORTS reports after
        its cut while the link is calm is a decoder that cannot keep up with the frames, whatever their bits:
        自动 then sends fewer of them (``decoder_fps``)."""
        feedback = self.feedback
        if feedback.reports == self.feedback_seen:
            return
        self.feedback_seen = feedback.reports
        if not feedback.behind(self._interval()):
            if self.behind_reports or self.backlog_cut:
                self.keeping_up_at = now
            self.behind_reports, self.backlog_cut = 0, False
            return
        self.behind_reports += 1
        if not self.backlog_cut or self.fps or self.behind_reports < BEHIND_REPORTS + DECODER_BOUND_REPORTS:
            return
        floor = self.flow.rtt_min()
        if self.flow.rtt_recent() - floor > max(QUEUE_DELAY, 2 * floor):
            return  # the link queues too: the bit-rate cuts deal with that
        current = self._auto_fps()
        lower = max(DECODER_FPS_MIN, int(current * DECODER_FPS_STEP))
        if lower < current:
            self.decoder_fps = lower
            log.info("remote desktop: the viewer's decoder does not keep up; %d fps", lower)
        self.behind_reports = BEHIND_REPORTS  # the next step only after DECODER_BOUND_REPORTS more
        self.keeping_up_at = now

    def _delivered(self) -> float | None:
        """Bits a second that reached the viewer: its own report when fresh and the picture was moving in it
        (DELIVERY_FPS pictures a second: a still screen's heartbeats say nothing about the link), else the
        fence answers' rate (None: too few)."""
        feedback = self.feedback
        if feedback.fresh() and feedback.rx > 0 and feedback.fps >= DELIVERY_FPS:
            return feedback.rx * 8
        rate = self.flow.rate()
        return None if rate is None else rate * 8

    def _lagging(self, now: float) -> str | None:
        """Why the rate must come down now: "viewer" -- its fresh reports say it does not keep up
        (BEHIND_REPORTS in a row, a backlog not cut for yet); "link" -- frames queue on the way (round trips
        well above the minimum, measured just now); None -- neither."""
        if self.feedback.fresh(now) and self.behind_reports >= BEHIND_REPORTS and not self.backlog_cut:
            return "viewer"
        if not self.flow.fresh(0.5) or now - self.lowered_at < CONTROL_PERIOD:
            return None  # (a queue on the way drains over a few round trips: one cut a step for it)
        floor = self.flow.rtt_min()
        return "link" if self.flow.rtt_recent() - floor > max(QUEUE_DELAY, 2 * floor) else None

    def _cut(self, current: float, link_limited: bool) -> float:
        """The rate after a cut for the link: 85 % of what got through when that measures the link (the
        sender was held up, sent near ``current`` -- LINK_LIMITED -- or the link carried clearly less than was
        sent), else 85 % of ``current`` (the content needed less: what got through says nothing of the link);
        70 % of it when nothing got measured."""
        delivered = self._delivered()
        severe_queue = (bool(self.flow.rtts) and self.flow.rtt_recent() - self.flow.rtt_min() > 0.5
                        and self.flow.rtt_min() >= 0.15)
        if not delivered:
            return current * (0.5 if severe_queue else 0.7)
        sent = self.flow.sent_rate()
        sent = None if sent is None else sent * 8
        if severe_queue or link_limited or delivered >= current * LINK_LIMITED or (
                sent is not None and (sent >= current * LINK_LIMITED or delivered < sent * 0.8)):
            return min(current, delivered) * 0.85
        return current * 0.85

    def _fast_lower(self, now: float, reason: str = "link") -> None:
        """Down at once, between control steps. The viewer lags ("viewer"): to 85 % of what it took in (the
        current rate's when less), once for this backlog; frames queue on the way ("link"): :meth:`_cut`."""
        self.lowered_at = now
        current = min(self.target, self._cap())
        if reason == "viewer":
            self.backlog_cut = True
            delivered = self._delivered()
            target = min(current, delivered) * 0.85 if delivered else current * 0.7
            # never below the quality's start rate for a lagging viewer: what a light moment took in says nothing
            # of the decoder, and a rate cut to it left the next big change starved (smeared until it refined);
            # the frame rate hold (decoder_fps) does the rest
            target = max(target, min(current, start_bitrate(self.quality, self.fb)))
        else:
            target = self._cut(current, self.flow.blocked > 0)
        self.target = max(MIN_BITRATE, target)
        self.raised_at = now  # no raise right after a cut: the next one waits a control step
        cuts = getattr(self, "fast_cuts", None)
        if cuts is not None:
            cuts[reason] = cuts.get(reason, 0) + 1
            if cuts[reason] == 1:  # the first of each reason, once per session
                v = self.feedback.values
                log.info("remote desktop: bit rate cut (%s): %.1f -> %.1f Mbit/s (viewer q %d, rq %d, dec %.1f ms, "
                         "rx %.1f Mbit/s; rtt %.0f ms, min %.0f); later cuts are counted in the session's end line",
                         reason, current / 1e6, self.target / 1e6, v["q"], v["rq"], v["dec"], v["rx"] * 8 / 1e6,
                         self.flow.rtt_recent() * 1000, self.flow.rtt_min() * 1000)
        self._retune(now)

    def _retune(self, now: float) -> None:
        """The encoder at the rate _bitrate() says now, within the limits of what a change costs: free (x264)
        at once; a key frame (NVENC: RECONFIG_IDR) at most every IDR_RAISE_GAP up, every IDR_LOWER_GAP down by
        IDR_LOWER_CHANGE x (a smaller cut after IDR_SMALL_LOWER_GAP); a reopen (the fixed-rate encoders)
        promptly when the link got much thinner, rarely to climb."""
        encoder = self.encoder
        want = self._bitrate()
        if encoder is None or abs(want - encoder.bitrate) < encoder.bitrate * 0.15:
            return
        trace = getattr(self, "_product_media_trace", None)
        pace = getattr(self, "_trace_pace_id", 0) if trace is not None else 0
        lower = want < encoder.bitrate
        change = max(want, encoder.bitrate) / max(1, min(want, encoder.bitrate))
        if getattr(encoder, "name", None) in getattr(H264Encoder, "RECONFIG_IDR", ()):
            gap = now - self.retuned_at
            if (lower and not ((change >= IDR_LOWER_CHANGE and gap >= IDR_LOWER_GAP)
                              or gap >= IDR_SMALL_LOWER_GAP)) or (not lower and gap < IDR_RAISE_GAP):
                if trace is not None:
                    trace.stamp("rate_idr_held", pace, value=want)
                return
        if trace is not None:
            trace.stamp("rate_set_begin", pace, value=want)
        accepted = encoder.set_bitrate(want)
        if trace is not None:
            trace.stamp("rate_set_end", pace, value=int(accepted))
        if accepted:
            self.retuned_at = now
            return
        # A fixed-rate encoder (Media Foundation, Quick Sync, AMF, VAAPI) has to be reopened -- a hitch and a
        # key frame each time: never in a burst (REOPEN_LOWER_GAP / REOPEN_RAISE_GAP).
        cap = self._cap()
        at_cap = want >= cap
        if (lower and change >= REOPEN_LOWER_CHANGE and now - self.reopened_at > REOPEN_LOWER_GAP) or (
                not lower and now - self.reopened_at > REOPEN_RAISE_GAP and (change >= 2.0 or (at_cap and change >= 1.25))):
            if trace is not None:
                trace.stamp("rate_close_begin", pace)
            encoder.close()
            if trace is not None:
                trace.stamp("rate_close_end", pace)
            self.encoder = None  # reopened at the new rate (with a key frame) on the next frame
            self.reopened_at = now
        elif trace is not None:
            trace.stamp("rate_reopen_held", pace, value=want)

    async def _updates(self) -> None:
        while True:
            # Decide only once the viewer asked: its SetEncodings comes before its first request.
            await self.pending.wait()
            if self._want_h264():
                try:
                    await self._h264_update()
                    continue
                except _NoH264:
                    pass
            await self._stop_gpu_h264()
            if self.on_lane:
                self._lane_switch()  # JPEG returns to the RFB stream; retire any queued lane frames
            await self._jpeg_update()

    async def _grab(self, raw: bool, wait: float = 0.0):
        """The screen, retried until it works: ``raw`` -- (BGRA bytes, size, changed since the picture
        last encoded), or (None, None, False) when ``wait`` seconds passed without a change (a backend
        with ``wait_change``); else an image at the framebuffer size (the JPEG path)."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                if raw:
                    result = await self._grab_raw(wait)
                    self.capture_failing_since, self.recaptures = None, 0
                    return result
                self.looked_at = time.monotonic()
                image = await self._bounded(loop.run_in_executor(self.capture, self.screen.grab), "screen capture")
                self.dirty_hint = getattr(self.screen, "dirty_box", None)  # what the backend says changed
                if image.size != self.fb:
                    from PIL import Image
                    hint, scale = self.dirty_hint, (self.fb[0] / image.width, self.fb[1] / image.height)
                    if hint:  # in framebuffer pixels, wider by the filter's reach (Lanczos a=3: 3 pixels, and one
                        # for the rounding), the far edges rounded up
                        reach = 4
                        self.dirty_hint = (max(0, math.floor(hint[0] * scale[0]) - reach),
                                           max(0, math.floor(hint[1] * scale[1]) - reach),
                                           min(self.fb[0], math.ceil(hint[2] * scale[0]) + reach),
                                           min(self.fb[1], math.ceil(hint[3] * scale[1]) + reach))
                    image = await asyncio.to_thread(image.resize, self.fb, Image.LANCZOS)
                self.capture_failing_since, self.recaptures = None, 0
                return image
            except _Stuck:
                raise  # the capture thread does not come back: a new capture would queue behind it
            except Exception as exc:  # lock screen / UAC (secure desktop), display change
                await self._recapture(exc)

    async def _grab_raw(self, wait: float):
        ahead, self.ahead = self.ahead, None
        trace = getattr(self, "_media_trace", None)
        if trace is not None:
            ahead_id, self._trace_ahead_id = getattr(self, "_trace_ahead_id", 0), 0
            self._trace_selected_id = 0
            pace = getattr(self, "_trace_pace_id", 0)
        carried = False
        if ahead is not None:
            if trace is not None:
                trace.stamp("candidate_wait_begin", ahead_id, pace, int(ahead.done()))
            started, picture, size, changed, cost = await self._bounded(ahead, "screen capture")
            if trace is not None:
                trace.stamp("candidate_wait_end", ahead_id, pace)
            if picture is not None:
                self.capture_cost = 0.8 * self.capture_cost + 0.2 * cost
                self.stats.captures.append(cost)
                age = time.monotonic() - started
                limit = max(0.05, 2 * self._interval())
                if trace is not None:
                    trace.stamp("candidate_age_ns", ahead_id, pace, round(age * 1e9))
                    trace.stamp("candidate_limit_ns", ahead_id, pace, round(limit * 1e9))
                if age <= limit:
                    if trace is not None:
                        trace.stamp("capture_selected", ahead_id, pace)
                        self._trace_selected_id = ahead_id
                    self.last_capture = started
                    return picture, size, changed  # captured while the last frame was encoded and sent
                if trace is not None:
                    trace.stamp("capture_replaced_old", ahead_id, pace, int(changed))
                carried = changed  # too old to show; its change is not lost with it
            elif trace is not None:
                trace.stamp("candidate_no_picture", ahead_id, pace)
        loop = asyncio.get_running_loop()
        if trace is None:
            job = loop.run_in_executor(self.capture, self._capture_job, 0.0, 0.0, wait, self.last_raw)
        else:
            capture_id = trace.next_id()
            trace.stamp("capture_queued_fresh", capture_id, pace)
            job = loop.run_in_executor(self.capture, self._trace_capture, trace, capture_id,
                                       0.0, 0.0, wait, self.last_raw)
        started, picture, size, changed, cost = await self._bounded(job, "screen capture")
        if trace is not None:
            trace.stamp("capture_no_picture" if picture is None else "capture_selected", capture_id, pace)
            if picture is not None:
                self._trace_selected_id = capture_id
        if picture is None:
            return None, None, False
        self.last_capture = started
        self.capture_cost = 0.8 * self.capture_cost + 0.2 * cost
        self.stats.captures.append(cost)
        return picture, size, changed or carried

    def _capture_job(self, slot: float, due: float, wait: float, reference, *, _trace=None):
        """On the capture thread: sleep to ``due`` (a precise ``time.sleep``, not the event loop's timer),
        or with ``wait`` and a backend that can, wait there for a change (none: (.., None, None, False, 0));
        grab; and decide ``changed`` -- the backend's own flag, else one byte compare against
        ``reference`` (the picture last encoded), here rather than on the event loop.
        -> (counts as captured at, raw, size, changed, seconds the grab took)."""
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        screen = self.screen
        if wait > 0 and hasattr(screen, "wait_change") and screen.wait_change(wait) is False:
            return time.monotonic(), None, None, False, 0.0
        started = self.looked_at = time.monotonic()
        if _trace is not None:
            trace, capture_id = _trace
            trace.stamp("screen_grab_begin", capture_id)
        raw, size, changed = _changed_hint(screen.grab_raw())
        cost = time.monotonic() - started
        if _trace is not None:
            trace.stamp("screen_grab_end", capture_id)
        if changed is None:
            changed = reference is None or len(raw) != len(reference) or raw != reference
        # a capture started early on purpose (by about one capture) counts as the frame of its slot
        return max(started, slot), raw, size, bool(changed), cost

    def _trace_capture(self, trace, capture_id: int, slot: float, due: float, wait: float, reference):
        trace.stamp("capture_worker_begin", capture_id, getattr(self, "_trace_input_id", 0))
        try:
            result = self._capture_job(slot, due, wait, reference, _trace=(trace, capture_id))
            if trace is getattr(self, "_product_media_trace", None):
                trace.observe_capture(capture_id, result[3])
            return result
        finally:
            trace.stamp("capture_worker_end", capture_id, getattr(self, "_trace_input_id", 0))

    def _schedule(self) -> None:
        """The pipeline: the next picture is captured on the capture thread while this one is encoded
        (its own thread) and sent, timed for the next frame (captured at once it would pace from a capture
        a few ms old: frames in pairs, twice the CPU). One at a time -- its result is the latest picture."""
        if self.ahead is not None:
            return
        slot = self.last_capture + self._interval()  # when the next frame is due
        loop = asyncio.get_running_loop()
        trace = getattr(self, "_media_trace", None)
        if trace is None:
            future = loop.run_in_executor(
                self.capture, self._capture_job, slot, slot - self.capture_cost, 0.0, self.last_raw)
        else:
            capture_id = self._trace_ahead_id = trace.next_id()
            trace.stamp("capture_queued_ahead", capture_id, getattr(self, "_trace_pace_id", 0))
            future = loop.run_in_executor(self.capture, self._trace_capture, trace, capture_id,
                                          slot, slot - self.capture_cost, 0.0, self.last_raw)
        future.add_done_callback(lambda f: f.cancelled() or f.exception())
        self.ahead = future

    def _idle_poll(self) -> float:
        """Look again soon after a change or an input; less often on a still screen (a capture costs ~20 ms
        of CPU with GDI)."""
        now = time.monotonic()
        return IDLE_POLL if now - self.changed_at < HOT_SECONDS or now < self.hot_until else IDLE_POLL_STILL

    def _recheck(self) -> float | None:
        """When to look again because of the last input (INPUT_RECHECKS after it, each once), or None.
        Counted from the last real look (``looked_at``), on both paths: the pacing slot is not one."""
        if not self.input_at:
            return None
        return next((self.input_at + after for after in INPUT_RECHECKS
                     if self.input_at + after > self.looked_at), None)

    async def _idle_wait(self, waitable: bool = True) -> float:
        """Between two looks at a still screen. A backend with ``wait_change`` (DXGI, ScreenCaptureKit)
        waits for the change itself on the capture thread: the timeout for that comes back (the loop
        still comes round for heartbeats, requests and the pointer's shape). Otherwise wait here, 0 back:
        the poll interval, cut short by input -- the look then comes INPUT_RECHECKS after it."""
        if waitable and hasattr(self.screen, "wait_change"):
            return IDLE_POLL_STILL
        deadline = time.monotonic() + self._idle_poll()
        while True:
            now = time.monotonic()
            due = min(deadline, self._recheck() or deadline)
            if due <= now:
                return 0.0
            self.poke.clear()
            try:
                await asyncio.wait_for(self.poke.wait(), due - now)
            except TimeoutError:
                return 0.0
            # an input event: the next look is due a repaint after it (_recheck)

    async def _heartbeat(self) -> None:
        """Keep-warm on a still screen, for a viewer that offered ANX_KEEPALIVE (and answers fences): a
        lone fence every KEEPALIVE_INTERVAL. Its answer is a fresh round-trip sample (no rate sample: it
        carried no bytes), the viewer sees the host is there (静止, not 连接中断), and Wi-Fi power saving,
        NAT and the tunnel stay awake for the next frame."""
        if not (self.keepalive and self.flow.enabled):
            return
        now = time.monotonic()
        if now - max(self.last_sent, self.beat_at) < KEEPALIVE_INTERVAL or len(self.flow.inflight) >= MAX_INFLIGHT // 2:
            return
        self.beat_at = now
        self.writer.write(self.flow.fence(0))
        await self._drain()

    def _repeat_due(self, owned_picture: bool = False) -> bool:
        """The optional decoder keep-warm repeat (REPEAT_HZ) is due."""
        now = time.monotonic()
        return bool(REPEAT_HZ) and self.keepalive and self.repeat_ok and (owned_picture or self.last_raw is not None) \
            and now - self.changed_at >= REPEAT_AFTER and now - self.repeat_at >= 1 / REPEAT_HZ

    async def _jpeg_update(self) -> None:
        product_trace = getattr(self, "_product_media_trace", None)
        if product_trace is not None:
            product_trace.leave_inline()
        await self._pace()
        while True:
            image = await self._grab(raw=False)
            if self.full or self.previous is None or self.previous.size != image.size:
                box = (0, 0, image.width, image.height)
            else:
                box = await asyncio.to_thread(_changed_box, image, self.previous, getattr(self, "dirty_hint", None))
                self.stats.cadence.observed(bool(box), time.monotonic())
            if box:
                break
            if self.relayout:
                self.pending.set()
                return
            await self._heartbeat()
            await self._idle_wait(waitable=False)
        self.changed_at = time.monotonic()
        self.pending.clear()
        self.full = False
        self.previous = image
        payload = await asyncio.to_thread(self._rect, image, box)
        cursor = await self._cursor_rect()
        if "jpeg" not in self.announced:
            self.announced.add("jpeg")
            log.info("remote desktop: %s (the viewer offered no H.264)", "Tight/JPEG" if TIGHT in self.encodings else "Raw")
        if self.continuous:
            self.pending.set()
        await self._send([payload] + ([cursor] if cursor else []))
        self.stats.frame(len(payload), self._interval())

    async def _encoder(self) -> H264Encoder:
        """The encoder for the current framebuffer: the one opened during the handshake, or a new one."""
        if self.encoder is not None and getattr(self.encoder, "fps", None) not in (None, self._encoder_fps()):
            # a new frame rate: an encoder that knows its own takes it, or is reopened (with a key frame)
            setter = getattr(self.encoder, "set_fps", None)
            if setter is None or not setter(self._encoder_fps()):
                self.encoding.submit(self.encoder.close)
                self.encoder = None
        if self.encoder is not None:
            return self.encoder
        loop = asyncio.get_running_loop()
        encoder = None
        if self.warm is not None:
            warm, self.warm = self.warm, None
            with contextlib.suppress(Exception):
                encoder = await warm
            if encoder is not None and getattr(encoder, "fps", None) not in (None, self._encoder_fps()):
                # opened during the handshake at 自动's rate: one that knows its own takes the viewer's
                setter = getattr(encoder, "set_fps", None)
                if setter is None or (encoder.width, encoder.height) != self.fb or not setter(self._encoder_fps()):
                    self.encoding.submit(encoder.close)
                    encoder = None
            if encoder is not None and ((encoder.width, encoder.height) != self.fb or not self._wanted(encoder)):
                self.encoding.submit(encoder.close)  # another size, codec or chroma
                encoder = None
        try:
            if encoder is not None and encoder.bitrate != self._bitrate() and not encoder.set_bitrate(self._bitrate()):
                self.encoding.submit(encoder.close)  # a fixed-rate encoder opened at another rate
                encoder = None
            if encoder is None:
                trace = getattr(self, "_product_media_trace", None)
                if trace is None:
                    encoder = await loop.run_in_executor(None, self._new_encoder, *self.fb, self._bitrate())
                else:
                    pace = getattr(self, "_trace_pace_id", 0)
                    rate = self._bitrate()
                    trace.stamp("codec_open_queued", pace, value=rate)
                    encoder = await loop.run_in_executor(None, self._trace_new_encoder, trace, pace, *self.fb, rate)
                    trace.stamp("codec_open_resume", pace)
        except Exception as exc:
            log.warning("remote desktop: H.264 unavailable (%s); using JPEG", exc)
            self.encoder_failed = True
            raise _NoH264() from None
        codec = getattr(encoder, "codec", "h264")
        if codec not in self.announced:
            self.announced.add(codec)
            log.info("remote desktop: video with %s, %dx%d of %dx%d, %s fps (monitor %d Hz), 4:%s", encoder.name,
                     *self.fb, self.screen.width, self.screen.height, self.fps or "自动", self._refresh_hz(),
                     "4:4" if getattr(encoder, "chroma", "420") == "444" else "2:0")
        self.encoder = encoder
        self.full = True
        chroma = getattr(encoder, "chroma", "420")
        if self.ext and (self.chroma == "444" or self.chroma_told is not None) and chroma != self.chroma_told:
            self.chroma_told = chroma  # the viewer asked for 4:4:4: what it gets (4:2:0 from an encoder without it)
            self._spawn(self._ext_send({"t": "chroma", "mode": chroma}))
        return encoder

    def _trace_new_encoder(self, trace, pace, width, height, rate):
        trace.stamp("codec_open_worker_begin", pace)
        try:
            return self._new_encoder(width, height, rate)
        finally:
            trace.stamp("codec_open_worker_end", pace)

    @staticmethod
    def _trace_encode_job(trace, job: int, encoder, raw, size, keyframe):
        trace.stamp("encode_worker_begin", job)
        try:
            if type(encoder) is H264Encoder:
                return encoder.encode(raw, size, keyframe, _trace=(trace, job))
            return encoder.encode(raw, size, keyframe)
        finally:
            trace.stamp("encode_worker_end", job)

    def _gpu_h264_eligible(self):
        env = os.environ.get("ANX_DESKTOP_GPU_DIRECT", "").strip().lower()
        enabled = env not in ("0", "false", "off", "no")
        return (sys.platform == "win32" and enabled
                and getattr(self, "chroma", None) == "420"
                and getattr(self, "fb", None) == (self.screen.width, self.screen.height)
                and callable(getattr(self.screen, "gpu_h264_step", None))
                and not getattr(self.screen, "_native_fault", False)
                and not getattr(self, "_gpu_declined", False))

    async def _stop_gpu_h264(self, force=False):
        if force or getattr(self, "_gpu_active", False):
            self._gpu_active = False
            stop = getattr(self.screen, "stop_gpu_h264", None)
            if stop is not None:
                await self._bounded(asyncio.get_running_loop().run_in_executor(self.capture, stop, True),
                                    "close native media")
            self.last_raw = None
            self.full = True

    async def _gpu_h264_update(self):
        """True means handled (including idle or dropped on renegotiation)."""
        loop = asyncio.get_running_loop()
        wait = 0.0
        while True:
            self._lane_switch()
            requested_idr = self.full
            repeat = self._repeat_due(bool(getattr(self, "_gpu_active", False)))
            try:
                state, data, started, changed, idr = await self._bounded(loop.run_in_executor(
                    self.capture, self.screen.gpu_h264_step, self.fb, self._encoder_fps(), self._bitrate(),
                    requested_idr, repeat or self.settle > 0, wait, self._codec()), "native capture/encode")
            except _Stuck:
                raise  # the existing capture-worker timeout/teardown remains authoritative
            except Exception as exc:
                log.warning("remote desktop: optional GPU media failed (%s); using CPU path", exc)
                self._gpu_declined = True
                await self._stop_gpu_h264(force=True)
                return False
            self._lane_switch()
            if state == "legacy":
                if getattr(self, "_gpu_active", False) or idr:
                    await self._stop_gpu_h264()
                    self.full = True
                return False
            if state == "frame":
                self._gpu_active = True
            if self.relayout or self.switch_to is not None or (self.screen.width, self.screen.height) != self._screen_size:
                self.full = True
                self.pending.set()
                return True
            if state == "frame":
                if self.encoder is not None:
                    legacy, self.encoder = self.encoder, None
                    self.encoding.submit(legacy.close)
                if self.full and not idr:
                    # The route requested a new decoder epoch while the GPU worked.
                    # Do not deliver any AU that depends on the old one.
                    self.pending.set()
                    return True
                self.last_capture = self.looked_at = started
                self.last_size, self.last_raw = self.fb, None
                self.stats.encodes.append(time.monotonic() - started)
                self.encode_failures = 0
                now = time.monotonic()
                self.stats.cadence.observed(changed, now)
                if changed or idr:
                    self.changed_at = now
                    self.settle, self.settle_outputs, self.repeat_ok = SETTLE_FRAMES, 0, True
                elif repeat:
                    self.repeat_at = now
                    if len(data) >= REPEAT_MAX_BYTES:
                        self.repeat_ok = False
                elif self.settle:
                    self.settle -= 1
                    self.settle_outputs += 1
                self.pending.clear()
                self.full = False
                if (direct := self._codec() + "-gpu-direct") not in self.announced:
                    self.announced.add(direct)
                    log.info("remote desktop: opt-in DXGI/NVENC native %dx%d %s 4:2:0", *self.fb, self._codec())
                await self._write_h264_au(data, self.fb, idr, started, await self._cursor_rect())
                return True
            cursor = await self._cursor_rect()
            if cursor:
                if not self.continuous:
                    self.pending.clear()
                await self._send([cursor])
                return True
            await self._heartbeat()
            wait = await self._idle_wait()

    async def _h264_update(self) -> None:
        """One H.264 access unit for the whole screen, once something changed."""
        loop = asyncio.get_running_loop()
        trace = getattr(self, "_media_trace", None)
        product = trace is not None and trace is getattr(self, "_product_media_trace", None)
        await self._pace()
        experimental = self._gpu_h264_eligible()
        if experimental and self.ahead is None and await self._gpu_h264_update():
            if trace is not None and trace is getattr(self, "_product_media_trace", None):
                trace.leave_inline()
            return
        if not experimental:
            await self._stop_gpu_h264()
        encoder = await self._encoder()
        wait, repeat = 0.0, False
        while True:
            raw, size, changed = await self._grab(raw=True, wait=wait)
            self._lane_switch()  # the path can change during a wait, even on a still desktop
            if raw is not None and size != self._screen_size:
                self.screen.width, self.screen.height = size
                return  # the next _pace() lays the new size out (not encoded into the old one)
            if self.relayout:
                return  # a new quality: the next _pace() applies it, even on a still screen
            if raw is not None or wait > 0:
                self.stats.cadence.observed(changed, time.monotonic())
            wait = 0.0
            if raw is None:  # waited for a change (wait_change) and none came
                if self.full:
                    continue  # a key frame was asked for meanwhile: capture now
            elif self.full or changed or self.settle > 0:
                break
            cursor = await self._cursor_rect()
            if cursor:  # only the pointer's shape changed
                if not self.continuous:
                    self.pending.clear()
                await self._send([cursor])
                return
            if self._repeat_due():
                raw, size, changed, repeat = self.last_raw, self.last_size, False, True
                break
            await self._heartbeat()
            wait = await self._idle_wait()
        keyframe = self.full
        now = time.monotonic()
        if changed or self.full:
            self.changed_at = now
            # settle frames (refinement, and a held change let out): until an output is small
            self.settle = SETTLE_FRAMES
            self.settle_outputs = 0
            self.repeat_ok = True
        elif repeat:
            self.repeat_at = now
        else:
            self.settle -= 1
        settling = not (changed or keyframe or repeat)
        self.pending.clear()
        self.full = False
        self.last_raw, self.last_size = raw, size
        if trace is not None:
            capture_id = (getattr(self, "_trace_last_raw_id", 0) if repeat
                          else getattr(self, "_trace_selected_id", 0))
            self._trace_last_raw_id = capture_id
        # the pointer's shape is asked for on the capture thread before the next capture is queued there,
        # and comes back while the frame is encoded -- not in its way
        shape = self._cursor_query()
        if changed and (not experimental or getattr(self.screen, "_native_fault", False)
                        or getattr(self, "_gpu_declined", False)):
            self._schedule()  # CPU lookahead; the optional native encoder uses the capture owner

        try:
            started = time.monotonic()
            if trace is None:
                future = loop.run_in_executor(self.encoding, encoder.encode, raw, size, keyframe)
            else:
                encode_id = trace.next_id()
                trace.stamp("encode_queued", encode_id, capture_id)
                future = loop.run_in_executor(self.encoding, self._trace_encode_job, trace, encode_id,
                                              encoder, raw, size, keyframe)
                if product:
                    future.add_done_callback(lambda _done: trace.stamp("encode_ready_callback", encode_id))
            data = await self._bounded(future, f"{encoder.name} encode")
            if trace is not None:
                trace.stamp("encode_resume", encode_id, value=len(data))
            self.stats.encodes.append(time.monotonic() - started)
            if data:
                self.encode_failures = 0
                keyframe = getattr(encoder, "reset", keyframe)
        except _Stuck:
            raise
        except Exception as exc:
            self.encode_failures += 1
            log.warning("remote desktop: %s failed (%s)", encoder.name, exc)
            self._without(getattr(encoder, "codec", "h264"))
            if H264Encoder.working == encoder.name:
                H264Encoder.working = None  # the next encoder probes every candidate again
            encoder.close()
            self.encoder = None  # a fresh encoder (and key frame) next time
            if self.encode_failures >= 3:
                self.encoder_failed = True
                raise _NoH264() from None
            self.pending.set()
            return
        if trace is not None:
            trace.stamp("cursor_wait_begin", encode_id, value=0 if shape is None else 2 if shape.done() else 1)
        cursor = await (self._cursor_rect(shape, _observation=(trace, encode_id)) if product
                        else self._cursor_rect(shape))
        if trace is not None:
            trace.stamp("cursor_wait_end", encode_id, value=int(bool(cursor)))
        if settling and data:
            self.settle_outputs += 1
        # Preserve the old quality/settle heuristic even when NVENC transport
        # padding was removed. Flow credit, stats and the viewer use actual bytes.
        coded_size = getattr(encoder, "encoded_bytes_before_transport", len(data))
        if self.settle > 0 and data and coded_size < SETTLE_SMALL and not repeat \
                and self.settle_outputs >= (SETTLE_OUTPUTS if getattr(encoder, "holds", True) else 0):
            self.settle = 0  # refined (and a held change is out): no more frames of the same picture
        if repeat and coded_size >= REPEAT_MAX_BYTES:
            self.repeat_ok = False  # not a cheap repeat (the encoder still refines): none until the next change
        if not data:  # the encoder kept this frame: the settle frames bring it out
            if cursor:
                await self._send([cursor])
            self.pending.set()
            return
        if trace is None:
            await self._write_h264_au(data, (encoder.width, encoder.height), keyframe, started, cursor)
        else:
            observation = {"observed_change": changed, "coded_size_before_transport": coded_size} if trace is getattr(self, "_product_media_trace", None) else {}
            await self._write_h264_au(data, (encoder.width, encoder.height), keyframe, started, cursor,
                                      trace=trace, encode_id=encode_id, **observation)

    async def _write_h264_au(self, data, size, keyframe, started, cursor, *, trace=None, encode_id=None,
                             observed_change=False, coded_size_before_transport=None):
        product = trace is not None and trace is getattr(self, "_product_media_trace", None)
        if product and self.on_lane:
            trace.leave_inline()
        if self.on_lane and self.lane is not None and self.lane.usable and self.lane.gen == self.lane_gen:
            # over the UDP lane: the access unit with its size (rfb_splice puts it back into the browser's
            # stream as this very rectangle); the pointer's shape stays in the RFB stream
            self.lane.submit(struct.pack(">HH", *size) + data, keyframe,
                             int(started * 1000) & 0xFFFFFFFF)
            if self.continuous:
                self.pending.set()
            if cursor:
                await self._send([cursor])
            self.last_sent = time.monotonic()
            self.stats.frame(len(data), self._interval())
            return
        if self.on_lane:
            # the lane closed while this frame was encoded: it references lane frames the stream's decoder
            # never saw. Dropped; _lane_switch puts the "off" marker in first and a key frame follows.
            self.full = True
            if cursor:
                await self._send([cursor])
            self.pending.set()
            return
        # Only the CPU path supplies its local job ID. GPU AUs never populate CPU timing buckets.
        trace = trace if encode_id is not None else None
        if trace is not None:
            # This identifies an output AU and the call returning it, not the raw it depicts.
            au_id = trace.next_id()
            trace.stamp("inline_au_assembly_begin", au_id, encode_id, len(data))
        flags = 1 if keyframe else 0  # bit 0: reset the decoder context
        header = struct.pack(">HHHHi", 0, 0, *size, H264)
        rects = [header + struct.pack(">II", len(data), flags) + data]
        if cursor:
            rects.append(cursor)
        if self.continuous:
            self.pending.set()
        if trace is None:
            await self._send(rects)
        else:
            await self._send(rects, _trace_au=au_id)
        self.stats.frame(len(data), self._interval())
        if product and trace is not None:
            frame_wire = getattr(self, "_frame_wire_timing", None)
            if frame_wire is not None:
                row = getattr(self, "_trace_wire_row", {"wire_mapping":"unavailable"})
                row.update(trace.frame_wire_receipt(au_id, encode_id, getattr(self, "_trace_last_raw_id", 0),
                                                    getattr(self, "_trace_pace_id", 0), observed_change))
                pace_state_row = getattr(self, "_trace_frame_pace_state", None)
                if pace_state_row is not None and pace_state_row[0] == row["pace"]:
                    row.update(pace_state_row[1])
                row["frame_keyframe"] = bool(keyframe)
                original = len(data) if coded_size_before_transport is None else coded_size_before_transport
                row["frame_filler_bytes_removed"] = original-len(data)
                row["frame_encoded_bytes"] = original
                frame_wire.record(row)
                self._trace_wire_row = None
            ahead = getattr(self, "_trace_ahead_id", 0) if self.ahead is not None else 0
            pace = getattr(self, "_trace_pace_id", 0)
            report = trace.inline_sent(au_id, encode_id, getattr(self, "_trace_last_raw_id", 0),
                                       pace, ahead, observed_change)
            if report is not None:
                log.info("remote desktop media gap: %s", json.dumps(report, separators=(",", ":")))
            handoff = trace.handoff_report(au_id, encode_id, pace)
            if handoff is not None:
                log.info("remote desktop media handoff: %s", json.dumps(handoff, separators=(",", ":")))

    async def _recapture(self, exc: Exception) -> None:
        """Capture failed: wait, then start a new capture (the desktop may have switched). The heartbeat
        goes on meanwhile: a lock screen or a UAC prompt can last minutes, and a viewer that hears
        nothing for STUCK_MS (desktop-protocol.js) takes the session for wedged and reconnects."""
        now = time.monotonic()
        if getattr(self, "capture_failing_since", None) is None:
            self.capture_failing_since = now
        self.recaptures = getattr(self, "recaptures", 0) + 1
        if "capture" not in self.announced:
            self.announced.add("capture")
            log.warning("remote desktop: screen capture failed (%s); retrying", exc)
        if now - self.capture_failing_since >= DISCONNECTED_GRACE and session_disconnected():
            log.warning("remote desktop: the Windows desktop session is disconnected (its Remote Desktop client "
                        "closed): no picture until someone connects to it again; this session ends")
            raise _SessionDisconnected("the desktop session is disconnected")
        # RECAPTURE_FIRST, doubling to RECAPTURE_MAX while it keeps failing (each try opens a new capture: a
        # D3D device, a GDI context), with the heartbeat going on throughout
        delay = min(RECAPTURE_MAX, RECAPTURE_FIRST * 2 ** min(self.recaptures - 1, 8))
        end = time.monotonic() + delay
        await self._heartbeat()
        while (left := end - time.monotonic()) > 0:
            await asyncio.sleep(min(left, KEEPALIVE_INTERVAL))
            await self._heartbeat()
        if self.ahead is not None:
            self.ahead.cancel()
            self.ahead = None
        loop = asyncio.get_running_loop()
        with contextlib.suppress(Exception):
            await loop.run_in_executor(self.capture, self.screen.close)
        with contextlib.suppress(Exception):
            self.screen = await loop.run_in_executor(self.capture, self._open_screen)
        if self.input is not None and hasattr(self.input, "screen"):
            self.input.screen = self.screen  # input maps onto the new capture (its origin, Retina scale)
        self.full = True

    def _cursor_query(self) -> asyncio.Future | None:
        """Ask the capture thread for the pointer's shape (None: the viewer takes no Cursor rects)."""
        if CURSOR not in self.encodings:
            return None
        future = asyncio.get_running_loop().run_in_executor(self.capture, self.screen.cursor, self.cursor_key)
        future.add_done_callback(lambda f: f.cancelled() or f.exception())
        return future

    async def _cursor_rect(self, query: asyncio.Future | None | bool = True, *, _observation=None) -> bytes | None:
        """A Cursor pseudo-rectangle when the pointer's shape changed (and the viewer wants them): from
        ``query`` (a :meth:`_cursor_query` already under way), or asked now."""
        if query is True:
            query = self._cursor_query()
        if query is None:
            return None
        shape = await self._bounded(query, "pointer-shape query")
        if _observation is not None:
            trace, encode_id = _observation
            trace.stamp("cursor_future_done", encode_id, value=int(shape is not None))
        if shape is None or shape[0] == self.cursor_key:
            return None
        if _observation is not None:
            trace.stamp("cursor_pack_begin", encode_id)
        self.cursor_key, (hot_x, hot_y), image = shape
        scale = self.fb[0] / self.screen.width if self.screen.width else 1.0
        if scale < 0.95:  # the picture is scaled down: so is the pointer
            from PIL import Image
            size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
            image = image.resize(size, Image.LANCZOS)
            hot_x, hot_y = min(size[0] - 1, round(hot_x * scale)), min(size[1] - 1, round(hot_y * scale))
        width, height = image.size
        pixels = self.format.raw(image.convert("RGB"))
        rect = struct.pack(">HHHHi", hot_x, hot_y, width, height, CURSOR) + pixels + _cursor_mask(image)
        if _observation is not None:
            trace.stamp("cursor_pack_end", encode_id)
        return rect

    def _rect(self, image, box) -> bytes:
        x0, y0, x1, y1 = box
        crop = image.crop(box)
        header = struct.pack(">HHHH", x0, y0, x1 - x0, y1 - y0)
        if TIGHT in self.encodings:
            buffer = io.BytesIO()
            crop.save(buffer, "JPEG", quality=JPEG_QUALITY.get(self.quality, 75), optimize=False)
            data = buffer.getvalue()
            return header + struct.pack(">i", TIGHT) + b"\x90" + _compact_length(len(data)) + data
        return header + struct.pack(">i", RAW) + self.format.raw(crop)


class DesktopService:
    """The ``desktop`` service of the remote hub."""

    def __init__(self, name: str, root=None):
        self.name = name
        if root is not None and sys.platform == "darwin":
            mac = _backend("vnc_mac")
            if mac is not None:
                mac.state_root = root  # where "asked once in this version" is remembered

    @staticmethod
    def _supports_passive() -> bool:
        return sys.platform == "win32"

    async def serve(self, request: dict, reader, writer) -> None:
        from . import remote_hub as rh
        passive = request.get("passive_desktop") is True
        if "passive_desktop" in request and (not passive or not self._supports_passive()):
            writer.write(rh.frame(rh.ERROR, {"error":"passive desktop unavailable", "code":"unsupported_passive_desktop"}))
            await writer.drain()
            return
        ok, why, code = available()
        if ok and session_disconnected():
            ok, why, code = False, "the Windows desktop session is disconnected (Remote Desktop closed)", \
                "session_disconnected"
            log.info("remote desktop refused: %s", why)
        mac = _backend("vnc_mac") if sys.platform == "darwin" else None
        if not ok and code in GRANTABLE:
            log.warning("remote desktop refused: %s (%s); the owner grants it at this Mac", why, code)
            if mac is not None:  # the first refusal in this app version asks macOS once (vnc_mac.request_once)
                kind = "screen" if code == mac.SCREEN_CODE else "accessibility"
                asked = asyncio.get_running_loop().run_in_executor(None, mac.request_once, kind)
                asked.add_done_callback(lambda f: f.cancelled() or f.exception())
        if not ok:
            # ``code`` (ASCII) reaches the viewer as the close reason ``code:<x>`` (remote.p2p_desktop)
            writer.write(rh.frame(rh.ERROR, {"error": f"这台设备不能共享桌面：{why}", "code": code}))
            await writer.drain()
            return
        ready={"service":"desktop", "passive_desktop":True} if passive else {"service":"desktop"}
        writer.write(rh.frame(rh.READY, ready))
        await writer.drain()
        screen = screen_index(request)
        lane = request.get("_lane") if isinstance(request, dict) else None
        kwargs = {"lane": lane} if isinstance(lane, dict) else {}
        if passive:
            kwargs["passive"] = True
        if screen is not None:
            kwargs["screen"] = screen
        session = Session(reader, writer, self.name, **kwargs)
        from .controlled import controlled
        with controlled.by(session, request.get("_viewer"), passive=passive):
            await session.run()

    def end(self, visit: str) -> None:
        from .controlled import controlled
        controlled.end(visit)


def screen_index(request: dict | None) -> int | None:
    """The monitor a viewer asked for in the stream's hello (``screen``: the console's ``?screen=``)."""
    value = (request or {}).get("screen")
    if isinstance(value, str):
        value = value.strip()
        value = int(value) if value.isascii() and value.isdigit() and len(value) <= 3 else None
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 64:
        return value
    return None
