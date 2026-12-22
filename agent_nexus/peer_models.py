"""Per-network model catalogues and separate, target-local invocation grants."""
from __future__ import annotations

import asyncio

from . import peer_trust as trust
from .agents.api import config


def model_kind(kind):
    parsed = config.parse_kind(kind)
    return bool(parsed and config.PROVIDER_ID.fullmatch(parsed[0]))


def public_row(row, *, allowed):
    # A strict projection: never transport URL, headers, key state details,
    # environment variable names, filesystem paths, or a config document.
    kind = row.get("kind")
    if not model_kind(kind):
        return None
    _, model = config.parse_kind(kind)
    return {"kind": kind, "model": model, "label": str(row.get("label") or model)[:80],
            "provider_label": str(row.get("provider_label") or "")[:80], "allowed": bool(allowed),
            "ready": row.get("ready", row.get("login") == "ok") is True,
            "published_at": row.get("published_at") if type(row.get("published_at")) is int and 0 < row["published_at"] < 4102444800 else None}


class PeerModels:
    def __init__(self, host, runtime):
        self.host, self.runtime = host, runtime

    def all_local(self):
        if not self.host:
            return []
        return [projected for item in self.host.api.info(local_only=True)
                if (projected := public_row(item, allowed=True)) is not None]

    async def visible(self, network, sender):
        shared, grants, added = await asyncio.to_thread(self.runtime.store.model_permissions, network, sender)
        if not shared or not self.host:
            return []
        local = await asyncio.to_thread(self.all_local)
        return [{**row, "allowed": row["kind"] in grants, "published_at": added.get(row["kind"])}
                for row in local if row["kind"] in shared]

    async def permit(self, network, sender, kind):
        if self.runtime.lock.locked or self.runtime.service is None or not self.host or not model_kind(kind):
            raise trust.PeerError("独立模型当前不可用")
        _, grants, _ = await asyncio.to_thread(self.runtime.store.model_permissions, network, sender)
        if kind not in grants:
            raise trust.PeerError("所选设备尚未授予此模型的调用权限")
        found = await asyncio.to_thread(self.host.api.config.model, kind, local_only=True)
        if not found or self.host.api.login(found[0])[0] != "ok":
            raise trust.PeerError("所选设备上的模型已停用或缺少有效凭据")
        return found

    async def configure(self, network, kinds, peer=None):
        if not self.host or not isinstance(kinds, list) or any(not model_kind(k) for k in kinds):
            raise trust.PeerError("请选择在本机配置的模型")
        local = {row["kind"] for row in await asyncio.to_thread(self.all_local)}
        if not set(kinds) <= local:
            raise trust.PeerError("请选择在本机配置的模型")
        await asyncio.to_thread(self.runtime.store.configure_models, network, kinds, peer)
