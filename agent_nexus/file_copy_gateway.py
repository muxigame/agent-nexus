"""The gateway's side of ``file_copy`` (docs/design.md §18): pick who moves the bytes, start the
job there, and answer for it.

Who runs the job (the "runner"), in this order:

1. the source device (``push``) when it runs copy jobs (``fxjob/1``) and is not locked;
2. otherwise the destination device (``pull``) on the same terms;
3. both are the same device: a local copy job there;
4. otherwise the gateway itself pumps ``fx_read`` from the source into ``fx_put_*`` on the
   destination: any ``files/1`` device works, but every byte crosses the gateway (slow).

Between 1 and 2: when the side that would not run the job has no P2P hub (``remote-hub/1``) but
the other has, the other runs it, so the bytes can still go straight between the devices.

A device job's id starts with the runner's device id, so its status is asked from that device
even after the gateway restarted; a pump job lives in this process only.

Every call to a device has its own time limit, well inside an MCP client's patience (about 60 s):
a device that does not answer ``fxjob_start`` in time counts as a refusal (the next candidate,
else the pump, takes over, and the late job is cancelled), and a status that does not come back
answers ``unknown`` instead of hanging.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets

from .federation import RoutingError
from .features import FILES, FILES2, FXJOB, REMOTE_HUB, WORKSPACE_COPY, WORKSPACE_COPY_PULL
from .file_copy import TERMINAL, CopyJob, RelayEndpoint

log = logging.getLogger(__name__)
MAX_PUMPS = 2
PUMP_CONCURRENCY = 2
STATUS_WAIT_MAX_MS = 50000
DEVICE_WAIT_MAX_MS = 25000
#: time limits of the calls to a device (seconds)
START_TIMEOUT_S = 15.0
STATUS_GRACE_S = 5.0
CANCEL_TIMEOUT_S = 40.0
LIST_TIMEOUT_S = 15.0
#: a device's status long poll answered early without an end: wait at least this before asking again
POLL_MIN_S = 2.0
PUMP_NOTE = ("两端客户端都不支持后台复制任务或都已锁定，数据经网关中转，速度较慢（约 100 KB/s 量级）；"
             "升级客户端到 0.8.31 以上可走直连")


class PeerTransport:
    """``fx_*`` on a device over its link to this gateway (the pump's transport)."""

    def __init__(self, hub, agent_id: str):
        self.hub, self.agent_id = hub, agent_id

    async def rpc(self, method: str, params: dict, timeout: float | None = None) -> dict:
        from .file_transfer import TransferError
        result = await self.hub.peer(self.agent_id).call(method, params)
        if not isinstance(result, dict):
            raise TransferError("设备没有回应")
        if "error" in result:
            raise TransferError(str(result["error"]), 422, str(result.get("code") or ""),
                                {k: v for k, v in result.items() if k not in ("error", "code")})
        return result

    async def read(self, params: dict) -> tuple[bytes, dict]:
        result = await self.rpc("fx_read", params)
        return base64.b64decode(result.get("data") or ""), result

    async def write(self, upload_id: str, offset: int, data: bytes) -> dict:
        return await self.rpc("fx_put_write", {"id": upload_id, "offset": offset,
                                               "data": base64.b64encode(data).decode("ascii")})

    async def close(self) -> None:
        pass


class ScopedCopyTransport(PeerTransport):
    """Pin the real peers. A reconnect can never fall back to legacy writes."""

    DEST = {"fx_stat_many": "stat_many", "fx_mkdirs": "mkdirs", "fx_put_begin": "begin",
            "fx_put_write": "write", "fx_put_end": "end", "fx_put_abort": "abort"}
    READ = frozenset({"fx_walk", "fx_list", "fx_read", "fx_hash"})

    def __init__(self, hub, peer, grant, validate, *, target):
        super().__init__(hub, peer.agent_id)
        self.peer, self.grant, self.validate, self.target = peer, grant, validate, target

    async def rpc(self, method, params, timeout=None):
        from .file_transfer import TransferError
        if self.hub.peers.get(self.agent_id) is not self.peer:
            raise TransferError("设备重新连接，当前复制不能继续", 422, "locked")
        if method != "fx_put_abort":
            try:
                self.validate()
                if self.target and getattr(self.peer, "locked", False):
                    raise RoutingError("设备已锁定")
            except RoutingError as exc:
                raise TransferError(str(exc), 422, "locked") from exc
        if self.target:
            if method not in self.DEST:
                raise TransferError("目标只接收受限复制操作", 422, "locked")
            method, params = "workspace_copy", {**params, "op": self.DEST[method],
                      "scope": self.grant.handle, "lease_id": self.grant.lease_id}
        elif method not in self.READ:
            raise TransferError("复制来源仅允许读操作", 422, "locked")
        result = await asyncio.wait_for(self.peer.call(method, params), timeout or 30)
        if not isinstance(result, dict):
            raise TransferError("设备没有回应")
        if "error" in result:
            reason = result.get("code") or ""
            raise TransferError(str(result["error"]), 422, "locked" if reason == "workspace_copy_denied" else reason)
        return result


class FileCopyService:
    def __init__(self, hub, devices):
        self.hub = hub
        self.devices = devices
        self.pumps: dict[str, CopyJob] = {}
        self.scoped_owners: dict[str, tuple[str, str]] = {}
        self.scoped_pulls = {}
        self.tasks: set[asyncio.Task] = set()
        self.start_timeout = START_TIMEOUT_S
        self.status_grace = STATUS_GRACE_S
        self.cancel_timeout = CANCEL_TIMEOUT_S
        self.list_timeout = LIST_TIMEOUT_S

    async def _ask(self, peer, method: str, params: dict, timeout: float):
        """``peer.call`` within ``timeout``; a silent device is a RoutingError that says so."""
        try:
            return await asyncio.wait_for(peer.call(method, params), timeout)
        except asyncio.TimeoutError:
            raise RoutingError(f"{self.devices.display_name(peer.agent_id)} 在 {timeout:.0f} 秒内没有回应"
                               "（可能休眠或网络中断）") from None

    def _background(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # -- devices
    def _online(self, value: str):
        agent_id = self.devices.resolve(value)
        peer = self.hub.peers.get(agent_id)
        if peer is None:
            raise RoutingError(f"设备 {self.devices.label(agent_id)} 不在线")
        features = getattr(peer, "features", frozenset())
        if FILES not in features:
            raise RoutingError(f"{self.devices.label(agent_id)}：这台设备的客户端版本不支持文件传输（升级到 0.8.8 以上），"
                               "或设备上关闭了文件传输")
        return agent_id, peer

    def _names(self, snap: dict) -> dict:
        for side in ("src", "dst"):
            entry = snap.get(side)
            if isinstance(entry, dict) and entry.get("device"):
                entry["display_name"] = self.devices.display_name(entry["device"])
        if snap.get("runner_device"):
            snap["runner_display_name"] = self.devices.display_name(snap["runner_device"])
        return snap

    @staticmethod
    def _can_run(peer) -> bool:
        return FXJOB in getattr(peer, "features", frozenset()) and not getattr(peer, "locked", False)

    # -- start
    async def start(self, src: str, src_path: str, dst: str, dst_path: str, *, overwrite: bool = False,
                    route: str = "auto", concurrency: int | None = None) -> dict:
        if route not in ("auto", "p2p"):
            raise RoutingError("route must be auto or p2p")
        for name, value in (("src_path", src_path), ("dst_path", dst_path)):
            if not isinstance(value, str) or not value.strip():
                raise RoutingError(f"{name} is required (an absolute path on that device)")
        if concurrency is not None and not 1 <= int(concurrency) <= 8:
            raise RoutingError("concurrency must be 1-8")
        src_id, src_peer = self._online(src)
        dst_id, dst_peer = self._online(dst)
        spec = {"src_device": src_id, "src_path": src_path.strip(), "dst_device": dst_id, "dst_path": dst_path.strip(),
                "overwrite": bool(overwrite), "route": route}
        if concurrency is not None:
            spec["concurrency"] = int(concurrency)
        if src_id == dst_id:
            candidates = [("local", src_peer, [])] if self._can_run(src_peer) else []
        else:
            push = ("push", src_peer, sorted(dst_peer.features))
            pull = ("pull", dst_peer, sorted(src_peer.features))
            candidates = [c for c in (push, pull) if self._can_run(c[1])]
            if REMOTE_HUB not in dst_peer.features and REMOTE_HUB in src_peer.features:
                candidates.sort(key=lambda c: c[0] != "pull")  # only a pull can use a tunnel
        refusals = []
        for role, runner, peer_features in candidates:
            job_id = f"{runner.agent_id}:{secrets.token_urlsafe(9)}"
            try:
                answer = await self._ask(runner, "fxjob_start", {"spec": spec, "role": role,
                                                                 "peer_features": peer_features, "job_id": job_id},
                                         self.start_timeout)
            except RoutingError as exc:
                refusals.append(f"{self.devices.display_name(runner.agent_id)}: {exc}")
                # it may still start the job late: make sure it does not run beside the next try
                self._background(self._cancel_quietly(runner, job_id))
                continue
            if not isinstance(answer, dict):
                refusals.append(f"{self.devices.display_name(runner.agent_id)}: 没有回应")
                continue
            if "error" in answer:
                if answer.get("code") in ("locked", "busy"):
                    refusals.append(f"{self.devices.display_name(runner.agent_id)}: {answer['error']}")
                    continue
                raise RoutingError(str(answer["error"]))
            return self._names({**answer, "job_id": answer.get("job_id") or job_id, "src": {"device": src_id, "path": spec["src_path"]},
                                "dst": {"device": dst_id, "path": spec["dst_path"]},
                                "note": "数据在两台设备之间直接传输（直连或经中转设备，端到端加密），不经过网关时最快；"
                                        "用 file_copy_status 查看进度和实际线路",
                                **({"refused": refusals} if refusals else {})})
        if route == "p2p":
            reason = "；".join(refusals) or "两端客户端都不支持后台复制任务（需要 0.8.31 以上）"
            raise RoutingError(f"无法直连复制（route=p2p 不经网关中转）：{reason}")
        return self._pump(spec, src_peer, dst_peer, refusals)

    async def start_scoped(self, src, src_path, dst, dst_path, *, grant, validate, overwrite=False,
                           route="auto", concurrency=None):
        if route not in ("auto", "p2p"):
            raise RoutingError("route must be auto or p2p")
        if not all(isinstance(path, str) and path.strip() for path in (src_path, dst_path)):
            raise RoutingError("需要源和目标路径")
        if concurrency is not None and not 1 <= int(concurrency) <= 8:
            raise RoutingError("concurrency must be 1-8")
        src_id, src_peer = self._online(src)
        dst_id, dst_peer = self._online(dst)
        if dst_peer is not grant.peer or WORKSPACE_COPY not in dst_peer.features:
            raise RoutingError("目标设备不支持受限工作区复制或与所选工作区不匹配")
        if getattr(dst_peer, "locked", False):
            raise RoutingError("请先解锁目标设备")
        validate()
        spec = {"src_device": src_id, "src_path": src_path.strip(), "dst_device": dst_id, "dst_path": dst_path.strip(),
                "overwrite": bool(overwrite), "route": route, "concurrency": concurrency}
        if (src_peer is not dst_peer and FILES2 in src_peer.features and REMOTE_HUB in src_peer.features
                and WORKSPACE_COPY_PULL in dst_peer.features):
            offered = await self._start_pull(spec, src_peer, dst_peer, grant, validate)
            if offered is not None:
                return offered
        if route == "p2p":
            raise RoutingError("没有可用的受限 P2P 数据通道；未转为网关中转")
        # Only a definite pre-job refusal or missing capability permits this
        # fallback. Never create a second writer after a lost START response.
        source = ScopedCopyTransport(self.hub, src_peer, grant, validate, target=False)
        target = ScopedCopyTransport(self.hub, dst_peer, grant, validate, target=True)
        from .file_transfer import TransferError
        try:
            await target.rpc("fx_stat_many", {"base": dst_path.strip(), "rels": [], "keys": []})
        except TransferError as exc:
            raise RoutingError(exc.message) from exc
        validate()
        return self._pump(spec, src_peer, dst_peer, [], scoped=(source, target, grant))

    async def _start_pull(self, spec, source, dest, grant, validate):
        # Preserve only bounded in-memory control records; completed entries
        # are pruned before allocation and never revived as another runner.
        for job_id, row in tuple(self.scoped_pulls.items()):
            if len(self.scoped_pulls) < 50:
                break
            if row["terminal"] or self.hub.peers.get(row["dest"].agent_id) is not row["dest"]:
                self.scoped_pulls.pop(job_id, None)
                self.scoped_owners.pop(job_id, None)
        if len(self.scoped_pulls) >= 50:
            return None
        job_id = f"{dest.agent_id}:sc-{secrets.token_urlsafe(12)}"
        row = {"source": source, "dest": dest, "scope": grant.handle, "validate": validate,
               "terminal": False, "snapshot": None}
        self.scoped_pulls[job_id] = row
        self.scoped_owners[job_id] = (grant.actor, grant.handle)
        try:
            answer = await self._ask(dest, "workspace_copy_pull_start", {"job_id": job_id, "spec": spec,
                "scope": grant.handle, "lease_id": grant.lease_id, "source_features": sorted(source.features)}, 30)
            if not isinstance(answer, dict):
                raise RoutingError("没有收到目标的直连复制确认")
            if "error" in answer:
                if answer.get("code") == "pull_unavailable":
                    self.scoped_pulls.pop(job_id, None)
                    self.scoped_owners.pop(job_id, None)
                    return None
                raise RoutingError(str(answer["error"]))
            if answer.get("job_id") != job_id:
                raise RoutingError("目标没有确认本次直连复制任务")
            row["snapshot"] = self._names({**answer,
                "src": {"device": source.agent_id, "path": spec["src_path"]},
                "dst": {"device": dest.agent_id, "path": spec["dst_path"]},
                "note": "目标从来源 P2P 读取，网关只确认写权限；实际传输线路见任务状态"})
            validate()
            return row["snapshot"]
        except (Exception, asyncio.CancelledError):
            # On a missing/late reply remove authorization first; any target
            # that did start will fail its next destructive checkpoint.
            self.scoped_pulls.pop(job_id, None)
            self.scoped_owners.pop(job_id, None)
            self._background(self._cancel_pull_quietly(dest, job_id, grant.handle))
            raise

    async def _cancel_pull_quietly(self, peer, job_id, scope):
        if self.hub.peers.get(peer.agent_id) is peer:
            with contextlib.suppress(Exception):
                await self._ask(peer, "workspace_copy_pull_cancel", {"job_id": job_id, "scope": scope}, 10)

    def check_pull(self, peer, args):
        job_id, scope = args.get("job_id"), args.get("scope")
        row = self.scoped_pulls.get(job_id) if isinstance(job_id, str) else None
        if (args.get("stage") not in ("ready", "stat_many", "mkdirs", "begin", "write", "end")
                or row is None or row["terminal"] or row["dest"] is not peer or scope != row["scope"]
                or self.hub.peers.get(peer.agent_id) is not peer
                or self.hub.peers.get(row["source"].agent_id) is not row["source"]):
            raise RoutingError("当前直连复制的工作区授权无效")
        row["validate"]()
        return {"ok": True}

    async def _poll_pull(self, job_id, wait=0, *, cancel=False):
        row = self.scoped_pulls[job_id]
        peer = row["dest"]
        if row["terminal"] and row["snapshot"] is not None:
            return row["snapshot"]
        if self.hub.peers.get(peer.agent_id) is not peer:
            return {"job_id": job_id, "state": "unknown", "runner_device": peer.agent_id,
                    "message": "目标设备已重新连接，旧连接的任务不能继续写入"}
        method = "workspace_copy_pull_cancel" if cancel else "workspace_copy_pull_status"
        if cancel:
            # Disable fresh write permission before waiting on the target.
            row["validate"] = self._pull_cancelled
        snap = await self._ask(peer, method, {"job_id": job_id, "scope": row["scope"], "wait_ms": wait},
                               self.cancel_timeout if cancel else wait / 1000 + self.status_grace)
        if not isinstance(snap, dict) or snap.get("job_id") != job_id:
            error = snap.get("error") if isinstance(snap, dict) else None
            raise RoutingError(str(error or "无法确认直连复制任务"))
        row["snapshot"] = self._names(snap)
        row["terminal"] = snap.get("state") in TERMINAL
        return row["snapshot"]

    @staticmethod
    def _pull_cancelled():
        raise RoutingError("直连复制任务已取消")

    def scoped_owner(self, job_id, actor, handle):
        if not actor or not handle or self.scoped_owners.get(job_id) != (actor, handle):
            raise RoutingError("复制任务不属于当前已认证工作区")

    def scoped_list(self, actor, handle):
        if not actor or not handle:
            return {"jobs": []}
        jobs = []
        for job_id, owner in reversed(tuple(self.scoped_owners.items())):
            if owner != (actor, handle):
                continue
            if job_id in self.pumps:
                jobs.append(self._names(self.pumps[job_id].snapshot()))
            elif job_id in self.scoped_pulls and self.scoped_pulls[job_id]["snapshot"] is not None:
                jobs.append(self.scoped_pulls[job_id]["snapshot"])
        return {"jobs": jobs}

    async def _cancel_quietly(self, runner, job_id: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(runner.call("fxjob_cancel", {"job_id": job_id}), self.cancel_timeout)

    def _pump(self, spec: dict, src_peer, dst_peer, refusals: list, *, scoped=None) -> dict:
        running = sum(1 for job in self.pumps.values() if not job.done)
        if running >= MAX_PUMPS:
            raise RoutingError(f"网关上经中转的复制任务已有 {MAX_PUMPS} 个在运行，请稍后再试或升级设备客户端")
        job_id = f"gateway:{secrets.token_urlsafe(9)}"
        source, target, grant = scoped or (PeerTransport(self.hub, spec["src_device"]),
                                            PeerTransport(self.hub, spec["dst_device"]), None)
        src = RelayEndpoint(source, v2=FILES2 in src_peer.features)
        dst = RelayEndpoint(target, v2=bool(scoped) or FILES2 in dst_peer.features)
        same = spec["src_device"] == spec["dst_device"]
        job = CopyJob({**spec, "id": job_id, "same_device": same, "max_concurrency": PUMP_CONCURRENCY,
                       "concurrency": min(int(spec.get("concurrency") or PUMP_CONCURRENCY), PUMP_CONCURRENCY)},
                      src, dst, info={"mode": "gateway", "runner": "gateway", "runner_device": None})
        note = ("受限网关中转：目标持续复核所选工作区；切换、撤销或断线后未完成文件不续传"
                if scoped else PUMP_NOTE)
        job.warn(note)
        self.pumps[job_id] = job
        if grant is not None:
            self.scoped_owners[job_id] = (grant.actor, grant.handle)
        task = job.start()
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        self._prune()
        result = {"job_id": job_id, "state": job.state, "mode": "gateway", "runner": "gateway", "runner_device": None,
                  "src": {"device": spec["src_device"], "path": spec["src_path"]},
                  "dst": {"device": spec["dst_device"], "path": spec["dst_path"]}, "note": note,
                  "warning": "当前受限 MCP 复制只经网关中转" if scoped else "经网关中转：慢；大量数据请先升级两端客户端"}
        if refusals:
            result["refused"] = refusals
        return self._names(result)

    def _prune(self) -> None:
        done = [job_id for job_id, job in self.pumps.items() if job.done]
        for job_id in done[:-50]:
            self.pumps.pop(job_id, None)
            self.scoped_owners.pop(job_id, None)

    # -- status / cancel / list
    def _runner(self, job_id: str):
        if not isinstance(job_id, str) or ":" not in job_id:
            raise RoutingError("job_id is unknown; it is returned by file_copy")
        return job_id.split(":", 1)[0]

    async def status(self, job_id: str, wait_ms: int = 0, cap_ms: int | None = None) -> dict:
        """``cap_ms``: this caller's wait cap (``?wait_max=`` on its MCP URL, or a wait URL's segment);
        the device is asked in segments of ``DEVICE_WAIT_MAX_MS`` either way."""
        runner = self._runner(job_id)
        cap = int(getattr(self, "wait_max_ms", STATUS_WAIT_MAX_MS)) if cap_ms is None else int(cap_ms)
        wait_ms = max(0, min(int(wait_ms or 0), cap))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_ms / 1000.0
        if job_id in self.scoped_pulls:
            return await self._poll_pull(job_id, min(wait_ms, DEVICE_WAIT_MAX_MS))
        if job_id.split(":", 1)[1].startswith("sc-"):
            return {"job_id": job_id, "state": "unknown", "message": "原网关连接的直连复制任务不可恢复"}
        if runner == "gateway":
            job = self.pumps.get(job_id)
            if job is None:
                return {"job_id": job_id, "state": "unknown",
                        "message": "网关重启后不再知道这个经网关中转的任务；重新调用 file_copy 会跳过已复制的相同文件"}
            await job.wait_done(wait_ms / 1000.0)
            return self._names(job.snapshot())
        while True:
            peer = self.hub.peers.get(runner)
            if peer is None:
                return {"job_id": job_id, "state": "unknown", "runner_device": runner,
                        "runner_display_name": self.devices.display_name(runner),
                        "message": "运行任务的设备离线；任务在设备上继续/中断，设备上线后可再查询"}
            left_ms = max(0, int((deadline - loop.time()) * 1000))
            asked = min(left_ms, DEVICE_WAIT_MAX_MS)
            began = loop.time()
            try:
                snap = await self._ask(peer, "fxjob_status", {"job_id": job_id, "wait_ms": asked},
                                       asked / 1000.0 + self.status_grace)
            except RoutingError as exc:
                return {"job_id": job_id, "state": "unknown", "runner_device": runner,
                        "runner_display_name": self.devices.display_name(runner),
                        "message": f"查询失败：{exc}；稍后再查询，任务在设备上继续"}
            if not isinstance(snap, dict):
                raise RoutingError("设备没有回应")
            if "error" in snap:
                raise RoutingError(str(snap["error"]))
            if snap.get("state") in TERMINAL or loop.time() >= deadline - 0.05:
                return self._names(snap)
            took = loop.time() - began
            if took < POLL_MIN_S:  # an early answer (an older runner): do not busy-poll the device
                await asyncio.sleep(min(POLL_MIN_S - took, max(0.0, deadline - loop.time())))

    async def cancel(self, job_id: str) -> dict:
        runner = self._runner(job_id)
        if job_id in self.scoped_pulls:
            return await self._poll_pull(job_id, cancel=True)
        if job_id.split(":", 1)[1].startswith("sc-"):
            raise RoutingError("原网关连接的直连复制任务不再可控")
        if runner == "gateway":
            job = self.pumps.get(job_id)
            if job is None:
                raise RoutingError("没有这个复制任务（网关重启后经网关中转的任务不再保留）")
            await job.cancel()
            return self._names(job.snapshot())
        peer = self.hub.peers.get(runner)
        if peer is None:
            raise RoutingError(f"运行任务的设备 {self.devices.label(runner)} 不在线，暂时无法取消")
        answer = await self._ask(peer, "fxjob_cancel", {"job_id": job_id}, self.cancel_timeout)
        if not isinstance(answer, dict):
            raise RoutingError("设备没有回应")
        if "error" in answer:
            raise RoutingError(str(answer["error"]))
        return self._names(answer)

    async def list(self) -> dict:
        jobs = [self._names(job.snapshot()) for job in self.pumps.values()]
        peers = [peer for peer in list(self.hub.peers.values()) if FXJOB in getattr(peer, "features", frozenset())]

        async def ask(peer) -> list:
            with contextlib.suppress(Exception):
                answer = await asyncio.wait_for(peer.call("fxjob_list", {}), self.list_timeout)
                if isinstance(answer, dict) and isinstance(answer.get("jobs"), list):
                    return answer["jobs"]
            return []

        for found in await asyncio.gather(*(ask(peer) for peer in peers)):
            jobs.extend(self._names(snap) for snap in found if isinstance(snap, dict))
        jobs.sort(key=lambda snap: -(snap.get("created_at") or 0))
        summary = []
        for snap in jobs:
            summary.append({key: snap.get(key) for key in (
                "job_id", "state", "mode", "runner_device", "runner_display_name", "src", "dst", "files", "bytes",
                "created_at", "finished_at", "message") if key in snap})
        return {"jobs": summary}

    async def close(self) -> None:
        self.scoped_pulls.clear()
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.wait(set(self.tasks), timeout=10)


__all__ = ["FileCopyService", "PeerTransport"]
