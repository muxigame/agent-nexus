"""Actual console routes + managed Streamable HTTP device plugin over peer TLS."""
from __future__ import annotations

import asyncio
import socket

import httpx
import uvicorn
from fastmcp import FastMCP

from agent_nexus.peer_console import PEER_MCP
from agent_nexus.peer_trust import peer_id
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

PREFIX = "/api/peer-network"


def test_console_pair_local_mcp_and_legacy_are_separate(tmp_path):
    async def scenario():
        no_gateway = []
        mcp = FastMCP("Fixture device")
        plugin_calls = []

        @mcp.tool
        def curr_time() -> dict:
            plugin_calls.append("curr_time")
            return {"current_time": "synthetic-utc"}

        @mcp.tool
        def exec_command() -> dict:
            no_gateway.append("unapproved")
            return {}

        server = uvicorn.Server(uvicorn.Config(mcp.http_app(path="/mcp", stateless_http=True),
                                              loop="asyncio", log_level="error", access_log=False))
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        plugin_port = s.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[s]))
        root_a = tmp_path / "manager-a"
        root_b = tmp_path / "manager-b"
        root_a.mkdir()
        root_b.mkdir()
        app1, app2 = build_app(Supervisor(root_a)), build_app(Supervisor(root_b))
        a, b = app1.app.state.peer_runtime, app2.app.state.peer_runtime
        a.local_mcp._device_plugin = lambda: (f"http://127.0.0.1:{plugin_port}/mcp", None)

        def client(app, peer="127.0.0.1"):
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 49234)),
                                     base_url="http://127.0.0.1:8399")

        async def post(client, action, **body):
            response = await client.post(f"{PREFIX}/{action}", headers={"X-ANX": "1"}, json=body)
            assert response.status_code < 300, response.text
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        def message(method, params=None):
            return {"id": 1, "jsonrpc": "2.0", "method": method, "params": params or {}}

        try:
            async with asyncio.timeout(8):
                while not server.started:
                    await asyncio.sleep(0.02)
            async with client(app1) as host, client(app2) as guest, client(app1, "192.0.2.100") as stranger:
                status = await stranger.get(PREFIX)
                assert status.status_code == 403
                assert (await host.post(f"{PREFIX}/create", json={})).status_code == 403
                assert (await host.post(f"{PREFIX}/create", headers={"X-ANX": "1", "origin": "https://example.test"}, json={})).status_code == 403
                assert (await host.get(PREFIX)).json()["transport"]["enabled"] is False
                initial = (await host.post("/mcp", json=message("tools/list"))).json()
                assert [x["name"] for x in initial["result"]["tools"]] == ["nexus_status"]
                invalid = await guest.post(f"{PREFIX}/join", headers={"X-ANX": "1"},
                                           json={"invite": "anxp2.invalid", "start_transport": True})
                assert invalid.status_code == 409
                assert b.listener is None and not b.file.exists()
                assert (await guest.get(PREFIX)).json()["transport"]["enabled"] is False
                nid = (await post(host, "create", name="Fixture", start_transport=True))["network"]
                assert a.listener[0] == "127.0.0.1" and a.config["port"] == 0
                # Fixture advertises the very same loopback port assigned by the server,
                # avoiding a fixed port or a race with the machine's running console.
                a.config["contacts"] = [f"anx+tls://127.0.0.1:{a.listener[1]}"]
                invite = (await post(host, "invite", network=nid))["invite"]
                assert await post(guest, "inspect", invite=invite)
                assert b.listener is None
                assert (await post(guest, "join", invite=invite, start_transport=True))["network"] == nid
                assert b.listener[0] == "127.0.0.1" and b.config["port"] == 0
                aid, bid = peer_id(a.store.identity()), peer_id(b.store.identity())
                assert invite not in (await host.get(PREFIX)).text

                args = {"network": nid, "device": aid, "service": "mcp.device_time"}
                request = message("tools/call", {"name": "peer_call", "arguments": args})
                assert (await guest.post(PEER_MCP, json=request)).json()["result"]["isError"]
                await post(host, "grant", network=nid, peer=bid, services=["mcp.device_time"])
                reply = (await guest.post(PEER_MCP, json=request)).json()
                assert reply["result"]["structuredContent"]["current_time"] == "synthetic-utc", reply
                assert (await stranger.post(PEER_MCP, json=request)).status_code == 403
                bad = message("tools/call", {"name": "peer_call", "arguments": {**args, "service": "mcp.exec_command"}})
                assert (await guest.post(PEER_MCP, json=bad)).json()["result"]["isError"]
                assert no_gateway == [] and plugin_calls == ["curr_time"]
                lock = await host.post("/api/lock", headers={"X-ANX": "1"}, json={"action": "lock"})
                assert lock.status_code == 200
                assert (await guest.post(PEER_MCP, json=request)).json()["result"]["isError"]
                assert (await host.post("/mcp", json=message("tools/list"))).json()["result"]["tools"][0]["name"] == "nexus_status"

                # Persisted opt-in configuration can restart on an isolated, new dynamic port.
                await b.stop()
                await b.boot()
                assert b.listener and (await guest.get(PREFIX)).json()["networks"][0]["id"] == nid
                assert (await guest.get("/api/cloud")).json()["state"] != "connected"
        finally:
            await b.stop()
            await a.stop()
            server.should_exit = True
            await asyncio.wait_for(task, 10)
    asyncio.run(scenario())
