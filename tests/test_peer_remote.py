"""Authorized peer desktop, PTY and scoped files through the real browser-facing API."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket

import httpx
import uvicorn
from websockets.asyncio.client import connect

from agent_nexus import remote_hub as frames
from agent_nexus.peer_agents import reference
from agent_nexus.peer_trust import peer_id
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app


class SyntheticDesktop:
    async def serve(self, request, reader, writer):
        assert request.get("_lane") is None
        writer.write(frames.frame(frames.READY, {"service": "desktop"}) + b"RFB 003.008\n")
        await writer.drain()
        await reader.read(128)


class SyntheticPTY:
    def __init__(self):
        self.output = asyncio.Queue()
        self.closed = asyncio.Event()

    async def info(self, _args):
        return {"platform": "fixture", "shells": [{"id": "fixture", "name": "Restricted test PTY"}], "clis": []}

    async def open(self, args):
        assert args["shell"] == "fixture"
        return {"sid": "fixture-pty", "shell": {"id": "fixture", "name": "Restricted test PTY"}}

    async def read(self, _args):
        return await self.output.get()

    async def write(self, args):
        assert args["sid"] == "fixture-pty"
        inp = base64.b64decode(args["data"])
        assert inp == b"echo-once\r"
        await self.output.put({"data": base64.b64encode(b"isolated-pty-output").decode()})

    async def close(self, _args):
        self.closed.set()


def test_peer_remote_entrypoints_do_not_need_gateway(tmp_path):
    async def scenario():
        ptmp, qtmp = tmp_path / "caller", tmp_path / "target"
        ptmp.mkdir()
        qtmp.mkdir()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        supervisor = Supervisor(ptmp)
        supervisor.cfg.port = port
        caller, target = build_app(supervisor), build_app(Supervisor(qtmp))
        a, b = [app.app.state.peer_runtime for app in (caller, target)]
        pty = SyntheticPTY()
        b.remote.hub.terminals, b.remote.hub.desktop, b.remote.files = pty, SyntheticDesktop(), True
        server = uvicorn.Server(uvicorn.Config(caller, lifespan="off", log_level="error", access_log=False))
        server.capture_signals = contextlib.nullcontext
        run = asyncio.create_task(server.serve(sockets=[sock]))
        config = {"enabled": True, "bind": "127.0.0.1", "port": 0, "contacts": [], "relays": {}}
        try:
            async with asyncio.timeout(6):
                while not server.started:
                    await asyncio.sleep(0.02)
            await a.prepare(dict(config))
            await b.prepare(dict(config))
            a.config["contacts"] = [f"anx+tls://127.0.0.1:{a.listener[1]}"]
            b.config["contacts"] = [f"anx+tls://127.0.0.1:{b.listener[1]}"]
            network = b.store.create()
            await a.service.join(b.store.invite(network, b.contacts))
            aid, bid = peer_id(a.store.identity()), peer_id(b.store.identity())
            remote_id = reference(network, bid)
            path = f"/api/remote/devices/{remote_id}"
            headers = {"X-ANX": "1"}
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as http:
                assert (await http.get(path + "/files")).status_code != 200
                b.store.grant(network, aid, ["files.read"])
                assert (await http.post(path + "/files/upload?dir=/&name=x.txt&size=4", headers=headers,
                                        content=b"abcd")).status_code != 200
                b.store.grant(network, aid, ["files.read", "files.write", "desktop", "terminal"])
                payload = b"isolated-file-fixture"
                upload = await http.post(path + f"/files/upload?dir=/&name=x.txt&size={len(payload)}",
                                         headers=headers, content=payload)
                assert upload.status_code == 200, upload.text
                listing = (await http.get(path+"/files")).json()
                assert listing["entries"][0]["name"] == "x.txt" and listing["path"] == "/"
                assert str(qtmp) not in str(listing)
                assert (await http.get(path + "/files/download", params={"path": "/x.txt"})).content == payload
                assert (await http.get(path + "/files/download", params={"path": "/../x.txt"})).status_code != 200
                assert (await http.post(path + "/desktop/prepare", headers=headers)).status_code == 200
                assert (await http.get(path + "/terminal")).json()["shells"][0]["id"] == "fixture"

            async with connect(f"ws://127.0.0.1:{port}{path}/desktop/ws", subprotocols=["binary"]) as desktop:
                assert await asyncio.wait_for(desktop.recv(), 4) == b"RFB 003.008\n"
            async with connect(f"ws://127.0.0.1:{port}{path}/terminal/ws?shell=fixture") as terminal:
                assert [json.loads(await terminal.recv())["type"] for _ in range(2)] == ["session", "live"]
                assert json.loads(await terminal.recv())["route"] == "独立组网"
                assert json.loads(await terminal.recv())["type"] == "ready"
                await terminal.send(b"echo-once\r")
                assert await asyncio.wait_for(terminal.recv(), 4) == b"isolated-pty-output"
                b.store.revoke(network, aid)
                await asyncio.wait_for(terminal.wait_closed(), 4)
            await asyncio.wait_for(pty.closed.wait(), 4)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as http:
                assert (await http.get(path+"/files")).status_code != 200
                assert (await http.get("/api/cloud")).json()["state"] != "connected"
        finally:
            await a.stop()
            await b.stop()
            a.agents.host.close()
            b.agents.host.close()
            server.should_exit = True
            await asyncio.wait_for(run, 10)
    asyncio.run(scenario())
