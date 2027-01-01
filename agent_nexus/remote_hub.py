"""The device's remote entry point behind its P2P tunnel (``remote-hub/1``).

``muxi-p2p-agent`` (the tunnel agent) carries every stream another device opens to this
loopback server. A stream starts with one line::

    ANX-REMOTE/1 {"service": "terminal", "ticket": "...", ...}\\n

The ticket comes from the gateway (``hub_call remote_ticket`` on the caller's side, reverse
RPC ``remote_ticket`` here): single use, valid for a minute, bound to one service. Without it
nothing on this machine -- not even another local program -- gets a shell through the port.

After the line both sides speak frames: ``type (1 byte) | length (4 bytes, big endian) | payload``.
Types: 0 data, 1 resize ``{"cols","rows"}``, 2 ready ``{...}``, 3 exit ``{"code"}``, 4 error ``{"error"}``.

``files`` (``file_share.py``): the hello carries ``op``.
``list`` ``{"path"}`` -> ready ``{listing}``.
``get`` ``{"path", "offset"}`` -> ready ``{"name", "size"}``, data frames, exit ``{"code": 0}``.
``put`` ``{"dir", "name", "size"}`` -> ready ``{"id", ...}``; the caller sends data frames and then
exit; the reply is exit ``{"code": 0, "path", "size"}`` (or error).

``files/2`` adds two frame types, 5 begin ``{...}`` and 6 result ``{...}``, which only a caller that
saw ``files/2`` on this device sends (an older hub never meets them), and these ops:

``walk`` / ``stat`` / ``mkdirs`` / ``hash``: the hello carries only ``op``; the caller sends one begin
frame with the parameters (``FileShare.walk`` / ``stat_many`` / ``mkdirs`` / ``hash``: they may be
longer than a hello line) and gets ready ``{result}`` or error.

``putx``: many files on one stream (one ticket). Ready ``{"putx": 1}``, then per file the caller sends
begin ``{"seq", "base", "rel", "size", "mtime_ns", "on_exists", "resume_key", "offset"}``, data frames
and exit ``{"seq", "sha256"}``; this side answers each file with exactly one result ``{"seq", "path",
"size", "sha256"}`` or ``{"seq", "error", "code"}`` (which may come early: the caller then stops
sending that file's data and still sends its exit). When the part on disk holds a different number
of bytes than ``offset`` the result is ``{"code": "offset", "have"}``. While a resumed file is
re-hashed, ready ``{"seq", "hashing": bytes}`` comes every few seconds (a keepalive). The caller
may send ready ``{"keepalive": true}`` between files (while it hashes a resumed prefix before the
next begin); it only resets the idle timer. The caller ends the stream with exit ``{"end": true}``;
a part left by a broken stream stays for a resume. ``mode`` in a begin is the source's permission
bits (optional).

``getx``: many files read on one stream. Ready ``{"getx": 1}``; per file the caller sends begin
``{"seq", "base", "rel" | "path", "offset"}`` and gets ready ``{"seq", "name", "size", "mtime_ns"}``
(then keepalive readies ``{"seq", "hashing"}`` while a prefix is hashed), data frames from
``offset``, and exit ``{"seq", "sha256" (of the whole file), "size", "mtime_ns"}``; or result
``{"seq", "error"}``. Exit ``{"end": true}`` ends the stream.

``clip-read``, ``clip-lend`` (``clip/1``): what is on a clipboard, one way and the other (``clip_share.py``).

Through a relay (docs/relay-mesh.md) the caller first opens the relay's ``relay`` service::

    ANX-REMOTE/1 {"service": "relay", "ticket": "<relay's ticket>", "target": "<device>", "via": "<relay>"?}

and the relay splices the stream onto the target's hub (or the next relay) byte for byte. The
session inside is end-to-end encrypted (``e2e.py``) and starts with::

    ANX-REMOTE/2 {"service": "...", "tid": "<sha256(ticket)[:32]>", ...}

so the relay never sees the ticket or the content.

``resume/1`` (``resume.py``): a caller that saw ``resume/1`` on the target opens every stream with the
end-to-end hello, direct ones too (``Path.resume``), and asks for a resumable desktop session with
``"resume": 1`` in it. The hub then answers first with READY ``{"resume": 1, "sid"}`` and runs the
session over a ``ResumableStream``; ``{"service": "resume", "sid", "rx", "proof"}`` with a fresh ticket
moves a live session onto the new stream (:meth:`RemoteHub.resume`).
"""
from __future__ import annotations

import asyncio
import os
import base64
import contextlib
import json
import os
import logging
import secrets
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import e2e
from . import resume as resume_mod

log = logging.getLogger(__name__)
FEATURE = "remote-hub/1"
MAGIC = b"ANX-REMOTE/1 "
MAGIC2 = b"ANX-REMOTE/2 "
#: round-trip probe through a tunnel (relay mesh); answered without a ticket, says nothing.
#: Padded on purpose: the tunnel agent holds a new stream until its first 12+ bytes arrived
#: (it sniffs for a bandwidth-test request), and a bare 9-byte line would just sit there.
PING = b"ANX-PING/1 " + b"-" * 32 + b"\n"
PONG = b"ANX-PONG\n"
TICKET_TTL_S = 60.0
MAX_LINE = 4096
MAX_FRAME = 1024 * 1024
DATA, RESIZE, READY, EXIT, ERROR = 0, 1, 2, 3, 4
#: in a resumable terminal whose tunnel dropped: the keystrokes / output its datagrams had not delivered
#: (term_fast.hand_over), or empty from the caller: the datagrams have a tunnel again
FAST = 5
#: files/2 only (see above)
BEGIN, RESULT = 5, 6
#: how long a files/2 stream may sit idle between frames
FILES_IDLE_S = 300.0
#: why a resume is refused by a process that never had the session (the one before it died)
NO_SESSION = "no such session"
#: keepalive interval while a resumed file is hashed
HASH_KEEPALIVE_S = 5.0
from .features import PASSIVE_SERVICE

SERVICES = ("terminal", "desktop", "files", "relay", "ports", "system", PASSIVE_SERVICE)
#: the services by which a person controls this device
CONTROL = ("desktop", PASSIVE_SERVICE, "terminal", "system")
#: streams one relay forwards at the same time
RELAY_MAX_STREAMS = 32
#: (target, via, caller) -> reader/writer onto the target's hub (or the next relay)
RelayConnect = Callable[[str, str, str], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


def frame(kind: int, payload: bytes | dict) -> bytes:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if isinstance(payload, dict) else payload
    return struct.pack(">BI", kind, len(body)) + body


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await reader.readexactly(5)
    kind, size = struct.unpack(">BI", head)
    if size > MAX_FRAME:
        raise ValueError("frame too large")
    return kind, await reader.readexactly(size)


def hello(service: str, ticket: str, **extra: Any) -> bytes:
    return MAGIC + json.dumps({"service": service, "ticket": ticket, **extra}).encode("utf-8") + b"\n"


def hello2(service: str, ticket: str, **extra: Any) -> bytes:
    """The end-to-end hello: the ticket stays secret, only its digest is sent."""
    return MAGIC2 + json.dumps({"service": service, "tid": e2e.ticket_id(ticket), **extra}).encode("utf-8") + b"\n"


class RouteError(ConnectionError):
    """The relay could not reach the target (the target itself was not asked yet)."""


def set_tcp_nodelay(writer: Any) -> None:
    """Disable Nagle's algorithm on loopback/tunnel TCP sockets to prevent 40-200ms stalls."""
    try:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except (AttributeError, OSError):
        pass


@dataclass
class Path:
    """How to reach a device's hub: straight through a tunnel, or through a relay.

    ``port`` is the local end of a P2P tunnel -- to the target itself, or to the first relay
    when ``relay_ticket`` is set (then ``target``/``via`` tell the relay where to go on).
    """
    port: int
    relay_ticket: str = ""
    target: str = ""
    via: str = ""
    label: str = ""
    #: the target's hub has ``resume/1``: the end-to-end hello on a direct tunnel too, and desktop
    #: sessions that can move to another path (remote.DesktopSession)
    resume: bool = False
    #: the first relay's device id (a relayed path; web.relay_path), for skipping it after it failed
    relay_id: str = ""

    @property
    def relayed(self) -> bool:
        return bool(self.relay_ticket)

    @property
    def secure(self) -> bool:
        """Whether streams on this path are end-to-end encrypted (always through a relay)."""
        return self.relayed or self.resume

    async def open(self, service: str, ticket: str, **extra: Any):
        """A reader/writer pair with the hello for ``service`` already sent."""
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.port), 10)
        set_tcp_nodelay(writer)
        if not self.secure:
            writer.write(hello(service, ticket, **extra))
            await writer.drain()
            return reader, writer
        try:
            if self.relayed:
                writer.write(hello("relay", self.relay_ticket, target=self.target, via=self.via))
                await writer.drain()
                kind, payload = await asyncio.wait_for(read_frame(reader), 45)
                if kind != READY:
                    message = json.loads(payload).get("error", "relay refused") if kind == ERROR else "relay: bad answer"
                    raise RouteError(message)
        except BaseException:
            writer.close()
            raise
        secure_reader, secure_writer = e2e.wrap(reader, writer, ticket, e2e.CALLER)
        preface = hello2(service, ticket, **extra)
        writer.write(preface)  # plain line, then everything is sealed
        if (not self.relayed and service in ("desktop", "resume")
                and os.environ.get("ANX_DESKTOP_WIRE_TIMING") == "1"):
            secure_writer.enable_wire_cursor(len(preface))
        if (not self.relayed and service in ("desktop", "resume")
                and os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING") == "1"):
            # Reverse stream has no plaintext prefix: target's first READY is sealed.
            source_port = None
            sock = writer.get_extra_info("sockname")
            if sock and sock[0] in ("127.0.0.1", "::1") and type(sock[1]) is int and 1 <= sock[1] <= 65535:
                source_port = sock[1]
            secure_reader.enable_rx_wire_timing(0, source_port)
        await writer.drain()
        return secure_reader, secure_writer


def as_path(route: "int | Path") -> Path:
    """Callers may still pass a bare tunnel port."""
    return route if isinstance(route, Path) else Path(int(route))


def settle(fast, writer) -> None:
    """The tunnel of a terminal's datagram link dropped: what it had not delivered goes into the stream, in its place."""
    if fast is not None and not fast.paused:
        rest = fast.pause()
        if rest:
            writer.write(frame(FAST, rest))


async def splice(a_reader, a_writer, b_reader, b_writer, chunk: int = 256 * 1024) -> int:
    """Copy both ways until either side ends; returns the bytes moved."""
    moved = 0

    async def pump(reader, writer):
        nonlocal moved
        try:
            while True:
                data = await reader.read(chunk)
                if not data:
                    break
                moved += len(data)
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    tasks = [asyncio.create_task(pump(a_reader, b_writer)), asyncio.create_task(pump(b_reader, a_writer))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return moved


@dataclass
class LiveSession:
    """A resumable session the hub serves: its stream, the ticket its current keys come from (the
    resume proof's key), the caller it belongs to and its service."""
    stream: Any
    ticket: str
    caller: str
    service: str


class RemoteHub:
    def __init__(self, terminals, *, desktop=None, files=None, relay: RelayConnect | None = None, ports=None,
                 system=None, clips=None):
        self.terminals = terminals
        #: the clipboard shared with other computers (clip_share.ClipShare): two more ops of ``files``
        self.clips = clips
        #: the server desktop (sysdesk.ServerDesktop), on Linux
        self.system = system
        self.desktop = desktop
        self.files = files
        self.ports = ports
        #: set on a relay device: connects onward for the ``relay`` service
        self.relay = relay
        #: set on a relay device: keep a standing tunnel to a member that chose us (``warm``)
        self.relay_warm: Callable[[str], Awaitable[None]] | None = None
        self.relaying = 0
        #: connected sessions per service (terminal / desktop / files): the auto update waits for them
        self.active: dict[str, int] = {}
        #: who controls this device now (:data:`CONTROL`): id -> {"id", "service", "caller", "since"}; the active
        #: connections show it. ``on_visits`` is called when somebody came or left.
        self.visits: dict[str, dict] = {}
        #: visit id -> the task that serves it
        self.visiting: dict[str, asyncio.Task] = {}
        self.on_visits: Callable[[], None] | None = None
        #: streams relayed at once (the gateway may set another limit: relay_role)
        self.relay_max_streams = RELAY_MAX_STREAMS
        self.tickets: dict[str, tuple[float, str, str]] = {}  # ticket -> (expires, service, caller)
        #: caller -> its name, for the person at this computer (controlled.py)
        self.names: dict[str, str] = {}
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        #: resumable sessions (resume/1): sid -> the live session
        self.sessions: dict[str, LiveSession] = {}
        self.detach_wait = resume_mod.DETACH_WAIT_S
        self.terminal_hold = resume_mod.TERMINAL_HOLD_S
        #: the UDP media lane for desktop streams (lane.py): ``remote.udp_lane`` here (off / lan / on) and the
        #: gateway's reflectors (the p2p configuration), passed to the desktop service per stream
        self.lane_mode = "off"
        self.lane_reflectors: list[str] = []

    # -- tickets (reverse RPC from the gateway)
    async def issue(self, params: dict) -> dict:
        service = str(params.get("service") or "")
        if service not in SERVICES or (service in ("desktop", PASSIVE_SERVICE) and self.desktop is None) \
                or (service == "files" and self.files is None) or (service == "relay" and self.relay is None) \
                or (service == "system" and self.system is None):
            return {"error": f"this device does not offer {service or 'that service'}"}
        if service == "ports" and (self.ports is None or not self.ports.permits_peer(str(params.get("from") or ""))):
            return {"error": "port mapping permission is not active"}
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        caller = str(params.get("from") or "")
        if service == "ports" and sum(v[1] == service and v[2] == caller for v in self.tickets.values()) >= 12:
            return {"error": "too many unclaimed port mapping tickets"}
        self.names[caller] = str(params.get("from_name") or caller)
        ticket = secrets.token_urlsafe(24)
        self.tickets[ticket] = (now + TICKET_TTL_S, service, caller)
        return {"ticket": ticket, "expires_in": TICKET_TTL_S, "service": service}

    def _redeem(self, ticket: str, service: str) -> str | None:
        entry = self.tickets.pop(ticket, None)
        if entry is None or entry[0] < time.monotonic() or entry[1] != service:
            return None
        return entry[2]

    def _find(self, tid: str) -> str | None:
        """The ticket whose digest an end-to-end hello names."""
        for ticket in self.tickets:
            if secrets.compare_digest(e2e.ticket_id(ticket), tid):
                return ticket
        return None

    # -- the loopback server
    async def start(self) -> int:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            for live in list(self.sessions.values()):
                if live.stream.state == resume_mod.DETACHED:
                    live.stream.abort()  # nobody can come back to it, and its connection would be waited for
            with contextlib.suppress(Exception):
                await self.server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        set_tcp_nodelay(writer)
        try:
            line = await asyncio.wait_for(reader.readline(), 15)
            pings = 0
            while line.startswith(b"ANX-PING") and pings < 16:
                pings += 1
                writer.write(PONG)
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), 15)
            if pings:
                return
            if len(line) > MAX_LINE or not (line.startswith(MAGIC) or line.startswith(MAGIC2)):
                return
            secure = line.startswith(MAGIC2)
            request = json.loads(line[len(MAGIC2 if secure else MAGIC):])
            if not isinstance(request, dict):
                return
            service = str(request.get("service") or "")
            if service == "resume" and secure:
                await self._resume(request, reader, writer, prefix_len=len(line))
                return
            ticket = self._find(str(request.get("tid") or "")) if secure else str(request.get("ticket") or "")
            caller = self._redeem(ticket or "", service)
            if caller is None:
                writer.write(frame(ERROR, {"error": "ticket invalid or expired"}))
                await writer.drain()
                return
            if service in ("ports", PASSIVE_SERVICE) and not secure:
                return
            if service == PASSIVE_SERVICE and request.get("passive_desktop") is not True:
                return
            if service == "desktop" and "passive_desktop" in request:
                return
            if secure:
                wire_enabled = service == "desktop" and os.environ.get("ANX_DESKTOP_WIRE_TIMING") == "1"
                frame_enabled = service == "desktop" and os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING") == "1"
                if wire_enabled or frame_enabled:
                    from .host_wire_timing import loopback_source_port
                    source_port = loopback_source_port(writer)
                reader, writer = e2e.wrap(reader, writer, ticket, e2e.TARGET)
                if wire_enabled:
                    reader.enable_rx_wire_timing(len(line), source_port)
                if frame_enabled:
                    writer.enable_wire_cursor(0)
                    writer.wire_loopback_source_port=source_port
            log.info("remote %s session from %s%s", service, caller or "?", " (end-to-end)" if secure else "")
            if service == "relay" and self.relay is not None and not secure:
                await self._relay(request, caller, reader, writer)
                return
            if service == "desktop":
                request = self._lane_request(request, ticket, secure)
            elif service == "terminal" and secure and ticket:
                request = {**request, "_fast_ticket": ticket}
            live = None
            if secure and request.get("resume") == 1 and (service == "terminal" or service == "desktop" and self.desktop is not None):
                # resume/1: the session can move to another stream later (resume.py)
                sid = resume_mod.new_sid()
                writer.write(frame(READY, {"resume": 1, "sid": sid}))
                await writer.drain()
                stream = resume_mod.ResumableStream(reader, writer, sid, e2e.TARGET,
                                                    detach_wait=self.terminal_hold if service == "terminal" else self.detach_wait)
                live = self.sessions[sid] = LiveSession(stream, ticket, caller, service)
                reader, writer = stream.reader, stream.writer
            # a clipboard's stream stays open unused: it is no transfer the update has to wait for (ClipShare.busy is)
            counted = "clipboard" if service == "files" and str(request.get("op")).startswith("clip-") else service
            from .file_transfer import bulk_pacer
            qos = bulk_pacer.desktop_hold() if service in ("desktop", PASSIVE_SERVICE) else contextlib.nullcontext()
            with self._counted(counted, caller) as visit, qos:
                if service in ("desktop", PASSIVE_SERVICE):  # for the notice on this screen (controlled.py)
                    request = {**request, "_viewer": {"id": caller, "name": self.names.get(caller, caller), "visit": visit}}
                try:
                    if service == "terminal":
                        await self._terminal(request, reader, writer, live.stream if live is not None else None)
                    elif service in ("desktop", PASSIVE_SERVICE) and self.desktop is not None:
                        await self.desktop.serve(request, reader, writer)
                    elif service == "files" and self.files is not None:
                        await self._files(request, caller, reader, writer)
                    elif service == "system" and self.system is not None:
                        from .sysdesk import link
                        await link.serve(self.system, caller, reader, writer)
                    elif service == "ports" and self.ports is not None:
                        await self.ports.serve(caller, reader, writer)
                finally:
                    if live is not None:
                        self.sessions.pop(live.stream.sid, None)
                        live.stream.close()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError):
            pass
        except Exception:
            log.exception("remote session failed")
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    @contextlib.contextmanager
    def _counted(self, service: str, caller: str):
        """One session of ``service`` in :attr:`active`, and in :attr:`visits` when it controls this device."""
        ident = secrets.token_hex(6)
        self.active[service] = self.active.get(service, 0) + 1
        if service in CONTROL:
            self.visits[ident] = {"id": ident, "service": service, "caller": caller, "name": self.names.get(caller, caller),
                                  "since": time.time()}
            self.visiting[ident] = asyncio.current_task()
            self._visited()
        try:
            yield ident
        finally:
            self.active[service] = max(0, self.active.get(service, 0) - 1)
            self.visiting.pop(ident, None)
            if self.visits.pop(ident, None):
                self._visited()

    def end(self, ident: str) -> bool:
        """Somebody at this device, or its owner, ended this visit (:attr:`visits`). A desktop's viewer hears why it ends."""
        if ident not in self.visiting:
            return False
        if self.visits[ident]["service"] in ("desktop", PASSIVE_SERVICE) and self.desktop is not None:
            self.desktop.end(ident)
        else:
            self.visiting[ident].cancel()
        return True

    def _visited(self) -> None:
        if self.on_visits is not None:
            self.on_visits()

    def _lane_request(self, request: dict, ticket: str, secure: bool) -> dict:
        """The desktop request as the desktop service sees it: ``_lane`` (the lane's key salt -- the digest of
        this stream's ticket --, the mode, the reflectors) only on an end-to-end stream with the lane on
        here; never what the caller put there."""
        request = {key: value for key, value in request.items() if key != "_lane"}
        if secure and self.lane_mode in ("lan", "on"):
            from . import lane_wire
            request["_lane"] = {"digest": lane_wire.ticket_digest(ticket).hex(), "mode": self.lane_mode,
                                "reflectors": [r for r in self.lane_reflectors if isinstance(r, str)][:4]}
        return request

    def resume(self, sid, proof, rx, caller: str | None = None) -> tuple[LiveSession | None, str]:
        """Whether the live session ``sid`` may move to a new stream: (session, "") or (None, why).
        ``proof``: resume.proof under the session's current ticket for ``rx``, the bytes the caller has
        received; ``caller``: who redeemed the new ticket (must be the session's own caller)."""
        live = self.sessions.get(sid) if resume_mod.valid_sid(sid) else None
        if live is None:
            return None, NO_SESSION
        if caller is not None and caller != live.caller:
            return None, "not your session"
        if not isinstance(rx, int) or isinstance(rx, bool) or not resume_mod.check_proof(live.ticket, sid, rx, proof):
            return None, "bad proof"
        if not live.stream.can_resume(rx):
            return None, "cannot resume from there"
        return live, ""

    async def _resume(self, request: dict, reader, writer, *, prefix_len=0) -> None:
        """``{"service": "resume", "tid", "sid", "rx", "proof"}``: move a live session onto this stream."""
        sid = request.get("sid")
        live = self.sessions.get(sid) if resume_mod.valid_sid(sid) else None
        ticket = self._find(str(request.get("tid") or ""))
        # a session this process does not have (it was started anew): the ticket is still good, and the answer says so
        service = live.service if live is not None else self.tickets.get(ticket or "", (0.0, "desktop", ""))[1]
        caller = self._redeem(ticket or "", service)
        if caller is None:
            writer.write(frame(ERROR, {"error": "ticket invalid or expired"}))
            await writer.drain()
            return
        secure_reader, secure_writer = e2e.wrap(reader, writer, ticket, e2e.TARGET)
        if prefix_len and os.environ.get("ANX_DESKTOP_WIRE_TIMING") == "1":
            from .host_wire_timing import loopback_source_port
            secure_reader.enable_rx_wire_timing(prefix_len, loopback_source_port(writer))
        if prefix_len and os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING") == "1":
            from .host_wire_timing import loopback_source_port
            secure_writer.enable_wire_cursor(0)
            secure_writer.wire_loopback_source_port=loopback_source_port(writer)
        try:
            live, why = self.resume(sid, request.get("proof"), request.get("rx"), caller)
            if live is None:
                log.info("remote session resume refused (%s) for %s", why, caller or "?")
                secure_writer.write(frame(ERROR, {"error": f"resume refused: {why}"}))
                await secure_writer.drain()
                return
            stream = live.stream
            # all at once (no await between): our rx, then the replay from the caller's rx
            secure_writer.write(frame(READY, {"rx": stream.rx}))
            stream.swap(secure_reader, secure_writer, request["rx"])
            live.ticket = ticket
            log.info("remote %s session %s from %s moved to a new stream", live.service, sid[:8], caller or "?")
            await stream.transport_done(secure_reader)
        finally:
            secure_reader.cancel()

    async def _relay(self, request: dict, caller: str, reader, writer) -> None:
        target = str(request.get("target") or "")
        via = str(request.get("via") or "")
        if not target:
            writer.write(frame(ERROR, {"error": "relay: no target"}))
            await writer.drain()
            return
        if request.get("warm"):
            # a member made us one of its home relays: keep a tunnel back to it standing
            if self.relay_warm is not None:
                try:
                    await asyncio.wait_for(self.relay_warm(target), 40)
                except Exception as exc:
                    writer.write(frame(ERROR, {"error": f"relay: cannot reach {target}: {str(exc)[:120]}"}))
                    await writer.drain()
                    return
            writer.write(frame(READY, {"warm": target}))
            await writer.drain()
            return
        if self.relaying >= self.relay_max_streams:
            writer.write(frame(ERROR, {"error": "relay: busy"}))
            await writer.drain()
            return
        self.relaying += 1
        try:
            try:
                onward_reader, onward_writer = await asyncio.wait_for(self.relay(target, via, caller), 40)
            except Exception as exc:
                writer.write(frame(ERROR, {"error": f"relay: cannot reach {via or target}: {str(exc)[:120]}"}))
                await writer.drain()
                return
            writer.write(frame(READY, {"relay": target}))
            await writer.drain()
            moved = await splice(reader, writer, onward_reader, onward_writer)
            log.info("relayed %s -> %s%s: %d bytes", caller or "?", target, f" via {via}" if via else "", moved)
        finally:
            self.relaying -= 1

    async def _terminal(self, request: dict, reader, writer, stream=None) -> None:
        opened = await self.terminals.open({"shell": request.get("shell") or "", "cols": request.get("cols"),
                                            "rows": request.get("rows")})
        if "sid" not in opened:
            writer.write(frame(ERROR, {"error": opened.get("error", "could not open a terminal")}))
            await writer.drain()
            return
        sid = opened["sid"]
        fast = None
        fast_sid_raw = request.get("fast_sid")
        fast_ticket = request.get("_fast_ticket")
        if isinstance(fast_sid_raw, str) and len(fast_sid_raw) == 16 and isinstance(fast_ticket, str) and fast_ticket:
            try:
                from . import lane as lane_mod
                from . import lane_wire as lw
                from . import term_fast as tf
                fast_sid = int(fast_sid_raw, 16)
                endpoint = await lane_mod.LaneEndpoint.get()
                fast = tf.TermFastLink(endpoint, fast_sid, lw.HOST, fast_ticket, None)
                fast.start()
            except Exception:
                fast = None
        if stream is not None:  # the caller's datagrams went with its tunnel, whether that was noticed here or not
            stream.on_detach = lambda _stream: settle(fast, writer)
            stream.reader.resume_hooks.append(lambda: settle(fast, writer))
        ready_body = {"shell": opened.get("shell"), "cwd": opened.get("cwd")}
        if fast is not None:
            ready_body["fast"] = 1
        writer.write(frame(READY, ready_body))
        await writer.drain()

        async def output():
            read_raw = getattr(self.terminals, "read_raw", None)
            while True:
                if read_raw is not None:
                    data, exited, code = await read_raw(sid, 20.0)
                    if data:
                        if fast is not None and fast.takes(data):
                            fast.send(data)
                        else:
                            writer.write(frame(DATA, data))
                            await writer.drain()
                    if exited:
                        writer.write(frame(EXIT, {"code": code}))
                        await writer.drain()
                        return
                else:
                    result = await self.terminals.read({"sid": sid, "wait": 20})
                    data = base64.b64decode(result.get("data") or "")
                    if data:
                        if fast is not None and fast.takes(data):
                            fast.send(data)
                        else:
                            writer.write(frame(DATA, data))
                            await writer.drain()
                    if result.get("exited"):
                        writer.write(frame(EXIT, {"code": result.get("code")}))
                        await writer.drain()
                        return

        write_raw = getattr(self.terminals, "write_raw", None)

        async def enter(payload: bytes) -> None:
            if write_raw is not None:
                await write_raw(sid, payload)
            else:
                await self.terminals.write({"sid": sid, "data": base64.b64encode(payload).decode("ascii")})

        async def fast_input():
            while True:
                await enter(await fast.rx_queue.get())

        async def input_():
            while True:
                kind, payload = await read_frame(reader)
                if kind == DATA:
                    await enter(payload)
                elif kind == FAST and fast is not None:
                    if not payload:
                        fast.go_on()
                    for chunk in fast.take(payload):
                        await enter(chunk)
                elif kind == RESIZE:
                    size = json.loads(payload)
                    await self.terminals.resize({"sid": sid, "cols": size.get("cols"), "rows": size.get("rows")})

        tasks = [asyncio.create_task(output()), asyncio.create_task(input_())]
        if fast is not None:
            tasks.append(asyncio.create_task(fast_input()))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:  # shown out (end), or this device's core stops
            writer.write(frame(ERROR, {"error": "对方断开了这次连接"}))
            raise
        finally:
            if fast is not None:
                fast.close()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task
            with contextlib.suppress(Exception):
                await self.terminals.close({"sid": sid})

    async def _files(self, request: dict, caller: str, reader, writer) -> None:
        from .file_share import STREAM_CHUNK, FileShareError

        files = self.files
        op = str(request.get("op") or "")

        async def fail(message: str) -> None:
            writer.write(frame(ERROR, {"error": message}))
            await writer.drain()

        try:
            if op == "list":
                writer.write(frame(READY, await asyncio.to_thread(files.list, request)))
                await writer.drain()
            elif op == "get":
                path, size = await asyncio.to_thread(files.stat_file, request)
                offset = max(0, int(request.get("offset") or 0))
                writer.write(frame(READY, {"name": path.name, "size": size, "offset": offset}))
                await writer.drain()
                handle = await asyncio.to_thread(open, path, "rb")
                try:
                    from .file_transfer import bulk_pacer
                    await asyncio.to_thread(handle.seek, offset)
                    while True:
                        step = bulk_pacer.chunk_size(STREAM_CHUNK)
                        data = await asyncio.to_thread(handle.read, step)
                        if not data:
                            break
                        await bulk_pacer.pace(len(data))
                        writer.write(frame(DATA, data))
                        await writer.drain()
                finally:
                    handle.close()
                writer.write(frame(EXIT, {"code": 0}))
                await writer.drain()
            elif op == "put":
                started = await asyncio.to_thread(files.begin, request)
                writer.write(frame(READY, started))
                await writer.drain()
                upload = {"id": started["id"]}
                done = False
                try:
                    while True:
                        kind, payload = await read_frame(reader)
                        if kind == DATA:
                            await asyncio.to_thread(files.write_bytes, upload, payload)
                        elif kind == EXIT:
                            result = await asyncio.to_thread(files.finish, upload)
                            done = True
                            writer.write(frame(EXIT, {"code": 0, **result}))
                            await writer.drain()
                            return
                finally:
                    if not done:
                        files.abort(upload)
            elif op in ("walk", "stat", "mkdirs", "hash"):
                kind, payload = await asyncio.wait_for(read_frame(reader), 60)
                if kind != BEGIN:
                    await fail("expected the parameters")
                    return
                params = json.loads(payload)
                method = {"walk": files.walk, "stat": files.stat_many, "mkdirs": files.mkdirs, "hash": files.hash}[op]
                writer.write(frame(READY, await asyncio.to_thread(method, params if isinstance(params, dict) else {})))
                await writer.drain()
            elif op == "putx":
                await self._putx(files, reader, writer)
            elif op == "getx":
                await self._getx(files, reader, writer)
            elif op == "clip-read" and self.clips is not None:
                await self.clips.read_for(reader, writer)
            elif op == "clip-lend" and self.clips is not None:
                await self.clips.lent(str(request.get("id")), caller, reader, writer)
            else:
                await fail(f"unknown files op {op!r}")
        except FileShareError as exc:
            writer.write(frame(ERROR, exc.body()))
            await writer.drain()
        except OSError as exc:
            await fail(f"{type(exc).__name__}: {exc}")

    @staticmethod
    async def _putx(files, reader, writer) -> None:
        """Many uploads on one stream (files/2, see the module docstring)."""
        from .file_share import FileShareError

        async def result(body: dict) -> None:
            writer.write(frame(RESULT, body))
            await writer.drain()

        writer.write(frame(READY, {"putx": 1}))
        await writer.drain()
        current: dict | None = None  # {"seq", "id"} while writing; {"seq"} while draining after an error
        try:
            while True:
                kind, payload = await asyncio.wait_for(read_frame(reader), FILES_IDLE_S)
                if kind == BEGIN:
                    meta = json.loads(payload)
                    seq = meta.get("seq")
                    if current is not None and current.get("id"):
                        files.abort({"id": current["id"]})
                    current = {"seq": seq}
                    offset = max(0, int(meta.get("offset") or 0))
                    params = {key: meta.get(key) for key in ("base", "rel", "dir", "name", "size", "mtime_ns",
                                                              "on_exists", "resume_key", "mode")}
                    params["resume"] = offset > 0
                    try:
                        started = await asyncio.to_thread(files.begin, params)
                    except FileShareError as exc:
                        await result({"seq": seq, **exc.body()})
                        continue
                    except OSError as exc:
                        await result({"seq": seq, "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    if started.get("skipped"):
                        await result({"seq": seq, **started})
                    elif int(started.get("have") or 0) != offset:
                        files.abort({"id": started["id"]})  # a keyed part stays
                        await result({"seq": seq, "error": f"续传位置不一致：已有 {started.get('have')}，请求 {offset}",
                                      "code": "offset", "have": int(started.get("have") or 0)})
                    else:
                        current["id"] = started["id"]
                elif kind == DATA:
                    if current is None:
                        raise ValueError("data before begin")
                    if current.get("id"):
                        try:
                            await asyncio.to_thread(files.write_bytes, {"id": current["id"]}, payload)
                        except FileShareError as exc:
                            current.pop("id", None)
                            await result({"seq": current["seq"], **exc.body()})
                elif kind == EXIT:
                    info = json.loads(payload)
                    if info.get("end"):
                        writer.write(frame(EXIT, {"code": 0}))
                        await writer.drain()
                        return
                    if current is None:
                        continue
                    if info.get("abort"):  # the caller gave up on this file (a cancelled job: discard)
                        if current.get("id"):
                            files.abort({"id": current["id"], "discard": bool(info.get("discard"))})
                        current = None
                        continue
                    upload_id, seq = current.get("id"), current["seq"]
                    current = None
                    if not upload_id:
                        continue  # its result was sent already
                    try:
                        while True:
                            done = await asyncio.to_thread(files.finish, {"id": upload_id, "sha256": info.get("sha256"),
                                                                          "wait_s": HASH_KEEPALIVE_S})
                            if done.get("state") != "hashing":
                                break
                            writer.write(frame(READY, {"seq": seq, "hashing": done.get("hashed", 0)}))
                            await writer.drain()
                        await result({"seq": seq, **done})
                    except FileShareError as exc:
                        await result({"seq": seq, **exc.body()})
        finally:
            if current is not None and current.get("id"):
                files.abort({"id": current["id"]})  # keeps a keyed part for the next job

    @staticmethod
    async def _getx(files, reader, writer) -> None:
        """Many downloads on one stream (files/2, see the module docstring)."""
        import hashlib
        import os as _os

        from .file_share import STREAM_CHUNK, FileShareError, open_read

        writer.write(frame(READY, {"getx": 1}))
        await writer.drain()
        while True:
            kind, payload = await asyncio.wait_for(read_frame(reader), FILES_IDLE_S)
            if kind == EXIT and json.loads(payload).get("end"):
                writer.write(frame(EXIT, {"code": 0}))
                await writer.drain()
                return
            if kind != BEGIN:
                continue
            meta = json.loads(payload)
            seq = meta.get("seq")
            try:
                path, size = await asyncio.to_thread(files.stat_file, meta)
                info = await asyncio.to_thread(_os.stat, path)
                offset = max(0, int(meta.get("offset") or 0))
                if offset > size:
                    raise FileShareError(f"续传位置超过文件大小：{offset} > {size}", "offset", have=size)
                writer.write(frame(READY, {"seq": seq, "name": path.name, "size": size, "mtime_ns": info.st_mtime_ns,
                                           "offset": offset}))
                await writer.drain()
                hasher = hashlib.sha256()
                handle = await asyncio.to_thread(open_read, path, files.nofollow(meta))
                try:
                    if offset:
                        progress = {"read": 0}

                        def prefix() -> None:
                            while progress["read"] < offset:
                                block = handle.read(min(1024 * 1024, offset - progress["read"]))
                                if not block:
                                    break
                                hasher.update(block)
                                progress["read"] += len(block)

                        task = asyncio.ensure_future(asyncio.to_thread(prefix))
                        while True:
                            done, _ = await asyncio.wait({task}, timeout=HASH_KEEPALIVE_S)
                            if done:
                                task.result()
                                break
                            writer.write(frame(READY, {"seq": seq, "hashing": progress["read"]}))
                            await writer.drain()
                    await asyncio.to_thread(handle.seek, offset)
                    from .file_transfer import bulk_pacer

                    def chunk() -> bytes:
                        data = handle.read(bulk_pacer.chunk_size(STREAM_CHUNK))
                        hasher.update(data)
                        return data

                    sent = offset
                    while True:
                        data = await asyncio.to_thread(chunk)
                        if not data:
                            break
                        sent += len(data)
                        await bulk_pacer.pace(len(data))
                        writer.write(frame(DATA, data))
                        await writer.drain()
                finally:
                    handle.close()
                after = await asyncio.to_thread(_os.stat, path)
                writer.write(frame(EXIT, {"seq": seq, "sha256": hasher.hexdigest(), "size": sent,
                                          "mtime_ns": after.st_mtime_ns}))
                await writer.drain()
            except FileShareError as exc:
                writer.write(frame(RESULT, {"seq": seq, **exc.body()}))
                await writer.drain()
            except PermissionError as exc:
                writer.write(frame(RESULT, {"seq": seq, "error": f"没有权限读取：{exc.filename or exc}",
                                            "code": "permission"}))
                await writer.drain()

    def handlers(self) -> dict:
        return {"remote_ticket": self.issue}
