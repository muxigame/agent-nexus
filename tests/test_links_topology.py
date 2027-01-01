"""links/1: devices report how they reach each other; the gateway merges both ends into one picture."""
import time
from types import SimpleNamespace

from agent_nexus.devices import Devices
from agent_nexus.federation import Peer


def directory(*ids):
    hub = SimpleNamespace(peers={i: Peer(agent_id=i, socket=None, catalog={}) for i in ids})
    devices = Devices(hub, store=None)
    devices.console_list = lambda: [{"device_id": i} for i in ids]
    return devices, hub


def test_report_is_cleaned():
    devices, hub = directory("a", "b")
    result = devices.links_report(hub.peers["a"], {"links": [
        {"peer": "b", "kind": "direct", "rtt_ms": 12.5, "pinned": True},
        {"peer": "a", "kind": "direct"},                       # itself
        {"peer": "b", "kind": "teleport"},                     # unknown kind
        {"peer": "b", "kind": "relay", "via": "b", "rtt_ms": -3},  # via the target itself, bad rtt
        "junk",
    ], "gateway_rtt_ms": 41.2})
    assert result == {"links": 2}
    peer = hub.peers["a"]
    assert peer.gateway_rtt_ms == 41.2
    assert peer.links[0] == {"peer": "b", "kind": "direct", "via": "", "rtt_ms": 12.5, "pinned": True}
    assert peer.links[1]["via"] == "" and peer.links[1]["rtt_ms"] is None


def test_both_ends_merge_into_one_edge():
    devices, hub = directory("a", "b", "r")
    devices.links_report(hub.peers["a"], {"links": [{"peer": "b", "kind": "direct", "rtt_ms": 10},
                                                    {"peer": "r", "kind": "direct", "rtt_ms": 30}]})
    devices.links_report(hub.peers["b"], {"links": [{"peer": "a", "kind": "direct", "rtt_ms": 20},
                                                    {"peer": "x", "kind": "direct"}]})  # x is offline
    edges = devices.topology()["edges"]
    assert [(e["a"], e["b"], e["kind"], e["rtt_ms"]) for e in edges] == [("a", "b", "direct", 15), ("a", "r", "direct", 30)]
    assert edges[0]["reported_by"] == ["a", "b"]


def test_relayed_link_keeps_its_relay_and_stale_reports_drop():
    devices, hub = directory("a", "b", "r")
    devices.links_report(hub.peers["a"], {"links": [{"peer": "b", "kind": "relay", "via": "r"}]})
    assert devices.topology()["edges"][0]["via"] == "r"
    hub.peers["a"].links_at = time.monotonic() - devices.LINKS_TTL_S - 1
    assert devices.topology()["edges"] == []


def test_gateway_finds_its_own_place(monkeypatch):
    import socket
    devices, _hub = directory("a")
    looked = []

    class Locator:
        def warm(self):
            pass

        def lookup(self, ip):
            looked.append(ip)
            return {"label": "美国 加利福尼亚", "lat": 34.05, "lon": -118.24} if ip == "198.51.100.7" else None

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a: [(0, 0, 0, "", ("198.51.100.7", 0))] if host == "gw.example" else [])
    devices.locator, devices.gateway_host = Locator(), "gw.example:443"
    assert devices.gateway_geo()["lat"] == 34.05
    assert devices.gateway_geo()["lon"] == -118.24 and looked == ["198.51.100.7"]  # cached
    assert devices.topology()["gateway"]["geo"]["label"] == "美国 加利福尼亚"
    devices.gateway_host, devices._gateway_geo = None, (float("-inf"), None)
    assert devices.gateway_geo() is None


def test_who_controls_whom():
    devices, hub = directory("a", "b", "r")
    devices.display_name = lambda ident: f"<{ident}>"
    devices.links_report(hub.peers["a"], {"links": [{"peer": "b", "kind": "relay", "via": "r", "rtt_ms": 40.4}]})
    result = devices.links_report(hub.peers["b"], {"links": [], "visits": [
        {"id": "one", "service": "desktop", "caller": "a", "age_s": 90},
        {"id": "two", "service": "system", "caller": "r", "age_s": 5},
        {"id": "three", "service": "files", "caller": "a", "age_s": 1},      # nobody controls anything
        {"id": "four", "service": "desktop", "caller": "a", "age_s": "x"}, "junk"]})
    assert result == {"links": 0}
    with devices.carrying("terminal", "a", ""):
        rows = devices.remote_sessions()
        assert [(r["service"], r["caller_device_label"], r["target_device_label"], r["way"]) for r in rows] == [
            ("terminal", "网关控制台", "<a>", {"kind": "gateway"}), ("system", "<r>", "<b>", {}),
            ("desktop", "<a>", "<b>", {"kind": "relay", "via": "<r>", "rtt_ms": 40})]
        assert 90_000 <= rows[2]["age_ms"] < 95_000
        # on the page of either end, not on anybody else's
        assert {r["service"] for r in devices.remote_sessions("a")} == {"terminal", "desktop"}
        assert [r["service"] for r in devices.remote_sessions("r")] == ["system"]
    assert not any(r["service"] == "terminal" for r in devices.remote_sessions())
    devices.links_report(hub.peers["b"], {"links": []})  # they left
    assert devices.remote_sessions() == []
    devices.links_report(hub.peers["b"], {"links": [], "visits": [{"id": "x", "service": "terminal", "caller": "a", "age_s": 0}]})
    hub.peers["b"].links_at -= devices.LINKS_TTL_S + 1
    assert devices.remote_sessions() == []


async def test_showing_one_of_them_out():
    devices, hub = directory("a", "b")
    devices.display_name = str
    devices.links_report(hub.peers["b"], {"links": [], "visits": [{"id": "one", "service": "desktop", "caller": "a", "age_s": 9}]})
    asked = []

    async def call(method, params, timeout=None):
        asked.append((method, params))
        return {"ended": True}
    hub.peers["b"].call = call
    assert await devices.end_session("one") and asked == [("visit_end", {"id": "one"})]
    assert not await devices.end_session("two")
    with devices.carrying("terminal", "a", "") as over:
        (row, _) = devices.remote_sessions()
        assert not over.is_set() and await devices.end_session(row["id"]) and over.is_set()
    assert len(asked) == 1


def test_a_device_reports_who_came_and_left_at_once(tmp_path, monkeypatch):
    import json

    from starlette.testclient import TestClient
    from test_remote_m19 import _free_port

    from agent_nexus import p2p, p2p_firewall, remote, terminal
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    (tmp_path / "agent-nexus.json").write_text(json.dumps({
        "manager": {"port": _free_port()}, "builtins": False, "scan": [], "cloud": {"enabled": False}}), encoding="utf-8")
    monkeypatch.setattr(remote, "credentials", lambda root: ("https://gw.example", "me", "t" * 40))
    monkeypatch.setattr(terminal, "available", lambda: True)
    monkeypatch.setattr(p2p_firewall, "launch_path", lambda *_: "fake")
    monkeypatch.setattr(p2p, "AgentSidecar", lambda *_, **__: None)
    monkeypatch.setattr(p2p, "Connector", lambda *_, **__: SimpleNamespace(close=lambda: None, links={}))
    reports, admin = [], []

    def until(count):
        deadline = time.monotonic() + 5
        while len(reports) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        return [(visit["service"], visit["caller"]) for visit in reports[count - 1]["visits"]]
    app = build_app(Supervisor(tmp_path))
    with TestClient(app, base_url=app.app.state.sup.cfg.base_url, client=("127.0.0.1", 50000)) as client:
        state = app.app.state

        async def call(method, params, timeout=None):
            if method == "links_report":
                reports.append(params)
            if method == "device_admin":
                admin.append(params)
            return {"links": 0} if method == "links_report" else {}
        state.hub.call = call
        client.portal.call(state.hub.attach, lambda message: None, {"features": ["hub_call/1", "links/1"]})
        assert until(1) == []
        session = state.p2p["hub"]._counted("terminal", "pc-a")
        client.portal.call(session.__enter__)
        assert until(2) == [("terminal", "pc-a")]
        # a desktop's viewers are counted by its own process
        client.portal.call(lambda: state.desktop._busy(1, {"desktop": 1}, [
            {"id": "d", "service": "desktop", "caller": "pc-b", "name": "PC B", "since": time.time() - 60}]))
        assert until(3) == [("terminal", "pc-a"), ("desktop", "pc-b")] and reports[2]["visits"][1]["age_s"] >= 60
        # the page of this device alone shows them too, and ends one; the gateway's own ones go through it
        rows = client.get("/api/active-exec-self", headers={"X-ANX": "1"}).json()["remote"]
        assert [(row["id"], row["caller_device_label"]) for row in rows][1:] == [("d", "PC B")]
        ended = []
        monkeypatch.setattr(state.p2p["hub"], "end", lambda ident: ended.append(ident) or ident == rows[0]["id"])
        assert client.post(f"/api/remote-sessions/{rows[0]['id']}/end", headers={"X-ANX": "1"}).json() == {"ended": True}
        client.post("/api/remote-sessions/far/end", headers={"X-ANX": "1"})
        assert ended == [rows[0]["id"], "far"] and admin == [{"op": "end_session", "id": "far"}]
        client.portal.call(session.__exit__, None, None, None)
        client.portal.call(lambda: state.desktop._busy(0, {}, []))
        assert until(4) == [] or until(5) == []
