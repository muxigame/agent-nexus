"""Cold recovery across actual process exits. Loopback only; no installed profile or screen."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
import json
import os
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import pytest

from agent_nexus import agent, join, peer_trust as trust, remote_hub
from agent_nexus.cloud import build_cloud_app
from agent_nexus.peer_console import PeerRuntime


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _emit(value):
    print(json.dumps(value), flush=True)


async def _poll(check, seconds=15):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(.025)


async def _worker(kind, root):
    async def tool(service):
        return {"device": root.name, "service": service}

    peer = PeerRuntime(root, None, SimpleNamespace(locked=False, require_unlocked=lambda: None))
    central = None
    if kind == "center":
        hub = agent.HubLink()
        host = remote_hub.RemoteHub(None)
        hub.extra_features = (remote_hub.FEATURE, "resume/1")
        hub.handlers.update(host.handlers())
        central = asyncio.create_task(agent.run_configured_agent(root, hub=hub))
    else:
        await peer.boot()
        if peer.service:
            peer.service.tool = tool
    _emit({"pid": os.getpid(), "listener": peer.listener, "relay": bool(peer.service and peer.service.relay)})
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            msg = json.loads(line)
            op, args = msg["op"], msg["args"]
            if op == "stop":
                return
            try:
                if op == "configure":
                    port, = args
                    await peer.save({"enabled": True, "bind": "127.0.0.1", "port": port,
                                     "contacts": [f"anx+tls://127.0.0.1:{port}"], "relays": {}})
                    peer.service.tool = tool
                    value = peer.device_id
                elif op == "identity":
                    value = peer.device_id
                elif op == "create":
                    value = peer.store.create("Cold restart fixture")
                elif op == "invite":
                    value = peer.store.invite(args[0], peer.contacts)
                elif op == "join":
                    value = await peer.service.join(*args)
                elif op == "grant":
                    peer.store.grant(*args)
                    value = True
                elif op == "known":
                    value = peer.store.known_peer(*args)[1]
                elif op == "refresh":
                    await peer.service.refresh_contact(*args)
                    value = True
                elif op == "call":
                    value = await peer.service.call(*args)
                elif op == "configured":
                    _, url, _ = agent.connection_settings(join.cloud_config(root), root)
                    value = {"url": url, "connected": hub.available}
                elif op == "connected":
                    await _poll(lambda: hub.available)
                    value = True
                elif op == "ticket":
                    value = await hub.call("remote_ticket", {"device_id": args[0], "service": "terminal"})
                else:
                    raise AssertionError("unknown fixture action")
                _emit({"result": value})
            except (trust.PeerError, agent.RoutingError):
                _emit({"refused": True})
    finally:
        await peer.stop()
        if central is not None:
            central.cancel()
            with suppress(asyncio.CancelledError):
                await central


class _Node:
    def __init__(self, proc):
        self.proc = proc

    async def recv(self):
        line = await asyncio.wait_for(self.proc.stdout.readline(), 25)
        assert line, "fixture exited before responding"
        return json.loads(line)

    async def cmd(self, op, *args):
        self.proc.stdin.write(json.dumps({"op": op, "args": args}).encode() + b"\n")
        await self.proc.stdin.drain()
        return await self.recv()

    async def call(self, op, *args):
        answer = await self.cmd(op, *args)
        assert "result" in answer, (op, "refused")
        return answer["result"]


@asynccontextmanager
async def _node(kind, root, *options):
    root.mkdir(exist_ok=True)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    child = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).resolve()),
               kind, str(root), *(str(arg) for arg in options), env=env,
               stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    node = _Node(child)
    try:
        node.state = await node.recv()
        yield node
    finally:
        if child.returncode is None:
            with suppress(BrokenPipeError, ConnectionResetError):
                child.stdin.write(b'{"op":"stop","args":[]}\n')
                await child.stdin.drain()
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 8)
            except TimeoutError:
                child.terminate()  # This isolated subprocess only, after normal stop failed.
                await child.wait()
                raise
        assert child.returncode == 0


@pytest.fixture
def network_roots(tmp_path):
    # Purge fixture credentials at the end of this run, not at pytest's retention horizon.
    with TemporaryDirectory(dir=tmp_path, prefix="cold-network-") as path:
        yield Path(path)


def test_independent_endpoints_and_membership_restore_after_cold_restart(network_roots):
    tmp_path = network_roots

    async def case():
        owner, joined = tmp_path / "creator", tmp_path / "joined"
        ap, bp = _port(), _port()
        while bp == ap:
            bp = _port()
        async with _node("peer", owner) as a, _node("peer", joined) as b:
            aid, bid = await a.call("configure", ap), await b.call("configure", bp)
            identity = await a.call("create")
            code = await a.call("invite", identity)
            assert trust.inspect_invite(code)["contacts"] == [f"anx+tls://127.0.0.1:{ap}"]
            assert await b.call("join", code) == identity
            await a.call("grant", identity, bid, ["mcp.device_info"])
            await b.call("grant", identity, aid, ["mcp.device_info"])
            assert (await b.call("call", identity, aid, "mcp.device_info"))["device"] == "creator"
            old_a, old_b = a.state["pid"], b.state["pid"]
        async with _node("peer", owner) as a, _node("peer", joined) as b:
            assert a.state["pid"] != old_a and b.state["pid"] != old_b
            assert a.state["listener"] == ["127.0.0.1", ap] and not a.state["relay"]
            assert b.state["listener"] == ["127.0.0.1", bp] and not b.state["relay"]
            assert await a.call("identity") == aid and await b.call("identity") == bid
            assert await b.call("known", identity, aid) == [f"anx+tls://127.0.0.1:{ap}"]
            assert await a.call("known", identity, bid) == [f"anx+tls://127.0.0.1:{bp}"]
            cold = time.perf_counter()
            assert (await b.call("call", identity, aid, "mcp.device_info"))["device"] == "creator"
            print(f"independent cold authenticated direct RPC: {(time.perf_counter()-cold)*1000:.2f} ms")
            assert (await a.call("call", identity, bid, "mcp.device_info"))["device"] == "joined"
            moved = _port()
            while moved in (ap, bp):
                moved = _port()
            target_contact = [f"anx+tls://127.0.0.1:{moved}"]
            started = time.perf_counter()
            assert await a.call("configure", moved) == aid
            # The reachable paired member should receive the authenticated contact
            # automatically, without waiting for the 45-second periodic refresh.
            async with asyncio.timeout(4):
                while await b.call("known", identity, aid) != target_contact:
                    await asyncio.sleep(.05)
            print(f"peer endpoint rotation to persisted authenticated contact: {(time.perf_counter()-started)*1000:.2f} ms")
        async with _node("peer", owner) as a, _node("peer", joined) as b:
            assert a.state["listener"] == ["127.0.0.1", moved] and not a.state["relay"]
            assert await b.call("known", identity, aid) == [f"anx+tls://127.0.0.1:{moved}"]
            assert (await b.call("call", identity, aid, "mcp.device_info"))["device"] == "creator"
            assert not join.joined(owner) and not join.joined(joined)
    asyncio.run(case())


@asynccontextmanager
async def _center(work, port):
    import uvicorn

    config = {"token_env": "ANX_RESTART_FIXTURE_OWNER", "agents": {},
              "public_url": f"http://127.0.0.1:{port}", "state_dir": str(work / "state"),
              "p2p": {"enabled": True, "reflector_bind": "127.0.0.1", "reflector_hosts": ["127.0.0.1"],
                      "udp_ports": [0, 0, 0], "tcp_ports": [0, 0]}}
    app = build_cloud_app(config, work)
    s = socket.socket()
    # Uvicorn receives a pre-bound socket here. On POSIX configure the
    # usual restart semantics before the first bind: an old connection can
    # be in TIME_WAIT after the first gateway process is fully reaped.
    if os.name == "posix":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen()
    server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="error", access_log=False,
                                           timeout_graceful_shutdown=2))
    server.capture_signals = nullcontext
    task = asyncio.create_task(server.serve(sockets=[s]))
    try:
        await _poll(lambda: server.started)
        yield app.state.enrollment
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 9)


async def _gateway_worker(root, port):
    async with _center(root, port) as enrollment:
        _emit({"pid": os.getpid()})
        while line := await asyncio.to_thread(sys.stdin.readline):
            request = json.loads(line)
            if request["op"] == "stop":
                return
            assert request["op"] == "issue"
            _emit({"result": enrollment.create_invite(label=request["args"][0])["code"]})


def test_center_uses_saved_enrollment_and_reissues_ticket_after_cold_restart(network_roots, monkeypatch):
    tmp_path = network_roots

    async def case():
        root, client, target = [tmp_path / entry for entry in ("center", "client", "target")]
        for d in (root, client, target):
            d.mkdir()
        port = _port()
        async with _node("gateway", root, port) as gateway:
            gateway_pid = gateway.state["pid"]
            for d in (client, target):
                # No installed device MCP: this fixture only exercises the stock cloud link.
                (d / "agent-nexus.json").write_text(
                    json.dumps({"builtins": False, "scan": [], "cloud": {"workspaces": {}}}), encoding="utf-8")
                code = await gateway.call("issue", d.name)
                await asyncio.to_thread(join.join, d, code, agent_id=d.name)
            async with _node("center", client) as a, _node("center", target) as b:
                await a.call("connected")
                await b.call("connected")
                issued = (await a.call("ticket", "target"))["ticket"]
                first = a.state["pid"], b.state["pid"]
        # New client processes start while the configured center is down.
        async with _node("center", client) as a, _node("center", target) as b:
            assert a.state["pid"] != first[0] and b.state["pid"] != first[1]
            cfg = await a.call("configured")
            assert cfg == {"url": f"ws://127.0.0.1:{port}", "connected": False}
            assert await a.cmd("ticket", "target") == {"refused": True}
            start = time.perf_counter()
            async with _node("gateway", root, port) as gateway:
                assert gateway.state["pid"] != gateway_pid
                await asyncio.gather(a.call("connected"), b.call("connected"))
                assert (await a.call("ticket", "target"))["ticket"] != issued
                print(f"center restoration through saved credentials to fresh ticket: {(time.perf_counter()-start)*1000:.2f} ms")
    monkeypatch.setenv("ANX_RESTART_FIXTURE_OWNER", secrets.token_urlsafe(32))
    asyncio.run(case())


if __name__ == "__main__":
    if sys.argv[1] == "gateway":
        asyncio.run(_gateway_worker(Path(sys.argv[2]), int(sys.argv[3])))
    else:
        asyncio.run(_worker(sys.argv[1], Path(sys.argv[2])))
