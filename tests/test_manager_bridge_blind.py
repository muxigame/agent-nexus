"""Blind cause-boundary replay through both product Manager pumps and RFB fence cadence.

The classifier cannot read injection cases, scenario IDs or absolute clocks. This is a
sole-flow synthetic result, not a field diagnosis; all endpoints and displayed bytes
are local fixtures.
"""
import asyncio
import json
import logging
import sys
from pathlib import Path
from types import ModuleType

from agent_nexus import remote_hub, vnc
from agent_nexus.desktop_bridge_meter import BridgeMeter
from agent_nexus.remote import DesktopSession
from agent_nexus.session_helper import _pipe
from agent_nexus.vnc_cadence import FenceCadence


def classify(evidence):
    """Conservative boundaries. Use local durations only; absent is never zero."""
    if not evidence.get("sole_flow_confirmed") or not evidence.get("same_epoch"):
        return "unknown"
    by_role = {row["role"]: row for row in evidence["bridges"]}
    if len(evidence["bridges"]) != 2 or set(by_role) != {0, 1}:
        return "unknown"
    viewer, host = by_role[0], by_role[1]
    slo = 250
    if any(sum(row["ingress_count"]) < 4 or len(row.get("window", [])) != 2
           or row["window"][1] <= row["window"][0] for row in by_role.values()):
        return "unknown"
    view_forward = any(d == 0 and end - start >= slo for d,start,end,_ in viewer["ingress_gap"])
    host_reverse = any(d == 1 and end - start >= slo for d,start,end,_ in host["ingress_gap"])
    host_egress = any(d == 0 and dt >= slo for d,_,_,dt in host["bridge_wait"] + host["open_egress"])
    viewer_egress = any(dt >= slo for _,_,_,dt in viewer["bridge_wait"] + viewer["open_egress"])
    host_loop = any(dt >= slo for _,dt in host["loop_gap"])
    viewer_loop = any(dt >= slo for _,dt in viewer["loop_gap"])
    fence = evidence["fence"]
    if not evidence["has_picture_progress"] or not fence.get("acks"):
        return "unknown"
    pair = fence.get("viewer_outer_pair")
    if not pair:
        if fence["max_rtt_ms"] < slo and not (view_forward or host_reverse or host_egress
                                             or viewer_egress or host_loop or viewer_loop):
            return "baseline"
        return "unknown"
    if viewer_egress or viewer_loop:
        return "unknown"
    _, _, _, _, forward, reverse = pair
    if forward >= slo and abs(reverse) < slo // 2 and view_forward:
        return "work_manager_egress" if host_egress or host_loop else "middle_forward"
    if reverse >= slo and abs(forward) < slo // 2 and host_reverse and not (host_egress or host_loop):
        return "return_confirmation"
    return "unknown"


def _fixture_websocket_only(monkeypatch):
    # This is not WebView rendering; the real bridge is given a fake ASGI socket.
    try:
        import starlette.websockets  # noqa: F401
    except ImportError:
        stub = ModuleType("starlette.websockets")
        stub.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})
        monkeypatch.setitem(sys.modules, "starlette.websockets", stub)


async def _replay(kind, clock_offset, *, old_new_epoch=False):
    loop = asyncio.get_running_loop()
    helper_out = asyncio.StreamReader()
    viewer_in = asyncio.StreamReader()
    manager_in = asyncio.StreamReader()
    acks = asyncio.Queue()
    wire_tasks = set()
    last = {}
    seen = []
    cadence = FenceCadence()
    cadence_epoch = 8
    origin = loop.time()
    host_clock = lambda: loop.time() - origin + 100.0
    viewer_clock = lambda: loop.time() - origin + clock_offset

    def later(delay, target, data):
        handle = None

        def deliver():
            wire_tasks.discard(handle)
            target.feed_data(data)

        handle = loop.call_later(delay, deliver)
        wire_tasks.add(handle)

    class Out:
        def __init__(self, target, lane):
            self.target = target
            self.lane = lane
            self.written = 0
            self.data = b""

        def write(self, data):
            self.written += 1
            self.data = data
            if self.lane == "helper":
                acks.put_nowait(data)

        async def drain(self):
            if self.lane == "helper":
                return
            target, data = self.target, self.data
            if self.lane == "forward" and self.written == 2 and kind == "host_before_transport":
                # Delay *before* delivering into the synthetic link: no link impairment.
                await asyncio.sleep(0.44)
            middle = self.lane == "forward" and self.written == 2 and kind == "forward_wire"
            backward = self.lane == "backward" and self.written == 2 and kind == "fence_return"
            later(0.010 + (0.44 if middle or backward else 0), target, data)

        def close(self):
            pass

    class Path:
        async def open(self, *_args, **_kwargs):
            viewer_in.feed_data(remote_hub.frame(remote_hub.READY, {}))
            return viewer_in, Out(manager_in, "backward")

    class Frontend:
        input = asyncio.Queue()

        async def receive(self):
            return {"bytes": await self.input.get()}

        async def send_bytes(self, body):
            # A known fixture byte chunk holds exactly one RFB Fence; production chunks need not.
            seq = int(body[-8:], 16)
            v = round(viewer_clock() * 1000)
            await asyncio.sleep(0)  # enqueue a reply immediately; no injected WebView pause
            e = round(viewer_clock() * 1000)
            last[seq] = [seq, v, e]
            seen.append(seq)
            self.input.put_nowait(body[-8:])

        async def close(self):
            pass

    host_meter = BridgeMeter.open(1)
    tasks = [asyncio.create_task(_pipe(helper_out, Out(viewer_in, "forward"), host_meter, 0)),
             asyncio.create_task(_pipe(manager_in, Out(None, "helper"), host_meter, 1)),
             asyncio.create_task(DesktopSession(Path(), "local fixture").run(Frontend()))]
    try:
        # Produce 5 continuous known RFB updates with an actual Flow-generated Fence.
        flow = vnc.Flow()
        flow.enabled = True
        message = vnc._framebuffer_update_body([b"\0" * 24])
        for seq in range(1, 6):
            h = host_clock()
            helper_out.feed_data(message + flow.fence(len(message)))
            ack = await asyncio.wait_for(acks.get(), 1.5)
            assert int(ack, 16) == seq == flow.seq
            ended = host_clock()
            flow.ack(ack)
            cadence.confirmed(ended, ended-h, seq)
            cadence.clock_edges([cadence_epoch + int(old_new_epoch and seq > 1), [last[seq]]])
            await asyncio.sleep(0.04)
        return cadence.report(host_clock()), len(seen) == 5
    finally:
        helper_out.feed_eof()
        manager_in.feed_eof()
        viewer_in.feed_eof()
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2)
            assert not any(isinstance(v, BaseException) for v in results), results
        finally:
            host_meter.close()
            for handle in wire_tasks:
                handle.cancel()
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def test_frozen_blind_subclassification(monkeypatch, caplog):
    _fixture_websocket_only(monkeypatch)
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_CADENCE", "1")
    caplog.set_level(logging.INFO)
    # Injection knowledge stays in this producer, on the opposite side of classify().
    variants = [
        ("r72", "clear", 50.0, False, False),
        ("m10", "host_before_transport", 50.0, False, False),
        ("u46", "forward_wire", 50.0, False, False),
        ("q83", "fence_return", 50.0, False, False),
        ("f39", "forward_wire", 50.0, True, False),
        ("a65", "forward_wire", 40000.0, False, False),
        ("s14", "forward_wire", 50.0, False, True),
    ]
    evidence = {}
    for sample_id, injection, lead, missing, epoch_broken in variants:
        caplog.clear()
        fence, progress = asyncio.run(_replay(injection, lead, old_new_epoch=epoch_broken))
        reports = [json.loads(r.args[0]) for r in caplog.records
                   if r.msg == "remote desktop manager bridge: %s"]
        if missing:
            reports = [r for r in reports if r["role"] != 0]
        if lead > 1000:
            for r in reports:
                if r["role"] == 0:
                    r["base_mono_ms"] += 39_950_000
                    r["base_wall_ms"] -= 875_000
        evidence[sample_id] = {"bridges": reports, "fence": fence, "has_picture_progress": progress,
                               "sole_flow_confirmed": True, "same_epoch": not epoch_broken}
    # No labels are supplied to classify(). Read frozen expectation only after all decisions.
    actual = {k: classify(v) for k, v in evidence.items()}
    expected = json.loads((Path(__file__).with_name("manager-bridge-blind-expectations.json")).read_text())
    for k, result in actual.items():
        print(json.dumps({"sample": k, "answer": result, "expected": expected[k],
                          "outer": evidence[k]["fence"].get("viewer_outer_pair"),
                          "bridges": [{t: r[t] for t in ("role", "ingress_count", "ingress_gap", "bridge_wait", "loop_gap")}
                                      for r in evidence[k]["bridges"]]}, separators=(",", ":")))
    assert actual == expected
