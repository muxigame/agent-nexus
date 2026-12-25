import asyncio
import pytest
from agent_nexus.remote import DesktopSession
from agent_nexus.remote_hub import Path, RemoteHub
from agent_nexus.vnc_bridge_timing import BridgeTiming
from test_resume import Desktop, Local, _until

@pytest.mark.parametrize("fault", ["baseline", "drain", "ack", "frozen"])
def test_actual_loopback_desktop_bridge(fault, monkeypatch):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_TIMING", "1")
    async def run():
        # Actual authenticated RemoteHub + Path + encrypted resumable loopback TCP;
        # isolated synthetic desktop, never OS input or a registered device.
        desktop = Desktop(1024)
        hub = RemoteHub(terminals=None, desktop=desktop)
        port = await hub.start()
        try:
            local = Local()
            ticket = (await hub.issue({"service":"desktop","from":"fixture"}))["ticket"]
            viewer = DesktopSession(Path(port, resume=True), ticket)
            task = asyncio.create_task(viewer.run(local))
            try:
                await _until(lambda: len(local.got) >= 1024)
                stream = viewer.stream
                assert stream is not None
                # Clear handshake ACKs; clocks remain local to each stage.
                await asyncio.sleep(.25)
                if fault == "drain":
                    native = stream._writer.drain
                    async def slow():
                        await asyncio.sleep(.14)
                        await native()
                    stream._writer.drain = slow
                elif fault == "ack":
                    # Deliberately tiny window forces the real ACK scheduler to bind.
                    # One complete 6-byte message remains inside this eight-byte replay.
                    stream.replay_max = 7
                elif fault == "frozen":
                    stream.freeze()
                    asyncio.get_running_loop().call_later(.15, stream.thaw)
                packet = bytes([5,0,17,34,51,68])
                await local.inbox.put({"type":"websocket.receive", "bytes":packet})
                await _until(lambda: viewer._bridge_timing.summary()["rows"])
                await _until(lambda: bytes(desktop.up)==packet)
                report=viewer._bridge_timing.summary()
                row=report["rows"][0]
                gaps={k:round(row.get(k+"_ns",0)/1e6,2) for k in ("transport_drain","ack_wait","attach_wait")}
                assert row["unchanged"] and row["pointer_candidate"]==1 and row["ordinal"]==1
                assert row["receive"]<=row["splice_done"]<=row["write_begin"]<=row["write_end"]<=row["drain_end"]<=row["finish"]
                assert report["overflow"]==0 and report["pointer_candidates"]==1
                if fault == "baseline":
                    assert all(v<60 for v in gaps.values()),gaps
                else:
                    key={"drain":"transport_drain","ack":"ack_wait","frozen":"attach_wait"}[fault]
                    assert gaps[key]>=110,gaps
                    assert all(v<70 for k,v in gaps.items() if k!=key),gaps
                print(fault,gaps,{"state":row.get("before_state"),"unacked":row.get("written_unacked"),"buffer":row.get("written_buffer")})
            finally:
                await local.inbox.put({"type":"websocket.disconnect"})
                await asyncio.wait_for(task,5)
        finally:
            await hub.close()
    asyncio.run(run())

def test_default_off_and_passive(monkeypatch):
    monkeypatch.delenv("ANX_DESKTOP_BRIDGE_TIMING",raising=False)
    assert DesktopSession(None,"fixture")._bridge_timing is None
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_TIMING","1")
    assert DesktopSession(None,"fixture",passive=True)._bridge_timing is None

def test_bounds_and_ambiguity():
    clock=[0]
    t=BridgeTiming(clock=lambda:clock[0],limit=2)
    for i in range(4):
        row=t.begin(0,bytes([5,0,1,2,3,4]));clock[0]+=1;t.finish(row)
    # Nonpointer, no body/length or coordinates retained; slow preceding writer operation is visible.
    row=t.begin(0,b"unrelated bytes");clock[0]+=100_000_000;t.finish(row)
    row=t.begin(0,bytes([5,128,1,2,3,4]));t.finish(row)
    report=t.summary()
    assert report["pointer_candidates"]==4 and report["overflow"]==2
    assert [x["pointer_candidate"] for x in report["rows"]]==[3,4]
    assert len(report["slow_other"])==1 and "pointer_candidate" not in report["slow_other"][0]
    assert all("payload" not in x and "data" not in x for x in report["rows"]+report["slow_other"])
