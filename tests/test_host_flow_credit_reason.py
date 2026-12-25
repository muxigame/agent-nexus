"""Actual Flow waits and ACK accounting; no desktop or network fixture identity."""
import asyncio
import time
import pytest
from agent_nexus import vnc
from agent_nexus.vnc_frame_wire_timing import FlowWaitReason

def seed_rate(flow, rate, rtt):
    # Exact four valid nonzero deliveries over >300ms, as Flow.rate requires.
    now=time.monotonic()
    for i in range(5):
        flow.acked.append((now-0.8+i*0.2, round(rate*0.2)))
    flow.rtts.append((now, rtt))

@pytest.mark.parametrize("mode,mask,prior", [
    ("byte", 2, [104208]), # real preceding r5 AU size; assumed low rate, not observed credit
    ("count",1,[1000]*vnc.MAX_INFLIGHT),
    ("both",3,[104208]*vnc.MAX_INFLIGHT),
])
def test_actual_credit_wait_and_acks_are_unchanged(mode,mask,prior):
    async def run(instrument):
        flow=vnc.Flow();flow.enabled=True
        seed_rate(flow, 1_000_000, .008804) # minimum window 96KiB; real r5 min RTT
        replies=[flow.fence(n)[-8:] for n in prior]
        reason=FlowWaitReason() if instrument else None
        # Actual valid cumulative ACK, no fake wait or sleep in production path.
        async def viewer():
            await asyncio.sleep(.109)
            flow.ack(b"invalid!")
            flow.ack(replies[-1])
        task=asyncio.create_task(viewer())
        start=time.perf_counter_ns()
        await flow.wait(reason)
        elapsed=(time.perf_counter_ns()-start)/1e6
        await task
        assert not flow.inflight and flow.bytes==0 and flow._wait_reason is None
        assert elapsed>=90 and elapsed<350
        return elapsed,reason,flow
    a,_,fa=asyncio.run(run(False))
    b,reason,fb=asyncio.run(run(True))
    c,_,fc=asyncio.run(run(False))
    r=reason.row
    assert r["flow_wait_first_reason"]==r["flow_wait_reason_mask"]==mask
    assert r["flow_wait_first_count"]==len(prior) and r["flow_wait_first_bytes"]==sum(prior)
    assert r["flow_wait_first_budget"]==vnc.MIN_WINDOW
    assert r["flow_wait_first_oldest_seq"]==1 and r["flow_wait_first_newest_seq"]==len(prior)
    assert r["flow_wait_iterations"]==1 and r["flow_wait_acks"]==1
    assert r["flow_wait_fences_released"]==len(prior) and r["flow_wait_bytes_released"]==sum(prior)
    assert r["flow_wait_last_ack_seq"]==len(prior)
    assert r["flow_wait_end_count"]==r["flow_wait_end_bytes"]==0
    assert r["flow_wait_timeouts"]==r["flow_wait_path_swaps"]==0
    assert r["flow_wait_ack_resume_max_ns"]<30_000_000
    assert bool(r["flow_wait_byte_pressure_ns"])==bool(mask&2)
    assert bool(r["flow_wait_count_pressure_ns"])==(not bool(mask&2))
    assert all(f.cadence.report(time.monotonic())["acks"]==1 for f in (fa,fb,fc))
    print(mode, "A/B/A ms", round(a,2),round(b,2),round(c,2),"credit budget",r["flow_wait_first_budget"],"released",r["flow_wait_bytes_released"])

def test_no_wait_below_budget_or_disabled_and_cancel():
    async def run():
        flow=vnc.Flow();flow.enabled=True
        seed_rate(flow,10_000_000,.008804)
        flow.fence(104208);flow.fence(290420) # real r5 adjacent AUs, below assumed750k budget
        reason=FlowWaitReason()
        await flow.wait(reason)
        assert reason.row["flow_wait_reason_mask"]==0 and reason.row["flow_wait_iterations"]==0
        assert reason.row["flow_wait_end_count"]==2 and reason.row["flow_wait_end_bytes"]==394628
        flow.enabled=False
        disabled=FlowWaitReason();await flow.wait(disabled)
        assert disabled.row["flow_wait_iterations"]==0 and flow._wait_reason is None
        flow.enabled=True
        flow.fence(1_000_000)
        cancelled=FlowWaitReason();task=asyncio.create_task(flow.wait(cancelled))
        await asyncio.sleep(.001);task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert flow._wait_reason is None and cancelled.row["flow_wait_elapsed_ns"]>0
    asyncio.run(run())

def test_partial_ack_rechecks_credit_and_path_swap():
    async def run():
        flow=vnc.Flow();flow.enabled=True
        seed_rate(flow,1_000_000,.008804)
        first=flow.fence(104208)[-8:]; flow.fence(290420); last=flow.fence(290420)[-8:]
        reason=FlowWaitReason()
        async def ack():
            await asyncio.sleep(.01);flow.ack(first)
            # Still blocked. Replayed outstanding credit must be acknowledged
            # but old route RTT should not tune the new path.
            await asyncio.sleep(.01);flow.new_path()
            await asyncio.sleep(.01);flow.ack(last)
        t=asyncio.create_task(ack());await flow.wait(reason);await t
        r=reason.row
        assert r["flow_wait_acks"]==2 and r["flow_wait_path_swaps"]==1
        assert r["flow_wait_bytes_released"]==104208+2*290420
        assert r["flow_wait_first_ack_seq"]==1 and r["flow_wait_last_ack_seq"]==3
        assert r["flow_wait_iterations"]>=2 and not flow.inflight
    asyncio.run(run())

def test_path_swap_can_legitimately_release_budget_without_ack():
    async def run():
        flow=vnc.Flow();flow.enabled=True
        seed_rate(flow,1_000_000,.008804)
        reply=flow.fence(290420)[-8:]
        reason=FlowWaitReason()
        async def swap():
            await asyncio.sleep(.01);flow.new_path()
        t=asyncio.create_task(swap());await flow.wait(reason);await t
        r=reason.row
        assert r["flow_wait_path_swaps"]==1 and r["flow_wait_acks"]==0
        assert r["flow_wait_end_bytes"]==290420 and flow.budget()==vnc.INITIAL_WINDOW
        flow.ack(reply)
        assert r["flow_wait_acks"]==0 and not flow.inflight
    asyncio.run(run())
