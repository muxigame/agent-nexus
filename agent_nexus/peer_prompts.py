"""Independent, signed prompt snapshots. Only the network root can publish."""
from __future__ import annotations

import asyncio
from pathlib import Path

from . import peer_trust as trust
from .agents import prompt_library as words


class PeerPrompts:
    def __init__(self, runtime, root):
        self.runtime = runtime
        self.root = Path(root) / ".anx" / "prompt-libraries"
        self.books = {}

    async def book(self, network):
        def bind():
            owner, parent, local_owner = self.runtime.store.prompt_authority(network)
            item = self.books.get(network)
            if item is None:
                sign = (lambda data: self.runtime.store.sign_prompt_book(network, data)) if local_owner else None

                def verify(raw):
                    try:
                        return trust.verify(raw, owner, "prompt_book", {"scope", "revision", "digest", "doc"})
                    except trust.PeerError:
                        raise words.LibraryError("提示词库签名或网络身份不匹配", "invalid_library") from None

                item = self.books.setdefault(network, words.Book(network, self.root / (network + ".json"), sign=sign, verify=verify))
            return item, parent, local_owner
        # All calls bind membership afresh. A removed/invalid network cannot use its cache.
        return await asyncio.to_thread(bind)

    async def pull(self, network, hops=0, *, require_live=False):
        self.runtime.lock.require_unlocked()
        item, parent, owner = await self.book(network)
        if owner:
            value = await asyncio.to_thread(item.exact, initialize=True)
            return value, False
        service = self.runtime.service
        if service and parent and hops < trust.MAX_CHAIN:
            try:
                reply = await service.prompt_request(network, parent, {"read": True, "hops": hops + 1})
                if not isinstance(reply, dict) or set(reply) != {"snapshot", "stale"} or type(reply["stale"]) is not bool:
                    raise words.LibraryError("设备没有返回可验证的提示词库")
                await asyncio.to_thread(item.accept, reply["snapshot"])
                fresh = require_live and reply["stale"]
                if fresh:
                    raise words.LibraryError("提示词库所有者不可达，不能确认当前版本", "prompt_library_unavailable")
                return reply["snapshot"], reply["stale"]
            except trust.PeerError:
                pass  # a verified cache is permitted offline, but never accepts an arbitrary snapshot
        if require_live:
            raise words.LibraryError("提示词库所有者不可达，不能确认当前版本", "prompt_library_unavailable")
        cached = await asyncio.to_thread(item.exact)
        if cached is None:
            raise words.LibraryError("此设备还没有收到该网络的提示词库", "prompt_library_unavailable")
        return cached, True

    async def read(self, network):
        item, _, owner = await self.book(network)
        _, stale = await self.pull(network)
        self.runtime.lock.require_unlocked()
        return await asyncio.to_thread(item.read, writable=owner, stale=stale)

    async def for_run(self, network, ref):
        if isinstance(ref, dict) and ref.get("scope") != network:
            raise words.LibraryError("不能使用其他网络的预设", "prompt_scope")
        words.check_reference(ref, network)
        view = await self.read(network)
        return words.resolve(view, ref, ref.get("preset"))

    async def save(self, network, data):
        self.runtime.lock.require_unlocked()
        item, _, owner = await self.book(network)
        if not owner:
            raise words.LibraryError("只有该独立网络的所有者可以发布模板", "forbidden")
        return await asyncio.to_thread(item.save, data)

    async def hosted(self, network, source, data):
        # Pairing is the only read grant; invitation delegation alone does not enable reading or editing.
        peer = trust.peer_id(source)
        await asyncio.to_thread(self.runtime.store.known_peer, network, peer)
        if set(data) == {"read", "hops"} and data["read"] is True and type(data["hops"]) is int \
                and 1 <= data["hops"] <= trust.MAX_CHAIN:
            snapshot, stale = await self.pull(network, data["hops"])
            await asyncio.to_thread(self.runtime.store.known_peer, network, peer)
            return {"snapshot": snapshot, "stale": stale}
        if set(data) == {"check_agent", "ref"} and isinstance(data["check_agent"], str):
            # The preflight is explicit and doesn't disclose templates or invoke any model.
            agents = self.runtime.agents
            if not agents or not agents.host:
                raise trust.PeerError("agent unavailable")
            from .peer_models import model_kind
            chosen = data["check_agent"]
            if model_kind(chosen):
                await agents.models.permit(network, source, chosen)
            else:
                await asyncio.to_thread(self.runtime.store.authorize, network, source, "agents.run")
            await self.for_run(network, data["ref"])
            return {"ok": True}
        raise trust.PeerError("unsupported prompt request")
