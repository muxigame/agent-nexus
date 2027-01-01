"""A console page belongs to the gateway it was opened on: device list, desktop, terminal. All made up."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
from parts import desktop_socket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

from agent_nexus import agent, features, p2p, p2p_firewall, remote, terminal
from agent_nexus.desktop_process import Viewing
from agent_nexus.lock import Lock
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

URL = "/api/remote/devices/pc-b/desktop/"
HEADERS = {"X-ANX": "1", "X-ANX-Gateway": "epoch"}


@pytest.fixture
def console(monkeypatch, tmp_path):
    link = agent.HubLink()
    link.features = frozenset((features.HUB_CALL, features.REMOTE, features.P2P))
    link._send = object()
    link.connection_id, link.gateway_id = "connection", "epoch"
    state = SimpleNamespace(link=link, rotate="", target="pc-b", calls=[], sessions=[], lock=Lock(tmp_path), passive=False)

    def rotate(stage):  # another gateway now (a reconnect to the same one: test_a_reconnect_...)
        if stage == state.rotate:
            link.connection_id = link.gateway_id = "new"

    async def call(op, args, **kw):
        state.calls.append(op)
        rotate(op)
        if op == "device_admin":
            from agent_nexus import __version__
            capability = {"version":__version__, "passive_desktop_version":__version__, "passive_generation":"x"*32}
            return {"devices": [{"device_id": "pc-b", "online": True, "desktop": True,
                                  **(capability if state.passive else {})}], "gateway_id": "ignored"}
        if op == "p2p_config":
            return {}
        if op == "remote_ticket" and args["service"] == features.PASSIVE_SERVICE:
            from agent_nexus import __version__
            assert args == {"device_id":"pc-b", "service":features.PASSIVE_SERVICE, "target_version":__version__,
                            "target_generation":"x"*32}
            return {"server_id":state.target, "ticket":"fixture", "features":["resume/1"],
                    "passive_desktop_version":__version__, "passive_generation":"x"*32}
        assert op == "remote_ticket" and args == {"device_id": "pc-b", "service": "desktop"}
        return {"server_id": state.target, "ticket": f"fake-{state.calls.count(op)}", "features": []}

    class Connector:
        links = {"pc-b": SimpleNamespace(alive=True, ends=None, port=12345, route="fixture", tcp=False)}

        async def port_for(self, config, device_id, headers):
            assert device_id == "pc-b"
            rotate("port")
            return 12345, "fixture"

        def hold(self, device_id):
            assert device_id == "pc-b"
            return contextlib.nullcontext()

        def udp_bridge_for(self, device_id):
            return None

        def close(self):
            pass

    async def run(self, viewer):
        state.sessions.append(self.ticket)
        if self.passive:
            assert self.fresh_ticket is self.redial is None and self.lane_mode == "off"
        await viewer.send_bytes(b"synthetic")
        await viewer.close()

    link.call = call
    monkeypatch.setattr(agent, "HubLink", lambda: link)
    monkeypatch.setattr(terminal, "available", lambda: False)
    monkeypatch.setattr(p2p_firewall, "launch_path", lambda *_: "synthetic")
    monkeypatch.setattr(p2p, "binary", lambda *_: None)
    monkeypatch.setattr(p2p, "Connector", lambda *_, **kw: Connector())
    monkeypatch.setattr(remote, "credentials", lambda *_: ("https://invalid", "pc-a", "fake"))
    monkeypatch.setattr(remote.DesktopSession, "run", run)
    sup = Supervisor(tmp_path)
    host = f"127.0.0.1:{sup.cfg.port}"
    client = TestClient(build_app(sup), base_url=f"http://{host}")  # don't start the console lifespan
    state.client = client
    desktop = client.app.app.state.desktop
    state.open_passive = lambda **kw: desktop_socket(  # (within ``with client``: its process is on that loop)
        client.app.app, client.portal.call(desktop.offer, Viewing("pc-b", passive=True, **kw)))
    state.prepare = lambda headers=HEADERS: client.post(URL + "prepare", headers=headers)
    yield state
    client.close()


def closed(ws, code):
    if hasattr(ws, "recv"):  # the remote desktop process's own socket (parts.desktop_socket)
        with pytest.raises(ConnectionClosed) as peer:
            ws.recv()
        assert peer.value.rcvd.code == code
        return
    with pytest.raises(WebSocketDisconnect) as peer:
        ws.receive_bytes()
    assert peer.value.code == code


def test_detached_viewers_refuse_previous_gateway_before_connect(console):
    stale = {"X-ANX": "1", "X-ANX-Gateway": "old-epoch"}
    assert console.client.post(URL + "prepare", headers=stale).status_code == 409
    host = {"host": console.client.base_url.netloc.decode()}
    with console.client.websocket_connect(URL + "ws?gateway_id=old-epoch", headers=host, subprotocols=["binary"]) as ws:
        closed(ws, 4404)
    with console.client.websocket_connect("/api/remote/devices/pc-b/terminal/ws?gateway_id=old-epoch", headers=host) as ws:
        assert [ws.receive_json()["type"] for _ in range(3)] == ["session", "live", "error"]
        closed(ws, 4409)
    assert not console.sessions and not console.calls


def test_a_reconnect_to_the_same_gateway_keeps_its_pages(console):
    """The report behind this: every drop of the link made each open window say 网关连接已变化 until it was reopened."""
    host = {"host": console.client.base_url.netloc.decode()}
    with console.client:
        for connection in ("second", "third"):
            console.link.connection_id = connection
            assert console.client.get("/api/devices").json()["gateway_id"] == "epoch"
            with desktop_socket(console.client.app.app, console.prepare().json()["socket"]) as ws:
                assert ws.recv() == b"synthetic"
    # Away: the page hears why at once and asks again; one that waits in the core goes on when the link is back.
    send, console.link._send = console.link._send, None
    console.client.app.app.state.sup.cloud_status.update(state="disconnected", error="ConnectionClosedError", updating=True)
    away = console.client.post(URL + "prepare", headers=HEADERS)
    assert away.status_code == 503 and away.json()["code"] == "hub_reconnecting" and "正在更新" in away.json()["error"]
    console.client.app.app.state.sup.cloud_status.pop("updating")
    assert "正在重连" in console.client.post(URL + "prepare", headers=HEADERS).json()["error"]
    assert console.client.post(URL + "prepare", headers={**HEADERS, "X-ANX-Gateway": "other"}).status_code == 409
    with console.client.websocket_connect("/api/remote/devices/pc-b/terminal/ws?gateway_id=epoch", headers=host) as ws:
        assert [ws.receive_json()["type"] for _ in range(2)] == ["session", "live"]
        assert "正在重连网关" in ws.receive_bytes().decode()
        calls = len(console.calls)
        console.link._send = send
        console.link._attached.set()
        while ws.receive().get("text") is None:  # past the wait (the fixture has no terminal to give)
            pass
        assert len(console.calls) > calls


def test_the_device_list_outlives_a_drop_of_the_link(console):
    status = console.client.app.app.state.sup.cloud_status
    listing = console.client.get("/api/devices").json()
    assert [d["device_id"] for d in listing["devices"]] == ["pc-b"] and "link" not in listing
    send, console.link._send = console.link._send, None
    for state, link in (({"updating": True}, "updating"), ({"updating": False}, "reconnecting")):
        status.update(state="disconnected", error="InvalidStatus", **state)
        kept = console.client.get("/api/devices").json()
        assert kept["devices"] == listing["devices"] and kept["gateway_id"] == "epoch" and kept["link"] == link
        cloud = console.client.get("/api/cloud").json()
        assert cloud["link"] == link
    console.lock.lock()
    assert console.client.get("/api/devices").json()["lock"]["locked"] is True
    console.lock.unlock("")
    # Nothing to wait for: left, revoked, or another gateway since.
    for change in ({"state": "revoked"}, {"state": "disabled"}):
        status.update(change)
        alone = console.client.get("/api/devices").json()
        assert [d["self"] for d in alone["devices"]] == [True] and alone["gateway_id"] is None and "link" not in alone
    status.update(state="disconnected")
    console.link.gateway_id = "other"
    alone = console.client.get("/api/devices").json()
    assert alone["gateway_id"] is None and alone["link"] == "reconnecting" and len(alone["devices"]) == 1
    # Back: the gateway's own word again.
    status.update(state="connected")
    console.link._send, console.link.gateway_id = send, "epoch"
    assert console.client.get("/api/devices").json() == listing


def test_prepare_belongs_to_the_listing_and_keeps_its_ticket_for_the_socket(console):
    listing = console.client.get("/api/devices")
    assert listing.json()["gateway_id"] == "epoch" and listing.headers["cache-control"] == "no-store"
    with console.client:
        prepared = console.prepare().json()
        assert set(socket := prepared.pop("socket")) == {"port", "token"}
        assert prepared == {"route": "fixture", "relayed": False, "tunnel": None}
        with desktop_socket(console.client.app.app, socket) as ws:
            assert ws.recv() == b"synthetic"
    assert console.sessions == ["fake-1"] and console.calls.count("remote_ticket") == 1
    assert console.prepare({**HEADERS, "X-ANX-Gateway": "wrong"}).status_code == 409
    console.lock.lock()
    assert console.prepare().status_code == 423
    console.lock.unlock("")
    console.rotate = "device_admin"
    assert console.client.get("/api/devices").json()["gateway_id"] is None


def test_prepare_rechecks_the_gateway_after_it_waited(console):
    console.rotate = "p2p_config"
    assert console.prepare().status_code == 409
    assert not console.sessions


def test_passive_manager_endpoint_never_falls_back_to_interactive(console):
    with console.client:
        assert console.client.post(URL+"passive/prepare", headers=HEADERS).status_code == 409
        with console.open_passive() as ws:
            closed(ws,4404)
        assert "remote_ticket" not in console.calls and console.sessions == []
        console.passive = True
        prepared = console.client.post(URL+"passive/prepare", headers=HEADERS).json()
        assert prepared["passive_desktop"] is True and set(prepared["socket"]) == {"port", "token"}
        assert "remote_ticket" not in console.calls
        with desktop_socket(console.client.app.app, prepared["socket"]) as ws:
            assert ws.recv() == b"synthetic"
        assert console.sessions == ["fixture"]
        with desktop_socket(console.client.app.app, prepared["socket"]) as ws:  # a token opens one socket
            closed(ws,4404)
        console.rotate = "remote_ticket"
        with console.open_passive() as ws:
            closed(ws,4404)
        assert console.sessions == ["fixture"]


def test_passive_independent_peer_rejected_before_any_normal_route(console):
    root = "/api/remote/devices/peer.fixture/desktop/passive/"
    assert console.client.post(root + "prepare", headers=HEADERS).status_code == 409
    assert not console.calls and not console.sessions


def test_passive_detached_stale_gateway_binding_never_reaches_remote(console):
    console.passive = True
    assert console.client.post(URL+"passive/prepare", headers={**HEADERS, "X-ANX-Gateway": "stale"}).status_code == 409
    with console.client:
        with console.open_passive(binding="stale") as viewer:
            closed(viewer, 4404)
    assert "remote_ticket" not in console.calls and not console.sessions
