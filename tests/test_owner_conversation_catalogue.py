import threading
from contextlib import ExitStack

from starlette.testclient import TestClient
from agent_nexus.agents import sidebar
from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN, login, oauth_config

def test_catalogue_provenance_not_viewer_or_managed_flag():
    rows=[
        {"kind":"codex","id":"start","native_origin":"cli","title":"internal"},
        {"kind":"codex","id":"resumed","native_origin":"desktop","title":"external","managed":True},
        {"kind":"codex","id":"ambiguous","title":"not inferred","managed":True},
        {"kind":"codex","id":"paired","title":"private other realm"},
    ]
    facts={("codex","start"):{"author":"f"*64},("codex","resumed"):{"managed":True},
           ("codex","paired"):{"author":"e"*64,"peer_owner":"paired"}}
    assert [r["id"] for r in sidebar.catalogue_page(rows,facts,{})["sessions"]]==["start"]
    assert [r["id"] for r in sidebar.catalogue_page(rows,facts,{"source":"external"})["sessions"]]==["resumed"]
    actual=sidebar.catalogue_page(rows,facts,{"source":"all"})["sessions"]
    assert [(x["id"],x["source"]) for x in actual]==[("start","agent-nexus"),("resumed","external"),("ambiguous",None)]
    assert all("ownership" not in x for x in actual)

def test_real_owner_and_private_device_catalogue_and_exact_history(tmp_path,monkeypatch):
    cfg=oauth_config(tmp_path,monkeypatch)
    app=build_cloud_app(cfg,tmp_path)
    provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
    oauth=provider.issue("external-mcp",["tools"]).access_token
    installed={}
    for d in ("device-fixture-one","device-fixture-two","device-fixture-offline"):
        invite=app.state.enrollment.create_invite(agent_id=d)
        installed[d]=app.state.enrollment.enroll({"invite":invite["code"],"hostname":d})
    first,second,offline=tuple(installed)
    path="/api/agents/conversations"
    observed=[]
    with TestClient(app,base_url=ORIGIN) as client:
        with ExitStack() as stack:
            threads=[]
            for d in (first,second):
                socket=stack.enter_context(client.websocket_connect("/ingress/"+d,headers={
                    "Authorization":"Bearer "+installed[d]["token"]}))
                socket.send_json({"protocol":1,"agent_id":d,"catalog":CATALOG,
                                  "anx":{"features":["agents/1"],"version":"0.8.62"}})
                assert socket.receive_json()["method"]=="ready"

                def serve(s, ident):
                    try:
                        while True:
                            req=s.receive_json()
                            op=req["method"]
                            params=req.get("params",{})
                            observed.append((ident,op,params))
                            if op=="agent_sidebar":
                                index=[
                                    {"kind":"codex","id":"fixture-internal","title":"New chat","native_origin":"cli",
                                     "updated_at":11,"raw_prompt":"not-shared-fixture"},
                                    {"kind":"codex","id":"fixture-external","title":"External chat","native_origin":"desktop",
                                     "updated_at":10,"cwd":"private-path-fixture"},
                                ]
                                result=sidebar.catalogue_page(index,{("codex","fixture-internal"):{"author":"f"*64}},params)
                                if result.get("sessions"):
                                    result["sessions"][0]["raw_response"]="never-returned"
                            elif op=="agent_session_read":
                                result={"id":params.get("id"),"messages":[{"text":"selected fixture message"}]}
                            else:
                                result={}
                            s.send_json({"id":req["id"],"result":result})
                    except Exception:
                        return
                t=threading.Thread(target=serve,args=(socket,d),daemon=True)
                threads.append(t);t.start()

            assert client.get(path).status_code==401
            assert client.get(path,headers={"Authorization":"Bearer "+oauth}).status_code==401
            assert client.post(f"/api/devices/{second}/agents/agent_sidebar",json={"source":"all"},
                               headers={"Authorization":"Bearer "+oauth}).status_code==401
            creds={"Authorization":"Bearer "+installed[first]["token"],"X-ANX-Device":first}
            assert client.get(path,headers=creds).status_code==401
            remote=client.post(f"/api/devices/{second}/agents/agent_sidebar",json={"source":"all"},headers=creds)
            assert remote.status_code==200,remote.text
            assert len(remote.json()["sessions"])==2 and "never-returned" not in remote.text
            read=client.post(f"/api/devices/{second}/agents/agent_session_read",
                             json={"kind":"codex","id":"fixture-external"},headers=creds)
            assert read.status_code==200 and read.json()["id"]=="fixture-external"
            assert login(client).status_code==303

            r=client.get(path)
            assert r.status_code==200,r.text
            summary=r.json()
            assert {x["device_id"] for x in summary["sessions"]}=={first,second}
            assert {x["source"] for x in summary["sessions"]}=={"agent-nexus"}
            assert {x["device_id"]:x["online"] for x in summary["devices"]}=={first:True,second:True,offline:False}
            selected=client.get(path,params={"source":"external","device":second}).json()
            assert [(x["device_id"],x["id"]) for x in selected["sessions"]]==[(second,"fixture-external")]
            assert all("raw_response" not in x and "cwd" not in x and "ownership" not in x for x in selected["sessions"])
            assert client.get(path,params={"source":"all","device":offline}).json()["sessions"]==[]
            assert client.get(path,params={"device":"not-registered"}).status_code==404
            assert any(op=="agent_sidebar" and args["_session_identity"].get("catalogue") for d,op,args in observed)
            app.state.gateway.store.revoke_device(first)
            assert client.post(f"/api/devices/{second}/agents/agent_sidebar",json={"source":"all"},headers=creds).status_code==401
            assert first not in {d["device_id"] for d in client.get(path).json()["devices"]}
            app.state.gateway.store.revoke_device(second)
            assert client.get(path,params={"device":second}).status_code==404
        for t in threads:t.join(timeout=2)


def test_owner_aggregate_cursors_resume_all_reachable_rows_for_current_and_legacy_devices(tmp_path, monkeypatch):
    cfg = oauth_config(tmp_path, monkeypatch)
    app = build_cloud_app(cfg, tmp_path)
    modern, legacy = "modern-session-fixture", "legacy-session-fixture"
    installed = {}
    for ident in (modern, legacy):
        invite = app.state.enrollment.create_invite(agent_id=ident)
        installed[ident] = app.state.enrollment.enroll({"invite": invite["code"], "hostname": ident})
    calls = []

    def serve(socket, ident):
        try:
            while True:
                msg = socket.receive_json()
                args = msg.get("params", {})
                source, cursor = args.get("source"), args.get("cursor", 0)
                calls.append((ident, source, cursor))
                assert msg["method"] == "agent_sidebar"
                if ident == modern:
                    index = [{"kind": "codex", "id": "m" + str(i)} for i in range(101)]
                    result = sidebar.catalogue_page(index, {}, args)
                elif source in sidebar.CATALOGUE_SOURCES:
                    result = {"error": "unsupported scope", "code": "bad_sidebar_filter"}
                else:
                    assert source in sidebar.SOURCES
                    end = min(cursor + 40, 43)
                    result = {"sessions": [
                        {"kind": "codex", "id": f"{source}-{i}", "ownership": source}
                        for i in range(cursor, end)], "next": end if end < 43 else None, "available": True}
                socket.send_json({"id": msg["id"], "result": result})
        except Exception:
            return

    path = "/api/agents/conversations"
    with TestClient(app, base_url=ORIGIN) as client, ExitStack() as stack:
        for ident in (modern, legacy):
            socket = stack.enter_context(client.websocket_connect("/ingress/" + ident, headers={
                "Authorization": "Bearer " + installed[ident]["token"]}))
            socket.send_json({"protocol": 1, "agent_id": ident, "catalog": CATALOG,
                              "anx": {"features": ["agents/1"], "version": "0.8.62"}})
            assert socket.receive_json()["method"] == "ready"
            threading.Thread(target=serve, args=(socket, ident), daemon=True).start()
        assert login(client).status_code == 303
        assert client.get(path, params={"source": "agent-nexus", "device": modern}).json()["truncated"] is False
        got = client.get(path, params={"source": "all"}).json()
        assert got["truncated"] is True
        factory = {dev["device_id"]: dev for dev in got["devices"]}
        assert factory[modern]["next"] == 80
        cursor_map = factory[legacy]["legacy_cursors"]
        assert factory[legacy]["next"] is None and cursor_map == {scope: 40 for scope in sidebar.SOURCES}
        current = {(row["device_id"], row["id"]) for row in got["sessions"]}
        assert len(current) == 80 + 40 * len(cursor_map)
        assert not any("ownership" in row for row in got["sessions"])

        def page(device, scope, cursor):
            out = client.post(f"/api/devices/{device}/agents/agent_sidebar",
                              json={"source": scope, "cursor": cursor}, headers={"X-ANX": "1"})
            assert out.status_code == 200, out.text
            return out.json()

        modern_tail = page(modern, "all", factory[modern]["next"])
        assert modern_tail["next"] is None and len(modern_tail["sessions"]) == 21
        old_tails = [page(legacy, scope, cursor) for scope, cursor in cursor_map.items()]
        assert all(tail["next"] is None and len(tail["sessions"]) == 3 for tail in old_tails)
        current.update((modern, row["id"]) for row in modern_tail["sessions"])
        current.update((legacy, row["id"]) for tail in old_tails for row in tail["sessions"])
        assert len(current) == 101 + 43 * len(cursor_map)
        assert all((legacy, scope, 40) in calls for scope in cursor_map)
        # A new local UI talking to an older enrolled device can safely detect
        # the protocol version and continue paging the labelled old scopes.
        assert page(legacy, "all", 0)["code"] == "bad_sidebar_filter"
