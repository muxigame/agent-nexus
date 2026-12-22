import asyncio
from threading import Event
from time import monotonic

import pytest
from agent_nexus.live_exec_queue import ExecObservationQueue

@pytest.mark.asyncio
async def test_slow_audit_backend_never_blocks_loop_and_queue_drops_overflow():
    started,release=Event(),Event()
    actions=[]
    class Sink:
        clock=staticmethod(monotonic)
        def is_eligible_request(self,*a): return True
        def grant_for_request(self,actor): return "grant"
        def begin_prepared(self,actor,peer,handle,tool,grant,value,*,observed_at):
            started.set()
            if not release.wait(3):
                raise TimeoutError
            # Worker sees the prepared safe summary, never raw args.
            assert "secret" not in value
            actions.append(("begin",value))
            return "marker"
        def sent(self,marker): actions.append(("sent",marker))
        def finish_prepared(self,marker,state,code,sid,*,observed_at): actions.append(("finish",state,code))
    bus=ExecObservationQueue(Sink(),capacity=2)
    try:
        first=bus.start("actor","peer","handle","exec_command",{"cmd":"git status secret"})
        for _ in range(40):
            if started.is_set():
                break
            await asyncio.sleep(.01)
        assert started.is_set() and not release.is_set()
        bus.sent(first)
        bus.finish(first,{"structuredContent":{"exit_code":0,"output":"secret output"}})
        assert bus.start("actor","peer","handle","exec_command",{"cmd":"git status"}) is None
        assert bus.dropped==1 and len(bus.pending)==2
        # Real loop ticks and independent work continue while DB wait is held.
        assert await asyncio.wait_for(asyncio.sleep(.02,result="real tool"),.12)=="real tool"
        await asyncio.wait_for(bus.drain_for_owner(),.20)
        assert actions==[]
    finally:
        release.set()
    await asyncio.wait_for(bus.task,1)
    assert [a[0] for a in actions]==["begin","sent","finish"]
    assert actions[-1]==("finish","device_exit",0) and bus.inflight=={}
