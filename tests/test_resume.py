"""Resumable session streams (resume/1, agent_nexus/resume.py): a session moves to another transport with
every byte delivered once, a move is refused without the session's keys and a fresh ticket, a replay
buffer that overflowed keeps the session where it is, and a remote desktop moves from a relay to the
direct tunnel -- or re-dials after its relay died -- without the browser's socket closing."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from parts import desktop_socket
from starlette.testclient import TestClient

from agent_nexus import e2e, resume
from agent_nexus.remote import DesktopSession
from agent_nexus.remote_hub import READY, Path, RemoteHub, frame, read_frame


@pytest.fixture
def nonces(monkeypatch):
    """Every (key, nonce) e2e seals with; a repeat fails the test at once."""
    seen: set[tuple[bytes, bytes]] = set()
    real = e2e.ChaCha20Poly1305

    class Recording:
        def __init__(self, key):
            self._aead = real(key)
            self._key = bytes(key)

        def encrypt(self, nonce, data, aad):
            pair = (self._key, bytes(nonce))
            assert pair not in seen, "a nonce was used twice under one key"
            seen.add(pair)
            return self._aead.encrypt(nonce, data, aad)

        def decrypt(self, nonce, data, aad):
            return self._aead.decrypt(nonce, data, aad)

    monkeypatch.setattr(e2e, "ChaCha20Poly1305", Recording)
    return seen


async def _pipe_pair():
    """Two connected (reader, writer) pairs over loopback TCP: (caller side, target side)."""
    accepted: asyncio.Future = asyncio.get_running_loop().create_future()

    async def on_connect(reader, writer):
        accepted.set_result((reader, writer))

    server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    caller = await asyncio.open_connection("127.0.0.1", port)
    target = await accepted
    server.close()
    return caller, target


async def _wrapped(ticket: str):
    (cr, cw), (tr, tw) = await _pipe_pair()
    return e2e.wrap(cr, cw, ticket, e2e.CALLER), e2e.wrap(tr, tw, ticket, e2e.TARGET)


def _pattern(size: int) -> bytes:
    return b"".join(i.to_bytes(4, "big") * 256 for i in range(size // 1024))


def test_a_swap_midway_through_10_mb_delivers_every_byte_once_and_reuses_no_nonce(nonces):
    down = _pattern(10 * 1024 * 1024)
    up = _pattern(1024 * 1024)[::-1]

    async def run():
        (c_r, c_w), (t_r, t_w) = await _wrapped("ticket-one")
        sid = resume.new_sid()
        caller = resume.ResumableStream(c_r, c_w, sid, e2e.CALLER)
        target = resume.ResumableStream(t_r, t_w, sid, e2e.TARGET)

        async def send(stream, data):
            for at in range(0, len(data), 64 * 1024):
                stream.writer.write(data[at:at + 64 * 1024])
                await stream.writer.drain()

        async def receive(stream, size, swap_at=None):
            got = bytearray()
            while len(got) < size:
                chunk = await stream.reader.read(256 * 1024)
                assert chunk, "the stream ended early"
                got += chunk
                if swap_at is not None and len(got) >= swap_at:
                    swap_at = None
                    await move()
            return bytes(got)

        async def move():
            # what DesktopSession.migrate and RemoteHub._resume do, without the hub
            caller.freeze()
            rx = caller.rx
            (n_cr, n_cw), (n_tr, n_tw) = await _wrapped("ticket-two")
            await asyncio.sleep(0.05)  # the target keeps writing to the old transport meanwhile
            target_rx = target.rx
            target.swap(n_tr, n_tw, rx)
            caller.swap(n_cr, n_cw, target_rx)

        results = await asyncio.gather(send(target, down), send(caller, up),
                                       receive(caller, len(down), swap_at=5 * 1024 * 1024), receive(target, len(up)))
        assert caller.swaps == target.swaps == 1
        caller.close()
        await asyncio.sleep(0.05)
        assert target.ended and await target.reader.read() == b""
        target.close()
        return results[2], results[3]

    got_down, got_up = asyncio.run(run())
    assert got_down == down
    assert got_up == up
    assert len(nonces) > 100


def test_drain_waits_for_acknowledgements_past_the_unacked_share():
    async def run():
        (c_r, c_w), (t_r, t_w) = await _wrapped("t")
        writer = resume.ResumableStream(c_r, c_w, "b" * 32, e2e.CALLER, replay_max=100_000)
        writer.writer.write(b"w" * 90_000)
        draining = asyncio.ensure_future(writer.writer.drain())
        await asyncio.sleep(0.2)
        assert not draining.done(), "nothing acknowledged: drain waits"
        reader = resume.ResumableStream(t_r, t_w, "b" * 32, e2e.TARGET)  # now the far end reads and acks
        await asyncio.wait_for(draining, 2)
        assert writer.peer_acked == 90_000
        writer.close()
        reader.close()

    asyncio.run(run())


def test_acks_trim_the_replay_buffer():
    async def run():
        (c_r, c_w), (t_r, t_w) = await _wrapped("t")
        caller = resume.ResumableStream(c_r, c_w, "a" * 32, e2e.CALLER)
        target = resume.ResumableStream(t_r, t_w, "a" * 32, e2e.TARGET)
        target.writer.write(b"x" * (resume.ACK_BYTES + 10))
        await target.writer.drain()
        assert await caller.reader.readexactly(resume.ACK_BYTES + 10)
        await asyncio.sleep(0.05)
        assert target.peer_acked == resume.ACK_BYTES + 10 and target.replay_size == 0  # at once past ACK_BYTES
        target.writer.write(b"y" * 10)
        await caller.reader.readexactly(10)
        await asyncio.sleep(resume.ACK_DELAY + 0.1)
        assert target.peer_acked == target.tx and target.replay_size == 0  # the small rest after ACK_DELAY
        caller.close()
        target.close()

    asyncio.run(run())


def test_replay_overflow_means_no_move_and_the_old_stream_intact():
    """Unacknowledged bytes past replay_max are dropped: a move would need them, so none is tried (the caller
    checks before it freezes anything) and the target refuses one from before its buffer; the session keeps
    working on its transport."""
    async def run():
        hub = RemoteHub(terminals=None, desktop=object())
        (c_r, c_w), (t_r, t_w) = await _pipe_pair()
        c_r, c_w = e2e.wrap(c_r, c_w, "old", e2e.CALLER)
        t_r, t_w = e2e.wrap(t_r, t_w, "old", e2e.TARGET)
        sid = resume.new_sid()
        stream = resume.ResumableStream(c_r, c_w, sid, e2e.CALLER, replay_max=1000)
        # the far end reads raw frames and never acknowledges; the writer does not drain (drain() would
        # wait for acknowledgements past UNACKED_SHARE of the buffer)
        for _ in range(5):
            stream.writer.write(b"z" * 1000)
        raw = bytearray()
        while len(raw) < 5000 + 5 * 5:
            raw += await t_r.read(65536)
        assert stream.base == 4000 and not stream.can_migrate()
        issued = []

        async def fresh():
            issued.append(1)
            return "new"
        session = DesktopSession(Path(1, resume=True), "old", fresh_ticket=fresh)
        session.stream, session.moving = stream, asyncio.Lock()
        assert await session.migrate(Path(1, resume=True)) is False
        assert issued == [] and stream.state == resume.ATTACHED
        stream.writer.write(b"after")
        tail = bytearray()
        while not tail.endswith(b"after"):
            tail += await t_r.read(65536)
        # the target's side of the same rule
        target = resume.ResumableStream(asyncio.StreamReader(), t_w, sid, e2e.TARGET, replay_max=1000)
        hub.sessions[sid] = type("Live", (), {"stream": target, "ticket": "old", "caller": "c", "service": "desktop"})()
        for _ in range(4):
            target.writer.write(b"q" * 1000)  # 4000 written, the last 1000 kept
        live, why = hub.resume(sid, resume.proof("old", sid, 2500), 2500, "c")
        assert live is None and why == "cannot resume from there"
        live, why = hub.resume(sid, resume.proof("old", sid, 3500), 3500, "c")
        assert live is not None, why
        stream.abort()
        target.abort()

    asyncio.run(run())


class Desktop:
    """A desktop service that streams a numbered pattern down and records what comes up."""

    def __init__(self, size: int, pause: float = 0.0005, hold_at: int | None = None):
        import threading
        self.size = size
        self.pause = pause
        #: stop streaming at this offset until ``release`` is set (a test's deterministic point in mid-stream)
        self.hold_at = hold_at
        self.release = threading.Event()
        self.up = bytearray()
        self.ended = asyncio.Event()
        self.sessions = 0

    async def serve(self, request, reader, writer):
        self.sessions += 1
        writer.write(frame(READY, {"service": "desktop"}))
        await writer.drain()
        data = _pattern(self.size)

        async def produce():
            for at in range(0, len(data), 4096):
                if self.hold_at is not None and at >= self.hold_at:
                    for _ in range(1500):  # at most 15 s
                        if self.release.is_set():
                            break
                        await asyncio.sleep(0.01)
                writer.write(data[at:at + 4096])
                await writer.drain()
                await asyncio.sleep(self.pause)
        producer = asyncio.create_task(produce())
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                self.up += chunk
        finally:
            producer.cancel()
            self.ended.set()


class Local:
    """The browser's WebSocket as DesktopSession sees it."""

    def __init__(self):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.got = bytearray()
        self.closed = None

    async def receive(self):
        return await self.inbox.get()

    async def send_bytes(self, data):
        self.got += data

    async def close(self, code=1000, reason=""):
        if self.closed is None:
            self.closed = (code, reason)


async def _until(condition, timeout=10.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def _relayed_setup(desktop):
    target = RemoteHub(terminals=None, desktop=desktop)
    target_port = await target.start()
    splices: list = []

    async def to_target(target_id, via, caller):
        reader, writer = await asyncio.open_connection("127.0.0.1", target_port)
        splices.append(writer)
        return reader, writer
    relay = RemoteHub(terminals=None, relay=to_target)
    relay_port = await relay.start()

    async def via_relay():
        ticket = (await relay.issue({"service": "relay", "from": "me"}))["ticket"]
        return Path(relay_port, relay_ticket=ticket, target="T", label="relay", resume=True, relay_id="R")

    async def fresh():
        return (await target.issue({"service": "desktop", "from": "me"}))["ticket"]
    return target, target_port, relay, via_relay, fresh, splices


def test_a_relayed_desktop_moves_to_the_direct_tunnel_and_the_browser_socket_stays_open(nonces):
    size = 3 * 1024 * 1024
    desktop = Desktop(size)

    async def run():
        target, target_port, relay, via_relay, fresh, _ = await _relayed_setup(desktop)
        try:
            local = Local()
            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=fresh)
            running = asyncio.create_task(session.run(local))
            await _until(lambda: len(local.got) > 512 * 1024)
            await local.inbox.put({"type": "websocket.receive", "bytes": b"before-"})
            assert session.path.relayed and session.stream is not None
            assert await session.migrate(Path(target_port, resume=True)) is True
            assert not session.path.relayed
            await local.inbox.put({"type": "websocket.receive", "bytes": b"after"})
            await _until(lambda: len(local.got) >= size)
            assert local.closed is None, "the browser's socket stayed open across the move"
            await _until(lambda: bytes(desktop.up) == b"before-after")
            assert target.sessions and next(iter(target.sessions.values())).stream.swaps == 1
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await asyncio.wait_for(desktop.ended.wait(), 5)  # END reached the host: no wait for a resume
            assert target.sessions == {}
            return bytes(local.got)
        finally:
            await relay.close()
            await target.close()

    got = asyncio.run(run())
    assert got == _pattern(size)
    assert desktop.sessions == 1


def test_a_relay_dying_mid_session_is_redialed_without_a_reconnect():
    size = 2 * 1024 * 1024
    desktop = Desktop(size, pause=0.001)

    async def run():
        target, target_port, relay, via_relay, fresh, splices = await _relayed_setup(desktop)
        try:
            local = Local()
            redialed = []

            async def redial(failed):
                redialed.append(failed.relay_id)
                return Path(target_port, resume=True)
            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=fresh, redial=redial)
            running = asyncio.create_task(session.run(local))
            await _until(lambda: len(local.got) > 256 * 1024)
            splices[0].close()  # the relay's leg to the target dies
            await _until(lambda: len(local.got) >= size)
            assert redialed == ["R"] and not session.path.relayed
            assert local.closed is None
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            return bytes(local.got)
        finally:
            await relay.close()
            await target.close()

    assert asyncio.run(run()) == _pattern(size)


def test_a_process_that_died_over_there_ends_the_session_at_once():
    """The one started in its place has none of its sessions and says so: no use asking again for 14 seconds."""
    import time
    desktop = Desktop(64 * 1024 * 1024, pause=0.001)

    async def run():
        target, _port, relay, via_relay, fresh, splices = await _relayed_setup(desktop)
        after = RemoteHub(terminals=None, desktop=Desktop(1024))
        after_port = await after.start()
        try:
            local, tickets = Local(), []

            async def redial(failed):
                return Path(after_port, resume=True)

            async def ticket():
                hub = after if tickets else target
                tickets.append(1)
                return (await hub.issue({"service": "desktop", "from": "me"}))["ticket"]
            session = DesktopSession(await via_relay(), await ticket(), fresh_ticket=ticket, redial=redial)
            running = asyncio.create_task(session.run(local))
            await _until(lambda: len(local.got) > 256 * 1024)
            began = time.monotonic()
            splices[0].close()
            await asyncio.wait_for(running, 5)
            assert time.monotonic() - began < 3 and local.closed is not None
        finally:
            await relay.close()
            await target.close()
            await after.close()
    asyncio.run(run())


def test_a_detached_session_nobody_resumes_ends_after_the_wait():
    desktop = Desktop(64 * 1024 * 1024, pause=0.002)

    async def run():
        target = RemoteHub(terminals=None, desktop=desktop)
        target.detach_wait = 0.3
        port = await target.start()
        try:
            ticket = (await target.issue({"service": "desktop", "from": "me"}))["ticket"]
            reader, writer = await Path(port, resume=True).open("desktop", ticket, resume=1)
            kind, body = await read_frame(reader)
            assert kind == READY and json.loads(body)["resume"] == 1
            await asyncio.sleep(0.1)
            writer.close()
            reader.cancel()
            await asyncio.wait_for(desktop.ended.wait(), 3)
            assert target.sessions == {}
        finally:
            await target.close()

    asyncio.run(run())


def test_a_move_needs_the_proof_a_live_sid_and_a_fresh_ticket_of_this_target_and_caller():
    desktop = Desktop(64 * 1024 * 1024, pause=0.005)

    async def attempt(port, ticket, **fields):
        try:
            reader, writer = await Path(port, resume=True).open("resume", ticket, **fields)
        except (ConnectionError, OSError):
            return "refused"
        try:
            kind, body = await asyncio.wait_for(read_frame(reader), 5)
            return "ready" if kind == READY else json.loads(body).get("error", "error")
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            return "refused"  # a ticket this hub does not know: it cannot even seal its answer
        finally:
            writer.close()
            reader.cancel()

    async def run():
        target = RemoteHub(terminals=None, desktop=desktop)
        other = RemoteHub(terminals=None, desktop=desktop)
        port = await target.start()
        try:
            local = Local()

            async def fresh():
                return (await target.issue({"service": "desktop", "from": "me"}))["ticket"]
            first = await fresh()
            session = DesktopSession(Path(port, resume=True), first, fresh_ticket=fresh)
            running = asyncio.create_task(session.run(local))
            await _until(lambda: session.stream is not None and len(local.got) > 0)
            sid, rx = session.stream.sid, 0
            good = resume.proof(first, sid, rx)
            assert await attempt(port, await fresh(), sid=sid, rx=rx, proof="0" * 64) == "resume refused: bad proof"
            assert await attempt(port, await fresh(), sid=sid, rx=rx, proof=resume.proof("other", sid, rx)) \
                == "resume refused: bad proof"
            assert await attempt(port, await fresh(), sid=resume.new_sid(), rx=rx, proof=good) \
                == "resume refused: no such session"
            mallory = (await target.issue({"service": "desktop", "from": "mallory"}))["ticket"]
            assert await attempt(port, mallory, sid=sid, rx=rx, proof=good) == "resume refused: not your session"
            elsewhere = (await other.issue({"service": "desktop", "from": "me"}))["ticket"]
            assert await attempt(port, elsewhere, sid=sid, rx=rx, proof=good) == "refused"
            terminal = (await target.issue({"service": "terminal", "from": "me"}))["ticket"]
            assert await attempt(port, terminal, sid=sid, rx=rx, proof=good) == "refused"
            used = await fresh()
            assert await attempt(port, used, sid=sid, rx=rx, proof="0" * 64) == "resume refused: bad proof"
            assert await attempt(port, used, sid=sid, rx=rx, proof=good) == "refused", "a ticket is good once"
            # the session is unharmed: a proper move still works
            assert local.closed is None
            assert await session.migrate(Path(port, resume=True)) is True
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
        finally:
            await target.close()

    asyncio.run(run())


def test_old_peers_keep_the_plain_streams():
    """A path without resume (the target lacks resume/1) sends the plain hello on a direct tunnel and asks for
    no resumable session; a hub asked without ``resume`` serves the desktop as before (no sid first)."""
    desktop = Desktop(8192)

    async def run():
        target = RemoteHub(terminals=None, desktop=desktop)
        port = await target.start()
        try:
            seen = []
            real_open = asyncio.open_connection

            async def spy(host, p):
                reader, writer = await real_open(host, p)
                write = writer.write

                def tap(data):
                    seen.append(bytes(data))
                    write(data)
                writer.write = tap
                return reader, writer
            asyncio.open_connection = spy
            try:
                ticket = (await target.issue({"service": "desktop", "from": "me"}))["ticket"]
                local = Local()
                session = DesktopSession(Path(port), ticket)
                running = asyncio.create_task(session.run(local))
                await _until(lambda: len(local.got) >= 8192)
                assert session.stream is None and seen[0].startswith(b"ANX-REMOTE/1 ")
                await local.inbox.put({"type": "websocket.disconnect"})
                await asyncio.wait_for(running, 5)
                # end-to-end on a direct tunnel without resume: no sid frame
                ticket = (await target.issue({"service": "desktop", "from": "me"}))["ticket"]
                reader, writer = await Path(port, resume=True).open("desktop", ticket)
                kind, body = await read_frame(reader)
                assert kind == READY and json.loads(body) == {"service": "desktop"}
                writer.close()
                reader.cancel()
            finally:
                asyncio.open_connection = real_open
        finally:
            await target.close()

    asyncio.run(run())


# ---------------------------------------------------------------- the console (web.p2p_link, desktop socket)

class Tunnels:
    """The P2P connector as the console sees it: a live tunnel to the cloud relay; the punch to the target
    takes ``punch_s`` and then gives the target's own hub (``ports['pc-b']``), or fails without one."""

    def __init__(self, punch_s: float):
        from types import SimpleNamespace
        self.ports: dict[str, int] = {}
        self.links = {"cloud-1": SimpleNamespace(alive=True, port=0, route="P2P 直连", used=0.0, ends=("192.0.2.4:1", "192.0.2.9:1"))}
        self.punch_s = punch_s
        self.builds: list[str] = []
        self.pinned: set[str] = set()
        self.on_change = lambda target: None

    async def port_for(self, config, target, headers):
        from types import SimpleNamespace
        link = self.links.get(target)
        if link is not None and link.alive:
            return link.port, link.route
        self.builds.append(target)
        await asyncio.sleep(self.punch_s)
        if target not in self.ports:
            raise RuntimeError("打洞未成功")
        self.links[target] = SimpleNamespace(alive=True, port=self.ports[target], route="P2P 直连", used=0.0, tcp=False,
                                             ends=("192.0.2.4:2", "198.51.100.7:2"))
        self.on_change(target)
        return self.ports[target], "P2P 直连"

    def forget(self, target):
        self.links.pop(target, None)

    def udp_bridge_for(self, target):
        return None

    def pin(self, target):
        self.pinned.add(target)

    def unpin(self, target):
        self.pinned.discard(target)

    def close(self):
        pass

    def hold(self, target):
        import contextlib
        return contextlib.nullcontext()


@pytest.fixture
def console(tmp_path, monkeypatch):
    from agent_nexus import remote
    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    from test_remote_m19 import _free_port

    def make(remote_section: dict | None = None):
        root = tmp_path / f"c{len(list(tmp_path.iterdir()))}"
        root.mkdir()
        config = {"manager": {"port": _free_port()}, "builtins": False, "scan": [], "cloud": {"enabled": False}}
        if remote_section is not None:
            config["remote"] = remote_section
        (root / "agent-nexus.json").write_text(json.dumps(config), encoding="utf-8")
        return build_app(Supervisor(root))

    monkeypatch.setattr(remote, "credentials", lambda root: ("https://gw.example", "me", "t" * 40))
    return make


def _wire(app, tunnels, *, features, desktop=None, ticket_features=True):
    """The console's gateway calls answered here; with ``desktop`` the target's and the relay's hubs run in
    the console's own loop (started on the first call)."""
    import time as _time
    hubs: dict = {}
    calls: list = []

    async def start():
        if hubs or desktop is None:
            return
        hubs["T"] = RemoteHub(terminals=None, desktop=desktop)
        tunnels.ports["pc-b"] = await hubs["T"].start()

        async def onward(target_id, via, caller):
            return await asyncio.open_connection("127.0.0.1", tunnels.ports["pc-b"])
        hubs["R"] = RemoteHub(terminals=None, relay=onward)
        tunnels.links["cloud-1"].port = await hubs["R"].start()

    async def call(method, params, timeout=None):
        await start()
        calls.append((method, params.get("device_id"), params.get("service")))
        if method == "p2p_config":
            return {"control_plane": "https://gw.example/p2p", "reflectors": []}
        if method == "remote_ticket":
            device = params["device_id"]
            if desktop is not None:
                hub = hubs["R"] if device == "cloud-1" else hubs["T"]
                ticket = (await hub.issue({"service": params["service"], "from": "me"}))["ticket"]
            else:
                ticket = f"t-{device}-{len(calls)}"
            answer = {"ticket": ticket, "server_id": device}
            if ticket_features:
                answer["features"] = [f for f in features if f == resume.FEATURE] if device == "pc-b" else []
            return answer
        if method == "device_admin":
            return {"devices": [
                {"device_id": "cloud-1", "relay": True, "online": True, "relay_tier": "cloud", "features": []},
                {"device_id": "pc-b", "relay": False, "online": True, "relay_tier": None, "features": features}]}
        raise AssertionError(method)

    app.state.p2p["connector"] = tunnels
    tunnels.on_change = app.state.desktop.tunnel_changed
    app.state.p2p["mesh"] = None
    app.state.hub.attach(lambda message: None, {"features": ["hub_call/1", "p2p/1"]})
    app.state.hub.call = call
    return hubs, calls, _time


@pytest.mark.parametrize("features,ticket_features,fast", [
    (["remote-hub/1", "resume/1"], True, True),     # the ticket says resume/1: the short wait
    (["remote-hub/1", "resume/1"], False, True),    # an older gateway: the device list says so
    (["remote-hub/1"], True, False),                # an older device: the 2 s wait as before
])
def test_a_desktop_to_a_resumable_device_takes_the_ready_cloud_relay_at_once(console, features, ticket_features, fast):
    local_only = console()
    app = local_only.app
    with TestClient(local_only, base_url=app.state.sup.cfg.base_url) as client:
        tunnels = Tunnels(punch_s=2.4)
        tunnels.links["cloud-1"].port = 41001
        _wire(app, tunnels, features=features, ticket_features=ticket_features)
        started = time.monotonic()
        answer = client.post("/api/remote/devices/pc-b/desktop/prepare", headers={"X-ANX": "1"})
        took = time.monotonic() - started
        assert answer.status_code == 200, answer.text
        assert answer.json()["relayed"] is True
        assert (took < 1.0) if fast else (took >= 1.9)
        time.sleep(2.6)  # let the background punch settle


def test_fast_relay_false_keeps_the_long_wait_even_for_a_resumable_device(console):
    local_only = console({"fast_relay": False})
    app = local_only.app
    with TestClient(local_only, base_url=app.state.sup.cfg.base_url) as client:
        tunnels = Tunnels(punch_s=2.4)
        tunnels.links["cloud-1"].port = 41001
        _wire(app, tunnels, features=["remote-hub/1", "resume/1"])
        started = time.monotonic()
        assert client.post("/api/remote/devices/pc-b/desktop/prepare", headers={"X-ANX": "1"}).status_code == 200
        assert time.monotonic() - started >= 1.9
        time.sleep(2.6)


def test_a_desktop_keeps_off_a_tcp_hole_until_udp_is_through(console):
    """A TCP hole is up already: on a line that loses packets the picture comes seconds late through it. The relay
    carries it, and the hole does not call the session over; the UDP tunnel that replaces it does."""
    desktop = Desktop(2048, pause=0.002, hold_at=1024)
    local_only = console()
    app = local_only.app
    with TestClient(local_only, base_url=app.state.sup.cfg.base_url) as client:
        tunnels = Tunnels(punch_s=0.0)
        _wire(app, tunnels, features=["remote-hub/1", "resume/1"], desktop=desktop)
        client.portal.call(app.state.hub.call, "p2p_config", {})  # (starts the hubs)
        client.portal.call(tunnels.port_for, {}, "pc-b", {})
        tunnels.links["pc-b"].tcp = True
        answer = client.post("/api/remote/devices/pc-b/desktop/prepare", headers={"X-ANX": "1"}).json()
        route = lambda: client.get("/api/remote/devices/pc-b/desktop/route").json().get("relayed")  # noqa: E731
        with desktop_socket(app, answer["socket"]) as socket:
            socket.recv()
            client.portal.call(tunnels.on_change, "pc-b")
            time.sleep(0.3)
            assert answer["relayed"] is True and route() is True
            tunnels.links["pc-b"].tcp = False
            client.portal.call(tunnels.on_change, "pc-b")
            deadline = time.monotonic() + 5
            while route() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert route() is False
            desktop.release.set()


def test_the_console_moves_a_relayed_desktop_to_the_direct_tunnel_when_the_punch_is_through(console):
    """The desktop socket opens through the cloud relay (the punch takes longer than the short wait); when the
    punch gets through, the session moves onto the direct tunnel: the browser's socket gets every byte, stays
    open, and the route the page asks for turns direct."""
    size = 2 * 1024 * 1024
    desktop = Desktop(size, pause=0.002, hold_at=size // 2)
    local_only = console()
    app = local_only.app
    with TestClient(local_only, base_url=app.state.sup.cfg.base_url) as client:
        tunnels = Tunnels(punch_s=0.6)
        hubs, calls, _ = _wire(app, tunnels, features=["remote-hub/1", "resume/1"], desktop=desktop)
        got = bytearray()
        routes = []
        offered = client.post("/api/remote/devices/pc-b/desktop/prepare", headers={"X-ANX": "1"}).json()["socket"]
        with desktop_socket(app, offered) as socket:
            got += socket.recv()  # (the session is registered once the stream is open)
            routes.append(client.get("/api/remote/devices/pc-b/desktop/route").json())
            while len(got) < size // 2:
                got += socket.recv()
            # the stream holds at half way: the punch gets through and the session moves meanwhile
            deadline = time.monotonic() + 10
            while client.get("/api/remote/devices/pc-b/desktop/route").json().get("relayed") is not False \
                    and time.monotonic() < deadline:
                time.sleep(0.05)
            desktop.release.set()
            while len(got) < size:
                got += socket.recv()
            routes.append(client.get("/api/remote/devices/pc-b/desktop/route").json())
            socket.send(b"still-here")
            deadline = time.monotonic() + 5
            while bytes(desktop.up) != b"still-here" and time.monotonic() < deadline:
                time.sleep(0.02)
        assert bytes(got) == _pattern(size)
        assert bytes(desktop.up) == b"still-here"
        assert routes == [{"relayed": True, "tunnel": ["192.0.2.4:1", "192.0.2.9:1"]},
                          {"relayed": False, "tunnel": ["192.0.2.4:2", "198.51.100.7:2"]}]
        assert desktop.sessions == 1, "one session: no reconnect"
        assert ("remote_ticket", "cloud-1", "relay") in calls
        assert len([c for c in calls if c == ("remote_ticket", "pc-b", "desktop")]) >= 2  # a fresh ticket to move
        deadline = time.monotonic() + 3
        while hubs["T"].sessions and time.monotonic() < deadline:
            time.sleep(0.02)
        assert hubs["T"].sessions == {}  # ended with the socket (END: no wait for a resume)


def test_fast_relay_setting_is_unset_true_or_false(tmp_path):
    from agent_nexus.registry import load_manager_config as load_config
    for value, expected in ((None, None), (True, True), (False, False), ("yes", None)):
        root = tmp_path / str(value)
        root.mkdir()
        config = {"remote": {"fast_relay": value}} if value is not None else {}
        (root / "agent-nexus.json").write_text(json.dumps(config), encoding="utf-8")
        assert load_config(root).remote_fast_relay is expected


def test_resume_is_an_optional_device_feature():
    from agent_nexus.features import AGENT_OPTIONAL_FEATURES, agent_anx
    assert resume.FEATURE in AGENT_OPTIONAL_FEATURES
    assert resume.FEATURE in agent_anx([resume.FEATURE])["features"]


def test_a_service_that_stops_reading_holds_the_sender_back_not_its_memory():
    """Acknowledgements follow what the service can still take: the receiving side buffers at most about
    RX_BUFFER_MAX, the sender's drain() waits, and everything arrives once the service reads again."""
    data = _pattern(8 * 1024 * 1024)

    async def run():
        (c_r, c_w), (t_r, t_w) = await _wrapped("ticket-bp")
        sid = resume.new_sid()
        caller = resume.ResumableStream(c_r, c_w, sid, e2e.CALLER)
        target = resume.ResumableStream(t_r, t_w, sid, e2e.TARGET)

        async def send():
            for at in range(0, len(data), 64 * 1024):
                target.writer.write(data[at:at + 64 * 1024])
                await target.writer.drain()
        sender = asyncio.ensure_future(send())
        await asyncio.sleep(1.0)  # nobody reads on the caller's side
        assert not sender.done()
        assert caller.reader.buffered() <= resume.RX_BUFFER_MAX + resume.CHUNK
        got = await asyncio.wait_for(caller.reader.readexactly(len(data)), 20)
        await asyncio.wait_for(sender, 20)
        assert got == data
        caller.close()
        target.close()

    asyncio.run(run())


@pytest.mark.parametrize("settled_before_registration", [True, False])
def test_relay_ready_rechecks_direct_link_that_settled_before_registration_or_service_ready(nonces, settled_before_registration):
    """One-shot native callback before service READY must not permanently strand the RFB relay."""
    size = 1024 * 1024
    class GatedDesktop(Desktop):
        async def serve(self, request, reader, writer):
            self.entered.set()
            await self.ready_gate.wait()
            await super().serve(request, reader, writer)

    async def run():
        desktop = GatedDesktop(size, hold_at=128 * 1024)
        desktop.entered, desktop.ready_gate = asyncio.Event(), asyncio.Event()
        target, target_port, relay, via_relay, fresh, _ = await _relayed_setup(desktop)
        try:
            local = Local()
            direct = Path(target_port, resume=True)
            tickets = []
            moves = []
            readiness = []

            async def fresh_upgrade():
                tickets.append("upgrade")
                return await fresh()

            def ready(session):
                readiness.append(session.request_direct_upgrade(direct))
                # Direct settled callback adjacent to READY; must not spend another ticket/swap.
                readiness.append(session.request_direct_upgrade(direct))

            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=fresh_upgrade, on_ready=ready,
                                     on_route=moves.append)
            if settled_before_registration:
                # Native punch settled before run/registration.
                assert not session.request_direct_upgrade(direct)
            running = asyncio.create_task(session.run(local))
            await asyncio.wait_for(desktop.entered.wait(), 5)
            await _until(lambda: session.stream is not None)
            if not settled_before_registration:
                # Resumable envelope exists, but the real desktop READY frame is still blocked.
                assert session.resumable
                assert not session.request_direct_upgrade(direct)
            assert tickets == [] and moves == []
            desktop.ready_gate.set()
            await _until(lambda: bool(moves))
            assert moves == [direct]
            assert readiness == [True, False]
            assert tickets == ["upgrade"]
            assert not session.path.relayed
            assert not session.request_direct_upgrade(direct)
            await local.inbox.put({"type": "websocket.receive", "bytes": b"single-live-input"})
            desktop.release.set()
            await _until(lambda: len(local.got) >= size and bytes(desktop.up) == b"single-live-input")
            assert bytes(local.got) == _pattern(size)
            assert local.closed is None and desktop.sessions == 1
            assert target.sessions and next(iter(target.sessions.values())).stream.swaps == 1
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await asyncio.wait_for(desktop.ended.wait(), 5)
            assert target.sessions == {}
        finally:
            await relay.close()
            await target.close()

    asyncio.run(run())


def test_legacy_one_shot_direct_callback_before_registration_leaves_live_relay(nonces):
    """Negative control for the old behavior: settle once, do not recheck on READY."""
    desktop = Desktop(128 * 1024)

    async def run():
        target, target_port, relay, via_relay, fresh, _ = await _relayed_setup(desktop)
        try:
            local = Local()
            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=fresh)
            assert not await session.migrate(Path(target_port, resume=True))
            running = asyncio.create_task(session.run(local))
            await _until(lambda: len(local.got) >= desktop.size)
            assert session.path.relayed and session.resumable
            assert next(iter(target.sessions.values())).stream.swaps == 0
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await asyncio.wait_for(desktop.ended.wait(), 5)
        finally:
            await relay.close()
            await target.close()

    asyncio.run(run())


def test_pending_direct_upgrade_is_cancelled_when_browser_leaves(nonces):
    desktop = Desktop(128 * 1024)

    async def run():
        target, target_port, relay, via_relay, fresh, _ = await _relayed_setup(desktop)
        try:
            local = Local()
            ticket_entered, ticket_cancelled = asyncio.Event(), asyncio.Event()
            routes = []

            async def slow_ticket():
                ticket_entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    ticket_cancelled.set()

            direct = Path(target_port, resume=True)
            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=slow_ticket,
                                     on_ready=lambda s: s.request_direct_upgrade(direct), on_route=lambda path: routes.append("moved"))
            running = asyncio.create_task(session.run(local))
            await asyncio.wait_for(ticket_entered.wait(), 5)
            assert not session.request_direct_upgrade(direct)
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            assert ticket_cancelled.is_set()
            assert session._direct_upgrade.cancelled() and not session.request_direct_upgrade(direct)
            assert routes == []
            await asyncio.wait_for(desktop.ended.wait(), 5)
        finally:
            await relay.close()
            await target.close()

    asyncio.run(run())


def test_direct_upgrade_with_rejected_ticket_preserves_relay_and_no_automatic_retry(nonces):
    desktop = Desktop(256 * 1024)

    async def run():
        target, target_port, relay, via_relay, fresh, _ = await _relayed_setup(desktop)
        try:
            local = Local()
            attempts, routes = [], []
            direct = Path(target_port, resume=True)

            async def invalid_ticket():
                attempts.append("one")
                return "expired-or-unknown-ticket"

            session = DesktopSession(await via_relay(), await fresh(), fresh_ticket=invalid_ticket,
                                     on_ready=lambda s: s.request_direct_upgrade(direct), on_route=lambda path: routes.append("moved"))
            running = asyncio.create_task(session.run(local))
            await _until(lambda: session._direct_upgrade is not None and session._direct_upgrade.done())
            await _until(lambda: len(local.got) >= desktop.size)
            assert session.path.relayed and session.stream.state == resume.ATTACHED
            assert attempts == ["one"] and routes == []
            assert bytes(local.got) == _pattern(desktop.size)
            await local.inbox.put({"type": "websocket.receive", "bytes": b"after-rejected-upgrade"})
            await _until(lambda: bytes(desktop.up) == b"after-rejected-upgrade")
            assert attempts == ["one"] and local.closed is None
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await asyncio.wait_for(desktop.ended.wait(), 5)
        finally:
            await relay.close()
            await target.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- terminals
class Shell:
    """Terminals of one shell that says every line back; ``printed`` is what it puts out by itself."""

    def __init__(self):
        self.out: asyncio.Queue = asyncio.Queue()
        self.typed = bytearray()
        self.closed = False

    async def open(self, params):
        return {"sid": "s1", "shell": {"id": "sh", "name": "sh"}, "cwd": "/"}

    async def read_raw(self, sid, wait):
        return await self.out.get(), False, None

    async def write_raw(self, sid, data):
        self.typed += data
        self.out.put_nowait(bytes(data).upper())

    async def resize(self, params):
        pass

    async def close(self, params):
        self.closed = True


class Page(Local):
    def __init__(self):
        super().__init__()
        self.said: list[dict] = []

    async def send_text(self, text):
        self.said.append(json.loads(text))

    def type(self, text: str) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "bytes": text.encode()})

    def kinds(self) -> list[str]:
        return [message["type"] for message in self.said]


async def _tunnel(target_port):
    """A tunnel: a port whose connections can be cut from the middle."""
    from agent_nexus.remote_hub import splice
    live: list = []

    async def on_connect(reader, writer):
        far = await asyncio.open_connection("127.0.0.1", target_port)
        live.extend((writer, far[1]))
        await splice(reader, writer, *far)
    server = await asyncio.start_server(on_connect, "127.0.0.1", 0)

    def cut(for_good=False):
        for writer in live:
            writer.transport.abort()
        live.clear()
        if for_good:
            server.close()
    return server.sockets[0].getsockname()[1], cut


@pytest.mark.parametrize("datagrams", [False, True])
def test_a_terminal_whose_tunnel_drops_goes_on_with_its_shell_and_every_byte_once(datagrams):
    from agent_nexus import lane, remote

    async def run():
        shell, page = Shell(), Page()
        target = RemoteHub(terminals=shell)
        port, cut = await _tunnel(await target.start())
        udp = (await lane.LaneEndpoint.get()).port if datagrams else None
        reachable = asyncio.Event()
        reachable.set()

        async def reach():
            await reachable.wait()
            ticket = (await target.issue({"service": "terminal", "from": "me"}))["ticket"]
            return Path(port, resume=True), "直连", ticket, udp
        try:
            path, route, ticket, udp_port = await reach()
            session = remote.TerminalSession(path, ticket, {}, route, udp_port=udp_port, reach=reach)
            running = asyncio.create_task(session.run(page))
            await _until(lambda: "ready" in page.kinds())
            page.type("one ")
            await _until(lambda: page.got == b"ONE ")
            for number in range(3):
                reachable.clear()
                if session.fast is not None:  # its last datagrams go nowhere, as when the tunnel dies first
                    await _until(session.fast.ready.is_set)
                    session.fast.dest = ("127.0.0.1", 9)
                    page.type("lost? ")
                    await asyncio.sleep(0.05)
                cut()
                await _until(lambda: page.kinds()[-1] == "away")
                page.type(f"away{number} ")
                shell.out.put_nowait(f"[printed {number}] ".encode())
                await asyncio.sleep(0.05)
                reachable.set()
                await _until(lambda: page.kinds()[-1] == "route")
                page.type(f"back{number} ")
                await _until(lambda: f"BACK{number} ".encode() in page.got)
            if session.fast is not None:
                await _until(session.fast.ready.is_set)  # the datagrams carry on over the new tunnel
            assert not shell.closed and page.kinds().count("ready") == 1
            page.inbox.put_nowait({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await _until(lambda: shell.closed)  # a page that leaves ends the shell at once, as before
            return shell.typed.decode(), page.got.decode()
        finally:
            cut(for_good=True)
            await target.close()

    typed, got = asyncio.run(run())
    lost = "lost? " if datagrams else ""
    assert typed == "one " + "".join(f"{lost}away{n} back{n} " for n in range(3))
    for n in range(3):
        assert got.count(f"[printed {n}] ") == 1
    assert sorted(got.split()) == sorted((typed.upper() + " ".join(f"[printed {n}]" for n in range(3))).split())


def test_a_terminal_of_a_device_that_was_started_anew_ends_at_once():
    import time
    from agent_nexus import remote

    async def run():
        shell, page = Shell(), Page()
        target, after = RemoteHub(terminals=shell), RemoteHub(terminals=Shell())
        ports = [await target.start(), await after.start()]
        port, cut = await _tunnel(ports[0])
        hubs = [target, after, after]

        async def reach():
            hub = hubs.pop(0)
            ticket = (await hub.issue({"service": "terminal", "from": "me"}))["ticket"]
            return Path(port if hub is target else ports[1], resume=True), "直连", ticket, None
        try:
            path, route, ticket, _ = await reach()
            running = asyncio.create_task(remote.TerminalSession(path, ticket, {}, route, reach=reach).run(page))
            await _until(lambda: "ready" in page.kinds())
            began = time.monotonic()
            cut()
            await asyncio.wait_for(running, 5)
            assert time.monotonic() - began < 3 and page.closed is not None
        finally:
            cut(for_good=True)
            await target.close()
            await after.close()
    asyncio.run(run())


def test_terminals_with_an_older_device_or_without_a_way_back_stay_plain():
    from agent_nexus import remote

    async def run(resume, reach):
        shell, page = Shell(), Page()
        target = RemoteHub(terminals=shell)
        port, cut = await _tunnel(await target.start())
        try:
            ticket = (await target.issue({"service": "terminal", "from": "me"}))["ticket"]
            session = remote.TerminalSession(Path(port, resume=resume), ticket, {}, "直连", reach=reach)
            running = asyncio.create_task(session.run(page))
            await _until(lambda: "ready" in page.kinds())
            page.type("hello")
            await _until(lambda: page.got == b"HELLO")
            assert session.stream is None
            cut()
            await asyncio.wait_for(running, 5)
            await _until(lambda: shell.closed)
            assert page.closed is not None and "away" not in page.kinds()
        finally:
            cut(for_good=True)
            await target.close()

    async def never():
        raise AssertionError("not asked")
    asyncio.run(run(False, never))
    asyncio.run(run(True, None))
