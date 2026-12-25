"""External MCP workspace write leases; files and canonical paths belong to the target device."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from .federation import RoutingError

FEATURE = "workspace-write/1"
EDIT_EXISTING_FEATURE = "workspace-edit-existing/1"
COMMAND_FEATURE = "workspace-command/1"
COMMAND_DEVICE_TOOLS = frozenset({"exec_command", "exec_wait", "exec_list", "exec_kill", "write_stdin"})
RETIRED_COMMAND_TOOLS = frozenset({"exec_wait", "exec_list", "exec_kill"})
RETIRED_LIFETIME = 30 * 60
MAX_RETIRED = 1024
READ_DEVICE_TOOLS = frozenset({
    "device_info", "curr_time", "file_list", "file_read", "file_stat", "file_glob",
    "file_grep", "view_image", "view_audio",
})
WRITE_DEVICE_TOOLS = frozenset({"file_write", "edit_file"})
_LEASE_ID = re.compile(r"[A-Za-z0-9_-]{22,128}")


def actor_key(token, via: str | None, connection: str | None = None) -> str | None:
    """Fingerprint only verified authentication context, never caller arguments."""
    client = getattr(token, "client_id", None)
    if not isinstance(client, str) or not client:
        return None
    claims = getattr(token, "claims", None)
    subject = claims.get("sub") if isinstance(claims, dict) else None
    identity = (client, subject if isinstance(subject, str) else None, via, connection)
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def absolute(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 4096
            and not any(ord(char) < 32 for char in value)
            and (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()))


def broad_root(value: str) -> bool:
    windows = PureWindowsPath(value)
    if windows.is_absolute():
        tail = tuple(part.casefold() for part in windows.parts[1:])
        return not tail or tail in {("windows",), ("program files",), ("program files (x86)",), ("programdata",)}
    path = PurePosixPath(value)
    return str(path) in {"/", "//", "/bin", "/boot", "/dev", "/etc", "/proc", "/root", "/sbin", "/sys", "/usr", "/var"}


@dataclass(eq=False)
class Grant:
    peer: Any
    handle: str
    actor: str
    lease_id: str
    workdir: str
    cache_dir: str
    broad: bool = False


@dataclass(frozen=True)
class RetiredCommands:
    peer: Any
    actor: str
    workspace: str
    until: float
    commands: bool
    activity_client_id: str | None
    activity_group: str | None


class WorkspaceWrites:
    """Leases are deliberately non-persistent and cannot survive a gateway/link restart."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.grants: dict[str, Grant] = {}
        self.active: dict[str, str] = {}
        self.switching: set[str] = set()
        self.retired: dict[str, RetiredCommands] = {}

    def park(self, handle: str, peer, actor: str):
        """Retain observation and old-process control, never the revoked write authorization."""
        row = self.gateway.store.handle_record(handle)
        if (row is None or peer is None or row["agent_id"] != peer.agent_id
                or row["meta"].get("workspace_actor") != actor):
            return
        from .live_mcp_activity import _GROUP
        group = row["meta"].get(_GROUP)
        client_id = row.get("client_id")
        if not isinstance(group, str) or not re.fullmatch(r"[0-9a-f]{32}", group) or not client_id:
            group = client_id = None
        commands = COMMAND_FEATURE in getattr(peer, "features", ())
        if not commands and not group:
            return
        now = time.monotonic()
        for key, item in list(self.retired.items()):
            if item.until <= now or self.gateway.hub.peers.get(item.peer.agent_id) is not item.peer:
                self.retired.pop(key, None)
        while len(self.retired) >= MAX_RETIRED:
            self.retired.pop(next(iter(self.retired)))
        self.retired[handle] = RetiredCommands(peer, actor, row["workspace"], now + RETIRED_LIFETIME,
                                               commands, client_id, group)

    def historical_activity(self, handle: str, client_id: str, peer):
        """Read-only provenance for accepted events, not a selection or report grant."""
        item = self.retired.get(handle)
        if (item is None or item.until <= time.monotonic() or not item.activity_group
                or item.activity_client_id != client_id or item.peer is not peer
                or self.gateway.hub.peers.get(item.peer.agent_id) is not item.peer):
            return None
        from .live_mcp_activity import _GROUP
        return {"agent_id": item.peer.agent_id, "meta": {_GROUP: item.activity_group}}

    def observe(self, handle: str, actor: str | None, operation: str | None):
        if operation not in RETIRED_COMMAND_TOOLS:
            return None
        item = self.retired.get(handle)
        if item is None or not item.commands:
            return None
        if item.until <= time.monotonic() or self.gateway.hub.peers.get(item.peer.agent_id) is not item.peer:
            self.retired.pop(handle, None)
            return None
        if item.actor != actor:
            raise RoutingError("旧命令上下文不属于当前连接")
        return {"agent_id": item.peer.agent_id, "workspace": item.workspace, "scope": handle,
                "retired_command_scope": True}


    def source(self, handle: str, actor: str | None) -> tuple[dict, str]:
        if not actor or not isinstance(handle, str) or len(handle) != 32:
            raise RoutingError("先使用 use_device，再传入本连接的 workspace_id")
        row = self.gateway.store.handle_record(handle)
        if row is None or row["expires_at"] <= self.gateway.store.clock() or row["meta"].get("workspace_actor") != actor:
            raise RoutingError("工作区句柄无效、已过期，或不属于当前连接")
        chain = row["meta"].get("workspace_chain")
        if not isinstance(chain, str) or len(chain) != 32:
            raise RoutingError("请先用 use_device 获取新的只读设备句柄")
        if self.active.get(chain) not in (None, handle):
            raise RoutingError("此工作区句柄已被替换，请使用最新返回的 workspace_id")
        return row, chain

    @contextlib.contextmanager
    def changing(self, chain: str):
        if chain in self.switching:
            raise RoutingError("该连接正在切换工作区，请等待后重试")
        self.switching.add(chain)
        try:
            yield
        finally:
            self.switching.discard(chain)

    def prune(self):
        for chain, handle in list(self.active.items()):
            grant = self.grants.get(handle)
            if grant is None:
                self.active.pop(chain, None)
                continue
            row = self.gateway.store.handle_record(handle)
            if (row is None or row["expires_at"] <= self.gateway.store.clock()
                    or self.gateway.hub.peers.get(grant.peer.agent_id) is not grant.peer):
                self.grants.pop(handle, None)
                self.active.pop(chain, None)

    async def open(self, peer, actor: str, handle: str, workdir: str) -> Grant:
        if FEATURE not in getattr(peer, "features", ()):
            raise RoutingError("目标设备尚不支持 use_workspace，设备工具仅可读取")
        if getattr(peer, "locked", False):
            raise RoutingError("目标设备已锁定，不能选择可写工作区")
        if not absolute(workdir):
            raise RoutingError("workdir 须是目标设备上的绝对目录")
        try:
            result = await asyncio.wait_for(peer.call("workspace_write_open", {"workdir": workdir, "scope": handle}), 15)
        except asyncio.TimeoutError:
            raise RoutingError("目标未确认工作区，不授予写入权限") from None
        if not isinstance(result, dict):
            raise RoutingError("目标没有返回有效的工作区")
        identifier = result.get("lease_id")
        if not isinstance(identifier, str) or not _LEASE_ID.fullmatch(identifier):
            detail = result.get("error")
            if isinstance(detail, str) and detail:
                raise RoutingError(detail[:300])
            raise RoutingError("目标没有返回有效的工作区")
        grant = Grant(peer, handle, actor, identifier, result.get("workdir"), result.get("cache_dir"),
                      result.get("broad_workspace") is True)
        if (not absolute(grant.workdir) or not absolute(grant.cache_dir)
                or self.gateway.hub.peers.get(peer.agent_id) is not peer):
            await self.close(grant)
            raise RoutingError("目标工作区未确认，或设备已重新连接")
        return grant

    def checked(self, peer, handle: str | None, actor: str | None) -> Grant | None:
        grant = self.grants.get(handle)
        if grant is None:
            return None
        if grant.actor != actor:
            raise RoutingError("此工作区不属于当前已认证连接")
        record = self.gateway.store.handle_record(grant.handle)
        if record is None or record["expires_at"] <= self.gateway.store.clock():
            raise RoutingError("工作区写入授权已过期")
        if grant.peer is not peer or self.gateway.hub.peers.get(peer.agent_id) is not peer:
            raise RoutingError("设备连接已变化，请重新使用 use_device 和 use_workspace")
        if getattr(peer, "locked", False):
            raise RoutingError("目标设备已锁定")
        return grant

    async def close(self, grant: Grant):
        # Local retirement happens first. A failed notification must not revive the handle.
        if self.gateway.hub.peers.get(grant.peer.agent_id) is grant.peer:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(grant.peer.call("workspace_write_close",
                                       {"lease_id": grant.lease_id, "scope": grant.handle}), 3)

    async def retire(self, chain: str):
        old = self.active.pop(chain, None)
        if old is None:
            return
        grant = self.grants.pop(old, None)
        if grant:
            self.park(old, grant.peer, grant.actor)
        self.gateway.store.expire_handle(old)
        if grant:
            await self.close(grant)
