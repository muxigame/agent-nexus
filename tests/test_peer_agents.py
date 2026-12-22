"""Two real manager HTTP routes, two inner TLS identities and an isolated fake Codex process.

The fake sends the same MCP protocol as a CLI; no model account or gateway is used.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
from pathlib import Path

import httpx
import uvicorn
from fastmcp import FastMCP

from agent_nexus.agents import registry
from agent_nexus.agents.runner import Runs
from agent_nexus.peer_agents import reference
from agent_nexus.peer_trust import peer_id
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

FAKE = r'''
import json, os, pathlib, sys, urllib.request, uuid
args = sys.argv[1:]
url = next(json.loads(v.split("=",1)[1]) for v in args if v.startswith("mcp_servers.agent-nexus-peer.url="))
text = sys.stdin.read() if args[-1] == "-" else args[-1]
label = "first" if "cross-peer-one" in text else "second"
def call(path, tool="file_write"):
    msg = {"id": 2, "jsonrpc": "2.0", "method": "tools/call",
           "params": {"name": tool, "arguments": {"path": path, "content": label, "mode": "create"}}}
    req = urllib.request.Request(url, data=json.dumps(msg).encode(), headers={"Content-Type":"application/json"})
    return json.load(urllib.request.urlopen(req, timeout=8))["result"]
assert call("../outside.txt")["isError"]
assert call("test.txt", "exec_command")["isError"]
reply = call("result.txt")
assert not reply.get("isError"), reply
print(json.dumps({"type":"thread.started","thread_id":str(uuid.uuid4())}), flush=True)
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"fixture CLI completed " + label}}), flush=True)
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}), flush=True)
pathlib.Path(os.getcwd(), "child-machine.txt").write_text(label)
'''


def sock():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    return s


def test_agent_runs_on_peer_mcp_workspace_on_origin_no_cloud(tmp_path, monkeypatch):
    async def scenario():
        source, host = tmp_path / "131", tmp_path / "132"
        source.mkdir()
        host.mkdir()
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        dirs = [source / "one", source / "two"]
        for d in dirs:
            d.mkdir()

        fixture = host / "fake_codex.py"
        fixture.write_text(FAKE, encoding="utf-8")
        original_spawn = Runs._spawn
        launches = []

        def spawn(driver, run, argv, **kwargs):
            mcp_url = next(v for v in argv if v.startswith("mcp_servers.agent-nexus-peer.url="))
            launches.append((Path(run.workdir), mcp_url))
            return original_spawn(driver, run, [argv[0], str(fixture), *argv[1:]], **kwargs)

        monkeypatch.setattr(Runs, "_spawn", spawn)
        monkeypatch.setattr(registry, "locate", lambda *_args, **_kw: sys.executable)
        one, two, plugin = (sock() for _ in range(3))
        state = [Supervisor(source), Supervisor(host)]
        state[0].cfg.port = one.getsockname()[1]
        state[1].cfg.port = two.getsockname()[1]
        app1, app2 = [build_app(item) for item in state]
        a, b = [app.app.state.peer_runtime for app in (app1, app2)]
        assert a.agents.host is not None and b.agents.host is not None
        writes = []

        async def offline(*_args):
            raise AssertionError("official gateway must not be contacted")

        a.agents.host.gateway = offline
        b.agents.host.gateway = offline
        original = a.agents.host._workdir_ok

        async def directory_allowed(path, *args):
            if Path(path) in dirs:
                return None
            return await original(path, *args)

        # Treat these two isolated directories as locally registered workspaces.
        a.agents.host._workdir_ok = directory_allowed
        fs = FastMCP("131 fixture device")

        @fs.tool
        def file_write(path: str, content: str, mode: str = "create") -> dict:
            resolved = Path(path)
            assert resolved.parent in dirs and mode == "create"
            resolved.write_text(content)
            writes.append(resolved)
            return {"path": path, "size": len(content)}

        servers = [
            uvicorn.Server(uvicorn.Config(app1, lifespan="off", log_level="error", access_log=False)),
            uvicorn.Server(uvicorn.Config(app2, lifespan="off", log_level="error", access_log=False)),
            uvicorn.Server(uvicorn.Config(fs.http_app(path="/mcp", stateless_http=True), log_level="error", access_log=False)),
        ]
        for server in servers:
            server.capture_signals = contextlib.nullcontext
        jobs = [asyncio.create_task(server.serve(sockets=[s])) for server, s in zip(servers, (one,two,plugin))]
        a.local_mcp._device_plugin = lambda: (f"http://127.0.0.1:{plugin.getsockname()[1]}/mcp", None)
        config = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}
        try:
            async with asyncio.timeout(8):
                while not all(s.started for s in servers):
                    await asyncio.sleep(0.02)
            await a.prepare(dict(config))
            await b.prepare(dict(config))
            a.config["contacts"] = [f"anx+tls://127.0.0.1:{a.listener[1]}"]
            b.config["contacts"] = [f"anx+tls://127.0.0.1:{b.listener[1]}"]
            net = a.store.create()
            await b.service.join(a.store.invite(net, a.contacts))
            aid, bid = peer_id(a.store.identity()), peer_id(b.store.identity())
            a.store.grant(net, bid, ["agents.workspace.read", "agents.workspace.write"])
            b.store.grant(net, aid, ["agents.run"])
            runner, target = reference(net, bid), reference(net, aid)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{state[0].cfg.port}", trust_env=False) as http:
                catalog = (await http.get("/api/agents/peer-catalog")).json()
                assert catalog["devices"] and catalog["devices"][0]["id"] == runner

                async def rpc(op, data):
                    r = await http.post(f"/api/agents/remote/{runner}/{op}", json=data, headers={"X-ANX": "1"}, timeout=12)
                    assert r.status_code < 300, r.text
                    return r.json()

                async def open_conversation(index):
                    result = await rpc("agent_run_open", {
                        "kind": "codex", "permission": "edits", "prompt": f"cross-peer-{'one' if index==0 else 'two'}",
                        "context": {"mode": "gateway", "device": target, "workdir": str(dirs[index])}})
                    assert "rid" in result, result
                    return result["rid"]

                rids = await asyncio.gather(*(open_conversation(i) for i in range(2)))
                assert len(set(rids)) == 2 and len(launches) == 2
                deadline = asyncio.get_running_loop().time() + 12
                event_text = ""
                while len(writes) < 2 and asyncio.get_running_loop().time() < deadline:
                    for rid in rids:
                        event_text += str(await rpc("agent_run_read", {"rid": rid, "since": 0, "wait": .1}))
                assert (dirs[0] / "result.txt").read_text() == "first", event_text[-3000:]
                assert (dirs[1] / "result.txt").read_text() == "second"
                assert not (source / "outside.txt").exists()
                assert len({flag for _, flag in launches}) == 2
                assert not any((folder / "result.txt").exists() for folder, _ in launches)
                for rid in rids:
                    await rpc("agent_run_read", {"rid": rid, "wait": .2})
                own = b.agents.host.meta.all()
                assert len([v for v in own.values() if v.get("peer_owner") == target]) == 2, own
                for rid in rids:
                    await rpc("agent_run_close", {"rid": rid})
        finally:
            a.agents.host.close()
            b.agents.host.close()
            await a.stop()
            await b.stop()
            for server in servers:
                server.should_exit = True
            await asyncio.wait_for(asyncio.gather(*jobs), 12)
    asyncio.run(scenario())
