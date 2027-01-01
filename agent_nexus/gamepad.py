"""The viewer's game pads at this computer (docs/design.md §22.13): virtual Xbox 360 pads, which games take for real ones.

Windows has them from the ViGEmBus driver, when that is installed. On Linux uinput makes them, for root alone: under the
system service the login's session helper has the core make them (``core``, session_helper.py). On macOS nobody can make
one without Apple's leave.
"""
from __future__ import annotations

import ctypes
import functools
import logging
import os
import struct
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("agent_nexus.desktop")
#: pads of one viewer: as many as XInput knows
MOST = 4
#: a pad's state as XInput has it: buttons, left and right trigger, left stick x and y (up is more), right stick x and y
STATE = struct.Struct("<HBBhhhh")
RESTING = (0, 0, 0, 0, 0, 0, 0)
Rumble = Callable[[int, int], None]


def offered() -> str:
    """"yes", "driver" (it is missing) or "no"."""
    if sys.platform == "win32":
        return "yes" if _vigem_bus() else "driver"
    return "yes" if core.tell is not None or sys.platform == "linux" and os.access("/dev/uinput", os.W_OK) else "no"


class Pads:
    """One viewer's. Making one takes a moment: all is done in order on a thread of their own."""

    def __init__(self, rumble: Callable[[int, int, int], None] = lambda index, strong, weak: None) -> None:
        #: ``rumble(index, strong, weak)``, 0 to 255, on a thread
        self.rumble = rumble
        self.pads: dict = {}
        self.thread: ThreadPoolExecutor | None = None

    def set(self, index: object, state: object) -> None:
        """What the viewer says of pad ``index``; a state of None: it is gone."""
        if type(index) is not int or not 0 <= index < MOST:
            return
        if state is not None:
            try:
                STATE.pack(*state)
            except (TypeError, struct.error):
                return
        if self.thread is None:
            self.thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pads")
        self.thread.submit(self._set, index, state)

    def _set(self, index: int, state: tuple | None) -> None:
        try:
            if state is None:
                if (pad := self.pads.pop(index, None)) is not None:
                    pad.close()
                return
            if index not in self.pads:
                self.pads[index] = None  # one that cannot be made is not tried again and again
                self.pads[index] = _make(functools.partial(self.rumble, index))
            if self.pads[index] is not None:
                self.pads[index].set(state)
        except Exception as exc:
            log.warning("remote desktop: game pad %d: %s", index + 1, exc)

    def rest(self) -> None:
        """Nothing pressed on any of them."""
        for index in list(self.pads):
            self.set(index, RESTING)

    def close(self) -> None:
        for index in list(self.pads):
            self.set(index, None)
        if self.thread is not None:
            self.thread.shutdown(wait=False)


class Core:
    """In a session helper: ``tell(index, state)`` has the core make the pad, which said that it can. The pads of all
    viewers of this login are one viewer's there."""

    def __init__(self) -> None:
        self.tell: Callable[[int, tuple | None], None] | None = None
        self.used: set[int] = set()


core = Core()


class _CorePad:
    def __init__(self, rumble: Rumble) -> None:
        self.index = min(set(range(MOST)) - core.used)
        core.used.add(self.index)

    def set(self, state) -> None:
        if core.tell is not None:
            core.tell(self.index, state)

    def close(self) -> None:
        self.set(None)
        core.used.discard(self.index)


def _make(rumble: Rumble):
    return (_CorePad if core.tell is not None else _ViGEmPad if sys.platform == "win32" else _UinputPad)(rumble)


# --------------------------------------------------------------------------- Windows: ViGEmBus

def _vigem_bus() -> str:
    """The driver's device, "" when it is not installed."""
    from .vnc_dxgi import _guid
    guid, size = _guid("96e42b22-f5e9-42f8-b043-ed0f932f014f"), ctypes.c_ulong()
    config = ctypes.WinDLL("cfgmgr32")
    config.CM_Get_Device_Interface_List_SizeW(ctypes.byref(size), ctypes.byref(guid), None, 0)
    paths = ctypes.create_unicode_buffer(max(1, size.value))
    config.CM_Get_Device_Interface_ListW(ctypes.byref(guid), None, paths, size, 0)
    return paths.value


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p), ("Offset", ctypes.c_uint64), ("hEvent", ctypes.c_void_p)]


class _ViGEmPad:
    """A handle of the driver's with one pad: closing it unplugs the pad."""
    WRITE, READ_WRITE = 2, 3
    PLUG_IN, CHECK_VERSION, READY, NOTIFICATION, REPORT = 0x801, 0x803, 0x804, 0xA01, 0xA02

    def __init__(self, rumble: Rumble) -> None:
        self.rumble = rumble
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateFileW.restype = self.kernel.CreateEventW.restype = ctypes.c_void_p
        for name in ("DeviceIoControl", "GetOverlappedResult", "CloseHandle", "CancelIoEx"):
            getattr(self.kernel, name).argtypes = {
                "DeviceIoControl": [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p],
                "GetOverlappedResult": [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int],
                "CloseHandle": [ctypes.c_void_p], "CancelIoEx": [ctypes.c_void_p, ctypes.c_void_p]}[name]
        read_write, shared, existing, overlapped = 0xC0000000, 3, 3, 0x40000000
        self.bus = self.kernel.CreateFileW(_vigem_bus(), read_write, shared, None, existing, overlapped, None)
        if self.bus == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self._ask(self.CHECK_VERSION, struct.pack("<I", 1))
            for self.serial in range(1, 1000):  # the first one that is free
                try:
                    self._ask(self.PLUG_IN, struct.pack("<IIHH", self.serial, 0, 0x045E, 0x028E))
                    break
                except OSError:
                    if self.serial == 999:
                        raise
            self._ask(self.READY, struct.pack("<I", self.serial))
        except OSError:
            self.kernel.CloseHandle(self.bus)
            raise
        threading.Thread(target=self._listen, name="pad-rumble", daemon=True).start()

    def _ask(self, what: int, data: bytes, access: int = WRITE) -> bytes:
        """One request (a structure that begins with its size) and its answer."""
        buffer = ctypes.create_string_buffer(struct.pack("<I", 4 + len(data)) + data, 4 + len(data))
        done, size = _Overlapped(hEvent=self.kernel.CreateEventW(None, True, False, None)), ctypes.c_ulong()
        try:
            code = 0x2A << 16 | access << 14 | what << 2
            if not self.kernel.DeviceIoControl(self.bus, code, buffer, len(buffer), buffer, len(buffer), None, ctypes.byref(done)) \
                    and ctypes.get_last_error() != 997:  # ERROR_IO_PENDING
                raise ctypes.WinError(ctypes.get_last_error())
            if not self.kernel.GetOverlappedResult(self.bus, ctypes.byref(done), ctypes.byref(size), True):
                raise ctypes.WinError(ctypes.get_last_error())
            return buffer.raw[4:]
        finally:
            self.kernel.CloseHandle(done.hEvent)

    def _listen(self) -> None:
        """What games have the pad's motors do; ends when the handle is closed."""
        try:
            while True:
                strong, weak = self._ask(self.NOTIFICATION, struct.pack("<IBBBx", self.serial, 0, 0, 0), self.READ_WRITE)[4:6]
                self.rumble(strong, weak)
        except OSError:
            pass

    def set(self, state) -> None:
        self._ask(self.REPORT, struct.pack("<I", self.serial) + STATE.pack(*state))

    def close(self) -> None:
        self.kernel.CancelIoEx(self.bus, None)
        self.kernel.CloseHandle(self.bus)


# --------------------------------------------------------------------------- Linux: uinput

class _UinputPad:
    """As the kernel's xpad driver shows an Xbox 360 pad."""
    SYN, KEY, ABS = 0, 1, 3
    #: XInput's button bits and the keys: start, back, stick clicks, shoulders, guide, A, B, X, Y
    KEYS = ((0x10, 0x13B), (0x20, 0x13A), (0x40, 0x13D), (0x80, 0x13E), (0x100, 0x136), (0x200, 0x137), (0x400, 0x13C),
            (0x1000, 0x130), (0x2000, 0x131), (0x4000, 0x133), (0x8000, 0x134))
    #: axis, least, most, noise, dead zone: the triggers, the sticks, the d-pad
    AXES = ((2, 0, 255, 0, 0), (5, 0, 255, 0, 0), *((code, -32768, 32767, 16, 128) for code in (0, 1, 3, 4)), (16, -1, 1, 0, 0), (17, -1, 1, 0, 0))

    def __init__(self, rumble: Rumble) -> None:
        import fcntl
        self.was: dict = {}
        self.device = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            for request, values in ((0x40045564, (self.KEY, self.ABS)), (0x40045565, [key for _, key in self.KEYS])):  # UI_SET_EVBIT, UI_SET_KEYBIT
                for value in values:
                    fcntl.ioctl(self.device, request, value)
            for code, least, most, fuzz, flat in self.AXES:  # UI_ABS_SETUP
                fcntl.ioctl(self.device, 0x401C5504, struct.pack("<Hxx6i", code, 0, least, most, fuzz, flat, 0))
            usb, version = 3, 0x110
            fcntl.ioctl(self.device, 0x405C5503, struct.pack("<4H80sI", usb, 0x045E, 0x028E, version, b"Microsoft X-Box 360 pad", 0))  # UI_DEV_SETUP
            fcntl.ioctl(self.device, 0x5501)  # UI_DEV_CREATE
        except OSError:
            os.close(self.device)
            raise

    def set(self, state) -> None:
        buttons, left, right, lx, ly, rx, ry = state
        now = {(self.KEY, key): int(bool(buttons & bit)) for bit, key in self.KEYS}
        up, down, west, east = (buttons >> bit & 1 for bit in range(4))
        for code, value in ((2, left), (5, right), (0, lx), (1, ~ly), (3, rx), (4, ~ry), (16, east - west), (17, down - up)):  # a stick's down is more
            now[self.ABS, code] = value
        events = [(*what, value) for what, value in now.items() if self.was.get(what) != value]
        self.was = now
        if events:
            os.write(self.device, b"".join(struct.pack("@llHHi", 0, 0, *event) for event in (*events, (self.SYN, 0, 0))))

    def close(self) -> None:
        os.close(self.device)  # the device goes with it
