"""The core's side of the remote desktop process (desktop_part.py): it starts it, gives a page of the console the
token its socket needs, and answers what a session asks for on its way -- a route, a ticket, a relay.

What only the core knows (the gateway link, the lock, the tunnels) comes from the console (web.build_app), which
sets the five functions below. Nothing here waits for a picture and no picture passes through.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .child import Child, LinkError
from .features import PASSIVE_SERVICE
from .federation import RoutingError
from .file_transfer import bulk_pacer
from .lock import LockError
from .remote import RemoteError, desktop_close_reason
from .remote_hub import Path as HubPath
from .remote_hub import hello, set_tcp_nodelay, splice

log = logging.getLogger(__name__)
#: a page opens its socket right after it was given the token (it loads its viewer in between)
OFFER_TTL_S = 60.0
#: a server desktop's page asks for something at least this often while it is looked at
PAGE_S = 60.0
#: the services another device's streams may name that end in that process, not in the core
SERVICES = ("desktop", PASSIVE_SERVICE, "resume")


@dataclass(eq=False)
class Viewing:
    """One page of this console on another device's desktop, from the token it is given to the end of its session."""
    device_id: str
    passive: bool = False
    #: the gateway connection the page was opened on, when it named one (web.page_binding)
    binding: str | None = None
    until: float = field(default_factory=lambda: time.monotonic() + OFFER_TTL_S)
    #: how the session reaches the device now; None: its socket is not open yet
    path: HubPath | None = None
    #: keeps the tunnel it uses from being closed as idle
    holding: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)

    @property
    def target(self) -> str:
        return (self.path.target if self.path is not None else "") or self.device_id


class DesktopProcess:
    #: ``connect(viewing)``: (path, ticket) for its session; raises what the page should be told
    connect: Callable[[Viewing], Awaitable[tuple[HubPath, str]]]
    #: ``fresh_ticket(viewing)``: another ticket for the same session, for a move to another path
    fresh_ticket: Callable[[Viewing], Awaitable[str]]
    #: ``redial(viewing, direct, relay_id)``: a new path after a drop of the direct tunnel, or of that relay
    redial: Callable[[Viewing, bool, str], Awaitable[HubPath | None]]
    #: ``relay_alloc(target)``: an allocation on a cloud relay's UDP forwarder, or None
    relay_alloc: Callable[[str], Awaitable[dict | None]]
    #: ``direct_now(device id)``: the session is on the direct tunnel now
    direct_now: Callable[[str], None]

    def __init__(self, root: Path, *, name: str, service: str | None, host: str, console_port: int,
                 lane: Callable[[], dict], connector: Callable[[], Any], routes_changed: Callable[[], None],
                 stderr: Path | None = None):
        self.service = service
        self.lane = lane
        self.connector = connector
        #: called when :attr:`ports` or :attr:`media` changed: the tunnel agent has to know (p2p.AgentSidecar.route)
        self.routes_changed = routes_changed
        self.viewings: dict[str, Viewing] = {}
        #: service -> the loopback port its streams go to, and the UDP ports that take the tunnel's media packets
        self.ports: dict[str, int] = {}
        self.media: list[int] = []
        #: how many viewers this computer's screen has now, per service (the console shares the remote hub's
        #: ``active`` for it, which the automatic update waits for)
        self.hosting: dict[str, int] = {}
        #: and who they are (RemoteHub.visits); ``on_visits`` is called when that changed
        self.visits: list[dict] = []
        self.on_visits: Callable[[], None] = lambda: None
        #: server desktops open here: device id -> when its page asked for something last
        self.pages: dict[str, float] = {}
        self.nested: list[dict] = []
        self.child = Child("__desktop", {
            "open": self._open, "fresh_ticket": self._fresh_ticket, "redial": self._redial,
            "relay_alloc": self._relay_alloc, "ready": self._ready, "moved": self._moved, "closed": self._closed,
            "media": self._media, "busy": self._busy, "nested_taken": self._nested_taken,
        }, lambda: {"root": str(root), "name": name, "service": service, "host": host, "console_port": console_port,
                    "lane": lane()}, on_up=self._up, on_down=self._down, stderr=stderr)

    # -- the process
    def begin(self) -> None:
        self.child.begin()

    async def stop(self) -> None:
        await self.child.stop()

    def _up(self, info: dict) -> None:
        self.ports = dict.fromkeys(SERVICES, info["hub"]) if info.get("hub") else {}
        self.routes_changed()

    def _down(self) -> None:
        for token in list(self.viewings):
            self._closed(token)
        self.ports, self.media = {}, []
        self._busy(0, {}, [])
        self.nested = []
        self.routes_changed()

    def lane_changed(self) -> None:
        self.child.note("lane", **self.lane())

    async def report(self) -> dict:
        """The lanes' measurements for ``links_report``; none while no desktop was ever opened."""
        return await self.child.call("report") if self.child.running else {}

    def _media(self, ports: list[int]) -> None:
        self.media = [int(port) for port in ports]
        self.routes_changed()

    def _busy(self, desktops: int, hosting: dict[str, int], visits: list[dict]) -> None:
        bulk_pacer.elsewhere = desktops
        for service in ("desktop", PASSIVE_SERVICE):
            self.hosting[service] = hosting.get(service, 0)
        if visits != self.visits:
            self.visits = visits
            self.on_visits()

    # -- this computer's screen for another device
    async def ticket(self, params: dict) -> dict:
        """``remote_ticket`` from the gateway for a desktop."""
        if self.service is None:
            return {"error": "this device does not offer desktop"}
        await self.child.up()
        return await self.child.call("ticket", params=params)

    async def end_visit(self, visit: str) -> bool:
        """Show a viewer of this computer's screen out (:attr:`visits`)."""
        return self.child.running and await self.child.call("end_visit", visit=visit)

    # -- a desktop in the desktop (nested.py): whoever views this screen hears what is open on it
    def looked_at(self, device_id: str) -> None:
        """The page of ``device_id``'s server desktop asked for something."""
        new = device_id not in self.pages
        self.pages[device_id] = time.monotonic()
        if new:
            self._tell_nested()
            asyncio.get_running_loop().call_later(PAGE_S, self._pages_left)

    def _pages_left(self) -> None:
        now = time.monotonic()
        self.pages = {device: at for device, at in self.pages.items() if now - at < PAGE_S}
        self._tell_nested()
        if self.pages:
            asyncio.get_running_loop().call_later(PAGE_S / 4, self._pages_left)

    def _tell_nested(self) -> None:
        open_now = {device: "server" for device in self.pages}
        open_now.update({viewing.target: "desktop" for viewing in self.viewings.values() if viewing.path is not None and not viewing.passive})
        devices = [{"id": device, "kind": kind} for device, kind in open_now.items()]
        if devices != self.nested and self.child.running:
            self.nested = devices
            self.child.note("nested", devices=devices)

    def _nested_taken(self, device: str) -> None:
        for token, viewing in self.viewings.items():
            if viewing.path is not None and not viewing.passive and viewing.target == device:
                self.child.note("end", token=token, code="taken")

    async def clip(self, do: str, **args) -> Any:
        """The clipboard of whoever is at this computer (desktop_clipboard.LoginClipboard)."""
        await self.child.up()
        answer = await self.child.call("clip", do=do, args=args)
        if "ok" not in answer:
            raise LinkError(answer.get("error") or "剪贴板没有回应")
        return answer["ok"]

    async def serve(self, request: dict, reader, writer) -> None:
        """The ``desktop`` service for a stream that ends in the core (an independent network's, peer_streams.py)."""
        issued = await self.ticket({"service": "desktop"})
        if "ticket" not in issued:
            raise ConnectionError(issued.get("error"))
        ours, theirs = await asyncio.open_connection("127.0.0.1", self.ports["desktop"])
        set_tcp_nodelay(theirs)
        theirs.write(hello("desktop", issued["ticket"], **request))
        await splice(reader, writer, ours, theirs)

    # -- another device's screen for a page of this console
    async def offer(self, viewing: Viewing) -> dict:
        """Where the page opens its socket: ``{"port", "token"}``."""
        info = await self.child.up()
        now = time.monotonic()
        for token, other in list(self.viewings.items()):
            if other.path is None and other.until < now:
                del self.viewings[token]
        token = secrets.token_urlsafe(24)
        self.viewings[token] = viewing
        return {"port": info["socket"], "token": token}

    def paths(self, device_id: str) -> list[HubPath]:
        """How the sessions to a device reach it now."""
        return [viewing.path for viewing in self.viewings.values() if viewing.path is not None and viewing.target == device_id]

    def tunnel_changed(self, target: str) -> None:
        """The direct tunnel to ``target`` opened or was lost (p2p.Connector.on_change): its sessions hear it."""
        for token, viewing in self.viewings.items():
            if viewing.path is not None and viewing.target == target:
                self.child.note("tunnel", token=token, **self._tunnel(target))

    def _tunnel(self, target: str) -> dict:
        """The direct tunnel to ``target`` now: its loopback port and its datagram bridge
        (p2p.Connector.udp_bridge_for). None, or only a TCP hole (a relay carries the picture better): port 0."""
        connector = self.connector()
        link = connector.links.get(target) if connector is not None else None
        if link is None or not link.alive or link.tcp:
            return {"port": 0, "bridge": None}
        return {"port": link.port, "bridge": connector.udp_bridge_for(target)}

    async def _open(self, token: str) -> dict:
        viewing = self.viewings.get(token)
        if viewing is None or viewing.path is not None or viewing.until < time.monotonic():
            return {"close": 4404, "reason": "code:no_session no such desktop session"}
        viewing.until = float("-inf")  # one socket only
        try:
            path, ticket = await self.connect(viewing)
        # The reason is cut by UTF-8 bytes (a close reason is at most 123; Chinese is 3 bytes a character, and a
        # longer one fails the close -- the viewer would see 1006 and no reason) and carries the error's code, so the
        # viewer tells these passing local failures from a host's refusal (desktop-protocol.js closeOutcome).
        except LockError as exc:
            refused = {"close": 4423, "reason": desktop_close_reason(exc.message)}
        except RemoteError as exc:
            refused = {"close": 4404, "reason": desktop_close_reason(exc.message, exc.code)}
        except RoutingError as exc:
            refused = {"close": 4404, "reason": desktop_close_reason(exc, "routing")}
        else:
            if self.viewings.get(token) is not viewing:
                raise LinkError("the page is gone")
            viewing.path = path
            connector = self.connector()
            if connector is not None:
                viewing.holding.enter_context(connector.hold(viewing.device_id))
            self._tell_nested()
            return {"path": asdict(path), "ticket": ticket, "target": viewing.target, "passive": viewing.passive,
                    "bridge": self._tunnel(viewing.target)["bridge"]}
        self.viewings.pop(token, None)
        return refused

    def _live(self, token: str) -> Viewing:
        viewing = self.viewings.get(token)
        if viewing is None or viewing.path is None:
            raise LinkError("no such desktop session", code="no_session")
        return viewing

    async def _fresh_ticket(self, token: str) -> str:
        return await self.fresh_ticket(self._live(token))

    async def _redial(self, token: str, direct: bool, relay_id: str) -> dict | None:
        path = await self.redial(self._live(token), direct, relay_id)
        return asdict(path) if path is not None else None

    async def _relay_alloc(self, token: str) -> dict | None:
        return await self.relay_alloc(self._live(token).target)

    def _ready(self, token: str) -> None:
        """A session is up. The punch may have settled while a relay carried it there: nobody else tells it."""
        viewing = self._live(token)
        if viewing.path.relayed:
            self.child.note("tunnel", token=token, **self._tunnel(viewing.target))

    def _moved(self, token: str, relayed: bool, relay_id: str) -> None:
        viewing = self._live(token)
        viewing.path = HubPath(0, relay_ticket="used" if relayed else "", target=viewing.target, resume=True, relay_id=relay_id)
        if not relayed:
            self.direct_now(viewing.device_id)

    def _closed(self, token: str) -> None:
        viewing = self.viewings.pop(token, None)
        if viewing is not None:
            viewing.holding.close()
            self._tell_nested()
