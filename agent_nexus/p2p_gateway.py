"""Gateway side of the P2P tunnels (``p2p/1``): muxi-p2p signaling and reflector.

* ``/p2p/api/v1/tunnel/*`` -- the muxi-p2p-signaling router. Each device's tunnel agent
  registers with its own token (``hub_call p2p_config`` hands it out over the device's
  authenticated link); a revoked or unknown device has none. The client side
  (``/endpoints``, ``/client-token``, ``/punch``) needs a device of this gateway's private
  network (its credential, online, not locked) or the owner.
* ``MUXI-REFLECT/1`` on UDP 45701-45703 and TCP 45711-45712: started the first time a device
  asks for its configuration. ``p2p.reflector_hosts`` lists the public addresses devices
  should use -- the gateway's own IPs, never a CDN in front of it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .federation import RoutingError

log = logging.getLogger(__name__)
FEATURE = "p2p/1"


#: Punch requests per source IP per 30 s (muxi_p2p_signaling's public default is 4).
PUNCH_QUOTA = 30
#: relay-udp/1: allocations one caller may ask a relay for in UDP_ALLOC_WINDOW seconds (the relay itself also
#: caps what one caller holds: udp_relay.PER_OWNER)
UDP_ALLOC_QUOTA = 8
UDP_ALLOC_WINDOW = 30.0
#: target features passed on with a ticket (``remote_ticket``): what the caller's stream depends on
TICKET_FEATURES = ("resume/1",)


class P2PGateway:
    def __init__(self, config: dict, state_dir: Path, *, hub, store, device_credential, owner):
        settings = config.get("p2p") if isinstance(config.get("p2p"), dict) else {}
        self.enabled = settings.get("enabled", True) is not False
        public = urlsplit(str(config.get("public_url") or ""))
        self.public_url = str(config.get("public_url") or "").rstrip("/")
        hosts = settings.get("reflector_hosts")
        self.reflector_hosts = [str(h) for h in hosts] if isinstance(hosts, list) and hosts else \
            ([public.hostname] if public.hostname else [])
        #: explicitly configured reflector addresses: start the reflector with the first device
        self.eager = isinstance(hosts, list) and bool(hosts)
        self.bind = str(settings.get("reflector_bind") or "0.0.0.0")
        self.udp_ports = [int(p) for p in settings.get("udp_ports") or (45701, 45702, 45703)]
        self.tcp_ports = [int(p) for p in settings.get("tcp_ports") or (45711, 45712)]
        self.tunnel_port = int(settings.get("tunnel_port") or 45740)
        self.path = Path(state_dir) / "p2p-tokens.json"
        self.hub, self.store = hub, store
        self.device_credential, self.owner = device_credential, owner
        #: (relay device, caller) -> why no relay ticket, or None; set by build_cloud_app (relay_policy.py)
        self.relay_check = None
        #: device id -> what its owner calls it; set by build_cloud_app
        self.device_name = lambda device_id: device_id
        #: relay device id -> its relay tier (relay_policy.relay_tier: "cloud" / "home"); set by build_cloud_app
        self.relay_tier_of = None
        self._lock = threading.Lock()
        self._reflector = None
        self._reflector_lock = asyncio.Lock()
        #: (caller, relay) -> when its recent relay_udp_alloc calls were (UDP_ALLOC_QUOTA)
        self._udp_allocs: dict[tuple[str, str], list[float]] = {}

    # -- per-device tunnel tokens
    def _tokens(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def token_for(self, agent_id: str) -> str:
        with self._lock:
            tokens = self._tokens()
            token = tokens.get(agent_id)
            if not isinstance(token, str):
                token = tokens[agent_id] = secrets.token_urlsafe(32)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.path.with_suffix(".tmp")
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(tokens, handle)
                temporary.replace(self.path)
            return token

    def secret_for(self, server_id: str) -> str | None:
        """The signaling's secret_provider: only devices that are not revoked."""
        row = self.store.device(server_id) if self.store is not None else None
        if row is not None and row.get("revoked_at"):
            return None
        return self._tokens().get(server_id)

    # -- who may use the client side
    async def guard(self, request, server_id: str) -> None:
        from fastapi import HTTPException

        agent_id = request.headers.get("x-anx-device", "")
        header = request.headers.get("authorization", "")
        if agent_id and header.startswith("Bearer "):
            if not self.device_credential(agent_id, header.removeprefix("Bearer ")):
                raise HTTPException(status_code=401, detail="unknown device credential")
            peer = self.hub.peers.get(agent_id)
            if peer is None:
                raise HTTPException(status_code=401, detail="only a connected device may connect")
            if getattr(peer, "locked", False):
                raise HTTPException(status_code=423, detail="这台设备已锁定，解锁后才能操作其他设备")
            return
        if await self.owner(request) is None:
            raise HTTPException(status_code=401, detail="sign in or use a device credential")

    def app(self):
        from fastapi import FastAPI
        from muxi_p2p_signaling import configure, router

        # Callers are devices the guard authenticated, often several behind one office NAT:
        # a higher punch quota than the public default (4 per 30 s per IP).
        configure(secret_provider=self.secret_for, access_guard=self.guard, diagnostics=False, relay_host="",
                  punch_quota=PUNCH_QUOTA)
        app = FastAPI(title="Agent Nexus P2P signaling", docs_url=None, redoc_url=None, openapi_url=None)
        app.include_router(router)
        return app

    # -- reflector
    async def ensure_reflector(self) -> None:
        if self._reflector is not None or not self.enabled:
            return
        async with self._reflector_lock:
            if self._reflector is not None:
                return
            from muxi_p2p_signaling.reflector import Reflector
            self._reflector = await Reflector(self.bind, self.udp_ports, self.tcp_ports,
                                              addresses=self.reflector_hosts).start()
            log.info("p2p reflector listening: %s", self._reflector.bound)

    async def close(self) -> None:
        if self._reflector is not None:
            await self._reflector.stop()
            self._reflector = None

    @staticmethod
    def device_ip(agent_id: str) -> str | None:
        """The public IPv4 the device's tunnel agent reported (its punch candidates; not the
        address its gateway link comes from, which can be a proxy or a VPN exit)."""
        import ipaddress
        try:
            from muxi_p2p_signaling.tunnel_registry import _registrations
        except ImportError:
            return None
        registration = _registrations.get(agent_id)
        if registration is None:
            return None
        for raw in list(getattr(registration, "udp_candidates", []) or []):
            if raw.startswith(("n:", "t:", "te:")):
                continue
            text = raw[2:] if raw.startswith("a:") else raw
            host = text.rpartition(":")[0].strip("[]")
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                continue
            if address.version == 4 and address.is_global:
                return str(address)
        return None

    # -- hub_call ops
    async def device_config(self, agent_id: str) -> dict:
        if not self.enabled:
            raise RoutingError("p2p is disabled on this gateway")
        await self.ensure_reflector()
        return {"control_plane": f"{self.public_url}/p2p", "server_id": agent_id, "token": self.token_for(agent_id),
                "reflectors": self.reflector_hosts, "tunnel_port": self.tunnel_port}

    async def ticket(self, caller, args: dict) -> dict:
        """``remote_ticket``: a one-time ticket from the target device for the caller's stream."""
        if getattr(caller, "locked", False):
            raise RoutingError("locked: 这台设备已锁定，解锁后才能操作其他设备")
        target_id = str(args.get("device_id") or "")
        service = str(args.get("service") or "")
        peer = self.hub.peer(target_id)
        if service == "relay" and self.relay_check is not None:
            # only through a device that relays now, and serves this caller (relay_policy.py)
            refused = self.relay_check(target_id, caller.agent_id)
            if refused:
                raise RoutingError(refused)
        from .remote_hub import FEATURE as HUB
        if HUB not in getattr(peer, "features", ()):
            raise RoutingError("unsupported: 对方客户端版本不支持直连（需要 0.5.0 以上）")
        from .features import PASSIVE_DESKTOP, PASSIVE_SERVICE
        passive = service == PASSIVE_SERVICE
        version = getattr(peer, "anx_version", None)
        if passive and (not version or args.get("target_version") != version
                        or PASSIVE_DESKTOP not in peer.features or self.hub.peer(caller.agent_id) is not caller
                        or args.get("target_generation") != peer.passive_generation):
            raise RoutingError("passive desktop unavailable")
        result = await peer.call("remote_ticket", {"service": service, "from": caller.agent_id,
                                                   "from_name": self.device_name(caller.agent_id)})
        if passive and (self.hub.peer(target_id) is not peer or self.hub.peer(caller.agent_id) is not caller
                        or not isinstance(result, dict) or result.get("service") != PASSIVE_SERVICE):
            raise RoutingError("passive desktop generation changed")
        if not isinstance(result, dict) or "ticket" not in result:
            raise RoutingError(str((result or {}).get("error") or "the device gave no ticket"))
        # the target's stream features (resume/1: end-to-end on direct streams, resumable sessions), so the
        # caller need not look them up; an older caller ignores the key
        features = sorted(f for f in getattr(peer, "features", ()) if f in TICKET_FEATURES)
        return {"ticket": result["ticket"], "server_id": target_id, "expires_in": result.get("expires_in"),
                "features": features,
                **({"passive_desktop_version": version, "passive_generation": peer.passive_generation} if passive else {})}

    # -- relay-udp/1: an allocation on a cloud relay's UDP forwarder for the lane (udp_relay.py)
    def scope_ips(self, peer) -> list[str]:
        """The addresses the gateway knows a device by: the public IPv4 its tunnel agent registered (where its
        UDP comes from) and the address of its gateway link, when that is a public one (not a proxy's)."""
        import ipaddress
        found = []
        ip = self.device_ip(peer.agent_id)
        if ip:
            found.append(ip)
        client = getattr(getattr(peer, "socket", None), "client", None)
        host = getattr(client, "host", None)
        try:
            address = ipaddress.ip_address(host) if isinstance(host, str) else None
        except ValueError:
            address = None
        if address is not None and address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address is not None and address.is_global and str(address) not in found:
            found.append(str(address))
        return found

    def _udp_quota(self, caller_id: str, relay_id: str) -> None:
        """One more relay_udp_alloc from ``caller_id`` on ``relay_id``, or RoutingError over UDP_ALLOC_QUOTA."""
        import time
        now = time.monotonic()
        for key in [k for k, v in self._udp_allocs.items() if not v or now - v[-1] >= UDP_ALLOC_WINDOW]:
            del self._udp_allocs[key]
        recent = [t for t in self._udp_allocs.get((caller_id, relay_id), []) if now - t < UDP_ALLOC_WINDOW]
        if len(recent) >= UDP_ALLOC_QUOTA:
            raise RoutingError("busy: 这台设备申请 UDP 转发太频繁，稍后再试")
        recent.append(now)
        self._udp_allocs[(caller_id, relay_id)] = recent

    async def udp_alloc(self, caller, args: dict) -> dict:
        """``hub_call relay_udp_alloc {relay_id, device_id}``: the caller (a viewer core) wants its lane to
        ``device_id`` able to go through ``relay_id``'s UDP forwarder. The relay policy applies as for a relay
        ticket; the allocation is scoped to the two devices' known addresses (no open proxy) and made over the
        relay's live link to this gateway (``relay_udp_alloc`` on the relay): ``{ip, port, key, ttl}``."""
        from .relay_policy import CLOUD, udp_address
        if getattr(caller, "locked", False):
            raise RoutingError("locked: 这台设备已锁定，解锁后才能操作其他设备")
        relay_id = str(args.get("relay_id") or "")
        target_id = str(args.get("device_id") or "")
        if not relay_id or not target_id or caller.agent_id in (relay_id, target_id) or relay_id == target_id:
            raise RoutingError("relay_udp_alloc needs another device as relay_id and as device_id")
        relay = self.hub.peers.get(relay_id)
        target = self.hub.peers.get(target_id)
        if relay is None or target is None:
            raise RoutingError("offline: 中转设备或对方不在线")
        if self.relay_check is not None:
            refused = self.relay_check(relay_id, caller.agent_id)
            if refused:
                raise RoutingError(refused)
        if udp_address(relay) is None or (self.relay_tier_of is not None and self.relay_tier_of(relay_id) != CLOUD):
            raise RoutingError("no_udp: 这台中转设备没有 UDP 转发")
        scope = {"viewer": self.scope_ips(caller), "host": self.scope_ips(target)}
        if not scope["viewer"] or not scope["host"]:
            raise RoutingError("no_scope: 网关不知道两端的公网地址")
        self._udp_quota(caller.agent_id, relay_id)
        result = await relay.call("relay_udp_alloc", {"scope": scope, "ttl": 30, "owner": caller.agent_id})
        if not isinstance(result, dict) or not all(k in result for k in ("ip", "port", "key")):
            raise RoutingError(str((result or {}).get("error") if isinstance(result, dict) else "")
                               or "the relay gave no allocation")
        return {"ip": result["ip"], "port": result["port"], "key": result["key"], "ttl": result.get("ttl", 30),
                "relay_id": relay_id}
