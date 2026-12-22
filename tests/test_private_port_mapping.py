"""Synthetic loopback mapping frames and authenticated private gateway arbitration."""
import asyncio
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from agent_nexus import port_mapping as ports
from agent_nexus.cloud import build_cloud_app
from agent_nexus.remote_hub import BEGIN, READY, ERROR, frame
from test_agents_gateway import CATALOG
from test_console_m16 import ORIGIN
from test_remote_m19 import network_config

class Pipe:
    def __init__(self, reader):
        self.reader=reader
    def write(self,data):
        self.reader.feed_data(data)
    async def drain(self):
        await asyncio.sleep(0)
    def close(self):
        self.reader.feed_eof()

@pytest.mark.asyncio
async def test_pending_grant_scope_one_lease_and_exact_cleanup(monkeypatch):
    owner=ports.PortMaps(lambda:("target-generation","target"),None,protected=lambda:{8120})
    intent="a"*32
    with pytest.raises(ports.PortError,match="protected"):
        owner.auto_grant("source",8120,intent,"target-generation")
    owner.auto_grant("source",8121,intent,"target-generation")
    assert owner.view()["grants"][0]["remaining_s"]<=ports.AUTO_WINDOW_S

    async def dialogue(caller,port,which,op="lease"):
        inbound, outbound=asyncio.StreamReader(),asyncio.StreamReader()
        inp,out=Pipe(inbound),Pipe(outbound)
        data={"op":op,"port":port}
        if which is not None:
            data["intent"]=which
        inp.write(frame(BEGIN,data))
        task=asyncio.create_task(owner.serve(caller,inbound,out))
        kind,raw=await asyncio.wait_for(ports.read_frame(outbound),1)
        return kind,raw,inp,task
    for caller,port,which in [("other",8121,intent),("source",8122,intent),("source",8121,"b"*32),("source",8121,None)]:
        kind,_,inp,task=await dialogue(caller,port,which)
        assert kind==ERROR
        inp.close()
        await asyncio.wait_for(task,1)
    assert len(owner.grants)==1
    kind,_,live,task=await dialogue("source",8121,intent)
    assert kind==READY and ports.AUTO_WINDOW_S<owner.view()["grants"][0]["remaining_s"]<=ports.TTL
    duplicate,_,inp,other=await dialogue("source",8121,intent)
    assert duplicate==ERROR
    inp.close()
    await asyncio.wait_for(other,1)
    owner.auto_revoke("source",8122,intent,"target-generation")
    assert owner.grants
    live.close()
    await asyncio.wait_for(task,1)
    assert not owner.grants
    kind,_,inp,task=await dialogue("source",8121,intent)
    assert kind==ERROR
    inp.close()
    await asyncio.wait_for(task,1)

@pytest.mark.parametrize("enabled",[False,True])
def test_gateway_negotiates_exact_mapping_with_live_registered_peers(tmp_path,monkeypatch,enabled):
    cfg=network_config(tmp_path,monkeypatch)
    cfg["gateway"]={"private_port_mapping":enabled}
    app=build_cloud_app(cfg,tmp_path)
    source,target,old="fixture-port-source","fixture-port-target","fixture-port-old"
    tokens={}
    for device in (source,target,old):
        key=app.state.enrollment.create_invite(agent_id=device)
        tokens[device]=app.state.enrollment.enroll({"invite":key["code"],"hostname":device})["token"]
    with TestClient(app,base_url=ORIGIN) as client,ExitStack() as stack:
        sockets={}
        for device,features in ((source,[ports.FEATURE,ports.AUTO_FEATURE]),
                                (target,[ports.FEATURE,ports.AUTO_FEATURE]),(old,[ports.FEATURE])):
            conn=stack.enter_context(client.websocket_connect("/ingress/"+device,headers={
                "Authorization":"Bearer "+tokens[device]}))
            conn.send_json({"protocol":1,"agent_id":device,"catalog":CATALOG,
                            "anx":{"features":features,"version":"0.8.62"}})
            assert conn.receive_json()["method"]=="ready"
            sockets[device]=conn
        s,t=sockets[source],sockets[target]
        def hub(rid,op,args):
            s.send_json({"id":rid,"method":"hub_call","params":{"op":op,"args":args}})
        def answer(conn,rid):
            while True:
                m=conn.receive_json()
                if m.get("id")==rid:
                    return m
        def reverse():
            while True:
                m=t.receive_json()
                if m.get("method")=="private_port_intent":
                    return m
        hub("list","device_admin",{"op":"list"})
        listing={d["device_id"]:d for d in answer(s,"list")["result"]["devices"]}
        assert bool(listing[target].get("port_mapping_auto")) is enabled
        assert not listing[old].get("port_mapping_auto")
        request={"action":"open","target":target,"port":8121,"intent":"a"*32}
        hub("spoof","port_map_intent",{**request,"caller":"third-party"})
        assert "error" in answer(s,"spoof")
        hub("mixed","port_map_intent",{**request,"target":old})
        assert "error" in answer(s,"mixed")
        hub("open","port_map_intent",request)
        if not enabled:
            assert "error" in answer(s,"open")
            return
        req=reverse()
        assert req["params"]=={"action":"open","caller":source,"port":8121,"intent":"a"*32}
        t.send_json({"id":req["id"],"result":{"ok":True}})
        assert answer(s,"open")["result"]=={"ok":True}
        hub("locked","lock_report",{"locked":True})
        assert answer(s,"locked")["result"]["locked"] is True
        req=reverse()
        assert req["params"]=={"action":"close","caller":source,"port":8121,"intent":"a"*32}
        t.send_json({"id":req["id"],"result":{"ok":True}})
        hub("blocked","port_map_intent",{**request,"intent":"b"*32})
        assert "error" in answer(s,"blocked")


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_fails",[False,True])
async def test_auto_mapping_source_listener_and_target_scope_cleanup_without_real_socket(monkeypatch,bind_fails):
    target=ports.PortMaps(lambda:("gateway-target","target"),None)
    intent="c"*32
    target.auto_grant("source",8121,intent,"gateway-target")
    handlers=[]
    async def fake_dial(peer, context):
        assert peer=="target" and context==("gateway-source","source")
        inc,out=asyncio.StreamReader(),asyncio.StreamReader()
        handlers.append(asyncio.create_task(target.serve("source",inc,Pipe(out))))
        return out,Pipe(inc)

    class FakeServer:
        sockets=[SimpleNamespace(getsockname=lambda:("127.0.0.1",49150))]
        async def start_serving(self):
            return None
        def close(self):
            return None

    async def bind_fake(handler,host,port,**options):
        assert host=="127.0.0.1" and port==0
        if bind_fails:
            raise OSError("synthetic collision")
        return FakeServer()
    monkeypatch.setattr(ports.asyncio,"start_server",bind_fake)
    source=ports.PortMaps(lambda:("gateway-source","source"),fake_dial)
    stopped=[]
    source.on_stop=lambda item:stopped.append((item.port,item.intent))
    if bind_fails:
        with pytest.raises(ports.PortError) as exc:
            await source.create("target",8121,0,"gateway-source",intent=intent)
        assert exc.value.code=="port_in_use" and source.view()["mappings"]==[]
    else:
        created=await source.create("target",8121,0,"gateway-source",intent=intent)
        assert created["local_port"]==49150 and ports.AUTO_WINDOW_S<created["remaining_s"]<=ports.TTL
        assert "intent" not in created
        source.stop(created["id"])
        assert stopped==[(8121,intent)]
    await asyncio.wait_for(asyncio.gather(*handlers),1)
    assert not target.grants and not source.mappings
