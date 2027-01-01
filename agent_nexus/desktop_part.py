"""The process remote desktops run in (``anx __desktop``; docs/design.md §4.6).

Both directions live here, on an event loop that carries nothing else: this computer's screen for the others (the
remote hub's ``desktop`` service, or the login's session helper behind it) and another device's screen for a page of
this computer's console. The core (desktop_process.py) decides who may and over which route, and says so over the
link (child.py); pictures, input and the video lane never pass through it.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import socket
from pathlib import Path
from typing import Any

from .child import LinkError
from .lane_metrics import BREAKER_FAILS, TELEMETRY
from .remote_hub import Path as HubPath
from .remote_hub import RemoteHub

log = logging.getLogger("agent_nexus.desktop")
#: how long the core may take to find a route to the other device (a hole that has to be punched first)
OPEN_TIMEOUT_S = 90.0


def _console_server(app):
    """The console's own server settings, without its signal handlers: the core says when this process ends."""
    import uvicorn

    from .cli import server_config

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield
    config = server_config(app, "", 0)
    config.lifespan = "off"
    return Server(config)


class DesktopPart:
    def __init__(self) -> None:
        self.link: Any = None  # the core (child.Link)
        self.handlers = {"start": self.start, "lane": self.lane, "ticket": self.ticket, "tunnel": self.tunnel,
                         "report": TELEMETRY.report, "clip": self.clip, "nested": self.nested, "end": self.end,
                         "end_visit": self.end_visit}
        self.hub: RemoteHub | None = None
        self.helpers: Any = None
        self.clipboard: Any = None
        self.server: Any = None
        self.serving: asyncio.Task | None = None
        #: the viewers running now: the token the core gave the page -> its session
        self.sessions: dict[str, Any] = {}
        self.sockets: dict[str, Any] = {}
        #: and the datagram bridge of the direct tunnel to its device: (loopback port, in a shared hole?) or None
        self.bridges: dict[str, tuple[int, bool] | None] = {}
        #: the names the console and this process's socket are known by, with their ports
        self.origins: set[str] = set()
        self.hosts: set[str] = set()
        self.lane_mode, self.reflectors, self.lane_setting = "off", [], "off"

    # -- starting and settings
    async def start(self, *, root: str, name: str, service: str | None, host: str, console_port: int, lane: dict) -> dict:
        """``service``: what shares this computer's screen -- ``own`` this process, ``helpers`` the login's session
        helper (this process has no screen), None nothing."""
        from .file_transfer import bulk_pacer
        desktop = None
        if service == "helpers":
            from .session_helper import SessionRegistry
            desktop = self.helpers = SessionRegistry(root=Path(root), on_media=self._media_changed)
            try:
                await self.helpers.start()
            except OSError as exc:
                log.warning("session helpers unavailable: %s", exc)
        elif service == "own":
            from . import vnc
            from .vnc_h264 import warm
            desktop = vnc.DesktopService(name, root=Path(root))
            warm()
        if desktop is not None:
            self.hub = RemoteHub(None, desktop=desktop)
            self.hub.on_visits = lambda: self._busy_changed(bulk_pacer.active_desktops)
            await self.hub.start()
        bulk_pacer.on_change = self._busy_changed
        port = await self._listen(host, console_port)
        self.lane(**lane)
        return {"hub": self.hub.port if self.hub is not None else 0, "socket": port}

    def lane(self, *, mode: str, setting: str, reflectors: list[str]) -> None:
        """The video lane now: its mode, ``remote.udp_lane`` as configured, the gateway's reflectors."""
        self.lane_mode, self.lane_setting, self.reflectors = mode, setting, list(reflectors)
        if self.hub is not None:
            self.hub.lane_mode, self.hub.lane_reflectors = mode, list(reflectors)
        self._media_changed()

    def _media_changed(self) -> None:
        task = asyncio.ensure_future(self._tell_media())
        task.add_done_callback(lambda done: done.cancelled() or done.exception())

    async def _tell_media(self) -> None:
        """Where the tunnel's media packets go on this side: this process's own lanes and the helpers'."""
        ports = list(self.helpers.media_ports()) if self.helpers is not None else []
        if self.lane_mode != "off":
            from .lane import LaneEndpoint
            ports.insert(0, (await LaneEndpoint.get()).local_udp_port)
        self.link.note("media", ports=ports)

    def _busy_changed(self, desktops: int) -> None:
        hub = self.hub
        self.link.note("busy", desktops=desktops, hosting=dict(hub.active) if hub is not None else {},
                       visits=list(hub.visits.values()) if hub is not None else [])

    # -- this computer's screen for another device
    async def ticket(self, *, params: dict) -> dict:
        if self.hub is None:
            return {"error": "this device does not offer desktop"}
        return await self.hub.issue(params)

    async def clip(self, *, do: str, args: dict) -> dict:
        """This computer's clipboard for the core (clip_share.py): here, or in the login's session helper."""
        if self.helpers is not None:
            return await self.helpers.clip(do, args)
        if self.clipboard is None:
            from .desktop_clipboard import LoginClipboard
            self.clipboard = LoginClipboard()
        return await self.clipboard.ask(do, args)

    def nested(self, *, devices: list[dict]) -> None:
        """What this computer shows of others now, for whoever views it (nested.py)."""
        def taken(device: str) -> None:
            self.link.note("nested_taken", device=device)
        if self.helpers is not None:
            self.helpers.on_nested_taken = taken
            self.helpers.nested_changed(devices)
        elif self.hub is not None:
            from .nested import nested
            nested.on_taken = taken
            nested.changed(devices)

    def end_visit(self, *, visit: str) -> bool:
        return self.hub is not None and self.hub.end(visit)

    # -- another device's screen for a page of this console
    async def end(self, *, token: str, code: str) -> None:
        """The page's window has nothing to show any more; ``code``: what it says instead (desktop-protocol.js)."""
        websocket = self.sockets.get(token)
        if websocket is not None:
            await websocket.close(code=4404, reason=f"code:{code}")

    async def _listen(self, host: str, console_port: int) -> int:
        from starlette.applications import Starlette
        from starlette.routing import WebSocketRoute
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        sock.bind((host, 0))
        port = sock.getsockname()[1]
        names = ("127.0.0.1", "localhost", "[::1]", f"[{host}]" if ":" in host else host)
        self.origins = {f"{name}:{console_port}" for name in names}
        self.hosts = {f"{name}:{port}" for name in names}
        self.server = _console_server(Starlette(routes=[WebSocketRoute("/desktop/ws", self.view),
                                                        WebSocketRoute("/desktop/video", self.video)]))
        self.serving = asyncio.ensure_future(self.server.serve(sockets=[sock]))
        while not self.server.started:
            if self.serving.done():
                self.serving.result()
                raise LinkError("the desktop socket did not start")
            await asyncio.sleep(0.01)
        return port

    async def _accept(self, websocket) -> bool:
        """The console's own page only: a web page elsewhere in the user's browser can reach this port as well."""
        origin = websocket.headers.get("origin")
        if websocket.headers.get("host") not in self.hosts or (origin and origin.split("://", 1)[-1] not in self.origins):
            await websocket.close(code=1008)
            return False
        await websocket.accept(subprotocol="binary" if "binary" in (websocket.scope.get("subprotocols") or []) else None)
        return True

    async def view(self, websocket) -> None:
        """``/desktop/ws?token=&screen=``: one viewer session, for the page the core gave the token to."""
        from .remote import DesktopSession, desktop_close_reason
        if not await self._accept(websocket):
            return
        token = websocket.query_params.get("token", "")
        try:
            opened = await self.link.call("open", OPEN_TIMEOUT_S, token=token)
        except LinkError as exc:
            await websocket.close(code=4404, reason=desktop_close_reason(exc, exc.code or "core"))
            return
        if "close" in opened:
            await websocket.close(code=opened["close"], reason=opened["reason"])
            return
        telemetry = None
        try:
            path = HubPath(**opened["path"])
            self.bridges[token] = opened["bridge"]
            options: dict[str, Any] = {"passive": True}
            if not opened["passive"]:
                screen = websocket.query_params.get("screen", "").strip()  # a monitor of the host (vnc.screen_index)
                index = int(screen) if screen.isascii() and screen.isdigit() and len(screen) <= 2 else None
                target = opened["target"]
                mode = self.lane_mode
                if mode != "off" and TELEMETRY.suppressed(target):
                    log.info("no UDP lane to %s for now (it failed %d sessions in a row)", target, BREAKER_FAILS)
                    mode = "off"
                if self.lane_setting != "off":  # what the session measures, for links_report (lane-metrics/1)
                    telemetry = TELEMETRY.open(target, mode)
                options = {"screen": index if index is not None and index < 64 else None, "lane_mode": mode,
                           "lane_reflectors": self.reflectors, "lane_options": self._lane_options(token, mode),
                           "telemetry": telemetry, "measure": self.lane_setting == "auto",
                           "on_ready": lambda _session: self.link.note("ready", token=token), **self._moves(token, path)}
            session = self.sessions[token] = DesktopSession(path, opened["ticket"], **options)
            self.sockets[token] = websocket
            await session.run(websocket)
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            log.info("the desktop session ended: %s", exc or type(exc).__name__)
            with contextlib.suppress(RuntimeError, OSError):
                await websocket.close(code=4408)
        finally:
            if telemetry is not None:
                TELEMETRY.close(telemetry)
            self.sessions.pop(token, None)
            self.sockets.pop(token, None)
            self.bridges.pop(token, None)
            self.link.note("closed", token=token)

    def _moves(self, token: str, path: HubPath) -> dict:
        """What lets a session go on over another route (resume/1): a new ticket, a new path, and telling the core."""
        if not path.resume:
            return {}

        async def fresh_ticket() -> str:
            return await self.link.call("fresh_ticket", token=token)

        async def redial(failed) -> HubPath | None:
            found = await self.link.call("redial", token=token, direct=not failed.relayed, relay_id=failed.relay_id)
            return HubPath(**found) if found else None

        def moved(now: HubPath) -> None:
            self.link.note("moved", token=token, relayed=now.relayed, relay_id=now.relay_id)
        return {"fresh_ticket": fresh_ticket, "redial": redial, "on_route": moved}

    def _lane_options(self, token: str, mode: str) -> dict:
        async def relay() -> dict | None:
            return await self.link.call("relay_alloc", token=token)
        return {"p2p_udp_fn": lambda: self.bridges.get(token), **({"relay_fn": relay} if mode == "on" else {})}

    def tunnel(self, *, token: str, port: int, bridge: list | None) -> None:
        """The direct tunnel to the session's device opened (``port``) or was lost (0). Open: the session moves
        onto it, and a video lane on a cloud relay's forwarder looks for a direct pair again (relay-udp/1)."""
        session = self.sessions.get(token)
        if session is None:
            return
        self.bridges[token] = bridge
        if port:
            with contextlib.suppress(Exception):
                session.lane_recheck()
            session.request_direct_upgrade(HubPath(port, resume=True))

    async def video(self, websocket) -> None:
        """``/desktop/video?sid=``: the browser's video socket for a session with a video lane (desktop_video.py);
        ``sid`` is the one the session put into the hello the page got (DesktopSession.video_sid)."""
        from . import desktop_video
        if not await self._accept(websocket):
            return
        sid = websocket.query_params.get("sid", "").encode()
        session = next((live for live in self.sessions.values() if hmac.compare_digest(live.video_sid.encode(), sid)), None)
        if session is None:
            await websocket.close(code=4404, reason="code:no_session no live desktop session")
            return
        await desktop_video.serve(websocket, session)

    async def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = self.server.force_exit = True
        if self.clipboard is not None:
            self.clipboard.close()
        if self.helpers is not None:
            await self.helpers.stop()
        if self.hub is not None:
            await self.hub.close()
        if self.serving is not None:
            await self.serving


def main() -> int:
    from .child import run_part
    return run_part(DesktopPart())
