"""The lane's rollout, hardening and metrics (lane-metrics/1): what the viewer core measures (lane_metrics.py),
the browser's part of the frame age, the breaker, links_report on both ends, and the gateway's stages and
weekly verdict (lane_rollout.py). Older peers never send or see any of it."""
from __future__ import annotations

import asyncio
import json
import struct
import time
from types import SimpleNamespace

import pytest

from agent_nexus import lane, lane_metrics, lane_rollout, rfb_splice
from agent_nexus import lane_wire as lw
from agent_nexus.devices import Devices
from agent_nexus.federation import Peer
from agent_nexus.store import GatewayStore


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


# --------------------------------------------------------------------------- the receiver's freezes and loss

def _receiver():
    keys = lw.keys(b"\x05" * 32, lw.ticket_digest("t"))
    host = lw.LaneCipher(3, lw.HOST, *keys)
    rx = lane.LaneReceiver(lw.LaneCipher(3, lw.VIEWER, *keys), now=0.0)

    def push(frame, key, t, skip=()):
        for frag in lw.fragment(bytes([frame]) * 3000, frame, 0, key=key):
            if frag.idx in skip:
                host.next_pseq += 1
                continue
            packet = host.seal_msg(frag)
            rx.on_packet(host.next_pseq - 1, frag, len(packet), t)
    return rx, push


def test_a_frame_given_up_mid_stream_is_one_freeze_until_the_key_frame():
    rx, push = _receiver()
    push(0, True, 0.00)
    push(1, False, 0.02, skip={1})
    push(2, False, 0.04)
    rx._advance(0.5)
    assert rx.stats["freezes"] == 1 and rx.frozen_at == 0.5
    push(3, False, 0.52)
    rx._advance(0.9)  # more deltas dropped while frozen: still one freeze
    assert rx.stats["freezes"] == 1
    push(4, True, 0.75)
    assert rx.frozen_at is None and rx.stats["frozen_ms"] == 250
    assert 0 < rx.loss() < 0.1


def test_nothing_decodable_at_the_start_is_no_freeze():
    rx, push = _receiver()
    push(1, False, 0.0)
    rx._advance(1.0)
    assert rx.stats["missed"] >= 1 and rx.stats["freezes"] == 0 and rx.loss() == 0.0


# --------------------------------------------------------------------------- stalls and frame ages

def test_stalls_follow_a_busy_second_and_a_still_screen_is_none():
    meter = lane_metrics.StallMeter()
    t = 0.0
    for _ in range(30):  # 30 fps
        meter.picture(t)
        t += 1 / 30
    meter.picture(t + 0.5)  # a 0.5 s hole in moving video: a stall
    assert meter.stalls == 1 and meter.stalled_s == pytest.approx(0.5 + 0, abs=0.05)
    t += 0.5
    for _ in range(30):
        t += 1 / 30
        meter.picture(t)
    meter.picture(t + 10.0)  # the screen went still for 10 s: no stall
    assert meter.stalls == 1
    slow = lane_metrics.StallMeter()
    for i in range(10):
        slow.picture(i * 0.5)  # 2 fps (a mostly still screen): its gaps are no stalls
    assert slow.stalls == 0 and slow.video_s == pytest.approx(4.5)


def test_frame_age_aligns_the_hosts_clock_and_adds_the_browsers_part():
    age = lane_metrics.FrameAge()
    # the host's clock is 5 s off and wraps around u32 on the way: only differences count
    offset = (1 << 32) - 3000
    for i, extra in enumerate([0, 0, 40, 0, 10]):
        now = 100.0 + i / 60
        cap = (int(now * 1000) - offset - extra) & 0xFFFFFFFF
        part = age.arrived(i, cap, now, rtt=0.020)
        assert part == pytest.approx(extra + 10, abs=1.5)  # the extra delay plus half the round trip
    assert age.drawn(2, 16) and not age.drawn(2, 16), "each frame once"
    assert not age.drawn(99, 5) and not age.drawn(1, -1) and not age.drawn("1", 5)
    assert age.browser == 1
    assert age.p95() == pytest.approx(66, abs=2)  # frame 2: 40 + 10 core + 16 browser
    age.flush()
    assert not age.pending and len(age.ages) == 5


# --------------------------------------------------------------------------- the splice's pictures

def _ext(message):
    data = json.dumps(message).encode()
    return struct.pack(">B3xI", 251, len(data)) + data


def _server_init(w=64, h=48):
    return struct.pack(">HH", w, h) + bytes(16) + struct.pack(">I", 4) + b"host"


def test_the_splice_counts_inline_and_lane_pictures():
    seen = []
    splice = rfb_splice.Splice()
    splice.on_picture = lambda source, n: seen.append((source, n))
    splice.up(b"RFB 003.008\n\x01\x01" + struct.pack(">BxH", 2, 2) + struct.pack(">2i", 50, rfb_splice.ANX_EXT))
    h264 = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, 64, 48, 50) + struct.pack(">II", 3, 1) + b"abc"
    cursor_only = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 1, 0, 2, 2, -239) + bytes(2 * 2 * 4) + bytes(2)
    splice.down(b"RFB 003.008\n\x01\x01\0\0\0\0" + _server_init() + h264 + cursor_only + h264)
    assert seen == [("inline", 2)], "the pointer's shape alone is no picture"
    splice.down(_ext({"t": "lane-video", "on": True, "gen": 1, "frame": 1}))
    splice.frame(lw.Frame(1, 0, struct.pack(">HH", 64, 48) + b"K", lw.F_KEY, 1))
    splice.frame(lw.Frame(2, 0, struct.pack(">HH", 32, 24) + b"P", 0, 1))  # wrong size: not shown
    assert seen[-1] == ("lane", 1) and len(seen) == 2


# --------------------------------------------------------------------------- a session and the registry

class FakeLink:
    def __init__(self, state="ready", rtt=0.03):
        self.state = state
        self.rtt = rtt
        self.receiver = SimpleNamespace(stats={"freezes": 0, "frozen_ms": 0})

    def summary(self):
        return {"state": self.state, "why": "", "rtt_ms": self.rtt * 1000, "candidate": "srflx", "loss": 0.01,
                "on_relay": False}


class FakeLane:
    def __init__(self):
        self.history: list[str] = []
        self.link = None

    @property
    def usable(self):
        return self.link is not None and self.link.state == "ready"


def test_a_session_counts_freezes_fallbacks_and_reports_the_lane():
    clock = Clock()
    tel = lane_metrics.LaneTelemetry(clock=clock)
    session = tel.open("host-1", "on")
    fake = FakeLane()
    session.attach_lane(fake)
    fake.history.append("no-pair")  # the first try found no pair
    session.lane_changed()
    fake.link = FakeLink()
    session.lane_changed()
    snap = session.snapshot()
    assert snap["state"] == "lane" and snap["candidate"] == "srflx" and snap["fallbacks"] == {"no-pair": 1}
    fake.link.receiver.stats.update(freezes=2, frozen_ms=300)
    fake.history.append("silent")  # it fell silent while it carried the video
    fake.link = None
    session.lane_changed()
    snap = session.snapshot()
    assert snap["state"] == "fallback" and snap["freezes"] == 3 and snap["frozen_ms"] == 300
    assert snap["fallbacks"] == {"no-pair": 1, "silent": 1}
    fake.history += ["closed", "bye", "host", "replaced"]  # ends on purpose: no fallback
    session.lane_changed()
    assert session.snapshot()["fallbacks"] == {"no-pair": 1, "silent": 1}
    for i in range(20):
        clock.t += 0.05
        session.picture("lane")
    tel.close(session)
    report = tel.report()
    assert report["lanes"][0]["peer"] == "host-1" and report["lanes"][0]["ended"]
    totals = report["lane_totals"]
    assert totals["sessions"] == 1 and totals["lane_sessions"] == 1 and totals["lane_used"] == 1
    assert totals["freezes"] == 3 and totals["fallbacks"] == {"no-pair": 1, "silent": 1}
    assert totals["lane_s"] == pytest.approx(0.95, abs=0.06) and len(totals["boot"]) == 16
    clock.t += lane_metrics.RECENT_S + 1
    assert tel.report()["lanes"] == []  # ended long ago


def test_the_breaker_stops_asking_after_three_failed_sessions_and_a_good_one_resets_it():
    clock = Clock()
    tel = lane_metrics.LaneTelemetry(clock=clock)

    def session(outcome):
        s = tel.open("pc", "lan")
        fake = FakeLane()
        s.attach_lane(fake)
        if outcome == "good":
            fake.link = FakeLink()
            s.lane_changed()
        else:
            fake.history.append("no-pair")
        tel.close(s)

    session("bad")
    session("bad")
    assert not tel.suppressed("pc")
    session("good")  # resets the count
    session("bad")
    session("bad")
    assert not tel.suppressed("pc")
    session("bad")
    assert tel.suppressed("pc") and tel.report()["lanes"][0]["breaker"] is True
    clock.t += lane_metrics.BREAKER_S + 1
    assert not tel.suppressed("pc")
    # a session without any lane (mode off, the host has none) neither trips nor resets it
    s = tel.open("other", "off")
    tel.close(s)
    assert s.failed() is None and "other" not in tel.fails


# --------------------------------------------------------------------------- the gateway

def _devices(*specs):
    peers = {name: Peer(agent_id=name, socket=None, catalog={}, features=frozenset(features))
             for name, features in specs}
    hub = SimpleNamespace(peers=peers)
    devices = Devices(hub, GatewayStore(None))
    devices.console_list = lambda: [{"device_id": n} for n in peers]
    return devices, hub


def test_links_report_keeps_lanes_and_names_the_stage_only_to_lane_devices():
    devices, hub = _devices(("viewer", {"lane/1"}), ("old", set()), ("host", set()))
    report = {"links": [], "lanes": [
        {"peer": "host", "state": "lane", "mode": "on", "candidate": "srflx", "rtt_ms": 31.5, "loss": 0.02,
         "freezes": 1, "age_p95_ms": 88.0, "age_src": "browser", "fallbacks": {"no-pair": 2, 5: 1, "x" * 99: "y"},
         "stalls": {"lane": 1, "inline": 2, "junk": 9}, "relay": True, "evil": "<script>"},
        {"peer": "viewer", "state": "lane"},          # itself
        {"peer": "host", "state": "teleporting"},     # unknown state
        "junk"],
        "lane_totals": {"boot": "b1", "sessions": 2, "lane_s": 600, "inline_s": 120, "lane_stalls": 1,
                        "fallbacks": {"no-pair": 2}}}
    reply = devices.links_report(hub.peers["viewer"], report)
    assert reply["lane_rollout"] == {"mode": "off"}
    lanes = hub.peers["viewer"].lanes
    assert len(lanes) == 1 and lanes[0]["candidate"] == "srflx" and lanes[0]["relay"] is True
    assert lanes[0]["fallbacks"] == {"no-pair": 2} and lanes[0]["stalls"] == {"lane": 1.0, "inline": 2.0}
    assert "evil" not in lanes[0]
    topo = devices.topology()
    assert topo["lanes"][0]["viewer"] == "viewer" and topo["lanes"][0]["peer"] == "host"
    # an older device: nothing new in its reply, nothing kept
    assert devices.links_report(hub.peers["old"], {"links": []}) == {"links": 0}
    assert hub.peers["old"].lanes == []
    # the owner's stage, and an override for one device (step 1: the test devices first)
    devices.lane_rollout.set({"stage": "lan"})
    devices.lane_rollout.set({"device": "viewer", "device_stage": "on"})
    assert devices.links_report(hub.peers["viewer"], {"links": []})["lane_rollout"] == {"mode": "on"}
    devices.lane_rollout.set({"device": "viewer", "device_stage": None})
    assert devices.links_report(hub.peers["viewer"], {"links": []})["lane_rollout"] == {"mode": "lan"}
    with pytest.raises(ValueError):
        devices.lane_rollout.set({"stage": "maybe"})


def test_totals_add_up_across_reports_and_restarts_without_double_counting():
    store = GatewayStore(None)
    clock = Clock(1_700_000_000.0)
    rollout = lane_rollout.LaneRollout(store, clock=clock)
    clean = lane_rollout.clean_totals
    rollout.report("a", clean({"boot": "x", "sessions": 2, "lane_s": 100, "fallbacks": {"silent": 1}}))
    rollout.report("a", clean({"boot": "x", "sessions": 3, "lane_s": 160, "fallbacks": {"silent": 1, "no-pair": 1}}))
    rollout.report("a", clean({"boot": "x", "sessions": 3, "lane_s": 160, "fallbacks": {"silent": 1, "no-pair": 1}}))
    rollout.report("a", clean({"boot": "y", "sessions": 1, "lane_s": 30}))  # the device restarted
    day = rollout.metrics["days"][rollout._day()]
    assert day["sessions"] == 4 and day["lane_s"] == 190 and day["fallbacks"] == {"silent": 1, "no-pair": 1}
    assert clean({"sessions": 1}) is None and clean("junk") is None
    # persisted: a restarted gateway does not count the same totals again
    rollout.persist(force=True)
    again = lane_rollout.LaneRollout(store, clock=clock)
    again.report("a", clean({"boot": "y", "sessions": 1, "lane_s": 30}))
    assert again.metrics["days"][again._day()]["sessions"] == 4
    # 14 days kept
    for i in range(20):
        clock.t += 86400
        again.report("a", clean({"boot": "y", "sessions": 2 + i, "lane_s": 30}))
    assert len(again.metrics["days"]) == lane_rollout.BUCKET_DAYS


def _week(rollout, clock, per_day):
    totals = {"boot": "w"}
    for i in range(lane_rollout.WEEK_DAYS):
        for key, value in per_day.items():
            if key == "fallbacks":
                totals["fallbacks"] = {r: totals.get("fallbacks", {}).get(r, 0) + n for r, n in value.items()}
            else:
                totals[key] = totals.get(key, 0) + value
        rollout.report("v", lane_rollout.clean_totals(totals))
        clock.t += 86400
    clock.t -= 86400


def test_the_verdict_needs_a_week_of_lane_use_and_no_regression_against_inline():
    clock = Clock(1_700_000_000.0)
    rollout = lane_rollout.LaneRollout(GatewayStore(None), clock=clock)
    verdict = rollout.evaluate()
    assert verdict["stage"] == "off" and verdict["next"] == "lan" and not verdict["ready"] and verdict["why"]
    good = {"sessions": 10, "lane_sessions": 10, "lane_used": 9, "lane_s": 1800, "inline_s": 900,
            "lane_stalls": 2, "inline_stalls": 4, "freezes": 1, "fallbacks": {"no-pair": 1}}
    _week(rollout, clock, good)
    verdict = rollout.evaluate()
    assert verdict["ready"] and verdict["why"] == [] and verdict["week"]["lane_days"] == 7
    assert verdict["week"]["lane_stalls_per_min"] < verdict["week"]["inline_stalls_per_min"]
    rollout.store.set_setting(lane_rollout.SETTING, {"stage": "on"})
    assert rollout.evaluate()["next"] is None and not rollout.evaluate()["ready"]

    clock2 = Clock(1_800_000_000.0)
    worse = lane_rollout.LaneRollout(GatewayStore(None), clock=clock2)
    _week(worse, clock2, {**good, "lane_stalls": 40, "freezes": 30, "fallbacks": {"silent": 5}})
    why = " ".join(worse.evaluate()["why"])
    assert "stalls more often than the inline" in why and "freezes" in why and "fallbacks" in why


def test_the_gateway_admin_ops():
    from agent_nexus.federation import RoutingError
    from agent_nexus.gateway import Gateway
    devices, hub = _devices(("viewer", {"lane/1"}))
    fake = SimpleNamespace(devices=devices)
    viewer = hub.peers["viewer"]

    def call(op, **args):
        return asyncio.run(Gateway.hub_call(fake, viewer, {"op": "device_admin", "args": {"op": op, **args}}))

    assert call("lane_rollout")["stage"] == "off"
    assert call("set_lane_rollout", lane_rollout={"stage": "lan"})["stage"] == "lan"
    assert call("set_lane_rollout", lane_rollout={"device": "viewer", "device_stage": "on"})["devices"] == {"viewer": "on"}
    with pytest.raises(RoutingError, match="stage must be"):
        call("set_lane_rollout", lane_rollout={"stage": "everywhere"})
    viewer.locked = True  # a locked device may read the verdict, not move the stage
    assert call("lane_rollout")["stage"] == "lan"
    with pytest.raises(RoutingError, match="locked"):
        call("set_lane_rollout", lane_rollout={"stage": "on"})


# --------------------------------------------------------------------------- the device's side

def test_auto_is_a_valid_setting_and_lane_metrics_a_gateway_feature(tmp_path):
    from agent_nexus import registry
    from agent_nexus.features import GATEWAY_FEATURES, LANE_METRICS
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"remote": {"udp_lane": "auto"}}), encoding="utf-8")
    assert registry.load_manager_config(tmp_path).remote_udp_lane == "auto"
    assert LANE_METRICS in GATEWAY_FEATURES


def test_the_video_socket_passes_the_drawn_report_to_the_session():
    from agent_nexus import desktop_video as dv

    class Socket:
        def __init__(self):
            self.inbox: asyncio.Queue = asyncio.Queue()

        async def send_bytes(self, data):
            pass

        async def receive(self):
            return await self.inbox.get()

        async def close(self, code=1000, reason=""):
            pass

    class Session:
        def __init__(self):
            self.drawn = []

        def request_lane_key(self):
            pass

        def attach_video(self, sink):
            return True

        def detach_video(self, sink):
            pass

        def video_drawn(self, items):
            self.drawn.append(items)

    async def scenario():
        socket, session = Socket(), Session()
        serving = asyncio.create_task(dv.serve(socket, session))
        big = json.dumps({"t": "drawn", "f": [[i, 3] for i in range(120)]})
        assert len(big) < dv.TEXT_MAX
        socket.inbox.put_nowait({"type": "websocket.receive", "text": big})
        socket.inbox.put_nowait({"type": "websocket.receive", "text": "x" * (dv.TEXT_MAX + 1)})
        await asyncio.sleep(0.01)
        socket.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(serving, 2)
        assert len(session.drawn) == 1 and len(session.drawn[0]) == 120

    asyncio.run(scenario())


def test_a_desktop_session_over_the_lane_reports_its_metrics(monkeypatch):
    """End to end over a real loopback lane: the session's telemetry sees the lane in use (its candidate and
    round trip), lane pictures, and frame ages from the lane frames' capture times."""
    import contextlib

    from test_lane import Browser, FakePath, _browser, _desktop_env

    from agent_nexus import remote
    from agent_nexus import remote_hub as rh

    vnc = _desktop_env(monkeypatch)
    host_lane = {"digest": lw.ticket_digest("the ticket").hex(), "mode": "lan"}
    tel = lane_metrics.LaneTelemetry()

    async def scenario():
        async def serve(reader, writer):
            writer.write(rh.frame(rh.READY, {"service": "desktop"}))
            await writer.drain()
            session = vnc.Session(reader, writer, "host", lane=host_lane)
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                await session.run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        telemetry = tel.open("host", "lan")
        viewer = remote.DesktopSession(FakePath(server.sockets[0].getsockname()[1]), "the ticket", lane_mode="lan",
                                       telemetry=telemetry)
        browser = Browser()
        running = asyncio.create_task(viewer.run(browser))
        try:
            await asyncio.wait_for(_browser(browser, [], lambda: viewer.splice is not None
                                            and viewer.splice.injected >= 20), 8)
            snap = telemetry.snapshot()
            assert snap["state"] == "lane" and snap["candidate"] == "host" and "rtt_ms" in snap
            assert telemetry.meters["lane"].pictures >= 20
            assert snap["age_src"] == "core" and 0 <= snap["age_p95_ms"] < 1000
        finally:
            browser.leave()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(running, 5)
            server.close()
            for endpoint in [e for e in lane.LaneEndpoint._shared.values() if isinstance(e, lane.LaneEndpoint)]:
                endpoint.close()
        tel.close(telemetry)
        totals = tel.report()["lane_totals"]
        assert totals["sessions"] == 1 and totals["lane_used"] == 1

    asyncio.run(scenario())


def test_measuring_without_a_lane_counts_inline_pictures_and_offers_the_browser_nothing(monkeypatch):
    """remote.udp_lane auto at stage off: the splice runs to measure the inline video, but no lane is asked
    for and the browser's hello gets no lane_ws (a host offering the lane is left alone)."""
    import contextlib

    from test_lane import Browser, FakePath, _browser, _desktop_env

    from agent_nexus import remote
    from agent_nexus import remote_hub as rh

    vnc = _desktop_env(monkeypatch)
    host_lane = {"digest": lw.ticket_digest("the ticket").hex(), "mode": "lan"}
    tel = lane_metrics.LaneTelemetry()

    async def scenario():
        async def serve(reader, writer):
            writer.write(rh.frame(rh.READY, {"service": "desktop"}))
            await writer.drain()
            session = vnc.Session(reader, writer, "host", lane=host_lane)
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                await session.run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        telemetry = tel.open("host", "off")
        viewer = remote.DesktopSession(FakePath(server.sockets[0].getsockname()[1]), "the ticket", lane_mode="off",
                                       telemetry=telemetry, measure=True)
        browser = Browser()
        log: list = []
        running = asyncio.create_task(viewer.run(browser))
        try:
            await asyncio.wait_for(_browser(browser, log, lambda: telemetry.meters["inline"].pictures >= 10), 8)
            assert viewer.splice is not None and viewer.lane is None
            hello = [m for kind, m, *_ in log if kind == "ext" and m.get("t") == "hello"]
            assert hello and "lane_ws" not in hello[0]
            assert telemetry.snapshot()["state"] == "off"
        finally:
            browser.leave()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(running, 5)
            server.close()
        tel.close(telemetry)
        assert tel.report()["lane_totals"]["lane_sessions"] == 0

    asyncio.run(scenario())


def test_a_device_without_the_setting_sends_nothing_new():
    """The report is built only for a gateway with lane-metrics/1 and a device whose remote.udp_lane is not off
    (web.report_links_forever); an empty registry reports no lanes."""
    tel = lane_metrics.LaneTelemetry()
    report = tel.report()
    assert report["lanes"] == [] and report["lane_totals"]["sessions"] == 0
    assert time.monotonic() > 0


# --------------------------------------------------------------------------- the viewer core (web.py)

@pytest.fixture
def auto_app(tmp_path, monkeypatch):
    from test_remote_m19 import _free_port

    from agent_nexus import remote
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    (tmp_path / "agent-nexus.json").write_text(json.dumps({
        "manager": {"port": _free_port()}, "builtins": False, "scan": [], "cloud": {"enabled": False},
        "remote": {"udp_lane": "auto"}}), encoding="utf-8")
    monkeypatch.setattr(remote, "credentials", lambda root: ("https://gw.example", "me", "t" * 40))
    return build_app(Supervisor(tmp_path))


@pytest.mark.parametrize("gateway_has_it", [True, False])
def test_auto_follows_the_gateways_stage_and_reports_its_sessions(auto_app, gateway_has_it):
    """remote.udp_lane auto: the links_report carries lanes / lane_totals and the reply's stage becomes the lane
    mode (here "on": warming a desktop pre-allocates on a cloud relay); an older gateway gets neither, and the
    lane stays off."""
    from starlette.testclient import TestClient
    from test_relay_tier import FakeConnector

    from agent_nexus.federation import RoutingError
    app = auto_app.app
    calls = []
    with TestClient(auto_app, base_url=app.state.sup.cfg.base_url) as client:
        app.state.p2p["connector"] = FakeConnector({"cloud-2": 41001}, 0.05)
        app.state.p2p["mesh"] = None
        hub = app.state.hub
        client.portal.call(app.state.desktop.child.up)  # its lanes are only reported once a desktop was opened here

        async def call(method, params, timeout=None):
            calls.append((method, params))
            if method == "links_report":
                return {"links": 0, "lane_rollout": {"mode": "on"}} if gateway_has_it else {"links": 0}
            if method == "remote_ticket":
                return {"ticket": "t", "server_id": params["device_id"]}
            if method == "device_admin":
                return {"devices": [
                    {"device_id": "cloud-2", "relay": True, "online": True, "relay_tier": "cloud", "relay_udp": True},
                    {"device_id": "pc-b", "relay": False, "online": True}]}
            if method == "relay_udp_alloc":
                return {"ip": "198.51.100.99", "port": 45760, "key": "k", "ttl": 30, "relay_id": params["relay_id"]}
            raise RoutingError(method)

        hub.call = call
        features = ["hub_call/1", "p2p/1", "links/1", "relay-udp/1"] + (["lane-metrics/1"] if gateway_has_it else [])
        client.portal.call(hub.attach, lambda message: None, {"features": features})  # in the app's loop: on_attach
        deadline = time.monotonic() + 5
        while not any(m == "links_report" for m, _ in calls) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)
        answer = client.post("/api/remote/devices/pc-b/warm?service=desktop", headers={"X-ANX": "1"})
        assert answer.status_code == 200
        time.sleep(0.3)
    reports = [params for method, params in calls if method == "links_report"]
    assert reports
    allocs = [params for method, params in calls if method == "relay_udp_alloc"]
    if gateway_has_it:
        assert "lanes" in reports[0] and reports[0]["lane_totals"]["boot"]
        assert allocs == [{"relay_id": "cloud-2", "device_id": "pc-b"}]
    else:
        assert "lanes" not in reports[0] and "lane_totals" not in reports[0]
        assert allocs == []
