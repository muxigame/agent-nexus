"""Exact temporary mapping grants brokered only within an opted-in private gateway."""
import asyncio
import contextlib
import time

from .federation import RoutingError
from .port_mapping import AUTO_FEATURE, FEATURE, TTL, PortError, intent_id, peer_id, port_number

class PrivatePortMapping:
    def __init__(self, gateway):
        self.gateway = gateway
        self.live = {}
        self.tasks = {}

    def permitted_peer(self, peer):
        if peer is None or self.gateway.hub.peers.get(peer.agent_id) is not peer or peer._closed or peer.locked:
            return False
        row = self.gateway.store.device(peer.agent_id)
        return bool(row and not row.get("revoked_at") and peer.enrolled_via in {"invite","agents_map"}
                    and row.get("enrolled_via")==peer.enrolled_via and {FEATURE,AUTO_FEATURE} <= set(peer.features))

    def supported(self, source, target):
        peers = self.gateway.hub.peers
        return source.agent_id != target and self.permitted_peer(source) and self.permitted_peer(peers.get(target))

    def revoke_device(self, ident, *, exact=None):
        for key, (source,target,payload,_) in list(self.live.items()):
            if any(p.agent_id == ident and (exact is None or p is exact) for p in (source,target)):
                del self.live[key]
                self._close_later(target,payload)

    def _close_later(self, target, payload):
        if self.gateway.hub.peers.get(target.agent_id) is not target or target._closed:
            return
        key=id(target),payload["caller"],payload["intent"]
        if key in self.tasks:
            return
        async def close():
            with contextlib.suppress(Exception):
                await target.call("private_port_intent",{**payload,"action":"close"})
        task = asyncio.get_running_loop().create_task(close())
        self.tasks[key]=task
        task.add_done_callback(lambda done: self.tasks.pop(key,None) if self.tasks.get(key) is done else None)

    async def handle(self, source, args):
        if not isinstance(args,dict) or set(args) != {"action","target","port","intent"}:
            raise RoutingError("invalid private port mapping request")
        action = args["action"]
        if action not in ("open","close"):
            raise RoutingError("invalid private port mapping action")
        try:
            target,port,intent = peer_id(args["target"]),port_number(args["port"]),intent_id(args["intent"])
        except PortError as exc:
            raise RoutingError(str(exc)) from None
        if not self.supported(source,target):
            raise RoutingError("automatic port grant unavailable; use the existing target-device authorization")
        peer = self.gateway.hub.peers[target]
        # Both endpoints are exact current authenticated peers, never values
        # asserted by a client. The target core still enforces local lock and
        # the protected/IPv4 loopback port rules.
        payload = {"action":action,"caller":source.agent_id,"port":port,"intent":intent}
        key=source.agent_id,target,intent
        for saved, record in list(self.live.items()):
            if record[3]<=time.monotonic():
                self.live.pop(saved,None)
        if action=="open":
            if key in self.live or len(self.live)+len(self.tasks)>=64:
                raise RoutingError("automatic mapping intent already present or limit reached")
            self.live[key]=(source,peer,payload,time.monotonic()+TTL)
        else:
            record=self.live.get(key)
            if record is None:
                return {"ok":True}
            if record[0] is not source or record[1] is not peer or record[2]["port"]!=port:
                raise RoutingError("mapping intent has a different binding")
        try:
            result = await peer.call("private_port_intent",payload)
            if self.gateway.hub.peers.get(target) is not peer or not self.supported(source,target):
                raise RoutingError("device connection changed during automatic port authorization")
            if not isinstance(result,dict) or result.get("ok") is not True:
                raise RoutingError(result.get("code") if isinstance(result,dict) and result.get("code") in
                                   {"protected_port","port_limit","port_intent_exists"} else
                                   "target refused the exact automatic port grant")
        except BaseException:
            self.live.pop(key,None)
            self._close_later(peer,payload)
            raise
        if action=="close":
            self.live.pop(key,None)
        elif key not in self.live:
            self._close_later(peer,payload)
            raise RoutingError("mapping authorization was revoked")
        return {"ok":True}
