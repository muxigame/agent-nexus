"""Remote terminals that outlive the page showing them (docs/design.md §22.12).

A terminal used to belong to one browser WebSocket: the tab that left its window took the shell with it. Here the
core owns the session and a page only *views* it:

* :class:`TerminalSession` stands between the page and the bridge to the device (``remote.p2p_terminal`` /
  ``remote.proxy_terminal``). To the bridge it is the "local" socket (``send_text`` / ``send_bytes`` / ``receive``
  / ``close``); to pages it is something they attach to by an unguessable id.
* One viewer at a time. A second page that attaches takes the session over: it first gets everything printed so
  far (the last :data:`REPLAY_LIMIT` bytes), then the live output; the page before it is told ``moved`` and closed
  with :data:`MOVED_CODE`. That is how a tab goes from one window to another without the shell noticing.
* A page that leaves ends its session, as before -- unless it said ``{"type": "hold"}`` first (its window goes away
  before the next one has attached): then the session waits :data:`GRACE_S` seconds for a new viewer.

Messages added to the page's protocol: ``session`` (id, the size the replay was printed at), ``live`` (the replay is
complete), ``moved``; from the page: ``hold``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections import deque
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

#: how long a held session waits for its next viewer
GRACE_S = 30.0
#: the output kept for a page that attaches later (about 20,000 full lines)
REPLAY_LIMIT = 2 * 1024 * 1024
#: the close code of the page whose session another page took over
MOVED_CODE = 4410
#: the attach asked for a session that is over (or was never here)
GONE_CODE = 4411
DISCONNECT = {"type": "websocket.disconnect"}


def _text(message: dict[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False)


def _size(value: Any, default: int) -> int:
    try:
        return max(1, min(int(value), 1000))
    except (TypeError, ValueError):
        return default


class TerminalSession:
    def __init__(self, device_id: str, *, cols: Any = None, rows: Any = None,
                 on_end: Callable[["TerminalSession"], None] | None = None):
        self.id = secrets.token_urlsafe(24)
        self.device_id = device_id
        self.cols, self.rows = _size(cols, 120), _size(rows, 32)
        self.finished = False
        self._on_end = on_end
        self._viewer = None
        self._hold = False
        self._close_code = 1000
        self._inbox: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._order = asyncio.Lock()  # a replay and the live output must not interleave
        self._output: deque[bytes] = deque()
        self._output_size = 0
        self._state: dict[str, str] = {}  # the last route / ready / exit / error message, as sent
        self._expiry: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()

    # -- the bridge's side: what remote.p2p_terminal and remote.proxy_terminal call their local socket --
    async def send_text(self, text: str) -> None:
        kind = None
        with contextlib.suppress(ValueError, AttributeError):
            kind = json.loads(text).get("type")
        async with self._order:  # noted and sent in one step: a page attaching meanwhile hears it once
            if kind in ("route", "ready", "exit", "error"):
                self._state[kind] = text
            await self._forward("send_text", text)

    async def send_bytes(self, data: bytes) -> None:
        async with self._order:
            self._output.append(data)
            self._output_size += len(data)
            while self._output_size > REPLAY_LIMIT and len(self._output) > 1:
                self._output_size -= len(self._output.popleft())
            await self._forward("send_bytes", data)

    async def receive(self) -> dict[str, Any]:
        return await self._inbox.get()

    async def close(self, code: int = 1000) -> None:
        self._close_code = code

    async def _forward(self, method: str, value: Any) -> None:
        viewer = self._viewer
        if viewer is not None:
            # a page that is going away: its own attach() notices, the output stays for the next one
            with contextlib.suppress(Exception):
                await getattr(viewer, method)(value)

    def start(self, bridge: Callable[["TerminalSession"], Awaitable[None]]) -> None:
        self._spawn(self._run(bridge))

    async def _run(self, bridge) -> None:
        try:
            await bridge(self)
        except Exception as exc:  # noqa: BLE001 - the page gets the reason, the core goes on
            log.warning("terminal bridge to %s failed: %s", self.device_id, exc)
            await self.send_text(_text({"type": "error", "error": f"终端连接中断（{type(exc).__name__}）"}))
        finally:
            self.finished = True
            while not self._inbox.empty():
                self._inbox.get_nowait()  # an attach() blocked on a full inbox goes on
            viewer = self._viewer
            if viewer is not None:
                with contextlib.suppress(Exception):
                    await viewer.close(code=self._close_code)
            elif self._expiry is None:
                self._forget()

    # -- the pages' side --
    async def attach(self, socket) -> None:
        """Show the session on ``socket`` until that page leaves or another one takes the session over."""
        old, self._viewer = self._viewer, None
        if old is not None:
            self._spawn(self._send_away(old))
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        self._hold = False
        async with self._order:
            await socket.send_text(_text({"type": "session", "id": self.id, "cols": self.cols, "rows": self.rows}))
            for kind in ("route", "ready"):
                if kind in self._state:
                    await socket.send_text(self._state[kind])
            for chunk in list(self._output):
                await socket.send_bytes(chunk)
            await socket.send_text(_text({"type": "live"}))
            for kind in ("exit", "error"):
                if kind in self._state:
                    await socket.send_text(self._state[kind])
            self._viewer = socket
        if self.finished:
            with contextlib.suppress(Exception):
                await socket.close(code=self._close_code)
        try:
            while not self.finished:
                message = await socket.receive()
                if message.get("type") == DISCONNECT["type"] or self._viewer is not socket:
                    break
                if not self._control(message):
                    await self._inbox.put(message)
        finally:
            if self._viewer is socket:
                self._viewer = None
                self._left()

    def _control(self, message: dict[str, Any]) -> bool:
        """Note what the session needs from a page's message; True when it is for the session only."""
        text = message.get("text")
        if not text or len(text) > 4096:
            return False
        try:
            body = json.loads(text)
        except ValueError:
            return False
        kind = body.get("type") if isinstance(body, dict) else None
        if kind == "hold":
            self._hold = True
            return True
        if kind == "resize":
            self.cols, self.rows = _size(body.get("cols"), self.cols), _size(body.get("rows"), self.rows)
        return False

    async def _send_away(self, socket) -> None:
        with contextlib.suppress(Exception):
            await socket.send_text(_text({"type": "moved"}))
            await socket.close(code=MOVED_CODE)

    def _left(self) -> None:
        if self._hold:
            self._expiry = asyncio.get_running_loop().call_later(GRACE_S, self._expired)
        else:
            self._stop()

    def _expired(self) -> None:
        self._expiry = None
        self._stop()

    def _stop(self) -> None:
        if self.finished:
            self._forget()
            return
        while self._inbox.full():
            self._inbox.get_nowait()
        self._inbox.put_nowait(dict(DISCONNECT))  # the bridge closes the shell when it reads this

    def _forget(self) -> None:
        self._output.clear()
        self._output_size = 0
        if self._on_end is not None:
            self._on_end(self)

    def _spawn(self, coroutine) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class TerminalSessions:
    """The open terminals of this core's pages, by id."""

    def __init__(self) -> None:
        self._sessions: dict[str, TerminalSession] = {}

    def __len__(self) -> int:
        return len(self._sessions)

    def open(self, device_id: str, *, cols: Any = None, rows: Any = None) -> TerminalSession:
        session = TerminalSession(device_id, cols=cols, rows=rows, on_end=lambda s: self._sessions.pop(s.id, None))
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str, device_id: str) -> TerminalSession | None:
        session = self._sessions.get(session_id)
        return session if session is not None and session.device_id == device_id else None
