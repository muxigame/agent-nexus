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


def make_compressed(path, codec, fmt, duration=1):
    import av
    with av.open(str(path), "w", format=fmt) as audio:
        stream = audio.add_stream(codec, rate=48000)
        stereo = codec == "vorbis"
        stream.layout = "stereo" if stereo else "mono"
        if stereo:
            stream.codec_context.options = {"strict":"experimental"}
        for _ in range(duration*50):
            frame = av.AudioFrame(format="s16" if not stereo else "fltp", layout=stream.layout.name, samples=960)
            frame.sample_rate = 48000
            for plane in frame.planes:
                plane.update(b"\0" * plane.buffer_size)
            for packet in stream.encode(frame):
                audio.mux(packet)
        for packet in stream.encode():
            audio.mux(packet)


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
    from importlib.util import find_spec
    compressed = find_spec("av") is not None
    codeclist = (("short.mp3","libmp3lame","mp3"),("short.m4a","aac","ipod"),
                 ("short.ogg","libopus","ogg"),("vorbis.ogg","vorbis","ogg"))
    if compressed:
        for name,codec,fmt in codeclist:
            make_compressed(home/name,codec,fmt)
        make_compressed(home/"paged.m4a","aac","ipod",duration=12)
        (home/"broken.ogg").write_bytes(b"OggS" + b"x"*100)
        (home/"over.mp3").write_bytes(b"x"*(8*1024*1024+1))
        import av
        with av.open(str(home/"video.m4a"),"w",format="mp4") as video:
            stream=video.add_stream("mpeg4",rate=24)
            stream.width=16
            stream.height=16
            stream.pix_fmt="yuv420p"
            frame=av.VideoFrame(16,16,"yuv420p")
            for plane in frame.planes:
                plane.update(b"\0"*plane.buffer_size)
            for packet in stream.encode(frame):
                video.mux(packet)
            for packet in stream.encode():
                video.mux(packet)
    cfg=oauth_config(tmp_path,monkeypatch,stateless=True,gateway={"mcp_audio_player":True})
    monkeypatch.setenv("TOKEN_A",TOKEN_A)
    cfg["agents"]={"pc-a":"TOKEN_A"}
    app=build_cloud_app(cfg,tmp_path)
    provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
    credentials=provider.issue("audio-fixture",["tools"]).access_token
    other=provider.issue("audio-other-fixture",["tools"]).access_token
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
            from agent_nexus.mcp_audio_player import MIME, URI
            player = next(tool for tool in listed["tools"] if tool["name"]=="play_audio_preview")
            assert player["_meta"]["ui"]["resourceUri"] == URI
            assert "ui" not in next(tool for tool in listed["tools"] if tool["name"]=="tooluse").get("_meta",{})
            await rpc("resources/read",{"uri":URI},auth=False)
            html = (await rpc("resources/read",{"uri":URI}))["contents"][0]
            assert html["mimeType"] == MIME and "AudioContext" in html["text"]
            assert "standalone-private-output" not in html["text"] and "/media/" not in html["text"]
            widget = {"name":"play_audio_preview","arguments":{"path":"short.wav","workspace_id":work}}
            wrapped = await rpc("tools/call",widget)
            assert wrapped["content"][0]["type"] == "audio"
            denied = await client.post("/mcp",json={"jsonrpc":"2.0","id":21,"method":"tools/call","params":widget},
                                       headers={"Authorization":"Bearer "+other})
            assert denied.status_code == 200 and ('"isError":true' in denied.text or '"error":' in denied.text)
            assert '"type":"audio"' not in denied.text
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
            if compressed:
                for name,_,_ in codeclist:
                    result=await preview(name)
                    assert not result.get("isError"), (name,result)
                    audio=next(x for x in result["content"] if x["type"]=="audio")
                    assert audio["mimeType"] == "audio/wav"
                    with wave.open(io.BytesIO(base64.b64decode(audio["data"],validate=True)),"rb") as stream:
                        assert stream.getframerate()==16000 and 0.9 < stream.getnframes()/16000 < 1.2
                first=await preview("paged.m4a")
                offset=first["structuredContent"]["next_start_seconds"]
                assert 7.9 < offset <=8
                continuation=await preview("paged.m4a",start_seconds=offset)
                assert continuation["structuredContent"]["start_seconds"] == offset
                assert continuation["structuredContent"]["next_start_seconds"] is None
                assert 11.9 < continuation["structuredContent"]["end_seconds"] < 12.2
                for rejected in ("broken.ogg","over.mp3","video.m4a"):
                    assert (await preview(rejected))["isError"],rejected
                assert (await preview("short.m4a",start_seconds=121))["isError"]
            else:
                (home/"unavailable.mp3").write_bytes(b"x"*100)
                no_decoder=await preview("unavailable.mp3")
                assert no_decoder["isError"] and "unavailable" in no_decoder["content"][0]["text"]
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
