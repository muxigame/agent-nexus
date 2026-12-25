"""Target-side authorization for external Gateway device MCP writes.

No argument, requested cwd or Gateway-assigned workspace name is an authority
by itself. Only the authenticated current reverse connection can mint an
opaque lease; the Manager validates it independently on every device write.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from . import accounts, paths
from .features import WORKSPACE_WRITE as FEATURE
from .workspace_command import needs_workspace
from .workspace_copy import Receiver, _relpath
from .storage_policy import StorageError, _identity, _local_path, mcp_result, workspace_worker

READ_TOOLS = frozenset({"device_info", "curr_time", "file_list", "file_stat", "file_read",
                        "file_glob", "file_grep", "view_image", "view_audio"})
WRITE_TOOLS = frozenset({"file_write", "edit_file"})
COMMAND_TOOLS = frozenset({"exec_command", "exec_wait", "exec_list", "exec_kill", "write_stdin"})
MAX_COMMANDS = 1024
READ_ONLY = "这项文件写入需要工作区；请先用 use_workspace 选择工作区再写入"
UNSUPPORTED = "这个工具不能通过当前工作区授权使用；交互终端和批量复制未开放"
SCOPE = re.compile(r"[A-Za-z0-9_.:-]{8,160}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{30,100}")
MAX_LEASES = 256
IDLE_SECONDS = 3600


def _account(root):
    effective = accounts.effective(root, "mcp")
    if accounts.switching_supported():
        if effective is None:
            raise StorageError("无法验证设备插件的执行账户，写入暂不可用")
        if effective.session is not None:
            from .winsession import session_logon_scope
            logon = session_logon_scope(effective.session)
            if not logon or not logon[0]:
                raise StorageError("无法验证设备插件的执行账户，写入暂不可用")
            # Verified TokenUser SID (identity[3]) plus logon LUID so recycled session numbers never match.
            return (None, None, effective.home, logon[0], logon[2], logon[3]), effective
        return (effective.uid, effective.gid, effective.home, effective.name), effective
    if os.name == "nt":
        from .winsession import process_logon_scope
        logon = process_logon_scope()
        if not logon:
            raise StorageError("无法验证设备插件的执行账户，写入暂不可用")
        # Stable SID, not the per-logon LUID or session number.
        return (None, None, str(Path.home()), logon[0]), None
    return (os.geteuid(), None, str(Path.home()), "manager-user"), None


@dataclass
class Lease:
    epoch: str
    scope: str
    account: tuple
    service: tuple | None
    workdir: str
    cache_dir: str
    identities: dict[str, tuple]
    last_used: float


class Authority:
    def __init__(self, storage, connection, *, device_id, clock=time.monotonic):
        self.storage, self.connection, self.clock = storage, connection, clock
        self.namespace = (device_id, os.path.normcase(str(storage.root.resolve())))
        self.leases: dict[str, Lease] = {}
        self.commands: dict[tuple, tuple[str, float]] = {}
        self.copy_receiver = Receiver()
        self.closed_scopes: dict[tuple[str, str], float] = {}
        self.lock = asyncio.Lock()

    def _epoch(self, actual):
        if not actual or actual != self.connection():
            raise StorageError("网关连接已经改变，工作区权限无效")
        return actual

    def _prune(self, epoch):
        cutoff = self.clock() - IDLE_SECONDS
        self.leases = {key: lease for key, lease in self.leases.items()
                       if lease.epoch == epoch and lease.last_used >= cutoff}
        self.closed_scopes = {key: when for key, when in self.closed_scopes.items()
                              if key[0] == epoch and when >= cutoff}

    def _scope(self, params):
        scope = params.get("scope")
        if not isinstance(scope, str) or not SCOPE.fullmatch(scope):
            raise StorageError("工作区会话绑定无效")
        return scope

    async def open(self, params, actual, prove, *, service=None):
        epoch, scope = self._epoch(actual), self._scope(params)
        if self.storage.active.invalid:
            raise StorageError("存储配置无效，请重新保存并重启")
        identity, account = await asyncio.to_thread(_account, self.storage.root)
        home = Path(identity[2])
        requested = params.get("workdir", "")
        if not isinstance(requested, str):
            raise StorageError("目录必须是文字")
        chosen = requested.strip() or self.storage.active.work_directory
        if not chosen:
            raise StorageError("请选择具体工作区子文件夹")
        work = _local_path(chosen)
        cache_base = Path(self.storage.active.cache_directory) if self.storage.active.cache_directory else home
        probe = {"op": "inspect", "uid": identity[0], "workdir": str(work), "home": str(home),
                 "limit": self.storage.active.work_directory, "limit_identity": self.storage.work_identity}
        async with self.lock:
            self._epoch(epoch)
            self._prune(epoch)
            if ((epoch, scope) in self.closed_scopes or len(self.leases) >= MAX_LEASES
                    or any(x.scope == scope for x in self.leases.values())):
                raise StorageError("此连接已占用过多工作区，或工作区绑定已存在")
            try:
                plan = await _worker(account, probe)
                await prove(plan["anchor"], require_dir=True)
                if plan["workdir"] != plan["anchor"]:
                    await prove(plan["workdir"], require_dir=False)
                self._epoch(epoch)
                if (await asyncio.to_thread(_account, self.storage.root))[0] != identity:
                    raise StorageError("设备执行账户已改变")
                prepared = await _worker(account, {**probe, "op": "prepare", "plan": plan,
                    "cache_base": str(cache_base), "cache_base_identity": self.storage.cache_identity,
                    "namespace": self.namespace, "account": identity[3] if os.name == "nt" else identity[0]})
            except OSError as exc:
                raise StorageError("无法安全访问或创建工作区目录") from exc
            self._epoch(epoch)
            if (await asyncio.to_thread(_account, self.storage.root))[0] != identity:
                raise StorageError("设备执行账户已改变")
            token = secrets.token_urlsafe(32)
            self.leases[token] = Lease(epoch, scope, identity, service, prepared["workdir"], prepared["cache_dir"],
                                       {k: tuple(v) for k, v in prepared["identities"].items()}, self.clock())
            return {"lease_id": token, "workdir": prepared["workdir"], "cache_dir": prepared["cache_dir"],
                    "broad_workspace": prepared["broad_workspace"]}

    async def close(self, params, actual):
        epoch, scope = self._epoch(actual), self._scope(params)
        incoming = params.get("lease_id")
        if not isinstance(incoming, str) or not TOKEN.fullmatch(incoming):
            raise StorageError("工作区会话绑定无效")
        async with self.lock:
            self._prune(epoch)
            lease = self.leases.get(incoming)
            if lease and hmac.compare_digest(lease.scope, scope):
                self.leases.pop(incoming, None)
                await self._copy_io(self.copy_receiver.sweep, self.leases)
                self.closed_scopes[(epoch, scope)] = self.clock()
                if len(self.closed_scopes) > MAX_COMMANDS:
                    self.closed_scopes.pop(next(iter(self.closed_scopes)))
        # Revocation is idempotent and does not move or remove anything.
        return {"ok": True}

    async def _copy_io(self, fn, *args):
        # Do not release the authority lock early when a disconnect cancels
        # the coroutine: the already-started disk call must settle first.
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def copy_reap(self, *, close=False, unlocked=True):
        async with self.lock:
            if self.connection():
                self._prune(self.connection())
            await self._copy_io(self.copy_receiver.sweep, self.leases if unlocked and self.connection() and not close else {})

    async def copy_rpc(self, params, actual, prove, *, service, unlocked):
        epoch, scope = self._epoch(actual), self._scope(params)
        token, op = params.get("lease_id"), params.get("op")
        if not isinstance(token, str) or not TOKEN.fullmatch(token) or op not in (
                "stat_many", "mkdirs", "begin", "write", "end", "abort"):
            raise StorageError("复制需要有效的目标工作区权限")
        identity, account = await asyncio.to_thread(_account, self.storage.root)
        # Do not let a privileged Manager impersonate the plugin. A delegated
        # account needs its own long-lived streaming worker (not this receiver).
        if account is not None or self.storage.active.invalid:
            raise StorageError("此设备的配置账户暂不支持受限流式复制")
        async with self.lock:
            self._prune(epoch)
            await self._copy_io(self.copy_receiver.sweep, self.leases if unlocked() else {})
            self._epoch(epoch)
            if not unlocked():
                raise StorageError("目标设备已锁定或未启用文件传输")
            lease = self.leases.get(token)
            if not lease or lease.scope != scope or lease.service != service or service is None or lease.account != identity:
                raise StorageError("目标工作区已切换、撤销或过期，请重新选择")
            try:
                if op in ("stat_many", "mkdirs", "begin"):
                    base = params.get("base")
                    if op == "begin":
                        _, target = _relpath(base, params.get("rel", []), lease, self._denied())
                        await prove(str(target), require_dir=False)
                    elif op == "mkdirs":
                        rels = params.get("rels")
                        if not isinstance(rels, list) or len(rels) > 1000:
                            raise StorageError("复制文件列表大小无效")
                        for rel in rels:
                            _, target = _relpath(base, rel, lease, self._denied())
                            await prove(str(target), require_dir=False)
                    else:
                        _, target = _relpath(base, [], lease, self._denied())
                        await prove(str(target), require_dir=False)
                    self._epoch(epoch)
                    if not unlocked() or (await asyncio.to_thread(_account, self.storage.root))[0] != identity:
                        raise StorageError("目标设备锁定或执行账户已改变")
                    result = await self._copy_io(self.copy_receiver.metadata, op, params, token, lease, self._denied())
                else:
                    result = await self._copy_io(self.copy_receiver.data, op, params, token)
                lease.last_used = self.clock()
                return result
            except OSError as exc:
                raise StorageError("无法在目标工作区安全复制文件") from exc

    def _denied(self):
        return [str(self.storage.root / key) for key in
                (".anx", ".mcp-manager", "plugin-data", "agent-nexus.json", "mcp-manager.json")]

    def command_client_retired(self, client):
        self.commands = {key: value for key, value in self.commands.items() if key[3] is not client}

    def command_session(self, tool, args, *, actual, scope, service, client):
        self._scope({"scope": scope})
        epoch = self._epoch(actual)
        cutoff = self.clock() - IDLE_SECONDS
        self.commands = {key: value for key, value in self.commands.items() if key[0] == epoch and value[1] >= cutoff}
        if tool == "write_stdin" and (epoch, scope) in self.closed_scopes:
            raise StorageError("已撤销工作区，只能等待或取消这条已启动命令")
        owner = (epoch, scope, service, client)
        if tool == "exec_list":
            return {"session_jobs": {str(key[4]): value[0] for key, value in self.commands.items() if key[:4] == owner}}
        sid = args.get("session_id")
        key = (*owner, sid) if type(sid) is int else None
        if key is None or key not in self.commands:
            raise StorageError("命令会话已结束或不属于当前设备连接")
        job, _ = self.commands[key]
        # Internal wait URL tail must prove the specific job, not just its session id.
        if tool == "exec_tail" and args.get("job") != job:
            raise StorageError("命令会话的任务标识不匹配")
        self.commands[key] = (job, self.clock())
        return {**args, "job": job}

    def command_started(self, body, *, actual, scope, service, client):
        if not actual or actual != self.connection() or not isinstance(body, dict):
            return
        sid, job = body.get("session_id"), body.get("job")
        if type(sid) is not int or sid <= 0 or not isinstance(job, str) or not 1 <= len(job) <= 128:
            return
        key = (actual, scope, service, client, sid)
        if key not in self.commands and len(self.commands) >= MAX_COMMANDS:
            oldest = min(self.commands, key=lambda entry: self.commands[entry][1])
            self.commands.pop(oldest)
        self.commands[key] = (job, self.clock())

    async def native_command(self, args, *, token_present, requested, scope, actual, service):
        if self.storage.active.invalid:
            raise StorageError("存储配置无效，请重新保存并重启")
        self._scope({"scope": scope})
        command = args.get("cmd")
        if not isinstance(command, str):
            raise StorageError("请提供要运行的命令")
        epoch = self._epoch(actual)
        async with self.lock:
            self._prune(epoch)
            if not token_present:
                if (epoch, scope) in self.closed_scopes or any(lease.scope == scope for lease in self.leases.values()):
                    raise StorageError("已选择工作区，请使用有效的工作区权限")
                if needs_workspace(command):
                    raise StorageError("这条命令可能会创建或写入文件；请先用 use_workspace 选择工作区")
                return args
            lease = await self._verified_lease(requested, scope=scope, epoch=epoch, service=service)
            return {**args, "workdir": args.get("workdir") or lease.workdir}

    async def native_interaction(self, requested, *, scope, actual, service):
        if self.storage.active.invalid:
            raise StorageError("存储配置无效，请重新保存并重启")
        self._scope({"scope": scope})
        epoch = self._epoch(actual)
        async with self.lock:
            self._prune(epoch)
            await self._verified_lease(requested, scope=scope, epoch=epoch, service=service)

    async def _verified_lease(self, requested, *, scope, epoch, service):
        if not isinstance(requested, str) or not TOKEN.fullmatch(requested):
            raise StorageError("工作区权限无效，请重新选择工作区")
        lease = self.leases.get(requested)
        if not lease or not hmac.compare_digest(lease.scope, scope):
            raise StorageError("工作区权限无效，请重新选择工作区")
        identity, account = await asyncio.to_thread(_account, self.storage.root)
        if lease.account != identity or lease.service != service:
            raise StorageError("设备执行账户或内建文件服务已改变，工作区权限无效")
        try:
            await _worker(account, {"op": "verify_workspace", "uid": identity[0], "workdir": lease.workdir,
                                    "identity": lease.identities[lease.workdir]})
        except OSError as exc:
            raise StorageError("工作区目录不可用，请重新选择") from exc
        self._epoch(epoch)
        lease.last_used = self.clock()
        return lease

    async def edit_existing(self, args, *, scope, actual, prove):
        try:
            if self.storage.active.invalid:
                raise StorageError("存储配置无效，请重新保存并重启")
            epoch = self._epoch(actual)
            identity, account = await asyncio.to_thread(_account, self.storage.root)
            async with self.lock:
                self._prune(epoch)
                if (epoch, scope) in self.closed_scopes or any(lease.scope == scope for lease in self.leases.values()):
                    raise StorageError("已选择工作区，请使用有效的工作区权限")
                cwd = _local_path(args.get("workdir") or self.storage.active.work_directory or identity[2])
                path = _local_path(args.get("path"), cwd=cwd)
                await prove(str(path), require_dir=False)
                self._epoch(epoch)
                if (await asyncio.to_thread(_account, self.storage.root))[0] != identity:
                    raise StorageError("设备执行账户已改变")
                result = await _worker(account, {"op": "edit_existing", "uid": identity[0], "path": str(path),
                                                "args": args, "deny": self._denied()})
                return mcp_result(result)
        except StorageError as exc:
            return mcp_result(error=str(exc))
        except (OSError, ValueError, TypeError):
            return mcp_result(error="只能小幅编辑已存在的普通文本；新建请先选择工作区")

    async def write(self, tool, args, *, requested, scope, actual, prove, service=None):
        if tool not in WRITE_TOOLS:
            return mcp_result(error=UNSUPPORTED)
        if not isinstance(requested, str) or not TOKEN.fullmatch(requested) or not isinstance(scope, str):
            return mcp_result(error=READ_ONLY)
        try:
            epoch = self._epoch(actual)
            identity, account = await asyncio.to_thread(_account, self.storage.root)
            async with self.lock:
                self._prune(epoch)
                lease = self.leases.get(requested)
                if not lease or not hmac.compare_digest(lease.scope, scope):
                    raise StorageError(READ_ONLY)
                if lease.account != identity or lease.service != service:
                    raise StorageError("设备执行账户或内建文件服务已改变，工作区权限无效")
                self._epoch(epoch)
                cwd = _local_path(args.get("workdir") or lease.workdir, cwd=Path(lease.workdir))
                path = _local_path(args.get("path"), cwd=cwd)
                roots = (Path(lease.workdir), Path(lease.cache_dir))
                if not any(cwd.is_relative_to(root) for root in roots) or not any(
                        path.is_relative_to(root) for root in roots):
                    raise StorageError("只能写入选定工作区或本会话缓存")
                # Also prove the active built-in plugin's legacy allowed_roots;
                # the scoped executor never broadens that existing policy.
                await prove(str(path), require_dir=False)
                self._epoch(epoch)
                result = await _worker(account, {"op": "write", "uid": identity[0], "tool": tool,
                    "cwd": str(cwd), "workdir": lease.workdir, "cache_dir": lease.cache_dir,
                    "identities": lease.identities, "args": {**args, "path": str(path)},
                    "deny": self._denied()})
                lease.last_used = self.clock()
                return mcp_result(result)
        except StorageError as exc:
            return mcp_result(error=str(exc))
        except (OSError, ValueError, TypeError):
            return mcp_result(error=UNSUPPORTED)


async def _worker(account, request):
    if account is None:
        return await asyncio.to_thread(workspace_worker, request)
    from .agents.runner import _Proc
    from . import storage_policy
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    messages = []

    def line(stream, content):
        if stream == "stdout" and len(content) <= 8 * 1024 * 1024 and len(messages) < 1:
            messages.append(content)

    def exited(code):
        if not result.done():
            result.set_result(code)

    argv = [str(paths.anx_exe()), "__workspace-fileops"] if paths.is_frozen() else [
        paths.console_python(), "-I", str(Path(storage_policy.__file__).resolve())]
    encoded = json.dumps(request, ensure_ascii=False).encode("utf-8")
    if len(encoded) > 5 * 1024 * 1024:
        raise StorageError("工作区请求过大")
    env = account.env(paths.clean_env())
    for key in tuple(env):
        if key.upper().startswith(("ANX_", "MCPM_", "PYTHON")):
            env.pop(key, None)
    proc = _Proc(argv, cwd=account.home, env=env, run_as=account.popen_args(), loop=loop,
                 on_line=line, on_exit=exited, stdin_data=encoded, keep_stdin=False)
    try:
        code = await asyncio.wait_for(asyncio.shield(result), 30)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait_exit(2)
        raise
    if code != 0 or len(messages) != 1:
        raise StorageError("无法以设备执行账户访问工作区")
    answer = json.loads(messages[0])
    if "error" in answer:
        raise StorageError(str(answer["error"]))
    return answer["result"]
