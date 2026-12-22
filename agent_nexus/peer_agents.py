"""Cross-peer Agent sessions using the existing CLI host and a 131-local scoped MCP.

The session host only receives a capability for the exact directory consented to
by the source console. No arbitrary execution tool, discovery or follow-on
delegation is exported to the hosted CLI.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import time
from pathlib import Path

from . import peer_trust as trust
from .peer_models import PeerModels, public_row, model_kind

REF = re.compile(r"^peer\.([0-9a-f]{64})\.([0-9a-f]{64})$")
TERMS = ("agent_run_send", "agent_run_read", "agent_run_answer", "agent_run_stop", "agent_run_close")
TOOLS = frozenset({"file_read", "file_list", "file_write"})
MAX_LEASES = 32
TTL = 8 * 3600


def reference(network: str, device: str) -> str:
    return f"peer.{network}.{device}"


def parse_ref(value):
    match = REF.fullmatch(value or "") if isinstance(value, str) else None
    if not match:
        raise trust.PeerError("invalid private peer reference")
    return match.groups()


class PeerAgents:
    def __init__(self, runtime, host=None, lock=None):
        self.runtime, self.host, self.lock = runtime, host, lock
        self.models = PeerModels(host, runtime)
        self.catalog_cache = {}  # volatile and scoped to exact peer/network
        self.leases = {}  # target workspace, requester owns the directory and issues the capability
        self.bindings = {}  # CLI host, private loopback MCP URL is scoped to this one run
        self.runs = {}   # host run id -> (network, exact calling peer)
        self.outgoing = {}  # owner console (peer, rid) -> lease

    @property
    def service(self):
        return self.runtime.require_service()

    async def catalog(self):
        status = await asyncio.to_thread(self.runtime.store.status)
        if self.runtime.service is None or self.lock.locked or "id" not in status:
            return {"devices": []}
        slots = asyncio.Semaphore(4)
        names = {n["id"]: n["name"] for n in status["networks"]}

        async def entry(net, peer):
            async with slots:
                try:
                    async with asyncio.timeout(2.5):
                        desc = await self.service.probe(net, peer, "capabilities")
                except (trust.PeerError, TimeoutError, OSError):
                    saved = self.catalog_cache.get((net, peer))
                    return {**saved, "online": False, "hint": "设备不可达或授权已变化"} if saved else None
                cli = "agents.run" in desc.get("services", [])
                entries = desc.get("models")
                entries = entries if isinstance(entries, list) else []
                models = [meta for raw in entries[:trust.MAX_SHARED_MODELS] if isinstance(raw, dict)
                          and (meta := public_row(raw, allowed=raw.get("allowed") is True))]
                if not cli and not models:
                    self.catalog_cache.pop((net, peer), None)
                    return None
                row = {"id": reference(net, peer), "self_id": reference(net, status["id"]),
                       "name": str(desc.get("name") or peer[:8])[:80], "agents": bool(cli or models),
                       "cli": cli, "online": True, "models": models, "workdirs": [], "peerNetwork": net, "network_name": names[net]}
                self.catalog_cache[(net, peer)] = row
                return row

        active = [(n["id"], p["id"]) for n in status["networks"] for p in n["peers"] if not p["revoked"]][:24]
        self.catalog_cache = {key: value for key, value in self.catalog_cache.items() if key in active}
        return {"devices": [p for p in await asyncio.gather(*(entry(*row) for row in active)) if p is not None]}

    async def owner_call(self, ref, action, params):
        network, target = parse_ref(ref)
        me = trust.peer_id(await asyncio.to_thread(self.runtime.store.identity))
        body = {"op": action, "params": params}
        lease = None
        context = params.get("context")
        api_run = action == "agent_run_open" and model_kind(params.get("kind"))
        has_directory = isinstance(context, dict) and context.get("mode") == "gateway"
        actor = reference(network, me)
        if action == "agent_run_open" and params.get("prompt_ref") is not None:
            from .agents.prompt_library import LibraryError
            selected = params["prompt_ref"]
            try:
                await self.runtime.prompts.for_run(network, selected)
            except LibraryError as exc:
                raise trust.PeerError(str(exc)) from None
            # An older host must refuse the preflight, before it sees a prompt it
            # would otherwise run with its unrelated private/default template.
            try:
                ready = await self.service.prompt_request(network, target, {"check_agent": params.get("kind"), "ref": selected})
            except trust.PeerError:
                raise trust.PeerError("运行设备尚未同步此提示词版本、未授权或版本较旧；未发送消息") from None
            if ready != {"ok": True}:
                raise trust.PeerError("未确认运行设备的提示词版本；未发送消息")
            body["prompt_ref"] = selected
        elif action == "agent_run_open" and (params.get("peer_preset") or params.get("preset") not in (None, "default")):
            raise trust.PeerError("独立网络不再发送私有提示词；请在此网络的共享库中重新选择预设")
        if api_run:
            body["requester"] = actor
        if action == "agent_run_open" and (not api_run or has_directory):
            if not isinstance(context, dict) or context.get("device") != reference(network, me):
                raise trust.PeerError("独立组网会话要选择发起端本机的工作目录")
            path = context.get("workdir")
            if not isinstance(path, str) or not path or self.host is None:
                raise trust.PeerError("请先选择本机工作目录")
            try:
                p = await asyncio.to_thread(lambda: Path(path).resolve(strict=True))
            except (ValueError, OSError):
                raise trust.PeerError("本机所选工作目录不存在") from None
            if not p.is_dir() or await self.host._workdir_ok(str(p), str(params.get("kind") or "")):
                raise trust.PeerError("本机没有授权该工作目录")
            key, _contacts = await asyncio.to_thread(self.runtime.store.known_peer, network, target)
            await asyncio.to_thread(self.runtime.store.authorize, network, key, "agents.workspace.read")
            permit = params.get("permission") or "ask"
            if permit not in ("ask", "readonly", "edits"):
                raise trust.PeerError("独立组网不支持完全信任")
            if permit == "edits":
                await asyncio.to_thread(self.runtime.store.authorize, network, key, "agents.workspace.write")
            self.leases = {k: v for k, v in self.leases.items() if v["expires"] > time.monotonic()}
            if len(self.leases) >= MAX_LEASES:
                raise trust.PeerError("独立组网会话过多")
            lease = secrets.token_hex(24)
            self.leases[lease] = {"network": network, "peer": target, "path": p,
                                  "write": permit == "edits", "expires": time.monotonic() + TTL}
            body.update(lease=lease, workdir=str(p), requester=actor)
        elif api_run and (params.get("workdir") or params.get("attachments")):
            raise trust.PeerError("独立模型只可选择发起端已授权目录，不接收其他目录或附件")
        try:
            result = await self.service.agent_request(network, target, "agents", body)
        except BaseException:
            if lease is not None:
                self.leases.pop(lease, None)
            raise
        if lease is not None:
            rid = result.get("rid")
            if rid and "error" not in result:
                self.outgoing[(ref, rid)] = lease
            else:
                self.leases.pop(lease, None)
        if action == "agent_run_close":
            self.leases.pop(self.outgoing.pop((ref, params.get("rid")), ""), None)
        return result

    async def hosted(self, network, sender, data):
        if self.host is None or not isinstance(data.get("op"), str) or not isinstance(data.get("params"), dict):
            raise trust.PeerError("peer agent unavailable")
        actor = trust.peer_id(sender)
        op, params = data["op"], data["params"]
        grants = await asyncio.to_thread(self.runtime.store.grants_for, network, sender)
        cli = "agents.run" in grants
        shared, model_grants, _ = await asyncio.to_thread(self.runtime.store.model_permissions, network, sender)
        if not cli and not shared:
            raise trust.PeerError("此设备没有开放 CLI 或共享模型")
        chosen = params.get("kind")
        model = model_kind(chosen)
        own = reference(network, actor)
        if op == "agent_info":
            result = await self.host.agent_info({}, peer_only=True) if cli else {"device": {}, "agents": []}
            if params.get("catalogue") is True:
                fields = {"kind", "label", "adapter", "installed", "login"}
                return {"agents": [{**{k: v for k, v in row.items() if k in fields},
                    "models": {k: v for k, v in (row.get("models") or {}).items() if k in ("flag", "protocol")}}
                    for row in result.get("agents", []) if not model_kind(row["kind"])]}
            models = await self.models.visible(network, sender)
            roles = [{"kind": row["kind"], "label": row["label"], "provider_label": row["provider_label"],
                      "model": row["model"], "group": "api", "adapter": "api", "installed": True,
                      "login": "ok" if row["allowed"] and row["ready"] else "missing", "peer_model": True,
                      "allowed": row["allowed"], "ready": row["ready"], "permissions": ["ask", "readonly", "edits"],
                      "supports": {"resume": True, "approvals": True, "stream": True}}
                     for row in models]
            return {**result, "agents": [*result.get("agents", []), *roles], "home": None, "account": None,
                    "policy": {"full": False, "full_reason": "独立组网仅允许按所选工作目录操作"}}
        if op == "agent_models" and isinstance(chosen, str) and not chosen.startswith("api:") and cli:
            result = await self.host.agent_models({"kind": chosen})
            safe = {k: v for k, v in result.items() if k in ("kind", "default", "default_effort",
                    "source", "stale", "flag", "protocol", "effort", "efforts")}
            if result.get("error"):
                return {"error": "目标 CLI 模型目录暂不可用", "code": "peer_cli_catalog"}
            if safe.get("source") == "session":
                return {**safe, "source": "unverified", "models": []}
            safe["models"] = [{k: v for k, v in item.items() if k in
                    ("id", "label", "default", "efforts", "default_effort", "hidden")}
                for item in (result.get("models") or [])[:150] if isinstance(item, dict)]
            return safe
        if op == "agent_sidebar":
            return await self.host.agent_sidebar(params, peer_owner=own,
                allowed_kind=lambda kind: kind in model_grants if model_kind(kind) else cli)
        if op == "agent_dirs":
            # CLI scratch is managed on this host, no remote browsing of the
            # host's filesystem. The folder chooser uses the caller's host.
            return {"roots": [], "recent": [], "workspaces": [], "path": "", "entries": []}
        if op == "agent_run_open":
            path = data.get("workdir")
            lease = data.get("lease")
            if data.get("requester") != own:
                raise trust.PeerError("unbound peer owner")
            if not model and not cli:
                raise trust.PeerError("独立网未授予此设备运行 CLI")
            if not model or path is not None or lease is not None:
                if (not isinstance(path, str) or not path or len(path) > 1024 or not isinstance(lease, str)
                        or not re.fullmatch(r"[a-f0-9]{48}", lease)):
                    raise trust.PeerError("unbound peer workspace")
            if model:
                provider, recipe = await self.models.permit(network, sender, chosen)
                service = self.service
                binding = hashlib.sha256(trust._json([provider, recipe])).hexdigest()

                async def permit():
                    try:
                        return self.runtime.service is service and await self.models.permit(network, sender, chosen) == (provider, recipe)
                    except (trust.PeerError, OSError):
                        return False

                extra = {"peer_api": {"device_id": own, "binding": binding, "provider": provider, "model": recipe,
                                      "permit": permit}}
            else:
                extra = {}
            if "preset_text" in data:
                raise trust.PeerError("不接受发起端展开的私有模板，请升级客户端")
            if "prompt_ref" in data:
                from .agents.prompt_library import LibraryError
                try:
                    doc = await self.runtime.prompts.for_run(network, data["prompt_ref"])
                except LibraryError as exc:
                    raise trust.PeerError(str(exc)) from None
                extra["shared_prompt"] = {"doc": doc, "preset": data["prompt_ref"]["preset"], "peer": True}
            if params.get("permission") == "full" or params.get("attachments"):
                raise trust.PeerError("peer run does not allow full trust or unbound attachments")
            kind = str(params.get("kind") or "")
            resume = params.get("resume_id")
            if resume:
                if not isinstance(resume, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", resume):
                    raise trust.PeerError("invalid peer session")
                prior = self.host.meta.get(kind, resume)
                saved = prior.get("context") or {}
                if prior.get("peer_owner") != own or (saved.get("workdir") or None) != path:
                    raise trust.PeerError("peer session does not belong to this device and selected directory")
                if model and prior.get("peer_model_binding") != binding:
                    raise trust.PeerError("提供设备的模型配置已变更；不能将原会话发送到新配置")
            definition = self.host.definitions().get(kind)
            if definition is None or definition.adapter not in (("api",) if model else ("codex-exec", "claude-stream")):
                raise trust.PeerError("该 CLI 暂不支持会话级独立组网接入")
            self.bindings = {k: v for k, v in self.bindings.items() if v["expires"] > time.monotonic()}
            if path and (not self.runtime.local_mcp.settings["enabled"] or len(self.bindings) >= MAX_LEASES):
                raise trust.PeerError("本机 MCP 未启用或独立组网会话已达上限")
            console = self.host._console_url() if path else None
            if path and not console:
                raise trust.PeerError("本机 MCP 不可用")
            handle = "peer-" + secrets.token_hex(24) if path else ""
            if handle:
                self.bindings[handle] = {"network": network, "peer": actor, "lease": lease, "kind": kind if model else "",
                                         "sender": sender, "path": path, "expires": time.monotonic() + TTL,
                                         "write": params.get("permission") == "edits"}
                extra["peer_bound"] = {"workspace_id": handle, "device_id": own, "path": path,
                                       "device_display": "发起端本机", "peer_mcp_url": f"{console}/mcp/peer-run/{handle}"}
            picked = {key: params[key] for key in ("kind", "prompt", "model", "effort", "permission", "title", "resume_id") if key in params}
            if picked.get("permission") not in ("ask", "edits", "readonly"):
                picked["permission"] = "ask"
            if model:
                picked.pop("model", None)
                picked.pop("effort", None)
            picked.update(workdir="", permission_remote=True, permission_explicit=True,
                          context={"mode": "gateway", "device": own, "workdir": path} if path else {"mode": "direct"})
            try:
                result = await self.host._open_one(picked, extra)
            except BaseException:
                self.bindings.pop(handle, None)
                raise
            if result.get("rid") and "error" not in result:
                self.runs[result["rid"]] = (network, actor, handle, kind)
            else:
                self.bindings.pop(handle, None)
            return self.public_run(result) if model else result

        if op == "agent_run_list":
            result = await self.host.handlers(peer_only=True)[op]({})
            entries = []
            for row in result.get("runs", []):
                entry = self.runs.get(row.get("rid"))
                if entry and entry[:2] == (network, actor) and (entry[3] in model_grants if model_kind(entry[3]) else cli):
                    entries.append(self.public_run(row) if model_kind(entry[3]) else row)
            return {"runs": entries}
        if op == "agent_sessions":
            found = await self.host.agent_sessions({"kind": params.get("kind"), "limit": 100})
            return {"sessions": [self.public_run(s) if model_kind(s["kind"]) else s for s in found.get("sessions", [])
                                 if (s["kind"] in model_grants if model_kind(s["kind"]) else cli)
                                 and self.host.meta.get(s["kind"], s["id"]).get("peer_owner") == own]}
        if op == "agent_session_read":
            kind, sid = params.get("kind"), params.get("id") or params.get("session_id")
            prior = self.host.meta.get(kind, sid) if isinstance(kind, str) and isinstance(sid, str) else {}
            if prior.get("peer_owner") != own:
                raise trust.PeerError("peer session not owned by requester")
            if model_kind(kind):
                await self.models.permit(network, sender, kind)
            elif not cli:
                raise trust.PeerError("CLI 未授权")
            value = await self.host.agent_session_read({**params, "max_events": 60, "restore_workspace": False})
            if model_kind(kind):
                value = self.public_run(value)
            if params.get("restore_workspace") is True and "error" not in value:
                bound = prior.get("context") or {}
                # Only give the caller back their own original directory, not the CLI/provider's cwd.
                if not bound.get("workdir"):
                    value["resume_binding"] = {"context": None}
                elif bound.get("device") == own:
                    value["resume_binding"] = {"context": {"mode": "gateway", "device": own, "workdir": bound["workdir"]}}
            return value
        if op not in TERMS:
            raise trust.PeerError("peer agent operation unavailable")
        rid = params.get("rid")
        entry = self.runs.get(rid) if isinstance(rid, str) else None
        if not entry or entry[:2] != (network, actor) or params.get("permission") == "full" or params.get("attachments"):
            raise trust.PeerError("peer run not owned by requester")
        model = model_kind(entry[3])
        if model:
            if op not in ("agent_run_stop", "agent_run_close"):
                await self.models.permit(network, sender, entry[3])
            if params.get("model") or params.get("effort") or params.get("command"):
                raise trust.PeerError("独立模型会话不可换提供者或代运行命令")
        elif not cli:
            raise trust.PeerError("CLI 未授权")
        send = self.host.handlers(peer_only=True)[op]
        if op == "agent_run_read":
            params = {**params, "wait": max(0.0, min(5.0, float(params.get("wait") or 0)))}
        if op == "agent_run_send":
            # Session transport and target rights can't be expanded by changing
            # an approval chip mid-turn.
            params = {k: params[k] for k in ("rid", "prompt", "text", "model", "effort") if k in params}
            if "prompt" not in params and "text" in params:
                params["prompt"] = params.pop("text")
        result = await send(params)
        if model and op not in ("agent_run_close", "agent_run_stop"):
            await self.models.permit(network, sender, entry[3])
        if op == "agent_run_close":
            self.bindings.pop(entry[2], None)
            self.runs.pop(rid, None)
        if model and op == "agent_run_read":
            return self.stream_page(self.public_run(result))
        return self.public_run(result) if model else result

    @staticmethod
    def stream_page(result):
        if not isinstance(result.get("events"), list):
            return result
        budget, limited = 104 * 1024, []  # peer/1 reserves space for envelope and ASCII escapes
        result.pop("commands", None)
        for raw in result["events"]:
            event = dict(raw)
            size = len(trust._json(event)) + 1
            if size > 80 * 1024:
                event = {"type": event.get("type", "error"), "seq": event.get("seq"), "id": event.get("id"),
                         "role": event.get("role"), "text": str(event.get("text") or event.get("output") or "")[:8192]
                         + "\n（此事件超过独立连接显示上限）"}
                size = len(trust._json(event)) + 1
            if size > budget and limited:
                result.update(cursor=limited[-1]["seq"], state="running", busy=True)
                break
            budget -= size
            limited.append(event)
        result["events"] = limited
        return result

    @classmethod
    def public_run(cls, result):
        # Keep transcript/event data and source directory facts, not the
        # provider's internal paths, account, mailbox or MCP capability.
        if not isinstance(result, dict):
            return result
        safe = {key: v for key, v in result.items() if key not in
                {"handle", "tmpdir", "chat_dir", "target_scratch", "home", "account", "address", "connector",
                 "cwd", "workdir", "binary", "peer_model_binding", "peer_owner"}}
        if isinstance(safe.get("events"), list):
            safe["events"] = [cls.public_run(e) if isinstance(e, dict) and e.get("type") in ("session", "meta") else e
                              for e in safe["events"]]
        if isinstance(safe.get("session"), dict):
            safe["session"] = cls.public_run(safe["session"])
        if isinstance(safe.get("context"), dict):
            safe["context"] = {k: v for k, v in safe["context"].items() if k in ("mode", "device", "workdir")}
        return safe

    @staticmethod
    def _path(root: Path, raw, *, create=False):
        if not isinstance(raw, str) or len(raw) > 1500 or ".." in Path(raw).parts:
            raise trust.PeerError("path outside the session workspace")
        p = Path(raw) if raw else root
        if not p.is_absolute():
            p = root / p
        target = p.resolve(strict=not create)
        if not target.is_relative_to(root):
            raise trust.PeerError("path outside the session workspace")
        for part in target.relative_to(root).parts:
            if part.startswith(".") or ":" in part:
                raise trust.PeerError("private workspace path")
        if os.path.lexists(p) and p.is_file() and p.stat().st_nlink != 1:
            raise trust.PeerError("linked workspace file")
        return str(target)

    async def workspace(self, network, sender, data):
        ident = trust.peer_id(sender)
        lease = data.get("lease")
        tool, args = data.get("tool"), data.get("args")
        item = self.leases.get(lease) if isinstance(lease, str) else None
        if (not item or item["network"] != network or item["peer"] != ident or item["expires"] <= time.monotonic()
                or not isinstance(tool, str) or tool not in TOOLS or not isinstance(args, dict)):
            raise trust.PeerError("workspace capability refused")
        write = tool == "file_write"
        if write and not item["write"]:
            raise trust.PeerError("workspace is read-only")
        cap = "agents.workspace.write" if write else "agents.workspace.read"
        await asyncio.to_thread(self.runtime.store.authorize, network, sender, cap)
        path = await asyncio.to_thread(self._path, item["path"], args.get("path", ""), create=write)
        params = {"path": path}
        if write:
            content = args.get("content")
            if not isinstance(content, str) or len(content.encode("utf-8")) > 32768:
                raise trust.PeerError("file write exceeds workspace call limit")
            mode = args.get("mode") or "overwrite"
            if mode not in ("overwrite", "append", "create"):
                raise trust.PeerError("invalid write mode")
            params.update(content=content, mode=mode)
        else:
            take = args.get("limit")
            params["limit"] = max(1, min(take, 100)) if type(take) is int else 100
            if tool == "file_read":
                offset = args.get("offset")
                params["offset"] = max(0, min(offset, 1000000)) if type(offset) is int else 0
        return await self.service.tool.invoke(tool, params)

    async def mcp_call(self, handle, name, params):
        item = self.bindings.get(handle)
        if not item or item["expires"] <= time.monotonic() or self.lock.locked:
            raise trust.PeerError("peer session has ended")
        if item.get("kind"):
            await self.models.permit(item["network"], item["sender"], item["kind"])
        if name not in TOOLS or (name == "file_write" and not item["write"]):
            raise trust.PeerError("peer session tool not granted")
        if not isinstance(params, dict) or params.get("workspace_id") not in (None, "", handle):
            raise trust.PeerError("peer workspace does not match this session")
        return await self.service.agent_request(item["network"], item["peer"], "workspace",
                                                {"lease": item["lease"], "tool": name, "args": params})

    def list_tools(self, handle):
        item = self.bindings.get(handle)
        if not item or item["expires"] <= time.monotonic() or self.lock.locked:
            return []
        result = []
        for name in sorted(TOOLS):
            if name == "file_write" and not item["write"]:
                continue
            properties = {"path": {"type": "string"}, "workspace_id": {"type": "string"}}
            required = [] if name == "file_list" else ["path"]
            if name == "file_write":
                properties.update(content={"type": "string"}, mode={"enum": ["overwrite", "append", "create"]})
                required.append("content")
            else:
                properties["limit"] = {"type": "integer"}
                if name == "file_read":
                    properties["offset"] = {"type": "integer"}
            result.append({"name": name, "description": "Use only the selected folder on the initiating device.",
                           "inputSchema": {"type": "object", "properties": properties, "required": required},
                           "annotations": {"readOnlyHint": name != "file_write"}})
        return result
