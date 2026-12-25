import asyncio
import contextlib
import struct
import time

import pytest
from agent_nexus import vnc
from agent_nexus.vnc_input_timing import InputTiming

@pytest.mark.parametrize("fault", ["wire", "worker", "queue", "loop"])
def test_phase_attribution(fault, monkeypatch):
    monkeypatch.setenv("ANX_DESKTOP_INPUT_TIMING", "1")
    class Target:
        def __init__(self, loop):
            self.loop = loop
        def pointer(self, *_args):
            if fault == "worker":
                time.sleep(.16)
            if fault == "loop":
                self.loop.call_soon_threadsafe(time.sleep, .16)
    async def scenario():
        reader = asyncio.StreamReader()
        session = vnc.Session(reader, None, "isolated")
        session.input = Target(asyncio.get_running_loop())
        session._screen_point = lambda x,y:(x,y)
        with session.capture, session.encoding, session.injecting:
            tasks = [asyncio.create_task(session._messages())]
            if fault != "queue":
                tasks.append(asyncio.create_task(session._inject()))
            try:
                packet=struct.pack(">BBHH",5,0,10,10)
                if fault == "wire":
                    reader.feed_data(packet[:1])
                    await asyncio.sleep(.16)
                    reader.feed_data(packet[1:])
                else:
                    reader.feed_data(packet)
                    if fault == "queue":
                        await asyncio.sleep(0)
                        time.sleep(.16)
                        tasks.append(asyncio.create_task(session._inject()))
                await asyncio.sleep(.25)
                row = session._input_timing.summary()["rows"][0]
                gaps={"wire":row["rx"]-row["header"],
                      "worker":row["worker_exit"]-row["worker_enter"],
                      "queue":row["dequeued"]-row["queued"],
                      "loop":row["loop_resume"]-row["worker_exit"]}
                assert gaps[fault]>=120_000_000,gaps
                assert all(v<100_000_000 for k,v in gaps.items() if k!=fault),gaps
                assert list(row)==["seq","rx","header","queued","dequeued","submit","worker_enter","worker_exit","loop_resume"]
                print(fault,{k:round(v/1e6,2) for k,v in gaps.items()})
            finally:
                for task in tasks: task.cancel()
                for task in tasks:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
    asyncio.run(scenario())

def test_off_passive_merge_and_bounds(monkeypatch):
    monkeypatch.delenv("ANX_DESKTOP_INPUT_TIMING", raising=False)
    s=vnc.Session(None,None,"test")
    assert not hasattr(s,"_input_timing")
    s._queue_input("pointer",0,1,1)
    assert list(s.inputs)==[("pointer",(0,1,1),True)]
    monkeypatch.setenv("ANX_DESKTOP_INPUT_TIMING","1")
    p=vnc.Session(None,None,"test",passive=True)
    assert not hasattr(p,"_input_timing")
    monkeypatch.setattr(vnc,"INPUT_QUEUE_MAX",2)
    s=vnc.Session(None,None,"test")
    s._queue_input("pointer",0,1,1)
    s._queue_input("pointer",0,2,2)
    s._queue_input("key",True,42)
    s._queue_input("pointer",0,3,3)
    s._queue_input("key",False,42)
    rows=s._input_timing.summary()["rows"]
    assert "merged" in rows[0] and "evicted" in rows[1] and "dropped" in rows[3]
    assert len(s._input_timing.pending)==2
    assert all(set(row)<={"seq","rx","queued","merged","evicted","dropped"} for row in rows)
    trace=InputTiming(limit=3)
    for _ in range(10): trace.begin()
    assert [row["seq"] for row in trace.summary()["rows"]]==[8,9,10]
