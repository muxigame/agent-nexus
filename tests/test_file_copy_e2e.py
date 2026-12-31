"""Real OAuth/MCP through a Gateway and two authenticated Device links."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import socket
import types
from pathlib import Path

import pytest

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.client.transports import StreamableHttpTransport

from agent_nexus import accounts, remote_cli
from agent_nexus.agent import HubLink, run_agent
from agent_nexus.inbox_web import InboxWeb
from agent_nexus.local_mcp import LocalMcp
from agent_nexus.web import LocalOnly
from agent_nexus.storage_policy import Storage
from agent_nexus.workspace_copy import Part
from agent_nexus.cloud import build_cloud_app
from agent_nexus.file_copy_device import CopyJobs, Links
from agent_nexus.file_share import CHUNK, FileShare

from test_console_m16 import oauth_config

SERVER = "SERVER_TOKEN"


async def start_gateway(app, listener=None):
    if listener is None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(.05)
    assert server.started
    return server, task, listener, port


async def real_cli_copy(local, source, dest, cwd):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    cfg = types.SimpleNamespace(host="127.0.0.1", port=port, root=local.root, mcp_local={})
    proxy = LocalMcp(cfg, local.status, local.hub, types.SimpleNamespace(locked=False))

    async def cloud(_request):
        return JSONResponse({"agent_id": "pc-a", "joined": True})

    app = LocalOnly(Starlette(routes=[Route("/mcp", proxy), Route("/api/cloud", cloud)]), "127.0.0.1", port)
    served, task, listener, port = await start_gateway(app, listener)
    try:
        assert proxy.state() == "ready", proxy.status()
        out, err = io.StringIO(), io.StringIO()
        code = await asyncio.to_thread(remote_cli.main,
                ["cp", source, dest, "--workspace", cwd], None, stdout=out, stderr=err,
                stdin=io.StringIO(""), env={"ANX_CONSOLE_URL": f"http://127.0.0.1:{port}"})
        assert code == 0 and "完成" in out.getvalue(), (code, out.getvalue(), err.getvalue())
    finally:
        served.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(task, 10)
        listener.close()


def device(tmp_path, name, port, token_env, *, jobs: bool):
    root = tmp_path / name
    home = root / "home"
    home.mkdir(parents=True)
    cloud = {"enabled": True, "agent_id": name, "url": f"ws://127.0.0.1:{port}", "token_env": token_env,
             "workspaces": {}}
    (root / "agent-nexus.json").write_text(json.dumps({"cloud": cloud}), encoding="utf-8")
    account = types.SimpleNamespace(home=str(home), session=None, uid=getattr(os, "getuid", lambda: 0)(), gid=getattr(os, "getgid", lambda: 0)())
    share = FileShare(account=lambda: account)
    hub = HubLink()
    hub.handlers.update(share.handlers())
    hub.extra_features = ("files/1", "files/2")
    hub.workspace_copy_unlocked = lambda: True
    cloud["workspaces"]["default"] = {"path": str(home), "mcp": "device"}
    cache = root / "cache"
    cache.mkdir()
    Storage(root).save({"work_directory": str(home), "cache_directory": str(cache)})
    plugin = FastMCP("Fixture real read permission")
    plugin._anx_workspace_native = True

    @plugin.tool
    def file_stat(path: str) -> dict:
        target = Path(path).resolve()
        assert target.is_relative_to(root.resolve())
        return {"status": "ok", "path": str(target), "exists": target.exists(),
                "type": "dir" if target.is_dir() else "file"}

    copy_jobs = None
    if jobs:
        async def no_tunnel(device_id):
            return None, "网关中转（测试里没有直连）"
        copy_jobs = CopyJobs(root, share, links=Links(no_tunnel, lambda d: None), me=lambda: name)
        hub.handlers.update(copy_jobs.handlers())
        hub.extra_features = (*hub.extra_features, "fxjob/1")
    return types.SimpleNamespace(root=root, home=home, cloud=cloud, hub=hub, share=share, jobs=copy_jobs, status={}, transports={"device": plugin})


def digests(root):
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            for p in sorted(root.rglob("*")) if not p.name.endswith(".anxpart")}


async def wait_done(client, job_id, handle):
    for _ in range(60):
        status = (await client.call_tool("file_copy_status", {"job_id": job_id, "wait_ms": 10000, "workspace_id": handle})).data
        if status["state"] not in ("queued", "scanning", "copying", "finishing"):
            return status
    raise AssertionError(status)


async def test_an_agent_copies_a_folder_between_devices_through_the_mcp_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    monkeypatch.setenv("TOKEN_A", "a" * 40)
    monkeypatch.setenv("TOKEN_B", "b" * 40)
    config = oauth_config(tmp_path, monkeypatch, stateless=True)
    config["agents"] = {"pc-a": "TOKEN_A", "pc-b": "TOKEN_B"}
    app = build_cloud_app(config, tmp_path)
    provider = InboxWeb(app.state.gateway, app.state.mcp, config).provider
    owner = provider.issue("copy-owner", ["tools"]).access_token
    other = provider.issue("copy-other", ["tools"]).access_token
    server, server_task, listener, port = await start_gateway(app)
    a = device(tmp_path, "pc-a", port, "TOKEN_A", jobs=True)
    a.hub.workspace_copy_unlocked = None  # Source supports legacy read/file jobs, not scoped destination writes.
    b = device(tmp_path, "pc-b", port, "TOKEN_B", jobs=False)
    candles = a.home / "candles"
    for year in ("2021", "2022"):
        (candles / year).mkdir(parents=True)
        for day in range(15):
            (candles / year / f"{day:02d}.csv").write_bytes(os.urandom(day * 977 + 3))
    (candles / "2022" / "whole.bin").write_bytes(os.urandom(2 * CHUNK + 12345))
    (candles / "empty").mkdir()
    agents = []
    try:
        for node in (a, b):
            ready = asyncio.Event()
            agents.append(asyncio.create_task(run_agent(node.root, node.cloud, transports=node.transports, ready=ready, hub=node.hub, status=node.status)))
            await asyncio.wait_for(ready.wait(), 20)
        for _ in range(100):
            if a.hub.available and b.hub.available:
                break
            await asyncio.sleep(0.05)
        origin = f"http://127.0.0.1:{port}/mcp"
        async with Client(StreamableHttpTransport(origin, auth=owner)) as client, \
                Client(StreamableHttpTransport(origin, auth=other)) as outsider:
            selected = (await client.call_tool("use_device", {"device_id": "pc-b"})).data["workspace_id"]
            base = {"src_device": "pc-a", "src_path": str(candles), "dst_device": "pc-b",
                    "dst_path": str(b.home) + "/"}
            with pytest.raises(ToolError, match="use_workspace"):
                await client.call_tool("file_copy", {**base, "workspace_id": selected})
            opened = (await client.call_tool("use_workspace", {"workspace_id": selected,
                                                               "workdir": str(b.home)})).data
            handle = opened["workspace_id"]
            args = {**base, "workspace_id": handle}
            with pytest.raises(ToolError, match="不属于"):
                await outsider.call_tool("file_copy", args)
            with pytest.raises(ToolError, match="P2P"):
                await client.call_tool("file_copy", {**args, "route": "p2p"})
            with pytest.raises(ToolError, match="不在"):
                await client.call_tool("file_copy", {**args, "dst_path": str(b.root / "outside")})
            assert not (b.root / "outside").exists()
            old = (await client.call_tool("use_device", {"device_id": "pc-a"})).data["workspace_id"]
            old = (await client.call_tool("use_workspace", {"workspace_id": old, "workdir": str(a.home)})).data["workspace_id"]
            with pytest.raises(ToolError, match="不支持"):
                await client.call_tool("file_copy", {**args, "dst_device": "pc-a",
                                       "dst_path": str(a.home / "not-created"), "workspace_id": old})
            assert not (a.home / "not-created").exists()

            started = (await client.call_tool("file_copy", args)).data
            assert started["mode"] == "gateway" and started["runner_device"] is None
            status = await wait_done(client, started["job_id"], handle)
            assert status["state"] == "completed", status
            assert status["verified"] == "sha256" and status["files"]["done"] == 31
            assert digests(b.home / "candles") == digests(candles)
            assert not list(b.home.rglob(".anx-owned-copy-*"))

            rerun = (await client.call_tool("file_copy", args)).data
            assert (await wait_done(client, rerun["job_id"], handle))["files"]["skipped"] == 31
            cache = Path(opened["cache_dir"]) / "cached.csv"
            source = candles / "2022" / "03.csv"
            copied = (await client.call_tool("file_copy", {**args, "src_path": str(source), "dst_path": str(cache)})).data
            assert (await wait_done(client, copied["job_id"], handle))["state"] == "completed"
            assert cache.read_bytes() == source.read_bytes()
            with pytest.raises(ToolError, match="不属于"):
                await outsider.call_tool("file_copy_status", {"job_id": started["job_id"], "workspace_id": handle})
            assert not (await outsider.call_tool("file_copy_list", {"workspace_id": handle})).data["jobs"]

            # Block the second data packet using the actual receiver fixture;
            # wait until a part exists, revoke, and allow the request to settle.
            import time
            from threading import Event
            written = Event()
            normal = Part.write
            def slower(self, offset, data):
                result = normal(self, offset, data)
                written.set()
                time.sleep(.1)
                return result
            monkeypatch.setattr(Part, "write", slower)
            huge = candles / "2022" / "whole.bin"
            revoked_dest = b.home / "revoked.bin"
            kicked = (await client.call_tool("file_copy", {**args, "src_path": str(huge),
                                                           "dst_path": str(revoked_dest)})).data
            assert await asyncio.to_thread(written.wait, 10)
            await client.call_tool("release_workspace", {"workspace_id": handle})
            stopped = await wait_done(client, kicked["job_id"], handle)
            assert stopped["state"] in ("failed", "completed_with_errors"), stopped
            assert not revoked_dest.exists() and not list(b.home.rglob(".anx-owned-copy-*"))
            with pytest.raises(ToolError, match="工作区"):
                await client.call_tool("file_copy", args)

            second = (await client.call_tool("use_device", {"device_id": "pc-b"})).data["workspace_id"]
            second = (await client.call_tool("use_workspace", {"workspace_id": second, "workdir": str(b.home)})).data["workspace_id"]
            written.clear()
            switch_dest = b.home / "switch.bin"
            kicked = (await client.call_tool("file_copy", {**args, "workspace_id": second,
                                        "src_path": str(huge), "dst_path": str(switch_dest)})).data
            assert await asyncio.to_thread(written.wait, 10)
            fresh = (await client.call_tool("use_workspace", {"workspace_id": second,
                                                               "workdir": str(b.home / "another-project")})).data
            stopped = await wait_done(client, kicked["job_id"], second)
            assert stopped["state"] in ("failed", "completed_with_errors"), stopped
            assert not switch_dest.exists() and not list(b.home.rglob(".anx-owned-copy-*"))
            own = Path(fresh["workdir"]) / "fresh.csv"
            result = (await client.call_tool("file_copy", {**args, "workspace_id": fresh["workspace_id"],
                                           "src_path": str(source), "dst_path": str(own)})).data
            assert (await wait_done(client, result["job_id"], fresh["workspace_id"]))["state"] == "completed"
            assert own.read_bytes() == source.read_bytes()
        cli_target = b.home / "from-cli.csv"
        await real_cli_copy(a, f".:{source}", f"pc-b:{cli_target}", str(b.home))
        assert cli_target.read_bytes() == source.read_bytes()
    finally:
        for task in agents:
            task.cancel()
        for task in agents:
            with contextlib.suppress(BaseException):
                await task
        server.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(server_task, 10)
        listener.close()


@contextlib.asynccontextmanager
async def isolated_update_rounds(monkeypatch, sources):
    """Drive real update loops without replacing sleep on the network event loop."""
    from agent_nexus import auto_update

    now = [1000.0]
    check_return = asyncio.Event()
    checks, samples = asyncio.Queue(), asyncio.Queue()
    permits = {root: asyncio.Event() for root in sources}
    installs = []

    async def sleep(_seconds):
        root = asyncio.current_task().get_name()
        samples.put_nowait(root)
        await permits[root].wait()
        permits[root].clear()

    async def check(root):
        checks.put_nowait(str(root))
        await check_return.wait()
        return {"result": "available", "version": "99.0.1", "via": "package"}

    async def apply(root, via):
        installs.append(str(root))
        return {"result": "installed", "version": "99.0.1"}

    async def drain(queue):
        return {await asyncio.wait_for(queue.get(), 10) for _ in sources}

    async def advance(seconds):
        now[0] += seconds
        for permit in permits.values():
            permit.set()

    with monkeypatch.context() as patch:
        patch.setattr(auto_update, "asyncio", types.SimpleNamespace(sleep=sleep))
        patch.setattr(auto_update, "_deferrals", {})
        patch.setattr(auto_update, "mode", lambda _root: "auto")
        patch.setattr(auto_update.linux_update, "ANDROID", False)
        patch.setattr(auto_update.desktop, "read_update", lambda _root: {"available": True})
        patch.setattr(auto_update, "check_once", check)
        patch.setattr(auto_update, "apply_once", apply)
        tasks = [asyncio.create_task(auto_update.loop(Path(root), busy=busy, clock=lambda: now[0],
                                                     wall=lambda: now[0]), name=root)
                 for root, busy in sources.items()]
        try:
            assert await drain(samples) == set(sources)
            await advance(auto_update.FIRST_CHECK_S)
            assert await drain(checks) == set(sources)
            yield types.SimpleNamespace(release=check_return.set, advance=advance,
                                        sampled=lambda: drain(samples), installs=installs, now=now)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)



async def test_scoped_pull_uses_real_getx_and_rechecks_commit_after_revocation(tmp_path, monkeypatch):
    """Two live device connections; secure file frames on local sockets, no native punch."""
    import time
    from agent_nexus.remote_hub import Path as HubPath, RemoteHub

    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    monkeypatch.setenv("TOKEN_A", "a" * 40)
    monkeypatch.setenv("TOKEN_B", "b" * 40)
    config = oauth_config(tmp_path, monkeypatch, stateless=True)
    config["agents"] = {"pc-a": "TOKEN_A", "pc-b": "TOKEN_B"}
    app = build_cloud_app(config, tmp_path)
    gateway = app.state.gateway
    provider = InboxWeb(gateway, app.state.mcp, config).provider
    owner = provider.issue("pull-owner", ["tools"]).access_token
    foreign = provider.issue("pull-outsider", ["tools"]).access_token
    server, server_task, listener, port = await start_gateway(app)
    a = device(tmp_path, "pc-a", port, "TOKEN_A", jobs=False)
    b = device(tmp_path, "pc-b", port, "TOKEN_B", jobs=True)
    a.hub.extra_features = (*a.hub.extra_features, "remote-hub/1")
    remote = RemoteHub(terminals=None, files=a.share)
    data_ops = []
    legacy_reads = []
    original_files = remote._files
    original_http_read = a.hub.handlers["fx_read"]

    async def inspect_files(request, caller, reader, writer):
        data_ops.append(request.get("op"))
        return await original_files(request, caller, reader, writer)

    async def inspect_read(params):
        legacy_reads.append(params.get("offset"))
        return await original_http_read(params)

    remote._files = inspect_files
    a.hub.handlers["fx_read"] = inspect_read
    await remote.start()
    links_open = [True]
    lan = json.loads(os.environ["ANX_SCOPED_PULL_LAN_FIXTURE"]) if "ANX_SCOPED_PULL_LAN_FIXTURE" in os.environ else None
    proxy = None
    bridges = set()
    if lan is not None:
        import ipaddress
        from agent_nexus.remote_hub import splice
        ip = ipaddress.ip_address(lan["ip"])
        assert ip.version == 4 and any(ip in ipaddress.ip_network(net) for net in
                                       ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        assert 1024 <= lan["port"] < 65536
        async def bridge(reader, writer):
            task = asyncio.current_task()
            bridges.add(task)
            try:
                incoming, outgoing = await asyncio.open_connection(str(ip), lan["port"])
                await splice(reader, writer, incoming, outgoing)
            finally:
                writer.close()
                bridges.discard(task)
        proxy = await asyncio.start_server(bridge, "127.0.0.1", 0)

    async def link(source):
        assert source == "pc-a"
        if not links_open[0]:
            return None, "fixture route unavailable"
        if proxy is not None:
            port = proxy.sockets[0].getsockname()[1]
            return (HubPath(port, resume=True), "直连（隔离私网）", lan["tickets"].pop(0)), "直连（隔离私网）"
        ticket = (await remote.issue({"service": "files", "from": "pc-b"}))["ticket"]
        return (HubPath(remote.port, resume=True), "直连（隔离回环）", ticket), "直连（隔离回环）"

    async def close_unused():
        pass
    b.hub.workspace_copy_routes = types.SimpleNamespace(links=Links(link, lambda _: None),
        client=lambda _: types.SimpleNamespace(close=close_unused))
    # LinkEndpoint may close the unused relay reader, but no write or read
    # whatsoever is available through this fake relay client.
    a_source = a.home / "source.bin"
    a_source.write_bytes((bytes(range(256)) * 16416) if lan is not None else os.urandom(4 * CHUNK + 8192))
    agents = []
    held, release = asyncio.Event(), asyncio.Event()
    original_hub_call = gateway.hub_call
    hold_finish = [False]

    async def inspect_hub_call(peer, params):
        if (hold_finish[0] and params.get("op") == "workspace_copy_check"
                and params.get("args", {}).get("stage") == "end"):
            held.set()
            await asyncio.wait_for(release.wait(), 5)
        return await original_hub_call(peer, params)

    monkeypatch.setattr(gateway, "hub_call", inspect_hub_call)
    try:
        for node in (a, b):
            ready = asyncio.Event()
            agents.append(asyncio.create_task(run_agent(node.root, node.cloud, transports=node.transports,
                                                        ready=ready, hub=node.hub, status=node.status)))
            await asyncio.wait_for(ready.wait(), 20)
        origin = f"http://127.0.0.1:{port}/mcp"
        async with Client(StreamableHttpTransport(origin, auth=owner)) as client, \
                Client(StreamableHttpTransport(origin, auth=foreign)) as other:
            async def new_scope():
                read = (await client.call_tool("use_device", {"device_id": "pc-b"})).data["workspace_id"]
                write = (await client.call_tool("use_workspace", {"workspace_id": read, "workdir": str(b.home)})).data
                return write["workspace_id"]
            handle = await new_scope()
            def args(name, *, workspace=handle, route="p2p"):
                return {"src_device": "pc-a", "src_path": lan["file"] if lan is not None else str(a_source),
                        "dst_device": "pc-b", "dst_path": str(b.home / name), "workspace_id": workspace, "route": route}
            started_at = time.monotonic()
            started = (await client.call_tool("file_copy", args("direct.bin"))).data
            assert started["mode"] == "pull" and started["runner_device"] == "pc-b"
            status = await wait_done(client, started["job_id"], handle)
            elapsed = time.monotonic() - started_at
            assert status["state"] == "completed" and status["verified"] == "sha256", status
            assert status["write_gate_checks"] >= 7 and status["write_gate_total_ms"] >= 0
            assert not legacy_reads
            if lan is None:
                assert "getx" in data_ops and not {"put", "putx", "mkdirs"}.intersection(data_ops)
            assert any("直连" in route["route"] for route in status["routes"])
            assert (b.home / "direct.bin").read_bytes() == a_source.read_bytes()
            print(f"isolated direct pull {elapsed:.3f}s; gate {status['write_gate_checks']} checks "
                  f"{status['write_gate_total_ms']}ms; bytes {a_source.stat().st_size}")
            with pytest.raises(ToolError, match="不属于"):
                await other.call_tool("file_copy_status", {"job_id": started["job_id"], "workspace_id": handle})
            assert gateway.file_copy.scoped_list(gateway.file_copy.scoped_owners[started["job_id"]][0], handle)["jobs"]

            if lan is not None:
                return  # physical fixture: only the independent positive data path
            from agent_nexus import auto_update

            # A gateway coordinating direct pull owns no local transfer. Both actual
            # devices remain busy after all data frames, during target commit checks.
            clock = [1000.0]
            gateway_root = tmp_path / "update-coordinator"
            busy = {
                str(a.root): lambda: auto_update.busy_reasons(remote=remote, share=a.share, now=clock[0]),
                str(b.root): lambda: auto_update.busy_reasons(copies=b.jobs, pulls=b.hub.local_copy_pull,
                                                                  share=b.share, now=clock[0]),
                str(gateway_root): lambda: auto_update.busy_reasons(now=clock[0]),
            }
            for _ in range(50):
                if not remote.active.get("files"):
                    break
                await asyncio.sleep(.01)
            assert all(not source() for source in busy.values())
            async with isolated_update_rounds(monkeypatch, busy) as updates:
                clock = updates.now
                hold_finish[0] = True
                copy = (await client.call_tool("file_copy", args("update-direct.bin"))).data
                assert copy["mode"] == "pull"
                await asyncio.wait_for(held.wait(), 10)
                assert remote.active.get("files") and b.hub.local_copy_pull.running()
                assert not b.jobs.running()  # The old CopyJobs collection does not see scoped pulls.
                assert list(b.home.rglob(".anx-owned-copy-*"))
                assert not (b.home / "update-direct.bin").exists()
                assert gateway.file_copy.scoped_pulls[copy["job_id"]]["terminal"] is False
                updates.release()  # Check started while idle and returns while copying.
                assert await updates.sampled() == set(busy)
                assert updates.installs == [str(gateway_root)]
                for root in (a.root, b.root):
                    assert auto_update.deferral_status(root)["deferred"]
                    notice = auto_update.pending_mcp_notice(root, mcp_label="mcp",
                        activity=lambda: [*busy[str(root)](), "mcp"])
                    assert notice is None
                await updates.advance(auto_update.TRANSFER_RECENT_S + 1)
                assert await updates.sampled() == set(busy)
                assert updates.installs == [str(gateway_root)]
                assert all(busy[str(root)]() for root in (a.root, b.root))
                release.set()
                assert (await wait_done(client, copy["job_id"], handle))["state"] == "completed"
                for _ in range(50):
                    if not remote.active.get("files"):
                        break
                    await asyncio.sleep(.01)
                assert not remote.active.get("files") and not b.hub.local_copy_pull.running()
                assert all(not source() for source in busy.values())
                await updates.advance(auto_update.TICK_S)
                assert await updates.sampled() == set(busy)
                assert updates.installs == [str(gateway_root)]
                await updates.advance(auto_update.IDLE_S)
                assert await updates.sampled() == set(busy)
                assert set(updates.installs) == set(busy)
            held.clear()
            release.clear()

            # Explicit cancellation also closes the actual source stream and removes
            # the local target job from the update-busy feed before any final write.
            cancelled = (await client.call_tool("file_copy", args("cancelled-direct.bin"))).data
            await asyncio.wait_for(held.wait(), 10)
            assert remote.active.get("files") and b.hub.local_copy_pull.running()
            try:
                cancel = (await client.call_tool("file_copy_cancel", {
                    "job_id": cancelled["job_id"], "workspace_id": handle})).data
                assert cancel["state"] == "cancelled", cancel
            finally:
                release.set()
            for _ in range(50):
                if not remote.active.get("files"):
                    break
                await asyncio.sleep(.01)
            assert not remote.active.get("files") and not b.hub.local_copy_pull.running()
            assert not (b.home / "cancelled-direct.bin").exists()
            held.clear()
            release.clear()

            hold_finish[0] = True
            before = len(data_ops)
            pending = (await client.call_tool("file_copy", args("revoked-direct.bin", route="auto"))).data
            assert pending["mode"] == "pull"
            await asyncio.wait_for(held.wait(), 10)
            # A real target part exists but no final name is visible before
            # the commit authorization round-trip resolves.
            assert list(b.home.rglob(".anx-owned-copy-*")) and not (b.home / "revoked-direct.bin").exists()
            await client.call_tool("release_workspace", {"workspace_id": handle})
            release.set()
            stopped = await wait_done(client, pending["job_id"], handle)
            assert stopped["state"] in ("failed", "completed_with_errors"), stopped
            assert "getx" in data_ops[before:] and not legacy_reads
            assert not (b.home / "revoked-direct.bin").exists() and not list(b.home.rglob(".anx-owned-copy-*"))
            assert not gateway.file_copy.scoped_pulls[pending["job_id"]]["snapshot"].get("error")
            for _ in range(50):
                if not remote.active.get("files"):
                    break
                await asyncio.sleep(.01)
            assert not remote.active.get("files") and not b.hub.local_copy_pull.running()
            await asyncio.sleep(.1)

            hold_finish[0] = False
            replacement = await new_scope()
            links_open[0] = False
            with pytest.raises(ToolError, match="P2P"):
                await client.call_tool("file_copy", args("no-route.bin", workspace=replacement))
            assert not (b.home / "no-route.bin").exists() and not legacy_reads
            fallback = (await client.call_tool("file_copy", args("relay.bin", workspace=replacement, route="auto"))).data
            assert fallback["mode"] == "gateway"
            assert (await wait_done(client, fallback["job_id"], replacement))["state"] == "completed"
            assert legacy_reads and (b.home / "relay.bin").read_bytes() == a_source.read_bytes()
    finally:
        release.set()
        for task in agents:
            task.cancel()
        for task in agents:
            with contextlib.suppress(BaseException):
                await task
        if proxy is not None:
            proxy.close()
            await proxy.wait_closed()
            for task in tuple(bridges):
                task.cancel()
            if bridges:
                await asyncio.gather(*tuple(bridges), return_exceptions=True)
        await remote.close()
        server.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(server_task, 10)
        listener.close()
