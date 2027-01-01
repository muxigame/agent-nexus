"""Windows Desktop Duplication capture (DXGI 1.2) for the built-in VNC: :class:`DxgiScreen`.

GDI (``mss``: BitBlt + GetDIBits) copies a 2560x1440 screen in 40-110 ms on the CPU -- about 26 frames
a second at best, and every look at a still screen costs that much. Desktop Duplication hands over the
compositor's own surface on the GPU: ``AcquireNextFrame`` blocks until the desktop presents a new
frame (so it is both the "did anything change" answer and the frame clock -- no byte compare, no poll),
and the copy to a CPU-readable staging texture plus ``Map`` takes a few ms.

Pure ctypes (COM vtables called by index: no comtypes / pywin32 dependency); imported only on Windows
when a session opens a screen (``vnc.open_screen``), on the session's capture thread -- every call
here runs on that one thread (the D3D11 immediate context is not thread-safe, and the execution state
below is per thread).

Behaviour (the interface is :class:`agent_nexus.vnc.Screen`'s):

- the output is the primary monitor's (desktop coordinates at 0,0 -- where input
  coordinates start; the GDI fallback captures the same monitor), or the one showing the rectangle of the
  monitor the viewer chose (``rect``: vnc.list_screens, docs/design.md §22.6), on a real adapter: software adapters (Microsoft Basic Render) are skipped and, when a virtual
  display adapter (UU / GameViewer, IDDs) mirrors the primary, a known GPU vendor wins;
- ``wait_change(timeout)``: AcquireNextFrame; a frame that only moved the pointer does not count (the
  pointer is never in the picture) -- nor at a (re)open, where the first picture must come from a frame
  that presented one (a new duplication's surface before that can be black). ``grab_raw()`` reads the frame ``wait_change`` got, or takes
  whatever accumulated since (AcquireNextFrame(0)); ``changed`` comes from the frame info, never from
  comparing bytes. Rows are copied tight (``RowPitch`` may be wider than ``width * 4``);
- ``refresh_hz`` from the duplication's mode (``DXGI_OUTDUPL_DESC.ModeDesc.RefreshRate``);
- ``DXGI_ERROR_ACCESS_LOST`` (a mode change, a full-screen app, a desktop switch): the duplication is
  re-created at once on the same D3D11 device and output (``DuplicateOutput`` again: well under a ms;
  the whole stack -- factory, adapters, device, ~0.2 s -- only after DEVICE_REMOVED / RESET, a failure
  that is not passing, or DEVICE_REUSE_SECONDS of refusals); when that is refused (the secure desktop
  of UAC / the lock screen) the GDI capture of the same monitor serves meanwhile and duplication is
  tried again every RETRY_SECONDS. GDI cannot read the secure desktop either: then the last picture,
  unchanged (the session keeps this backend instead of re-opening one every 0.5 s);
- displays: for the session's lifetime ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)``
  keeps the machine awake, and ``ES_DISPLAY_REQUIRED`` the monitors -- the latter only until nobody has
  given any input (the viewer's or a local user's: ``GetLastInputInfo``) for DISPLAY_IDLE_SECONDS, so an
  unattended host's display timeout, screen saver and the lock that hangs off it still come; the next
  input asks for the display again. At connect (once per session: per capture thread) one zero-delta
  ``SendInput`` mouse move wakes monitors that are already off (a duplication of a sleeping display
  delivers nothing: a black screen). No first frame within FIRST_FRAME_TIMEOUT after connect: the GDI
  capture. While it serves, poll a new duplication without blocking on its first frame, with capped
  backoff if it keeps timing out. A slow wake must not pin the whole session to GDI. A
  rotated output or a system that cannot duplicate (no D3D11): the GDI capture for the session; an RDP
  session (``GetSystemMetrics(SM_REMOTESESSION)``: its display driver cannot be duplicated, or duplicates
  a black / stale surface) goes to GDI without trying;
- dirty rectangles: each acquired frame's ``GetFrameDirtyRects`` / ``GetFrameMoveRects`` (the move
  destinations) say what changed. A frame whose rectangles cover nothing counts as no change (like a
  pointer-only one); otherwise only those regions are copied to the staging texture
  (``CopySubresourceRegion``) and from it into the kept picture, instead of the whole screen each frame
  (:func:`merge_rects`: many or large regions -- the whole picture). ``dirty_box`` (after a grab) is their
  bounding box for the JPEG path (``()``: nothing changed, None: unknown -- the whole picture);
- on by default (``DEFAULT``); ``ANX_DESKTOP_CAPTURE=dxgi`` / ``gdi`` choose.
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import threading
import time
import uuid

log = logging.getLogger(__name__)

#: ``vnc.open_screen`` uses DxgiScreen on Windows without ANX_DESKTOP_CAPTURE=dxgi when True (the GDI
#: capture stays behind it for whatever cannot be duplicated: RDP, the secure desktop, no frame, rotation)
DEFAULT = True
#: dirty regions: more than this many (after merging) -- or covering more than MERGE_AREA of the picture --
#: are copied as the whole picture (one CopyResource beats dozens of small copies)
MAX_REGIONS = 32
MERGE_AREA = 0.6
#: GetSystemMetrics index: nonzero in a Remote Desktop session
SM_REMOTESESSION = 0x1000
#: no frame this long after the duplication opened (displays off and not waking, a protected
#: desktop): serve from GDI while waiting for DXGI
FIRST_FRAME_TIMEOUT = 0.5
#: after a re-created duplication (a mode change): its first frame, at most this long
REOPEN_FRAME_TIMEOUT = 0.15
#: in a temporary GDI fallback (UAC, lock screen): try duplicating again this often
RETRY_SECONDS = 2.0
#: the same "DXGI capture unavailable" reason is logged at most once in this long (DxgiScreen._pin)
PIN_LOG_SECONDS = 600.0
#: a dark display may return at any time; limit how often to rebuild its duplication
MAX_RETRY_SECONDS = 8.0
#: one wake input per capture thread (a session), and per this many seconds in the process at most
WAKE_INTERVAL = 30.0
#: a kept device whose duplication is refused (the secure desktop) is reused this long after it last
#: worked or was built; then the whole stack is rebuilt once (an output that went away for good)
DEVICE_REUSE_SECONDS = 60.0
#: no input at all (the viewer's or a local user's) this long: the display is no longer held on
DISPLAY_IDLE_SECONDS = 900.0
#: how often the capture thread looks at the input idle time
POWER_TICK = 5.0
#: GDI failing too (the secure desktop): a new GDI capture is tried this often meanwhile
GDI_RETRY_SECONDS = 0.5

# HRESULTs (as unsigned)
S_OK = 0
E_ACCESSDENIED = 0x80070005
DXGI_ERROR_INVALID_CALL = 0x887A0001
DXGI_ERROR_NOT_FOUND = 0x887A0002
DXGI_ERROR_UNSUPPORTED = 0x887A0004
DXGI_ERROR_DEVICE_REMOVED = 0x887A0005
DXGI_ERROR_DEVICE_RESET = 0x887A0007
DXGI_ERROR_NOT_CURRENTLY_AVAILABLE = 0x887A0022
DXGI_ERROR_ACCESS_LOST = 0x887A0026
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
DXGI_ERROR_SESSION_DISCONNECTED = 0x887A0028
#: failures that pass (a desktop switch, a mode change, another duplication for a moment): GDI
#: meanwhile, duplication again later. Anything else keeps the session on GDI.
TRANSIENT = frozenset({E_ACCESSDENIED, DXGI_ERROR_ACCESS_LOST, DXGI_ERROR_NOT_CURRENTLY_AVAILABLE,
                       DXGI_ERROR_SESSION_DISCONNECTED, DXGI_ERROR_DEVICE_REMOVED, DXGI_ERROR_DEVICE_RESET,
                       DXGI_ERROR_INVALID_CALL})
#: passing, but the D3D11 device is gone (or in doubt) with it: the next try builds the whole stack
NEW_DEVICE = frozenset({DXGI_ERROR_DEVICE_REMOVED, DXGI_ERROR_DEVICE_RESET, DXGI_ERROR_INVALID_CALL})

DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_ADAPTER_FLAG_SOFTWARE = 2
#: DXGI_MODE_ROTATION: UNSPECIFIED, IDENTITY -- the only ones read as is
UPRIGHT = (0, 1)
#: GPU vendors (PCI ids) preferred over a virtual display adapter showing the same desktop
GPU_VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x1022: "AMD", 0x8086: "Intel"}
#: Microsoft's Basic Render / Basic Display adapter
MICROSOFT_VENDOR = 0x1414

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


class DxgiError(OSError):
    """A failed DXGI / D3D11 call; ``hr`` is the HRESULT (unsigned)."""

    def __init__(self, hr: int, what: str):
        self.hr = hr & 0xFFFFFFFF
        super().__init__(f"{what} failed (0x{self.hr:08X})")

    @property
    def transient(self) -> bool:
        return self.hr in TRANSIENT


class NoFrame(RuntimeError):
    """The duplication opened but delivered no frame in time (displays off, a protected desktop)."""


def _check(hr: int, what: str) -> None:
    if hr < 0 or hr & 0x80000000:
        raise DxgiError(hr, what)


def is_permanent(exc: BaseException) -> bool:
    """A failure that keeps the session on GDI: anything that does not say it passes (no frame passes)."""
    return not isinstance(exc, NoFrame) and not getattr(exc, "transient", False)


def keeps_device(exc: BaseException) -> bool:
    """A failure after which the D3D11 device and output are reused for the next duplication."""
    return isinstance(exc, NoFrame) or (isinstance(exc, DxgiError) and exc.transient and exc.hr not in NEW_DEVICE)


# --------------------------------------------------------------------------- structures
# Explicitly sized types (LONG/UINT/BOOL are 32-bit on Windows whatever the C compiler's long is).
U32, I32, I64 = ctypes.c_uint32, ctypes.c_int32, ctypes.c_int64


class _RECT(ctypes.Structure):
    _fields_ = [("left", I32), ("top", I32), ("right", I32), ("bottom", I32)]


class _OUTPUT_DESC(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("DesktopCoordinates", _RECT), ("AttachedToDesktop", I32),
                ("Rotation", U32), ("Monitor", ctypes.c_void_p)]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", U32), ("HighPart", I32)]


class _ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", U32), ("DeviceId", U32), ("SubSysId", U32),
                ("Revision", U32), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", _LUID), ("Flags", U32)]


class _RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", U32), ("Denominator", U32)]


class _MODE_DESC(ctypes.Structure):
    _fields_ = [("Width", U32), ("Height", U32), ("RefreshRate", _RATIONAL), ("Format", U32),
                ("ScanlineOrdering", U32), ("Scaling", U32)]


class _OUTDUPL_DESC(ctypes.Structure):
    _fields_ = [("ModeDesc", _MODE_DESC), ("Rotation", U32), ("DesktopImageInSystemMemory", I32)]


class _POINTER_POSITION(ctypes.Structure):
    _fields_ = [("x", I32), ("y", I32), ("Visible", I32)]


class _FRAME_INFO(ctypes.Structure):
    _fields_ = [("LastPresentTime", I64), ("LastMouseUpdateTime", I64), ("AccumulatedFrames", U32),
                ("RectsCoalesced", I32), ("ProtectedContentMaskedOut", I32), ("PointerPosition", _POINTER_POSITION),
                ("TotalMetadataBufferSize", U32), ("PointerShapeBufferSize", U32)]


class _TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [("Width", U32), ("Height", U32), ("MipLevels", U32), ("ArraySize", U32), ("Format", U32),
                ("SampleCount", U32), ("SampleQuality", U32), ("Usage", U32), ("BindFlags", U32),
                ("CPUAccessFlags", U32), ("MiscFlags", U32)]


class _MOVE_RECT(ctypes.Structure):
    _fields_ = [("SourceX", I32), ("SourceY", I32), ("Destination", _RECT)]


class _BOX(ctypes.Structure):
    _fields_ = [("left", U32), ("top", U32), ("front", U32), ("right", U32), ("bottom", U32), ("back", U32)]


class _MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", U32), ("DepthPitch", U32)]


class _MAPPED_RECT(ctypes.Structure):
    _fields_ = [("Pitch", I32), ("pBits", ctypes.c_void_p)]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", U32), ("dwTime", U32)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", I32), ("dy", I32), ("mouseData", U32), ("dwFlags", U32), ("time", U32),
                ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    # MOUSEINPUT is the union's largest member: the size SendInput checks (40 bytes on 64-bit)
    _fields_ = [("type", U32), ("mi", _MOUSEINPUT)]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", U32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


IID_IDXGIFactory1 = "770aae78-f26f-4dba-a829-253c83d1b387"
IID_IDXGIOutput1 = "00cddea8-939b-4b83-a340-a685226666cc"
IID_ID3D11Texture2D = "6f15aaf2-d208-4e89-9ab4-489535d34f9c"

# vtable indices (IUnknown 0-2, IDXGIObject 3-6; checked against the SDK's C vtables)
QUERY_INTERFACE, RELEASE = 0, 2
FACTORY1_ENUM_ADAPTERS1 = 12
ADAPTER_ENUM_OUTPUTS, ADAPTER1_GET_DESC1 = 7, 10
OUTPUT_GET_DESC, OUTPUT1_DUPLICATE_OUTPUT = 7, 22
DUPL_GET_DESC, DUPL_ACQUIRE, DUPL_MAP, DUPL_UNMAP, DUPL_RELEASE_FRAME = 7, 8, 12, 13, 14
DUPL_GET_DIRTY_RECTS, DUPL_GET_MOVE_RECTS = 9, 10
DEVICE_CREATE_TEXTURE2D = 5
CONTEXT_MAP, CONTEXT_UNMAP, CONTEXT_COPY_SUBRESOURCE_REGION, CONTEXT_COPY_RESOURCE = 14, 15, 46, 47
TEXTURE2D_GET_DESC = 10

_PROTOTYPES: dict = {}
#: stdcall on Windows (the same as cdecl on x64); CFUNCTYPE elsewhere, where only tests' fake vtables run
_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


def _call(ptr, index: int, argtypes: tuple, *args, restype=ctypes.c_long):
    """Method ``index`` of the COM object at ``ptr`` (its vtable's ``index``-th entry), stdcall."""
    key = (restype, argtypes)
    proto = _PROTOTYPES.get(key)
    if proto is None:
        proto = _PROTOTYPES[key] = _FUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    ptr = getattr(ptr, "value", ptr)
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return proto(vtable[index])(ptr, *args)


def _release(ptr) -> None:
    ptr = getattr(ptr, "value", ptr)
    if ptr:
        with contextlib.suppress(Exception):
            _call(ptr, RELEASE, (), restype=ctypes.c_ulong)


def _query(ptr, iid: str):
    out = ctypes.c_void_p()
    _check(_call(ptr, QUERY_INTERFACE, (ctypes.c_void_p, ctypes.c_void_p), ctypes.byref(_guid(iid)),
                 ctypes.byref(out)), "QueryInterface")
    return out.value


def pick_output(outputs: list[dict], rect=None) -> dict | None:
    """The output to duplicate: the primary monitor's (attached, desktop rectangle at 0,0 -- where the input
    coordinates start), on a hardware adapter; a known GPU vendor
    over a virtual display adapter mirroring it (UU / GameViewer, indirect displays). Without a primary
    among them, the first attached output of a hardware adapter. Each output: ``rect`` (l, t, r, b),
    ``attached``, ``vendor``, ``flags`` (the adapter's).

    ``rect`` (left, top, width, height: the monitor the viewer chose, vnc.list_screens): the output
    showing exactly that rectangle, or None (that monitor is not duplicable: GDI captures it)."""
    usable = [o for o in outputs if o.get("attached") and not o.get("flags", 0) & DXGI_ADAPTER_FLAG_SOFTWARE
              and o.get("vendor") != MICROSOFT_VENDOR]
    if rect is not None:
        left, top, width, height = rect
        # exactly that rectangle; else the output at its origin (a list made at another DPI awareness, or
        # a mode change since, gives another size for the same monitor)
        usable = [o for o in usable if tuple(o["rect"]) == (left, top, left + width, top + height)] \
            or [o for o in usable if tuple(o["rect"][:2]) == (left, top)]
        return min(usable, key=lambda o: o.get("vendor") not in GPU_VENDORS) if usable else None
    primary = [o for o in usable if tuple(o["rect"][:2]) == (0, 0)] or usable
    if not primary:
        return None
    return min(primary, key=lambda o: o.get("vendor") not in GPU_VENDORS)  # stable: the first of the best


def merge_rects(rects, width: int, height: int, max_regions: int = MAX_REGIONS, area: float = MERGE_AREA):
    """The regions to copy for a frame's dirty and move rectangles ((l, t, r, b) each): clipped to the
    picture, empty ones dropped, one inside another dropped; [] when nothing is left (nothing changed);
    the whole picture when more than ``max_regions`` are left or they cover more than ``area`` of it."""
    clipped = []
    for left, top, right, bottom in rects:
        left, top, right, bottom = max(0, left), max(0, top), min(width, right), min(height, bottom)
        if right > left and bottom > top:
            clipped.append((left, top, right, bottom))
    clipped = list(dict.fromkeys(clipped))
    kept = [r for i, r in enumerate(clipped)
            if not any(j != i and o[0] <= r[0] and o[1] <= r[1] and o[2] >= r[2] and o[3] >= r[3]
                       and (o != r or j < i) for j, o in enumerate(clipped))]
    whole = [(0, 0, width, height)]
    if len(kept) > max_regions:
        return whole
    if sum((r[2] - r[0]) * (r[3] - r[1]) for r in kept) > area * width * height:
        return whole
    return kept


def bounding_box(regions):
    """The box around ``regions`` ((l, t, r, b) each); () for none."""
    if not regions:
        return ()
    return (min(r[0] for r in regions), min(r[1] for r in regions), max(r[2] for r in regions),
            max(r[3] for r in regions))


def copy_regions(target: bytearray, pointer: int, pitch: int, width: int, regions) -> None:
    """The ``regions`` of a mapped BGRA picture (rows ``pitch`` bytes apart at ``pointer``) into ``target``
    (the picture as tight rows, ``width * 4`` bytes each), in place."""
    row = width * 4
    buffer = (ctypes.c_char * len(target)).from_buffer(target)
    base = ctypes.addressof(buffer)
    for left, top, right, bottom in regions:
        span = (right - left) * 4
        for y in range(top, bottom):
            ctypes.memmove(base + y * row + left * 4, pointer + y * pitch + left * 4, span)
    del buffer


def remote_session(user32=None) -> bool:
    """Whether this is a Remote Desktop session (SM_REMOTESESSION): Desktop Duplication does not work there
    (DXGI_ERROR_UNSUPPORTED, or a black / stale surface from the RDP display driver). False when unknown."""
    try:
        if user32 is None:
            user32 = ctypes.WinDLL("user32")
        return bool(user32.GetSystemMetrics(SM_REMOTESESSION))
    except Exception:
        return False


def tight_rows(pointer: int, pitch: int, width: int, height: int):
    """The mapped picture's BGRA rows without their padding (``pitch`` may exceed ``width * 4``)."""
    row = width * 4
    if pitch == row:
        return ctypes.string_at(pointer, row * height)
    out = bytearray(row * height)
    target = (ctypes.c_char * len(out)).from_buffer(out)
    base = ctypes.addressof(target)
    for y in range(height):
        ctypes.memmove(base + y * row, pointer + y * pitch, row)
    return out


class Duplication:
    """The primary output's D3D11 device and its IDXGIOutputDuplication, with a staging texture.

    Built: the factory, the output (IDXGIOutput1) and a device on its adapter (~0.2 s), no duplication
    yet. ``duplicate()`` (re-)creates the duplication on them -- well under a ms, so after ACCESS_LOST
    or while the secure desktop refuses it nothing else is rebuilt -- and reads the output's rectangle
    and mode; ``unduplicate()`` lets go of it and keeps the device. ``acquire(ms) -> None | bool``:
    None on a timeout, else whether the frame presented a new desktop image (False: only the pointer
    moved); the frame stays held until ``release()``. ``regions`` -- the held frame's changed regions
    (:func:`merge_rects` of its dirty and move rectangles; None: unknown, the whole picture). ``read()``
    copies the held frame to CPU memory (tight BGRA rows): only ``regions`` of it into the kept picture
    when there is one of this size. ``left``/``top``/``width``/``height``, ``refresh_hz``, ``rotation``,
    ``vendor_id``, ``adapter``, ``output_name``. Windows only (tests drive it through fake vtables)."""

    #: (defaults for a Duplication built without __init__: the tests' fake COM layer)
    regions = None
    picture = None
    _handed = False

    def __init__(self, rect=None):
        #: the monitor to duplicate (left, top, width, height), None: the primary (pick_output)
        self.rect = rect
        self.factory = self.device = self.context = self.output = self.dup = self.staging = None
        self.resource = None
        self.adapter_luid = None
        self.left = self.top = self.width = self.height = self.refresh_hz = self.rotation = 0
        self.in_system_memory = False
        self.regions = None
        self.picture = None  # the last picture read (bytes, or a bytearray patched in place)
        self._handed = False  # self.picture itself went to a caller: copied before it is patched
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def _open(self) -> None:
        c_void_p, byref = ctypes.c_void_p, ctypes.byref
        dxgi, d3d11 = ctypes.WinDLL("dxgi"), ctypes.WinDLL("d3d11")
        dxgi.CreateDXGIFactory1.argtypes = [c_void_p, c_void_p]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long
        factory = c_void_p()
        _check(dxgi.CreateDXGIFactory1(byref(_guid(IID_IDXGIFactory1)), byref(factory)), "CreateDXGIFactory1")
        self.factory = factory.value
        adapters, outputs = [], []
        try:
            for i in range(64):
                adapter = c_void_p()
                hr = _call(self.factory, FACTORY1_ENUM_ADAPTERS1, (U32, c_void_p), i, byref(adapter))
                if hr & 0xFFFFFFFF == DXGI_ERROR_NOT_FOUND:
                    break
                _check(hr, "EnumAdapters1")
                adapters.append(adapter.value)
                desc = _ADAPTER_DESC1()
                _check(_call(adapter, ADAPTER1_GET_DESC1, (c_void_p,), byref(desc)), "GetDesc1")
                for j in range(64):
                    output = c_void_p()
                    hr = _call(adapter, ADAPTER_ENUM_OUTPUTS, (U32, c_void_p), j, byref(output))
                    if hr & 0xFFFFFFFF == DXGI_ERROR_NOT_FOUND:
                        break
                    _check(hr, "EnumOutputs")
                    odesc = _OUTPUT_DESC()
                    _call(output, OUTPUT_GET_DESC, (c_void_p,), byref(odesc))
                    r = odesc.DesktopCoordinates
                    outputs.append({"ptr": output.value, "adapter_ptr": adapter.value, "vendor": desc.VendorId,
                                    "flags": desc.Flags, "adapter": desc.Description, "name": odesc.DeviceName,
                                    "luid": ((desc.AdapterLuid.HighPart & 0xffffffff) << 32) | desc.AdapterLuid.LowPart,
                                    "rect": (r.left, r.top, r.right, r.bottom),
                                    "attached": bool(odesc.AttachedToDesktop), "rotation": odesc.Rotation})
            chosen = pick_output(outputs, self.rect)
            if chosen is None:
                raise DxgiError(DXGI_ERROR_NOT_FOUND, "no duplicable output (no attached primary on a GPU)")
            self.output = _query(chosen["ptr"], IID_IDXGIOutput1)
            device, context, level = c_void_p(), c_void_p(), U32()
            d3d11.D3D11CreateDevice.argtypes = [c_void_p, U32, c_void_p, U32, c_void_p, U32, U32,
                                                c_void_p, c_void_p, c_void_p]
            d3d11.D3D11CreateDevice.restype = ctypes.c_long
            # D3D_DRIVER_TYPE_UNKNOWN with the output's own adapter (duplication needs the owning adapter)
            _check(d3d11.D3D11CreateDevice(chosen["adapter_ptr"], 0, None, 0, None, 0, 7, byref(device),
                                           byref(level), byref(context)), "D3D11CreateDevice")
            self.device, self.context = device.value, context.value
        finally:
            for item in outputs:
                _release(item["ptr"])
            for adapter in adapters:
                _release(adapter)
        self.vendor_id, self.adapter, self.output_name = chosen["vendor"], chosen["adapter"], chosen["name"]
        self.adapter_luid = chosen["luid"]

    def duplicate(self) -> None:
        """A new duplication of the output on this device (the old one, if any, let go of first)."""
        c_void_p, byref = ctypes.c_void_p, ctypes.byref
        self.unduplicate()
        odesc = _OUTPUT_DESC()  # again: a mode change moves and resizes it
        _check(_call(self.output, OUTPUT_GET_DESC, (c_void_p,), byref(odesc)), "GetDesc")
        dup = c_void_p()
        _check(_call(self.output, OUTPUT1_DUPLICATE_OUTPUT, (c_void_p, c_void_p), self.device, byref(dup)),
               "DuplicateOutput")
        self.dup = dup.value
        ddesc = _OUTDUPL_DESC()
        _call(self.dup, DUPL_GET_DESC, (c_void_p,), byref(ddesc), restype=None)
        r = odesc.DesktopCoordinates
        self.left, self.top = r.left, r.top
        self.width = ddesc.ModeDesc.Width or r.right - r.left
        self.height = ddesc.ModeDesc.Height or r.bottom - r.top
        rate = ddesc.ModeDesc.RefreshRate
        self.refresh_hz = round(rate.Numerator / rate.Denominator) if rate.Denominator else 0
        self.rotation = ddesc.Rotation
        self.in_system_memory = bool(ddesc.DesktopImageInSystemMemory)

    def acquire(self, timeout_ms: int):
        info, resource = _FRAME_INFO(), ctypes.c_void_p()
        hr = _call(self.dup, DUPL_ACQUIRE, (U32, ctypes.c_void_p, ctypes.c_void_p), max(0, int(timeout_ms)),
                   ctypes.byref(info), ctypes.byref(resource))
        if hr & 0xFFFFFFFF == DXGI_ERROR_WAIT_TIMEOUT:
            return None
        _check(hr, "AcquireNextFrame")
        self.resource = resource.value
        present = bool(info.LastPresentTime) or info.AccumulatedFrames > 0
        self.regions = None
        if present and info.TotalMetadataBufferSize:
            # no metadata: unknown -- the whole picture, as without this (coalesced rectangles still cover
            # every change: a few larger ones)
            with contextlib.suppress(Exception):
                self.regions = self._regions(info.TotalMetadataBufferSize)
        return present

    def _regions(self, size: int):
        """The held frame's dirty rectangles and move destinations, merged (:func:`merge_rects`)."""
        rects = []
        need = U32()
        buffer = (ctypes.c_byte * size)()
        _check(_call(self.dup, DUPL_GET_MOVE_RECTS, (U32, ctypes.c_void_p, ctypes.c_void_p), size, buffer,
                     ctypes.byref(need)), "GetFrameMoveRects")
        for move in (_MOVE_RECT * (need.value // ctypes.sizeof(_MOVE_RECT))).from_buffer(buffer):
            d = move.Destination
            rects.append((d.left, d.top, d.right, d.bottom))
        need = U32()
        _check(_call(self.dup, DUPL_GET_DIRTY_RECTS, (U32, ctypes.c_void_p, ctypes.c_void_p), size, buffer,
                     ctypes.byref(need)), "GetFrameDirtyRects")
        for r in (_RECT * (need.value // ctypes.sizeof(_RECT))).from_buffer(buffer):
            rects.append((r.left, r.top, r.right, r.bottom))
        return merge_rects(rects, self.width, self.height)

    def _partial(self) -> bool:
        """Only the changed regions are copied: they are known, and the kept picture is of this size."""
        return self.regions is not None and self.picture is not None \
            and len(self.picture) == self.width * self.height * 4 and self.regions != [(0, 0, self.width, self.height)]

    def _patch(self, pointer: int, pitch: int):
        """The kept picture with the regions copied in from the mapped one; a copy of it out (the caller
        keeps what it is handed while the next frame is read)."""
        if self._handed or not isinstance(self.picture, bytearray):
            self.picture = bytearray(self.picture)  # never patch what a caller was handed
            self._handed = False
        copy_regions(self.picture, pointer, pitch, self.width, self.regions)
        return bytes(self.picture)

    @contextlib.contextmanager
    def lend_held_texture(self):
        """Optional, as-yet unused native-media seam on the DXGI owner thread.

        The caller still owns Acquire/ReleaseFrame. A native consumer must
        schedule a copy to its separate surface before this scope ends.
        """
        from .vnc_gpu_bridge import BGRA8, GpuRejected, SurfaceInfo, TextureBorrow
        if not self.resource or not self.device or self.adapter_luid is None or self.in_system_memory:
            raise GpuRejected("no borrowed D3D11 desktop texture")
        ptr = _query(self.resource, IID_ID3D11Texture2D)
        try:
            desc = _TEXTURE2D_DESC()
            _call(ptr, TEXTURE2D_GET_DESC, (ctypes.c_void_p,), ctypes.byref(desc), restype=None)
            if desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM:
                raise GpuRejected("unsupported D3D11 desktop pixel format")
            loan = TextureBorrow(SurfaceInfo(self.device, self.adapter_luid, BGRA8, (desc.Width, desc.Height)), ptr)
            try:
                yield loan
            finally:
                loan.expire()
        finally:
            _release(ptr)

    def read(self):
        byref = ctypes.byref
        if self.in_system_memory:  # the image is in system memory already: no GPU copy
            rect = _MAPPED_RECT()
            _check(_call(self.dup, DUPL_MAP, (ctypes.c_void_p,), byref(rect)), "MapDesktopSurface")
            try:
                if self._partial():
                    return self._patch(rect.pBits, rect.Pitch)
                self.picture, self._handed = tight_rows(rect.pBits, rect.Pitch, self.width, self.height), True
                return self.picture
            finally:
                _call(self.dup, DUPL_UNMAP, ())
        texture = _query(self.resource, IID_ID3D11Texture2D)
        try:
            if self.staging is None:
                desc = _TEXTURE2D_DESC()
                _call(texture, TEXTURE2D_GET_DESC, (ctypes.c_void_p,), byref(desc), restype=None)
                if desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM:
                    raise DxgiError(DXGI_ERROR_UNSUPPORTED, f"desktop format {desc.Format}")
                self.width, self.height = desc.Width, desc.Height
                desc.MipLevels = desc.ArraySize = desc.SampleCount = 1
                desc.SampleQuality = desc.BindFlags = desc.MiscFlags = 0
                desc.Usage, desc.CPUAccessFlags = 3, 0x20000  # D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ
                staging = ctypes.c_void_p()
                _check(_call(self.device, DEVICE_CREATE_TEXTURE2D, (ctypes.c_void_p,) * 3, byref(desc), None,
                             byref(staging)), "CreateTexture2D")
                self.staging = staging.value
                self.picture = None  # a new staging texture holds nothing yet: the whole picture first
            partial = self._partial()
            if partial:  # the staging texture keeps the rest of the picture from the frames before
                box = _BOX()
                for left, top, right, bottom in self.regions:
                    box.left, box.top, box.front, box.right, box.bottom, box.back = left, top, 0, right, bottom, 1
                    _call(self.context, CONTEXT_COPY_SUBRESOURCE_REGION,
                          (ctypes.c_void_p, U32, U32, U32, U32, ctypes.c_void_p, U32, ctypes.c_void_p),
                          self.staging, 0, left, top, 0, texture, 0, byref(box), restype=None)
            else:
                _call(self.context, CONTEXT_COPY_RESOURCE, (ctypes.c_void_p,) * 2, self.staging, texture, restype=None)
        finally:
            _release(texture)
        mapped = _MAPPED_SUBRESOURCE()
        _check(_call(self.context, CONTEXT_MAP, (ctypes.c_void_p, U32, U32, U32, ctypes.c_void_p), self.staging,
                     0, 1, 0, byref(mapped)), "Map")  # D3D11_MAP_READ: waits for the copy
        try:
            if partial:
                return self._patch(mapped.pData, mapped.RowPitch)
            self.picture, self._handed = tight_rows(mapped.pData, mapped.RowPitch, self.width, self.height), True
            return self.picture
        finally:
            _call(self.context, CONTEXT_UNMAP, (ctypes.c_void_p, U32), self.staging, 0, restype=None)

    def release(self) -> None:
        resource, self.resource = self.resource, None
        if resource:
            _release(resource)
            with contextlib.suppress(Exception):
                _call(self.dup, DUPL_RELEASE_FRAME, ())

    def unduplicate(self) -> None:
        """Let go of the duplication (and the staging texture: the next mode may differ); keep the device."""
        self.release()
        self.picture = self.regions = None
        for name in ("staging", "dup"):
            _release(getattr(self, name))
            setattr(self, name, None)

    def close(self) -> None:
        self.unduplicate()
        for name in ("context", "device", "output", "factory"):
            _release(getattr(self, name))
            setattr(self, name, None)


class Power:
    """Display and system power for a capture session (Windows; ``kernel32``/``user32`` fakes in tests).

    ``keep_awake()``: ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED on the calling thread (the
    capture thread) until ``release()`` or the thread ends. ``tick()`` (the capture thread, every
    POWER_TICK): no input at all for DISPLAY_IDLE_SECONDS lets go of the display (the machine stays
    awake), so an unattended host's display timeout, screen saver and the lock that hangs off it come as
    without a viewer; input asks for it again. ``wake()``: one zero-delta relative mouse move (SendInput)
    once per capture thread -- a session; ``_recapture`` re-opening the screen every 0.5 s on a secure
    desktop does not inject again -- and once per WAKE_INTERVAL in the process: monitors already off come
    back on (the pointer does not move). ``dpi_aware()``: per-monitor DPI awareness (as mss sets it), so
    DXGI's output rectangle and the input's virtual-screen metrics are both in physical pixels."""

    _woke_at = 0.0
    #: what tick() last logged in this process (True: displays held, False: let go, None: nothing yet)
    _said = None
    _lock = threading.Lock()
    _thread = threading.local()

    def __init__(self, kernel32=None, user32=None):
        self.kernel32, self.user32 = kernel32, user32
        self.held = False
        self.display = False  # ES_DISPLAY_REQUIRED is part of what is held

    def _dlls(self):
        if self.kernel32 is None:
            self.kernel32, self.user32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
            self.kernel32.SetThreadExecutionState.argtypes = [U32]
            self.kernel32.SetThreadExecutionState.restype = U32
            self.kernel32.GetTickCount.restype = U32
        return self.kernel32, self.user32

    def _hold(self, display: bool) -> bool:
        kernel32, _ = self._dlls()
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | (ES_DISPLAY_REQUIRED if display else 0)
        return bool(kernel32.SetThreadExecutionState(flags))

    def keep_awake(self) -> bool:
        self.held = self.display = self._hold(True)
        return self.held

    def idle_seconds(self) -> float | None:
        """Seconds since the last input of anyone (injected included: the viewer's), None if unknown."""
        kernel32, user32 = self._dlls()
        info = _LASTINPUTINFO(cbSize=ctypes.sizeof(_LASTINPUTINFO))
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return ((kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0

    def tick(self) -> None:
        if not self.held:
            return
        idle = self.idle_seconds()
        display = idle is None or idle < DISPLAY_IDLE_SECONDS
        if display != self.display and self._hold(display):
            self.display = display
            with Power._lock:  # once per change in the process: a capture opened again and again says it once
                said, Power._said = Power._said, display
            if said != display:
                log.info("remote desktop: %s", "input again: displays held on" if display else
                         f"no input for {idle:.0f} s: displays may sleep and lock as usual (the machine stays awake)")

    def release(self) -> None:
        if self.held:
            self.held = self.display = False
            with contextlib.suppress(Exception):
                self._dlls()[0].SetThreadExecutionState(ES_CONTINUOUS)

    def wake(self, now: float | None = None) -> bool:
        if getattr(Power._thread, "woke", False):
            return False  # this session woke them (or found them just woken) already
        Power._thread.woke = True
        now = time.monotonic() if now is None else now
        with Power._lock:
            if Power._woke_at and now - Power._woke_at < WAKE_INTERVAL:
                return False
            Power._woke_at = now
        _, user32 = self._dlls()
        item = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, 0, 0x0001, 0, 0))  # INPUT_MOUSE, MOUSEEVENTF_MOVE by 0, 0
        return bool(user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_INPUT)))

    def dpi_aware(self) -> None:
        _, user32 = self._dlls()
        with contextlib.suppress(Exception):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
                return
        with contextlib.suppress(Exception):
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # already set (by mss): fails harmlessly


def pick_monitor(monitors: list[dict], rect=None) -> dict | None:
    """The mss monitor that shows ``rect`` (left, top, width, height: the duplicated output), else the
    one at its left/top, else the primary's at 0,0 -- Windows does not promise that EnumDisplayMonitors
    (mss's ``monitors[1:]``) lists the primary first. ``monitors[0]`` (all of them) never counts."""
    shown = list(monitors[1:])
    if rect is not None:
        for monitor in shown:
            if (monitor["left"], monitor["top"], monitor["width"], monitor["height"]) == tuple(rect):
                return monitor
    for corner in ([tuple(rect[:2])] if rect is not None else []) + [(0, 0)]:
        for monitor in shown:
            if (monitor["left"], monitor["top"]) == corner:
                return monitor
    return None


def _gdi_screen(rect=None):
    """``vnc.Screen`` (mss) on the monitor DXGI duplicates (``rect``), not just mss's first."""
    from .vnc import Screen
    screen = Screen()
    monitor = pick_monitor(screen.mss.monitors, rect)
    if monitor is not None and monitor != screen.monitor:
        screen.monitor = monitor
        screen.left, screen.top = monitor["left"], monitor["top"]
        screen.width, screen.height = monitor["width"], monitor["height"]
    return screen


class DxgiScreen:
    """The capture backend on Desktop Duplication, with the GDI ``vnc.Screen`` behind it (see the module
    docstring). ``duplication`` (a device-ready :class:`Duplication`: ``duplicate()`` starts it) and
    ``gdi`` (called with the output's (left, top, width, height) or None) are factories and ``power`` a
    :class:`Power` (fakes in tests); ``wake`` sends the connect-time wake input.

    ``left``/``top``/``width``/``height`` follow what is captured (a mode change, DXGI <-> GDI): the
    session lays a new size out from them (``Session._known_screen``) and from ``grab_raw``'s size."""

    point_scale = 1.0

    def __init__(self, duplication=None, gdi=None, power=None, wake: bool = True, rect=None, remote=None, *, manage_power: bool = True):
        # rect: the monitor the viewer chose (vnc.list_screens; None: the primary) -- duplicated, or GDI on it
        self._duplication = duplication or (Duplication if rect is None else (lambda: Duplication(rect=rect)))
        self._gdi_factory = gdi or _gdi_screen
        self.power = power if power is not None else Power()
        self.manage_power = manage_power
        self.dup = None           # the duplication in use (None: on GDI)
        self.spare = None         # a device whose duplication went (ACCESS_LOST, refused): duplicated again next
        self.device_at = 0.0      # when the spare's device last worked or was built
        self.gdi = None
        self.held = False         # a frame with a new picture is acquired, not read yet
        self.fresh = False        # self.frame was read at a (re)open: the next grab hands it over (changed unknown)
        self.pinned = False       # GDI for the rest of the session
        self.probe = None         # a new duplication awaiting its first picture while GDI is serving
        self.probe_deadline = 0.0
        self.retry_delay = RETRY_SECONDS
        self.retry_at = 0.0
        self.gdi_retry_at = 0.0   # GDI failing too: when a new GDI capture is tried
        self.gdi_failing = False
        self.power_at = 0.0
        self.output_rect = tuple(rect) if rect is not None else None  # (left, top, width, height) of the
        # duplicated output: the GDI capture's monitor
        self.closed = False
        self.frame, self.size = b"", (0, 0)
        self.left = self.top = self.width = self.height = 0
        self.refresh_hz = 0
        self.vendor_id = None
        #: the last grab's changed region for the JPEG path: (l, t, r, b), () nothing, None unknown (whole)
        self.dirty_box = None
        with contextlib.suppress(Exception):
            self.power.dpi_aware()
        if self.manage_power:
            with contextlib.suppress(Exception):
                self.power.keep_awake()
            if wake:
                with contextlib.suppress(Exception):
                    self.power.wake()
        try:
            # remote: a test's answer; None asks Windows (an RDP session: GDI without trying to duplicate)
            if remote_session() if remote is None else remote:
                raise DxgiError(DXGI_ERROR_UNSUPPORTED, "a Remote Desktop session")
            self._open(FIRST_FRAME_TIMEOUT)
            log.info("remote desktop: DXGI capture of %s on %s, %dx%d at %d Hz", getattr(self.dup, "output_name", "?"),
                     getattr(self.dup, "adapter", "?"), self.width, self.height, self.refresh_hz)
        except Exception as exc:
            try:
                self._to_gdi(exc, permanent=is_permanent(exc))
            except Exception:
                self._drop()
                if self.manage_power:
                    self.power.release()
                raise

    # ---------------------------------------------------------------- state changes

    def _device(self):
        """A duplicating :class:`Duplication`: the spare device duplicated again (while it is recent
        enough), else a new stack. A refusal that keeps the device leaves it the spare."""
        spare, self.spare = self.spare, None
        if spare is not None:
            if time.monotonic() - self.device_at < DEVICE_REUSE_SECONDS:
                try:
                    spare.duplicate()
                    return spare
                except Exception as exc:
                    if keeps_device(exc):
                        self.spare = spare
                        raise
            with contextlib.suppress(Exception):
                spare.close()
        dup = self._duplication()
        self.device_at = time.monotonic()
        try:
            dup.duplicate()
        except Exception as exc:
            self._shelve(dup, exc)
            raise
        return dup

    def _shelve(self, dup, exc: BaseException) -> None:
        """Done with ``dup``'s duplication after ``exc``: its device stays the spare when that leaves it
        usable (and the session may duplicate again), else it is closed."""
        if dup is None:
            return
        if keeps_device(exc) and not self.pinned and not self.closed:
            kept = False
            with contextlib.suppress(Exception):
                dup.unduplicate()
                kept = True
            if kept:
                if self.spare is not None and self.spare is not dup:
                    with contextlib.suppress(Exception):
                        self.spare.close()
                self.spare = dup
                return
        with contextlib.suppress(Exception):
            dup.close()

    def _open(self, first_frame: float, *, poll: bool = False) -> bool:
        """Open with a real first picture. During fallback take only nonblocking looks, on the
        same capture thread; False means keep serving GDI and check the same duplication later."""
        dup, self.probe = self.probe, None
        if dup is None:
            dup = self._device()
            self.probe_deadline = time.monotonic() + first_frame
        try:
            self.output_rect = (dup.left, dup.top, dup.width, dup.height)
            if getattr(dup, "rotation", 1) not in UPRIGHT:
                raise DxgiError(DXGI_ERROR_UNSUPPORTED, f"rotated output ({dup.rotation})")
            deadline = self.probe_deadline
            attempts = 0
            while True:
                got = dup.acquire(0 if poll else max(0, int((deadline - time.monotonic()) * 1000)))
                attempts += 1
                if got:
                    break
                if got is False:
                    # only the pointer moved: no picture presented yet, and a new duplication's surface
                    # can still be black -- taking it would leave a still screen black until a repaint
                    dup.release()
                if time.monotonic() >= deadline:
                    raise NoFrame(f"no frame in {first_frame * 1000:.0f} ms (displays off?)")
                if poll and (got is None or attempts >= 2):
                    self.probe = dup
                    return False
            try:
                frame = dup.read()
            finally:
                dup.release()
        except BaseException as exc:
            self._shelve(dup, exc)
            raise
        self.retry_delay = RETRY_SECONDS
        self.device_at = time.monotonic()
        self.dup, self.held, self.fresh = dup, False, True
        self.frame, self.size = frame, (dup.width, dup.height)
        self.left, self.top, self.width, self.height = dup.left, dup.top, dup.width, dup.height
        self.refresh_hz = dup.refresh_hz or self.refresh_hz or _default_hz()
        self.vendor_id = getattr(dup, "vendor_id", None)
        if self.gdi is not None or self.gdi_failing:
            gdi, self.gdi, self.gdi_failing = self.gdi, None, False
            if gdi is not None:
                with contextlib.suppress(Exception):
                    gdi.close()
            log.info("remote desktop: DXGI capture again")
        return True

    def _drop(self) -> None:
        """Close the duplication and the spare device (the session ends, or stays on GDI)."""
        self._close_native_encoder()
        dup, self.dup, self.held = self.dup, None, False
        spare, self.spare = self.spare, None
        probe, self.probe = self.probe, None
        for item in (dup, spare, probe):
            if item is not None:
                with contextlib.suppress(Exception):
                    item.close()

    #: reason -> when it was last logged by _pin, for the process: a capture that cannot work is opened again
    #: and again (vnc.Session._recapture), and the same line each time drowned the log (a disconnected RDP session)
    _pinned_said: dict = {}

    def _pin(self, why) -> None:
        if not self.pinned:
            self.pinned = True
            now, said = time.monotonic(), type(self)._pinned_said
            if now - said.get(str(why), -1e9) >= PIN_LOG_SECONDS:
                said[str(why)] = now
                log.warning("remote desktop: DXGI capture unavailable (%s); GDI capture for this session", why)
        spare, self.spare = self.spare, None
        if spare is not None:
            with contextlib.suppress(Exception):
                spare.close()

    def _to_gdi(self, exc: Exception, permanent: bool) -> None:
        """Serve from the GDI capture: for the session (``permanent``), or until a retry duplicates again.
        GDI failing too (the secure desktop): the last picture meanwhile, or raise when there is none."""
        if permanent:
            self._pin(exc)
        self.retry_at = time.monotonic() + RETRY_SECONDS
        if self.gdi is None and not self.gdi_failing:
            if not self.pinned:
                log.warning("remote desktop: DXGI capture unavailable (%s); GDI capture until it is back", exc)
            self._try_gdi()

    def _try_gdi(self) -> bool:
        """Open the GDI capture of the duplicated output's monitor; False (the last picture meanwhile) if it
        does not open, raised when there is no picture at all."""
        try:
            gdi = self._gdi_factory(self.output_rect)
        except Exception as exc:
            if not self.frame:
                raise
            self._gdi_failed(exc)
            return False
        self.gdi = gdi
        self.left, self.top, self.width, self.height = gdi.left, gdi.top, gdi.width, gdi.height
        self.refresh_hz = self.refresh_hz or getattr(gdi, "refresh_hz", 0) or _default_hz()
        return True

    def _gdi_failed(self, exc: Exception) -> None:
        gdi, self.gdi = self.gdi, None
        if gdi is not None:
            with contextlib.suppress(Exception):
                gdi.close()
        self.gdi_retry_at = time.monotonic() + GDI_RETRY_SECONDS
        if not self.gdi_failing:
            self.gdi_failing = True
            log.warning("remote desktop: GDI capture failed too (%s; the secure desktop?); the last picture "
                        "meanwhile", exc)

    def _gdi_grab(self):
        if self.gdi is None and (time.monotonic() < self.gdi_retry_at or not self._try_gdi()):
            return self.frame, self.size, False
        try:
            raw, size = self.gdi.grab_raw()[:2]
        except Exception as exc:
            if not self.frame:
                raise  # nothing to show instead: the session re-opens the capture
            self._gdi_failed(exc)
            return self.frame, self.size, False
        if self.gdi_failing:
            self.gdi_failing = False
            log.info("remote desktop: GDI capture works again")
        self.frame, self.size = raw, size
        return raw, size, None

    def _lost(self, exc: Exception) -> None:
        """A failed acquire/read: duplicate again at once (a mode change, a full-screen app), else GDI
        meanwhile (a desktop switch: UAC, the lock screen) or for good (anything not passing)."""
        self._close_native_encoder()
        dup, self.dup, self.held = self.dup, None, False
        self.device_at = time.monotonic()  # it worked until now
        self._shelve(dup, exc)
        if isinstance(exc, DxgiError) and exc.transient:
            try:
                if self._open(REOPEN_FRAME_TIMEOUT, poll=True):
                    return
                exc = NoFrame("waiting for the first frame")
            except Exception as again:
                exc = again
        self._to_gdi(exc, permanent=is_permanent(exc))

    def _retry(self) -> None:
        if self.pinned or (self.probe is None and time.monotonic() < self.retry_at):
            return
        try:
            self._open(REOPEN_FRAME_TIMEOUT, poll=True)
        except Exception as exc:
            if is_permanent(exc):
                self._pin(exc)
                return
            self.retry_at = time.monotonic() + self.retry_delay
            self.retry_delay = min(MAX_RETRY_SECONDS, 2 * self.retry_delay) if isinstance(exc, NoFrame) else RETRY_SECONDS

    def _acquire(self, timeout_ms: int) -> bool:
        """True: a frame with a new picture is held. False: nothing new (or the duplication went away)."""
        try:
            present = self.dup.acquire(timeout_ms)
        except Exception as exc:
            self._lost(exc)
            return False
        if present is None:
            return False
        if present and getattr(self.dup, "regions", None) != []:
            self.held = True
            return True
        with contextlib.suppress(Exception):
            self.dup.release()  # only the pointer moved (it is not in the picture), or nothing in the picture did
        return False

    def _power_tick(self) -> None:
        if not self.manage_power:
            return
        now = time.monotonic()
        if now < self.power_at:
            return
        released = getattr(self.power, "display", True) is False
        tick = getattr(self.power, "tick", None)
        if tick is not None:
            with contextlib.suppress(Exception):
                tick()
        display = getattr(self.power, "display", True)
        self.power_at = now + (POWER_TICK if display else 0.25)
        if released and display:
            # Some drivers time out forever after sleep without reporting ACCESS_LOST. Re-arm
            # once on actual input after idle, not on every timeout of a genuinely still screen.
            self.retry_at = self.gdi_retry_at = 0.0
            self.retry_delay = RETRY_SECONDS
            if self.dup is not None and not self.held and not self.fresh:
                dup, self.dup = self.dup, None
                self._shelve(dup, NoFrame("display resumed"))

    # ---------------------------------------------------------------- the Screen interface

    @property
    def wait_change(self):
        """Only while duplicating: on the GDI fallback the session polls (and input cuts its poll short)."""
        if self.dup is None:
            raise AttributeError("wait_change")
        return self._wait_change

    def _sync_desktop(self) -> bool:
        """Follow Windows input desktop switches (Default <-> Winlogon lock screen / UAC)."""
        try:
            from . import winsession
            if not winsession.sync_input_desktop():
                return False
        except Exception:
            return False
        log.info("remote desktop: switched capture thread to active Windows input desktop")
        self._close_native_encoder()
        if self.dup is not None:
            if self.held:
                with contextlib.suppress(Exception):
                    self.dup.release()
                self.held = False
            self._drop()
        if self.gdi is not None:
            with contextlib.suppress(Exception):
                self.gdi.close()
            self.gdi = None
        self.gdi_failing = False
        self.retry_at = 0.0
        self.gdi_retry_at = 0.0
        return True

    def _wait_change(self, timeout: float) -> bool:
        if self._sync_desktop():
            return True
        self._power_tick()
        if self.dup is None or self.held or self.fresh:
            return True
        deadline = time.monotonic() + timeout
        while True:
            if self._acquire(max(0, int((deadline - time.monotonic()) * 1000))):
                return True
            if self.dup is None or self.fresh:
                return True  # re-opened or on GDI now: let the session look
            if time.monotonic() >= deadline:
                return False

    def _close_native_encoder(self):
        encoder = getattr(self, "_native_encoder", None)
        self._native_encoder = None
        if encoder is not None:
            with contextlib.suppress(Exception):
                encoder.close()

    def stop_gpu_h264(self, refresh=False):
        """Capture-owner only. Invalidate an old CPU snapshot after GPU usage."""
        active = getattr(self, "_native_encoder", None) is not None
        self._close_native_encoder()
        if refresh and active and not self.held and not self.fresh:
            self.frame = None
            self._drop()
            self.retry_at = 0

    def gpu_h264_step(self, size, fps, bitrate, keyframe, repeat, wait, codec="h264"):
        """Return (state, media, started, changed, reset) on the capture owner.

        The probe is invoked only by the explicit experiment. Both DXGI and
        native D3D calls use this executor. If we cannot send the chosen GPU
        image, the caller keeps the existing CPU path and forces decoder IDR.
        """
        from .vnc import time as session_clock
        from .vnc_gpu_bridge import GpuRejected
        from .vnc_nvenc_native import NativeEncoder

        # Session subtracts this timestamp from its capture/pacing clock.
        # Windows pre-3.13 uses QPC there and GetTickCount64 in standard monotonic().
        started = session_clock.monotonic()
        encoder = getattr(self, "_native_encoder", None)
        if self._sync_desktop():
            return "legacy", b"", started, False, bool(encoder)
        if getattr(self, "_native_fault", False) or self.dup is None or self.fresh:
            return "legacy", b"", started, False, bool(encoder)
        original = self.dup
        self._power_tick()
        if not self.held:
            self._acquire(max(0, int(wait * 1000)))
        if self.dup is not original or self.fresh:
            return "legacy", b"", started, False, bool(encoder)
        started = session_clock.monotonic()
        changed = self.held
        if not changed and encoder is None:
            return "legacy", b"", started, False, False
        if not changed and not (keyframe or repeat):
            return "idle", b"", started, False, False
        try:
            if changed:
                with original.lend_held_texture() as native:
                    if native.info.size != size:
                        raise GpuRejected("native DXGI requires the exact output dimensions")
                    if encoder is not None:
                        incompatible = native.info != encoder.info or (fps, codec) != (encoder.fps, encoder.codec)
                        rate_changed = bitrate < encoder.bitrate * 0.80 or bitrate > encoder.bitrate * 1.25
                        if rate_changed and not incompatible:
                            # Optional, same codec/geometry/FPS only. A rejected
                            # reconfigure uses the existing reopen/first IDR.
                            if not getattr(self, "_native_retune_rejected", False):
                                from .vnc_nvenc_native import live_rate_enabled
                                if live_rate_enabled():
                                    if encoder.reconfigure_bitrate(bitrate):
                                        rate_changed = False
                                    else:
                                        self._native_retune_rejected = True
                        if incompatible or rate_changed:
                            self._close_native_encoder()
                            encoder = None
                    if encoder is None:
                        self._native_encoder = encoder = NativeEncoder(native.info, fps, bitrate, codec)
                    encoder.queue(native, keyframe=keyframe, started=started)
                self.held = False
                original.release()
            else:
                encoder.queue(None, keyframe=keyframe, started=started)
            data, idr = encoder.finish()
            return "frame", data, started, changed, idr
        except (GpuRejected, DxgiError) as exc:
            self._native_fault = True
            log.info("remote desktop: optional native NVENC switched to PyAV (%s)", exc)
            # In-place failure before ReleaseFrame leaves the original held
            # picture available for the CPU grab. On a later failure acquire
            # a new image; never re-label a previously cached CPU picture.
            self.stop_gpu_h264(refresh=True)
            return "legacy", b"", started, False, True

    def grab_raw(self):
        result = self._grab_raw()
        if result[2] is False:
            self.dirty_box = ()
        elif result[2] is None or self.dup is None:
            self.dirty_box = None
        return result

    def _grab_raw(self):
        if self.closed:
            raise RuntimeError("capture closed")
        self._sync_desktop()
        self._power_tick()
        if self.dup is None:
            self._retry()
        if self.dup is None:
            return self._gdi_grab()
        if not (self.held or self.fresh):
            self._acquire(0)
            if self.dup is None or self.fresh:
                return self._grab_raw()
        if self.fresh:
            self.fresh = False
            return self.frame, self.size, None
        if not self.held:
            return self.frame, self.size, False
        dup, failed = self.dup, None
        try:
            frame = dup.read()
        except Exception as exc:
            failed = exc
        finally:
            self.held = False
            with contextlib.suppress(Exception):
                dup.release()  # as soon as it is read: DXGI collects the next changes meanwhile
        if failed is not None:
            self._lost(failed)
            return self._grab_raw()
        self.frame, self.size = frame, (dup.width, dup.height)
        regions = getattr(dup, "regions", None)
        self.dirty_box = None if regions is None else bounding_box(regions)
        return frame, self.size, True

    def grab(self):
        from PIL import Image
        raw, size, _ = self.grab_raw()
        return Image.frombytes("RGB", size, bytes(raw), "raw", "BGRX")

    def cursor(self, known=None):
        if self.gdi is not None:
            return self.gdi.cursor(known)
        try:
            from .vnc import _windows_cursor
            return _windows_cursor(known)
        except Exception:
            return None

    def close(self) -> None:
        self.closed = True
        if self.dup is not None and self.held:
            with contextlib.suppress(Exception):
                self.dup.release()
        self._drop()
        if self.gdi is not None:
            with contextlib.suppress(Exception):
                self.gdi.close()
            self.gdi = None
        if self.manage_power:
            self.power.release()


def _default_hz() -> int:
    try:
        from .vnc import _refresh_hz
        return _refresh_hz()
    except Exception:
        return 60
