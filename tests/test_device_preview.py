"""Single-frame views: no live desktop, gateway, credentials, sidecar or real input."""
from __future__ import annotations

import asyncio
import contextlib
import struct
from types import SimpleNamespace

import pytest
from parts import desktop_socket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

from agent_nexus import agent, desktop_preview as preview, features, p2p, p2p_firewall, remote, terminal
from agent_nexus.desktop_process import Viewing
from agent_nexus.lock import Lock
from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

URL = "/api/remote/devices/pc-b/desktop/"
HEADERS = {"X-ANX": "1", "X-ANX-Gateway": "epoch"}
WIRE = preview._PREFIX + struct.pack(">HH", 64, 48)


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
        links = {"pc-b": SimpleNamespace(alive=True, ends=None, port=12345, route="fixture")}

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
        assert isinstance(viewer, preview.PreviewSocket) or self.passive
        assert self.fresh_ticket is self.redial is None and self.lane_mode == "off"
        if state.rotate == "timeout":
            await asyncio.sleep(10)
        await viewer.send_bytes(b"synthetic")
        rotate("frame")
        if state.rotate == "lock":
            state.lock.lock()
        if state.rotate in {"frame", "lock"}:
            with pytest.raises(ConnectionError):
                await viewer.send_bytes(b"stale")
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
    state.prepare = lambda headers=HEADERS: client.post(URL + "prepare?preview=1", headers=headers)
    state.open = lambda query="&gateway_id=epoch": client.websocket_connect(
        URL + "ws?preview=1" + query, headers={"host": host}, subprotocols=["binary"])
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
            assert "socket" in console.client.post(URL + "prepare", headers=HEADERS).json()
            with console.open() as ws:
                assert ws.receive_bytes() == b"synthetic"
                closed(ws, 1000)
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


def test_prepare_scoped_to_listing_and_does_not_take_warm_ticket(console):
    listing = console.client.get("/api/devices")
    assert listing.json()["gateway_id"] == "epoch" and listing.headers["cache-control"] == "no-store"
    assert console.prepare().json() == {"gateway_id": "epoch", "device_id": "pc-b"}
    assert "remote_ticket" not in console.calls
    # Normal viewer remains unmodified; its warm ticket isn't borrowed by either preview.
    with console.client:
        normal = console.client.post(URL + "prepare", headers={"X-ANX": "1"}).json()
    assert set(normal.pop("socket")) == {"port", "token"}
    assert normal == {"route": "fixture", "relayed": False, "tunnel": None}
    for _ in range(2):
        with console.open() as ws:
            assert ws.receive_bytes() == b"synthetic"
            closed(ws, 1000)
    assert console.sessions == ["fake-2", "fake-3"]
    console.rotate = "device_admin"
    assert console.client.get("/api/devices").json()["gateway_id"] is None


def test_preview_requires_binding_and_lock_on_both_routes(console):
    assert console.prepare({"X-ANX": "1"}).status_code == 409
    assert console.prepare({**HEADERS, "X-ANX-Gateway": "wrong"}).status_code == 409
    for query in ["", "&gateway_id=wrong"]:
        with console.open(query) as ws:
            closed(ws, 4404)
    console.lock.lock()
    assert console.prepare().status_code == 423
    with console.open() as ws:
        closed(ws, 4423)
    assert not console.calls and not console.sessions


def test_prepare_rechecks_binding_after_await(console):
    console.rotate = "p2p_config"
    assert console.prepare().status_code == 409
    assert not console.sessions


@pytest.mark.parametrize("stage", ["before", "remote_ticket", "device", "port"])
def test_wrong_ticket_or_gateway_change_never_starts_viewer(console, stage):
    assert console.prepare().status_code == 200
    console.rotate = stage
    if stage == "before":
        console.link.connection_id = console.link.gateway_id = "new"
    if stage == "device":
        console.target = "pc-c"
    with console.open() as ws:
        closed(ws, 4404)
    assert not console.sessions


@pytest.mark.parametrize("stage", ["frame", "lock"])
def test_stale_frame_not_returned(console, stage):
    console.rotate = stage
    with console.open() as ws:
        assert ws.receive_bytes() == b"synthetic"
        closed(ws, 1000)


def test_preview_server_deadline(console, monkeypatch):
    monkeypatch.setattr(preview, "MAX_SECONDS", 0.1)
    console.rotate = "timeout"
    with console.open() as ws:
        closed(ws, 4408)


def test_only_one_fragmented_jpeg_request_and_bounded_response():
    async def check():
        class Local:
            async def receive(self):
                return {"type": "websocket.receive", "bytes": self.chunk}

            async def send_bytes(self, data):
                pytest.fail("oversized response")

        local = Local()
        bridge = preview.PreviewSocket(local, lambda: True)
        for item in WIRE:
            local.chunk = bytes([item])
            assert (await bridge.receive())["bytes"] == local.chunk
        for data in [b"\x04", b"\x05", b"\x06", b"\x03", WIRE]:
            local.chunk = data
            with pytest.raises(ConnectionError):
                await bridge.receive()
            local.chunk = WIRE[:14] + data
            with pytest.raises(ConnectionError):
                await preview.PreviewSocket(local, lambda: True).receive()
        with pytest.raises(ConnectionError):
            await bridge.send_bytes(bytes(5 * 1024 * 1024 + 1))

    asyncio.run(check())


def test_bundled_host_returns_one_full_jpeg_without_clipboard_or_live_updates(monkeypatch):
    """Pin the wire fixture from the Edge test to the real host, using a 64x48 in-memory screen."""
    from PIL import Image

    from agent_nexus import vnc

    class Screen:
        width, height = 64, 48
        grabs = 0

        def grab(self):
            self.grabs += 1
            return Image.new("RGB", (64, 48), "blue")

        def close(self):
            pass

    screen = Screen()
    monkeypatch.setattr(vnc, "open_screen", lambda **kw: screen)
    monkeypatch.setattr(vnc, "make_input", lambda _: None)
    monkeypatch.setattr(vnc, "h264_available", lambda: (False, "fixture"))
    monkeypatch.setattr(vnc, "_timer_resolution", contextlib.nullcontext)
    monkeypatch.setattr(vnc.Session, "_clipboard", lambda _: pytest.fail("clipboard"))

    async def check():
        reader = asyncio.StreamReader()
        reader.feed_data(WIRE)
        sent = []

        class Reply:
            def write(self, data):
                sent.append(data)
                if data.endswith(b"\xff\xd9"):
                    reader.feed_eof()

            async def drain(self):
                pass

        session = vnc.Session(reader, Reply(), "synthetic")
        with pytest.raises(asyncio.IncompleteReadError):
            await asyncio.wait_for(session.run(), 5)
        assert screen.grabs == 1 and not session.continuous and not session.ext
        assert sent[-1].startswith(struct.pack(">BBHHHHHiB", 0, 0, 1, 0, 0, 64, 48, vnc.TIGHT, 0x90))
        assert sent[-1].endswith(b"\xff\xd9")

    asyncio.run(check())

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
