"""The notice's window on X11 (notice.py): one the window manager leaves alone, so it takes no focus and stays on top.

The person at the computer is told from the viewers by the device: theirs is a real one, the viewers' input comes from the
server's two XTEST devices (vnc.X11Input). On Wayland only X programs are seen and heard, which is all that a remote
desktop through XWayland can control, too.
"""
from __future__ import annotations

import math
import re
import select
import struct
import time

from PIL import Image, ImageChops
from Xlib import X, display
from Xlib.ext import shape, xinput

from .notice import MARGIN, TICK_S, Pill

RAW = (xinput.RawKeyPress, xinput.RawButtonPress, xinput.RawMotion)


def raw_event(data: bytes) -> tuple[int, dict[int, float]]:
    """(the real device behind it, its axes' values) of an XI_Raw* event, from after its type on."""
    source, words = struct.unpack_from("=HH", data, 10)
    mask = data[22:22 + 4 * words]
    axes = [bit for bit in range(8 * len(mask)) if mask[bit >> 3] >> (bit & 7) & 1]
    values = struct.iter_unpack("=iI", data[22 + 4 * words:22 + 4 * words + 8 * len(axes)])
    return source, {axis: whole + part / 2 ** 32 for axis, (whole, part) in zip(axes, values)}


class Window:
    def __init__(self, pill: Pill):
        self.pill = pill
        self.display = display.Display()
        self.display.set_error_handler(lambda *_args: None)  # a device that was unplugged while it was asked about
        self.screen = self.display.screen()
        self.root = self.screen.root
        for extension in (xinput.extname, shape.extname):
            if not self.display.has_extension(extension):
                raise RuntimeError(f"no {extension} extension")
        found = re.search(r"^Xft\.dpi:\s*(\d+)", self._text("RESOURCE_MANAGER"), re.M)
        self.scale = max(1.0, int(found[1]) / 96) if found else 1.0
        # a compositor blends a window that has alpha; without one its round ends are cut out
        self.blended = bool(self.display.get_selection_owner(self.display.intern_atom(f"_NET_WM_CM_S{self.display.get_default_screen()}")))
        alpha = [visual.visual_id for depth in self.screen.allowed_depths if depth.depth == 32 for visual in depth.visuals
                 if visual.visual_class == X.TrueColor]
        self.blended = self.blended and bool(alpha)
        visual = alpha[0] if self.blended else self.screen.root_visual
        self.depth = 32 if self.blended else self.screen.root_depth
        self.window = self.root.create_window(
            0, 0, 1, 1, 0, self.depth, X.InputOutput, visual, background_pixel=0, border_pixel=0, override_redirect=True,
            colormap=self.root.create_colormap(visual, X.AllocNone),
            event_mask=X.PointerMotionMask | X.EnterWindowMask | X.LeaveWindowMask | X.ButtonPressMask | X.ButtonReleaseMask)
        self.window.set_wm_name("Agent Nexus")
        self.gc = self.window.create_gc()
        # 2.2: raw events also while a program holds the pointer, and with their real device
        xinput.XIQueryVersion(display=self.display.display, opcode=self.display.display.get_extension_major(xinput.extname),
                              major_version=2, minor_version=2)
        self.root.xinput_select_events([(xinput.AllMasterDevices, sum(1 << kind for kind in RAW))])
        self.devices: dict[int, tuple[bool, bool]] = {}
        self.area = None
        self.place = (0, 0, 0, 0)
        self.shown = self.closed = False
        #: where on the notice it was taken to be dragged, and where an absolute device pointed last
        self.grip: tuple[int, int] | None = None
        self.at: tuple[float, float] | None = None
        self.display.sync()

    def _text(self, name: str) -> str:
        found = self.root.get_full_property(self.display.intern_atom(name), X.AnyPropertyType)
        value = found.value if found else b""
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)

    def _device(self, source: int) -> tuple[bool, bool]:
        """(a real one?, does it give places rather than moves?)"""
        if source not in self.devices:
            found = self.display.xinput_query_device(source).devices[0]
            self.devices[source] = ("XTEST" not in str(found.name), any(
                one.type == xinput.ValuatorClass and one.number == 0 and one.mode == 1 for one in found.classes))
        return self.devices[source]

    def _raw(self, event) -> None:
        source, axes = raw_event(bytes(event.data))
        real, absolute = self._device(source)
        if not real:
            self.at = None
        elif event.evtype != xinput.RawMotion:
            self.pill.used()
        elif absolute:
            last = self.at
            self.at = (axes.get(0, last[0] if last else 0.0), axes.get(1, last[1] if last else 0.0))
            self.pill.used(math.dist(last, self.at) if last else 0.0)
        else:
            self.pill.used(math.hypot(axes.get(0, 0.0), axes.get(1, 0.0)))

    def _event(self, event) -> None:
        if event.type == X.MotionNotify:
            if self.grip is not None:
                self.place = (event.root_x - self.grip[0], event.root_y - self.grip[1], *self.place[2:])
                self.window.configure(x=self.place[0], y=self.place[1])
            else:
                self.pill.at(event.event_x)
        elif event.type == X.EnterNotify:
            self.pill.at(event.event_x)
        elif event.type == X.LeaveNotify:
            if self.grip is None:
                self.pill.at(None)
        elif event.type == X.ButtonPress and event.detail == 1:
            if not self.pill.on_button(event.event_x):
                self.grip = (event.event_x, event.event_y)
        elif event.type == X.ButtonRelease and event.detail == 1:
            if self.grip is None:
                self.pill.click(event.event_x)
            self.grip = None
        elif getattr(event, "evtype", None) in RAW:
            self._raw(event)

    def _corner(self) -> tuple[int, int]:
        """The bottom right corner of what panels leave free on the main monitor."""
        right, bottom = self.screen.width_in_pixels, self.screen.height_in_pixels
        if self.display.has_extension("RANDR"):
            monitors = self.root.xrandr_get_monitors().monitors
            if monitors:
                main = next((one for one in monitors if one.primary), monitors[0])
                right, bottom = main.x + main.width_in_pixels, main.y + main.height_in_pixels
        free = self.root.get_full_property(self.display.intern_atom("_NET_WORKAREA"), X.AnyPropertyType)
        if free and len(free.value) >= 4:
            x, y, width, height = free.value[:4]
            right, bottom = min(right, x + width), min(bottom, y + height)
        return right, bottom

    def _paint(self, image: Image.Image) -> None:
        width, height = image.size
        red, green, blue, alpha = image.split()
        if self.blended:
            red, green, blue = (ImageChops.multiply(band, alpha) for band in (red, green, blue))
        else:
            cut = alpha.point(lambda value: 255 if value > 100 else 0).convert("1")
            mask = self.window.create_pixmap(width, height, 1)
            mask.put_pil_image(mask.create_gc(foreground=1, background=0), 0, 0, cut)
            self.window.shape_mask(shape.SO.Set, shape.SK.Bounding, 0, 0, mask)
            mask.free()
        little = self.display.display.info.image_byte_order == X.LSBFirst
        bands = (blue, green, red, alpha) if little else (alpha, red, green, blue)
        pixmap = self.window.create_pixmap(width, height, self.depth)
        pixmap.put_image(self.gc, 0, 0, width, height, X.ZPixmap, self.depth, 0, Image.merge("RGBA", bands).tobytes())
        self.window.change_attributes(background_pixmap=pixmap)  # the server draws it from now on
        pixmap.free()

    def _tick(self) -> None:
        fresh = self.pill.tick()
        if self.shown and not self.pill.visible:
            self.shown = False
            self.window.unmap()
            self.display.flush()
        if not fresh or self.grip is not None:
            return
        image, corner = self.pill.image(self.scale), self._corner()
        if corner == self.area:  # where it is, or was dragged to: its right end stays
            right, bottom = self.place[0] + self.place[2], self.place[1] + self.place[3]
        else:
            right, bottom = (edge - round(MARGIN * self.scale) for edge in corner)
        self.area = corner
        self.place = (right - image.width, bottom - image.height, *image.size)
        self._paint(image)
        self.window.configure(x=self.place[0], y=self.place[1], width=image.width, height=image.height, stack_mode=X.Above)
        if not self.shown:
            self.shown = True
            self.window.map()
        self.window.clear_area()
        self.display.flush()

    def run(self) -> None:
        due = 0.0
        while not self.closed:
            if not self.display.pending_events():
                select.select([self.display], [], [], max(0.0, due - time.monotonic()))
            while self.display.pending_events():
                self._event(self.display.next_event())
            if time.monotonic() >= due:
                due = time.monotonic() + TICK_S
                self._tick()
        self.display.close()

    def close(self) -> None:
        self.closed = True
