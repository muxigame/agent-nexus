"""Accepted plain MCP clients, two real isolated device ingress links."""
import asyncio
import json
from contextlib import ExitStack
from copy import deepcopy
from threading import Event,Thread
from itertools import count

import pytest
from starlette.testclient import TestClient

from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN, login, oauth_config
from test_gateway_device_mcp import INIT, rpc

DEVICES=("fixture-connection-one","fixture-connection-two")

@pytest.mark.parametrize("stateless",[False,True])
def test_owner_mcp_sessions_keep_clients_separate_across_devices(tmp_path,monkeypatch,stateless):
    cfg=oauth_config(tmp_path,monkeypatch,stateless=stateless,gateway={"active_mcp_connections":True})
    monkeypatch.setenv("ANX_FIXTURE_SHARED", "x"*40)
    cfg["agent_groups"] = {"fixture-shared-": "ANX_FIXTURE_SHARED"}
    app=build_cloud_app(cfg,tmp_path)
    provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
    actor="same-oauth"
    slow_entered,release_slow=Event(),Event()
    token=provider.issue(actor,["tools"]).access_token
    outsider=provider.issue("unrelated-oauth",["tools"]).access_token
    auth={"Authorization":"Bearer "+token}
    other={"Authorization":"Bearer "+outsider}

    @app.state.mcp.tool
    def local_example():
        return {"ignored":"synthetic-output-private"}

    signup={}
    cats=deepcopy(CATALOG)
    cats["mcps"]["device"]["tools"]=[
        {"name":"exec_command","inputSchema":{"type":"object","required":["cmd"],"properties":{"cmd":{"type":"string"}}}},
        {"name":"exec_wait","inputSchema":{"type":"object","required":["session_id"],"properties":{"session_id":{"type":"integer"}}}},
        {"name":"file_read","inputSchema":{"type":"object","required":["path"],"properties":{"path":{"type":"string"}}}},
        {"name":"edit_file","inputSchema":{"type":"object","required":["path"],"properties":{"path":{"type":"string"}}}},
        *({"name":name,"inputSchema":{"type":"object"}} for name in
          ("fixture_index_query","sk_secret123_fixture","fixture_broken_receipt","fixture_malformed_reply","write_stdin")),
    ]
    for d in DEVICES:
        e=app.state.enrollment.create_invite(agent_id=d)
        signup[d]=app.state.enrollment.enroll({"invite":e["code"],"hostname":"Synthetic Device"})
    threads=[]
    with TestClient(app,base_url=ORIGIN) as client:
        with ExitStack() as stack:
            for d in DEVICES:
                sock=stack.enter_context(client.websocket_connect("/ingress/"+d,headers={
                    "Authorization":"Bearer "+signup[d]["token"]}))
                sock.send_json({"protocol":1,"agent_id":d,"catalog":cats,"anx":{"features":[],"version":"0.8.62"}})
                assert sock.receive_json()["method"]=="ready"

                def serve(s):
                    try:
                        while True:
                            req=s.receive_json()
                            if req.get("method")=="tool_call":
                                tool=req["params"]["tool"]
                                cmd=req["params"]["arguments"].get("cmd")
                                if cmd=="git diff --check synthetic-private-slow":
                                    slow_entered.set()
                                    if not release_slow.wait(3):
                                        raise TimeoutError("fixture did not release")
                                    data={"exit_code":8}
                                else:
                                    data=({"session_id":71} if tool=="exec_command" else {"exit_code":0} if tool=="exec_wait"
                                      else {"contents":"synthetic-file-private","status":"ok"})
                                if tool=="write_stdin":
                                    data={"exit_code":9}
                                shape={"isError":False,"content":[],"structuredContent":data}
                                if tool=="fixture_broken_receipt":
                                    shape["isError"]="false"  # Pydantic could otherwise coerce this.
                                if tool=="fixture_malformed_reply":
                                    shape={"isError":False,"content":{"invalid":"synthetic"}}
                                s.send_json({"id":req["id"],"result":shape})
                            elif "id" in req:
                                s.send_json({"id":req["id"],"result":{}})
                    except Exception:
                        return

                threads.append(Thread(target=serve,args=(sock,),daemon=True))
                threads[-1].start()

            def open_client(base, wire=True):
                h=dict(base)
                response,_=rpc(client,"/mcp","initialize",INIT,h)
                assert response.status_code==200
                sid=response.headers.get("mcp-session-id")
                assert bool(sid) is not stateless
                if sid:
                    h["mcp-session-id"]=sid
                    client.post("/mcp",json={"jsonrpc":"2.0","method":"notifications/initialized"},
                                headers={**h,"Accept":"application/json, text/event-stream"})
                return h

            first,second=open_client(auth),open_client(auth)
            other_conn=open_client(other)
            ids=count(100)
            def call(h,name,args):
                res,env=rpc(client,"/mcp","tools/call",{"name":name,"arguments":args},h,rid=next(ids))
                assert res.status_code==200
                ret=env["result"]
                assert not ret.get("isError"),ret
                return ret.get("structuredContent") or {}

            def route(h,work,d,tool,**args):
                return call(h,"tooluse",{"mcp_id":d+"/device","tool":tool,"workspace_id":work,"arguments":args})

            a=call(first,"use_device",{"device_id":DEVICES[0],"session_name":"private-label"})["workspace_id"]
            b=call(first,"use_device",{"device_id":DEVICES[1],"workspace_id":a})["workspace_id"]
            independent=call(second,"use_device",{"device_id":DEVICES[0]})["workspace_id"]
            route(first,a,DEVICES[0],"exec_command",cmd="python -B -m pytest -q hidden-test")
            route(first,b,DEVICES[1],"edit_file",path="synthetic-path-private")
            route(first,a,DEVICES[0],"exec_wait",session_id=71)
            route(second,independent,DEVICES[0],"file_read",path="synthetic-path-private")
            call(other_conn,"local_example",{})
            t=Thread(target=lambda:route(first,a,DEVICES[0],"exec_command",cmd="git diff --check synthetic-private-slow"),
                     daemon=True)
            t.start()
            try:
                assert slow_entered.wait(3)
                route(first,b,DEVICES[1],"edit_file",path="last-private-path")
            finally:
                release_slow.set()
                t.join(timeout=3)
            assert not t.is_alive()

            # A real local Manager GET uses HubLink.call/resolve over the enrolled
            # WebSocket; no browser OAuth cookie, Gateway credentials, or live device.
            from agent_nexus.supervisor import Supervisor
            from agent_nexus.web import build_app
            local_root = tmp_path / "local"
            local_root.mkdir()
            (local_root / "agent-nexus.json").write_text(json.dumps({
                "builtins": False, "scan": [], "cloud": {"enabled": False},
            }), encoding="utf-8")
            sup = Supervisor(local_root)
            local = build_app(sup)
            hub = local.app.state.hub
            reader = "fixture-local-reader"
            invite = app.state.enrollment.create_invite(agent_id=reader)
            enrollment = app.state.enrollment.enroll({"invite":invite["code"],"hostname":reader})
            with client.websocket_connect("/ingress/"+reader,headers={"Authorization":"Bearer "+enrollment["token"]}) as link:
                link.send_json({"protocol":1,"agent_id":reader,"catalog":CATALOG})
                ready = link.receive_json()
                assert ready["method"] == "ready"

                def exchange(message):
                    link.send_json(message)
                    while True:
                        reply = link.receive_json()
                        if reply.get("id") == message["id"]:
                            return reply

                async def send(message):
                    hub.resolve(await asyncio.to_thread(exchange, message))

                hub.attach(send, ready["params"]["anx"], url="wss://nexus.example")
                async def loopback(scope, receive, send):
                    await local({**scope,"client":("127.0.0.1",9001)},receive,send)
                desktop = TestClient(loopback,base_url=sup.cfg.base_url)
                headers = {"X-ANX":"1"}
                assert desktop.get("/api/active-exec").status_code == 403
                assert desktop.get("/api/active-exec",headers={**headers,"Origin":"https://foreign.invalid"}).status_code == 403
                assert desktop.get("/api/devices").json()["active_exec_local"] is True
                view = desktop.get("/api/active-exec",headers=headers)
                assert view.status_code == 200 and view.headers["Cache-Control"] == "no-store"
                assert len(view.json()["sessions"]) == 3
                assert "last-private-path" not in view.text
                scoped = desktop.get("/api/active-exec/"+DEVICES[1],headers=headers).json()["sessions"]
                assert scoped and all(event["target_device_id"] == DEVICES[1]
                                      for row in scoped for event in row["history"])
                assert desktop.get("/api/active-exec/fixture-bogus",headers=headers).status_code == 404
                link.send_json({"id":"lock-reader","method":"hub_call","params":{"op":"lock_report","args":{"locked":True}}})
                while link.receive_json().get("id") != "lock-reader":
                    pass
                assert desktop.get("/api/active-exec",headers=headers).status_code == 403
                assert "active_exec_local" not in desktop.get("/api/devices").json()
                link.send_json({"id":"unlock-reader","method":"hub_call","params":{"op":"lock_report","args":{"locked":False}}})
                while link.receive_json().get("id") != "unlock-reader":
                    pass
                assert app.state.enrollment.store.revoke_device(reader) == 1
                assert desktop.get("/api/active-exec",headers=headers).status_code == 403
                hub.detach()
                assert desktop.get("/api/active-exec",headers=headers).status_code == 503

                async def old_gateway(message):
                    hub.resolve({"id":message["id"],"error":"unknown hub_call operation"})
                hub.attach(old_gateway, ready["params"]["anx"], url="wss://nexus.example")
                before_upgrade = desktop.get("/api/active-exec", headers=headers)
                assert before_upgrade.status_code == 503
                assert before_upgrade.json()["code"] == "active_exec_unavailable"

                async def changed_link(message):
                    hub.resolve({"id":message["id"],"result":{"status":200,"data":view.json()}})
                    hub.attach(old_gateway, ready["params"]["anx"], url="wss://nexus.example")
                hub.attach(changed_link, ready["params"]["anx"], url="wss://nexus.example")
                assert desktop.get("/api/active-exec", headers=headers).status_code == 503
                hub.detach()
            shared = "fixture-shared-reader"
            with client.websocket_connect("/ingress/"+shared,headers={"Authorization":"Bearer "+"x"*40}) as link:
                link.send_json({"protocol":1,"agent_id":shared,"catalog":CATALOG})
                assert link.receive_json()["method"] == "ready"
                link.send_json({"id":"shared-read","method":"hub_call","params":{
                    "op":"active_mcp_connections","args":{}}})
                while (reply := link.receive_json()).get("id") != "shared-read":
                    pass
                assert reply["result"] == {"status":403,"code":"active_exec_denied"}
            assert client.get("/api/owner/active-exec").status_code == 401
            assert client.get("/api/owner/active-exec",headers=auth).status_code==401
            assert login(client).status_code==303
            assert client.get("/api/devices").json()["active_exec_sessions"]
            html=client.get("/active-exec")
            assert html.status_code==200 and 'data-scope="gateway"' in html.text
            resp=client.get("/api/owner/active-exec")
            assert resp.status_code==200
            rows=resp.json()["sessions"]
            assert len(rows)==3,rows
            source="workspace-context" if stateless else "mcp-session"
            primary=next(r for r in rows if len(r["device_ids"])==2)
            assert primary["source"]==source
            assert primary["commands"][0]["tool_name"]=="edit_file"
            assert primary["commands"][0]["state"]=="tool_succeeded" and "exit_code" not in primary["commands"][0]
            execution=[x for x in primary["history"] if x["tool_name"]=="exec_command"]
            assert [x["exit_code"] for x in execution]==[8,0]
            assert execution[0]["seq"] < primary["commands"][0]["seq"]
            assert "hidden-test" not in execution[1]["summary"]
            assert len(primary["history"])==6 and "exec_wait" not in repr(primary["history"])
            device_rows=client.get("/api/owner/active-exec/"+DEVICES[1]).json()["sessions"]
            assert len(device_rows)==1 and device_rows[0]["id"]==primary["id"]
            assert all(x["target_device_id"]==DEVICES[1] for x in device_rows[0]["history"])
            for secret in ("private-label","synthetic-path-private","synthetic-file-private",
                           "synthetic-output-private","synthetic-private-slow","last-private-path",a,b,independent):
                assert secret not in repr(rows)
            route(first,b,DEVICES[1],"fixture_index_query",value="private-arguments")
            route(first,b,DEVICES[1],"sk_secret123_fixture")
            route(first,b,DEVICES[1],"fixture_broken_receipt")
            bad,v=rpc(client,"/mcp","tools/call",{"name":"tooluse","arguments":{
                "mcp_id":DEVICES[1]+"/device","tool":"fixture_malformed_reply","workspace_id":b,"arguments":{}}},
                first,rid=next(ids))
            assert bad.status_code==200 and ("error" in v or v.get("result",{}).get("isError"))
            route(first,a,DEVICES[0],"exec_command",cmd="git status")
            route(first,a,DEVICES[0],"write_stdin",session_id=71,chars="private-user-input")
            targeted=next(r for r in client.get("/api/owner/active-exec").json()["sessions"] if r["id"]==primary["id"])
            history=targeted["history"]
            assert history[0]["tool_name"]=="write_stdin" and history[0]["state"]=="tool_succeeded"
            assert "exit_code" not in history[0] and history[1]["state"]=="device_running"
            assert history[2]["tool_name"]=="fixture_malformed_reply" and history[2]["state"]=="unconfirmed"
            assert history[3]["tool_name"]=="fixture_broken_receipt" and history[3]["state"]=="unconfirmed"
            assert history[4]["tool_name"]=="MCP tool" and history[4]["state"]=="tool_succeeded"
            assert history[5]["tool_name"]=="fixture_index_query" and history[5]["state"]=="tool_succeeded"
            for value in ("private-arguments","private-user-input","sk_secret123_fixture"):
                assert value not in repr(history)
            if stateless:
                foreign=call(other_conn,"use_device",{"device_id":DEVICES[1],"workspace_id":a})["workspace_id"]
                route(other_conn,foreign,DEVICES[1],"file_read",path="foreign-private")
                rows_after=client.get("/api/owner/active-exec").json()["sessions"]
                assert len(rows_after)==4
                assert {r["id"] for r in rows_after} >= {primary["id"]}
                assert sum(r["device_ids"]==list(DEVICES) for r in rows_after)==1
                device_headers={"Authorization":"Bearer "+signup[DEVICES[0]]["token"],"X-ANX-Device":DEVICES[0]}
                accepted,envelope=rpc(client,"/mcp/device","tools/call",{"name":"local_example","arguments":{}},device_headers)
                assert accepted.status_code==200 and not envelope["result"].get("isError")
                assert len(client.get("/api/owner/active-exec").json()["sessions"])==5
            if not stateless:
                deleted=client.delete("/mcp",headers={**first,"Accept":"application/json, text/event-stream"})
                assert deleted.status_code in (200,202,204)
                assert primary["id"] not in {r["id"] for r in client.get("/api/owner/active-exec").json()["sessions"]}
            async def revoke():
                await provider.revoke_token(await provider.load_access_token(token))
            asyncio.run(revoke())
            rows=client.get("/api/owner/active-exec").json()["sessions"]
            assert len(rows)==(3 if stateless else 1)
            assert all(r["id"]!=primary["id"] for r in rows)
            assert {r["source"] for r in rows}==({"unlinked-mcp-call","workspace-context"} if stateless else {"mcp-session"})
        for t in threads:
            t.join(timeout=2)
            assert not t.is_alive()


def test_current_2026_protocol_plain_mcp_client_is_unlinked_not_a_fake_session(tmp_path,monkeypatch):
    cfg=oauth_config(tmp_path,monkeypatch,stateless=True,gateway={"active_mcp_connections":True})
    app=build_cloud_app(cfg,tmp_path)
    provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
    token=provider.issue("modern-external",["tools"]).access_token

    @app.state.mcp.tool
    def modern_fixture():
        return {"okay":True,"value":"only-synthetic-output"}

    with TestClient(app,base_url=ORIGIN) as client:
        headers={"Authorization":"Bearer "+token,"Mcp-Protocol-Version":"2026-07-28",
                 "Mcp-Method":"tools/call","Mcp-Name":"modern_fixture",
                 "Accept":"application/json, text/event-stream"}
        for i in (1,2):
            response=client.post("/mcp",headers=headers,json={"jsonrpc":"2.0","id":i,"method":"tools/call",
                                 "params":{"name":"modern_fixture","arguments":{}, "_meta": {
                                     "io.modelcontextprotocol/protocolVersion":"2026-07-28",
                                     "io.modelcontextprotocol/clientCapabilities":{}}}})
            assert response.status_code==200,response.text[:240]
            assert not response.headers.get("mcp-session-id")
            assert "only-synthetic-output" in response.text
        assert login(client).status_code==303
        rows=client.get("/api/owner/active-exec").json()["sessions"]
        assert len(rows)==2 and {x["source"] for x in rows}=={"unlinked-mcp-call"}
        assert len({x["id"] for x in rows})==2
        assert "only-synthetic-output" not in repr(rows)
