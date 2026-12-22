"""Owner-only management of the established loopback port lease over peer TLS.

Uses a separate in-memory lease table per network and transport epoch. Neither a
membership, a central-gateway grant nor a relay grants access to a local port.
"""
from __future__ import annotations

import asyncio
import time

from . import peer_trust as trust
from .port_mapping import PortMaps, PortError, port_number


class PeerPorts:
    def __init__(self, runtime, protected):
        self.runtime, self.protected = runtime, protected
        self.networks = {}
        self.lock_checked, self.locked = -1.0, True

    def context(self):
        r = self.runtime
        if r.service is None or not r.epoch:
            return None
        now = time.monotonic()
        if self.lock_checked < 0 or now - self.lock_checked >= 0.25:
            self.locked, self.lock_checked = r.lock.locked, now
        return None if self.locked else (r.epoch, r.device_id)

    def group(self, network):
        if network not in self.networks:
            async def dial(peer, context):
                if self.context() != context:
                    raise PortError("独立组网连接已变化", "peer_changed")
                service = self.runtime.require_service()
                reader, writer = await service.stream(network, peer, "ports", {})
                if self.context() != context:
                    writer.close()
                    raise PortError("独立组网连接已变化", "peer_changed")
                return reader, writer

            self.networks[network] = PortMaps(self.context, dial, self.protected)
        return self.networks[network]

    def permits_peer(self, network, caller):
        # Do not allocate a table on input from the network.
        group = self.networks.get(network)
        return bool(group and group.permits_peer(trust.peer_id(caller)))

    async def serve(self, network, caller, reader, writer):
        group = self.networks.get(network)
        if not group:
            raise trust.PeerError("无此端口授权")
        await group.serve(trust.peer_id(caller), reader, writer)

    def revoke_peer(self, network, peer):
        group = self.networks.get(network)
        if not group:
            return
        for gid, grant in tuple(group.grants.items()):
            if grant.peer == peer:
                group.revoke(gid)
        for mid, mapping in tuple(group.mappings.items()):
            if mapping.peer == peer:
                group.stop(mid)

    def clear(self):
        self.lock_checked, self.locked = -1.0, True
        for group in self.networks.values():
            group.clear()
        self.networks.clear()

    async def watch(self):
        while True:
            for group in self.networks.values():
                group.sweep()
            await asyncio.sleep(0.25)

    async def admin(self, request):
        r = self.runtime
        if not r._private(request):
            return r.response({"error": "仅本机可管理端口映射"}, 403)
        from .lock import LockError
        try:
            r.lock.require_unlocked()
            epoch = request.headers.get("X-ANX-Peer")
            context = self.context()
            if context is None or epoch != context[0]:
                raise PortError("独立组网连接已变化，请刷新页面", "peer_changed")
            network = request.path_params["network"]
            status = await asyncio.to_thread(r.store.status)
            net = next((row for row in status["networks"] if row["id"] == network), None)
            if not net or self.context() != context:
                raise PortError("此设备没有加入此网络", "peer_unknown")
            group = self.group(network)
            if request.method == "GET":
                return r.response(group.view())
            kind = request.path_params.get("kind")
            if kind not in ("grants", "mappings"):
                return r.response({"error": "无此操作"}, 404)
            if request.method == "DELETE":
                (group.revoke if kind == "grants" else group.stop)(request.path_params["id"])
                return r.response(group.view())
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 1024:
                    return r.response({"error": "请求过大"}, 413)
            body = trust.load_json(raw)
            fields = {"peer", "port"} if kind == "grants" else {"peer", "port", "local_port"}
            if set(body) != fields:
                raise PortError("请求参数不符", "bad_request", 400)
            peer = body["peer"]
            # A signed member not locally paired/known cannot request a port.
            await asyncio.to_thread(r.store.known_peer, network, peer)
            port = port_number(body["port"])
            if kind == "grants":
                return r.response(group.grant(peer, port, epoch), 201)
            local = port_number(body["local_port"], automatic=True)
            if local and local in self.protected():
                raise PortError("不能映射本机控制或管理端口", "protected_port", 403)
            return r.response(await group.create(peer, port, local, epoch), 201)
        except LockError as exc:
            return r.response(exc.body(), exc.status)
        except PortError as exc:
            return r.response({"error": str(exc), "code": exc.code}, exc.status)
        except (trust.PeerError, OSError, TimeoutError, EOFError):
            return r.response({"error": "无法建立映射，请确认设备可达且目标端已授权此端口",
                               "code": "peer_port_unavailable"}, 409)
