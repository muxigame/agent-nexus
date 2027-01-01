"""Gateway side of the remote terminal: owner WebSocket <-> device ``term_*`` reverse RPC.

``GET  /api/devices/{id}/terminal``     shells and command-line tools on the device (``term_info``)
``WS   /api/devices/{id}/terminal/ws``  one terminal; query ``shell``, ``cols``, ``rows``

On the socket, binary frames are terminal bytes in both directions. Text frames are JSON:
the browser sends ``{"type": "resize", "cols", "rows"}`` (input may also come as
``{"type": "input", "data": "..."}``); the gateway sends ``ready``, ``exit`` and ``error``.

Who may open one: the owner (console cookie, same origin only, or an owner bearer token), or
any joined device of the gateway's private network with its own credential (``Authorization:
Bearer <device token>`` plus ``X-ANX-Device: <its id>``) while it is online and not locked.

Every call to the device is a round trip (abroad and back for a gateway in another country), so:
output is pulled with long polls (``term_read``), two at a time -- one always waits on the device
while the answer of the other is forwarded, so output never waits for a new poll; input is written
by one task in order, coalescing keystrokes that arrive together, and to a ``term/2`` device without
waiting for each answer (numbered writes, applied in order there). Before, a keystroke waited for the
previous write's answer and its echo for the next poll: about three round trips per key.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
from collections import deque
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .federation import RoutingError
from .inbox_web import COOKIE, NO_STORE

log = logging.getLogger(__name__)
FEATURE = "term/1"
#: numbered writes: the device applies them in order (keystrokes are sent without waiting)
PIPELINED = "term/2"
READ_WAIT_S = 20
#: long polls waiting on the device at once, and writes in flight to a term/2 device
READS_IN_FLIGHT = 4
WRITES_IN_FLIGHT = 32
MAX_INPUT_FRAME = 64 * 1024
MAX_WRITE_CHUNK = 32 * 1024
CLOSE_UNAUTHORIZED = 4401
CLOSE_UNAVAILABLE = 4404
#: term_close calls still running after their viewer left (kept referenced until done)
_CLOSERS: set = set()


class _Resizer:
    """Window sizes for one terminal: not awaited where input is read (typing must not wait a round trip
    behind a resize), one call at a time, and only the latest size (a window drag sends dozens)."""

    def __init__(self, peer, sid: str):
        self.peer, self.sid = peer, sid
        self.latest: tuple[int, int] | None = None
        self.task: asyncio.Future | None = None

    def want(self, size: tuple[int, int]) -> None:
        self.latest = size
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._run())
            _CLOSERS.add(self.task)
            self.task.add_done_callback(_CLOSERS.discard)
            self.task.add_done_callback(lambda done: done.cancelled() or done.exception())

    async def _run(self) -> None:
        while self.latest is not None:
            (cols, rows), self.latest = self.latest, None
            with contextlib.suppress(RoutingError):
                await self.peer.call("term_resize", {"sid": self.sid, "cols": cols, "rows": rows})


class TerminalBridge:
    def __init__(self, console, *, device_credential=None):
        self.console = console
        self.device_credential = device_credential

    def _device_caller(self, connection) -> str | None:
        """The device id when a device of the network calls with its own credential, else None.

        Raises RoutingError("locked: ...") when that device is locked."""
        agent_id = connection.headers.get("x-anx-device", "")
        header = connection.headers.get("authorization", "")
        if not agent_id or not header.startswith("Bearer ") or self.device_credential is None:
            return None
        if not self.device_credential(agent_id, header.removeprefix("Bearer ")):
            return None
        peer = self.console.hub.peers.get(agent_id)
        if peer is None:
            return None  # only a connected device: a revoked one is never connected
        if getattr(peer, "locked", False):
            raise RoutingError("locked: 这台设备已锁定，解锁后才能操作其他设备")
        return agent_id

    # -- helpers -------------------------------------------------------------------
    def _peer(self, device_id: str):
        devices = self.console.facade.devices
        agent_id = devices.resolve(device_id)
        peer = self.console.hub.peer(agent_id)  # RoutingError when offline
        if FEATURE not in getattr(peer, "features", frozenset()):
            raise RoutingError("这台设备的客户端版本不支持远程终端，或终端已在设备上关闭（升级到 0.3.0 以上）")
        return peer

    async def _ws_owner(self, socket: WebSocket) -> bool:
        inbox = self.console.inbox_web
        header = socket.headers.get("authorization", "")
        if socket.headers.get("x-anx-device"):
            try:
                return self._device_caller(socket) is not None
            except RoutingError:
                return False
        if header.startswith("Bearer "):
            return bool(await inbox._verify(header.removeprefix("Bearer ")))
        cookie = socket.cookies.get(COOKIE, "")
        if not cookie or not await inbox._verify(cookie):
            return False
        # A cookie rides along on any page's WebSocket; only the console's own origin may use it.
        origin = socket.headers.get("origin", "")
        expected = self.console.public_url or f"{'https' if socket.url.scheme == 'wss' else 'http'}://{socket.url.netloc}"
        return bool(origin) and hmac.compare_digest(origin.rstrip("/"), expected.rstrip("/"))

    @staticmethod
    def _int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # -- GET info --------------------------------------------------------------------
    async def info(self, request: Request) -> Response:
        try:
            device = self._device_caller(request) if request.headers.get("x-anx-device") else None
        except RoutingError as exc:
            return JSONResponse({"error": str(exc).removeprefix("locked: "), "code": "locked"}, status_code=423, headers=NO_STORE)
        if device is None and await self.console.owner(request) is None:
            return self.console.unauthorized()
        try:
            peer = self._peer(request.path_params["device_id"])
            result = await peer.call("term_info", {"refresh": request.query_params.get("refresh") == "1"})
        except RoutingError as exc:
            return JSONResponse({"error": str(exc), "code": "unavailable"}, status_code=409, headers=NO_STORE)
        if not isinstance(result, dict) or "error" in result:
            return JSONResponse({"error": (result or {}).get("error", "terminal info failed")}, status_code=502, headers=NO_STORE)
        return JSONResponse(result, headers=NO_STORE)

    # -- WebSocket -------------------------------------------------------------------
    async def socket(self, socket: WebSocket) -> None:
        caller = ""
        if socket.headers.get("x-anx-device"):
            try:
                caller = self._device_caller(socket) or ""
                allowed = bool(caller)
            except RoutingError as exc:
                await socket.accept()
                await self._fail(socket, str(exc).removeprefix("locked: "))
                return
        else:
            allowed = await self._ws_owner(socket)
        if not allowed:
            await socket.close(code=CLOSE_UNAUTHORIZED)
            return
        await socket.accept()
        try:
            peer = self._peer(socket.path_params["device_id"])
        except RoutingError as exc:
            await self._fail(socket, str(exc))
            return
        query = socket.query_params
        try:
            opened = await peer.call("term_open", {"shell": query.get("shell", ""), "cols": self._int(query.get("cols"), 120),
                                                   "rows": self._int(query.get("rows"), 32)})
        except RoutingError as exc:
            await self._fail(socket, str(exc))
            return
        if not isinstance(opened, dict) or "sid" not in opened:
            await self._fail(socket, (opened or {}).get("error", "could not open a terminal"))
            return
        sid = opened["sid"]
        await socket.send_text(json.dumps({"type": "ready", "shell": opened.get("shell"), "cwd": opened.get("cwd")}))
        inputs: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        pipelined = PIPELINED in getattr(peer, "features", frozenset())
        tasks = [asyncio.create_task(self._pump_output(socket, peer, sid, READS_IN_FLIGHT if pipelined else 1)),
                 asyncio.create_task(self._pump_input(peer, sid, inputs, pipelined)),
                 asyncio.create_task(self._receive(socket, peer, sid, inputs))]
        try:
            with self.console.facade.devices.carrying("terminal", peer.agent_id, caller) as over:
                leaving = asyncio.create_task(over.wait())
                await asyncio.wait([*tasks, leaving], return_when=asyncio.FIRST_COMPLETED)
                leaving.cancel()
                if over.is_set():
                    await self._fail(socket, "对方断开了这次连接")
        finally:
            # Never cancel a device call in flight: Peer.call retires the whole device link when
            # the cancel notice cannot go out within a second, which took the device offline
            # whenever a viewer left during a long poll. Instead close the session (in a task of
            # its own -- this handler may itself be cancelled), which ends the pending term_read
            # on the device, and let the pumps finish by themselves.
            output, writer, receiver = tasks
            receiver.cancel()  # waits on the browser socket only
            inputs.put_nowait(None)  # the writer stops after the write in flight
            for task in (self._close_session(peer, sid), self._settle(output, writer)):
                background = asyncio.ensure_future(task)
                _CLOSERS.add(background)
                background.add_done_callback(_CLOSERS.discard)
            with contextlib.suppress(BaseException):
                await receiver
            with contextlib.suppress(Exception):
                await socket.close()

    @staticmethod
    async def _settle(*tasks) -> None:
        """Wait for the pumps to end on their own (the session is closing); give up after a while."""
        done, pending = await asyncio.wait(tasks, timeout=READ_WAIT_S + 15)
        for task in done:
            with contextlib.suppress(BaseException):
                task.result()
        for task in pending:
            task.cancel()

    @staticmethod
    async def _close_session(peer, sid: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(peer.call("term_close", {"sid": sid}), 10)

    @staticmethod
    async def _fail(socket: WebSocket, message: str) -> None:
        with contextlib.suppress(Exception):
            await socket.send_text(json.dumps({"type": "error", "error": message}, ensure_ascii=False))
            await socket.close(code=CLOSE_UNAVAILABLE)

    async def _pump_output(self, socket: WebSocket, peer, sid: str, in_flight: int = 1) -> None:
        reads: deque = deque()

        def poll() -> None:
            reads.append(asyncio.ensure_future(peer.call("term_read", {"sid": sid, "wait": READ_WAIT_S})))

        try:
            # two only for a term/2 device: it serves waiting reads oldest first; an older one could
            # hand output to the newer read and the answers would arrive out of order
            for _ in range(in_flight):
                poll()
            while True:
                try:
                    result = await reads.popleft()
                except RoutingError as exc:
                    await self._fail(socket, f"设备连接中断：{exc}")
                    return
                if not isinstance(result, dict) or "error" in result:
                    await socket.send_text(json.dumps({"type": "exit", "code": None,
                                                       "reason": (result or {}).get("error")}, ensure_ascii=False))
                    return
                if not result.get("exited"):
                    poll()  # before forwarding: the device has a poll waiting again at once
                data = base64.b64decode(result.get("data") or "")
                if data:
                    await socket.send_bytes(data)
                if result.get("exited"):
                    await socket.send_text(json.dumps({"type": "exit", "code": result.get("code")}))
                    return
        finally:
            # polls still out end when the session closes; never cancel a device call (see socket())
            for read in reads:
                _CLOSERS.add(read)
                read.add_done_callback(_CLOSERS.discard)
                read.add_done_callback(lambda done: done.cancelled() or done.exception())

    @staticmethod
    async def _pump_input(peer, sid: str, inputs: asyncio.Queue, pipelined: bool = False) -> None:
        seq = 0
        writes: set = set()
        stop = False

        def answered(result) -> bool:
            """False when the session is gone (exited, or the device refused)."""
            return not (isinstance(result, dict) and (result.get("exited") or "error" in result))

        try:
            while not stop:
                chunk = await inputs.get()
                if chunk is None:
                    return
                # Keystrokes that queued up while the last write was in flight go in one call.
                while len(chunk) < MAX_WRITE_CHUNK and not inputs.empty():
                    more = inputs.get_nowait()
                    if more is None:
                        stop = True
                        break
                    chunk += more
                params = {"sid": sid, "data": base64.b64encode(chunk).decode("ascii")}
                if not pipelined:
                    if not answered(await peer.call("term_write", params)):
                        return
                    continue
                while len(writes) >= WRITES_IN_FLIGHT:
                    done, _ = await asyncio.wait(writes, return_when=asyncio.FIRST_COMPLETED)
                    writes.difference_update(done)
                    if any(not task.cancelled() and (task.exception() is not None or not answered(task.result()))
                           for task in done):
                        return
                write = asyncio.ensure_future(peer.call("term_write", {**params, "seq": seq}))
                seq += 1
                writes.add(write)
                finished = [task for task in writes if task.done()]
                writes.difference_update(finished)
                if any(not task.cancelled() and (task.exception() is not None or not answered(task.result()))
                       for task in finished):
                    return
        finally:
            for write in writes:  # let them land; never cancel a device call
                _CLOSERS.add(write)
                write.add_done_callback(_CLOSERS.discard)
                write.add_done_callback(lambda done: done.cancelled() or done.exception())

    @staticmethod
    async def _receive(socket: WebSocket, peer, sid: str, inputs: asyncio.Queue) -> None:
        resizer = _Resizer(peer, sid)
        while True:
            try:
                message = await socket.receive()
            except WebSocketDisconnect:
                return
            if message.get("type") == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                data = message["bytes"]
                if len(data) > MAX_INPUT_FRAME:
                    continue
                await inputs.put(data)
                continue
            try:
                payload = json.loads(message.get("text") or "")
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "input" and isinstance(payload.get("data"), str):
                data = payload["data"].encode("utf-8")
                if len(data) <= MAX_INPUT_FRAME:
                    await inputs.put(data)
            elif payload.get("type") == "resize":
                cols, rows = TerminalBridge._int(payload.get("cols"), 0), TerminalBridge._int(payload.get("rows"), 0)
                if cols > 0 and rows > 0:
                    resizer.want((cols, rows))

    async def network_devices(self, request: Request) -> Response:
        """``GET /api/network/devices``: the device list for a device of the network (``anx term``)."""
        try:
            device = self._device_caller(request) if request.headers.get("x-anx-device") else None
        except RoutingError:
            device = "locked"  # listing is allowed while locked
        if device is None and await self.console.owner(request) is None:
            return self.console.unauthorized()
        return JSONResponse({"devices": self.console.facade.devices.console_list()}, headers=NO_STORE)

    def routes(self) -> list:
        return [Route("/api/devices/{device_id}/terminal", self.info, methods=["GET"]),
                Route("/api/network/devices", self.network_devices, methods=["GET"]),
                WebSocketRoute("/api/devices/{device_id}/terminal/ws", self.socket)]
