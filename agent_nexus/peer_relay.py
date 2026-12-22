"""Replaceable, authenticated rendezvous and ciphertext relay for peer/1.

Relay admission is separate from device membership. The operator provisions a
relay-only credential; it cannot sign invitations, change permissions or read
inner TLS. No registration can claim another device's address without its key.
"""
from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import ssl
from collections import defaultdict
from contextlib import asynccontextmanager
from http import HTTPStatus

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import WebSocketException

from . import peer_trust as trust
from .peer_transport import MAX_MESSAGE, close

CHUNK = 65536
MAX_WIRES = 192
MAX_WAITERS = 4
WAIT_SECONDS = 60
CONTROL_TIMEOUT = 6
ID_RE = re.compile(r"^[0-9a-f]{64}$")


async def _first(*coros) -> None:
    tasks = {asyncio.create_task(coro) for coro in coros}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _bridge(ws, reader, writer) -> None:
    async def inbound():
        async for data in ws:
            if not isinstance(data, bytes):
                raise trust.PeerError("relay requires binary frames")
            writer.write(data)
            await writer.drain()

    async def outbound():
        while data := await reader.read(CHUNK):
            await ws.send(data)

    try:
        await _first(inbound(), outbound())
    finally:
        await close(writer)


class Relay:
    def __init__(self, token: str):
        self.token = self._token(token)
        self.waiting: dict[str, dict] = defaultdict(dict)
        self.wires = 0

    @staticmethod
    def _token(token: str) -> str:
        if (not isinstance(token, str) or not 24 <= len(token) <= 256
                or not trust.ALPHABET.fullmatch(token)):
            raise trust.PeerError("relay needs a separate strong URL-safe access token")
        return token

    def admitted(self, connection, request):
        # Reject duplicate headers, unexpected path/query, and browser requests.
        auth = request.headers.get_all("Authorization")
        if (len(auth) != 1 or not auth[0].isascii() or not hmac.compare_digest(auth[0], "Bearer " + self.token)
                or request.headers.get_all("Origin") or request.path != "/peer/relay"):
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Relay admission required")
        if self.wires >= MAX_WIRES:
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Relay capacity reached")
        return None

    async def client(self, ws):
        if self.wires >= MAX_WIRES:
            await ws.close(1013, "Relay capacity reached")
            return
        self.wires += 1
        listener_key = None
        listener_done = None
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                challenge = trust._b64(secrets.token_bytes(24))
                await ws.send(trust._json({"nonce": challenge}).decode())
                raw = await ws.recv()
                if not isinstance(raw, str) or len(raw) > 2048:
                    raise trust.PeerError("relay registration refused")
                record = trust.load_json(raw.encode())
                proof = trust.verify(record, record.get("sender"), "relay", {"sender", "target", "nonce", "action"})
                peer = trust.peer_id(proof["sender"])
                target = proof["target"]
                if proof["nonce"] != challenge or not isinstance(target, str) or not ID_RE.fullmatch(target):
                    raise trust.PeerError("invalid relay challenge response")

                if proof["action"] == "listen" and target == peer:
                    listeners = self.waiting[peer]
                    if len(listeners) >= MAX_WAITERS:
                        raise trust.PeerError("relay has sufficient listeners")
                    listener_key = peer
                    listener_done = asyncio.Event()
                    await ws.send("waiting")
                    listeners[ws] = listener_done
                    # The client never writes before "ready"; TCP/TLS remains end-to-end.
                elif proof["action"] == "dial" and target != peer:
                    listeners = self.waiting.get(target)
                    if not listeners:
                        raise trust.PeerError("peer is not registered with this relay")
                    endpoint, complete = next(iter(listeners.items()))
                    del listeners[endpoint]
                    if not listeners:
                        self.waiting.pop(target, None)
                else:
                    raise trust.PeerError("invalid relay mode")

            if listener_done is not None:
                try:
                    # Replace unpaired listeners periodically, but don't cut a live pair.
                    async with asyncio.timeout(WAIT_SECONDS):
                        await _first(listener_done.wait(), ws.wait_closed())
                except TimeoutError:
                    if ws not in self.waiting.get(listener_key, {}):
                        await _first(listener_done.wait(), ws.wait_closed())
                return

            try:
                await endpoint.send("ready")
                await ws.send("ready")
                await _first(self._copy(ws, endpoint), self._copy(endpoint, ws))
            finally:
                complete.set()
                await endpoint.close()
        except (TimeoutError, trust.PeerError, UnicodeError, WebSocketException, OSError):
            await ws.close(1008, "Relay route unavailable")
        finally:
            if listener_key is not None:
                listeners = self.waiting.get(listener_key)
                if listeners is not None:
                    listeners.pop(ws, None)
                    if not listeners:
                        self.waiting.pop(listener_key, None)
            self.wires -= 1

    @staticmethod
    async def _copy(source, dest):
        async for frame in source:
            if not isinstance(frame, bytes):
                raise trust.PeerError("relay requires binary frames")
            await dest.send(frame)

    def serve(self, host, port, tls: ssl.SSLContext):
        if tls is None:
            raise trust.PeerError("relay requires a trusted HTTPS certificate")
        return serve(self.client, host, port, ssl=tls, process_request=self.admitted,
                     compression=None, origins=[None], max_size=CHUNK, max_queue=8,
                     open_timeout=CONTROL_TIMEOUT, close_timeout=1)


class RelayClient:
    def __init__(self, store: trust.PeerStore, tokens: dict[str, str], *, tls=None):
        self.store = store
        self.tokens = {route: Relay._token(token) for route, token in tokens.items()
                       if trust._contacts([route]) and route.startswith("wss://")}
        self.tls = tls or ssl.create_default_context()
        self.tasks: list[asyncio.Task] = []
        self.paired: set[asyncio.Task] = set()
        self.stopping = False

    @asynccontextmanager
    async def _socket(self, url, mode, target):
        token = self.tokens.get(url)
        if not token:
            raise trust.PeerError("this relay is not configured")
        # Never forward this relay's token to a host in a different contact.
        # Redirects are denied by checking the pinned origin at connection creation.
        try:
            async with _NoRedirect(url, ssl=self.tls, additional_headers={"Authorization": "Bearer " + token},
                                   compression=None, max_size=CHUNK, max_queue=8,
                                   open_timeout=CONTROL_TIMEOUT, close_timeout=1) as ws:
                async with asyncio.timeout(CONTROL_TIMEOUT):
                    control = await ws.recv()
                    if not isinstance(control, str) or len(control) > 256:
                        raise trust.PeerError("invalid relay challenge")
                    hello = trust.load_json(control.encode())
                    nonce = hello.get("nonce")
                    trust._unb64(nonce, size=24, maximum=32)
                    proof = await asyncio.to_thread(self.store.signed_request, "relay", {
                        "action": mode, "target": target, "nonce": nonce})
                    await ws.send(trust._json(proof).decode())
                yield ws
        except (WebSocketException, TimeoutError, OSError) as exc:
            raise trust.PeerError("relay unavailable") from exc

    @asynccontextmanager
    async def open(self, url: str, target: str, peer_tls: ssl.SSLContext):
        async with self._socket(url, "dial", target) as ws:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                if await ws.recv() != "ready":
                    raise trust.PeerError("relay unavailable")
            # Only one local TCP client; asyncio/OpenSSL drives real TLS over the
            # resulting byte stream. No custom encryption or TLS termination here.
            accepted = asyncio.get_running_loop().create_future()

            async def proxy(reader, writer):
                if not accepted.done():
                    accepted.set_result((reader, writer))
                else:
                    await close(writer)

            server = await asyncio.start_server(proxy, "127.0.0.1", 0, limit=MAX_MESSAGE)
            async with server:
                port = server.sockets[0].getsockname()[1]
                connect_task = asyncio.create_task(asyncio.open_connection(
                    "127.0.0.1", port, ssl=peer_tls, server_hostname="", limit=MAX_MESSAGE,
                    ssl_handshake_timeout=CONTROL_TIMEOUT))
                bridge = None
                streams = None
                try:
                    async with asyncio.timeout(CONTROL_TIMEOUT):
                        raw = await accepted
                        bridge = asyncio.create_task(_bridge(ws, *raw))
                        streams = await connect_task
                    yield streams
                finally:
                    for task in (connect_task, bridge):
                        if task is not None and not task.done():
                            task.cancel()
                    await asyncio.gather(*(t for t in (connect_task, bridge) if t), return_exceptions=True)
                    if streams:
                        await close(streams[1])

    def start(self, addr: tuple[str, int]) -> None:
        if self.tasks or self.paired:
            raise trust.PeerError("relay registrations already running")
        self.stopping = False
        for url in self.tokens:
            # Two standby routes allow simultaneous requests. A slot is
            # registered anew once its stream is closed or a relay restarts.
            for _ in range(2):
                self.tasks.append(asyncio.create_task(self._standby(url, addr)))

    async def stop(self) -> None:
        self.stopping = True
        tasks, self.tasks = self.tasks + list(self.paired), []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _standby(self, url: str, addr: tuple[str, int]) -> None:
        delay = 0.25
        own = trust.peer_id(await asyncio.to_thread(self.store.identity))
        while not self.stopping:
            context = self._socket(url, "listen", own)
            entered = False
            try:
                ws = await context.__aenter__()
                entered = True
                async with asyncio.timeout(CONTROL_TIMEOUT):
                    if await ws.recv() != "waiting":
                        raise trust.PeerError("relay registration rejected")
                delay = 0.25
                if await ws.recv() != "ready":
                    raise trust.PeerError("relay unavailable")
                if len(self.paired) >= 12 or self.stopping:
                    raise trust.PeerError("peer stream capacity reached")
                task = asyncio.create_task(self._paired_bridge(context, ws, addr))
                self.paired.add(task)
                task.add_done_callback(self.paired.discard)
                entered = False  # the bridge owns the context; establish a new standby immediately
            except (OSError, WebSocketException, trust.PeerError, TimeoutError):
                # Capped backoff + jitter keeps relay restarts from producing a burst.
                await asyncio.sleep(delay + secrets.randbelow(250) / 1000)
                delay = min(delay * 2, 15)
            finally:
                if entered:
                    await context.__aexit__(None, None, None)

    @staticmethod
    async def _paired_bridge(context, ws, addr):
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                reader, writer = await asyncio.open_connection(*addr)
            await _bridge(ws, reader, writer)
        except (OSError, WebSocketException, trust.PeerError, TimeoutError):
            pass
        finally:
            await context.__aexit__(None, None, None)


class _NoRedirect(connect):
    def process_redirect(self, exc):
        # websockets >=14 connection hook. A 30x never forwards admission.
        return exc
