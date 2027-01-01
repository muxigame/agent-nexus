"""This client operating on other devices of its gateway (private-network model, ``remote/1``).

The local console's 设备 page and ``anx term`` use this device's own gateway credential: every
joined device may list, revoke and delete the others and open their terminals, unless this
client is locked (:mod:`agent_nexus.lock`). The gateway checks the credential and the lock again.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from . import paths, sound
from .federation import RoutingError

log = logging.getLogger(__name__)


class RemoteError(RoutingError):
    def __init__(self, status: int, message: str, code: str = "remote_failed"):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def body(self) -> dict:
        return {"error": self.message, "code": self.code}


def credentials(root: Path) -> tuple[str, str, str]:
    """(gateway https origin + base path, this device's id, its token) of a joined root."""
    from .agent import connection_settings
    from .join import cloud_config, hub_url, joined

    if not joined(root):
        raise RemoteError(409, "这台设备还没有加入网关", "not_joined")
    try:
        agent_id, url, token = connection_settings(cloud_config(root), root)
    except Exception as exc:  # ConfigError and friends: name the problem, never the token
        raise RemoteError(409, f"读取本机的网关凭据失败：{exc}", "no_credential") from None
    return hub_url(url) or url, agent_id, token


def headers(agent_id: str, token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "X-ANX-Device": agent_id}


def _gateway_error(response) -> RemoteError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    message = body.get("error") if isinstance(body, dict) else None
    code = body.get("code", "gateway_error") if isinstance(body, dict) else "gateway_error"
    if response.status_code == 401:
        return RemoteError(502, "网关不接受这台设备的凭据（网关需要 0.4.0 以上，或这台设备已被吊销）", "unauthorized")
    return RemoteError(response.status_code if response.status_code in (404, 409, 423) else 502,
                       message or f"网关返回 HTTP {response.status_code}", code)


_GATEWAY_HTTP: tuple = (None, None)  # (event loop, httpx.AsyncClient)


def gateway_http():
    """One kept-alive client to the gateway per event loop: a new TLS handshake with a gateway
    abroad costs two round trips (~0.7 s from China to the US) on every request."""
    import httpx
    global _GATEWAY_HTTP
    loop = asyncio.get_running_loop()
    owner, client = _GATEWAY_HTTP
    if client is None or owner is not loop or client.is_closed:
        client = httpx.AsyncClient(timeout=60, trust_env=False)
        _GATEWAY_HTTP = (loop, client)
    return client


async def terminal_info(root: Path, device_id: str, *, refresh: bool = False) -> dict:
    import httpx

    origin, agent_id, token = credentials(root)
    url = f"{origin}/api/devices/{quote(device_id, safe='')}/terminal" + ("?refresh=1" if refresh else "")
    try:
        response = await gateway_http().get(url, headers=headers(agent_id, token))
    except httpx.HTTPError:
        raise RemoteError(502, "无法连接网关", "gateway_unreachable") from None
    if response.status_code != 200:
        raise _gateway_error(response)
    return response.json()


async def agents_call(root: Path, device_id: str, op: str, params: dict, *, chat=False) -> dict:
    """One ``agent_*`` op on another device through the gateway (docs/agent-chat.md §9), with this device's
    credential. The handler's own ``{"error", "code"}`` answers come back as they are."""
    import httpx

    from .agents.hub import call_timeout

    origin, agent_id, token = credentials(root)
    url = f"{origin}/api/devices/{quote(device_id, safe='')}/agents/{quote(op, safe='')}"
    try:
        auth = {**headers(agent_id, token), "X-ANX": "1"}
        if chat:
            auth["X-ANX-Chat"] = "1"
        response = await gateway_http().post(url, json=params, headers=auth,
                                             timeout=call_timeout(op, params) + 10)
    except httpx.TimeoutException:
        raise RemoteError(504, "设备没有及时回应，请稍后再试", "timeout") from None
    except httpx.HTTPError:
        raise RemoteError(502, "无法连接网关", "gateway_unreachable") from None
    if response.status_code == 404:
        try:
            missing = response.json().get("code") != "unknown_op"
        except (ValueError, AttributeError):
            missing = True
        if missing:  # a gateway without agents/1 has no such route
            raise RemoteError(409, "网关版本太旧，不支持 Agent 对话（升级网关后再试）", "gateway_too_old")
    if response.status_code != 200:
        raise _gateway_error(response)
    try:
        body = response.json()
    except ValueError:
        raise RemoteError(502, "网关的回答格式不对", "gateway_error") from None
    return body if isinstance(body, dict) else {"error": "网关的回答格式不对", "code": "gateway_error"}


def terminal_socket_url(origin: str, device_id: str, query: dict) -> str:
    scheme, _, rest = origin.partition("://")
    ws = "wss" if scheme == "https" else "ws"
    return f"{ws}://{rest}/api/devices/{quote(device_id, safe='')}/terminal/ws?{urlencode(query)}"


async def proxy_terminal(local, root: Path, device_id: str, query: dict, relay_note: str = "网关中转") -> None:
    """Pump a local console WebSocket (starlette) to the gateway's terminal socket and back."""
    from starlette.websockets import WebSocketDisconnect
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus

    from .netutil import HAPPY_EYEBALLS

    origin, agent_id, token = credentials(root)
    url = terminal_socket_url(origin, device_id, {k: v for k, v in query.items() if k in ("shell", "cols", "rows")})
    try:
        upstream_cm = connect(url, additional_headers=headers(agent_id, token), max_size=8 * 1024 * 1024,
                              proxy=None, open_timeout=20, ping_interval=20, **HAPPY_EYEBALLS)
        upstream = await upstream_cm.__aenter__()
    except (TimeoutError, OSError, InvalidStatus) as exc:
        await local.send_text(json.dumps({"type": "error", "error": f"无法连接网关的终端通道（{type(exc).__name__}）"},
                                         ensure_ascii=False))
        await local.close(code=4404)
        return

    async def down():
        async for message in upstream:
            if isinstance(message, bytes):
                await local.send_bytes(message)
            else:
                await local.send_text(message)

    async def up():
        while True:
            message = await local.receive()
            if message.get("type") == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                await upstream.send(message["bytes"])
            elif message.get("text") is not None:
                await upstream.send(message["text"])

    await local.send_text(json.dumps({"type": "route", "route": relay_note, "p2p": False}, ensure_ascii=False))
    tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        with contextlib.suppress(Exception):
            await upstream_cm.__aexit__(None, None, None)
        with contextlib.suppress(Exception, ConnectionClosed, WebSocketDisconnect):
            await local.close()


class ResumableSession:
    """The caller's end of a session that outlives its transport (``resume/1``, resume.py), for a target that has it
    (``path.resume``): :meth:`migrate` moves it to another path, and a transport that drops is re-dialed through
    ``redial(failed path)`` (a coroutine giving a new path) for up to REDIAL_S. ``fresh_ticket()``: a coroutine
    giving a new single-use ticket for each move. ``on_route(path)``: called after every move."""

    REDIAL_S = 14.0
    #: the longest pause between two tries (they start at a second)
    REDIAL_PAUSE_S = 1.0
    what = "remote session"

    def __init__(self, path, ticket: str, *, fresh_ticket=None, redial=None, on_route=None):
        self.path = path
        self.ticket = ticket
        self.fresh_ticket = fresh_ticket
        self.redial = redial
        self.on_route = on_route
        self.stream = None
        self.moving: asyncio.Lock | None = None
        self.redialing: asyncio.Task | None = None

    @property
    def resumable(self) -> bool:
        return self.stream is not None and self.fresh_ticket is not None

    async def migrate(self, path, *, upgrade: bool = False) -> bool:
        """Move the session onto ``path`` (resume.py): a fresh ticket, the resume handshake, the replay.
        False -- the session stays where it is -- when it is not resumable, the target refuses, the
        path does not answer, or (``upgrade``) it is on that direct tunnel already."""
        from . import remote_hub as rh
        from . import resume as resume_mod

        stream = self.stream
        if stream is None or self.fresh_ticket is None or self.moving is None or not getattr(path, "resume", False):
            return False
        async with self.moving:
            if (upgrade and self._on(path)) or not stream.can_migrate():
                return False
            try:
                ticket = await self.fresh_ticket()
            except Exception as exc:  # noqa: BLE001
                log.info("%s: no ticket to move the session (%s)", self.what, exc)
                return False
            if not stream.can_migrate():
                return False
            stream.freeze()
            reader = writer = None
            try:
                rx = stream.rx
                reader, writer = await path.open("resume", ticket, sid=stream.sid, rx=rx,
                                                 proof=resume_mod.proof(self.ticket, stream.sid, rx))
                kind, payload = await asyncio.wait_for(rh.read_frame(reader), 10)
                body = json.loads(payload) if kind in (rh.READY, rh.ERROR) else {}
                if kind != rh.READY:
                    raise ConnectionError(body.get("error") or "resume refused")
                peer_rx = body.get("rx")
                if not stream.can_resume(peer_rx):
                    raise ConnectionError("the host's position is outside the replay buffer")
                stream.swap(reader, writer, peer_rx)
            except BaseException as exc:  # noqa: BLE001 -- the session carries on where it was
                log.info("%s: the session did not move to %s (%s)", self.what, path.label or path.port,
                         str(exc) or type(exc).__name__)
                if writer is not None:
                    with contextlib.suppress(Exception):
                        writer.close()
                    cancel = getattr(reader, "cancel", None)
                    if callable(cancel):
                        cancel()
                stream.thaw()
                if not isinstance(exc, Exception):
                    raise
                if stream.state == resume_mod.DETACHED and str(exc).endswith(rh.NO_SESSION):
                    stream.abort()  # that process is a new one: only a new session helps, and the page opens it
                return False
            self.ticket = ticket
            self.path = path
            log.info("%s: session %s moved to %s", self.what, stream.sid[:8],
                     "a relay (" + path.label + ")" if path.relayed else "the direct tunnel")
        if self.on_route is not None:
            with contextlib.suppress(Exception):
                self.on_route(path)
        return True

    def _on(self, path) -> bool:
        return not self.path.relayed and self.path.port == path.port

    def _detached(self, stream) -> None:
        if self.redial is None or self.fresh_ticket is None:
            return  # nobody re-dials: the host's wait runs out, as does ours (resume.DETACH_WAIT_S)
        if self.redialing is None or self.redialing.done():
            self.redialing = asyncio.get_running_loop().create_task(self._redial(stream))

    async def _redial(self, stream) -> None:
        """The transport dropped: a new path (redial()), the session moved onto it, for up to REDIAL_S."""
        import time
        deadline = time.monotonic() + self.REDIAL_S
        failed, pause = self.path, 1.0
        while time.monotonic() < deadline and stream.state == "detached":
            try:
                path = await asyncio.wait_for(self.redial(failed), max(0.1, deadline - time.monotonic()))
                if path is not None and await asyncio.wait_for(self.migrate(path),
                                                               max(0.1, deadline - time.monotonic())):
                    return
                failed = path or failed
            except Exception as exc:  # noqa: BLE001
                log.info("%s: re-dial failed (%s)", self.what, exc)
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, self.REDIAL_PAUSE_S)
        if stream.state == "detached":
            stream.abort()


async def p2p_terminal(local, port, ticket: str, query: dict, route: str, *, udp_port: int | None = None,
                       reach=None) -> None:
    """Bridge a local console WebSocket to a terminal on the other device over the P2P tunnel.

    The browser side speaks the same messages as the relay (binary output, JSON ready / exit /
    error, JSON resize and input); the tunnel side speaks remote_hub frames. When ``udp_port``
    (muxi-p2p non-HoL datagram bridge) is available, small interactive keystrokes and echoes ride
    over :class:`term_fast.TermFastLink` with redundant piggyback delivery to avoid 12% loss PTO stalls.

    ``reach``: a coroutine function giving ``(path, route, ticket, udp_port)`` anew. With it the shell of a device
    that has ``resume/1`` stays when the connection drops: see :class:`TerminalSession`."""
    from . import remote_hub as rh
    await TerminalSession(rh.as_path(port), ticket, query, route, udp_port=udp_port, reach=reach).run(local)


class TerminalSession(ResumableSession):
    """One terminal on another device (:func:`p2p_terminal`). While its connection is away (``{"type": "away"}`` to the
    page, a new ``route`` when it is back) the device keeps the shell and what it prints for TERMINAL_HOLD_S."""

    REDIAL_PAUSE_S = 5.0
    what = "remote terminal"

    def __init__(self, path, ticket: str, query: dict, route: str, *, udp_port: int | None = None, reach=None):
        super().__init__(path, ticket, on_route=self._moved)
        self.query, self.route, self.udp_port, self.reach = query, route, udp_port, reach
        self.local = None
        self.fast = None
        self.fast_enabled = False
        self._next_ticket = ""
        self._notes: set[asyncio.Task] = set()
        if reach is not None:
            self.redial, self.fresh_ticket = self._reach, self._ticket

    async def _reach(self, _failed):
        path, self.route, self._next_ticket, self.udp_port = await self.reach()
        return path

    async def _ticket(self) -> str:
        ticket, self._next_ticket = self._next_ticket, ""
        return ticket

    def _tell(self, message: dict) -> None:
        task = asyncio.ensure_future(self.local.send_text(json.dumps(message, ensure_ascii=False)))
        self._notes.add(task)
        task.add_done_callback(lambda t: (self._notes.discard(t), t.cancelled() or t.exception()))

    def _route(self) -> dict:
        return {"type": "route", "route": self.route, "p2p": True}

    def _detached(self, stream) -> None:
        from . import remote_hub as rh
        rh.settle(self.fast, stream.writer)
        self._tell({"type": "away"})
        super()._detached(stream)

    def _moved(self, path) -> None:
        from . import remote_hub as rh
        if self.fast_enabled and self.udp_port and not path.relayed:
            self.stream.writer.write(rh.frame(rh.FAST, b""))  # the datagrams have a road again
            self.fast.go_on(("127.0.0.1", self.udp_port))
        self._tell(self._route())

    async def _open_fast(self) -> dict:
        """The datagram link next to the stream, as what the hello says about it."""
        if not self.udp_port or not self.ticket:
            return {}
        try:
            from . import lane, lane_wire, term_fast
            sid = secrets.randbits(64) or 1
            self.fast = term_fast.TermFastLink(await lane.LaneEndpoint.get(), sid, lane_wire.VIEWER, self.ticket,
                                               ("127.0.0.1", self.udp_port))
            self.fast.start()
            return {"fast_sid": f"{sid:016x}"}
        except Exception:  # noqa: BLE001 -- the stream does it alone
            self.fast = None
            return {}

    async def run(self, local) -> None:
        from . import remote_hub as rh
        from . import resume as resume_mod

        def number(name, default):
            try:
                return int(self.query.get(name) or default)
            except (TypeError, ValueError):
                return default

        self.local, self.moving = local, asyncio.Lock()
        self.REDIAL_S = resume_mod.TERMINAL_HOLD_S
        extra: dict[str, Any] = {"shell": str(self.query.get("shell") or ""), "cols": number("cols", 120), "rows": number("rows", 32),
                                 **await self._open_fast()}
        if self.reach is not None and self.path.resume:
            extra["resume"] = 1
        writer = None
        try:
            reader, writer = await self.path.open("terminal", self.ticket, **extra)
            await local.send_text(json.dumps(self._route(), ensure_ascii=False))
            kind, payload = await rh.read_frame(reader)
            body = json.loads(payload) if kind == rh.READY else {}
            if body.get("resume") == 1 and resume_mod.valid_sid(body.get("sid")):
                self.stream = resume_mod.ResumableStream(reader, writer, body["sid"], "caller",
                                                         detach_wait=resume_mod.TERMINAL_HOLD_S, on_detach=self._detached)
                reader, writer = self.stream.reader, self.stream.writer
                kind, payload = await rh.read_frame(reader)
            await self._bridge(reader, writer, kind, payload)
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            if writer is None:
                raise  # nothing was opened: the caller takes the gateway's relay
            with contextlib.suppress(Exception):
                await local.send_text(json.dumps({"type": "error", "error": f"直连中断（{type(exc).__name__}）"}, ensure_ascii=False))
        finally:
            for task in (self.redialing, *self._notes):
                if task is not None:
                    task.cancel()
            if self.fast is not None:
                self.fast.close()
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()
                with contextlib.suppress(Exception):
                    await local.close()

    async def _bridge(self, reader, writer, kind: int, payload: bytes) -> None:
        """Frames down and messages up until either side ends; ``kind`` / ``payload``: the first frame."""
        from . import remote_hub as rh
        local, fast = self.local, self.fast

        def send(raw: bytes) -> None:
            if self.fast_enabled and fast.takes(raw):
                fast.send(raw)
            else:
                writer.write(rh.frame(rh.DATA, raw))

        async def down(kind, payload):
            while True:
                if kind == rh.DATA:
                    await local.send_bytes(payload)
                elif kind == rh.FAST:
                    for chunk in fast.take(payload) if fast is not None else ():
                        await local.send_bytes(chunk)
                elif kind == rh.READY:
                    body = json.loads(payload)
                    if fast is not None and body.get("fast") == 1:
                        self.fast_enabled = True
                        fast.go_on(fast.dest)
                    await local.send_text(json.dumps({"type": "ready", **body}, ensure_ascii=False))
                elif kind == rh.EXIT:
                    await local.send_text(json.dumps({"type": "exit", **json.loads(payload)}))
                    return
                elif kind == rh.ERROR:
                    await local.send_text(json.dumps({"type": "error", **json.loads(payload)}, ensure_ascii=False))
                    return
                kind, payload = await rh.read_frame(reader)

        async def fast_down():
            while True:
                await local.send_bytes(await fast.rx_queue.get())

        async def up():
            while True:
                message = await local.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    send(message["bytes"])
                elif message.get("text") is not None:
                    try:
                        body = json.loads(message["text"])
                    except ValueError:
                        continue
                    if body.get("type") == "resize":
                        writer.write(rh.frame(rh.RESIZE, {"cols": body.get("cols"), "rows": body.get("rows")}))
                    elif body.get("type") == "input" and isinstance(body.get("data"), str):
                        send(body["data"].encode("utf-8"))
                if self.stream is None or self.stream.state == "attached":  # away: a page that closes is still heard
                    await writer.drain()

        tasks = [asyncio.create_task(down(kind, payload)), asyncio.create_task(up())]
        if fast is not None:
            tasks.append(asyncio.create_task(fast_down()))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task


#: a WebSocket close reason is at most 123 bytes of UTF-8 (RFC 6455 5.5.1)
CLOSE_REASON_BYTES = 123


def desktop_close_reason(error, code=None) -> str:
    """The close reason for a refused remote desktop: ``code:<x> <error>`` within 123 bytes.

    The ASCII code comes first so it survives the cut (a Chinese character is 3 bytes); the viewer
    words it itself. The text after it is cut on a character boundary. No code: the text alone."""
    import re
    code = re.sub(r"[^A-Za-z0-9_.-]", "", str(code or ""))[:48]
    text = (f"code:{code} " if code else "") + str(error or "")
    return text.encode("utf-8")[:CLOSE_REASON_BYTES].decode("utf-8", "ignore").rstrip()


def picture_sid(socket) -> str:
    """The sid of the socket the app takes this session's pictures from (``?picture=``, chosen by its page), or "":
    the page draws them."""
    sid = socket.query_params.get("picture", "")
    return sid if 16 <= len(sid) <= 64 and sid.isascii() and sid.isalnum() else ""


async def p2p_desktop(local, port, ticket: str, screen: int | None = None) -> None:
    """Bridge noVNC (a local WebSocket carrying raw RFB) to the other device's VNC over the tunnel.

    ``port``: a tunnel port or a remote_hub.Path. ``screen``: the monitor the viewer asked for (the
    WebSocket's ``?screen=``), carried in the stream's hello to the host (``vnc.screen_index``; a host
    before it ignores it). A session that should move between paths: :class:`DesktopSession`."""
    from . import remote_hub as rh
    await DesktopSession(rh.as_path(port), ticket, screen=screen).run(local)


class DesktopSession(ResumableSession):
    """One remote desktop viewer session: the browser's WebSocket bridged to the host's VNC.

    On a path whose target has ``resume/1`` it can move to another path without the browser noticing
    (:class:`ResumableSession`): relayed -> direct once the punch is through (web.p2p_link), or through the next
    relay when a transport drops.

    ``lane_mode`` (``remote.udp_lane``: off / lan / on): a host whose hello offers the UDP media lane gets
    asked for it (lane.py); its frames go into the browser's stream (rfb_splice.py), or onto the browser's
    video socket once it attaches one (:meth:`attach_video`, desktop_video.py). Off: bytes are piped as
    before.

    ``telemetry`` (lane_metrics.SessionTelemetry): what this session measures for ``links_report`` -- pictures
    per source, the lane's state and freezes, frame ages, fallbacks (only where the splice runs). ``measure``:
    run the splice without a lane too (``remote.udp_lane`` auto at stage off: the inline video's baseline).

    ``picture``: the app draws the pictures (:func:`picture_sid`); all of them go to the video socket of that sid."""

    what = "remote desktop"

    def __init__(self, path, ticket: str, *, screen: int | None = None, fresh_ticket=None, redial=None,
                 on_route=None, on_ready=None, lane_mode: str = "off", lane_reflectors=(), lane_options: dict | None = None,
                 telemetry=None, measure: bool = False, passive: bool = False, picture: str = ""):
        super().__init__(path, ticket, fresh_ticket=fresh_ticket, redial=redial, on_route=on_route)
        self.passive = passive
        if passive and (fresh_ticket is not None or redial is not None or lane_mode != "off" or measure):
            raise ValueError("passive desktop cannot migrate or negotiate an independent lane")
        self.telemetry = telemetry
        self.measure = bool(measure and telemetry is not None)
        self.lane_mode = lane_mode if lane_mode in ("lan", "on") else "off"
        self.lane_reflectors = list(lane_reflectors or [])
        self.lane_options = dict(lane_options or {})
        self.lane = None
        #: what came over the lane of the host's sound, for the browser
        self.sounds: asyncio.Queue = asyncio.Queue(50)
        self.splice = None
        #: the browser's video socket (desktop_video.py): its sid (in the hello the browser gets, when the
        #: session runs a lane) and the sink attached now
        self.video_sid = picture or secrets.token_urlsafe(16)
        self.native = bool(picture)
        self.video = None
        self.screen = screen
        self.on_ready = on_ready
        self._service_ready = False
        self._direct_upgrade: asyncio.Task | None = None
        self._bridge_timing = None
        if not passive and os.environ.get("ANX_DESKTOP_BRIDGE_TIMING", "").strip() == "1":
            from .vnc_bridge_timing import BridgeTiming
            self._bridge_timing = BridgeTiming(wire_enabled=os.environ.get("ANX_DESKTOP_WIRE_TIMING") == "1")
        self._return_timing = None
        if not passive and os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING") == "1":
            from .vnc_return_timing import ReturnTiming
            self._return_timing = ReturnTiming()

    async def run(self, local) -> None:
        from starlette.websockets import WebSocketDisconnect

        from . import remote_hub as rh
        from . import resume as resume_mod

        self.moving = asyncio.Lock()
        extra = {"screen": self.screen} if self.screen is not None else {}
        from .features import PASSIVE_SERVICE
        if self.passive:
            if not getattr(self.path, "resume", False):
                await local.close(code=4404, reason="code:unsupported_passive_desktop")
                return
            extra["passive_desktop"] = True
        elif getattr(self.path, "resume", False):
            extra["resume"] = 1
        reader, writer = await self.path.open(PASSIVE_SERVICE if self.passive else "desktop", self.ticket, **extra)
        from .file_transfer import bulk_pacer
        local_closed = False
        with bulk_pacer.desktop_hold():
            await self._run_connected(local, reader, writer, extra, local_closed)

    async def _run_connected(self, local, reader, writer, extra: dict, local_closed: bool) -> None:
        from starlette.websockets import WebSocketDisconnect

        from . import remote_hub as rh
        from . import resume as resume_mod

        try:
            kind, payload = await asyncio.wait_for(rh.read_frame(reader), 20)
            if kind == rh.READY and extra.get("resume"):
                body = json.loads(payload)
                if body.get("resume") == 1 and resume_mod.valid_sid(body.get("sid")):
                    self.stream = resume_mod.ResumableStream(reader, writer, body["sid"], "caller",
                                                             on_detach=self._detached)
                    reader, writer = self.stream.reader, self.stream.writer
                    kind, payload = await asyncio.wait_for(rh.read_frame(reader), 20)
            if kind != rh.READY:
                body = json.loads(payload) if kind == rh.ERROR else {}
                local_closed = True
                await local.close(code=4404, reason=desktop_close_reason(body.get("error", "remote desktop refused"),
                                                                        body.get("code")))
                return

            if self.passive:
                try:
                    body = json.loads(payload)
                except (ValueError, UnicodeError):
                    body = None
                if (not isinstance(body, dict) or body.get("service") != "desktop"
                        or body.get("passive_desktop") is not True or "resume" in body):
                    local_closed = True
                    await local.close(code=4404, reason="code:unsupported_passive_desktop")
                    return

            stream = self.stream
            splice = self._lane_splice(local, lambda: stream.writer if stream is not None else writer) \
                if self.lane_mode != "off" or self.measure or self.native else None
            sending = asyncio.Lock()

            async def down():
                timing = self._return_timing
                while True:
                    ready = timing.now() if timing is not None else None
                    data = await reader.read(256 * 1024)
                    if not data:
                        return
                    if timing is None:
                        if splice is None:
                            await local.send_bytes(data)
                            continue
                        async with sending:  # lane frames go in between whole messages only
                            for chunk in splice.down(data):
                                await local.send_bytes(chunk)
                        continue
                    row = timing.begin(ready, reader, len(data), splice is None)
                    try:
                        if splice is None:
                            timing.ws_begin(row)
                            await local.send_bytes(data)
                            timing.ws_done(row,len(data))
                        else:
                            async with sending:
                                for chunk in splice.down(data):
                                    timing.ws_begin(row)
                                    await local.send_bytes(chunk)
                                    timing.ws_done(row,len(chunk))
                    finally:
                        timing.finish(row,len(data))

            async def up():
                timing = self._bridge_timing
                while True:
                    ready = timing.now() if timing is not None else None
                    message = await local.receive()
                    if message.get("type") == "websocket.disconnect":
                        return
                    if message.get("bytes") is not None:
                        raw = message["bytes"]
                        if timing is None:
                            data = raw if splice is None else splice.up(raw)
                            if data:
                                writer.write(data)
                                await writer.drain()
                            continue
                        row = timing.begin(ready, raw)
                        try:
                            data = raw if splice is None else splice.up(raw)
                            timing.mark(row, "splice_done")
                            if data:
                                # Equality is used only to label unmodified candidate messages.
                                row["unchanged"] = data == raw
                                timing.snapshot(row, "before", stream, writer)
                                wire_before = timing.wire_begin(row, stream)
                                timing.mark(row, "write_begin")
                                writer.write(data)
                                timing.mark(row, "write_end")
                                timing.wire_written(row, stream, wire_before)
                                timing.snapshot(row, "written", stream, writer)
                                if stream is not None:
                                    await writer.drain_timed(timing, row)
                                else:
                                    started = timing.now()
                                    try:
                                        await writer.drain()
                                    finally:
                                        timing.accumulate(row, "transport_drain", started)
                                timing.mark(row, "drain_end")
                                timing.snapshot(row, "after", stream, writer)
                                timing.wire_confirm(row, stream, wire_before)
                        finally:
                            timing.finish(row)

            tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
            frames = [asyncio.create_task(self._lane_frames(local, splice, sending)),
                      asyncio.create_task(self._lane_sounds(local, splice, sending))] \
                if splice is not None and self.lane_mode != "off" else []
            try:
                self._service_ready = True
                if self.on_ready is not None:
                    with contextlib.suppress(Exception):
                        self.on_ready(self)
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                self._service_ready = False
                if self._direct_upgrade is not None:
                    self._direct_upgrade.cancel()
                    with contextlib.suppress(BaseException):
                        await self._direct_upgrade
                tasks += frames
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(BaseException):
                        await task
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if self._bridge_timing is not None:
                with contextlib.suppress(Exception):
                    log.info("remote desktop input bridge timing: %s",
                             json.dumps(self._bridge_timing.summary(), separators=(",", ":")))
            if self._return_timing is not None:
                with contextlib.suppress(Exception):
                    log.info("remote desktop return timing: %s",
                             json.dumps(self._return_timing.summary(), separators=(",", ":")))
            self._service_ready = False
            if self.redialing is not None:
                self.redialing.cancel()
            if self.video is not None:
                self.video.close()
                self.video = None
            if self.lane is not None:
                self.lane.close()
            with contextlib.suppress(Exception):
                writer.close()
            if not local_closed:
                with contextlib.suppress(Exception, WebSocketDisconnect):
                    await local.close()

    def _lane_splice(self, local, current_writer):
        """The RFB splice for the UDP lane, and the lane once the host's hello offers it."""
        from . import lane as lane_mod
        from . import lane_wire
        from . import rfb_splice

        digest = lane_wire.ticket_digest(self.ticket)  # the ticket that opened the session (the host's salt)
        splice = None

        def post(message: dict) -> None:
            if splice is not None and splice.can_post:
                current_writer().write(rfb_splice.ext_message(message))

        def hello(video: list):
            if "lane" in video and self.lane is None and splice.can_post and self.lane_mode != "off":
                options = dict(self.lane_options)
                telemetry = self.telemetry
                if telemetry is not None:
                    outer = options.get("on_change")

                    def on_change() -> None:
                        telemetry.lane_changed()
                        if outer is not None:
                            outer()
                    options["on_change"] = on_change
                self.lane = lane_mod.ViewerLane(self.lane_mode, digest, post, reflectors=self.lane_reflectors,
                                                on_sound=self._heard, **options)
                if telemetry is not None:
                    telemetry.attach_lane(self.lane)
                self.lane.start()
            if self.lane is not None:
                # the browser may take the lane's frames on a socket of their own (desktop_video.py)
                return {"lane_ws": self.video_sid}
            return None

        def lane_message(message: dict) -> None:
            if self.lane is not None:
                self.lane.on_message(message)

        def refresh() -> None:
            """A whole picture of the host's RFB stream: its answer is a key frame."""
            if splice.can_post:
                current_writer().write(struct.pack(">BBHHHH", 3, 0, 0, 0, *splice.server.size))

        self._refresh = refresh
        splice = rfb_splice.Splice(on_lane=lane_message, on_hello=hello, request_key=self.request_lane_key)
        if self.telemetry is not None:
            splice.on_picture = self.telemetry.picture
        self.splice = splice
        if self.native:
            self._hold_pictures()
        return splice

    def _hold_pictures(self) -> None:
        """Every picture waits for the app's socket, from a key frame on."""
        from . import desktop_video
        self.video = desktop_video.VideoSink(None, backlog=desktop_video.HOLD)
        self.splice.take_pictures = True
        self.splice.set_sink(self.video.offer)

    def lane_recheck(self) -> None:
        """The direct tunnel to the host just got through: a lane on a cloud relay's forwarder checks the
        direct pairs again at once (lane.ViewerLane.recheck), so its video moves off the relay too."""
        if self.lane is not None:
            self.lane.recheck()

    def request_lane_key(self) -> None:
        """A key frame now: over the lane (its PLI; the lane throttles), or for the app in the RFB stream."""
        if self.lane is not None and not (self.native and not self.splice.video_on):
            self.lane.request_key()
        elif self.native:
            self._refresh()

    def video_drawn(self, items) -> None:
        """The browser's video socket says when it drew which frames (desktop_video ``{"t":"drawn"}``)."""
        if self.telemetry is not None:
            self.telemetry.drawn(items)

    def attach_video(self, sink) -> bool:
        """The browser's video socket (desktop_video.VideoSink) takes the lane's frames from the next key
        frame on, in place of the RFB stream (and of a socket attached before). False: this session runs no
        lane (the browser then keeps getting the video inline)."""
        splice = self.splice
        if splice is None or splice.passthrough or (self.lane is None and not self.native):
            return False
        old, self.video = self.video, sink
        if old is not None and old.send is None:
            splice.sink = sink.offer
            sink.take_over(old)
            return True
        if old is not None and old is not sink:
            old.close()
        splice.set_sink(sink.offer)
        return True

    def detach_video(self, sink) -> None:
        """The video socket closed: the lane's frames go into the RFB stream again, from a key frame."""
        if self.video is not sink:
            return
        if self.native:
            self._hold_pictures()
            return
        self.video = None
        if self.splice is not None:
            self.splice.set_sink(None)

    async def _lane_frames(self, local, splice, sending: asyncio.Lock) -> None:
        """The lane's frames into the browser's stream, between whole messages (never ends the session)."""
        while self.lane is None:
            await asyncio.sleep(0.2)
            if splice.passthrough:
                return
        async for frame in self.lane.frames():
            if self.telemetry is not None:
                link = self.lane.link if self.lane is not None else None
                self.telemetry.lane_frame(frame, link.rtt if link is not None else 0.0)
            async with sending:
                data = splice.frame(frame)
                if data is not None:
                    await local.send_bytes(data)

    def _heard(self, number: int, packet: bytes) -> None:
        if not self.sounds.full():  # the browser takes nothing
            self.sounds.put_nowait((number, packet))

    async def _lane_sounds(self, local, splice, sending: asyncio.Lock) -> None:
        """The lane's sound into the browser's stream, as the host puts it there without a lane."""
        from . import rfb_splice
        while True:
            number, packet = await self.sounds.get()
            async with sending:
                if not splice.passthrough:
                    await local.send_bytes(rfb_splice.ext_message(sound.message(number, packet)))

    def request_direct_upgrade(self, path) -> bool:
        """Move a ready session onto a direct tunnel that just opened, off a relay or the tunnel it replaces;
        one move at a time. The direct path may settle before READY."""
        if (not self._service_ready or not self.resumable or self._on(path)
                or path.relayed or not getattr(path, "resume", False)):
            return False
        if self._direct_upgrade is not None and not self._direct_upgrade.done():
            return False

        task = self._direct_upgrade = asyncio.create_task(self.migrate(path, upgrade=True))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return True

# --------------------------------------------------------------------------- 在本机终端中打开

def external_command(root: Path, device_id: str, shell: str | None = None, console: str | None = None) -> list[str]:
    """``anx term <device>``; with ``console`` (this client's own console, http://127.0.0.1:<port>)
    it goes through the client -- its route (direct / relay) and its credential, which the user's
    own process cannot read on Windows (the system service keeps it)."""
    # python.exe, not pythonw.exe (paths.console_python): the new window needs a console
    command = [*paths.self_argv(), "--root", str(root), "term", device_id]
    if shell:
        command += ["--shell", shell]
    if console:
        command += ["--console", console]
    return command


def _windows_terminal_argv(env: dict, title: str, command: list[str]) -> tuple[list[str], str]:
    path = next((value for key, value in env.items() if key.upper() == "PATH"), None)
    wt = shutil.which("wt.exe", path=path) or shutil.which("wt", path=path)
    if wt:
        # wt.exe splits its command line at ";" (several tabs): none in the title
        return [wt, "new-tab", "--title", title.replace(";", " "), "--", *command], "windows-terminal"
    return command, "console"


def open_external(root: Path, device_id: str, *, shell: str | None = None, title: str | None = None,
                  console: str | None = None) -> dict:
    """Open ``anx term <device>`` in this computer's own terminal: Windows Terminal when installed.

    The Windows client runs as the system service: a window it started itself would open in
    session 0, where nobody sees it (the button did nothing). It opens as the user at the
    screen, on their desktop, with their environment (their Windows Terminal)."""
    command = external_command(root, device_id, shell, console)
    title = (title or device_id)[:80]
    if sys.platform == "win32":
        from . import winsession
        if winsession.is_system():
            session = winsession.active_session()
            if not session:
                raise RemoteError(409, "这台电脑上现在没有登录的桌面用户，没有地方打开终端窗口", "no_desktop")
            env = {**winsession.environment(int(session["uid"])), "PYTHONUTF8": "1"}
            argv, opened = _windows_terminal_argv(env, title, command)
            cwd = env.get("USERPROFILE") or None
            winsession.open_window(int(session["uid"]), argv, cwd, env)
            return {"opened": opened}
        env = {**paths.clean_env(), "PYTHONUTF8": "1"}
        env.pop("VIRTUAL_ENV", None)
        argv, opened = _windows_terminal_argv(env, title, command)
        subprocess.Popen(argv, env=env, close_fds=True,
                         creationflags=subprocess.CREATE_NEW_CONSOLE if opened == "console" else 0)
        return {"opened": opened}
    env = {**paths.clean_env(), "PYTHONUTF8": "1"}
    env.pop("VIRTUAL_ENV", None)
    if sys.platform == "darwin":
        script = " ".join(_sh_quote(part) for part in command)
        subprocess.Popen(["osascript", "-e", f'tell application "Terminal" to do script "{script}"'], env=env)
        return {"opened": "terminal-app"}
    for terminal, prefix in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]), ("konsole", ["-e"]),
                             ("xterm", ["-e"])):
        path = shutil.which(terminal)
        if path:
            subprocess.Popen([path, *prefix, *command], env=env, start_new_session=True)
            return {"opened": terminal}
    raise RemoteError(409, "这台电脑上没有找到终端程序；在命令行里运行 anx term " + device_id, "no_terminal")


def _sh_quote(text: str) -> str:
    import shlex
    return shlex.quote(text).replace('"', '\\"')
