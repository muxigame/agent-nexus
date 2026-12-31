"""``anx serve``: the guard, the small process that everything else on a device hangs from (docs/design.md §4.6).

It runs the plugins and other services (supervisor.py) and keeps one child, the core (``anx __core``,
core_process.py), which does all the rest. When the core dies the services go on, and the core is back within
seconds; whatever keeps the core busy never holds up the watch over the services, nor the other way round. It is the
process the desktop app, the Windows service or systemd starts and watches: its end is the end of everything.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from typing import Any, Callable

from .child import Child
from .lifecycle import Lifecycle
from .registry import ManagerConfig
from .supervisor import Supervisor, describe_exit

log = logging.getLogger(__name__)

LOG_NAME = "anx-guard"
#: right after an update an antivirus reads the whole program first
CORE_START_S = 180.0
#: its sockets, running copies and agents end first
CORE_GRACE_S = 20.0
#: more ends than this within the window: the core cannot run here, and the guard says so by ending too
CRASH_LIMIT = 5
CRASH_WINDOW_S = 600.0
#: what the core asks of the supervisor (core_process.SupervisorLink)
SUPERVISOR_OPS = ("snapshots", "snapshot", "start", "stop", "restart", "rescan", "tick")


class Guard:
    def __init__(self, cfg: ManagerConfig, sup: Supervisor, life: Lifecycle, *, autostart: bool = True, **show: bool):
        self.cfg, self.sup, self.life = cfg, sup, life
        self.autostart = autostart
        self.show = show
        self.code = 0
        self.leaving = False
        self.served = False
        self.crashes: list[float] = []
        self.services_up = asyncio.Event()
        self.core = Child("__core", {**{op: self._supervisor(getattr(sup, op)) for op in SUPERVISOR_OPS},
                                     "services_up": self.services_up.wait, "ready": self._ready, "exit": self._exit},
                          self._start, again=self._again, console=True, start_timeout=CORE_START_S, grace=CORE_GRACE_S)

    @staticmethod
    def _supervisor(method: Callable[..., Any]) -> Callable[..., Any]:
        async def call(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(method, *args, **kwargs)
        return call

    def _start(self) -> dict:
        show = dict(self.show)
        self.show["open_page"] = False  # once is enough: not again after a crash
        return {"root": str(self.cfg.root), "pid": os.getpid(), **show}

    def _ready(self) -> None:
        self.served = True
        log.info("the core serves %s", self.cfg.base_url)

    def _exit(self, reason: str) -> None:
        """Somebody asked for it, and the core is on its way out."""
        self.life.request_exit(reason)
        self.leaving = True

    def _again(self, code: int | None) -> bool:
        if self.leaving:
            return False
        how = describe_exit(code)
        if not self.served:
            self.life.note_exit(f"the core did not start ({how})")
            self.code = code or 1
            return False
        now = time.monotonic()
        self.crashes = [at for at in self.crashes if now - at < CRASH_WINDOW_S] + [now]
        if len(self.crashes) > CRASH_LIMIT:
            self.life.note_exit(f"the core ended by itself {len(self.crashes)} times in {CRASH_WINDOW_S / 60:.0f} minutes ({how})")
            self.code = 1
            return False
        log.error("the core ended by itself (%s); starting it again, the services go on", how)
        return True

    async def _leave(self, why: str) -> None:
        self.life.note_exit(why)
        self.leaving = True
        await self.core.stop()

    def _signals(self) -> None:
        loop = asyncio.get_running_loop()
        tasks = []  # held here: a running task nobody holds may be collected

        def leave(name: str) -> None:
            tasks.append(loop.create_task(self._leave(name)))
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if (number := getattr(signal, name, None)) is not None:
                with contextlib.suppress(ValueError, OSError):  # not the main thread (tests)
                    signal.signal(number, lambda *_, name=name: loop.call_soon_threadsafe(leave, name))

    async def run(self) -> int:
        self._signals()
        self.core.begin()  # it loads its program while the services start
        if self.autostart:
            for line in await asyncio.to_thread(self.sup.autostart):
                print(f"  {line}", flush=True)
        await asyncio.to_thread(self.sup.run_background)
        self.services_up.set()
        await self.core.finished()
        return self.code


def serve(cfg: ManagerConfig, *, autostart: bool, tray: bool, open_page: bool) -> int:
    life = Lifecycle(cfg.root, strict_owner=os.name == "nt", name=LOG_NAME)
    life.install()
    sup = None
    try:
        sup = Supervisor(cfg.root)

        async def run() -> int:
            return await Guard(cfg, sup, life, autostart=autostart, tray=tray, open_page=open_page).run()
        code = asyncio.run(run())
        if code:
            print(f"agent-nexus ended: {life.exit_reason}", file=sys.stderr, flush=True)
        return code
    finally:
        try:
            if sup is not None:
                sup.shutdown()
        finally:
            life.finish()
