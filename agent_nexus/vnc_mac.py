"""macOS capture, input and privacy permissions for the remote desktop (docs/design.md section 22.1).

:func:`agent_nexus.vnc.available`, :func:`~agent_nexus.vnc.open_screen` and
:func:`~agent_nexus.vnc.make_input` pick this module on darwin. Everything goes through ``ctypes`` to the
system frameworks (CoreGraphics, ApplicationServices, CoreFoundation), loaded on first use: the module
imports anywhere (the tests drive it on Linux with fakes) and needs no new dependency. The pointer's shape
uses ``AppKit`` (pyobjc, shipped with pystray on macOS) when it imports, else none is sent.

Two privacy permissions, both granted by the owner at the Mac in 系统设置 → 隐私与安全性, both recorded
by macOS for the app the core runs under (the desktop app starts the core, so it is the "responsible"
process and the entry reads "Agent Nexus"):

- 屏幕录制: without it macOS hands out a placeholder picture (one flat colour, or only the wallpaper),
  which a viewer saw as a black screen. :func:`available` refuses with ``mac_screen_permission`` while
  ``CGPreflightScreenCaptureAccess()`` says no; when that answer is missing, :func:`withheld` looks at the
  first frames instead (one colour throughout: refused the same way).
- 辅助功能: posting mouse and key events (``CGEventPost``). Without it :class:`MacInput` does not open and
  the session is view-only; the console learns it from the device's ``desktop_permissions``.

The first refusal of each kind in an app version asks macOS once (:func:`request_once`): through the
desktop app's ``--mac-permissions=request_<kind>`` verb (desktop/src-tauri/src/macos.rs), so the system
dialog and the 系统设置 entry belong to Agent Nexus, else from this process. It never asks again in that
version: the dialog waits for the owner at the Mac, and repeating it would only nag.
"""
from __future__ import annotations

import ctypes
import json
import logging
import math
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
APP_SERVICES = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"

#: refusal codes (``vnc.GRANTABLE``; the viewer words them, static/local/desktop-protocol.js)
SCREEN_CODE = "mac_screen_permission"
ACCESSIBILITY_CODE = "mac_accessibility_permission"
SCREEN_WHY = "macOS 未授予屏幕录制权限"
ACCESSIBILITY_WHY = "macOS 未授予辅助功能权限，远程桌面只能查看"
#: the System Settings panes (also macos.rs SCREEN_PANE / ACCESSIBILITY_PANE)
PANES = {
    "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
}
#: the desktop app's verb for each request (macos.rs Op)
REQUEST_VERBS = {"screen": "request_screen", "accessibility": "request_accessibility", "all": "request"}
#: what was asked in which app version: ``<root>/.anx/mac-permissions.json``
STATE_FILE = Path(".anx") / "mac-permissions.json"
#: luminance variance (0..255 scale) under which a picture counts as one flat colour
FLAT_VARIANCE = 2.0
#: frames looked at before a session (no preflight answer) and at the start of every session (a warning)
FLAT_FRAMES = 5
DEFAULT_REFRESH_HZ = 60

_libs: dict[str, ctypes.CDLL] = {}
_lock = threading.Lock()
#: the data directory the state file lives in (``DesktopService`` sets it; else ``ANX_ROOT``)
state_root: Path | None = None
#: kinds asked in this process (when there is no data directory to remember them in)
_asked_here: set[tuple[str, str]] = set()


def _lib(path: str) -> ctypes.CDLL:
    """A system framework, loaded once (OSError where there is none: not macOS)."""
    with _lock:
        if path not in _libs:
            _libs[path] = ctypes.CDLL(path)
        return _libs[path]


# --------------------------------------------------------------------------- permissions

def screen_permission() -> bool | None:
    """``CGPreflightScreenCaptureAccess()`` (macOS 10.15+): whether this app may record the screen.
    None when it cannot be asked (no such function, not macOS). Never shows a dialog."""
    try:
        preflight = _lib(CORE_GRAPHICS).CGPreflightScreenCaptureAccess
    except (OSError, AttributeError):
        return None
    preflight.argtypes, preflight.restype = [], ctypes.c_bool
    return bool(preflight())


def accessibility_permission() -> bool | None:
    """``AXIsProcessTrusted()``: whether this app may post input events. None when it cannot be asked."""
    try:
        trusted = _lib(APP_SERVICES).AXIsProcessTrusted
    except (OSError, AttributeError):
        return None
    trusted.argtypes, trusted.restype = [], ctypes.c_ubyte
    return bool(trusted())


def permissions() -> dict:
    """``{"screen": bool|None, "accessibility": bool|None}``: the device's ``desktop_permissions`` and
    ``GET /api/desktop/permissions``."""
    return {"screen": screen_permission(), "accessibility": accessibility_permission()}


def available() -> tuple[bool, str, str]:
    """``vnc.available()`` on macOS (mss and Pillow already checked there): refused with
    ``mac_screen_permission`` while macOS says the screen may not be recorded."""
    if screen_permission() is False:
        return False, SCREEN_WHY, SCREEN_CODE
    return True, "", ""


def flat(raw, size, samples: int = 4096) -> bool:
    """Whether a BGRA picture is one flat colour (luminance variance under :data:`FLAT_VARIANCE`), from
    about ``samples`` pixels spread over it -- cheap enough for the first frames of every session."""
    width, height = size
    count = width * height
    if count <= 0:
        return True
    data = memoryview(raw)
    step = max(1, count // samples)
    values = []
    for index in range(0, count, step):
        at = index * 4
        values.append((data[at + 2] * 299 + data[at + 1] * 587 + data[at] * 114) / 1000)
    mean = sum(values) / len(values)
    return sum((value - mean) ** 2 for value in values) / len(values) < FLAT_VARIANCE


def withheld(grab=None, frames: int = FLAT_FRAMES, gap: float = 0.04) -> bool:
    """The backstop when :func:`screen_permission` has no answer: True when ``frames`` captures in a row
    are each one flat colour (what macOS hands an app it does not let record). ``grab`` returns
    ``(raw, (w, h), ...)``; by default a :class:`MacScreen` opened for this look only."""
    screen = None
    if grab is None:
        screen = MacScreen()
        grab = screen.grab_raw
    try:
        for index in range(frames):
            picture = grab()
            if not flat(picture[0], picture[1]):
                return False
            if index + 1 < frames:
                time.sleep(gap)
        return True
    except Exception as exc:  # no picture at all: not this check's call
        log.debug("remote desktop: the one-colour check could not capture (%s)", exc)
        return False
    finally:
        if screen is not None:
            screen.close()


def _state_path(root=None) -> Path | None:
    root = root or state_root
    if root is None:
        from .paths import env_root
        root = env_root()
    return Path(root) / STATE_FILE if root else None


def request_once(kind: str, root=None, *, version: str | None = None, ask=None) -> bool:
    """Ask macOS for ``kind`` ("screen" / "accessibility") the first time it is refused in this app
    version; False (and nothing asked) when that was done already. ``ask`` is :func:`request` (tests)."""
    from . import __version__
    version = version or __version__
    path = _state_path(root)
    with _lock:
        state = {}
        if path is not None:
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
        if not isinstance(state, dict) or state.get("version") != version:
            state = {"version": version}
        if kind in state or (path is None and (version, kind) in _asked_here):
            return False
        state[kind] = int(time.time())
        _asked_here.add((version, kind))
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(state), encoding="utf-8")
            except OSError as exc:
                log.debug("remote desktop: could not record the permission request (%s)", exc)
    log.warning("remote desktop: asking macOS for the %s permission (once in %s)", kind, version)
    try:
        (ask or request)(kind)
    except Exception as exc:
        log.warning("remote desktop: could not ask macOS for the %s permission (%s)", kind, exc)
    return True


def request(kind: str = "all") -> str:
    """Show macOS's own request for ``kind`` ("screen", "accessibility", "all"): through the desktop app
    ("app": the dialog and the 系统设置 entry are the app's), else from this process ("core"); "" when
    nothing could ask. macOS shows the screen-recording dialog only once per app; afterwards the request
    just makes sure Agent Nexus is listed in the pane."""
    from . import desktop
    if desktop.desktop_app() is not None and desktop.run_verb(f"--mac-permissions={REQUEST_VERBS[kind]}"):
        return "app"
    asked = False
    if kind in ("screen", "all") and screen_permission() is False:
        ask = _lib(CORE_GRAPHICS).CGRequestScreenCaptureAccess
        ask.argtypes, ask.restype = [], ctypes.c_bool
        ask()
        asked = True
    if kind in ("accessibility", "all") and accessibility_permission() is False:
        _accessibility_prompt()
        asked = True
    return "core" if asked else ""


def _accessibility_prompt() -> None:
    """``AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: true})``: macOS's 辅助功能 dialog."""
    cf, ax = _lib(CORE_FOUNDATION), _lib(APP_SERVICES)
    key = ctypes.c_void_p.in_dll(ax, "kAXTrustedCheckOptionPrompt")
    true = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")
    keys, values = (ctypes.c_void_p * 1)(key.value), (ctypes.c_void_p * 1)(true.value)
    cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long,
                                      ctypes.c_void_p, ctypes.c_void_p]
    cf.CFDictionaryCreate.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    options = cf.CFDictionaryCreate(None, keys, values, 1,
                                    ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
                                    ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
    try:
        ax.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
        ax.AXIsProcessTrustedWithOptions.restype = ctypes.c_ubyte
        ax.AXIsProcessTrustedWithOptions(options)
    finally:
        if options:
            cf.CFRelease(options)


def open_pane(kind: str) -> bool:
    """Open 系统设置 at the 屏幕录制 / 辅助功能 list (``open`` with the pane's URL)."""
    try:
        subprocess.Popen(["open", PANES[kind]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- capture

class CGRect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double), ("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


#: CGImage bitmap info: the byte order mask and 32-bit little endian; alpha info "first" (A in the high
#: byte: B, G, R, A in memory) -- what a display image is, and what the session takes
BYTE_ORDER_MASK, BYTE_ORDER_32_LITTLE = 0x7000, 0x2000
ALPHA_FIRST = frozenset({2, 4, 6})  # premultiplied first, first, none-skip-first


class Quartz:
    """The CoreGraphics calls :class:`MacScreen` makes, with Python values (a fake in tests)."""

    def __init__(self):
        cg = self.cg = _lib(CORE_GRAPHICS)
        cf = _lib(CORE_FOUNDATION)
        p, size, u32 = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32
        for name, args, result in (
            ("CGMainDisplayID", [], u32), ("CGDisplayBounds", [u32], CGRect),
            ("CGDisplayCopyDisplayMode", [u32], p), ("CGDisplayModeGetPixelWidth", [p], size),
            ("CGDisplayModeGetPixelHeight", [p], size), ("CGDisplayModeGetRefreshRate", [p], ctypes.c_double),
            ("CGDisplayModeRelease", [p], None), ("CGDisplayCreateImage", [u32], p),
            ("CGImageGetWidth", [p], size), ("CGImageGetHeight", [p], size), ("CGImageGetBytesPerRow", [p], size),
            ("CGImageGetBitsPerPixel", [p], size), ("CGImageGetBitmapInfo", [p], u32),
            ("CGImageGetDataProvider", [p], p), ("CGDataProviderCopyData", [p], p),
        ):
            function = getattr(cg, name)
            function.argtypes, function.restype = args, result
        for name, args, result in (("CFDataGetBytePtr", [p], p), ("CFDataGetLength", [p], ctypes.c_long),
                                   ("CFRelease", [p], None)):
            function = getattr(cf, name)
            function.argtypes, function.restype = args, result
        self.cf = cf

    def main_display(self) -> int:
        return self.cg.CGMainDisplayID()

    def bounds(self, display: int) -> tuple[float, float, float, float]:
        """The display in the global coordinate space (points; what CGEvent positions use)."""
        rect = self.cg.CGDisplayBounds(display)
        return rect.x, rect.y, rect.width, rect.height

    def mode(self, display: int) -> tuple[int, int, float]:
        """(pixel width, pixel height, refresh rate; 0 when the panel does not say)."""
        mode = self.cg.CGDisplayCopyDisplayMode(display)
        if not mode:
            return 0, 0, 0.0
        try:
            return (int(self.cg.CGDisplayModeGetPixelWidth(mode)), int(self.cg.CGDisplayModeGetPixelHeight(mode)),
                    float(self.cg.CGDisplayModeGetRefreshRate(mode)))
        finally:
            self.cg.CGDisplayModeRelease(mode)

    def capture(self, display: int) -> tuple[bytes, tuple[int, int]]:
        """``CGDisplayCreateImage``: the display in pixels (a Retina panel's full resolution), as BGRA rows
        of exactly ``width * 4`` bytes."""
        cg, cf = self.cg, self.cf
        image = cg.CGDisplayCreateImage(display)
        if not image:
            raise OSError("CGDisplayCreateImage returned no image")
        data = None
        try:
            width, height = int(cg.CGImageGetWidth(image)), int(cg.CGImageGetHeight(image))
            info, bits = int(cg.CGImageGetBitmapInfo(image)), int(cg.CGImageGetBitsPerPixel(image))
            if bits != 32 or info & BYTE_ORDER_MASK != BYTE_ORDER_32_LITTLE or info & 0x1F not in ALPHA_FIRST:
                raise OSError(f"unsupported display pixel format ({bits} bpp, bitmap info {info:#x})")
            stride = int(cg.CGImageGetBytesPerRow(image))
            data = cg.CGDataProviderCopyData(cg.CGImageGetDataProvider(image))
            if not data:
                raise OSError("the display image has no data")
            raw = ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))
        finally:
            if data:
                cf.CFRelease(data)
            cf.CFRelease(image)
        return unpad(raw, width, height, stride), (width, height)


def unpad(raw: bytes, width: int, height: int, stride: int) -> bytes:
    """Rows of ``stride`` bytes (CoreGraphics aligns them) -> rows of exactly ``width * 4``."""
    row = width * 4
    if stride == row:
        return raw[:row * height] if len(raw) > row * height else raw
    view = memoryview(raw)
    return b"".join(view[y * stride:y * stride + row] for y in range(height))


class MacScreen:
    """The main display, captured with ``CGDisplayCreateImage`` (vnc.Screen's interface; phase 1 of the
    plan -- ScreenCaptureKit, which also knows when nothing changed, is the next step).

    Points vs pixels: the picture is in pixels (``width``/``height``: what is encoded), while input
    goes in in points, the global display coordinates (``left``/``top``). ``point_scale`` is pixels per
    point (2.0 on a Retina panel), which :class:`MacInput` divides by. When this capture does not work
    here (an unsupported pixel format, no such function), the ``mss`` capture stands in at the nominal
    (point) resolution: ``point_scale`` then follows its size (1.0)."""

    def __init__(self, quartz=None):
        self.quartz = quartz if quartz is not None else Quartz()
        self.display = self.quartz.main_display()
        self.fallback = None
        self._bounds()
        _, _, hz = self.quartz.mode(self.display)
        self.refresh_hz = int(round(hz)) if 1 < hz <= 1000 else DEFAULT_REFRESH_HZ
        try:
            _, size = self.quartz.capture(self.display)
        except Exception as exc:
            from .vnc import Screen
            log.warning("remote desktop: CGDisplayCreateImage does not work here (%s); using mss", exc)
            self.fallback = Screen()
            _, size, *_ = self.fallback.grab_raw()
        self._size(size)
        #: frames of this session checked for one flat colour (a warning, not a refusal: a sleeping
        #: panel is black too)
        self.flat_frames = 0
        self.cursor_known = None

    def _bounds(self) -> None:
        x, y, width, height = self.quartz.bounds(self.display)
        self.left, self.top = int(x), int(y)
        self.points = (max(1.0, float(width)), max(1.0, float(height)))

    def _size(self, size) -> None:
        self.width, self.height = int(size[0]), int(size[1])
        self.point_scale = self.width / self.points[0]

    def grab_raw(self):
        if self.fallback is not None:
            raw, size, *_ = self.fallback.grab_raw()
        else:
            raw, size = self.quartz.capture(self.display)
        if tuple(size) != (self.width, self.height):  # a new resolution: points and scale change with it
            self._bounds()
            self._size(size)
        if self.flat_frames < FLAT_FRAMES:
            self.flat_frames = self.flat_frames + 1 if flat(raw, size) else FLAT_FRAMES + 1
            if self.flat_frames == FLAT_FRAMES:
                log.warning("remote desktop: the first %d frames are one flat colour (macOS withholding the "
                            "picture -- 屏幕录制 -- or a sleeping display)", FLAT_FRAMES)
        return raw, size, None

    def grab(self):
        from PIL import Image
        raw, size, _ = self.grab_raw()
        return Image.frombytes("RGB", size, raw, "raw", "BGRX")

    def close(self) -> None:
        if self.fallback is not None:
            self.fallback.close()

    def cursor(self, known=None):
        """(key, (hot_x, hot_y), RGBA image in capture pixels) of the system pointer, from
        ``NSCursor.currentSystemCursor`` (AppKit, when pyobjc is there); None without it."""
        try:
            from AppKit import NSCursor  # pyobjc-framework-Cocoa (pystray's dependency on macOS)
        except Exception:
            return None
        try:
            current = NSCursor.currentSystemCursor()
            if current is None:
                return None
            image, hot = current.image(), current.hotSpot()
            tiff = bytes(image.TIFFRepresentation())
            key = hash((tiff, hot.x, hot.y))
            if key == known:
                return key, None, None
            import io
            from PIL import Image
            picture = Image.open(io.BytesIO(tiff))
            picture.load()
            picture = picture.convert("RGBA")
            points = image.size()
            size = (max(1, round(points.width * self.point_scale)), max(1, round(points.height * self.point_scale)))
            if picture.size != size:
                picture = picture.resize(size, Image.LANCZOS)
            return key, (min(size[0] - 1, round(hot.x * self.point_scale)),
                         min(size[1] - 1, round(hot.y * self.point_scale))), picture
        except Exception:
            return None


# --------------------------------------------------------------------------- input

#: CGEventType / CGMouseButton / fields / flags (CGEventTypes.h)
MOUSE_MOVED = 5
LEFT, RIGHT, CENTER = 0, 1, 2
DOWN = {LEFT: 1, RIGHT: 3, CENTER: 25}
UP = {LEFT: 2, RIGHT: 4, CENTER: 26}
DRAGGED = {LEFT: 6, RIGHT: 7, CENTER: 27}
CLICK_STATE = 1  # kCGMouseEventClickState
HID_EVENT_TAP = 0  # kCGHIDEventTap
SCROLL_LINE = 1  # kCGScrollEventUnitLine
FLAG_CAPS, FLAG_SHIFT, FLAG_CONTROL, FLAG_OPTION, FLAG_COMMAND = 0x10000, 0x20000, 0x40000, 0x80000, 0x100000
#: RFB button bits -> CGMouseButton (RFB: 1 left, 2 middle, 4 right)
BUTTONS = ((1, LEFT), (4, RIGHT), (2, CENTER))
#: a second press within this long and this close (points) is a double click (macOS' default interval)
DOUBLE_CLICK_S = 0.5
DOUBLE_CLICK_POINTS = 4.0
#: lines per wheel notch (Windows scrolls 3 lines a notch too)
WHEEL_LINES = 3

#: X11 keysym -> macOS virtual key code (kVK_*, Events.h) for the keys that are not characters
KEYSYM_KVK = {
    0xFF08: 0x33, 0xFF09: 0x30, 0xFF0D: 0x24, 0xFF1B: 0x35, 0xFFFF: 0x75, 0xFF50: 0x73, 0xFF51: 0x7B,
    0xFF52: 0x7E, 0xFF53: 0x7C, 0xFF54: 0x7D, 0xFF55: 0x74, 0xFF56: 0x79, 0xFF57: 0x77, 0xFF63: 0x72,
    0x20: 0x31, 0xFF8D: 0x4C, 0xFF7F: 0x47, 0xFFAA: 0x43, 0xFFAB: 0x45, 0xFFAD: 0x4E, 0xFFAE: 0x41,
    0xFFAF: 0x4B, 0xFFBD: 0x51,
    **{0xFFB0 + n: code for n, code in enumerate((0x52, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5B, 0x5C))},
    # F1..F20
    **{0xFFBE + n: code for n, code in enumerate((0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D,
                                                  0x67, 0x6F, 0x69, 0x6B, 0x71, 0x6A, 0x40, 0x4F, 0x50, 0x5A))},
}
#: modifier keysyms -> (kVK, flag). A PC keyboard's keys land where a Mac user expects them on one:
#: Ctrl is Control, Alt is Option, the Windows key is Command.
MODIFIERS = {
    0xFFE1: (0x38, FLAG_SHIFT), 0xFFE2: (0x3C, FLAG_SHIFT), 0xFFE3: (0x3B, FLAG_CONTROL), 0xFFE4: (0x3E, FLAG_CONTROL),
    0xFFE7: (0x3A, FLAG_OPTION), 0xFFE8: (0x3D, FLAG_OPTION), 0xFFE9: (0x3A, FLAG_OPTION), 0xFFEA: (0x3D, FLAG_OPTION),
    0xFE03: (0x3D, FLAG_OPTION), 0xFFEB: (0x37, FLAG_COMMAND), 0xFFEC: (0x36, FLAG_COMMAND),
    0xFFE5: (0x39, FLAG_CAPS),
}
#: US (ANSI) layout: character -> kVK; shifted symbols use their key (the viewer sends Shift itself)
ANSI = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09,
    "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14,
    "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E,
    "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23, "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29,
    "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F, "`": 0x32,
}
SHIFTED = dict(zip('!@#$%^&*()_+{}|:"<>?~', "1234567890-=[]\\;',./`"))


def keysym_key(keysym: int) -> int | None:
    """The virtual key code for a keysym (special keys, then the US layout's characters), or None: the
    character goes in as text (:meth:`MacInput.key`)."""
    if keysym in KEYSYM_KVK:
        return KEYSYM_KVK[keysym]
    if 0x21 <= keysym <= 0x7E:
        char = chr(keysym).lower()
        return ANSI.get(SHIFTED.get(char, char))
    return None


def keysym_text(keysym: int) -> str | None:
    """The character a keysym stands for (Latin-1 keysyms and the 0x01000000 + code point range)."""
    if 0x20 <= keysym <= 0xFF:
        return chr(keysym)
    if 0x01000000 <= keysym <= 0x0110FFFF:
        return chr(keysym - 0x01000000)
    return None


class Events:
    """The CGEvent calls :class:`MacInput` makes (a fake in tests). Each event is posted at the HID tap
    with the modifier flags held, then released."""

    def __init__(self):
        cg, cf = _lib(CORE_GRAPHICS), _lib(CORE_FOUNDATION)
        p = ctypes.c_void_p
        for name, args, result in (
            ("CGEventCreateMouseEvent", [p, ctypes.c_uint32, CGPoint, ctypes.c_uint32], p),
            ("CGEventCreateScrollWheelEvent2", [p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32,
                                                ctypes.c_int32], p),
            ("CGEventCreateKeyboardEvent", [p, ctypes.c_uint16, ctypes.c_bool], p),
            ("CGEventKeyboardSetUnicodeString", [p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)], None),
            ("CGEventSetFlags", [p, ctypes.c_uint64], None),
            ("CGEventSetIntegerValueField", [p, ctypes.c_uint32, ctypes.c_int64], None),
            ("CGEventPost", [ctypes.c_uint32, p], None),
        ):
            function = getattr(cg, name)
            function.argtypes, function.restype = args, result
        cf.CFRelease.argtypes, cf.CFRelease.restype = [p], None
        self.cg, self.cf = cg, cf

    def _post(self, event, flags: int) -> None:
        if not event:
            return
        try:
            self.cg.CGEventSetFlags(event, flags)
            self.cg.CGEventPost(HID_EVENT_TAP, event)
        finally:
            self.cf.CFRelease(event)

    def mouse(self, kind: int, x: float, y: float, button: int, flags: int, clicks: int = 0) -> None:
        event = self.cg.CGEventCreateMouseEvent(None, kind, CGPoint(x, y), button)
        if event and clicks:
            self.cg.CGEventSetIntegerValueField(event, CLICK_STATE, clicks)
        self._post(event, flags)

    def scroll(self, vertical: int, horizontal: int, flags: int) -> None:
        self._post(self.cg.CGEventCreateScrollWheelEvent2(None, SCROLL_LINE, 2, vertical, horizontal, 0), flags)

    def key(self, code: int, down: bool, flags: int, text: str | None = None) -> None:
        event = self.cg.CGEventCreateKeyboardEvent(None, code, down)
        if event and text:
            units = text.encode("utf-16-le")
            array = (ctypes.c_uint16 * (len(units) // 2)).from_buffer_copy(units)
            self.cg.CGEventKeyboardSetUnicodeString(event, len(array), array)
        self._post(event, flags)


class MacInput:
    """Mouse and keys through Quartz events (``CGEventPost``), the macOS counterpart of
    ``vnc.WindowsInput``. Positions come in capture pixels and go out in points: ``left/top +
    pixel / point_scale`` of the screen it was made for. It does not open without the 辅助功能
    permission (macOS would drop every event): the session is view-only, and macOS is asked once."""

    def __init__(self, screen, events=None):
        if events is None:
            if accessibility_permission() is False:
                request_once("accessibility")
                raise PermissionError(ACCESSIBILITY_WHY)
            events = Events()
        self.events = events
        self.screen = screen
        self.buttons = 0
        self.flags = 0
        self.position: tuple[float, float] | None = None
        #: per button: (time of the last press, its click count, where)
        self.presses: dict[int, tuple[float, int, tuple[float, float]]] = {}

    def point(self, x: int, y: int) -> tuple[float, float]:
        scale = getattr(self.screen, "point_scale", 1.0) or 1.0
        return self.screen.left + x / scale, self.screen.top + y / scale

    def _clicks(self, button: int, where: tuple[float, float]) -> int:
        now = time.monotonic()
        last = self.presses.get(button)
        count = 1
        if last is not None and now - last[0] <= DOUBLE_CLICK_S and math.dist(last[2], where) <= DOUBLE_CLICK_POINTS:
            count = last[1] + 1
        self.presses[button] = (now, count, where)
        return count

    def pointer(self, mask: int, x: int, y: int) -> None:
        where = self.point(x, y)
        held = [button for bit, button in BUTTONS if self.buttons & bit]
        if where != self.position:
            # a move with a button held is a drag (of the first one held), else a plain move
            kind, button = (DRAGGED[held[0]], held[0]) if held else (MOUSE_MOVED, LEFT)
            self.events.mouse(kind, *where, button, self.flags)
            self.position = where
        for bit, button in BUTTONS:
            if (mask & bit) != (self.buttons & bit):
                if mask & bit:
                    self.events.mouse(DOWN[button], *where, button, self.flags, self._clicks(button, where))
                else:
                    clicks = self.presses.get(button, (0, 1, where))[1]
                    self.events.mouse(UP[button], *where, button, self.flags, clicks)
        # wheel: RFB buttons 4/5 (up/down) and 6/7 (left/right), one press per notch
        for bit, vertical, horizontal in ((8, WHEEL_LINES, 0), (16, -WHEEL_LINES, 0),
                                          (32, 0, WHEEL_LINES), (64, 0, -WHEEL_LINES)):
            if mask & bit and not self.buttons & bit:
                self.events.scroll(vertical, horizontal, self.flags)
        self.buttons = mask

    def key(self, down: bool, keysym: int) -> None:
        modifier = MODIFIERS.get(keysym)
        if modifier is not None:
            code, flag = modifier
            if flag == FLAG_CAPS:
                if down:
                    self.flags ^= FLAG_CAPS
            elif down:
                self.flags |= flag
            else:
                self.flags &= ~flag
            self.events.key(code, down, self.flags)
            return
        code = keysym_key(keysym)
        if code is not None:
            self.events.key(code, down, self.flags)
            return
        text = keysym_text(keysym)
        if text is not None:  # not on the US layout (é, 中...): typed as text
            self.events.key(0, down, self.flags, text)
