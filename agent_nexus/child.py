"""A child process of Agent Nexus with a link to it both ways (docs/design.md §4.6): the core that the guard keeps
(``anx __core``), and the remote desktop that the core keeps (``anx __desktop``).

The link is JSON lines over the child's stdin and stdout: ``{"id", "op", "args"}`` is answered with ``{"re",
"result"}`` or ``{"re", "error"}``; without an id it is a note nobody answers. Nothing listens on a port for this,
and nobody else can take part in it.

What one side does never holds up the other: each has its own interpreter, and nothing here waits for a full pipe.
The child ends when its stdin does, so it never outlives its parent, however that ended; when the child ends by
itself it is started again (:class:`Child`).
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import SimpleQueue
from typing import Any, Awaitable, Callable

from . import paths

log = logging.getLogger(__name__)
#: the longest line either side sends (a plugin list with every service's state is the largest)
MAX_LINE = 16 * 1024 * 1024
START_TIMEOUT_S = 40.0  # a busy computer right after boot, an antivirus reading the program first
RESTART_MAX_S = 30.0
#: a process that lived this long starts over with the shortest wait
SETTLED_S = 60.0
#: how long a process may take to end by itself once its stdin closed
STOP_GRACE_S = 8.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class LinkError(RuntimeError):
    """The other process answered with an error, or is not there (``gone``: whether it acted is unknown)."""

    def __init__(self, message: str, *, code: str = "", gone: bool = False):
        super().__init__(message)
        self.code, self.gone = code, gone


class Link:
    """One end. ``send(line)`` must not block; ``handlers``: op -> a function or coroutine function taking the
    call's arguments by name. Plain functions run in the order the lines came."""

    def __init__(self, send: Callable[[bytes], None], handlers: dict[str, Callable[..., Any]]):
        self.send = send
        self.handlers = handlers
        self.closed = False
        self._last = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self._tasks: set[asyncio.Task] = set()

    def _post(self, message: dict) -> None:
        if self.closed:
            raise LinkError("the other process is not running", gone=True)
        self.send(json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n")

    def note(self, op: str, **args: Any) -> None:
        """Say something without an answer; to a process that is gone, nothing."""
        with contextlib.suppress(LinkError, OSError):
            self._post({"op": op, "args": args})

    async def call(self, op: str, timeout: float = 20.0, **args: Any) -> Any:
        self._last += 1
        number = self._last
        answer = self._waiting[number] = asyncio.get_running_loop().create_future()
        try:
            self._post({"id": number, "op": op, "args": args})
            return await asyncio.wait_for(answer, timeout)
        except asyncio.TimeoutError:
            raise LinkError(f"no answer to {op} within {timeout:g} s", code="timeout", gone=True) from None
        finally:
            self._waiting.pop(number, None)

    def received(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            log.warning("a line that is not JSON came over the link: %r", line[:120])
            return
        if "re" in message:
            answer = self._waiting.get(message["re"])
            if answer is not None and not answer.done():
                error = message.get("error")
                if error is None:
                    answer.set_result(message.get("result"))
                else:
                    answer.set_exception(LinkError(str(error.get("message") or "failed"), code=str(error.get("code") or "")))
            return
        number, op, args = message.get("id"), message.get("op"), message.get("args") or {}
        handler = self.handlers.get(op)
        try:
            if handler is None:
                raise LinkError(f"unknown operation {op}", code="unknown_op")
            result = handler(**args)
        except Exception as exc:  # noqa: BLE001 -- the caller gets it
            self._answer(number, op, exc)
            return
        if not inspect.isawaitable(result):
            self._answer(number, op, None, result)
            return

        async def finish() -> None:
            try:
                self._answer(number, op, None, await result)
            except Exception as exc:  # noqa: BLE001
                self._answer(number, op, exc)
        task = asyncio.ensure_future(finish())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _answer(self, number, op, exc: Exception | None, result: Any = None) -> None:
        if number is None:
            if exc is not None:
                log.warning("%s failed: %s", op, exc, exc_info=not isinstance(exc, LinkError))
            return
        if exc is not None:
            error = {"message": str(exc) or type(exc).__name__, "code": str(getattr(exc, "code", "") or "")}
            log.info("%s refused: %s", op, error["message"])
        with contextlib.suppress(LinkError, OSError):
            self._post({"re": number, "result": result} if exc is None else {"re": number, "error": error})

    def close(self) -> None:
        self.closed = True
        for answer in self._waiting.values():
            if not answer.done():
                answer.set_exception(LinkError("the other process has ended", gone=True))
                answer.exception()  # retrieved: its caller may have stopped waiting
        for task in list(self._tasks):
            task.cancel()


# --------------------------------------------------------------------------- the core's side

class Child:
    """The parent's side: the child is started when it is first needed, and again whenever it ends by itself.

    ``start``: the arguments of the first call, ``start``, whose answer says it is ready (:attr:`info`).
    ``on_up(info)`` after every start, ``on_down()`` after every end of one that was up. ``again(exit code)``: whether
    to start it again (always, without it). ``stderr``: the file it writes to, None for nowhere; ``console``: the
    parent's own stderr and console instead. ``grace``: how long it may take to end once it is told to."""

    def __init__(self, verb: str, handlers: dict[str, Callable[..., Any]], start: Callable[[], dict], *,
                 on_up: Callable[[dict], Any] | None = None, on_down: Callable[[], Any] | None = None,
                 again: Callable[[int | None], bool] | None = None, stderr: Path | None = None, console: bool = False,
                 start_timeout: float = START_TIMEOUT_S, grace: float = STOP_GRACE_S):
        self.verb = verb
        self.handlers = {**handlers, "log": _relog}
        self.start_args = start
        self.on_up, self.on_down = on_up, on_down
        self.again = again
        self.stderr, self.console = stderr, console
        self.start_timeout, self.grace = start_timeout, grace
        self.link: Link | None = None
        self.info: dict = {}
        self.pid: int | None = None
        #: how the last one ended
        self.code: int | None = None
        self._task: asyncio.Task | None = None
        self._up: asyncio.Future | None = None

    @property
    def running(self) -> bool:
        return self.link is not None

    def begin(self) -> None:
        """Start it (once) and keep it running from now on."""
        if self._task is None or self._task.done():
            self._up = asyncio.get_running_loop().create_future()
            self._task = asyncio.ensure_future(self._keep())

    async def up(self, timeout: float = START_TIMEOUT_S) -> dict:
        """What it said when it started (:attr:`info`), starting it when nobody has yet."""
        self.begin()
        if self.link is not None:
            return self.info
        assert self._up is not None
        try:
            return await asyncio.wait_for(asyncio.shield(self._up), timeout)
        except asyncio.TimeoutError:
            raise LinkError(f"{self.verb} did not start within {timeout:g} s", gone=True) from None

    async def call(self, op: str, timeout: float = 20.0, **args: Any) -> Any:
        if self.link is None:
            raise LinkError("the other process is not running", gone=True)
        return await self.link.call(op, timeout, **args)

    def note(self, op: str, **args: Any) -> None:
        if self.link is not None:
            self.link.note(op, **args)

    async def _keep(self) -> None:
        wait = 0.5
        while True:
            started = time.monotonic()
            try:
                await self._once()
            except (OSError, LinkError) as exc:
                log.warning("%s did not start: %s", self.verb, exc)
            if self.again is not None and not self.again(self.code):
                return
            wait = 0.5 if time.monotonic() - started > SETTLED_S else min(wait * 2, RESTART_MAX_S)
            await asyncio.sleep(wait)

    async def _spawn(self) -> asyncio.subprocess.Process:
        stderr: Any = None if self.console else subprocess.DEVNULL
        if self.stderr is not None:
            from .logs import rotate
            with contextlib.suppress(OSError):
                rotate(self.stderr)
                stderr = open(self.stderr, "ab")
        try:
            return await asyncio.create_subprocess_exec(
                *paths.self_argv(), self.verb, env={**paths.clean_env(), "PYTHONUTF8": "1"}, limit=MAX_LINE,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                creationflags=0 if self.console and _has_console() else NO_WINDOW)
        finally:
            if stderr not in (None, subprocess.DEVNULL):
                stderr.close()  # the child has its own copy

    async def _open(self) -> tuple[Link, asyncio.Future, Callable[[], Awaitable[None]]]:
        """Start the process: (the link to it, done when the process ended, what ends it)."""
        process = await self._spawn()
        assert process.stdin is not None and process.stdout is not None
        self.pid = process.pid
        link = Link(process.stdin.write, self.handlers)

        async def read() -> None:
            with contextlib.suppress(OSError, ValueError):  # ValueError: a line over MAX_LINE, the link is lost
                while line := await process.stdout.readline():
                    link.received(line)
            link.close()  # whoever waits for an answer hears at once that none comes
        reading = asyncio.ensure_future(read())

        async def end() -> None:
            reading.cancel()
            with contextlib.suppress(OSError, RuntimeError):
                process.stdin.close()  # it ends by itself when its stdin does
            try:
                await asyncio.wait_for(process.wait(), self.grace)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            self.code = process.returncode
        return link, reading, end

    async def _once(self) -> None:
        link, ended, end = await self._open()
        try:
            info = await link.call("start", self.start_timeout, **self.start_args())
            self.link, self.info = link, dict(info or {})
            log.info("%s started (pid %s)", self.verb, self.pid)
            if self.on_up is not None:
                self.on_up(self.info)
            if self._up is not None and not self._up.done():
                self._up.set_result(self.info)
            await ended
            if self.again is None:  # else it says what the end meant
                log.warning("%s ended by itself", self.verb)
        finally:
            was_up, self.link, self.pid = self.link is not None, None, None
            link.close()
            if self._up is None or self._up.done():
                self._up = asyncio.get_running_loop().create_future()
            if was_up and self.on_down is not None:
                self.on_down()
            await asyncio.shield(end())

    async def finished(self) -> None:
        """Until it is not started again: ``again`` said so, or :meth:`stop` was called."""
        if self._task is not None:
            await asyncio.wait({self._task})

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _has_console() -> bool:
    """Windows: this process shows a console window, which a child may share."""
    if sys.platform != "win32":
        return True
    import ctypes
    return bool(ctypes.windll.kernel32.GetConsoleWindow())


def _relog(name: str, level: int, text: str) -> None:
    """A log record of the child, into the parent's own log."""
    logging.getLogger(name).log(level, "%s", text)


# --------------------------------------------------------------------------- the child's side

class _LinkLog(logging.Handler):
    def __init__(self, link: Link):
        super().__init__()
        self.link = link

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            self.link.note("log", name=record.name, level=record.levelno, text=self.format(record))


def take_stdio() -> tuple[Any, Any]:
    """This process's stdin and stdout for the link alone: (reader, writer). What a stray ``print`` writes, here or in
    a program started from here, goes to stderr; such a program reads nothing."""
    reader, writer = (os.fdopen(os.dup(fd), mode) for fd, mode in ((0, "rb"), (1, "wb")))
    nowhere = os.open(os.devnull, os.O_RDWR)
    os.dup2(nowhere, 0)
    try:
        os.dup2(2, 1)
    except OSError:  # started without a stderr
        os.dup2(nowhere, 1)
    os.close(nowhere)
    return reader, writer


async def serve_link(part, stdin, stdout, *, relog: bool) -> None:
    """The child's end, until the parent's is closed: ``part.handlers`` answer (``start`` first), ``part.link`` reaches
    the parent, then ``await part.stop()``. ``relog``: what is logged here goes into the parent's log."""
    loop = asyncio.get_running_loop()
    ended = asyncio.Event()
    out: SimpleQueue = SimpleQueue()

    def write() -> None:  # a thread: a core that is busy for a moment does not read, and nothing here waits for it
        with contextlib.suppress(OSError, ValueError):
            while (line := out.get()) is not None:
                stdout.write(line)
                stdout.flush()

    link = part.link = Link(out.put, part.handlers)

    def read() -> None:
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            while line := stdin.readline():
                loop.call_soon_threadsafe(link.received, line)
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(ended.set)

    if relog:
        root = logging.getLogger()
        root.handlers[:] = [_LinkLog(link)]
        root.setLevel(logging.INFO)
    writer = threading.Thread(target=write, name="link-out", daemon=True)
    writer.start()
    threading.Thread(target=read, name="link-in", daemon=True).start()
    await ended.wait()
    link.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(part.stop(), STOP_GRACE_S / 2)
    out.put(None)


def run_part(part) -> int:
    """The whole program of a child that is nothing but a part (:func:`serve_link`)."""
    import signal

    from mcpkit.runtime import install_windows_socket_cleanup
    install_windows_socket_cleanup()
    stdin, stdout = take_stdio()
    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C in the terminal: the parent says when to end
    asyncio.run(serve_link(part, stdin, stdout, relog=True))
    os._exit(0)  # a capture thread inside a system call must not keep the process
