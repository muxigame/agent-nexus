"""The notice on the screen of a computer that somebody controls (``anx __notice``, started by controlled.py).

A dark pill in the bottom right corner: who controls this computer, a button that hides it and one that ends it. After a
few seconds it shrinks to a word, and opens again under the mouse; it can be dragged elsewhere. Hidden, it is back with
the next viewer; the active connections (owner-exec.js) end a session as well. :class:`Pill` is all of it but the
window, which each system has its own way for (notice_win.py, notice_mac.py, notice_x11.py): they show the picture, pass
the mouse on, and say when the person here -- not a viewer -- uses the mouse or the keyboard.
"""
from __future__ import annotations

import contextlib
import logging
import subprocess
import sys
import threading
import time
from functools import lru_cache
from queue import Empty, SimpleQueue
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

from .controlled import NO_SCREEN

log = logging.getLogger("agent_nexus.notice")
#: how long it stays open by itself
OPEN_S = 6.0
#: the window's loop calls :meth:`Pill.tick` this often
TICK_S = 0.1
#: a mouse that moved less than this (pixels, without a pause of MOVE_GAP_S) is a desk that shook
MOVE_PX = 8
MOVE_GAP_S = 0.4
#: "the person here is using it" is said at most this often (controlled.HOLD_S is longer)
SAY_S = 0.3
#: from the edges of the screen
MARGIN = 16

BACK, TEXT, DIM = (17, 24, 39, 238), (255, 255, 255, 255), (156, 163, 175, 255)
LIVE, AWAY = (96, 165, 250, 255), (251, 191, 36, 255)
#: what it says, its color, and the color behind it under the mouse
BUTTONS = {"hide": ("隐藏", (209, 213, 219, 255), (255, 255, 255, 34)), "end": ("断开", (248, 113, 113, 255), (239, 68, 68, 70))}
HEIGHT, SMALL = 38, 28
FONTS = {
    "win32": (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
    "darwin": ("/System/Library/Fonts/Hiragino Sans GB.ttc", "/System/Library/Fonts/STHeiti Medium.ttc"),
}


@lru_cache
def _font_path() -> str | None:
    for path in FONTS.get(sys.platform, ()):
        with contextlib.suppress(OSError):
            ImageFont.truetype(path, 12)
            return path
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            return subprocess.run(["fc-match", "-f", "%{file}", "sans-serif:lang=zh-cn"], capture_output=True, text=True,
                                  timeout=5, check=True).stdout or None
    return None


@lru_cache
def _font(size: int):
    path = _font_path()
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)


def names(viewers: list[dict]) -> str:
    unique = list(dict.fromkeys(str(viewer["name"]) for viewer in viewers))
    return "、".join(unique) if len(unique) <= 2 else f"{unique[0]} 等 {len(unique)} 台设备"


def since(seconds: float) -> str:
    minutes = int(seconds // 60)
    return "刚刚" if minutes < 1 else f"{minutes} 分钟" if minutes < 60 else f"{minutes // 60} 小时 {minutes % 60} 分钟"


class Pill:
    """What the notice says and does. ``say(op)``: to controlled.py ("local", "end"). Used on the window's thread, but for
    :meth:`show`."""

    def __init__(self, say: Callable[[str], None]):
        self.say = say
        self.news: SimpleQueue = SimpleQueue()
        self.viewers: list[dict] = []
        self.local = False
        self.open_until = 0.0
        #: the mouse is over it, and over which of its buttons
        self.hover = False
        self.hot = ""
        #: button -> from where to where, in the picture
        self.buttons: dict[str, tuple[int, int]] = {}
        #: the person here has hidden it
        self.hidden = False
        self.drawn: Any = None
        self.moved = self.moved_at = self.said_at = 0.0
        self.told = False

    def show(self, *, viewers: list[dict], local: bool) -> None:
        self.news.put((viewers, local))

    @property
    def visible(self) -> bool:
        return bool(self.viewers) and not self.hidden

    @property
    def open(self) -> bool:
        return self.hover or time.monotonic() < self.open_until

    def tick(self) -> bool:
        """Whether it looks different now (:meth:`image`), while it is :attr:`visible`."""
        with contextlib.suppress(Empty):
            while True:
                viewers, local = self.news.get_nowait()
                # somebody came or left; the first time the person here takes over: what that does is said once
                if viewers != self.viewers or local and not self.told:
                    self.open_until = time.monotonic() + OPEN_S
                if any(viewer not in self.viewers for viewer in viewers):
                    self.hidden = False
                self.told = self.told or local
                self.viewers, self.local = viewers, local
        return self.visible and self._look() != self.drawn

    def _look(self) -> tuple:
        """(text, what follows it dimmed, open?, the button lit, the person here goes first?)"""
        who = names(self.viewers)
        doing = "查看" if all(viewer.get("passive") for viewer in self.viewers) else "控制"
        if not self.open:
            return f"{who} {'已暂停' if self.local else doing + '中'}", "", False, "", self.local
        if self.local:
            return f"你在操作，{who} 暂停控制", "", True, self.hot, True
        time_here = since(time.time() - min((viewer["since"] for viewer in self.viewers), default=0)) if self.hover else ""
        return f"{who} 正在{doing}这台电脑", time_here, True, self.hot, False

    def image(self, scale: float) -> Image.Image:
        """It as it is now, RGBA."""
        text, after, is_open, hot, local = self.drawn = self._look()

        def px(value: float) -> int:
            return round(value * scale)
        font, height = _font(px(13 if is_open else 12)), px(HEIGHT if is_open else SMALL)
        pad, dot, gap = px(15 if is_open else 11), px(8 if is_open else 7), px(9 if is_open else 7)
        width = pad + dot + gap + round(font.getlength(text))
        after_x = width + px(8)
        if after:
            width = after_x + round(font.getlength(after))
        self.buttons, line = {}, width + px(13)
        if is_open:
            width = line + px(5)
            for button, (label, _color, _lit) in BUTTONS.items():
                self.buttons[button] = (width, width := width + round(font.getlength(label)) + px(22))
            width += px(5)
        else:
            width += pad
        image = Image.new("RGBA", (width, height))
        draw = ImageDraw.Draw(image)
        # drawn twice as large for the round ends: PIL's own are jagged
        shape = Image.new("L", (width * 4, height * 4))
        ImageDraw.Draw(shape).rounded_rectangle((0, 0, width * 4 - 1, height * 4 - 1), radius=height * 2, fill=BACK[3])
        image.paste(BACK[:3], (0, 0), shape.resize((width, height), Image.LANCZOS))
        image.putalpha(shape.resize((width, height), Image.LANCZOS))

        def blob(box: tuple[float, float, float, float], color: tuple) -> None:
            left, top, right, bottom = box
            big = Image.new("RGBA", (round(right - left) * 4, round(bottom - top) * 4), (*color[:3], 0))
            ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius=big.height // 2, fill=color)
            image.alpha_composite(big.resize((big.width // 4, big.height // 4), Image.LANCZOS), (round(left), round(top)))
        middle = height / 2
        blob((pad, middle - dot / 2, pad + dot, middle + dot / 2), AWAY if local else LIVE)
        draw.text((pad + dot + gap, middle), text, font=font, fill=TEXT, anchor="lm")
        if after:
            draw.text((after_x, middle), after, font=font, fill=DIM, anchor="lm")
        if is_open:
            draw.line((line, middle - px(8), line, middle + px(8)), fill=(75, 85, 99, 255), width=max(1, px(1)))
        for button, (left, right) in self.buttons.items():
            label, color, lit = BUTTONS[button]
            if button == hot:
                blob((left, px(5), right, height - px(5)), lit)
            draw.text(((left + right) / 2, middle), label, font=font, fill=color, anchor="mm")
        return image

    # -- the mouse on it (x in the picture's pixels; None: it left)
    def at(self, x: float | None) -> None:
        if self.hover and x is None:
            self.open_until = time.monotonic() + 1.0
        self.hover = x is not None
        self.hot = self.on_button(x) if x is not None else ""

    def on_button(self, x: float) -> str:
        return next((button for button, (left, right) in self.buttons.items() if left <= x < right), "")

    def click(self, x: float) -> None:
        button = self.on_button(x)
        if button == "end":
            self.say("end")
        elif button == "hide":
            self.hidden, self.hover, self.hot, self.drawn = True, False, "", None

    # -- the person here
    def used(self, moved: float | None = None) -> None:
        """They moved the mouse (``moved`` pixels), or pressed or turned something."""
        now = time.monotonic()
        if moved is not None:
            self.moved = moved + (self.moved if now - self.moved_at < MOVE_GAP_S else 0.0)
            self.moved_at = now
            if self.moved < MOVE_PX:
                return
        if now - self.said_at >= SAY_S:
            self.said_at = now
            self.say("local")


def window(pill: Pill):
    """This system's window: ``run()`` on the main thread until ``close()``, from any thread. Raises without a screen."""
    if sys.platform == "win32":
        from .notice_win import Window
    elif sys.platform == "darwin":
        from .notice_mac import Window
    else:
        from .notice_x11 import Window
    return Window(pill)


def main() -> int:
    from .child import Link, _LinkLog, take_stdio
    stdin, stdout = take_stdio()
    writing = threading.Lock()

    def send(line: bytes) -> None:
        with writing, contextlib.suppress(OSError, ValueError):
            stdout.write(line)
            stdout.flush()
    link = Link(send, {})
    pill = Pill(link.note)
    link.handlers = {"start": pill.show, "show": pill.show}
    root = logging.getLogger()
    root.handlers[:] = [_LinkLog(link)]
    root.setLevel(logging.INFO)
    try:
        shown = window(pill)
    except Exception as exc:  # noqa: BLE001 -- no display, no X extension: remote control works without the notice
        log.info("no notice on this computer's screen: %s", str(exc) or type(exc).__name__)
        return NO_SCREEN

    def read() -> None:
        with contextlib.suppress(OSError, ValueError):
            while line := stdin.readline():
                link.received(line)
        shown.close()
    threading.Thread(target=read, name="link-in", daemon=True).start()
    shown.run()
    return 0
