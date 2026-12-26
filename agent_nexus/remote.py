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
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlencode

from . import paths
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


async def p2p_terminal(local, port: int, ticket: str, query: dict, route: str, *, udp_port: int | None = None) -> None:
    """Bridge a local console WebSocket to a terminal on the other device over the P2P tunnel.

    The browser side speaks the same messages as the relay (binary output, JSON ready / exit /
    error, JSON resize and input); the tunnel side speaks remote_hub frames. When ``udp_port``
    (muxi-p2p non-HoL datagram bridge) is available, small interactive keystrokes and echoes ride
    over :class:`term_fast.TermFastLink` with redundant piggyback delivery to avoid 12% loss PTO stalls."""
    import secrets
    from starlette.websockets import WebSocketDisconnect

    from . import remote_hub as rh

    def number(name, default):
        try:
            return int(query.get(name) or default)
        except (TypeError, ValueError):
            return default

    fast = None
    open_kwargs: dict[str, Any] = {"shell": str(query.get("shell") or ""),
                                    "cols": number("cols", 120), "rows": number("rows", 32)}
    if udp_port and ticket:
        try:
            from . import lane as lane_mod
            from . import lane_wire as lw
            from . import term_fast as tf
            fast_sid = secrets.randbits(64) or 1
            endpoint = await lane_mod.LaneEndpoint.get()
            fast = tf.TermFastLink(endpoint, fast_sid, lw.VIEWER, ticket, ("127.0.0.1", udp_port))
            fast.start()
            open_kwargs["fast_sid"] = f"{fast_sid:016x}"
        except Exception:
            fast = None

    reader, writer = await rh.as_path(port).open("terminal", ticket, **open_kwargs)
    try:
        await local.send_text(json.dumps({"type": "route", "route": route, "p2p": True}, ensure_ascii=False))
        fast_enabled = False

        async def down():
            nonlocal fast_enabled
            while True:
                kind, payload = await rh.read_frame(reader)
                if kind == rh.DATA:
                    await local.send_bytes(payload)
                elif kind == rh.READY:
                    body = json.loads(payload)
                    if fast is not None and body.get("fast") == 1:
                        fast_enabled = True
                        fast.ping()
                        fast.ping()
                    await local.send_text(json.dumps({"type": "ready", **body}, ensure_ascii=False))
                elif kind == rh.EXIT:
                    await local.send_text(json.dumps({"type": "exit", **json.loads(payload)}))
                    return
                elif kind == rh.ERROR:
                    await local.send_text(json.dumps({"type": "error", **json.loads(payload)}, ensure_ascii=False))
                    return

        async def fast_down():
            if fast is None:
                return
            while True:
                chunk = await fast.rx_queue.get()
                await local.send_bytes(chunk)

        async def up():
            while True:
                message = await local.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    raw = message["bytes"]
                    if fast is not None and fast_enabled and fast.ready.is_set() and len(raw) <= 320:
                        fast.send(raw)
                        continue
                    writer.write(rh.frame(rh.DATA, raw))
                elif message.get("text") is not None:
                    try:
                        payload = json.loads(message["text"])
                    except ValueError:
                        continue
                    if payload.get("type") == "resize":
                        writer.write(rh.frame(rh.RESIZE, {"cols": payload.get("cols"), "rows": payload.get("rows")}))
                    elif payload.get("type") == "input" and isinstance(payload.get("data"), str):
                        raw = payload["data"].encode("utf-8")
                        if fast is not None and fast_enabled and fast.ready.is_set() and len(raw) <= 320:
                            fast.send(raw)
                            continue
                        writer.write(rh.frame(rh.DATA, raw))
                await writer.drain()

        tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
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
    except (asyncio.IncompleteReadError, ConnectionError) as exc:
        with contextlib.suppress(Exception):
            await local.send_text(json.dumps({"type": "error", "error": f"直连中断（{type(exc).__name__}）"}, ensure_ascii=False))
    finally:
        if fast is not None:
            fast.close()
        with contextlib.suppress(Exception):
            writer.close()
        with contextlib.suppress(Exception, WebSocketDisconnect):
            await local.close()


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


async def p2p_desktop(local, port, ticket: str, screen: int | None = None) -> None:
    """Bridge noVNC (a local WebSocket carrying raw RFB) to the other device's VNC over the tunnel.

    ``port``: a tunnel port or a remote_hub.Path. ``screen``: the monitor the viewer asked for (the
    WebSocket's ``?screen=``), carried in the stream's hello to the host (``vnc.screen_index``; a host
    before it ignores it). A session that should move between paths: :class:`DesktopSession`."""
    from . import remote_hub as rh
    await DesktopSession(rh.as_path(port), ticket, screen=screen).run(local)


class DesktopSession:
    """One remote desktop viewer session: the browser's WebSocket bridged to the host's VNC.

    On a path whose target has ``resume/1`` (``path.resume``) the session is resumable (resume.py): it
    can move to another path without the browser noticing -- :meth:`migrate` (relayed -> direct once
    the punch is through, web.p2p_link) -- and a transport that drops is re-dialed through
    ``redial()`` (a coroutine giving a new path, e.g. through the next relay) for up to REDIAL_S.
    ``fresh_ticket()``: a coroutine giving a new single-use desktop ticket for each move.
    ``on_route(path)``: called after every move.

    ``lane_mode`` (``remote.udp_lane``: off / lan / on): a host whose hello offers the UDP media lane gets
    asked for it (lane.py); its frames go into the browser's stream (rfb_splice.py), or onto the browser's
    video socket once it attaches one (:meth:`attach_video`, desktop_video.py). Off: bytes are piped as
    before.

    ``telemetry`` (lane_metrics.SessionTelemetry): what this session measures for ``links_report`` -- pictures
    per source, the lane's state and freezes, frame ages, fallbacks (only where the splice runs). ``measure``:
    run the splice without a lane too (``remote.udp_lane`` auto at stage off: the inline video's baseline)."""

    REDIAL_S = 14.0

    def __init__(self, path, ticket: str, *, screen: int | None = None, fresh_ticket=None, redial=None,
                 on_route=None, on_ready=None, lane_mode: str = "off", lane_reflectors=(), lane_options: dict | None = None,
                 telemetry=None, measure: bool = False, passive: bool = False):
        self.passive = passive
        if passive and (fresh_ticket is not None or redial is not None or lane_mode != "off" or measure):
            raise ValueError("passive desktop cannot migrate or negotiate an independent lane")
        self.telemetry = telemetry
        self.measure = bool(measure and telemetry is not None)
        self.path = path
        self.ticket = ticket
        self.lane_mode = lane_mode if lane_mode in ("lan", "on") else "off"
        self.lane_reflectors = list(lane_reflectors or [])
        self.lane_options = dict(lane_options or {})
        self.lane = None
        self.splice = None
        #: the browser's video socket (desktop_video.py): its sid (in the hello the browser gets, when the
        #: session runs a lane) and the sink attached now
        self.video_sid = secrets.token_urlsafe(16)
        self.video = None
        self.screen = screen
        self.fresh_ticket = fresh_ticket
        self.redial = redial
        self.on_route = on_route
        self.on_ready = on_ready
        self._service_ready = False
        self._direct_upgrade: asyncio.Task | None = None
        self.stream = None
        self.moving: asyncio.Lock | None = None
        self.redialing: asyncio.Task | None = None
        self._bridge_timing = None
        if not passive and os.environ.get("ANX_DESKTOP_BRIDGE_TIMING", "").strip() == "1":
            from .vnc_bridge_timing import BridgeTiming
            self._bridge_timing = BridgeTiming(wire_enabled=os.environ.get("ANX_DESKTOP_WIRE_TIMING") == "1")
        self._return_timing = None
        if not passive and os.environ.get("ANX_DESKTOP_FRAME_WIRE_TIMING") == "1":
            from .vnc_return_timing import ReturnTiming
            self._return_timing = ReturnTiming()

    @property
    def resumable(self) -> bool:
        return self.stream is not None and self.fresh_ticket is not None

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
                if self.lane_mode != "off" or self.measure else None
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
            frames = [asyncio.create_task(self._lane_frames(local, splice, sending))] \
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
                                                **options)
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

        def request_key() -> None:
            if self.lane is not None:
                self.lane.request_key()

        splice = rfb_splice.Splice(on_lane=lane_message, on_hello=hello, request_key=request_key)
        if self.telemetry is not None:
            splice.on_picture = self.telemetry.picture
        self.splice = splice
        return splice

    def lane_recheck(self) -> None:
        """The direct tunnel to the host just got through: a lane on a cloud relay's forwarder checks the
        direct pairs again at once (lane.ViewerLane.recheck), so its video moves off the relay too."""
        if self.lane is not None:
            self.lane.recheck()

    def request_lane_key(self) -> None:
        """A key frame over the lane now (its PLI; the lane throttles)."""
        if self.lane is not None:
            self.lane.request_key()

    def video_drawn(self, items) -> None:
        """The browser's video socket says when it drew which frames (desktop_video ``{"t":"drawn"}``)."""
        if self.telemetry is not None:
            self.telemetry.drawn(items)

    def attach_video(self, sink) -> bool:
        """The browser's video socket (desktop_video.VideoSink) takes the lane's frames from the next key
        frame on, in place of the RFB stream (and of a socket attached before). False: this session runs no
        lane (the browser then keeps getting the video inline)."""
        splice = self.splice
        if splice is None or splice.passthrough or self.lane is None:
            return False
        old, self.video = self.video, sink
        if old is not None and old is not sink:
            old.close()
        splice.set_sink(sink.offer)
        return True

    def detach_video(self, sink) -> None:
        """The video socket closed: the lane's frames go into the RFB stream again, from a key frame."""
        if self.video is not sink:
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

    def request_connected_direct_upgrade(self, connector, note_route) -> bool:
        """Check the current cached direct link at READY, even if its punch settled earlier."""
        from .remote_hub import Path

        if not self._service_ready or not self.path.relayed or not self.resumable:
            return False
        target = self.path.target or self.device_id
        link = connector.links.get(target) if connector is not None else None
        if link is None or not link.alive:
            return False
        with contextlib.suppress(Exception):
            self.lane_recheck()
        return self.request_direct_upgrade(
            Path(link.port, resume=True),
            lambda: note_route(self.device_id, "direct", link.route),
        )

    def request_direct_upgrade(self, path, moved) -> bool:
        """One upgrade per ready relayed session; the direct path may settle before READY."""
        if (not self._service_ready or not self.resumable or not self.path.relayed
                or path.relayed or not getattr(path, "resume", False)):
            return False
        if self._direct_upgrade is not None and not self._direct_upgrade.done():
            return False

        async def upgrade():
            if await self.migrate(path, from_relay_only=True):
                moved()

        task = self._direct_upgrade = asyncio.create_task(upgrade())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return True

    async def migrate(self, path, *, from_relay_only: bool = False) -> bool:
        """Move the session onto ``path`` (resume.py): a fresh ticket, the resume handshake, the replay.
        False -- the session stays where it is -- when it is not resumable, the target refuses or the
        path does not answer."""
        from . import remote_hub as rh
        from . import resume as resume_mod

        stream = self.stream
        if stream is None or self.fresh_ticket is None or self.moving is None or not getattr(path, "resume", False):
            return False
        async with self.moving:
            if (from_relay_only and not self.path.relayed) or not stream.can_migrate():
                return False
            try:
                ticket = await self.fresh_ticket()
            except Exception as exc:  # noqa: BLE001
                log.info("remote desktop: no ticket to move the session (%s)", exc)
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
                log.info("remote desktop: the session did not move to %s (%s)", path.label or path.port,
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
                return False
            self.ticket = ticket
            self.path = path
            log.info("remote desktop: session %s moved to %s", stream.sid[:8],
                     "a relay (" + path.label + ")" if path.relayed else "the direct tunnel")
        if self.on_route is not None:
            with contextlib.suppress(Exception):
                self.on_route(path)
        return True

    def _detached(self, stream) -> None:
        if self.redial is None or self.fresh_ticket is None:
            return  # nobody re-dials: the host's wait runs out, as does ours (resume.DETACH_WAIT_S)
        if self.redialing is None or self.redialing.done():
            self.redialing = asyncio.get_running_loop().create_task(self._redial(stream))

    async def _redial(self, stream) -> None:
        """The transport dropped: a new path (redial()), the session moved onto it, for up to REDIAL_S."""
        import time
        deadline = time.monotonic() + self.REDIAL_S
        failed = self.path
        while time.monotonic() < deadline and stream.state == "detached":
            try:
                path = await asyncio.wait_for(self.redial(failed), max(0.1, deadline - time.monotonic()))
                if path is not None and await asyncio.wait_for(self.migrate(path),
                                                               max(0.1, deadline - time.monotonic())):
                    return
                failed = path or failed
            except Exception as exc:  # noqa: BLE001
                log.info("remote desktop: re-dial failed (%s)", exc)
            await asyncio.sleep(1.0)
        if stream.state == "detached":
            stream.abort()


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
