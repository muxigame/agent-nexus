"""Ephemeral, owner-granted TCP port mapping; IPv4 loopback at both ends.

The gateway identifies the caller and issues an ordinary one-use remote hub
ticket. Only E2E paths are accepted. A grant matches that caller and exactly
one destination port. The lease stream owns the listener's lifetime; its
closure tears down both sides. Nothing is stored on disk.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from .features import PORTS_AUTO_GRANT as AUTO_FEATURE
from .remote_hub import BEGIN, DATA, ERROR, EXIT, READY, frame, read_frame

FEATURE = "ports/1"
AUTO_WINDOW_S = 45
HOST = "127.0.0.1"
TTL = 15 * 60
SHORT_TTL_MAX = 8 * 60
LIMIT = 8
CONNECTIONS = 8
CHUNK = 64 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,160}")


class HeldWriter:
    """Keep the existing tunnel's idle reaper off while a port stream uses it."""
    def __init__(self, writer, cleanup):
        self.writer, self.cleanup = writer, cleanup
        self.write, self.drain = writer.write, writer.drain

    def close(self):
        try:
            self.writer.close()
        finally:
            self.cleanup.close()


class PortError(ValueError):
    def __init__(self, message: str, code: str = "port_mapping", status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


def port_number(value: Any, *, automatic: bool = False) -> int:
    if type(value) is not int or not (0 if automatic else 1) <= value <= 65535:
        raise PortError("端口必须是 1 到 65535 的整数" + ("，0 表示自动分配" if automatic else ""), "bad_port", 400)
    return value


def short_ttl(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= SHORT_TTL_MAX:
        raise PortError("短时授权期限须为 1 至 480 秒的整数", "bad_ttl", 400)
    return value


def peer_id(value: Any) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise PortError("无效的设备标识", "bad_device", 400)
    return value


def intent_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise PortError("invalid mapping intent", "bad_port_intent", 400)
    return value


def _ensure(test: bool) -> None:
    if not test:
        raise PortError("端口授权不存在、已到期或连接已变化", "port_denied", 403)


async def _send(writer, kind, payload):
    writer.write(frame(kind, payload))
    await writer.drain()


async def _hello(reader):
    kind, payload = await asyncio.wait_for(read_frame(reader), 10)
    if kind != BEGIN or len(payload) > 512:
        raise ValueError("invalid request")
    obj = json.loads(payload)
    if not isinstance(obj, dict):
        raise ValueError("invalid request")
    return obj


async def _ready(reader):
    kind, payload = await asyncio.wait_for(read_frame(reader), 15)
    if kind == ERROR:
        raise PortError("目标未授权此端口，或该端口上的服务不可用", "port_denied", 403)
    if kind != READY or len(payload) > 512:
        raise PortError("目标客户端不支持端口映射", "port_unsupported")
    body = json.loads(payload)
    if not isinstance(body, dict):
        raise ValueError("invalid response")
    return body


def _close(writer):
    if writer is not None:
        with contextlib.suppress(OSError, RuntimeError):
            writer.close()


def _cancel(tasks):
    current = asyncio.current_task()
    for task in tuple(tasks):
        if task is not current:
            task.cancel()


async def _bridge(local_reader, local_writer, tunnel_reader, tunnel_writer, current):
    """Back-pressure and TCP half-close over the sealed framed tunnel."""
    async def send():
        while current():
            data = await local_reader.read(CHUNK)
            _ensure(current())
            await _send(tunnel_writer, DATA if data else EXIT, data)
            if not data:
                return

    async def receive():
        while current():
            kind, data = await read_frame(tunnel_reader)
            _ensure(current())
            if kind == EXIT and not data:
                if local_writer.can_write_eof():
                    local_writer.write_eof()
                    await local_writer.drain()
                else:
                    _close(local_writer)
                return
            if kind != DATA or not data or len(data) > CHUNK:
                raise ValueError("invalid stream frame")
            local_writer.write(data)
            await local_writer.drain()

    tasks = [asyncio.create_task(send()), asyncio.create_task(receive())]
    try:
        await asyncio.gather(*tasks)
    finally:
        _cancel(tasks)
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class Grant:
    id: str
    peer: str
    port: int
    context: tuple[str, str]
    until: float
    leases: dict[str, set] = field(default_factory=dict)
    controls: set = field(default_factory=set)
    expiry: asyncio.TimerHandle | None = None
    intent: str | None = None
    lease_until: float = 0

    def view(self):
        return {"id": self.id, "peer": self.peer, "port": self.port,
                "remaining_s": max(0, int(self.until - time.monotonic()))}


@dataclass
class Mapping:
    id: str
    peer: str
    port: int
    context: tuple[str, str]
    until: float
    lease: str
    writer: Any
    server: Any = None
    tasks: set = field(default_factory=set)
    last_error: str = ""
    expiry: asyncio.TimerHandle | None = None
    intent: str | None = None

    def view(self):
        return {"id": self.id, "peer": self.peer, "port": self.port,
                "local_port": self.server.sockets[0].getsockname()[1],
                "remaining_s": max(0, int(self.until - time.monotonic())),
                "connections": max(0, len(self.tasks) - 1), "last_error": self.last_error}


class PortMaps:
    def __init__(self, current, dial, protected=lambda: ()):
        self.current, self.dial, self.protected = current, dial, protected
        self.grants: dict[str, Grant] = {}
        self.mappings: dict[str, Mapping] = {}
        self.pending = 0
        self.on_stop = None

    def _valid(self, item):
        return time.monotonic() < item.until and item.context == self.current()

    def _context(self, binding: str):
        context = self.current()
        _ensure(context is not None and binding == context[0])
        return context

    def _grant_valid(self, grant):
        return self.grants.get(grant.id) is grant and self._valid(grant) and grant.port not in self.protected()

    def _map_valid(self, mapping):
        return self.mappings.get(mapping.id) is mapping and self._valid(mapping)

    def grant(self, peer: str, port: int, binding: str, *, ttl_seconds: int | None = None) -> dict:
        context = self._context(binding)
        peer, port = peer_id(peer), port_number(port)
        if port in self.protected():
            raise PortError("不能映射本机控制或管理端口", "protected_port", 403)
        if peer == context[1]:
            raise PortError("请授权给另一台设备", "bad_device", 400)
        self.sweep()
        if any(g.peer == peer and g.port == port and g.intent is None for g in self.grants.values()):
            raise PortError("已有对此设备和端口的授权，请先撤销")
        if len(self.grants) >= LIMIT:
            raise PortError("设备授权已达上限")
        lifetime = TTL if ttl_seconds is None else short_ttl(ttl_seconds)
        grant = Grant(secrets.token_hex(12), peer, port, context, time.monotonic() + lifetime)
        if ttl_seconds is not None:
            grant.expiry = asyncio.get_running_loop().call_later(
                max(0, grant.until - time.monotonic()), self.revoke, grant.id
            )
        self.grants[grant.id] = grant
        return grant.view()

    def _expiry(self, grant):
        if grant.expiry:
            grant.expiry.cancel()
        grant.expiry = asyncio.get_running_loop().call_later(max(0, grant.until - time.monotonic()), self.revoke, grant.id)

    def auto_grant(self, peer, port, intent, binding):
        context = self._context(binding)
        peer, port, intent = peer_id(peer), port_number(port), intent_id(intent)
        if port in self.protected():
            raise PortError("mapped port is protected", "protected_port", 403)
        if peer == context[1]:
            raise PortError("mapping must target a different device", "bad_device", 400)
        self.sweep()
        if any(g.intent == intent for g in self.grants.values()):
            raise PortError("mapping intent already exists", "port_intent_exists")
        if len(self.grants) >= LIMIT:
            raise PortError("port grant limit reached", "port_limit")
        now = time.monotonic()
        grant = Grant(secrets.token_hex(12), peer, port, context, now + AUTO_WINDOW_S,
                      intent=intent, lease_until=now + TTL)
        self._expiry(grant)
        self.grants[grant.id] = grant

    def auto_revoke(self, peer, port, intent, binding):
        self._context(binding)
        peer, port, intent = peer_id(peer), port_number(port), intent_id(intent)
        grant = next((g for g in self.grants.values() if (g.peer,g.port,g.intent)==(peer,port,intent)),None)
        if grant is not None:
            self.revoke(grant.id)

    def permits_peer(self, peer):
        return any(g.peer == peer and self._grant_valid(g) for g in self.grants.values())

    def revoke(self, id):
        item = self.grants.pop(id, None)
        if item is not None:
            if item.expiry is not None:
                item.expiry.cancel()
            _cancel(item.controls)
            for tasks in item.leases.values():
                _cancel(tasks)

    def stop(self, id):
        mapping = self.mappings.pop(id, None)
        if mapping is not None:
            if mapping.expiry is not None:
                mapping.expiry.cancel()
            mapping.server.close()
            _close(mapping.writer)
            _cancel(mapping.tasks)
            if mapping.intent is not None and self.on_stop is not None:
                self.on_stop(mapping)

    def clear(self):
        for id in tuple(self.mappings):
            self.stop(id)
        for id in tuple(self.grants):
            self.revoke(id)

    def sweep(self):
        for id, value in tuple(self.grants.items()):
            if not self._valid(value):
                self.revoke(id)
        for id, value in tuple(self.mappings.items()):
            if not self._valid(value):
                self.stop(id)

    async def watch(self):
        while True:
            self.sweep()
            await asyncio.sleep(0.25)

    def view(self):
        self.sweep()
        return {"grants": [g.view() for g in self.grants.values()],
                "mappings": [m.view() for m in self.mappings.values()]}

    async def serve(self, caller, reader, writer):
        """Called only after validating an end-to-end service ticket."""
        try:
            info = await _hello(reader)
            port = port_number(info.get("port"))
            intent = intent_id(info["intent"]) if "intent" in info else None
            anchor = {"port":port, **({"intent":intent} if intent else {})}
            grant = next((g for g in self.grants.values()
                          if (g.peer,g.port,g.intent)==(caller,port,intent) and self._grant_valid(g)), None)
            _ensure(grant is not None)
            if info == {"op":"lease", **anchor}:
                if len(grant.leases) >= (1 if intent else 2):
                    raise PortError("授权连接已达上限")
                lease = secrets.token_urlsafe(24)
                tasks = grant.leases[lease] = set()
                task = asyncio.current_task()
                grant.controls.add(task)
                try:
                    if intent:
                        grant.until = grant.lease_until
                        self._expiry(grant)
                    result = {"lease": lease, "remaining_s": grant.view()["remaining_s"]}
                    if intent:
                        result["intent"] = intent
                    elif grant.expiry is not None:
                        result["short_ttl"] = True
                    await _send(writer, READY, result)
                    await reader.read(1)  # lifetime; arbitrary data closes it too
                finally:
                    grant.leases.pop(lease, None)
                    grant.controls.discard(task)
                    _cancel(tasks)
                    if intent:
                        self.revoke(grant.id)
                return
            lease = info.get("lease")
            if info != {"op":"connect",**anchor,"lease":lease} or not isinstance(lease,str):
                raise ValueError("invalid operation")
            tasks = grant.leases.get(lease)
            _ensure(tasks is not None)
            if sum(map(len, grant.leases.values())) >= CONNECTIONS:
                raise PortError("授权连接已达上限")
            task = asyncio.current_task()
            tasks.add(task)
            local_writer = None
            valid = lambda: self._grant_valid(grant) and grant.leases.get(lease) is tasks
            try:
                _ensure(valid())
                local_reader, local_writer = await asyncio.wait_for(asyncio.open_connection(HOST, grant.port), 5)
                _ensure(valid())
                await _send(writer, READY, {})
                await _bridge(local_reader, local_writer, reader, writer, valid)
            finally:
                tasks.discard(task)
                _close(local_writer)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, ValueError):
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(_send(writer, ERROR, {"error": "port unavailable"}), 1)

    async def create(self, peer, port, local_port, binding, *, intent=None):
        context = self._context(binding)
        peer, port, local_port = peer_id(peer), port_number(port), port_number(local_port, automatic=True)
        if peer == context[1]:
            raise PortError("本机服务无须端口映射", "bad_device", 400)
        if len(self.mappings) + self.pending >= LIMIT:
            raise PortError("本机映射已达上限")
        self.pending += 1
        writer = server = None
        try:
            reader, writer = await asyncio.wait_for(self.dial(peer, context), 20)
            self._context(binding)
            lease_started = time.monotonic()
            anchor = {"intent":intent_id(intent)} if intent is not None else {}
            await _send(writer, BEGIN, {"op":"lease","port":port,**anchor})
            result = await _ready(reader)
            self._context(binding)
            if intent is not None and result.get("intent") != intent:
                raise PortError("target did not confirm the exact mapping intent", "port_intent_mismatch", 403)
            lease, lifetime = result.get("lease"), result.get("remaining_s")
            if not isinstance(lease, str) or len(lease) != 32 or type(lifetime) is not int or not 0 < lifetime <= TTL:
                raise PortError("目标授权已到期或返回无效", "port_denied", 403)
            short = result.get("short_ttl", False)
            if type(short) is not bool or (short and lifetime > SHORT_TTL_MAX):
                raise PortError("目标授权已到期或返回无效", "port_denied", 403)
            # The peer rounds remaining seconds down. For an explicit short lease,
            # start the caller deadline before sending BEGIN, not after READY arrives.
            # Round trip latency can only shorten the caller deadline.
            until = (lease_started if short or intent else time.monotonic()) + lifetime
            mapping = Mapping(secrets.token_hex(12), peer, port, context, until, lease, writer, intent=intent)

            def accept(local_reader, local_writer):
                if not self._map_valid(mapping) or len(mapping.tasks) >= CONNECTIONS + 1:
                    _close(local_writer)
                    return
                task = asyncio.create_task(self._connect(mapping, local_reader, local_writer))
                mapping.tasks.add(task)
                task.add_done_callback(mapping.tasks.discard)

            try:
                server = await asyncio.start_server(accept, HOST, local_port, backlog=CONNECTIONS, start_serving=False)
            except OSError:
                raise PortError("本机端口无法绑定，请换一个端口或自动分配", "port_in_use") from None
            self._context(binding)
            mapping.server = server
            self.mappings[mapping.id] = mapping
            try:
                await server.start_serving()
                _ensure(self._map_valid(mapping))
            except BaseException:
                self.stop(mapping.id)
                raise
            if short or intent:
                mapping.expiry = asyncio.get_running_loop().call_later(
                    max(0, mapping.until - time.monotonic()), self.stop, mapping.id
                )
            waiter = asyncio.create_task(self._lease(mapping, reader))
            mapping.tasks.add(waiter)
            waiter.add_done_callback(mapping.tasks.discard)
            writer = server = None
            return mapping.view()
        finally:
            self.pending -= 1
            _close(writer)
            if server is not None:
                server.close()

    async def _lease(self, mapping, reader):
        try:
            await reader.read(1)
        except (OSError, ValueError):
            pass
        finally:
            self.stop(mapping.id)

    async def _connect(self, mapping, local_reader, local_writer):
        writer = None
        valid = lambda: self._map_valid(mapping)
        try:
            _ensure(valid())
            reader, writer = await asyncio.wait_for(self.dial(mapping.peer, mapping.context), 20)
            _ensure(valid())
            anchor = {"intent":mapping.intent} if mapping.intent is not None else {}
            await _send(writer, BEGIN, {"op":"connect","port":mapping.port,"lease":mapping.lease,**anchor})
            await _ready(reader)
            _ensure(valid())
            mapping.last_error = ""
            await _bridge(local_reader, local_writer, reader, writer, valid)
        except (OSError, ValueError, asyncio.IncompleteReadError):
            mapping.last_error = "连接未建立或中断，请检查目标服务或授权"
        finally:
            _close(writer)
            _close(local_writer)
