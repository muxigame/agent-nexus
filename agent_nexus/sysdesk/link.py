"""The server desktop over the P2P tunnel: one stream of the remote hub's ``system`` service per device.

Requests and answers are both ``messages``: a number and zlib-compressed JSON, cut into DATA frames so that a large
answer never holds up a small one. The caller opens the stream with its first request and closes it when the desktop
has been quiet for :data:`IDLE_S`; without a tunnel and without a relay device the gateway carries the call
(``system_bridge.py``).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import time
import zlib
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from .. import remote
from .. import remote_hub as rh

log = logging.getLogger(__name__)
IDLE_S = 60.0
#: the serving side's own limit: the caller is gone when nothing came for this long and nothing runs
SERVE_IDLE_S = 180.0
PART = 64 * 1024
MAX_PACKED = 8 * 1024 * 1024
MAX_BODY = 32 * 1024 * 1024
AT_ONCE = 24
#: no answer may take longer than the longest operation
ANSWER_S = 130.0
#: after a tunnel failed, the gateway carries the calls for this long before the tunnel is tried again
GATEWAY_S = 30.0
_HEAD = struct.Struct(">I?")


def pack(body: dict) -> bytes:
    return zlib.compress(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"), 1)


def unpack(data: bytes) -> dict:
    opener = zlib.decompressobj()
    raw = opener.decompress(data, MAX_BODY)
    if opener.unconsumed_tail:
        raise ValueError("message too large")
    body = json.loads(raw.decode("utf-8", "surrogatepass"))
    if not isinstance(body, dict):
        raise ValueError("not a message")
    return body


class _Messages:
    """Both ends: whole messages in and out of the DATA frames of one stream."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.parts: dict[int, bytearray] = {}
        self.lock = asyncio.Lock()

    async def send(self, number: int, body: dict) -> None:
        data = pack(body)
        for start in range(0, len(data), PART):
            async with self.lock:
                self.writer.write(rh.frame(rh.DATA, _HEAD.pack(number, start + PART >= len(data)) + data[start:start + PART]))
                await self.writer.drain()

    async def receive(self) -> tuple[int, dict]:
        while True:
            kind, payload = await rh.read_frame(self.reader)
            if kind != rh.DATA:
                raise ConnectionError("unexpected frame")
            number, last = _HEAD.unpack_from(payload)
            whole = self.parts.setdefault(number, bytearray())
            whole += payload[_HEAD.size:]
            if len(whole) > MAX_PACKED or len(self.parts) > 4 * AT_ONCE:
                raise ValueError("message too large")
            if last:
                del self.parts[number]
                return number, unpack(bytes(whole))


async def serve(desk, caller: str, reader, writer) -> None:
    """The device's end (``RemoteHub``): answer until the caller leaves."""
    writer.write(rh.frame(rh.READY, {"system": 1}))
    await writer.drain()
    messages, tasks = _Messages(reader, writer), set()

    async def answer(number: int, body: dict) -> None:
        with contextlib.suppress(ConnectionError):
            await messages.send(number, await desk.call(body, caller))
    incoming = None
    try:
        while True:
            incoming = incoming or asyncio.ensure_future(messages.receive())
            done, _ = await asyncio.wait({incoming}, timeout=SERVE_IDLE_S)
            if not done:
                if tasks:
                    continue
                return
            number, body = incoming.result()
            incoming = None
            while len(tasks) >= AT_ONCE:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            task = asyncio.create_task(answer(number, body))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        # what was asked goes on to its end (a half-done change is worse); only its answer has no reader
        if incoming is not None:
            incoming.cancel()


class Broken(ConnectionError):
    """The stream ended. ``sent``: the request may have reached the device."""

    def __init__(self, message: str, sent: bool):
        super().__init__(message)
        self.sent = sent


class Link:
    """The caller's end of one device's stream."""

    def __init__(self, route: str):
        self.route = route
        self.waiting: dict[int, asyncio.Future] = {}
        self.number = 0
        self.used = time.monotonic()
        self.alive = False
        self.messages: _Messages | None = None
        self.task: asyncio.Task | None = None

    async def open(self, path, ticket: str) -> "Link":
        reader, writer = await rh.as_path(path).open("system", ticket)
        try:
            kind, payload = await asyncio.wait_for(rh.read_frame(reader), 30)
        except BaseException:
            writer.close()
            raise
        if kind != rh.READY:
            writer.close()
            raise ConnectionError(json.loads(payload).get("error", "refused") if kind == rh.ERROR else "bad answer")
        self.messages, self.alive = _Messages(reader, writer), True
        self.task = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        reason = "连接已断开"
        try:
            while True:
                number, body = await self.messages.receive()
                future = self.waiting.pop(number, None)
                if future is not None and not future.done():
                    future.set_result(body)
        except (ConnectionError, OSError, asyncio.IncompleteReadError, ValueError) as exc:
            reason = f"连接已断开（{type(exc).__name__}）"
        finally:
            self.alive = False
            self.messages.writer.close()
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(Broken(reason, True))
            self.waiting.clear()

    async def call(self, body: dict) -> dict:
        if not self.alive:
            raise Broken("连接已断开", False)
        self.number = number = self.number % 0xFFFFFFFF + 1
        self.used = time.monotonic()
        future = self.waiting[number] = asyncio.get_running_loop().create_future()
        try:
            await self.messages.send(number, body)
            return await asyncio.wait_for(future, ANSWER_S)
        except asyncio.TimeoutError:
            raise Broken("设备很久没有回应", True) from None
        except (ConnectionError, OSError) as exc:
            raise exc if isinstance(exc, Broken) else Broken("连接已断开", True) from None
        finally:
            self.waiting.pop(number, None)
            self.used = time.monotonic()

    def close(self) -> None:
        self.alive = False
        if self.task is not None:
            self.task.cancel()


def changes(op: Any) -> bool:
    """Whether doing it twice could matter. An operation this version does not know counts as one that does."""
    from . import containers, files, network, services, software, system  # noqa: F401 -- they fill OPS
    from .core import OPS
    return OPS.get(str(op), (None, True))[1]


class SystemLinks:
    """The desktops this device has open on others: the stream of each, or the gateway in its place."""

    def __init__(self, root: Path, connect: Callable[[str], Awaitable[tuple]], hold: Callable[[str], Any]):
        self.root, self.connect, self.hold = root, connect, hold
        self.links: dict[str, Link] = {}
        self.opening: dict[str, asyncio.Lock] = {}
        self.gateway_until: dict[str, tuple[float, str]] = {}
        self.sweeper: asyncio.Task | None = None
        self.http = None

    async def _link(self, device_id: str) -> Link | None:
        link = self.links.get(device_id)
        if link is not None and link.alive:
            return link
        async with self.opening.setdefault(device_id, asyncio.Lock()):
            link = self.links.get(device_id)
            if link is not None and link.alive:
                return link
            if self.gateway_until.get(device_id, (0.0, ""))[0] > time.monotonic():
                return None
            try:
                path, route, ticket = await self.connect(device_id)
                link = await Link(route).open(path, ticket)
            except Exception as exc:  # noqa: BLE001 -- no tunnel and no relay device: the gateway still works
                reason = exc.message if isinstance(exc, remote.RemoteError) else str(exc) or type(exc).__name__
                log.info("server desktop of %s: no direct stream (%s); through the gateway", device_id, reason)
                self.gateway_until[device_id] = (time.monotonic() + GATEWAY_S, f"网关中转（{reason[:80]}）")
                return None
            self.links[device_id] = link
            if self.sweeper is None or self.sweeper.done():
                self.sweeper = asyncio.create_task(self._sweep())
            return link

    async def _sweep(self) -> None:
        while self.links:
            await asyncio.sleep(5)
            now = time.monotonic()
            for device_id, link in list(self.links.items()):
                if not link.alive or (not link.waiting and now - link.used > IDLE_S):
                    link.close()
                    del self.links[device_id]

    async def call(self, device_id: str, body: dict) -> dict:
        """One operation on ``device_id``. An operation that changes something is never sent a second time."""
        for attempt in (0, 1):
            link = await self._link(device_id)
            if link is None:
                break
            try:
                with self.hold(device_id):
                    return {**await link.call(body), "route": link.route}
            except Broken as exc:
                link.close()
                if exc.sent and changes(body.get("op")):
                    return {"error": "连接在执行中断开，不确定这一步有没有完成，请看结果后再决定是否重做", "code": "interrupted"}
                if attempt:
                    self.gateway_until[device_id] = (time.monotonic() + GATEWAY_S, "网关中转（直连中断）")
        return {**await self._gateway(device_id, body), "route": self.gateway_until.get(device_id, (0, "网关中转"))[1]}

    async def _gateway(self, device_id: str, body: dict) -> dict:
        import httpx
        origin, agent_id, token = remote.credentials(self.root)
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=ANSWER_S, trust_env=False)
        try:
            response = await self.http.post(f"{origin}/api/devices/{quote(device_id, safe='')}/system", json=body,
                                            headers=remote.headers(agent_id, token))
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.ConnectError) or not changes(body.get("op")):
                raise remote.RemoteError(502, "连不上网关", "gateway_unreachable") from None
            return {"error": "连接在执行中断开，不确定这一步有没有完成，请看结果后再决定是否重做", "code": "interrupted"}
        if response.status_code != 200:
            raise remote._gateway_error(response)
        return response.json()

    async def close(self) -> None:
        for link in self.links.values():
            link.close()
        self.links.clear()
        if self.sweeper is not None:
            self.sweeper.cancel()
        if self.http is not None:
            await self.http.aclose()
