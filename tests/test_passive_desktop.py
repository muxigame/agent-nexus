import asyncio
import json
import struct
from collections import Counter

import pytest
from agent_nexus import vnc,desktop_clipboard
from agent_nexus.remote_hub import Path,RemoteHub,READY,read_frame
from test_desktop_video import FakeScreen,_handshake


@pytest.mark.asyncio
@pytest.mark.parametrize("passive,offer_ext",[(False,True),(False,False),(True,True),(True,False)])
async def test_real_loopback_rfb_with_only_synthetic_capture(monkeypatch,passive,offer_ext):
    counts=Counter()
    # POSIX runs this synthetic Windows-session wire contract too. Scope the
    # portability override to admission; native helpers still see real OS.
    monkeypatch.setattr(vnc.DesktopService, "_supports_passive", staticmethod(lambda: True))
    class Clip:
        backend=object()
        dir_ok=False
        interval=.01
        features=("clip-text",)
        def __init__(self):counts['clip_construct']+=1
        async def start(self):counts['clip_start']+=1
        async def poll(self):
            counts['clip_poll']+=1
            return {"t":"clip","text":"fixture only"} if counts['clip_poll']==1 else None
        async def set_text(self,text):counts['clip_set']+=1
        def close(self):counts['clip_close']+=1
    class Input:
        def __init__(self):counts['input_construct']+=1
        def key(self,*args):counts['key']+=1
        def pointer(self,*args):counts['pointer']+=1
    original_send=vnc.Session._ext_send
    async def watch_send(session,value):
        if value.get('t')=='clip':counts['send_clip']+=1
        return await original_send(session,value)
    monkeypatch.setattr(vnc.Session,'_ext_send',watch_send)
    monkeypatch.setattr(desktop_clipboard,'ClipBridge',Clip)
    monkeypatch.setattr(vnc,'available',lambda:(True,'',''))
    monkeypatch.setattr(vnc,'session_disconnected',lambda:False)
    monkeypatch.setattr(vnc,'open_screen',lambda **kw:FakeScreen())
    monkeypatch.setattr(vnc,'make_input',lambda _:Input())
    monkeypatch.setattr(vnc,'list_screens',lambda:[])
    monkeypatch.setattr(vnc,'h264_available',lambda:(False,''))
    hub=RemoteHub(None,desktop=vnc.DesktopService("Synthetic"))
    await hub.start()
    w=None
    bridge=None
    try:
        from agent_nexus.features import PASSIVE_SERVICE
        service=PASSIVE_SERVICE if passive else "desktop"
        token=(await hub.issue({"service":service,"from":"synthetic-peer"}))["ticket"]
        path=Path(hub.port,resume=True)
        if passive:
            # Feed standard RFB from the local WebSocket side of the actual initiating bridge.
            from agent_nexus.remote import DesktopSession
            outbound=asyncio.Queue()
            r=asyncio.StreamReader()
            class Viewer:
                async def receive(self): return await outbound.get()
                async def send_bytes(self, data): r.feed_data(data)
                async def close(self, code=1000, reason=""): r.feed_eof()
                def write(self, data): outbound.put_nowait({"type":"websocket.receive","bytes":data})
                async def drain(self): pass
                def close_writer(self): outbound.put_nowait({"type":"websocket.disconnect"})
            w=Viewer()
            bridge=asyncio.create_task(DesktopSession(path,token,passive=True).run(w))
        else:
            r,w=await path.open(service,token)
            kind,body=await asyncio.wait_for(read_frame(r),2)
            assert kind==READY and json.loads(body)=={"service":"desktop"}
        await _handshake(r,w)
        if offer_ext:
            w.write(struct.pack(">BBHi",2,0,1,vnc.ANX_EXT))
        w.write(struct.pack(">BBHHHH",3,0,0,0,64,48))
        await w.drain()
        # First real framebuffer update; extension hello/screens may precede it.
        while True:
            kind=(await asyncio.wait_for(r.readexactly(1),2))[0]
            if kind==0:
                assert (await r.readexactly(3))[-1]>0
                break
            assert kind==vnc.EXT_TYPE
            head=await r.readexactly(7)
            await r.readexactly(struct.unpack(">I",head[3:7])[0])
        w.write(bytes([4,1,0,0])+struct.pack(">I",97))
        if not offer_ext:w.write(bytes([6,0,0,0])+struct.pack(">I",4)+b"fake")
        await w.drain()
        await asyncio.sleep(.07)
        if passive:
            assert not counts
        elif offer_ext:
            assert counts['clip_start']==counts['send_clip']==1 and counts['clip_poll']>0
            assert counts['key']==counts['input_construct']==1
        else:
            assert counts['clip_set']==counts['key']==1 and counts['clip_poll']==0
    finally:
        if bridge is not None:
            w.close_writer()
            await asyncio.wait_for(bridge,2)
        elif w is not None:
            w.close()
        await hub.close()
    if passive:
        assert not counts


@pytest.mark.asyncio
async def test_no_passive_service_before_request_refusal():
    class Never:
        called=0
        async def serve(self,*args):
            self.called+=1
            raise AssertionError("host must not start")
    host=Never()
    hub=RemoteHub(None,desktop=host)
    await hub.start()
    try:
        for secure,value in [(False,True),(True,False),(True,"true"),(True,True)]:
            ticket=(await hub.issue({"service":"desktop","from":"fixture"}))["ticket"]
            r,w=await Path(hub.port,resume=secure).open("desktop",ticket,passive_desktop=value)
            try:
                assert await asyncio.wait_for(r.read(1),1)==b""
            finally:
                w.close()
        assert host.called==0
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_passive_unavailable_platform_refuses_before_any_capture(monkeypatch):
    import sys
    from agent_nexus.remote_hub import ERROR

    service = vnc.DesktopService("Synthetic")
    assert service._supports_passive() is (sys.platform == "win32")
    if sys.platform == "win32":
        # Exercise the production refusal path on Windows without replacing
        # the platform of any capture/input/power code.
        monkeypatch.setattr(vnc.DesktopService, "_supports_passive", staticmethod(lambda: False))
    for method in ("available", "open_screen", "make_input"):
        monkeypatch.setattr(vnc, method, lambda *args, **kwargs: pytest.fail("no device probe or capture"))

    wire = asyncio.StreamReader()

    class Writer:
        def write(self, data):
            wire.feed_data(data)

        async def drain(self):
            pass

    await service.serve({"passive_desktop": True}, asyncio.StreamReader(), Writer())
    kind, payload = await asyncio.wait_for(read_frame(wire), 1)
    assert kind == ERROR
    assert json.loads(payload)["code"] == "unsupported_passive_desktop"


def test_windows_capture_does_not_issue_wake_for_passive(monkeypatch):
    from types import SimpleNamespace
    calls=[]
    def dxgi(**kwargs):
        calls.append(kwargs)
        return object()
    monkeypatch.setattr(vnc,"_backend",lambda n:SimpleNamespace(DEFAULT=True,DxgiScreen=dxgi))
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE",raising=False)
    vnc.open_screen(platform="win32")
    vnc.open_screen(platform="win32",passive=True)
    assert calls==[{},{"wake":False,"manage_power":False}]


def test_passive_server_refuses_extension_clip_without_starting_backend():
    from types import SimpleNamespace
    fake=SimpleNamespace(passive=True,clip=None,_clipboard=lambda:pytest.fail("clipboard initialized"),
                         _spawn=lambda *_:pytest.fail("clipboard task queued"))
    vnc.Session._ext_message(fake,json.dumps({"t":"clip","text":"fake"}).encode())
    assert fake.clip is None

@pytest.mark.asyncio
@pytest.mark.parametrize("ready,expect_media", [
    ({"service":"desktop","passive_desktop":True}, True),
    ({"service":"desktop"}, False),
    ({"service":"desktop","passive_desktop":1}, False),
    ({"service":"desktop","passive_desktop":True,"resume":1}, False),
    ({"service":"other","passive_desktop":True}, False),
])
async def test_viewer_validates_its_actual_loopback_stream_and_cannot_migrate(ready,expect_media):
    from agent_nexus.features import PASSIVE_SERVICE
    from agent_nexus.remote import DesktopSession
    from agent_nexus.remote_hub import frame
    class Host:
        async def serve(self, request, reader, writer):
            assert request["service"]==PASSIVE_SERVICE
            assert request["passive_desktop"] is True and "resume" not in request
            writer.write(frame(READY,ready)+b"fixture pixels")
            await writer.drain()
    class Viewer:
        seen=[]
        exits=[]
        async def send_bytes(self,data): self.seen.append(data)
        async def close(self,code=1000,reason=""): self.exits.append(code)
        async def receive(self): await asyncio.Future()
    hub=RemoteHub(None,desktop=Host())
    await hub.start()
    try:
        path=Path(hub.port,resume=True)
        token=(await hub.issue({"service":PASSIVE_SERVICE,"from":"synthetic-peer"}))["ticket"]
        viewer=Viewer()
        desktop=DesktopSession(path,token,passive=True)
        await asyncio.wait_for(desktop.run(viewer),2)
        assert not await desktop.migrate(path)
        assert (b"".join(viewer.seen)==b"fixture pixels") is expect_media
        assert viewer.exits==[1000 if expect_media else 4404]
    finally:
        await hub.close()

@pytest.mark.asyncio
async def test_gateway_rejects_stale_version_or_generation_before_contacting_host():
    from types import SimpleNamespace
    from agent_nexus.features import PASSIVE_DESKTOP, PASSIVE_SERVICE
    from agent_nexus.federation import RoutingError
    from agent_nexus.p2p_gateway import P2PGateway
    caller=SimpleNamespace(agent_id="fixture-viewer")
    calls=[]
    peer=SimpleNamespace(anx_version="test",features={"remote-hub/1",PASSIVE_DESKTOP},
                         passive_generation="x"*32)
    peers={caller.agent_id:caller,"fixture-host":peer}
    async def issue(method,params):
        calls.append((method,params))
        return {"ticket":"synthetic","service":PASSIVE_SERVICE}
    peer.call=issue
    gateway=SimpleNamespace(hub=SimpleNamespace(peer=peers.__getitem__),relay_check=None,device_name=str)
    valid={"device_id":"fixture-host","service":PASSIVE_SERVICE,"target_version":"test",
           "target_generation":"x"*32}
    for change in ({"target_version":"old"},{"target_generation":"y"*32}):
        with pytest.raises(RoutingError):
            await P2PGateway.ticket(gateway,caller,{**valid,**change})
    peer.features.remove(PASSIVE_DESKTOP)
    with pytest.raises(RoutingError):
        await P2PGateway.ticket(gateway,caller,valid)
    assert not calls
    peer.features.add(PASSIVE_DESKTOP)
    ticket=await P2PGateway.ticket(gateway,caller,valid)
    assert ticket["server_id"]=="fixture-host" and ticket["passive_generation"]=="x"*32
    assert len(calls)==1
    async def issue_while_replaced(method,params):
        peers["fixture-host"]=SimpleNamespace(**vars(peer))
        return await issue(method,params)
    peer.call=issue_while_replaced
    with pytest.raises(RoutingError):
        await P2PGateway.ticket(gateway,caller,valid)
