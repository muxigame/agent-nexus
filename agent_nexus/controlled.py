"""Somebody controls this computer (docs/design.md §22.12): a small notice on its screen says who and ends it with a
click, and the person at the computer goes first -- while they use its mouse or keyboard, the viewers' input is dropped.

This is the part in the process the remote desktops run in (``anx __desktop``, or the login's session helper). The notice
is a process of its own (``anx __notice``, notice.py): macOS wants windows on a program's main thread, and a hung window
must not hold up a picture. It runs only while somebody is here, and sees the mouse and the keyboard of this computer.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Any

from .child import Child

log = logging.getLogger("agent_nexus.desktop")
#: how long after the last move or key of the person here the viewers' input counts again
HOLD_S = 1.5
#: the notice's exit code for a computer it cannot show anything on: it is not started again
NO_SCREEN = 3


class Controlled:
    def __init__(self) -> None:
        #: vnc.Session -> who it is for, as the notice shows it
        self.sessions: dict[Any, dict] = {}
        self.notice: Child | None = None
        #: the person here is using the computer, until (loop time) unless they go on
        self.busy = False
        self.until = 0.0

    @contextlib.contextmanager
    def by(self, session: Any, viewer: dict | None, *, passive: bool):
        """``session`` runs for ``viewer`` ({"id", "name", "visit"}, remote_hub.py); ``passive``: it only looks."""
        viewer = viewer or {}
        self.sessions[session] = {"name": str(viewer.get("name") or "另一台设备"), "passive": passive, "since": time.time(),
                                  "visit": str(viewer.get("visit") or "")}
        if self.notice is None and os.environ.get("ANX_DESKTOP_NOTICE") != "0":
            self.notice = Child("__notice", {"local": self.local, "end": self.end}, self._shown, on_down=self._over,
                                again=lambda code: code != NO_SCREEN)
            self.notice.begin()
        else:
            self._tell()
        if self.busy:
            session.give_way(True)
        try:
            yield
        finally:
            del self.sessions[session]
            if self.sessions:
                self._tell()
            elif self.notice is not None:
                notice, self.notice = self.notice, None
                self._over()
                task = asyncio.ensure_future(notice.stop())
                task.add_done_callback(lambda done: done.cancelled() or done.exception())

    def _shown(self) -> dict:
        return {"viewers": list(self.sessions.values()), "local": self.busy}

    def _tell(self) -> None:
        if self.notice is not None:
            self.notice.note("show", **self._shown())

    # -- what the notice says
    def local(self) -> None:
        """The person here moved the mouse or pressed something (said again and again while they go on)."""
        loop = asyncio.get_running_loop()
        self.until = loop.time() + HOLD_S
        if not self.busy and self.sessions:
            self._set(True)
            loop.call_at(self.until, self._quiet)

    def _quiet(self) -> None:
        loop = asyncio.get_running_loop()
        if self.busy and loop.time() < self.until:
            loop.call_at(self.until, self._quiet)
        else:
            self._over()

    def _over(self) -> None:
        if self.busy:
            self._set(False)

    def _set(self, busy: bool) -> None:
        self.busy = busy
        for session in self.sessions:
            session.give_way(busy)
        self._tell()

    def end(self, visit: str | None = None) -> None:
        """All of them (the notice's button), or one (the active connections')."""
        log.info("remote desktop: ended by the person at this computer")
        for session, viewer in list(self.sessions.items()):
            if visit in (None, viewer["visit"]):
                session.end()


controlled = Controlled()
