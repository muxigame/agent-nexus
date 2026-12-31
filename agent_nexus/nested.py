"""A remote desktop inside a remote desktop (docs/design.md §22.11). This computer shows another device's desktop while
somebody views this one: they are told, and may open that device themselves, without the way through here.

The core knows what is open (desktop_process.py) and the sessions run where the screen is, so what it says comes over the
link of the remote desktop process, and from there to the login's session helper."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)
Send = Callable[[dict], Awaitable[Any]]


class Nested:
    """In the process of the sessions: what every viewer of this computer is told."""

    def __init__(self) -> None:
        self.devices: list[dict] = []
        self.viewers: set[Send] = set()
        self.tasks: set[asyncio.Task] = set()
        #: a viewer opened that device itself
        self.on_taken: Callable[[str], None] = lambda device: None

    def changed(self, devices: list[dict]) -> None:
        self.devices = devices
        for send in self.viewers:
            self._tell(send)

    def _tell(self, send: Send) -> None:
        task = asyncio.ensure_future(send({"t": "nested", "devices": self.devices}))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())

    def join(self, send: Send) -> None:
        self.viewers.add(send)
        if self.devices:
            self._tell(send)

    def taken(self, device: Any) -> None:
        if any(item.get("id") == device for item in self.devices):
            self.on_taken(device)


nested = Nested()
