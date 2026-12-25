"""Private console controls for peer/1, independent of the legacy cloud link."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__, network_mode, peer_trust as trust
from .local_mcp import BODY_MAX, _headers, is_loopback
from .peer_relay import Relay, RelayClient
from .peer_transport import LocalTools, PeerService

log = logging.getLogger(__name__)
PEER_MCP = "/mcp/peers"
EMPTY = {"enabled": False, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}


def transport_config(raw: dict, prior: dict) -> dict:
    """Validate before touching listeners, and retain undisclosed tokens only for the same URL."""
    enabled, host, port = raw.get("enabled"), raw.get("bind"), raw.get("port")
    if type(enabled) is not bool or not isinstance(host, str) or type(port) is not int or not 0 <= port <= 65535:
        raise trust.PeerError("无效的独立组网配置")
    host = str(ipaddress.ip_address(host))
    direct = trust._contacts(raw.get("contacts"))
    if any(not item.startswith("anx+tls://") for item in direct):
        raise trust.PeerError("直连地址须以 anx+tls:// 开头")
    if not port and direct:
        raise trust.PeerError("发布直连地址前请指定本机监听端口")
    relays = raw.get("relays")
    if not isinstance(relays, dict) or len(relays) + len(direct) > trust.MAX_CONTACTS:
        raise trust.PeerError("中转列表无效或地址过多")
    tokens = {}
    for endpoint, token in relays.items():
        url = urlsplit(trust._contacts([endpoint])[0])
        if url.scheme != "wss" or url.path != "/peer/relay":
            raise trust.PeerError("中转地址必须使用 wss 和 /peer/relay")
        tokens[endpoint] = Relay._token(token or prior["relays"].get(endpoint))
    return {"enabled": enabled, "bind": host, "port": port, "contacts": direct, "relays": tokens,
            **({"detached": True} if not enabled and raw.get("detached") is True else {})}


class PeerRuntime:
    def __init__(self, root: Path, local_mcp, lock):
        self.root = Path(root)
        self.file = self.root / ".anx" / "peer-transport.json"
        self.store = trust.PeerStore(root)
        self.local_mcp, self.lock = local_mcp, lock
        from .peer_prompts import PeerPrompts
        self.prompts = PeerPrompts(self, root)
        self.config = EMPTY.copy()
        self.service = None
        self.agents = None
        self.remote = None
        self.ports = None
        self.port_watch = None
        self.epoch = None
        self.device_id = None
        self.listener = None
        self.sync = None
        self.announce_soon = asyncio.Event()
        self.edit = asyncio.Lock()
        self.error = None

    @property
    def contacts(self):
        return [*self.config["contacts"], *self.config["relays"]]

    async def boot(self):
        try:
            with self.file.open("rb") as f:
                raw = f.read(32769)
            if len(raw) > 32768:
                raise trust.PeerError("transport configuration is too large")
            cfg = transport_config(trust.load_json(raw), EMPTY)
            await self.prepare(cfg)
            if self.service:
                self.announce_soon.set()
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            self.error = "无法启动独立组网监听，请检查配置和本机端口"
            log.warning("peer network startup failed (legacy gateway unchanged)")

    async def prepare(self, cfg):
        self.config = cfg
        self.error = None
        if not cfg["enabled"]:
            return
        relay = RelayClient(self.store, cfg["relays"]) if cfg["relays"] else None
        service = PeerService(self.store, LocalTools(self.local_mcp), locked=lambda: self.lock.locked,
                              contacts=lambda: self.contacts, relay=relay, remote=self.remote, agents=self.agents, prompts=self.prompts)
        self.device_id = trust.peer_id(await asyncio.to_thread(self.store.identity))
        self.listener = await service.start(cfg["bind"], cfg["port"])
        try:
            if relay:
                # When directly reachable on a wildcard bind, relay still feeds one local socket.
                address = ipaddress.ip_address(self.listener[0])
                localhost = "::1" if address.version == 6 else "127.0.0.1"
                relay.start((localhost if address.is_unspecified else str(address), self.listener[1]))
            self.service = service
            self.epoch = secrets.token_hex(16)
            if self.ports:
                self.port_watch = asyncio.create_task(self.ports.watch())
            self.sync = asyncio.create_task(self._announce(service))
        except BaseException:
            if relay:
                await relay.stop()
            await service.stop()
            self.listener = None
            raise

    async def stop(self):
        self.epoch = None
        self.announce_soon.clear()
        if self.ports:
            self.ports.clear()
        if self.port_watch:
            self.port_watch.cancel()
            await asyncio.gather(self.port_watch, return_exceptions=True)
            self.port_watch = None
        if self.sync:
            self.sync.cancel()
            await asyncio.gather(self.sync, return_exceptions=True)
            self.sync = None
        service, self.service = self.service, None
        self.listener = None
        if service:
            if service.relay:
                await service.relay.stop()
            await service.stop()

    async def _announce(self, service):
        # Mutually authenticated, bounded contact refresh. No broadcasts to a
        # public directory, scanning, or periodic tool calls. Signalled route
        # registration/reconnect is owned by the replaceable relay separately.
        slots = asyncio.Semaphore(4)
        while True:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.announce_soon.wait(), 45 if self.contacts else 120)
            self.announce_soon.clear()
            if self.lock.locked:
                continue

            async def refresh(net, peer):
                async with slots:
                    with suppress(trust.PeerError):
                        await service.refresh_contact(net, peer)

            try:
                status = await asyncio.to_thread(self.store.status)
                todos = [(net["id"], p["id"]) for net in status["networks"] for p in net["peers"] if not p["revoked"]]
                await asyncio.gather(*(refresh(net, peer) for net, peer in todos))
            except (trust.PeerError, OSError):
                continue

    async def save(self, body):
        async with self.edit:
            self.lock.require_unlocked()
            cfg = transport_config({**body, "detached": body.get("enabled") is False}, self.config)
            await self._save_config(cfg)

    async def ensure_private_transport(self):
        """Wizard opt-in may start loopback only; preserve existing relay credentials."""
        async with self.edit:
            self.lock.require_unlocked()
            if self.service is not None:
                return
            if self.error or not ipaddress.ip_address(self.config["bind"]).is_loopback:
                raise trust.PeerError("现有设备网络监听不可用，请联系管理员检查")
            active = {k: v for k, v in self.config.items() if k != "detached"}
            await self._save_config({**active, "enabled": True})

    async def _save_config(self, cfg):
        previous = self.config
        await self.stop()
        try:
            await self.prepare(cfg)
            await asyncio.to_thread(trust._replace, self.file, trust._json(cfg))
            # Announce changed endpoints only after the new listener and durable
            # config are ready. The normal authenticated, bounded refresh is reused.
            changed_contacts = self.contacts != [*previous["contacts"], *previous["relays"]]
            if self.service and (not previous["enabled"] or changed_contacts):
                self.announce_soon.set()
        except BaseException:
            await self.stop()
            try:
                await self.prepare(previous)
            except Exception:
                self.error = "无法恢复先前的独立组网监听，请检查端口"
            raise

    def _private(self, request):
        return (is_loopback(self.local_mcp.cfg.host) and request.client is not None and is_loopback(request.client.host))

    @staticmethod
    def response(data, status=200):
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    async def admin(self, request: Request):
        if not self._private(request):
            return self.response({"error": "只能在本机配置独立组网"}, 403)
        from .lock import LockError
        try:
            if request.method == "GET":
                cfg = {k: v for k, v in self.config.items() if k != "relays"}
                cfg["relays"] = sorted(self.config["relays"])
                status = await asyncio.to_thread(self.store.status)
                models = await asyncio.to_thread(self.agents.models.all_local) if self.agents and hasattr(self.agents, "models") and not self.lock.locked else []
                mode = await asyncio.to_thread(network_mode.mode, self.root, networks=status["networks"])
                return self.response({**status, "network_mode": mode, "local_models": models, "transport": cfg, "listener": self.listener,
                                      "locked": self.lock.locked, "error": self.error, "port_scope": self.epoch if self.ports else None})
            op = request.path_params["op"]
            if op != "inspect":
                self.lock.require_unlocked()
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 32768:
                    return self.response({"error": "请求过大"}, 413)
            body = trust.load_json(raw)
            if op in ("settings", "create", "join", "leave"):
                with network_mode.change(self.root):
                    return self.response(await self.change_membership(op, body))
            if op == "inspect":
                return self.response(trust.inspect_invite(body.get("invite")))
            if op == "invite":
                if not self.service or not self.contacts:
                    raise trust.PeerError("请先开启监听并配置可联系地址")
                code = await asyncio.to_thread(self.store.invite, body.get("network"), self.contacts,
                                               can_invite=body.get("can_invite", False), preview=True,
                                               device_name=body.get("device_name", ""), share_devices=body.get("share_devices", False))
                return self.response({"invite": code})
            if op in ("models-share", "models-grant") and self.agents:
                peer = body.get("peer") if op == "models-grant" else None
                if op == "models-grant" and not isinstance(peer, str):
                    raise trust.PeerError("请选择配对设备")
                await self.agents.models.configure(body.get("network"), body.get("models"), peer)
                return self.response({"ok": True})
            if op in ("grant", "revoke"):
                net, peer = body.get("network"), body.get("peer")
                if not isinstance(peer, str):
                    raise trust.PeerError("invalid peer identity")
                if op == "grant":
                    await asyncio.to_thread(self.store.grant, net, peer, body.get("services"))
                else:
                    await asyncio.to_thread(self.store.revoke, net, peer)
                    if self.ports:
                        self.ports.revoke_peer(net, peer)
                return self.response({"ok": True})
            if op == "contact":
                if self.service is None:
                    raise trust.PeerError("请先开启独立组网")
                await self.service.refresh_contact(body.get("network"), body.get("peer"))
                return self.response({"ok": True})
            if op == "call":
                return self.response(await self.require_service().call(body.get("network"), body.get("peer"),
                                                                      body.get("service")))
            return self.response({"error": "未知操作"}, 404)
        except LockError:
            return self.response({"error": "请先解锁本机"}, 423)
        except (network_mode.NetworkModeError, trust.PeerError) as exc:
            return self.response({"error": str(exc)}, 409)
        except (ValueError, OSError):
            return self.response({"error": "独立组网操作未完成，检查端口和地址配置"}, 400)

    async def change_membership(self, op, body):
        disabling = op == "leave" or (op == "settings" and body.get("enabled") is False)
        if not disabling:
            from .join import joined

            if joined(self.root):
                raise trust.PeerError("请先退出网关，再创建或加入设备网络")
        if op == "settings":
            await self.save(body)
            return {"ok": True}
        if op == "leave":
            async with self.edit:
                self.lock.require_unlocked()
                if self.config.get("detached") is not True or self.service is not None:
                    await self._save_config({**self.config, "enabled": False, "detached": True})
            return {"ok": True}
        if op == "create":
            name = body.get("name")
            if body.get("start_transport") is True:
                trust._name(name)
                await self.ensure_private_transport()
            elif self.config.get("detached") is True:
                raise trust.PeerError("设备网络已断开，请先启用设备网络")
            return {"network": await asyncio.to_thread(self.store.create, name)}
        invite = body.get("invite")
        if self.service is None and body.get("start_transport") is True:
            # Validate before starting a listener; join() still validates and authenticates.
            trust.inspect_invite(invite, now=int(self.store.clock()))
            await self.ensure_private_transport()
        return {"network": await self.require_service().join(invite)}

    def require_service(self):
        if self.service is None:
            raise trust.PeerError("独立组网未开启")
        return self.service

    async def mcp(self, request: Request):
        refused = self.local_mcp.guard(request.scope, _headers(request.scope))
        if refused:
            status, reason, headers = refused
            return JSONResponse({"error": reason}, status_code=status, headers=headers)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > min(32768, BODY_MAX):
                return self.response({"error": "request too large"}, 413)
        try:
            event = trust.load_json(raw)
        except trust.PeerError:
            return self.response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        rpc_id, method = event.get("id"), event.get("method")
        if event.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return self.response({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}, 400)
        if rpc_id is None:
            from starlette.responses import Response
            return Response(status_code=202)
        params = event.get("params") or {}
        handle = request.path_params.get("handle")
        head = {"jsonrpc": "2.0", "id": rpc_id}
        if not isinstance(params, dict):
            return self.response({**head, "error": {"code": -32602, "message": "Invalid params"}})
        if method == "initialize":
            supported = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
            proposed = params.get("protocolVersion")
            result = {"protocolVersion": proposed if isinstance(proposed, str) and proposed in supported else "2025-11-25",
                      "serverInfo": {"name": "Agent Nexus Peer", "version": __version__}, "capabilities": {"tools": {}}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            if handle is not None:
                result = {"tools": self.agents.list_tools(handle) if self.agents else []}
            else:
                result = {"tools": peer_tools() if self.service and not self.lock.locked else []}
        elif method == "tools/call":
            try:
                if self.lock.locked:
                    raise trust.PeerError("请先解锁本机")
                if handle is not None:
                    if not self.agents:
                        raise trust.PeerError("peer session unavailable")
                    result = await self.agents.mcp_call(handle, params.get("name"), params.get("arguments") or {})
                elif params.get("name") == "peer_list":
                    status = await asyncio.to_thread(self.store.status)
                    result = {"content": [{"type": "text", "text": trust._json(status).decode()}],
                              "structuredContent": status}
                elif params.get("name") == "peer_call":
                    args = params.get("arguments") or {}
                    result = await self.require_service().call(args["network"], args["device"], args["service"])
                else:
                    raise trust.PeerError("unsupported peer tool")
            except (trust.PeerError, OSError, TypeError, KeyError) as exc:
                text = str(exc) if isinstance(exc, trust.PeerError) else "无法调用独立组网设备"
                result = {"isError": True, "content": [{"type": "text", "text": text}]}
        else:
            return self.response({**head, "error": {"code": -32601, "message": "Method not found"}})
        return self.response({**head, "result": result})


def peer_tools():
    return [
        {"name": "peer_list", "description": "List paired Agent Nexus peers (independent of any cloud gateway).",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "peer_call", "description": "Call an explicitly granted read-only tool on a paired device.",
         "inputSchema": {"type": "object", "properties": {
             "network": {"type": "string"}, "device": {"type": "string"},
             "service": {"type": "string", "enum": sorted(trust.MCP_SERVICES)}},
             "required": ["network", "device", "service"], "additionalProperties": False}},
    ]
