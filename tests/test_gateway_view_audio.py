"""Authenticate to the gateway, discover and run the actual installed device tool."""
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import sys
import wave

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp_types import AudioContent

from agent_nexus.agent import HubLink, run_agent
from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from test_console_m16 import oauth_config
from test_remote_cli_e2e import device_plugin, serve, stop
from test_remote_m19 import TOKEN_A


def make_audio(path, duration):
    with wave.open(str(path),"wb") as out:
        out.setparams((1,2,16000,0,"NONE","not compressed"))
        out.writeframes(b"\0\0" * 16000 * duration)


async def test_gateway_device_view_audio(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.importorskip("comtypes", reason="real Windows built-in DeviceServer needs its plugin runtime")
    home = tmp_path/"home"
    home.mkdir()
    make_audio(home/"short.wav",1)
    make_audio(home/"long.wav",12)
    make_audio(tmp_path/"outside.wav",1)
    (home/"bad.wav").write_bytes(b"not audio"*15)
    make_audio(home/"truncated.wav",1)
    broken = home/"truncated.wav"
    broken.write_bytes(broken.read_bytes()[:-128])
    cfg=oauth_config(tmp_path,monkeypatch,stateless=True)
    monkeypatch.setenv("TOKEN_A",TOKEN_A)
    cfg["agents"]={"pc-a":"TOKEN_A"}
    app=build_cloud_app(cfg,tmp_path)
    provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
    credentials=provider.issue("audio-fixture",["tools"]).access_token
    gateway=await serve(app)
    cloud={"enabled":True,"agent_id":"pc-a","url":f"ws://127.0.0.1:{gateway.port}","token_env":"TOKEN_A",
           "workspaces":{"default":{"path":str(home),"mcp":"device"}}}
    ready=asyncio.Event()
    hub=HubLink()
    plugin=device_plugin(home)
    running=asyncio.create_task(run_agent(home,cloud,status={},transports={"device":plugin.mcp},ready=ready,hub=hub))
    try:
        await asyncio.wait_for(ready.wait(),20)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}",
                                     headers={"Authorization":"Bearer "+credentials,
                                              "Accept":"application/json, text/event-stream",
                                              "MCP-Protocol-Version":"2025-06-18"}) as client:
            async def rpc(method,params,*,auth=True):
                got=await client.post("/mcp",json={"jsonrpc":"2.0","id":21,"method":method,"params":params},
                                      headers={} if auth else {"Authorization":""})
                if not auth:
                    assert got.status_code == 401
                    return {}
                assert got.status_code==200,got.text
                if "text/event-stream" in got.headers.get("content-type",""):
                    return json.loads(next(line[5:] for line in got.text.splitlines() if line.startswith("data:")).strip())["result"]
                return got.json()["result"]
            await rpc("tools/list",{},auth=False)
            listed=await rpc("tools/list",{})
            names={obj["name"] for obj in listed["tools"]}
            assert "view_audio" in names or "tooluse" in names
            search=await rpc("tools/call",{"name":"toolsearch","arguments":{"query":"view_audio"}})
            assert "view_audio" in str(search)
            chosen=await rpc("tools/call",{"name":"use_device","arguments":{"device_id":"pc-a"}})
            work=chosen["structuredContent"]["workspace_id"]
            async def preview(path,**kwargs):
                return await rpc("tools/call",{"name":"tooluse","arguments":{
                   "mcp_id":"pc-a/device","tool":"view_audio","workspace_id":work,"arguments":{"path":path,**kwargs}}})
            short=await preview("short.wav")
            assert not short.get("isError"), short
            audio=next(x for x in short["content"] if x["type"]=="audio")
            assert audio["mimeType"]=="audio/wav"
            with wave.open(io.BytesIO(base64.b64decode(audio["data"],validate=True)),"rb") as audio_stream:
                assert audio_stream.getnframes()==16000 and not any(audio_stream.readframes(16000))
            assert short["structuredContent"]["next_start_seconds"] is None
            first=await preview("long.wav")
            assert first["structuredContent"]["next_start_seconds"] == 8
            last=await preview("long.wav",start_seconds=8)
            assert last["structuredContent"]["start_seconds"] == 8 and last["structuredContent"]["next_start_seconds"] is None
            assert len(base64.b64decode(first["content"][0]["data"])) <= 256*1024
            for path in ("bad.wav","truncated.wav",str(tmp_path/"outside.wav"),"missing.wav","unsupported.mp3"):
                error=await preview(path)
                assert error["isError"] and all(content["type"]!="audio" for content in error["content"]), error
            assert (await preview("short.wav",start_seconds=1))["isError"]
            assert (await preview("short.wav",seconds=9))["isError"]
            assert (await client.get("/media/"+"a"*43)).status_code==404
            transport = StreamableHttpTransport(f"http://127.0.0.1:{gateway.port}/mcp",
                                                headers={"Authorization":"Bearer "+credentials})
            async with Client(transport) as sdk:
                session = await sdk.call_tool("use_device",{"device_id":"pc-a"})
                typed = await sdk.call_tool("tooluse",{"mcp_id":"pc-a/device","tool":"view_audio",
                    "workspace_id":session.structured_content["workspace_id"],"arguments":{"path":"short.wav"}})
                typed_audio = next(block for block in typed.content if isinstance(block,AudioContent))
                decoded = base64.b64decode(typed_audio.data,validate=True)
                assert decoded == (home/"short.wav").read_bytes()
                assert typed_audio.mime_type == "audio/wav"
                print(f"receipt type={typed_audio.type} mime={typed_audio.mime_type} duration=1s sha256={hashlib.sha256(decoded).hexdigest()}")
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        await stop(gateway)
