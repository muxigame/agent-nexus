"""Real OAuth gateway/ingress/owner UI; no actual remote process or secrets."""
import asyncio
from copy import deepcopy
from threading import Event,Thread
from agent_nexus.features import WORKSPACE_COMMAND
from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import COOKIE,InboxWeb
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN,login,oauth_config
from test_gateway_device_mcp import INIT,rpc
from starlette.testclient import TestClient

def test_owner_workspace_no_share_real_gateway(tmp_path,monkeypatch):
    actor,other,unlisted="owner-workspace","another-workspace","unlisted"
    device="fixture-workspace-live"
    config=oauth_config(tmp_path,monkeypatch,gateway={"active_exec_owner_clients":{actor:[device],other:[device]}})
    app=build_cloud_app(config,tmp_path)
    gateway=app.state.gateway
    clock=[100.]
    gateway._owner_workspace_exec.clock=lambda:clock[0]
    provider=InboxWeb(gateway,app.state.mcp,config).provider
    grants={n:provider.issue(n,["tools"]).access_token for n in (actor,other,unlisted)}
    auth={n:{"Authorization":"Bearer "+token} for n,token in grants.items()}
    invite=app.state.enrollment.create_invite(agent_id=device)
    creds=app.state.enrollment.enroll({"invite":invite["code"],"hostname":"Visible Fixture Device"})
    catalog=deepcopy(CATALOG)
    catalog["mcps"]["device"]["tools"]=[
        {"name":"exec_command","inputSchema":{"type":"object","required":["cmd"],"properties":{"cmd":{"type":"string"}}}},
        *({"name":name,"inputSchema":{"type":"object","required":["session_id"],
                                      "properties":{"session_id":{"type":"integer"}}}} for name in ("exec_wait","exec_kill"))]
    path="/api/owner/active-exec/"+device
    page="/devices/"+device+"/active-exec"

    with TestClient(app,base_url=ORIGIN) as client:
        for headers in auth.values():
            assert rpc(client,"/mcp","initialize",INIT,headers)[0].status_code==200
        with client.websocket_connect("/ingress/"+device,
                                      headers={"Authorization":"Bearer "+creds["token"]}) as socket:
            socket.send_json({"protocol":1,"agent_id":device,"catalog":catalog,
                              "anx":{"features":["exec-audit/1", WORKSPACE_COMMAND],"version":"0.8.67"}})
            assert socket.receive_json()["method"]=="ready"
            calls=[]
            seq=100
            held=Event()
            delayed=None

            def answer():
                nonlocal seq,delayed
                try:
                    while True:
                        req=socket.receive_json()
                        if req.get("method")=="tool_call":
                            name=req["params"]["tool"]
                            calls.append(name)
                            cmd=req["params"]["arguments"].get("cmd")
                            if cmd=="synthetic slow marker":
                                delayed=req["id"]
                                held.set()
                                continue
                            if cmd=="git diff --check":
                                data={"exit_code":0}
                            elif name=="exec_command":
                                seq+=1
                                data={"session_id":seq,"output":"synthetic private stdout"}
                            else:
                                data={"exit_code":0 if name=="exec_wait" else -15}
                            socket.send_json({"id":req["id"],"result":{
                                "isError":False,"content":[],"structuredContent":data}})
                            if cmd=="git diff --check":
                                socket.send_json({"id":delayed,"result":{"isError":False,"content":[],
                                                                         "structuredContent":{"exit_code":9}}})
                        elif "id" in req:
                            socket.send_json({"id":req["id"],"result":{}})
                except Exception:
                    return

            thread=Thread(target=answer,daemon=True)
            thread.start()

            def call(actor_id,name,args,*,error=False):
                res,env=rpc(client,"/mcp","tools/call",{"name":name,"arguments":args},auth[actor_id])
                assert res.status_code==200
                result=env["result"]
                assert bool(result.get("isError")) == error,result
                if error:
                    return result
                return result.get("structuredContent") or {}

            handles={n:call(n,"use_device",{"device_id":device,"session_name":"fixture-private-label"})["workspace_id"]
                     for n in auth}
            def tool(actor_id,name,args,handle=None,*,error=False):
                return call(actor_id,"tooluse",{"tool":name,"mcp_id":device+"/device",
                            "workspace_id":handle or handles[actor_id],"arguments":args},error=error)
            audit=gateway._owner_workspace_exec
            resolve_grant=audit.valid_grant
            grant_entered,grant_released,grant_timed_out=Event(),Event(),Event()
            def slow_grant(who, ref):
                grant_entered.set()
                if not grant_released.wait(3):
                    grant_timed_out.set()
                    raise TimeoutError("only the fixture audit backend is slow")
                return resolve_grant(who,ref)
            audit.valid_grant=slow_grant
            try:
                token=tool(actor,"exec_command",{"cmd":"synthetic_private_cmd marker"})["session_id"]
                assert grant_entered.wait(1)
                assert client.get("/healthz").status_code==200
                assert not grant_timed_out.is_set()
            finally:
                grant_released.set()
            assert client.get(path).status_code==401
            login_redirect=client.get(page+"?next=//evil.invalid",follow_redirects=False)
            assert login_redirect.status_code==302
            assert login_redirect.headers["location"]=="/auth/login?next=%2Fdevices%2F"+device+"%2Factive-exec"
            # Even a valid, allowlisted Workspace client cannot read console data.
            for headers in auth.values():
                assert client.get(path,headers=headers).status_code==401
            client.cookies.set(COOKIE,grants[other])
            assert client.get(path).status_code==401
            assert "active_exec_shares" not in client.get("/api/devices").json()
            client.cookies.clear()
            assert login(client).status_code==303
            assert client.get("/api/devices").json()["active_exec_shares"] is True
            assert client.get("/api/owner/active-exec/unlisted").json()=={
                "enabled":False,"availability":"not_allowed","sessions":[]}
            html=client.get(page)
            assert html.status_code==200 and 'data-mode="workspace"' in html.text
            assert "/console/owner-exec.js" in html.text
            assert client.get("/console/owner-exec.js").status_code==200

            def live():
                resp=client.get(path)
                assert resp.status_code==200 and resp.headers["Cache-Control"]=="no-store"
                data=resp.json()
                assert data["enabled"] is True and data["availability"]=="ready"
                return data["sessions"]

            rows=live()
            assert len(rows)==1
            item=rows[0]["commands"][0]
            assert item["state"]=="device_running" and item["age_ms"]==0
            assert item["summary"]=="exec_command \u2026 \u53c2\u6570\u9690\u85cf"
            for secret in ("synthetic_private_cmd","synthetic private stdout","fixture-private-label",*handles.values()):
                assert secret not in repr(rows)
            denied=tool(other,"exec_wait",{"session_id":token},handle=handles[actor],error=True)
            assert denied["isError"] and "exec_wait" not in calls
            assert live()[0]["commands"][0]["state"]=="device_running"
            tool(unlisted,"exec_command",{"cmd":"git status"})
            assert len(live())==1
            tool(actor,"exec_wait",{"session_id":token})
            assert live()[0]["commands"][0]["state"]=="device_exit"
            another=tool(actor,"exec_command",{"cmd":"git --version"})["session_id"]
            tool(actor,"exec_kill",{"session_id":another})
            assert [x["exit_code"] for x in live()[0]["commands"]]==[-15]
            assert live()[0]["commands"][0]["state"]=="device_terminated"
            assert live()[0]["commands"][0]["seq"]==2
            assert live()[0]["commands"][0]["summary"]=="git --version"
            slower=Thread(target=lambda:tool(actor,"exec_command",{"cmd":"synthetic slow marker"}),daemon=True)
            slower.start()
            assert held.wait(3)
            tool(actor,"exec_command",{"cmd":"git diff --check"})
            slower.join(timeout=3)
            assert not slower.is_alive()
            both=live()[0]
            assert both["commands"][0]["summary"]=="git diff --check"
            assert both["commands"][0]["exit_code"]==0 and both["commands"][0]["seq"]==4
            assert both["history"][1]["seq"]==3 and both["history"][1]["exit_code"]==9
            clock[0]+=44
            assert live()[0]["commands"][0]["completed_age_ms"]==44000
            clock[0]+=2
            assert not live()
            tool(actor,"exec_command",{"cmd":"git status"})
            assert live()
            async def revoke():
                verified=await provider.load_access_token(grants[actor])
                await provider.revoke_token(verified)
            asyncio.run(revoke())
            assert live()==[]
            actual=tool(other,"exec_command",{"cmd":"git status"})["session_id"]
            assert live() and type(actual) is int
            gateway.store.expire_handle(handles[other])
            assert live()==[]
            assert calls.count("exec_command")==7 and calls.count("exec_wait")==1 and calls.count("exec_kill")==1
        thread.join(timeout=2)
        assert not thread.is_alive()
