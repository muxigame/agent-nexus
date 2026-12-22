"""Authenticated peer requests over direct TLS or an opaque relay route."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import secrets
import ssl
import tempfile
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from . import peer_trust as trust
from .local_mcp import is_loopback

log = logging.getLogger(__name__)
MAX_MESSAGE = 128 * 1024
MAX_CONNECTIONS = 32
CONNECT_TIMEOUT = 8
ROUTE_STAGGER = 0.18
RPC_TIMEOUT = 12
ALPN = "anx-peer/1"
TOOLS = {"mcp.device_info": "device_info", "mcp.device_time": "curr_time"}
assert TOOLS.keys() == trust.MCP_SERVICES


def _server_tls(store: trust.PeerStore) -> ssl.SSLContext:
    # TLS server authentication is a public-key pin from the verified invitation/known peer.
    # Regenerating a short-lived certificate doesn't change that pin. No CA shared across devices.
    key = store.credentials()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, trust.peer_id(trust.public(key)))])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30)).sign(key, None))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols([ALPN])
    # Native OpenSSL only loads PEM via files. The private copy never enters the repository,
    # environment, arguments or tool result, and is removed immediately after load.
    with tempfile.TemporaryDirectory(dir=store.path.parent, prefix=".peer-tls-") as path:
        pem = Path(path) / "identity.pem"
        fd = os.open(pem, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(cert.public_bytes(Encoding.PEM))
            f.write(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        ctx.load_cert_chain(str(pem))
    return ctx


def _client_tls() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols([ALPN])
    # A trust-on-first-use connection is NOT allowed: _pin validates a previously
    # supplied, signed public key before challenge/credentials/application data.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _pin(writer: asyncio.StreamWriter, expected: str) -> None:
    ss = writer.get_extra_info("ssl_object")
    if ss is None or ss.selected_alpn_protocol() != ALPN:
        raise trust.PeerError("wrong peer TLS protocol")
    data = ss.getpeercert(binary_form=True)
    if not data:
        raise trust.PeerError("peer did not prove its identity")
    key = x509.load_der_x509_certificate(data).public_key()
    if not isinstance(key, Ed25519PublicKey) or key.public_bytes_raw() != trust._unb64(expected, size=32):
        raise trust.PeerError("wrong peer identity")


async def _read(r: asyncio.StreamReader) -> dict:
    line = await r.readline()
    if not line.endswith(b"\n") or len(line) > MAX_MESSAGE:
        raise trust.PeerError("invalid peer frame")
    return trust.load_json(line)


async def _send(w: asyncio.StreamWriter, value: dict) -> None:
    wire = trust._json(value)
    if len(wire) >= MAX_MESSAGE:
        raise trust.PeerError("peer response is too large")
    w.write(wire + b"\n")
    await w.drain()


async def close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with suppress(OSError, asyncio.TimeoutError, ssl.SSLError):
        await asyncio.wait_for(writer.wait_closed(), 1)


class LocalTools:
    """Use the same trusted local-device plugin and token as the local MCP."""

    def __init__(self, local_mcp):
        self.local_mcp = local_mcp

    async def __call__(self, service: str):
        name = TOOLS.get(service)
        if name is None:
            raise trust.PeerError("local MCP capability unavailable")
        return await self.invoke(name, {})

    async def invoke(self, name: str, args: dict):
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport
        if name not in ("device_info", "curr_time", "file_list", "file_read", "file_write") or not self.local_mcp.settings["enabled"]:
            raise trust.PeerError("local MCP capability unavailable")
        target = await asyncio.to_thread(self.local_mcp._device_plugin)
        if not target:
            raise trust.PeerError("local MCP capability unavailable")
        url, token = target
        if not is_loopback(urlsplit(url).hostname):
            raise trust.PeerError("local MCP target must be loopback")
        try:
            import httpx2 as http
        except ImportError:
            import httpx as http

        def local_client(**kwargs):
            return http.AsyncClient(**{**kwargs, "trust_env": False, "follow_redirects": False})

        transport = StreamableHttpTransport(url, auth=token, httpx_client_factory=local_client)
        async with Client(transport, timeout=RPC_TIMEOUT - 1) as client:
            result = await client.call_tool(name, args, raise_on_error=False)
            return {"isError": result.is_error, "structuredContent": result.structured_content,
                    "content": [c.model_dump(mode="json", by_alias=True, exclude_none=True) for c in result.content]}


class PeerService:
    def __init__(self, store: trust.PeerStore, tool: Callable[[str], Awaitable], *, locked=lambda: False,
                 contacts=None, relay=None, remote=None, agents=None, prompts=None):
        self.store, self.tool, self.locked = store, tool, locked
        self.remote = remote
        self.agents = agents
        self.prompts = prompts
        self.outbound: set = set()
        self.dialing: set[asyncio.Task] = set()
        self.route_waiters: set[asyncio.Future] = set()
        self.stopped = False
        self.contacts = contacts or (lambda: [])
        self.relay = relay
        self.listener: asyncio.Server | None = None
        self.connections: set[asyncio.Task] = set()

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> tuple[str, int]:
        """Explicit opt-in listener; never bind the local console or MCP to the public network."""
        if self.listener is not None:
            raise trust.PeerError("peer listener already running")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            raise trust.PeerError("peer listener requires an explicit IP address") from None
        ssl_ctx = await asyncio.to_thread(_server_tls, self.store)
        self.listener = await asyncio.start_server(self.handle, str(address), port, ssl=ssl_ctx,
                                                   ssl_handshake_timeout=CONNECT_TIMEOUT, limit=MAX_MESSAGE)
        self.stopped = False
        a = self.listener.sockets[0].getsockname()
        return str(a[0]), a[1]

    async def stop(self) -> None:
        self.stopped = True
        for waiter in self.route_waiters:
            if not waiter.done():
                waiter.set_result(None)
        if self.listener:
            self.listener.close()
            await self.listener.wait_closed()
            self.listener = None
        tasks = list(self.connections)
        for task in tasks:
            task.cancel()
        # Dialing includes selected routes until their owners release them. Close
        # established writers normally, then cancel pre-auth work still in flight.
        writers = list(self.outbound)
        for writer in writers:
            writer.close()
        await asyncio.gather(*(w.wait_closed() for w in writers), *tasks, return_exceptions=True)
        unfinished = list(self.dialing)
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.stopped or len(self.connections) >= MAX_CONNECTIONS:
            await close(writer)
            return
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            secure = writer.get_extra_info("ssl_object")
            if secure is None or secure.selected_alpn_protocol() != ALPN:
                return
            async with asyncio.timeout(RPC_TIMEOUT) as limit:
                nonce = trust._b64(secrets.token_bytes(24))
                await _send(writer, {"nonce": nonce})
                record = await _read(reader)
                source = record.get("sender")
                req = trust.verify(record, source, "request", {"nonce", "network", "target", "sender", "action", "data"})
                target = await asyncio.to_thread(self.store.identity)
                if req["nonce"] != nonce or req["target"] != target or target == source:
                    raise trust.PeerError("peer request not bound to this connection")
                if req["action"] == "agents":
                    limit.reschedule(asyncio.get_running_loop().time() + 48)
                if req["action"] == "stream":
                    stream = await self._verify_stream(req)
                    await _send(writer, {"ok": True, "data": None})
                else:
                    stream = None
                    result = await self.dispatch(req)
                    # If the lock changes during a call, don't disclose its response.
                    if self.locked():
                        raise trust.PeerError("peer device is locked")
                    await _send(writer, {"ok": True, "data": result})
            if stream is not None:
                await self._remote_stream(req, *stream, reader, writer)
        except (trust.PeerError, TimeoutError, OSError, ValueError, ssl.SSLError, RecursionError):
            with suppress(OSError, ValueError, asyncio.TimeoutError):
                await asyncio.wait_for(_send(writer, {"ok": False, "error": "peer request refused"}), 0.5)
        except Exception:  # Do not return plugin transport exceptions (URLs may contain secrets).
            log.warning("peer request failed inside the local service")
            with suppress(OSError, ValueError, asyncio.TimeoutError):
                await asyncio.wait_for(_send(writer, {"ok": False, "error": "peer service unavailable"}), 0.5)
        finally:
            self.connections.discard(task)
            await close(writer)

    async def _verify_stream(self, req):
        data = req["data"]
        if self.remote is None or self.locked() or not isinstance(data, dict) or set(data) != {"service", "options"}:
            raise trust.PeerError("peer stream refused")
        service = data["service"]
        options = self.remote.select(service, data["options"])
        await self._stream_permission(req, service)
        return service, options

    async def _stream_permission(self, req, service):
        net, sender = req["network"], req["sender"]
        if service == "ports":
            await asyncio.to_thread(self.store.known_peer, net, trust.peer_id(sender))
            if not self.remote.ports.permits_peer(net, sender):
                raise trust.PeerError("peer has no live port grant")
        else:
            await asyncio.to_thread(self.store.authorize, net, sender, service)

    async def _remote_stream(self, req, service, options, reader, writer):
        async def monitor():
            while True:
                await asyncio.sleep(0.3)
                if self.locked():
                    return
                try:
                    await self._stream_permission(req, service)
                except (trust.PeerError, OSError):
                    return

        tasks = [asyncio.create_task(self.remote.serve(service, req["network"], req["sender"], options, reader, writer)),
                 asyncio.create_task(monitor())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def dispatch(self, req: dict):
        if self.locked():
            raise trust.PeerError("peer device is locked")
        network, sender, data = req["network"], req["sender"], req["data"]
        if not isinstance(data, dict):
            raise trust.PeerError("malformed peer request")
        if req["action"] == "join" and set(data) == {"invite", "proof"}:
            offer = trust._parse_invite(data["invite"], int(self.store.clock()))
            if network != trust.peer_id(offer["root"]) or data["proof"].get("member") != sender:
                raise trust.PeerError("join not bound to this requester")
            return await asyncio.to_thread(self.store.redeem, data["invite"], data["proof"])
        if req["action"] == "contact" and set(data) == {"contacts"}:
            await asyncio.to_thread(self.store.record_contact, network, sender, data["contacts"])
            return trust._contacts(self.contacts())
        if req["action"] == "capabilities" and not data:
            grants = await asyncio.to_thread(self.store.grants_for, network, sender)
            ready = grants & self.remote.services if self.remote else set()
            # This advertises support, never grants: the precise port is checked in the lease protocol.
            if self.remote and "ports" in self.remote.services:
                ready.add("ports")
            if self.agents and self.agents.host is not None and "agents.run" in grants:
                ready.add("agents.run")
            from .join import local_hostname
            visible = await self.agents.models.visible(network, sender) if self.agents and hasattr(self.agents, "models") else []
            return {"services": sorted(ready), "name": local_hostname(), "models": visible}
        if req["action"] == "prompts" and self.prompts is not None:
            return await self.prompts.hosted(network, sender, data)
        if req["action"] == "agents" and self.agents is not None:
            return await self.agents.hosted(network, sender, data)
        if req["action"] == "workspace" and self.agents is not None:
            return await self.agents.workspace(network, sender, data)
        if req["action"] == "terminal_info" and not data and self.remote and self.remote.hub.terminals:
            await asyncio.to_thread(self.store.authorize, network, sender, "terminal")
            return await self.remote.hub.terminals.info({})
        if req["action"] == "call" and set(data) == {"service"} and isinstance(data["service"], str):
            service = data["service"]
            await asyncio.to_thread(self.store.authorize, network, sender, service)
            result = await self.tool(service)
            await asyncio.to_thread(self.store.authorize, network, sender, service)
            return result
        raise trust.PeerError("unknown peer operation")

    @asynccontextmanager
    async def connect(self, endpoint: str, target: str):
        url = urlsplit(endpoint)
        if url.scheme == "anx+tls":
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                url.hostname, url.port, ssl=_client_tls(), server_hostname="", limit=MAX_MESSAGE,
                ssl_handshake_timeout=CONNECT_TIMEOUT, happy_eyeballs_delay=0.2), CONNECT_TIMEOUT)
            try:
                _pin(writer, target)
                yield reader, writer
            finally:
                await close(writer)
        elif url.scheme == "wss" and self.relay is not None:
            async with self.relay.open(endpoint, trust.peer_id(target), _client_tls()) as streams:
                _pin(streams[1], target)
                yield streams
        else:
            raise trust.PeerError("peer contact isn't configured")

    @asynccontextmanager
    async def route(self, contacts, target):
        """Race only route setup, never duplicate an authenticated operation.

        Prefer direct first, then stagger backups rather than waiting a full
        connect timeout for each obsolete contact. Relay admission and identity
        pinning are unchanged; only the selected route receives the request.
        """
        if self.stopped or self.locked():
            raise trust.PeerError("peer transport is unavailable")
        contacts = [url for url in trust._contacts(contacts)
                    if url.startswith("anx+tls://") or (self.relay and url in self.relay.tokens)]
        ordered = sorted(contacts, key=lambda url: not url.startswith("anx+tls://"))
        if not ordered:
            raise trust.PeerError("no authenticated route to peer")
        loop = asyncio.get_running_loop()
        winner = loop.create_future()
        done = asyncio.Event()
        pending = len(ordered)

        advance = [asyncio.Event() for _ in ordered]

        async def try_endpoint(index, url, delay):
            nonlocal pending
            try:
                if delay:
                    # Do not wait out the stagger after the preceding endpoint has
                    # already failed. Keep the stagger while it may still win.
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(advance[index].wait(), timeout=delay)
                if not winner.done():
                    async with self.connect(url, target) as streams:
                        if not winner.done():
                            winner.set_result((streams, asyncio.current_task()))
                            await done.wait()
            except (OSError, TimeoutError, ValueError, ssl.SSLError):
                if not winner.done() and index + 1 < len(advance):
                    advance[index + 1].set()
            finally:
                pending -= 1
                if not pending and not winner.done():
                    winner.set_result(None)

        jobs = [asyncio.create_task(try_endpoint(
                    i, url, ROUTE_STAGGER * min(i, 2 if url.startswith("anx+tls://") else 3)))
                for i, url in enumerate(ordered)]
        selected = None
        self.dialing.update(jobs)
        self.route_waiters.add(winner)
        try:
            answer = await winner
            if answer is None:
                raise trust.PeerError("no authenticated route to peer")
            streams, selected = answer
            for task in jobs:
                if task is not selected:
                    task.cancel()
            yield streams
        finally:
            done.set()
            for task in jobs:
                if task is not selected and not task.done() and not task.cancelling():
                    task.cancel()
            try:
                await asyncio.gather(*jobs, return_exceptions=True)
            finally:
                self.dialing.difference_update(jobs)
                self.route_waiters.discard(winner)

    async def _exchange(self, reader, writer, network, target, action, data):
        async with asyncio.timeout(50 if action == "agents" else RPC_TIMEOUT):
            hello = await _read(reader)
            nonce = hello.get("nonce")
            trust._unb64(nonce, size=24, maximum=32)
            proof = await asyncio.to_thread(self.store.signed_request, "request", {
                "nonce": nonce, "network": network, "target": target, "action": action, "data": data})
            if self.stopped or self.locked():
                raise trust.PeerError("peer transport is unavailable")
            await _send(writer, proof)
            answer = await _read(reader)
            if answer.get("ok") is not True or "data" not in answer:
                raise trust.PeerError("peer request refused")
            return answer["data"]

    async def _request(self, network: str, target: str, contacts: list[str], action: str, data: dict):
        if self.locked():
            raise trust.PeerError("this device is locked")
        async with self.route(contacts, target) as (reader, writer):
            try:
                return await self._exchange(reader, writer, network, target, action, data)
            except (OSError, TimeoutError, ValueError, ssl.SSLError):
                raise trust.PeerError("peer request not completed") from None

    async def join(self, invite: str) -> str:
        offer = trust._parse_invite(invite, int(self.store.clock()))
        network = trust.peer_id(offer["root"])
        proof = await asyncio.to_thread(self.store.join_proof, invite)
        chain = await self._request(network, offer["issuer"], offer["contacts"], "join", {"invite": invite, "proof": proof})
        result = await asyncio.to_thread(self.store.accept, invite, chain)
        if self.contacts():
            with suppress(trust.PeerError):
                await self.refresh_contact(result, trust.peer_id(offer["issuer"]))
        return result

    async def refresh_contact(self, network: str, peer: str) -> None:
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        result = await self._request(network, key, contacts, "contact", {"contacts": self.contacts()})
        await asyncio.to_thread(self.store.record_contact, network, key, result)

    async def probe(self, network: str, peer: str, action: str):
        if action not in ("capabilities", "terminal_info"):
            raise trust.PeerError("unsupported peer query")
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        return await self._request(network, key, contacts, action, {})

    async def prompt_request(self, network: str, peer: str, data: dict):
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        return await self._request(network, key, contacts, "prompts", data)

    async def agent_request(self, network: str, peer: str, action: str, data: dict):
        if action not in ("agents", "workspace"):
            raise trust.PeerError("invalid agent route")
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        return await self._request(network, key, contacts, action, data)

    async def stream(self, network: str, peer: str, service: str, options: dict):
        if self.locked():
            raise trust.PeerError("this device is locked")
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        context = self.route(contacts, key)
        reader, writer = await context.__aenter__()
        try:
            await self._exchange(reader, writer, network, key, "stream", {"service": service, "options": options})
        except BaseException:
            await context.__aexit__(None, None, None)
            raise
        stream = PeerWriter(self, context, writer, network, peer)
        self.outbound.add(stream)
        return reader, stream

    async def call(self, network: str, peer: str, service: str):
        if service not in TOOLS:
            raise trust.PeerError("unsupported peer capability")
        key, contacts = await asyncio.to_thread(self.store.known_peer, network, peer)
        return await self._request(network, key, contacts, "call", {"service": service})


class PeerWriter:
    """Keep the authenticated context/relay alive until a legacy bridge finishes."""

    def __init__(self, service, context, writer, network, peer):
        self.service, self.context, self.writer = service, context, writer
        self.network, self.peer = network, peer
        self.closing = None
        self.timer = asyncio.create_task(self.monitor())

    async def monitor(self):
        while not self.service.locked():
            try:
                await asyncio.to_thread(self.service.store.known_peer, self.network, self.peer)
            except (trust.PeerError, OSError):
                break
            await asyncio.sleep(0.3)
        self.close()

    def __getattr__(self, name):
        return getattr(self.writer, name)

    def close(self):
        if self.closing is None:
            self.timer.cancel()
            self.writer.close()
            self.closing = asyncio.create_task(self.context.__aexit__(None, None, None))
            self.closing.add_done_callback(self.done)

    def done(self, task):
        self.service.outbound.discard(self)
        if not task.cancelled():
            task.exception()

    async def wait_closed(self):
        self.close()
        await self.closing
