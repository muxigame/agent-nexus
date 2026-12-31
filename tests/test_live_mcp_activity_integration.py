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
    cfg=oauth_config(tmp_path,monkeypatch,stateless=stateless,gateway={"active_mcp_connections":True,"mcp_intent_free_text":True})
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
        {"name":"edit_file","inputSchema":{"type":"object","required":["path","old_string","new_string"],
         "properties":{"path":{"type":"string"},"old_string":{"type":"string"},"new_string":{"type":"string"}}}},
        {"name":"write_stdin","inputSchema":{"type":"object","required":["session_id","chars"],
         "properties":{"session_id":{"type":"integer"},"chars":{"type":"string"}}}},
    ]
    cats["mcps"]["fixture"] = {"tools":[
        {"name":name,"inputSchema":{"type":"object"}}
        for name in ("fixture_index_query","sk_secret123_fixture","fixture_broken_receipt","fixture_malformed_reply")
    ]}
    for d in DEVICES:
        e=app.state.enrollment.create_invite(agent_id=d)
        signup[d]=app.state.enrollment.enroll({"invite":e["code"],"hostname":"Synthetic Device"})
    threads=[]
    dispatched=[]
    label="\u68c0\u67e5\u5de5\u4f5c\u7535\u8111\u7684\u8fdc\u63a7\u5ef6\u8fdf\u539f\u56e0"
    sensitive="\u68c0\u67e5\u5bc6\u7801\u6e17\u6f0f"
    with TestClient(app,base_url=ORIGIN) as client:
        with ExitStack() as stack:
            for d in DEVICES:
                sock=stack.enter_context(client.websocket_connect("/ingress/"+d,headers={
                    "Authorization":"Bearer "+signup[d]["token"]}))
                sock.send_json({"protocol":1,"agent_id":d,"catalog":cats,
                                "anx":{"features":["workspace-command/1","workspace-edit-existing/1"],"version":"0.8.67"}})
                assert sock.receive_json()["method"]=="ready"

                def serve(s):
                    running_scopes=set()
                    try:
                        while True:
                            req=s.receive_json()
                            if req.get("method")=="tool_call":
                                params=req["params"]
                                tool=params["tool"]
                                dispatched.append((tool,dict(params["arguments"])))
                                cmd=params["arguments"].get("cmd")
                                if tool in ("exec_wait","write_stdin") and params.get("scope") not in running_scopes:
                                    s.send_json({"id":req["id"],"result":{"isError":True,"content":[]}})
                                    continue
                                if tool=="exec_command" and cmd!="git diff --check synthetic-private-slow":
                                    running_scopes.add(params["scope"])
                                if tool in ("exec_wait","write_stdin"):
                                    running_scopes.discard(params["scope"])
                                if cmd=="git diff --check synthetic-private-slow":
                                    slow_entered.set()
                                    if not release_slow.wait(3):
                                        raise TimeoutError("fixture did not release")
                                    data={"exit_code":8}
                                else:
                                    data=({"session_id":71,"job":"synthetic-job-token"} if tool=="exec_command" else {"exit_code":0} if tool=="exec_wait"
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

            def route(h,work,d,tool,*,mcp="device",**args):
                return call(h,"tooluse",{"mcp_id":d+"/"+mcp,"tool":tool,"workspace_id":work,"arguments":args})

            def edit(work,path):
                return route(first,work,DEVICES[1],"edit_file",path=path,old_string="fixture-old",new_string="fixture-new")

            a=call(first,"use_device",{"device_id":DEVICES[0],"session_name":"private-label","intent":label})["workspace_id"]
            independent=call(second,"use_device",{"device_id":DEVICES[0]})["workspace_id"]
            route(first,a,DEVICES[0],"exec_command",cmd="python -B -m pytest -q hidden-test")
            slow_result=[]
            def slow_command():
                try:
                    slow_result.append(route(first,a,DEVICES[0],"exec_command",cmd="git diff --check synthetic-private-slow"))
                except Exception as exc:
                    slow_result.append(exc)
            t=Thread(target=slow_command,daemon=True)
            t.start()
            try:
                assert slow_entered.wait(3)
                # Starting commands on a happens while a is live. Selecting b retires a's
                # start/write permission; an already-running command is allowed to finish.
                b=call(first,"use_device",{"device_id":DEVICES[1],"workspace_id":a})["workspace_id"]
                edit(b,"synthetic-path-private")
                edit(b,"last-private-path")
            finally:
                release_slow.set()
                t.join(timeout=3)
            assert not t.is_alive() and len(slow_result)==1 and isinstance(slow_result[0],dict),slow_result
            route(first,a,DEVICES[0],"exec_wait",session_id=71)
            route(second,independent,DEVICES[0],"file_read",path="synthetic-path-private")
            call(other_conn,"local_example",{})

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
                edited = next(event for row in view.json()["sessions"] for event in row["history"] if event["tool_name"] == "edit_file")
                assert edited["input"] == {"path":"last-private-path","old_string":"fixture-old","new_string":"fixture-new"}
                whole = desktop.get("/api/active-exec?event="+edited["id"],headers=headers)
                assert whole.json()["input"] == edited["input"] and "synthetic-file-private" in whole.json()["output"]
                assert desktop.get("/api/active-exec/"+DEVICES[0]+"?event="+edited["id"],headers=headers).status_code == 404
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
            assert execution[1]["summary"] == "python -B -m pytest -q hidden-test"
            assert len(primary["history"])==6 and "exec_wait" not in repr(primary["history"])
            assert any(x.get("intent") == label and x["tool_name"]=="use_device" for x in primary["history"])
            device_rows=client.get("/api/owner/active-exec/"+DEVICES[1]).json()["sessions"]
            assert len(device_rows)==1 and device_rows[0]["id"]==primary["id"]
            assert all(x["target_device_id"]==DEVICES[1] for x in device_rows[0]["history"])
            # the arguments are in the list, what came back is fetched by the call's id
            assert "synthetic-private-slow" in repr(rows) and "synthetic-path-private" in repr(rows)
            for apart in ("private-label","synthetic-file-private","synthetic-output-private",a,b,independent):
                assert apart not in repr(rows)
            edited = next(x for x in primary["history"] if x["tool_name"]=="edit_file")
            assert "synthetic-file-private" in client.get("/api/owner/active-exec?event="+edited["id"]).json()["output"]
            assert client.get("/api/owner/active-exec?event=gone").status_code == 404
            route(first,b,DEVICES[1],"fixture_index_query",mcp="fixture",value="private-arguments")
            route(first,b,DEVICES[1],"sk_secret123_fixture",mcp="fixture")
            route(first,b,DEVICES[1],"fixture_broken_receipt",mcp="fixture")
            bad,v=rpc(client,"/mcp","tools/call",{"name":"tooluse","arguments":{
                "mcp_id":DEVICES[1]+"/fixture","tool":"fixture_malformed_reply","workspace_id":b,"arguments":{}}},
                first,rid=next(ids))
            assert bad.status_code==200 and ("error" in v or v.get("result",{}).get("isError"))
            call(first,"tooluse",{"mcp_id":DEVICES[1]+"/fixture","tool":"fixture_index_query",
                                    "workspace_id":b,"intent":label,"arguments":{"intent":"native arbitrary field"}})
            assert dispatched[-1] == ("fixture_index_query",{"intent":"native arbitrary field"})
            active_a=call(first,"use_device",{"device_id":DEVICES[0],"workspace_id":b})["workspace_id"]
            route(first,active_a,DEVICES[0],"exec_command",cmd="git status")
            route(first,active_a,DEVICES[0],"write_stdin",session_id=71,chars="private-user-input")
            targeted=next(r for r in client.get("/api/owner/active-exec").json()["sessions"] if r["id"]==primary["id"])
            history=[event for event in targeted["history"] if event["tool_name"]!="use_device"
                     and not (event["tool_name"]=="fixture_index_query" and event.get("intent")==label)]
            assert history[0]["tool_name"]=="write_stdin" and history[0]["state"]=="tool_succeeded"
            assert "exit_code" not in history[0] and history[1]["state"]=="device_running"
            assert history[2]["tool_name"]=="fixture_malformed_reply" and history[2]["state"]=="unconfirmed"
            assert history[3]["tool_name"]=="fixture_broken_receipt" and history[3]["state"]=="unconfirmed"
            assert history[4]["tool_name"]=="sk_secret123_fixture" and history[4]["state"]=="tool_succeeded"
            assert history[5]["tool_name"]=="fixture_index_query" and history[5]["state"]=="tool_succeeded"
            assert history[5]["input"]=={"value":"private-arguments"} and history[0]["input"]["chars"]=="private-user-input"
            call(first,"exec_command",{"cmd":"git status","workspace_id":active_a,"intent":label})
            assert dispatched[-1] == ("exec_command",{"cmd":"git status"})
            call(first,"exec_command",{"cmd":"git status","workspace_id":active_a,"intent":sensitive})
            assert dispatched[-1] == ("exec_command",{"cmd":"git status"})
            refreshed = next(r for r in client.get("/api/owner/active-exec").json()["sessions"] if r["id"]==primary["id"])
            events=refreshed["history"][:2]
            assert "intent" not in events[0] and events[1]["intent"]==label
            assert any(event["tool_name"]=="fixture_index_query" and event.get("intent")==label
                       for event in refreshed["history"])
            assert sensitive not in repr(refreshed)
            prior_dispatches = len(dispatched)
            # A retained historical association cannot issue a new report or command.
            assert call(first,"report_progress",{"description":label,"workspace_id":a})["status"] == "workspace_unavailable"
            refused, failure=rpc(client,"/mcp","tools/call",{"name":"tooluse","arguments":{
                "mcp_id":DEVICES[0]+"/device","tool":"exec_command","workspace_id":a,"arguments":{"cmd":"git status"}}},
                first,rid=next(ids))
            assert refused.status_code==200 and failure["result"]["isError"] and len(dispatched)==prior_dispatches
            assert call(other_conn,"report_progress",{"description":label,"workspace_id":active_a})["status"] == "workspace_unavailable"
            assert call(first,"report_progress",{"description":sensitive,"workspace_id":active_a})["status"] == "invalid_description"
            assert call(first,"report_progress",{"description":label,"workspace_id":active_a})["status"] == "accepted"
            expected = next(r for r in client.get("/api/owner/active-exec").json()["sessions"] if r["id"]==primary["id"])
            report = expected["report"]
            assert report == expected["history"][0] == expected["commands"][0]
            assert report["kind"]=="report" and report["state"]=="reported" and report["summary"]==label
            assert report["target_device_id"]==DEVICES[0] and "exit_code" not in report and "duration_ms" not in report
            assert len(dispatched) == prior_dispatches
            assert all("report" not in r for r in client.get("/api/owner/active-exec/"+DEVICES[1]).json()["sessions"])
            route(first,active_a,DEVICES[0],"exec_command",cmd="git status")
            expected = next(r for r in client.get("/api/owner/active-exec").json()["sessions"] if r["id"]==primary["id"])
            assert expected["commands"][0]["kind"] == "exec" and expected["report"]["id"] == report["id"]
            if stateless:
                foreign=call(other_conn,"use_device",{"device_id":DEVICES[1],"workspace_id":active_a})["workspace_id"]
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
    cfg=oauth_config(tmp_path,monkeypatch,stateless=True,gateway={"active_mcp_connections":True,"mcp_intent_free_text":True})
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

        report_headers={**headers,"Mcp-Name":"report_progress"}
        emitted=client.post("/mcp",headers=report_headers,json={"jsonrpc":"2.0","id":3,"method":"tools/call",
            "params":{"name":"report_progress","arguments":{"description":"\u68c0\u67e5\u76ee\u524d\u8fdb\u5ea6"},
                      "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",
                               "io.modelcontextprotocol/clientCapabilities":{}}}})
        assert emitted.status_code==200 and "accepted" in emitted.text
        records=client.get("/api/owner/active-exec").json()["sessions"]
        entry=next(row for row in records if "report" in row)
        assert entry["source"]=="unlinked-mcp-call" and entry["report"]["target_device_id"] is None
        assert entry["report"]["kind"]=="report" and entry["report"]["state"]=="reported"
