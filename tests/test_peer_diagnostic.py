from types import SimpleNamespace as Obj
import asyncio
import pytest
from agent_nexus.peer_diagnostic import measure, local_only

class Fixture:
    def __init__(self):
        self.generation=("registered-generation","self")
        self.connector=Obj(links={k:Obj(port=p,alive=True,diagnostic_generation=self.generation)
                                  for k,p in (("target",13001),("neighbor",13002))})
        self.calls=[]

    async def permitted(self,peer):
        return True

    async def ping(self,port,*,count,timeout,still_current):
        assert count==1 and timeout==2.0 and still_current()
        self.calls.append(port)
        return 2.12

    async def run(self,peer="target",binding=None):
        return await measure(peer,binding or self.generation[0],current=lambda:self.generation,
                get_connector=lambda:self.connector,permitted=self.permitted,ping=self.ping)

@pytest.mark.asyncio
async def test_exact_target_once():
    t=Fixture()
    assert await t.run()=={"status":"ok","kind":"direct_tunnel","rtt_ms":2.12}
    assert t.calls==[13001]


@pytest.mark.asyncio
@pytest.mark.parametrize("state",["missing","relay-only","dead","stale","unauthorized","invalid","wrong-binding","changed-before","failed","timeout","changed-after"])
async def test_fail_closed(state):
    t=Fixture();peer="target";binding=None
    if state in ("missing","relay-only"):t.connector.links.pop(peer)
    if state=="dead":t.connector.links[peer].alive=False
    if state=="stale":t.connector.links[peer].diagnostic_generation=("old","self")
    if state=="invalid":peer="https://someone.invalid:2222"
    if state=="wrong-binding":binding="wrong"
    if state=="unauthorized":
        async def denied(peer):return False
        t.permitted=denied
    if state=="changed-before":
        async def replaced(peer):
            t.connector.links[peer]=Obj(port=13001,alive=True,diagnostic_generation=t.generation)
            return True
        t.permitted=replaced
    if state in ("failed","timeout","changed-after"):
        async def ping(port,**opts):
            t.calls.append(port)
            if state=="failed":raise OSError("not exported")
            if state=="timeout":raise asyncio.TimeoutError
            t.generation=("fresh","self");return 1
        t.ping=ping
    output=await t.run(peer,binding)
    assert output["status"]=="unavailable" and output["rtt_ms"] is None
    assert t.calls==([13001] if state in ("failed","timeout","changed-after") else [])


def test_loopback_only():
    assert local_only("127.0.0.1") and local_only("::1") and local_only("::ffff:127.0.0.1")
    assert not local_only("192.0.2.1") and not local_only("localhost") and not local_only(None)


@pytest.mark.asyncio
async def test_real_http_route_limits_existing_loopback_probe(monkeypatch,tmp_path):
    import httpx
    from agent_nexus import agent, features, p2p, p2p_firewall, terminal, vnc, mesh
    from agent_nexus import join as joining
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    counts={"target":0,"neighbor":0}
    async def serve(reader,writer,name):
        try:
            if await reader.readline()==mesh.PING:
                counts[name]+=1
                writer.write(mesh.PONG)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    servers={}
    try:
        for name in counts:
            servers[name]=await asyncio.start_server(
                lambda r,w,n=name:serve(r,w,n),"127.0.0.1",0)
        hub=agent.HubLink()
        hub.features=frozenset((features.HUB_CALL,features.REMOTE))
        hub._send,hub.connection_id,hub.gateway_id=object(),"current","gateway"
        async def call(op,body,**kwargs):
            assert op=="device_admin"
            return {"devices":[dict(device_id=name,online=True) for name in counts]}
        hub.call=call
        connector=Obj(links={n:Obj(port=s.sockets[0].getsockname()[1],
                     alive=True,diagnostic_generation=("current","self")) for n,s in servers.items()})
        monkeypatch.setattr(agent,"HubLink",lambda:hub)
        monkeypatch.setattr(terminal,"available",lambda:True)
        monkeypatch.setattr(vnc,"available",lambda:(False,"test","test"))
        monkeypatch.setattr(p2p_firewall,"launch_path",lambda *_:"fake")
        monkeypatch.setattr(p2p,"AgentSidecar",lambda *_,**__:None)
        monkeypatch.setattr(p2p,"Connector",lambda *_,**__:connector)
        old=joining.cloud_config
        monkeypatch.setattr(joining,"cloud_config",lambda root:{**old(root),"agent_id":"self"})
        sup=Supervisor(tmp_path);app=build_app(sup)
        prefix="/api/remote/connections/target/diagnostic"
        base=f"http://127.0.0.1:{sup.cfg.port}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=("192.0.2.10",1)),base_url=base) as c:
            assert (await c.get(prefix,headers={"X-ANX-Gateway":"current"})).status_code==403
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=("127.0.0.1",1)),base_url=base) as c:
            assert (await c.get(prefix)).json()["status"]=="unavailable"
            assert counts=={"target":0,"neighbor":0}
            r=await c.get(prefix,headers={"X-ANX-Gateway":"gateway"})
            assert r.status_code==200 and r.json()["kind"]=="direct_tunnel" and r.json()["rtt_ms"]>=0
            assert r.headers["cache-control"]=="no-store"
            assert counts=={"target":1,"neighbor":0}
            hub.connection_id="changed"
            assert (await c.get(prefix,headers={"X-ANX-Gateway":"gateway"})).json()["status"]=="unavailable"
            assert counts=={"target":1,"neighbor":0}
    finally:
        for server in servers.values():server.close()
        await asyncio.gather(*(s.wait_closed() for s in servers.values()))
