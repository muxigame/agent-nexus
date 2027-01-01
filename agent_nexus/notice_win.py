"""The notice's window on Windows (notice.py): a layered window above the others that never takes the focus.

The person at the computer is heard through raw input, which Windows posts here after the fact: unlike a low-level hook
it holds up nobody's mouse. What Agent Nexus itself sends in carries vnc.INJECTED. (The handle of the device is no sign:
it is empty for a precision touchpad too.)
"""
from __future__ import annotations

import ctypes
import math
from ctypes import wintypes as w

from PIL import Image, ImageChops

from .notice import MARGIN, TICK_S, Pill
from .vnc import INJECTED

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
EX_STYLE = 0x80000 | 0x8 | 0x80 | 0x08000000  # LAYERED | TOPMOST | TOOLWINDOW | NOACTIVATE
WM_DESTROY, WM_CLOSE, WM_MOUSEACTIVATE, WM_NCLBUTTONDOWN, WM_INPUT, WM_TIMER = 0x2, 0x10, 0x21, 0xA1, 0xFF, 0x113
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSELEAVE = 0x200, 0x201, 0x202, 0x2A3
RIM_MOUSE, RIM_KEYBOARD = 0, 1


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", w.UINT), ("proc", WNDPROC), ("cls", ctypes.c_int), ("wnd", ctypes.c_int),
                ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE), ("brush", w.HBRUSH),
                ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("width", w.LONG), ("height", w.LONG), ("planes", w.WORD), ("bits", w.WORD),
                ("rest", w.DWORD * 6)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("op", ctypes.c_byte), ("flags", ctypes.c_byte), ("alpha", ctypes.c_ubyte), ("format", ctypes.c_byte)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("hwnd", w.HWND), ("hover", w.DWORD)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("page", w.USHORT), ("usage", w.USHORT), ("flags", w.DWORD), ("target", w.HWND)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("size", w.DWORD), ("device", w.HANDLE), ("wparam", w.WPARAM)]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [("flags", w.USHORT), ("buttons", w.ULONG), ("raw", w.ULONG), ("x", w.LONG), ("y", w.LONG), ("extra", w.ULONG)]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [("code", w.USHORT), ("flags", w.USHORT), ("reserved", w.USHORT), ("key", w.USHORT), ("message", w.UINT),
                ("extra", w.ULONG)]


class RAWINPUT(ctypes.Structure):
    class _Data(ctypes.Union):
        _fields_ = [("mouse", RAWMOUSE), ("keyboard", RAWKEYBOARD)]
    _fields_ = [("header", RAWINPUTHEADER), ("data", _Data)]


def _api():
    user32, gdi32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32", use_last_error=True)
    for library, name, result, args in (
        (user32, "DefWindowProcW", LRESULT, (w.HWND, w.UINT, w.WPARAM, w.LPARAM)),
        (user32, "RegisterClassW", w.ATOM, (ctypes.POINTER(WNDCLASS),)),
        (user32, "CreateWindowExW", w.HWND, (w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, *(ctypes.c_int,) * 4, w.HWND, w.HMENU,
                                             w.HINSTANCE, w.LPVOID)),
        (user32, "LoadCursorW", w.HANDLE, (w.HINSTANCE, w.LPVOID)),
        (user32, "SendMessageW", LRESULT, (w.HWND, w.UINT, w.WPARAM, w.LPARAM)),
        (user32, "PostMessageW", w.BOOL, (w.HWND, w.UINT, w.WPARAM, w.LPARAM)),
        (user32, "SetTimer", ctypes.c_size_t, (w.HWND, ctypes.c_size_t, w.UINT, w.LPVOID)),
        (user32, "GetDC", w.HDC, (w.HWND,)),
        (user32, "ReleaseDC", ctypes.c_int, (w.HWND, w.HDC)),
        (user32, "GetWindowRect", w.BOOL, (w.HWND, ctypes.POINTER(w.RECT))),
        (user32, "SetWindowPos", w.BOOL, (w.HWND, w.HWND, *(ctypes.c_int,) * 4, w.UINT)),
        (user32, "ShowWindow", w.BOOL, (w.HWND, ctypes.c_int)),
        (user32, "UpdateLayeredWindow", w.BOOL, (w.HWND, w.HDC, ctypes.POINTER(w.POINT), ctypes.POINTER(w.SIZE), w.HDC,
                                                 ctypes.POINTER(w.POINT), w.DWORD, ctypes.POINTER(BLENDFUNCTION), w.DWORD)),
        (user32, "GetRawInputData", w.UINT, (w.LPARAM, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT), w.UINT)),
        (user32, "RegisterRawInputDevices", w.BOOL, (ctypes.POINTER(RAWINPUTDEVICE), w.UINT, w.UINT)),
        (gdi32, "CreateCompatibleDC", w.HDC, (w.HDC,)),
        (gdi32, "CreateDIBSection", w.HBITMAP, (w.HDC, ctypes.POINTER(BITMAPINFOHEADER), w.UINT,
                                                ctypes.POINTER(ctypes.c_void_p), w.HANDLE, w.DWORD)),
        (gdi32, "SelectObject", w.HGDIOBJ, (w.HDC, w.HGDIOBJ)),
        (gdi32, "DeleteObject", w.BOOL, (w.HGDIOBJ,)),
        (gdi32, "DeleteDC", w.BOOL, (w.HDC,)),
    ):
        function = getattr(library, name)
        function.restype, function.argtypes = result, args
    return user32, gdi32


class Window:
    def __init__(self, pill: Pill):
        self.pill = pill
        self.user32, self.gdi32 = _api()
        try:
            self.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per monitor, v2
            self.scale = self.user32.GetDpiForSystem() / 96
        except AttributeError:  # before Windows 10 1703
            self.scale = 1.0
        self.proc = WNDPROC(self._message)  # as long as the window
        instance = ctypes.WinDLL("kernel32").GetModuleHandleW
        instance.restype = w.HMODULE
        cls = WNDCLASS(0, self.proc, 0, 0, instance(None), None, self.user32.LoadCursorW(None, 32512), None, None,
                       "AgentNexusNotice")
        self.user32.RegisterClassW(ctypes.byref(cls))
        self.hwnd = self.user32.CreateWindowExW(EX_STYLE, cls.name, "Agent Nexus", 0x80000000, 0, 0, 1, 1, None, None,
                                                cls.instance, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self.area = None
        self.tracking = False
        #: where an absolute pointer (a virtual machine's, a touch screen's) was
        self.at: tuple[float, float] | None = None
        devices = (RAWINPUTDEVICE * 2)(*(RAWINPUTDEVICE(1, usage, 0x100, self.hwnd) for usage in (2, 6)))  # INPUTSINK
        if not self.user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(RAWINPUTDEVICE)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.user32.SetTimer(self.hwnd, 1, round(TICK_S * 1000), None)

    def _message(self, hwnd, message, wparam, lparam):
        if message == WM_INPUT:
            self._input(lparam)
        elif message == WM_TIMER:
            self._tick()
            return 0
        elif message == WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE
        elif message in (WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP):
            x = ctypes.c_short(lparam & 0xFFFF).value
            if message == WM_MOUSEMOVE:
                self.pill.at(x)
                if not self.tracking:
                    self.tracking = True
                    self.user32.TrackMouseEvent(ctypes.byref(TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), 2, hwnd, 0)))
            elif message == WM_LBUTTONUP:
                self.pill.click(x)
            elif not self.pill.on_button(x):
                self.user32.ReleaseCapture()
                self.user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, 2, 0)  # dragged by its caption, which is all of it
            return 0
        elif message == WM_MOUSELEAVE:
            self.tracking = False
            self.pill.at(None)
            return 0
        elif message == WM_DESTROY:
            self.user32.PostQuitMessage(0)
            return 0
        return self.user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _input(self, handle) -> None:
        raw, size = RAWINPUT(), w.UINT(ctypes.sizeof(RAWINPUT))
        got = self.user32.GetRawInputData(handle, 0x10000003, ctypes.byref(raw), ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
        if got in (0, 0xFFFFFFFF):
            return
        if raw.header.type == RIM_KEYBOARD:
            if raw.data.keyboard.extra != INJECTED:
                self.pill.used()
            return
        mouse = raw.data.mouse
        if raw.header.type != RIM_MOUSE or mouse.extra == INJECTED:
            self.at = None
        elif mouse.buttons:
            self.pill.used()
        elif mouse.flags & 1:  # an absolute place, in 65536ths of the screen
            at = (mouse.x * self.user32.GetSystemMetrics(0) / 65536, mouse.y * self.user32.GetSystemMetrics(1) / 65536)
            last, self.at = self.at, at
            self.pill.used(math.dist(last, at) if last else 0.0)
        else:
            self.pill.used(math.hypot(mouse.x, mouse.y))

    def _tick(self) -> None:
        area = w.RECT()
        self.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0)  # the work area of the main monitor
        area = (area.right, area.bottom)
        fresh = self.pill.tick()
        if not self.pill.visible:
            self.user32.ShowWindow(self.hwnd, 0)
            return
        if not fresh and area == self.area:
            return
        image = self.pill.image(self.scale)
        if area == self.area:  # where it is, or was dragged to: its right end stays
            old = w.RECT()
            self.user32.GetWindowRect(self.hwnd, ctypes.byref(old))
            right, bottom = old.right, old.bottom
        else:
            right, bottom = (edge - round(MARGIN * self.scale) for edge in area)
        self.area = area
        self._paint(image, right - image.width, bottom - image.height)
        self.user32.ShowWindow(self.hwnd, 4)  # without activating it
        self.user32.SetWindowPos(self.hwnd, w.HWND(-1), 0, 0, 0, 0, 0x13)  # topmost again; not its size, place or focus

    def _paint(self, image: Image.Image, x: int, y: int) -> None:
        red, green, blue, alpha = image.split()
        pixels = Image.merge("RGBA", (*(ImageChops.multiply(band, alpha) for band in (blue, green, red)), alpha)).tobytes()
        header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), image.width, -image.height, 1, 32)
        bits = ctypes.c_void_p()
        screen = self.user32.GetDC(None)
        memory = self.gdi32.CreateCompatibleDC(screen)
        bitmap = self.gdi32.CreateDIBSection(screen, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        try:
            ctypes.memmove(bits, pixels, len(pixels))
            old = self.gdi32.SelectObject(memory, bitmap)
            self.user32.UpdateLayeredWindow(self.hwnd, screen, ctypes.byref(w.POINT(x, y)), ctypes.byref(w.SIZE(*image.size)),
                                            memory, ctypes.byref(w.POINT(0, 0)), 0, ctypes.byref(BLENDFUNCTION(0, 0, 255, 1)), 2)
            self.gdi32.SelectObject(memory, old)
        finally:
            self.gdi32.DeleteObject(bitmap)
            self.gdi32.DeleteDC(memory)
            self.user32.ReleaseDC(None, screen)

    def run(self) -> None:
        message = w.MSG()
        while self.user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self.user32.DispatchMessageW(ctypes.byref(message))

    def close(self) -> None:
        self.user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
