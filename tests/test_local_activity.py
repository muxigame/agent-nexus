import json
import sys

import httpx

from agent_nexus.local_device import DeviceEndpoint
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app
from fastmcp import FastMCP
from test_remote_cli_e2e import device_module, serve, stop


async def test_unjoined_manager_projects_only_real_local_mcp_exec(tmp_path):
    (tmp_path / "agent-nexus.json").write_text(json.dumps({
        "builtins": False, "scan": [], "cloud": {"enabled": False},
    }), encoding="utf-8")
    sup = Supervisor(tmp_path)
    local = build_app(sup)
    config = device_module("settings").Config(project_root=str(tmp_path), allowed_roots=[str(tmp_path)])
    runtime = device_module("exec_runtime").UnifiedExecManager(config, device_module("policy").Policy(config))
    plugin = FastMCP("standalone-exec-fixture")

    @plugin.tool
    async def exec_command(cmd: str, shell: str, login: bool, yield_time_ms: int) -> dict:
        return await runtime.exec_command(cmd, shell=shell, login=login, yield_time_ms=yield_time_ms)

    upstream = await serve(plugin.http_app(path="/mcp", stateless_http=True))
    local.app.state.local_mcp._device_plugin = lambda: DeviceEndpoint(f"http://127.0.0.1:{upstream.port}/mcp", None, bundled=True)
    try:
        adapter = httpx.ASGITransport(app=local, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=adapter, base_url=sup.cfg.base_url) as client:
            auth = {"X-ANX": "1"}
            listing = (await client.get("/api/devices")).json()
            assert listing["active_exec_self"] is True and listing["gateway_id"] is None
            ident = listing["devices"][0]["device_id"]
            assert (await client.get("/api/active-exec", headers=auth)).status_code == 503
            assert (await client.get("/api/active-exec/" + ident, headers=auth)).status_code == 503
            assert (await client.get("/api/active-exec-self")).status_code == 403
            assert (await client.get("/api/active-exec-self", headers={**auth,"Origin":"https://foreign.invalid"})).status_code == 403
            assert not (await client.get("/api/active-exec-self",headers=auth)).json()["sessions"]
            body = {"jsonrpc":"2.0","id":99,"method":"tools/call","params":{"name":"exec_command","arguments":{
                "cmd":"echo standalone-private-output; exit 3", "shell":"powershell" if sys.platform=="win32" else "sh",
                "login":False, "yield_time_ms":5000}}}
            request_headers = {"Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-06-18"}
            reply = await client.post("/mcp/self",json=body,headers=request_headers)
            assert reply.status_code == 200
            assert "standalone-private-output" in reply.text,reply.text
            got = await client.get("/api/active-exec-self",headers=auth)
            rows = got.json()["sessions"]
            assert got.status_code == 200 and len(rows) == 1
            event = rows[0]["commands"][0]
            assert rows[0]["source"] == "unlinked-mcp-call" and rows[0]["device_ids"] == [ident]
            assert event["exit_code"] == 3 and event["target_device_id"] == ident, rows
            assert event["summary"] == event["input"]["cmd"] == "echo standalone-private-output; exit 3"
            whole = (await client.get("/api/active-exec-self?event=" + event["id"], headers=auth)).json()
            assert whole["input"] == body["params"]["arguments"] and whole["output"].strip() == "standalone-private-output"
            assert (await client.get("/api/active-exec-self?event=gone", headers=auth)).status_code == 404
            assert local.app.state.local_mcp.active_calls == 0
            assert local.app.state.local_mcp.last_active_at is not None
            # Nonlocal, denied and degraded routes never pollute the local projection.
            await client.post("/mcp",json=body,headers=request_headers)
            assert len((await client.get("/api/active-exec-self",headers=auth)).json()["sessions"]) == 1
            await client.post("/api/lock",headers=auth,json={"action":"lock"})
            assert local.app.state.lock.locked
            assert (await client.get("/api/active-exec-self",headers=auth)).status_code == 403
    finally:
        await stop(upstream)


def test_receipts_require_exact_rpc_id_and_reject_duplicate_or_embedded_success():
    from agent_nexus.local_activity import receipt_map
    correct=json.dumps({"jsonrpc":"2.0","id":4,"result":{"content":[],"isError":False,
                                                        "structuredContent":{"exit_code":5}}}).encode()
    wrapped=json.dumps({"jsonrpc":"2.0","id":"4","result":{"content":[{"type":"text","text":correct.decode()}],
                                                          "isError":False}}).encode()
    sse=b"event: message\r\ndata: "+correct+b"\r\n\r\ndata: "+wrapped+b"\r\n\r\n"
    accepted=receipt_map(sse,"text/event-stream")
    assert accepted[int,4][:3] == ("device_exit",5,"tool_succeeded")
    assert accepted[str,"4"] == ("unconfirmed",None,"tool_succeeded",correct.decode())
    assert (int,4) not in receipt_map(sse+b"data: "+correct+b"\n\n","text/event-stream")
    assert receipt_map(b"truncated: "+correct,"application/json") == {}


def test_loopback_provenance_does_not_accept_same_name_or_dns(monkeypatch, tmp_path):
    from dataclasses import replace
    from agent_nexus.local_device import bundled_device, local_endpoint
    from agent_nexus.registry import ServiceSpec
    from agent_nexus import paths

    bundled = tmp_path / "bundled" / "device"
    bundled.mkdir(parents=True)
    (bundled / "mcp-service.json").write_text(json.dumps({"name":"device","command":["python","-m","src.server"]}))
    monkeypatch.setattr(paths,"builtins_dir",lambda: bundled.parent)
    spec=ServiceSpec("device",bundled,command=["python","-m","src.server"])
    assert bundled_device(spec)
    assert not bundled_device(replace(spec,dir=tmp_path/"external"/"device"))
    assert not bundled_device(replace(spec,command=["python","proxy.py"]))
    assert not bundled_device(replace(spec,source="config"))
    for url in ("https://remote.invalid:443/mcp","http://localhost:80/mcp",
                "http://127.0.0.1@192.0.2.1:80/mcp","http://192.0.2.1:80/mcp"):
        assert not local_endpoint(DeviceEndpoint(url,None,True))
    assert local_endpoint(DeviceEndpoint("http://[::1]:80/mcp",None,True))
    assert not local_endpoint(DeviceEndpoint("http://127.0.0.1:80/mcp",None,False))


def test_self_remote_and_unproven_loopback_are_not_busy_or_observed(tmp_path):
    from test_local_mcp import call, self_make
    import httpx

    def good(_request):
        return httpx.Response(200,json={"jsonrpc":"2.0","id":5,"result":{
            "content":[],"isError":False,"structuredContent":{"exit_code":0}}})

    body={"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"exec_command","arguments":{"cmd":"git status"}}}
    for endpoint in (DeviceEndpoint("https://remote.invalid:443/mcp",None,True),
                     DeviceEndpoint("http://127.0.0.1:8400/mcp",None,False)):
        mcp,seen=self_make(tmp_path,plugin=endpoint,handler=good)
        assert call(mcp.self_app,path="/mcp/self",body=body).status_code == 200
        assert len(seen) == 1
        assert not mcp.activity.rows and mcp.active_calls == 0 and mcp.last_active_at is None
    mcp,_=self_make(tmp_path,plugin=DeviceEndpoint("http://127.0.0.1:8400/mcp",None,True),handler=good)
    assert call(mcp.self_app,path="/mcp/self",body={**body,"params":{"name":"exec_list"}}).status_code == 200
    assert not mcp.activity.rows and mcp.last_active_at is None
