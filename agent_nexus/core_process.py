"""The core (``anx __core``): the console, the gateway link, remote control and the agents of a device; everything but
the running of its services, which is the guard's (guard.py, docs/design.md §4.6). The guard starts it and keeps it."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from .child import LinkError, serve_link, take_stdio
from .registry import discover, load_manager_config
from .supervisor import Services, SupervisorError

log = logging.getLogger(__name__)

#: starting or stopping a service: the port has to become free, a whole process tree has to end
ACT_S = 180.0
READ_S = 60.0
#: without the guard there is nothing left to serve: how long the console and the tray may take to end
END_GRACE_S = 15.0
#: how long the tray may take to end after the console stopped
TRAY_STOP_GRACE_S = 15.0


class GuardLink:
    """The core's end of the link to its guard. It has a loop in a thread of its own: :meth:`call` waits in whatever
    thread asks, busy as the console's loop may be."""

    def __init__(self):
        self.handlers = {"start": self._start}
        self.link: Any = None  # serve_link sets it
        self.started: Future[dict] = Future()
        self.leave = lambda reason: None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _start(self, **args: Any) -> None:
        self._loop = asyncio.get_running_loop()
        self.started.set_result(args)

    async def stop(self) -> None:
        if not self.started.done():
            os._exit(0)
        end = threading.Timer(END_GRACE_S, os._exit, [1])
        end.daemon = True
        end.start()
        self.leave("the guard ended")

    def call(self, op: str, timeout: float = READ_S, **args: Any) -> Any:
        assert self._loop is not None
        try:
            return asyncio.run_coroutine_threadsafe(self.link.call(op, timeout, **args), self._loop).result()
        except LinkError as exc:
            raise SupervisorError(f"守护进程没有回应：{exc}" if exc.gone else str(exc)) from None
        except RuntimeError as exc:  # its loop has ended: so has the guard
            raise SupervisorError(f"守护进程已经结束：{exc}") from None

    def note(self, op: str, **args: Any) -> None:
        self.link.note(op, **args)


class SupervisorLink(Services):
    """The guard's supervisor as the core uses it: the same calls, answered over the link. What is configured is read
    here as well (:class:`Services`)."""

    def __init__(self, root: Path, guard: GuardLink, pid: int):
        super().__init__(root)
        self.guard = guard
        self.pid = pid
        self.ticking = True
        self.specs = discover(self.cfg)

    def rescan(self) -> None:
        self.guard.call("rescan")
        cfg = load_manager_config(self.cfg.root)
        self.cfg, self.specs = cfg, discover(cfg)

    def tick(self) -> None:
        self.guard.call("tick")

    def snapshots(self) -> list[dict[str, Any]]:
        return self.guard.call("snapshots")

    def snapshot(self, name: str) -> dict[str, Any]:
        return self.guard.call("snapshot", name=name)

    def start(self, name: str) -> str:
        return self.guard.call("start", ACT_S, name=name)

    def stop(self, name: str, takeover: bool = False) -> str:
        return self.guard.call("stop", ACT_S, name=name, takeover=takeover)

    def restart(self, name: str, takeover: bool = False) -> str:
        return self.guard.call("restart", ACT_S, name=name, takeover=takeover)


def main() -> int:
    stdin, stdout = take_stdio()
    guard = GuardLink()
    threading.Thread(target=lambda: asyncio.run(serve_link(guard, stdin, stdout, relog=False)),
                     name="guard-link", daemon=True).start()
    from . import web  # noqa: F401  (the slow part of starting; the guard starts the services meanwhile)
    return run(guard, **guard.started.result())


def run(guard: GuardLink, *, root: str, pid: int, tray: bool = False, open_page: bool = False) -> int:
    import uvicorn

    from . import owner_cli
    from .cli import server_config
    from .desktop import open_console
    from .lifecycle import Lifecycle
    from .web import build_app

    life = Lifecycle(Path(root), record=False)
    life.install()
    owner_cli.on_start(Path(root))  # macOS: <root>/bin/anx for the owner's own terminals
    guard.call("services_up", ACT_S)
    sup = SupervisorLink(Path(root), guard, pid)
    cfg = sup.cfg
    icon = None
    server: Any = None

    def leave(reason: str) -> None:
        life.note_exit(reason)
        if server is not None:
            server.should_exit = True
        if icon is not None:
            icon.stop()

    def request_exit(reason: str = "console request") -> None:
        life.request_exit(reason)
        guard.note("exit", reason=reason)  # without this it would start the core again
        leave(reason)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                guard.note("ready")

    server = Server(server_config(build_app(sup, request_exit=request_exit, lifecycle=life), cfg.host, cfg.port))
    guard.leave = leave
    if tray:
        try:
            from .tray import Tray
            icon = Tray(sup, cfg.base_url, lambda: request_exit("tray menu"))
        except Exception as exc:  # no desktop session, or no GUI backend for pystray
            print(f"tray unavailable, running without it: {exc}", file=sys.stderr, flush=True)

    print(f"agent-nexus console: {cfg.base_url}   (managed servers stop when the manager exits)", flush=True)
    if open_page:
        threading.Timer(1.5, open_console, [cfg.base_url]).start()
    if icon is None:
        server.run()
        life.note_exit("console server returned")
        life.finish()
        return 0 if server.started else 1

    # The tray owns the main thread (macOS requires it); HTTP runs beside it.
    http = threading.Thread(target=server.run, name="anx-http", daemon=True)
    http.start()
    while not server.started and http.is_alive():
        time.sleep(0.1)
    if not server.started:  # uvicorn ends its thread when it cannot bind
        print(f"console could not listen on {cfg.base_url}", file=sys.stderr)
        return 1

    tray_done = threading.Event()

    def stop_tray_with_console() -> None:
        http.join()
        life.note_exit("console HTTP server stopped")
        icon.stop()
        # pystray's Windows message loop has been seen to keep running after stop(): the process
        # then lingers with its tray icon and no console, and the next core shows a second icon.
        # Do not linger: take the icon away and end the process.
        if not tray_done.wait(TRAY_STOP_GRACE_S):
            life.note_exit(f"tray did not stop within {TRAY_STOP_GRACE_S:.0f}s; ending the process")
            try:
                icon.hide()
            finally:
                life.finish()
                os._exit(0)

    threading.Thread(target=stop_tray_with_console, name="anx-http-watch", daemon=True).start()
    icon.run()
    tray_done.set()
    life.note_exit("tray message loop ended")
    server.should_exit = True
    http.join(timeout=10)
    life.finish()
    return 0
