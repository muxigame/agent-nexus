"""Offline checks for coarse, content-free manager bridge diagnostics."""
import asyncio
import json
import logging

from agent_nexus.desktop_bridge_meter import BridgeMeter
from agent_nexus.session_helper import _pipe


def _reports(caplog):
    return [json.loads(r.args[0]) for r in caplog.records
            if r.msg == "remote desktop manager bridge: %s"]


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ANX_DESKTOP_BRIDGE_CADENCE", raising=False)
    # Also proves the default path never queries the running event loop.
    assert BridgeMeter.open(0) is None


def test_slow_ingress_alone_is_silent(monkeypatch, caplog):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_CADENCE", "1")
    caplog.set_level(logging.INFO)

    async def run():
        meter = BridgeMeter.open(0)
        meter.observe(0, 0, meter.now()-1, active=False)
        meter.close()

    asyncio.run(run())
    assert not _reports(caplog)


def test_helper_delivery_and_pending_backpressure(monkeypatch, caplog):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_CADENCE", "1")
    caplog.set_level(logging.INFO)
    secret = b"screen bytes must not be logged"

    class Reader:
        data = iter([secret, b""])

        async def read(self, limit):
            assert limit == 65536
            return next(self.data)

    async def run():
        meter = BridgeMeter.open(1)

        class Writer:
            def write(self, data):
                assert data == secret

            async def drain(self):
                # Drive the open-wait reporting deterministically, no actual delay.
                direction = 0
                phase, started = meter.open_waits[direction]
                assert phase == 1
                meter.open_waits[direction] = (phase, started - 1)
                meter._report()

            def close(self):
                pass

        await _pipe(Reader(), Writer(), meter, 0)
        meter.close()

    asyncio.run(run())
    body = _reports(caplog)[0]
    assert body["role"] == 1
    assert body["ingress_count"] == [1, 0]
    assert body["open_egress"][0][:2] == [0, 1]
    assert body["open_egress"][0][3] >= 1000
    assert secret.decode() not in caplog.text


def test_event_loop_delay_has_separate_bucket(monkeypatch, caplog):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_CADENCE", "1")
    caplog.set_level(logging.INFO)

    async def run():
        meter = BridgeMeter.open(0)
        meter.due = meter.now() - 1
        meter.close()

    asyncio.run(run())
    body = _reports(caplog)[0]
    assert body["role"] == 0
    assert body["loop_gap"][0][1] >= 1000
    assert body["open_egress"] == []


def test_viewer_bridge_times_both_directions(monkeypatch):
    import sys
    from types import ModuleType
    from agent_nexus import remote_hub
    from agent_nexus.remote import DesktopSession

    # The socket is a fake in this unit test; minimal installs lack Starlette.
    try:
        import starlette.websockets  # noqa: F401
    except ImportError:
        stub = ModuleType("starlette.websockets")
        stub.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})
        monkeypatch.setitem(sys.modules, "starlette.websockets", stub)

    async def run():
        writes = []
        observed = []
        got_input = asyncio.Event()

        class Meter:
            def mark(self, direction, phase):
                return (direction, phase)

            def observe(self, direction, phase, started, *, active=True):
                assert started == (direction, phase)
                observed.append((direction, phase, active))

            def close(self):
                observed.append("closed")

        def open_meter(role):
            assert role == 0
            return Meter()

        monkeypatch.setattr(BridgeMeter, "open", open_meter)

        class Writer:
            def write(self, data):
                writes.append(data)
                got_input.set()

            async def drain(self):
                pass

            def close(self):
                pass

        class Path:
            async def open(self, *args, **kwargs):
                self.reader = asyncio.StreamReader()
                self.reader.feed_data(remote_hub.frame(remote_hub.READY, {}) + b"picture")
                return self.reader, Writer()

        class Socket:
            delivered = []

            async def receive(self):
                if not got_input.is_set():
                    return {"bytes": b"input"}
                await asyncio.Future()

            async def send_bytes(self, data):
                self.delivered.append(data)
                await got_input.wait()
                path.reader.feed_eof()

            async def close(self):
                pass

        path, socket = Path(), Socket()
        await asyncio.wait_for(DesktopSession(path, "offline fixture").run(socket), 2)
        assert writes == [b"input"] and socket.delivered == [b"picture"]
        assert {(0, 0, True), (0, 1, True), (1, 0, True), (1, 1, True)} <= set(observed)
        assert observed[-1] == "closed"

    asyncio.run(run())

def test_rfb_ack_hold_can_amplify_a_periodic_path_stall(monkeypatch):
    """Independent synthetic forward and ACK pauses through the real legacy frame credit."""
    import heapq
    from types import SimpleNamespace
    from agent_nexus import vnc

    windows = [(0.50, 2.80), (5.10, 7.40), (9.70, 12.00)]
    frame_every = 1 / 60

    async def simulate(hold_forward, hold_ack):
        t = 0.0
        monkeypatch.setattr(vnc, "time", SimpleNamespace(monotonic=lambda: t))
        flow = vnc.Flow()
        flow.enabled = True
        sent = []
        displayed = []
        events = []
        pressure = []
        serial = 0
        # Use real Flow.wait/ack; advancing synthetic time drives its measured pressure.
        next_frame = 0.001
        pending = None

        def hold(time):
            return next((end for start, end in windows if start <= time < end), time)

        def schedule(at, kind, seq):
            nonlocal serial
            serial += 1
            heapq.heappush(events, (at, serial, kind, seq))

        while t < 13:
            transmission_due = next_frame if pending is None else float("inf")
            event_due = events[0][0] if events else float("inf")
            t = min(transmission_due, event_due)
            if t >= 13:
                break
            if t == event_due:
                _, _, kind, seq = heapq.heappop(events)
                if kind == "screen":
                    displayed.append(t)
                    arrival = t + 0.005
                    schedule(hold(arrival) if hold_ack else arrival, "ack", seq)
                else:
                    flow.ack(seq)
                    if pending is not None:
                        for _ in range(4):
                            await asyncio.sleep(0)
                        if pending.done():
                            await pending
                            pending = None
                            pressure.append(t)
                            next_frame = t
                continue
            pending = asyncio.create_task(flow.wait())
            for _ in range(4):
                await asyncio.sleep(0)
            if not pending.done():
                continue
            await pending
            pending = None
            arrived = t + 0.005
            schedule(hold(arrived) if hold_forward else arrived, "screen",
                     flow.fence(3000)[-8:])
            sent.append(t)
            next_frame = t + frame_every

        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        return sent, displayed, pressure

    healthy_sends, healthy_displays, healthy_pressure = asyncio.run(simulate(False, False))
    ack_sends, ack_displays, ack_pressure = asyncio.run(simulate(False, True))
    fwd_sends, fwd_displays, fwd_pressure = asyncio.run(simulate(True, False))

    def big_gaps(samples):
        return [b-a for a,b in zip(samples, samples[1:]) if b-a > 1]

    assert len(healthy_sends) >= 770 and not big_gaps(healthy_displays) and not healthy_pressure
    # A healthy forward path still visibly freezes if its returning credits pause.
    for sends, displays, pressure in ((ack_sends, ack_displays, ack_pressure),
                                      (fwd_sends, fwd_displays, fwd_pressure)):
        assert len(big_gaps(displays)) == 3 and min(big_gaps(displays)) > 2.1
        assert len(pressure) == 3 and len(sends) < len(healthy_sends)


def test_host_phase_numeric_only_and_same_fence(monkeypatch):
    from collections import deque
    from types import SimpleNamespace
    from agent_nexus.vnc import Session
    from agent_nexus.session_cadence_log import _host_phase

    host = Session.__new__(Session)
    host._source_phases = deque(maxlen=6)
    host._source_last_send = 0
    host._source_last_sample = 0
    host.flow = SimpleNamespace(seq=63)
    host._record_source_phase((10.100, 10.104, 10.106, 10.121), 10.125, 10.127)
    assert list(host._source_phases) == [[63, 10100, 10104, 10106, 10121, 10125, 10127]]
    assert _host_phase(list(host._source_phases))
    assert not _host_phase([[63, 10100, 10104, 10106, "bad", 10125, 10127]])
    assert not _host_phase([[63, 10100, 10104, 10106, 10127, 10125, 10127]])
    assert not _host_phase(list(host._source_phases) * 7)


def test_bounded_ingress_and_egress_distinguish_silence_from_backpressure(monkeypatch, caplog):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_CADENCE", "1")
    caplog.set_level(logging.INFO)

    async def run():
        meter = BridgeMeter.open(0)
        t = meter.started
        meter.now = lambda: t
        meter.observe(0, 0, t)
        t += 0.4
        meter.observe(0, 1, t-0.4)
        t += 0.6
        meter.observe(0, 0, t-0.6)
        meter.close()

    asyncio.run(run())
    body = _reports(caplog)[0]
    assert body["ingress_gap"] == [[0, 0, 1000, 400]]
    assert body["bridge_wait"] == [[0, 1, 0, 400]]
    assert body["ingress_wait"] == [[0, 0, 400, 600]]
    assert type(body["base_mono_ms"]) is int and body["base_mono_ms"] > 0
