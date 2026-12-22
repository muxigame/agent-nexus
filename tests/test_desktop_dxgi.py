"""The Windows Desktop Duplication backend (agent_nexus/vnc_dxgi.py) with a fake duplication, a fake GDI
screen and fake power calls: runs on every platform (the ctypes COM layer itself is Windows-only)."""
import ctypes
import threading
from typing import ClassVar

import pytest

from agent_nexus import vnc_dxgi
from agent_nexus.vnc_dxgi import DxgiError, DxgiScreen


class FakeDup:
    """A device-ready duplication: ``script`` is what acquire() returns in turn (None: timeout, True: a new
    picture, False: only the pointer moved, an exception: raised); empty: timeouts. ``refuse``: what
    duplicate() raises in turn (empty: it works). ``frames``: the picture read after each acquire in turn
    (else ``frame``). ``opened`` counts the stacks the screen built (screen_of's opener)."""

    opened = 0

    def __init__(self, script=(), frame=b"A" * 16, rotation=1, read_error=None, refuse=(), frames=()):
        self.script, self.frame, self.rotation, self.read_error = list(script), frame, rotation, read_error
        self.refuse, self.frames = list(refuse), list(frames)
        self.left, self.top, self.width, self.height, self.refresh_hz = 0, 0, 2, 2, 144
        self.vendor_id, self.adapter, self.output_name = 0x10DE, "GPU", r"\\.\DISPLAY1"
        self.held = False
        self.duplicating = False
        self.acquired = self.reads = self.releases = self.duplicated = 0
        self.closed = False
        self.timeouts = []
        self.picture = frame

    def duplicate(self):
        assert not self.closed
        self.duplicated += 1
        self.duplicating = False
        if self.refuse:
            raise self.refuse.pop(0)
        self.duplicating = True

    def unduplicate(self):
        self.release()
        self.duplicating = False

    def acquire(self, timeout_ms):
        assert self.duplicating, "acquire without a duplication"
        assert not self.held, "AcquireNextFrame with a frame still held (DXGI_ERROR_INVALID_CALL)"
        self.acquired += 1
        self.timeouts.append(timeout_ms)
        item = self.script.pop(0) if self.script else None
        if isinstance(item, Exception):
            raise item
        if item is not None:
            self.held = True
            self.picture = self.frames.pop(0) if self.frames else self.frame
        return item

    def read(self):
        assert self.held
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return self.picture

    def release(self):
        if self.held:
            self.releases += 1
        self.held = False

    def close(self):
        self.unduplicate()
        self.closed = True


class FakeGdi:
    """The GDI capture; ``fails``: its grabs fail (the secure desktop: BitBlt cannot read Winlogon)."""

    made = 0
    fails = False
    rects: ClassVar[list] = []

    def __init__(self, rect=None):
        FakeGdi.made += 1
        FakeGdi.rects.append(rect)
        self.left, self.top, self.width, self.height, self.refresh_hz = 0, 0, 2, 2, 60
        self.closed = False

    def grab_raw(self):
        if FakeGdi.fails:
            raise OSError("BitBlt failed")
        return b"G" * 16, (2, 2), None

    def cursor(self, known=None):
        return ("gdi", None, None)

    def close(self):
        self.closed = True


class FakePower:
    def __init__(self):
        self.calls = []

    def dpi_aware(self):
        self.calls.append("dpi")

    def keep_awake(self):
        self.calls.append("awake")
        return True

    def wake(self):
        self.calls.append("wake")
        return True

    def release(self):
        self.calls.append("release")


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(vnc_dxgi, "FIRST_FRAME_TIMEOUT", 0.02)
    monkeypatch.setattr(vnc_dxgi, "REOPEN_FRAME_TIMEOUT", 0.01)
    FakeDup.opened = FakeGdi.made = 0
    FakeGdi.fails, FakeGdi.rects = False, []
    monkeypatch.setattr(DxgiScreen, "_pinned_said", {})
    monkeypatch.setattr(vnc_dxgi.Power, "_said", None)


def screen_of(*dups, power=None, wake=True):
    """A DxgiScreen whose duplications are ``dups`` in turn (a class/exception: raised when opened)."""
    queue = list(dups)

    def opener():
        FakeDup.opened += 1
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return DxgiScreen(duplication=opener, gdi=FakeGdi, power=power or FakePower(), wake=wake)


def lost():
    return DxgiError(vnc_dxgi.DXGI_ERROR_ACCESS_LOST, "AcquireNextFrame")


def test_frames_come_from_acquire_and_change_comes_from_the_frame_info():
    dup = FakeDup([True], frame=b"F" * 16)
    screen = screen_of(dup)
    assert screen.dup is dup and screen.gdi is None
    assert (screen.width, screen.height, screen.refresh_hz, screen.point_scale) == (2, 2, 144, 1.0)
    assert screen.vendor_id == 0x10DE
    # the picture read at open: changed unknown (the session compares it with the last one it sent)
    assert screen.grab_raw() == (b"F" * 16, (2, 2), None)
    # nothing new: the same bytes, unchanged, without reading the GPU again
    assert screen.grab_raw() == (b"F" * 16, (2, 2), False)
    dup.frame = b"N" * 16
    dup.script = [True]
    assert screen.grab_raw() == (b"N" * 16, (2, 2), True)
    assert not dup.held and dup.reads == 2  # released as soon as it was read
    # a frame that only moved the pointer is not a change, and is released
    dup.script = [False]
    assert screen.grab_raw()[2] is False and not dup.held


def test_wait_change_blocks_in_acquire_and_ignores_pointer_only_frames():
    dup = FakeDup([True])
    screen = screen_of(dup)
    assert hasattr(screen, "wait_change")
    screen.grab_raw()
    assert screen.wait_change(0.01) is False  # timeouts only
    assert dup.timeouts[-1] <= 10
    dup.script = [False, False, True]
    before = dup.acquired
    assert screen.wait_change(1.0) is True
    assert dup.acquired - before == 3 and dup.releases >= 3  # the pointer-only ones went back at once
    assert dup.held  # held for the grab that follows: no second acquire
    acquired = dup.acquired
    changed = screen.grab_raw()[2]
    assert changed is True and dup.acquired == acquired and not dup.held
    # a change still held: wait_change does not acquire again
    dup.script = [True]
    assert screen.wait_change(0.01) and screen.wait_change(0.01)
    assert dup.acquired == acquired + 1


def denied():
    return DxgiError(vnc_dxgi.E_ACCESSDENIED, "DuplicateOutput")


def test_access_lost_duplicates_again_on_the_same_device():
    dup = FakeDup([True, lost(), True], frames=[b"1" * 16, b"2" * 16])
    screen = screen_of(dup)
    screen.grab_raw()
    raw, _, changed = screen.grab_raw()  # ACCESS_LOST: a new duplication, its first picture
    assert screen.dup is dup and not dup.closed and dup.duplicated == 2
    assert FakeDup.opened == 1  # the factory, adapters and device were not rebuilt
    assert (raw, changed) == (b"2" * 16, None)
    assert screen.gdi is None


def test_a_first_frame_that_only_moved_the_pointer_is_not_the_picture():
    """A new duplication's surface can be black until a frame presents: the picture must come from one."""
    dup = FakeDup([False, True], frames=[b"\0" * 16, b"P" * 16])
    screen = screen_of(dup)
    assert screen.grab_raw() == (b"P" * 16, (2, 2), None)
    assert dup.acquired == 2 and dup.reads == 1 and dup.releases == 2
    # the same on a re-open after ACCESS_LOST
    dup.script, dup.frames = [lost(), False, True], [b"\0" * 16, b"Q" * 16]
    assert screen.grab_raw() == (b"Q" * 16, (2, 2), None)
    # only pointer frames until the deadline: no frame
    screen2 = screen_of(FakeDup([False, False, False]))
    assert screen2.dup is None and screen2.gdi is not None


def test_a_read_that_fails_with_the_device_removed_rebuilds_the_stack():
    broken = FakeDup([True, True], read_error=None)
    fresh = FakeDup([True], frame=b"R" * 16)
    screen = screen_of(broken, fresh)
    screen.grab_raw()
    broken.read_error = DxgiError(vnc_dxgi.DXGI_ERROR_DEVICE_REMOVED, "Map")
    raw, _, changed = screen.grab_raw()
    assert broken.closed and screen.dup is fresh and raw == b"R" * 16 and changed is None
    assert FakeDup.opened == 2


def test_secure_desktop_falls_back_to_gdi_then_duplicates_again_cheaply():
    first = FakeDup([True, lost(), True], frames=[b"1" * 16, b"B" * 16])
    screen = screen_of(first)
    screen.grab_raw()
    first.refuse = [denied(), denied()]
    # ACCESS_LOST, and the new duplication is refused (UAC / the lock screen): GDI meanwhile
    raw, _, changed = screen.grab_raw()
    assert screen.dup is None and isinstance(screen.gdi, FakeGdi) and not screen.pinned
    assert screen.spare is first and not first.closed  # the device is kept
    assert (raw, changed) == (b"G" * 16, None)
    assert not hasattr(screen, "wait_change")  # the session polls GDI (and input cuts the poll short)
    assert screen.grab_raw()[0] == b"G" * 16  # not retried before RETRY_SECONDS
    assert first.duplicated == 2
    screen.retry_at = 0
    assert screen.grab_raw()[0] == b"G" * 16  # retried on the kept device: still refused
    assert screen.retry_at > 0 and first.duplicated == 3 and FakeDup.opened == 1
    gdi = screen.gdi
    screen.retry_at = 0
    raw, _, changed = screen.grab_raw()  # the desktop is back
    assert screen.dup is first and screen.gdi is None and gdi.closed and screen.spare is None
    assert (raw, changed) == (b"B" * 16, None)
    assert hasattr(screen, "wait_change")
    assert FakeDup.opened == 1  # never rebuilt


def test_a_long_refusal_rebuilds_the_stack_once_in_a_while():
    first, rebuilt = FakeDup([True, lost()]), FakeDup([True], frame=b"N" * 16)
    screen = screen_of(first, rebuilt)
    screen.grab_raw()
    first.refuse = [denied()]
    screen.grab_raw()
    assert screen.spare is first
    screen.device_at -= vnc_dxgi.DEVICE_REUSE_SECONDS  # refused for a minute: an output gone for good?
    screen.retry_at = 0
    assert screen.grab_raw() == (b"N" * 16, (2, 2), None)
    assert first.closed and screen.dup is rebuilt and FakeDup.opened == 2


def test_gdi_failing_on_the_secure_desktop_keeps_the_last_picture_and_the_backend():
    first = FakeDup([True, lost()], frame=b"L" * 16)
    screen = screen_of(first)
    screen.grab_raw()
    first.refuse = [denied()] * 10
    FakeGdi.fails = True
    # no exception (the session would close and re-open the whole backend every 0.5 s): the last picture
    assert screen.grab_raw() == (b"L" * 16, (2, 2), False)
    assert screen.gdi is None and screen.gdi_failing
    made = FakeGdi.made
    assert screen.grab_raw() == (b"L" * 16, (2, 2), False)
    assert FakeGdi.made == made  # a new GDI capture only every GDI_RETRY_SECONDS
    screen.gdi_retry_at = 0
    FakeGdi.fails = False
    assert screen.grab_raw() == (b"G" * 16, (2, 2), None)  # unlocked to a desktop DXGI still refuses
    assert FakeGdi.made == made + 1 and not screen.gdi_failing
    FakeGdi.fails = True
    assert screen.grab_raw() == (b"G" * 16, (2, 2), False)  # the last GDI picture now
    # with no picture at all there is nothing to show: it raises (the session re-opens the capture)
    FakeGdi.fails = True
    blind = screen_of(FakeDup())
    with pytest.raises(OSError):
        blind.grab_raw()


def test_the_gdi_fallback_captures_the_duplicated_monitor():
    dup = FakeDup([True, lost()])
    dup.left, dup.top = 0, 0
    screen = screen_of(dup)
    screen.grab_raw()
    dup.refuse = [denied()]
    screen.grab_raw()
    assert FakeGdi.rects == [(0, 0, 2, 2)]
    left = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
    primary = {"left": 0, "top": 0, "width": 2560, "height": 1440}
    every = {"left": -1920, "top": 0, "width": 4480, "height": 1440}
    monitors = [every, left, primary]  # EnumDisplayMonitors listed the left one first
    assert vnc_dxgi.pick_monitor(monitors, (0, 0, 2560, 1440)) is primary
    assert vnc_dxgi.pick_monitor(monitors, None) is primary
    assert vnc_dxgi.pick_monitor(monitors, (-1920, 0, 1920, 1080)) is left
    assert vnc_dxgi.pick_monitor(monitors, (0, 0, 1280, 720)) is primary  # scaled numbers: the same corner
    assert vnc_dxgi.pick_monitor([every], None) is None


def test_failures_without_a_transient_flag_pin_gdi_everywhere():
    first = FakeDup([True, lost()])
    screen = screen_of(first, OSError("WinDLL failed"))
    screen.grab_raw()
    first.refuse = [denied(), ValueError("ctypes ArgumentError")]
    screen.grab_raw()
    assert screen.spare is first and not screen.pinned
    screen.retry_at = 0
    screen.grab_raw()  # the kept device fails oddly: rebuilt, and the build fails without a transient flag
    assert screen.pinned and first.closed and screen.spare is None
    screen.retry_at = 0
    screen.grab_raw()
    assert FakeDup.opened == 2  # never again
    assert vnc_dxgi.is_permanent(OSError("x")) and not vnc_dxgi.is_permanent(vnc_dxgi.NoFrame("x"))
    assert not vnc_dxgi.is_permanent(denied()) and vnc_dxgi.keeps_device(denied())
    assert not vnc_dxgi.keeps_device(DxgiError(vnc_dxgi.DXGI_ERROR_DEVICE_REMOVED, "x"))


def test_no_first_frame_keeps_gdi_live_and_recovers_even_after_a_long_sleep():
    power = FakePower()
    dark = FakeDup()
    screen = screen_of(dark, power=power)
    assert power.calls[:3] == ["dpi", "awake", "wake"]
    assert screen.dup is None and isinstance(screen.gdi, FakeGdi) and not screen.pinned
    assert (screen.width, screen.height, screen.refresh_hz) == (2, 2, 60)
    dark.timeouts.clear()
    for _ in range(5):
        screen.retry_at = 0
        assert screen.grab_raw()[0] == b"G" * 16
        screen.probe_deadline = 0  # expire the window without sleeping on the capture thread
        assert screen.grab_raw()[0] == b"G" * 16
        assert not screen.pinned and screen.retry_at > 0 and screen.spare is dark
    assert FakeDup.opened == 1  # the retries used the kept device
    assert screen.cursor() == ("gdi", None, None)
    screen.retry_at = 0
    dark.script = [None, False, None, True]
    assert screen.grab_raw()[0] == b"G" * 16
    assert screen.grab_raw()[0] == b"G" * 16
    assert screen.grab_raw() == (b"A" * 16, (2, 2), None)
    assert screen.dup is dark and screen.gdi is None
    assert set(dark.timeouts) == {0} and power.calls.count("wake") == 1
    screen.close()


def test_no_frame_reopen_does_not_block_gdi_or_leak_pending_duplication():
    dup = FakeDup([True, lost(), None])
    screen = screen_of(dup)
    screen.grab_raw()
    dup.timeouts.clear()
    assert screen.grab_raw()[0] == b"G" * 16
    assert set(dup.timeouts) == {0} and not dup.closed
    screen.close()
    assert dup.closed and not dup.held


def test_no_frame_after_dxgi_worked_is_passing():
    """The displays went to sleep mid-session: GDI meanwhile, DXGI again when they light up."""
    dup = FakeDup([True, lost()])
    screen = screen_of(dup)
    screen.grab_raw()
    for _ in range(4):
        screen.retry_at = 0
        screen.grab_raw()
    assert not screen.pinned and screen.dup is None
    dup.script = [True]
    screen.retry_at = 0
    screen.grab_raw()
    assert screen.dup is dup


def test_displays_lighting_up_during_the_retries_switch_to_dxgi():
    dark = FakeDup(frame=b"L" * 16)
    screen = screen_of(dark)
    dark.script = [True]
    screen.retry_at = 0
    assert screen.grab_raw() == (b"L" * 16, (2, 2), None) and screen.dup is dark


@pytest.mark.parametrize("failure", [
    DxgiError(vnc_dxgi.DXGI_ERROR_UNSUPPORTED, "DuplicateOutput"),  # RDP, a basic display driver
    DxgiError(vnc_dxgi.DXGI_ERROR_NOT_FOUND, "no output"),
])
def test_a_system_that_cannot_duplicate_stays_on_gdi(failure):
    screen = screen_of(failure)
    assert screen.pinned and screen.dup is None
    screen.retry_at = 0
    assert screen.grab_raw()[0] == b"G" * 16 and FakeDup.opened == 1  # tried once, at connect


def test_a_rotated_output_stays_on_gdi():
    rotated = FakeDup([True], rotation=2)  # DXGI_MODE_ROTATION_ROTATE90
    screen = screen_of(rotated)
    assert screen.pinned and rotated.closed and screen.gdi is not None


def test_keep_awake_for_the_session_and_released_on_close():
    power = FakePower()
    dup = FakeDup([True, True])
    screen = screen_of(dup, power=power)
    screen.grab_raw()
    screen.wait_change(0.01)  # holds a frame
    screen.close()
    assert power.calls == ["dpi", "awake", "wake", "release"]
    assert dup.closed and not dup.held
    with pytest.raises(RuntimeError):
        screen.grab_raw()  # the session's _recapture opens a new one
    quiet = FakePower()
    screen_of(FakeDup([True]), power=quiet, wake=False).close()
    assert "wake" not in quiet.calls


def test_nothing_to_capture_at_all_raises_and_lets_go_of_the_displays():
    power = FakePower()

    def broken_gdi(rect=None):
        raise OSError("no desktop")

    with pytest.raises(OSError):
        DxgiScreen(duplication=lambda: (_ for _ in ()).throw(DxgiError(vnc_dxgi.E_ACCESSDENIED, "x")),
                   gdi=broken_gdi, power=power, wake=False)
    assert power.calls[-1] == "release"


def test_grab_gives_an_rgb_image_for_the_jpeg_path():
    pytest.importorskip("PIL")
    screen = screen_of(FakeDup([True], frame=bytes([10, 20, 30, 255]) * 4))
    image = screen.grab()
    assert image.size == (2, 2) and image.getpixel((0, 0)) == (30, 20, 10)


class FakeKernel32:
    def __init__(self):
        self.states = []
        self.tick = 10_000

    def SetThreadExecutionState(self, flags):
        self.states.append(flags)
        return vnc_dxgi.ES_CONTINUOUS

    def GetTickCount(self):
        return self.tick


class FakeUser32:
    def __init__(self):
        self.sent = []
        self.last_input = 10_000

    def SendInput(self, count, pointer, size):
        item = ctypes.cast(pointer, ctypes.POINTER(vnc_dxgi._INPUT)).contents
        self.sent.append((count, size, item.type, item.mi.dx, item.mi.dy, item.mi.dwFlags))
        return count

    def GetLastInputInfo(self, pointer):
        info = ctypes.cast(pointer, ctypes.POINTER(vnc_dxgi._LASTINPUTINFO)).contents
        assert info.cbSize == 8
        info.dwTime = self.last_input
        return 1

    def SetProcessDpiAwarenessContext(self, value):
        return 1


def in_a_thread(fn, *args):
    """``fn(*args)`` on a new thread (a session's capture thread), its result."""
    out = []
    worker = threading.Thread(target=lambda: out.append(fn(*args)))
    worker.start()
    worker.join()
    return out[0]


def test_power_keeps_the_displays_on_and_wakes_them_once_per_session(monkeypatch):
    kernel32, user32 = FakeKernel32(), FakeUser32()
    power = vnc_dxgi.Power(kernel32, user32)
    assert power.keep_awake()
    want = vnc_dxgi.ES_CONTINUOUS | vnc_dxgi.ES_DISPLAY_REQUIRED | vnc_dxgi.ES_SYSTEM_REQUIRED
    assert kernel32.states == [want]
    power.release()
    power.release()  # once
    assert kernel32.states == [want, vnc_dxgi.ES_CONTINUOUS]
    monkeypatch.setattr(vnc_dxgi.Power, "_woke_at", 0.0)
    assert in_a_thread(power.wake, 1000.0)
    # one INPUT_MOUSE, MOUSEEVENTF_MOVE by (0, 0): the pointer stays where it is
    assert user32.sent == [(1, ctypes.sizeof(vnc_dxgi._INPUT), 0, 0, 0, 0x0001)]
    # another session soon after: the process-wide limit
    assert not in_a_thread(power.wake, 1000.0 + vnc_dxgi.WAKE_INTERVAL - 1)
    assert in_a_thread(power.wake, 1000.0 + vnc_dxgi.WAKE_INTERVAL + 1)
    assert len(user32.sent) == 2

    def one_session():  # the capture thread re-opens the screen (lock screen: every 0.5 s) for an hour
        return [power.wake(5000.0 + 60 * minute) for minute in range(60)]

    assert in_a_thread(one_session) == [True] + [False] * 59 and len(user32.sent) == 3
    power.dpi_aware()
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(vnc_dxgi._INPUT) == 40  # what SendInput checks on 64-bit Windows


def test_power_lets_the_display_sleep_and_lock_after_long_idle():
    kernel32, user32 = FakeKernel32(), FakeUser32()
    power = vnc_dxgi.Power(kernel32, user32)
    power.tick()
    assert kernel32.states == []  # not held: nothing to change
    power.keep_awake()
    system = vnc_dxgi.ES_CONTINUOUS | vnc_dxgi.ES_SYSTEM_REQUIRED
    kernel32.tick = user32.last_input + 60_000
    power.tick()
    assert kernel32.states == [system | vnc_dxgi.ES_DISPLAY_REQUIRED]  # input a minute ago: held on
    kernel32.tick = user32.last_input + int(vnc_dxgi.DISPLAY_IDLE_SECONDS * 1000) + 1
    power.tick()
    assert kernel32.states[-1] == system and not power.display  # the machine stays awake
    power.tick()
    assert len(kernel32.states) == 2  # once
    user32.last_input = kernel32.tick - 500  # the viewer moved the mouse
    power.tick()
    assert kernel32.states[-1] == system | vnc_dxgi.ES_DISPLAY_REQUIRED and power.display
    kernel32.tick, user32.last_input = 5_000, 0xFFFFF000  # GetTickCount wrapped: 9.1 s of idle
    assert abs(power.idle_seconds() - 9.096) < 0.01


def test_the_screen_ticks_power_on_the_capture_thread(monkeypatch):
    power = FakePower()
    ticks = []
    power.tick = lambda: ticks.append(1)
    dup = FakeDup([True])
    screen = screen_of(dup, power=power)
    screen.grab_raw()
    screen.grab_raw()
    screen.wait_change(0.0)
    assert len(ticks) == 1  # at most every POWER_TICK
    screen.power_at = 0
    screen.wait_change(0.0)
    assert len(ticks) == 2


def test_resume_after_idle_restarts_silent_duplication_only_once():
    # No ACCESS_LOST from the driver, just endless timeouts after a sleep.
    power = FakePower()
    power.display = False
    power.tick = lambda: setattr(power, "display", True)
    dup = FakeDup([True, None], frames=[b"1" * 16, b"2" * 16])
    screen = screen_of(dup, power=power)
    screen.power_at = float("inf")
    assert screen.grab_raw()[0] == b"1" * 16
    screen.power_at = 0
    assert screen.wait_change(0) and screen.grab_raw()[0] == b"G" * 16
    dup.script = [True]
    assert screen.grab_raw()[0] == b"2" * 16
    assert dup.duplicated == 2 and power.calls.count("wake") == 1
    screen.close()


def test_no_output_or_zero_geometry_is_not_a_usable_framebuffer(monkeypatch):
    import mss
    from types import SimpleNamespace
    from agent_nexus import vnc

    empty = {"left": 0, "top": 0, "width": 0, "height": 0}
    virtual = dict(empty, width=1920, height=1080)
    layouts = iter([[], [empty], [virtual, virtual]])
    closed = []
    monkeypatch.setattr(mss, "mss", lambda: SimpleNamespace(
        monitors=next(layouts), close=lambda: closed.append(True)))
    monkeypatch.setattr(vnc, "_refresh_hz", lambda: 60)
    monkeypatch.setattr(vnc, "open_screen", lambda: vnc.Screen())
    monkeypatch.setattr(vnc.sys, "platform", "win32")
    monkeypatch.setattr(vnc.time, "sleep", lambda seconds: None)
    session = SimpleNamespace(screen=None, screen_index=None)
    screen = vnc.Session._open_screen(session)
    assert (screen.width, screen.height) == (1920, 1080)
    assert len(closed) == 2
    screen.close()
    monkeypatch.setattr(mss, "mss", lambda: SimpleNamespace(
        monitors=[empty], close=lambda: closed.append(True)))
    with pytest.raises(vnc._NoMonitor, match="display"):
        vnc.Session._open_screen(session)
    assert 4 <= len(closed) <= 16


def test_pick_output_takes_the_primary_on_a_real_gpu():
    nvidia = {"rect": (0, 0, 2560, 1440), "attached": True, "vendor": 0x10DE, "flags": 0}
    second = {"rect": (2560, 0, 4480, 1080), "attached": True, "vendor": 0x10DE, "flags": 0}
    virtual = {"rect": (0, 0, 1920, 1080), "attached": True, "vendor": 0x1234, "flags": 0}  # a mirroring IDD
    basic = {"rect": (0, 0, 1024, 768), "attached": True, "vendor": vnc_dxgi.MICROSOFT_VENDOR, "flags": 2}
    detached = {"rect": (0, 0, 800, 600), "attached": False, "vendor": 0x10DE, "flags": 0}
    assert vnc_dxgi.pick_output([basic, second, virtual, nvidia]) is nvidia
    assert vnc_dxgi.pick_output([detached, second]) is second  # no primary: the first attached one
    assert vnc_dxgi.pick_output([basic, detached]) is None
    assert vnc_dxgi.pick_output([virtual]) is virtual


def test_tight_rows_drop_the_row_padding():
    width, height, pitch = 2, 3, 12  # 8 bytes of pixels + 4 of padding per row
    source = bytes(range(pitch * height))
    buffer = ctypes.create_string_buffer(source, len(source))
    rows = vnc_dxgi.tight_rows(ctypes.addressof(buffer), pitch, width, height)
    assert bytes(rows) == source[0:8] + source[12:20] + source[24:32]
    assert vnc_dxgi.tight_rows(ctypes.addressof(buffer), 8, 2, 2) == source[:16]


def test_hresults():
    assert DxgiError(-2005270490, "x").hr == vnc_dxgi.DXGI_ERROR_ACCESS_LOST  # signed, as ctypes gives it
    assert DxgiError(vnc_dxgi.DXGI_ERROR_ACCESS_LOST, "x").transient
    assert not DxgiError(vnc_dxgi.DXGI_ERROR_UNSUPPORTED, "x").transient
    vnc_dxgi._check(0, "ok")
    with pytest.raises(DxgiError):
        vnc_dxgi._check(-2005270489, "AcquireNextFrame")


def test_open_screen_builds_it_when_turned_on(monkeypatch):
    from agent_nexus import vnc
    monkeypatch.setattr(vnc_dxgi, "Duplication", lambda: FakeDup([True]))
    monkeypatch.setattr(vnc_dxgi, "Power", FakePower)
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "dxgi")
    screen = vnc.open_screen("win32")
    assert isinstance(screen, DxgiScreen) and screen.dup is not None
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")
    monkeypatch.setattr(vnc, "Screen", FakeGdi)
    assert isinstance(vnc.open_screen("win32"), FakeGdi)


def test_the_session_capture_job_uses_its_change_flag(monkeypatch):
    """vnc.Session._capture_job: wait_change in acquire, changed from the frame info, no byte compare."""
    from agent_nexus import vnc
    dup = FakeDup([True], frame=b"S" * 16)
    screen = screen_of(dup)
    session = vnc.Session.__new__(vnc.Session)
    session.screen = screen
    _, raw, _, changed, _ = session._capture_job(0.0, 0.0, 0.0, None)
    assert raw == b"S" * 16 and changed  # the first picture: nothing to compare with
    changed = session._capture_job(0.0, 0.0, 0.0, b"S" * 16)[3]
    assert changed is False
    # waiting on a still screen: no capture at all
    assert session._capture_job(0.0, 0.0, 0.01, b"S" * 16)[1] is None
    dup.script = [True]
    dup.frame = b"T" * 16
    _, raw, _, changed, _ = session._capture_job(0.0, 0.0, 0.05, b"S" * 16)
    assert raw == b"T" * 16 and changed is True


# ------------------------------------------------------------------ the ctypes COM layer on fake vtables

def hresult(value):
    """An HRESULT as the C ``long`` a COM method returns (negative for failures)."""
    return value - (1 << 32) if value & 0x80000000 else value


class FakeCom:
    """A COM object in memory: a pointer to a vtable whose ``index``-th entry calls a Python function
    (``methods``: index -> (restype, argtypes after ``this``, fn)). IUnknown::Release is always there."""

    def __init__(self, name, log, methods=None):
        self.name, self.log, self.callbacks = name, log, []
        self.table = (ctypes.c_void_p * 64)()
        methods = dict(methods or {})
        methods.setdefault(vnc_dxgi.RELEASE, (ctypes.c_ulong, (), lambda this: self.log.append(f"{name}.Release") or 0))
        for index, (restype, argtypes, fn) in methods.items():
            callback = vnc_dxgi._FUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn)
            self.callbacks.append(callback)
            self.table[index] = ctypes.cast(callback, ctypes.c_void_p).value
        self.object = ctypes.c_void_p(ctypes.addressof(self.table))  # its first field: the vtable pointer
        self.ptr = ctypes.addressof(self.object)


def put_pointer(address, value):
    ctypes.c_void_p.from_address(address).value = value


def fake_duplication(pitch=12, width=2, height=2, script=()):
    """A :class:`vnc_dxgi.Duplication` on fake device / context / output / duplication / texture objects
    (``script``: AcquireNextFrame's HRESULTs in turn; S_OK presents a frame). -> (duplication, call log,
    the mapped buffer)."""
    log, script = [], list(script)
    V, U = ctypes.c_void_p, vnc_dxgi.U32
    pixels = ctypes.create_string_buffer(bytes(range(pitch * height)), pitch * height)
    staging = FakeCom("staging", log)
    texture = FakeCom("texture", log, {
        vnc_dxgi.TEXTURE2D_GET_DESC: (None, (V,), lambda this, desc: _texture_desc(desc, width, height))})

    def query(this, iid, out):
        assert bytes(ctypes.string_at(iid, 16)) == vnc_dxgi.uuid.UUID(vnc_dxgi.IID_ID3D11Texture2D).bytes_le
        put_pointer(out, texture.ptr)
        log.append("resource.QueryInterface")
        return 0

    resource = FakeCom("resource", log, {vnc_dxgi.QUERY_INTERFACE: (ctypes.c_long, (V, V), query)})

    def acquire(this, timeout, info, out):
        log.append(f"AcquireNextFrame({timeout})")
        hr = script.pop(0) if script else vnc_dxgi.DXGI_ERROR_WAIT_TIMEOUT
        if hr == 0:
            frame = ctypes.cast(info, ctypes.POINTER(vnc_dxgi._FRAME_INFO)).contents
            frame.LastPresentTime, frame.AccumulatedFrames = 123, 1
            put_pointer(out, resource.ptr)
        return hresult(hr)

    def dupl_desc(this, desc):
        d = ctypes.cast(desc, ctypes.POINTER(vnc_dxgi._OUTDUPL_DESC)).contents
        d.ModeDesc.Width, d.ModeDesc.Height = width, height
        d.ModeDesc.RefreshRate.Numerator, d.ModeDesc.RefreshRate.Denominator = 143_856, 1000
        d.Rotation = 1

    dup = FakeCom("dup", log, {
        vnc_dxgi.DUPL_GET_DESC: (None, (V,), dupl_desc),
        vnc_dxgi.DUPL_ACQUIRE: (ctypes.c_long, (U, V, V), acquire),
        vnc_dxgi.DUPL_RELEASE_FRAME: (ctypes.c_long, (), lambda this: log.append("ReleaseFrame") or 0)})

    def output_desc(this, desc):
        d = ctypes.cast(desc, ctypes.POINTER(vnc_dxgi._OUTPUT_DESC)).contents
        d.DesktopCoordinates.left, d.DesktopCoordinates.top = 0, 0
        d.DesktopCoordinates.right, d.DesktopCoordinates.bottom = width, height
        return 0

    def duplicate_output(this, device, out):
        log.append("DuplicateOutput")
        put_pointer(out, dup.ptr)
        return 0

    output = FakeCom("output", log, {
        vnc_dxgi.OUTPUT_GET_DESC: (ctypes.c_long, (V,), output_desc),
        vnc_dxgi.OUTPUT1_DUPLICATE_OUTPUT: (ctypes.c_long, (V, V), duplicate_output)})

    def create_texture(this, desc, initial, out):
        d = ctypes.cast(desc, ctypes.POINTER(vnc_dxgi._TEXTURE2D_DESC)).contents
        assert (d.Usage, d.CPUAccessFlags, d.BindFlags, d.Width) == (3, 0x20000, 0, width)
        log.append("CreateTexture2D")
        put_pointer(out, staging.ptr)
        return 0

    device = FakeCom("device", log, {vnc_dxgi.DEVICE_CREATE_TEXTURE2D: (ctypes.c_long, (V, V, V), create_texture)})

    def copy(this, target, source):
        assert (target, source) == (staging.ptr, texture.ptr)
        log.append("CopyResource")

    def map_(this, target, sub, kind, flags, out):
        assert (target, sub, kind) == (staging.ptr, 0, 1)  # D3D11_MAP_READ
        mapped = ctypes.cast(out, ctypes.POINTER(vnc_dxgi._MAPPED_SUBRESOURCE)).contents
        mapped.pData, mapped.RowPitch = ctypes.addressof(pixels), pitch
        log.append("Map")
        return 0

    context = FakeCom("context", log, {
        vnc_dxgi.CONTEXT_COPY_RESOURCE: (None, (V, V), copy),
        vnc_dxgi.CONTEXT_MAP: (ctypes.c_long, (V, U, U, U, V), map_),
        vnc_dxgi.CONTEXT_UNMAP: (None, (V, U), lambda this, target, sub: log.append("Unmap"))})
    duplication = vnc_dxgi.Duplication.__new__(vnc_dxgi.Duplication)
    duplication.factory = duplication.dup = duplication.staging = duplication.resource = None
    duplication.device, duplication.context, duplication.output = device.ptr, context.ptr, output.ptr
    duplication.keep = (staging, texture, resource, dup, output, device, context, pixels)  # alive while used
    return duplication, log, pixels


def _texture_desc(desc, width, height):
    d = ctypes.cast(desc, ctypes.POINTER(vnc_dxgi._TEXTURE2D_DESC)).contents
    d.Width, d.Height, d.Format, d.MipLevels, d.ArraySize, d.SampleCount = width, height, 87, 1, 1, 1
    d.BindFlags = 0x20  # D3D11_BIND_RENDER_TARGET on the desktop image: not on the staging copy


def test_the_com_layer_duplicates_acquires_copies_and_maps_with_the_row_pitch():
    duplication, log, pixels = fake_duplication(pitch=12, script=[0, vnc_dxgi.DXGI_ERROR_WAIT_TIMEOUT, 0,
                                                                  vnc_dxgi.DXGI_ERROR_ACCESS_LOST])
    duplication.duplicate()
    assert (duplication.left, duplication.top, duplication.width, duplication.height) == (0, 0, 2, 2)
    assert duplication.refresh_hz == 144 and duplication.rotation == 1 and not duplication.in_system_memory
    assert duplication.acquire(16) is True
    source = bytes(pixels.raw)
    assert bytes(duplication.read()) == source[0:8] + source[12:20]  # 8 bytes of pixels, 4 of padding a row
    duplication.release()
    assert log == ["DuplicateOutput", "AcquireNextFrame(16)", "resource.QueryInterface", "CreateTexture2D",
                   "CopyResource", "texture.Release", "Map", "Unmap", "resource.Release", "ReleaseFrame"]
    assert duplication.acquire(0) is None  # DXGI_ERROR_WAIT_TIMEOUT
    del log[:]
    assert duplication.acquire(5) is True
    duplication.read()
    assert "CreateTexture2D" not in log  # the staging texture is reused
    duplication.release()
    with pytest.raises(DxgiError) as lost_error:
        duplication.acquire(5)
    assert lost_error.value.hr == vnc_dxgi.DXGI_ERROR_ACCESS_LOST and lost_error.value.transient
    del log[:]
    duplication.duplicate()  # the same device and output: only the duplication and the staging copy go
    assert log == ["staging.Release", "dup.Release", "DuplicateOutput"]
    del log[:]
    duplication.close()
    assert log == ["dup.Release", "context.Release", "device.Release", "output.Release"]


# ------------------------------------------------------------------ on by default, RDP, dirty rectangles

def test_dxgi_is_the_default_capture_on_windows(monkeypatch):
    from agent_nexus import vnc
    assert vnc_dxgi.DEFAULT is True
    monkeypatch.setattr(vnc_dxgi, "Duplication", lambda: FakeDup([True]))
    monkeypatch.setattr(vnc_dxgi, "Power", FakePower)
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE", raising=False)
    assert isinstance(vnc.open_screen("win32"), DxgiScreen)


def test_a_remote_desktop_session_goes_to_gdi_without_duplicating():
    opened = []
    screen = DxgiScreen(duplication=lambda: opened.append(1) or FakeDup([True]), gdi=FakeGdi, power=FakePower(),
                        remote=True)
    assert screen.pinned and screen.dup is None and not opened and screen.gdi is not None
    assert screen.grab_raw()[0] == b"G" * 16 and not opened  # and it never tries later


def test_remote_session_reads_the_system_metric():
    class User32:
        def __init__(self, value):
            self.value = value

        def GetSystemMetrics(self, index):
            assert index == vnc_dxgi.SM_REMOTESESSION
            return self.value

    assert vnc_dxgi.remote_session(User32(1)) is True
    assert vnc_dxgi.remote_session(User32(0)) is False
    assert vnc_dxgi.remote_session() is False  # not Windows: unknown is no


def test_merge_rects_clips_drops_and_falls_back_to_the_whole_picture():
    merge = vnc_dxgi.merge_rects
    assert merge([], 100, 50) == []
    assert merge([(10, 10, 10, 20), (-5, -5, 0, 0), (200, 0, 300, 10)], 100, 50) == []  # empty or outside
    assert merge([(90, 40, 120, 60)], 100, 50) == [(90, 40, 100, 50)]  # clipped
    assert merge([(0, 0, 50, 50), (10, 10, 20, 20), (0, 0, 50, 50)], 100, 50) == [(0, 0, 50, 50)]  # inside one
    assert merge([(0, 0, 10, 10), (20, 20, 30, 30)], 100, 50) == [(0, 0, 10, 10), (20, 20, 30, 30)]
    many = [(i, 0, i + 1, 1) for i in range(0, 80, 2)]
    assert merge(many, 100, 50, max_regions=32) == [(0, 0, 100, 50)]
    assert merge([(0, 0, 90, 50)], 100, 50) == [(0, 0, 100, 50)]  # most of it: the whole picture
    assert vnc_dxgi.bounding_box([(5, 6, 10, 12), (1, 9, 4, 20)]) == (1, 6, 10, 20)
    assert vnc_dxgi.bounding_box([]) == ()


def test_copy_regions_patches_only_the_dirty_parts_of_the_kept_picture():
    width, height, pitch = 4, 3, 20  # 16 bytes of pixels a row, 4 of padding
    source = ctypes.create_string_buffer(bytes(range(100, 100 + pitch * height)), pitch * height)
    target = bytearray(b"\x00" * width * 4 * height)
    vnc_dxgi.copy_regions(target, ctypes.addressof(source), pitch, width, [(1, 1, 3, 2)])
    row = bytes(target[16:32])
    assert row[:4] == b"\x00" * 4 and row[12:] == b"\x00" * 4
    assert row[4:12] == bytes(source.raw[pitch + 4:pitch + 12])
    assert target[:16] == b"\x00" * 16 and target[32:] == b"\x00" * 16


class DirtyDup(FakeDup):
    """A duplication whose frames come with dirty regions (``regions``: one list per presented frame)."""

    def __init__(self, script, regions, **kwargs):
        super().__init__(script, **kwargs)
        self.region_script = list(regions)
        self.regions = None

    def acquire(self, timeout_ms):
        present = super().acquire(timeout_ms)
        self.regions = self.region_script.pop(0) if present and self.region_script else None
        return present


def test_a_frame_whose_dirty_rectangles_cover_nothing_is_no_change():
    dup = DirtyDup([True, True, True], [[(0, 0, 2, 2)], [], [(1, 0, 2, 1)]], frames=[b"A" * 16, b"A" * 16, b"B" * 16])
    screen = screen_of(dup)
    assert screen.grab_raw()[2] is None and screen.dirty_box is None  # the first picture: unknown
    raw, _, changed = screen.grab_raw()  # presented, but nothing in the picture changed: like the pointer
    assert changed is False and screen.dirty_box == () and dup.reads == 1
    raw, _, changed = screen.grab_raw()
    assert changed is True and raw == b"B" * 16 and screen.dirty_box == (1, 0, 2, 1)


def test_the_com_layer_reads_dirty_rects_and_copies_only_those_regions():
    """GetFrameMoveRects / GetFrameDirtyRects after the acquire; the next read copies their regions with
    CopySubresourceRegion into the staging texture and patches the kept picture, never the whole one."""
    width, height, pitch = 8, 8, 32
    duplication, log, pixels = fake_duplication(pitch=pitch, width=width, height=height, script=[0, 0])
    V, U = ctypes.c_void_p, vnc_dxgi.U32
    dirty = [(2, 3, 4, 5)]
    move = [((0, 0), (6, 6, 8, 8))]
    keep = []

    def frame_metadata(info):
        frame = ctypes.cast(info, ctypes.POINTER(vnc_dxgi._FRAME_INFO)).contents
        frame.TotalMetadataBufferSize = 256

    def get_moves(this, size, buffer, need):
        rects = (vnc_dxgi._MOVE_RECT * len(move)).from_address(buffer)
        for slot, ((sx, sy), (l, t, r, b)) in zip(rects, move):
            slot.SourceX, slot.SourceY = sx, sy
            slot.Destination.left, slot.Destination.top, slot.Destination.right, slot.Destination.bottom = l, t, r, b
        ctypes.c_uint32.from_address(need).value = ctypes.sizeof(vnc_dxgi._MOVE_RECT) * len(move)
        log.append("GetFrameMoveRects")
        return 0

    def get_dirty(this, size, buffer, need):
        rects = (vnc_dxgi._RECT * len(dirty)).from_address(buffer)
        for slot, (l, t, r, b) in zip(rects, dirty):
            slot.left, slot.top, slot.right, slot.bottom = l, t, r, b
        ctypes.c_uint32.from_address(need).value = ctypes.sizeof(vnc_dxgi._RECT) * len(dirty)
        log.append("GetFrameDirtyRects")
        return 0

    boxes = []

    def copy_region(this, target, sub, x, y, z, source, source_sub, box):
        b = ctypes.cast(box, ctypes.POINTER(vnc_dxgi._BOX)).contents
        boxes.append((x, y, b.left, b.top, b.right, b.bottom))
        log.append("CopySubresourceRegion")

    dup_object = next(item for item in duplication.keep if getattr(item, "name", "") == "dup")
    context_object = next(item for item in duplication.keep if getattr(item, "name", "") == "context")
    for target, index, restype, argtypes, fn in (
            (dup_object, vnc_dxgi.DUPL_GET_MOVE_RECTS, ctypes.c_long, (U, V, V), get_moves),
            (dup_object, vnc_dxgi.DUPL_GET_DIRTY_RECTS, ctypes.c_long, (U, V, V), get_dirty),
            (context_object, vnc_dxgi.CONTEXT_COPY_SUBRESOURCE_REGION, None, (V, U, U, U, U, V, U, V), copy_region)):
        callback = vnc_dxgi._FUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn)
        keep.append(callback)
        target.table[index] = ctypes.cast(callback, ctypes.c_void_p).value
    acquire_index = vnc_dxgi.DUPL_ACQUIRE
    original = ctypes.cast(dup_object.table[acquire_index], ctypes.c_void_p).value
    plain_acquire = vnc_dxgi._FUNCTYPE(ctypes.c_long, ctypes.c_void_p, U, V, V)(original)

    def acquire(this, timeout, info, out):
        hr = plain_acquire(this, timeout, info, out)
        if hr == 0:
            frame_metadata(info)
        return hr

    callback = vnc_dxgi._FUNCTYPE(ctypes.c_long, ctypes.c_void_p, U, V, V)(acquire)
    keep.append(callback)
    dup_object.table[acquire_index] = ctypes.cast(callback, ctypes.c_void_p).value

    duplication.duplicate()
    assert duplication.acquire(16) is True
    assert duplication.regions == [(6, 6, 8, 8), (2, 3, 4, 5)]
    first = bytes(duplication.read())  # nothing kept yet: the whole picture
    duplication.release()
    assert "CopyResource" in log and "CopySubresourceRegion" not in log and len(first) == width * height * 4
    source = bytes(pixels.raw)
    ctypes.memmove(pixels, b"\xff" * len(source), len(source))  # the screen changes everywhere ...
    del log[:]
    assert duplication.acquire(16) is True
    second = duplication.read()  # ... but only the dirty regions are taken
    duplication.release()
    assert "CopyResource" not in log and log.count("CopySubresourceRegion") == 2
    assert boxes == [(6, 6, 6, 6, 8, 8), (2, 3, 2, 3, 4, 5)]
    row = width * 4
    for y in range(height):
        for x in range(width):
            px = second[y * row + x * 4:y * row + x * 4 + 4]
            inside = (6 <= x < 8 and 6 <= y < 8) or (2 <= x < 4 and 3 <= y < 5)
            assert (px == b"\xff" * 4) == inside, (x, y)
    assert first != second and isinstance(second, bytes)
    del keep


def test_pick_output_takes_the_monitor_at_the_asked_origin_when_its_size_differs():
    outputs = [{"rect": (0, 0, 1920, 1080), "attached": True, "vendor": 0x10DE, "flags": 0},
               {"rect": (1920, 0, 4480, 1440), "attached": True, "vendor": 0x10DE, "flags": 0}]
    assert vnc_dxgi.pick_output(outputs, (1920, 0, 2560, 1440)) is outputs[1]
    assert vnc_dxgi.pick_output(outputs, (1920, 0, 2048, 1152)) is outputs[1]  # listed at another DPI scale
    assert vnc_dxgi.pick_output(outputs, (5000, 0, 100, 100)) is None


def test_a_capture_opened_again_and_again_logs_its_reasons_once(caplog):
    """A disconnected RDP session: vnc.Session._recapture opens a new DxgiScreen every retry; "DXGI capture
    unavailable" and the Power tick's "no input" were logged by each of them, four lines a second for hours."""
    import logging
    caplog.set_level(logging.INFO, logger=vnc_dxgi.log.name)
    for _ in range(3):
        screen = DxgiScreen(duplication=lambda: FakeDup([True]), gdi=FakeGdi, power=FakePower(), remote=True)
        assert screen.pinned
    assert sum("DXGI capture unavailable" in r.getMessage() for r in caplog.records) == 1
    caplog.clear()
    kernel32, user32 = FakeKernel32(), FakeUser32()
    kernel32.tick = user32.last_input + int(vnc_dxgi.DISPLAY_IDLE_SECONDS * 1000) + 1
    for _ in range(3):
        power = vnc_dxgi.Power(kernel32, user32)
        power.keep_awake()
        power.tick()
        assert not power.display  # each lets go of the display
    assert sum("no input for" in r.getMessage() for r in caplog.records) == 1
    user32.last_input = kernel32.tick - 500
    power.tick()
    assert sum("input again" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("active", [False, True])
def test_capture_power_is_untouched_for_passive_and_preserved_for_active(active):
    class Probe(FakePower):
        def tick(self):
            self.calls.append("tick")

    power = Probe()
    screen = DxgiScreen(duplication=lambda: FakeDup([True]), gdi=FakeGdi,
                        power=power, wake=active, remote=False, manage_power=active)
    try:
        screen._power_tick()
    finally:
        screen.close()
    assert power.calls == (["dpi", "awake", "wake", "tick", "release"] if active else ["dpi"])


def test_passive_capture_failure_does_not_release_an_unacquired_power_request(monkeypatch):
    power = FakePower()
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic GDI failure")

    monkeypatch.setattr(DxgiScreen, "_to_gdi", fail)
    with pytest.raises(RuntimeError, match="synthetic GDI failure"):
        DxgiScreen(duplication=lambda: (_ for _ in ()).throw(lost()), gdi=FakeGdi,
                   power=power, wake=False, remote=False, manage_power=False)
    assert power.calls == ["dpi"]
