"""Pinned SDK identity is not a Workspace handle or an arbitrary header."""
from fastmcp import Context
from starlette.testclient import TestClient
from agent_nexus.cloud import build_cloud_app
from agent_nexus.inbox_web import InboxWeb
from test_console_m16 import ORIGIN,oauth_config
from test_gateway_device_mcp import INIT,rpc

def test_real_mcp_transport_identity_seam(tmp_path,monkeypatch):
    for stateless in (True,False):
        root=tmp_path/str(stateless);root.mkdir()
        cfg=oauth_config(root,monkeypatch,stateless=stateless)
        app=build_cloud_app(cfg,root)
        provider=InboxWeb(app.state.gateway,app.state.mcp,cfg).provider
        auth={"Authorization":"Bearer "+provider.issue("one-client",["tools"]).access_token}
        outsider={"Authorization":"Bearer "+provider.issue("another-client",["tools"]).access_token}
        connections=[]

        @app.state.mcp.tool
        def identity_probe(ctx:Context):
            c=ctx.request_context.session._connection
            connections.append(c)
            index=next(i for i,x in enumerate(connections) if x is c)
            return {"connection":index,"negotiated":bool(c.session_id),
                    "header_matches":bool(c.session_id and c.session_id==ctx.request_context.request.headers.get("mcp-session-id"))}

        with TestClient(app,base_url=ORIGIN) as client:
            headers=[]
            for i in range(2):
                resp,_=rpc(client,"/mcp","initialize",INIT,auth)
                assert resp.status_code==200
                nonce=resp.headers.get("mcp-session-id")
                assert bool(nonce) is not stateless
                authenticated=dict(auth)
                if nonce:
                    authenticated["mcp-session-id"]=nonce
                    # Complete the actual stateful initialize exchange.
                    ack=client.post("/mcp",headers={**authenticated,"Accept":"application/json, text/event-stream"},
                                  json={"jsonrpc":"2.0","method":"notifications/initialized"})
                    assert ack.status_code in (200,202)
                headers.append(authenticated)

            def probe(h):
                resp,body=rpc(client,"/mcp","tools/call",{"name":"identity_probe","arguments":{}},h)
                assert resp.status_code==200
                return body["result"]["structuredContent"]
            a=probe(headers[0]);b=probe(headers[0]);c=probe(headers[1])
            if stateless:
                assert len({a["connection"],b["connection"],c["connection"]})==3
                assert not a["negotiated"] and not b["negotiated"]
                fake=probe({**headers[0],"mcp-session-id":"pretend-session"})
                assert not fake["negotiated"] and not fake["header_matches"]
            else:
                assert a==b and a["connection"]!=c["connection"]
                assert a["negotiated"] and a["header_matches"] and c["header_matches"]
                mismatch=client.post("/mcp",headers={**outsider,"mcp-session-id":headers[0]["mcp-session-id"],
                                      "Accept":"application/json, text/event-stream"},
                                     json={"jsonrpc":"2.0","id":41,"method":"tools/call","params":{"name":"identity_probe","arguments":{}}})
                assert mismatch.status_code==404
