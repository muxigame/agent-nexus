"""The clipboard of an X11 desktop, XWayland included (python-xlib): no helper program needed, a copy is offered in every
format at once (each file manager reads another one), and a change is told by the server.

On X11 whoever copied answers every paste, so one thread here does that for as long as this process lives, whichever
sessions come and go meanwhile (:func:`shared`)."""
from __future__ import annotations

import collections
import contextlib
import logging
import os
import select
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

log = logging.getLogger(__name__)
TEXT_TYPES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "STRING")
FILE_TYPES = ("x-special/gnome-copied-files", "text/uri-list")
#: more than this goes piece by piece (the protocol's INCR)
CHUNK = 200_000
ANSWER_S = 5.0
_lock = threading.Lock()
_shared: "X11Clipboard | None" = None


def shared() -> "X11Clipboard":
    global _shared
    with _lock:
        if _shared is None:
            _shared = X11Clipboard()
        return _shared


class X11Clipboard:
    features = ("clip-text", "clip-image", "clip-files")

    def __init__(self) -> None:
        #: how often another program (or this one) copied something
        self.changes = 0
        self.wake = os.pipe()
        self._open()

    def _open(self) -> None:
        """Connect; once more after the X server ended the connection (another login, a restarted XWayland)."""
        from Xlib import X, display
        from Xlib.ext import xfixes
        self.X = X
        self.display = display.Display()
        self.display.set_error_handler(lambda *_args: None)  # a window that asked and is gone
        self.window = self.display.screen().root.create_window(-10, -10, 1, 1, 0, X.CopyFromParent, event_mask=X.PropertyChangeMask)
        self.atom = {name: self.display.intern_atom(name) for name in
                     ("CLIPBOARD", "TARGETS", "TIMESTAMP", "INCR", "ATOM", "INTEGER", "ANX_CLIP", "ANX_TIME", "image/png", *TEXT_TYPES, *FILE_TYPES)}
        self.display.xfixes_query_version()
        self.display.xfixes_select_selection_input(self.window, self.atom["CLIPBOARD"], 7)  # set, its window closed, its program gone
        self.fixes = self.display.query_extension("XFIXES").first_event + xfixes.XFixesSelectionNotify
        #: what this program copied: atom -> bytes, since the server's time
        self.held: dict[int, bytes] = {}
        self.since = 0
        #: big answers under way: (window, property) -> [window, type, what is left]
        self.sending: dict[tuple[int, int], list] = {}
        self.answer: Any = None
        self.properties: collections.deque = collections.deque(maxlen=64)
        self.jobs: collections.deque = collections.deque()
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._run, name="anx-x11-clip", daemon=True)
        self.thread.start()

    # -- the thread that owns the connection
    def _run(self) -> None:
        try:
            while True:
                self._pump(lambda: self.jobs)
                job, future = self.jobs.popleft()
                try:
                    future.set_result(job())
                except (OSError, self._closed()):
                    raise
                except Exception as exc:
                    future.set_exception(exc)
        except Exception as exc:
            log.info("the X11 clipboard is gone: %s", exc)
            self.error = exc
            with contextlib.suppress(Exception):
                future.set_exception(exc)
            for _job, future in self.jobs:
                future.set_exception(exc)

    @staticmethod
    def _closed() -> type[Exception]:
        from Xlib.error import ConnectionClosedError
        return ConnectionClosedError

    def _pump(self, done: Callable[[], Any], timeout: float | None = None) -> bool:
        """Answer other programs until ``done()``."""
        end = None if timeout is None else time.monotonic() + timeout
        while not done():
            if self.display.pending_events():
                self._event(self.display.next_event())
                continue
            left = None if end is None else end - time.monotonic()
            if left is not None and left <= 0:
                return False
            if self.wake[0] in select.select([self.display, self.wake[0]], [], [], left)[0]:
                os.read(self.wake[0], 4096)
        return True

    def _do(self, job: Callable[[], Any]) -> Any:
        with _lock:
            if self.error is not None:
                self._open()
                self.changes += 1
        future: Future = Future()
        self.jobs.append((job, future))
        os.write(self.wake[1], b"x")
        return future.result(ANSWER_S * 4)

    def _event(self, event: Any) -> None:
        X = self.X
        if event.type == self.fixes:
            self.changes += 1
        elif event.type == X.SelectionRequest:
            self._serve(event)
        elif event.type == X.SelectionClear and (event.time == 0 or (event.time - self.since) & 0xFFFFFFFF < 0x80000000):
            self.held = {}
        elif event.type == X.SelectionNotify:
            self.answer = event
        elif event.type == X.PropertyNotify:
            if event.window.id == self.window.id:
                self.properties.append(event)
            elif event.state == X.PropertyDelete:
                self._more((event.window.id, event.atom))

    # -- a paste elsewhere
    def _serve(self, request: Any) -> None:
        from Xlib.protocol import event
        window, target, where = request.requestor, request.target, request.property or request.target
        atom, ok = self.atom, bool(self.held)
        if not ok:
            pass
        elif target == atom["TARGETS"]:
            window.change_property(where, atom["ATOM"], 32, [target, atom["TIMESTAMP"], *self.held])
        elif target == atom["TIMESTAMP"]:
            window.change_property(where, atom["INTEGER"], 32, [self.since])
        elif target not in self.held:
            ok = False
        elif len(self.held[target]) <= CHUNK:
            window.change_property(where, target, 8, self.held[target])
        else:
            window.change_attributes(event_mask=self.X.PropertyChangeMask)
            self.sending[window.id, where] = [window, target, memoryview(self.held[target])]
            window.change_property(where, atom["INCR"], 32, [len(self.held[target])])
        window.send_event(event.SelectionNotify(time=request.time, requestor=window, selection=request.selection, target=target,
                                                property=where if ok else self.X.NONE))
        self.display.flush()

    def _more(self, key: tuple[int, int]) -> None:
        now = self.sending.get(key)
        if now is None:
            return
        window, kind, left = now
        window.change_property(key[1], kind, 8, bytes(left[:CHUNK]))
        now[2] = left[CHUNK:]
        if not left:  # an empty piece is the end
            del self.sending[key]
        self.display.flush()

    # -- a copy elsewhere
    def _take(self) -> tuple[bytes, int]:
        found = self.window.get_property(self.atom["ANX_CLIP"], self.X.AnyPropertyType, 0, 0x1FFFFFFF, True)
        if found is None:
            return b"", 0
        value = found.value
        return (value.encode("latin-1") if isinstance(value, str) else value if found.format == 32 else bytes(value)), found.property_type

    def _convert(self, target: int) -> Any:
        self.answer = None
        self.window.convert_selection(self.atom["CLIPBOARD"], target, self.atom["ANX_CLIP"], self.X.CurrentTime)
        if not self._pump(lambda: self.answer is not None and self.answer.target == target, ANSWER_S):
            raise TimeoutError("the program that copied does not answer")
        if self.answer.property == self.X.NONE:
            return None
        self.properties.clear()
        value, kind = self._take()
        if kind != self.atom["INCR"]:
            return value
        parts = []
        while self._pump(lambda: any(e.state == self.X.PropertyNewValue and e.atom == self.atom["ANX_CLIP"] for e in self.properties), ANSWER_S):
            self.properties.clear()
            value, _kind = self._take()
            if not value:
                return b"".join(parts)
            parts.append(value)
        raise TimeoutError("the program that copied stopped answering")

    def _read(self) -> dict | None:
        from .desktop_clipboard import paths_from_uris
        have = dict(self.held)

        def get(name: str) -> bytes | None:
            return have.get(self.atom[name]) if self.held else self._convert(self.atom[name])
        if not have:
            if self.display.get_selection_owner(self.atom["CLIPBOARD"]) == self.X.NONE:
                return None
            have = dict.fromkeys(self._convert(self.atom["TARGETS"]) or ())
        there = [name for name, atom in self.atom.items() if atom in have]
        for name in FILE_TYPES:
            if name in there and (paths := paths_from_uris((get(name) or b"").decode("utf-8", "replace"))):
                return {"kind": "files", "paths": paths}
        for name in TEXT_TYPES:
            if name in there:
                return {"kind": "text", "text": (get(name) or b"").decode("latin-1" if name == "STRING" else "utf-8", "replace")}
        if "image/png" in there:
            return {"kind": "image", "data": get("image/png")}
        return None

    def _own(self, held: dict[str, bytes]) -> None:
        clipboard, stamp = self.atom["CLIPBOARD"], self.atom["ANX_TIME"]
        self.properties.clear()
        self.window.change_property(stamp, self.atom["INTEGER"], 32, [0])
        self._pump(lambda: any(e.atom == stamp for e in self.properties), ANSWER_S)
        self.since = next((e.time for e in self.properties if e.atom == stamp), self.X.CurrentTime)
        self.held = {self.atom[name]: data for name, data in held.items()}
        self.window.set_selection_owner(clipboard, self.since)
        owner = self.display.get_selection_owner(clipboard)
        if getattr(owner, "id", owner) != self.window.id:
            self.held = {}
            raise RuntimeError("the clipboard was not given")

    def _count(self) -> int:
        self.display.sync()
        while self.display.pending_events():
            self._event(self.display.next_event())
        return self.changes

    # -- the backend (desktop_clipboard.open_clipboard)
    def close(self) -> None:
        """What was copied stays on the clipboard after the session."""

    def counter(self) -> int:
        return self._do(self._count)

    def read(self) -> dict | None:
        return self._do(self._read)

    def write_text(self, text: str) -> None:
        held = dict.fromkeys(TEXT_TYPES[:3], text.encode("utf-8"))
        with contextlib.suppress(UnicodeEncodeError):
            held["STRING"] = text.encode("latin-1")
        self._do(lambda: self._own(held))

    def write_image(self, png: bytes) -> None:
        self._do(lambda: self._own({"image/png": png}))

    def write_files(self, paths: list[str]) -> None:
        from .desktop_clipboard import file_uris
        uris, text = file_uris(paths), "\n".join(paths).encode("utf-8", "surrogateescape")
        self._do(lambda: self._own({"x-special/gnome-copied-files": ("copy\n" + "\n".join(uris)).encode(),
                                    "text/uri-list": ("\r\n".join(uris) + "\r\n").encode(), **dict.fromkeys(TEXT_TYPES[:3], text)}))
