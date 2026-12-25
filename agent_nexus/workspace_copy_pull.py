"""A target-side scoped copy pulls bytes; the peer only serves existing reads."""
from __future__ import annotations

import asyncio
import contextlib
import time

from .file_copy import CHUNK, CopyJob, Reader, RelayEndpoint, RelaySession
from .file_copy_device import LinkEndpoint
from .file_copy_gateway import ScopedCopyTransport
from .file_transfer import TransferError
from .storage_policy import StorageError

MAX_RUNNING = 2
MAX_RECORDS = 50


class LocalAuthorityTransport:
    def __init__(self, auth, local, checkpoint):
        self.auth, self.local, self.checkpoint = auth, local, checkpoint
        self.owner = set()
        self.count = 0
        self.elapsed = 0.0

    async def rpc(self, method, params, timeout=None):
        op = ScopedCopyTransport.DEST[method]
        if op == "abort":
            await self.local({**self.auth, **params, "op": op})
            self.owner.discard(params.get("id"))
            return {"ok": True}
        began = time.perf_counter()
        try:
            await self.checkpoint(op)
        except Exception as exc:
            raise TransferError("工作区授权已改变或无法在当前网关确认", 422, "locked") from exc
        finally:
            self.count += 1
            self.elapsed += time.perf_counter() - began
        try:
            answer = await self.local({**self.auth, **params, "op": op})
        except StorageError as exc:
            raise TransferError(str(exc), 422, "locked") from exc
        if op == "begin" and answer.get("id"):
            self.owner.add(answer["id"])
        if op == "end":
            self.owner.discard(params.get("id"))
        return answer

    async def write(self, upload_id, offset, data):
        import base64
        return await self.rpc("fx_put_write", {"id": upload_id, "offset": offset,
                                              "data": base64.b64encode(data).decode("ascii")})

    async def close(self):
        for upload_id in tuple(self.owner):
            try:
                await self.rpc("fx_put_abort", {"id": upload_id})
            except (StorageError, OSError):
                # Revocation removes/discards the exact token's parts at the receiver.
                pass


class LocalWriteEndpoint(RelayEndpoint):
    def session(self):
        return LocalWriteSession(self)


class LocalWriteSession(RelaySession):
    async def put(self, base, rel, *, open_source, **kwargs):
        # Wire frames are smaller than an authorized local disk chunk. Keep
        # bounded buffering (one chunk per worker) and gate every actual disk
        # write once, not once for every transport fragment.
        async def batched(offset):
            original = await open_source(offset)

            async def chunks():
                pending = bytearray()
                async with contextlib.aclosing(original.chunks) as stream:
                    async for part in stream:
                        view = memoryview(part)
                        while view:
                            take = min(CHUNK - len(pending), len(view))
                            pending.extend(view[:take])
                            view = view[take:]
                            if len(pending) == CHUNK:
                                yield bytes(pending)
                                pending.clear()
                    if pending:
                        yield bytes(pending)
            class BatchedReader(Reader):
                async def aclose(self):
                    try:
                        await super().aclose()
                    finally:
                        await original.aclose()
            return BatchedReader(original.meta, chunks(), original.digest, original.after)

        return await super().put(base, rel, open_source=batched, **kwargs)


class PullJobs:
    def __init__(self, routes, hub, device_id):
        self.routes, self.hub, self.device_id = routes, hub, device_id
        self.jobs = {}

    def running(self) -> bool:
        return any(not row[2].done for row in self.jobs.values())

    async def start(self, params, epoch, local):
        job_id, scope = params.get("job_id"), params.get("scope")
        spec = params.get("spec")
        if (not epoch or self.hub.connection_id != epoch or not isinstance(spec, dict)
                or not isinstance(job_id, str) or not job_id.startswith(self.device_id + ":sc-")
                or not isinstance(scope, str) or job_id in self.jobs
                or spec.get("dst_device") != self.device_id or spec.get("src_device") == self.device_id
                or spec.get("route") not in ("auto", "p2p") or
                not all(isinstance(spec.get(key), str) and spec[key] for key in ("src_device", "src_path", "dst_path"))):
            raise StorageError("直连复制任务绑定无效")
        features = params.get("source_features")
        if not isinstance(features, list) or "files/2" not in features:
            return {"error": "来源不支持直连文件读取", "code": "pull_unavailable"}
        if sum(not row[2].done for row in self.jobs.values()) >= MAX_RUNNING:
            return {"error": "目标直连复制任务太多", "code": "pull_unavailable"}

        async def checkpoint(stage):
            if self.hub.connection_id != epoch:
                raise StorageError("网关连接已改变")
            result = await self.hub.call("workspace_copy_check", {"job_id": job_id, "scope": scope, "stage": stage}, timeout=5)
            if self.hub.connection_id != epoch or result != {"ok": True}:
                raise StorageError("工作区授权不可用")

        auth = {key: params.get(key) for key in ("scope", "lease_id")}
        transport = LocalAuthorityTransport(auth, local, checkpoint)
        # Validate destination and route before allocating any child task or
        # stage. A refusal with pull_unavailable never wrote destination data.
        await transport.rpc("fx_stat_many", {"base": spec["dst_path"], "rels": [], "keys": []})
        try:
            link, _ = await asyncio.wait_for(self.routes.links.link(spec["src_device"]), 20)
        except (OSError, asyncio.TimeoutError, ValueError):
            link = None
        if link is None:
            return {"error": "来源没有可用的直连文件数据通道", "code": "pull_unavailable"}
        await checkpoint("ready")
        if job_id in self.jobs:
            raise StorageError("直连复制任务编号重复")
        if sum(not row[2].done for row in self.jobs.values()) >= MAX_RUNNING:
            return {"error": "目标直连复制任务太多", "code": "pull_unavailable"}
        # LinkEndpoint in P2P-only mode cannot silently fall back mid-job,
        # including on the auto path. A new relay job may be started only
        # following a definite, pre-job refusal above.
        source = LinkEndpoint(spec["src_device"], features, self.routes.links,
                              self.routes.client(spec["src_device"]), p2p_only=True)
        target = LocalWriteEndpoint(transport, v2=True, label="目标本机受限写入")
        for key in tuple(self.jobs):
            if len(self.jobs) < MAX_RECORDS:
                break
            if self.jobs[key][2].done:
                self.jobs.pop(key)
        if len(self.jobs) >= MAX_RECORDS:
            return {"error": "目标复制记录已达上限", "code": "pull_unavailable"}
        info = {"mode": "pull", "runner": "destination", "runner_device": self.device_id}
        job = CopyJob({**spec, "id": job_id, "max_concurrency": 2,
                       "concurrency": min(int(spec.get("concurrency") or 2), 2)},
                      source, target, info=info)
        self.jobs[job_id] = (epoch, scope, job, transport)
        job.start()
        return {"job_id": job_id, "state": job.state, **info}

    async def status(self, params, epoch, *, cancel=False):
        record = self.jobs.get(params.get("job_id"))
        if record is None or record[:2] != (epoch, params.get("scope")) or self.hub.connection_id != epoch:
            raise StorageError("直连复制任务不属于当前连接")
        _, _, job, transport = record
        if cancel:
            await job.cancel()
        else:
            wait = params.get("wait_ms", 0)
            await job.wait_done(min(25., max(0., int(wait) / 1000)))
        return {**job.snapshot(), "write_gate_checks": transport.count,
                "write_gate_total_ms": round(transport.elapsed * 1000, 1)}

    async def stop(self, epoch=None, scope=None):
        jobs = [row[2] for row in self.jobs.values() if not row[2].done
                and (epoch is None or row[0] == epoch) and (scope is None or row[1] == scope)]
        if jobs:
            await asyncio.gather(*(job.cancel() for job in jobs), return_exceptions=True)
