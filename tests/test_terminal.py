"""Remote terminal (term/1): the device's pty sessions, the gateway bridge, the owner token API."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time

import pytest
from starlette.testclient import TestClient

from agent_nexus import terminal
from agent_nexus.cloud import build_cloud_app
from agent_nexus.features import AGENT_OPTIONAL_FEATURES, agent_anx

from test_console_m16 import ORIGIN, PASSWORD, SERVER_TOKEN, bearer_config, login, oauth_config

B64 = lambda data: base64.b64encode(data).decode()  # noqa: E731


# --------------------------------------------------------------------------- device side

def test_term_feature_is_optional_and_announced_only_when_asked():
    assert "term/1" in AGENT_OPTIONAL_FEATURES
    assert "term/1" in agent_anx(("term/1",))["features"]
    assert "term/1" not in agent_anx(())["features"]


def test_shell_and_cli_detection_find_this_machine():
    shells = terminal.detect_shells()
    assert shells and sum(shell.default for shell in shells) == 1
    if sys.platform == "win32":
        assert {"cmd"} <= {shell.id for shell in shells}
    else:
        assert all(shell.argv[0].startswith("/") for shell in shells)
    clis = terminal.detect_clis()
    assert any(cli["id"] == "git" for cli in clis), clis
    git = next(cli for cli in clis if cli["id"] == "git")
    assert git["version"] and git["version"][0].isdigit()


def test_dimensions_are_clamped():
    assert terminal._dimension("x", 120, 20, 500) == 120
    assert terminal._dimension(5, 120, 20, 500) == 20
    assert terminal._dimension(10_000, 120, 20, 500) == 500


@pytest.mark.skipif(not terminal.available(), reason="no pseudo-terminal support")
def test_a_real_shell_runs_input_and_exits():
    async def scenario():
        terms = terminal.Terminals()
        shell = "cmd" if sys.platform == "win32" else ""
        opened = await terms.open({"shell": shell, "cols": 90, "rows": 25})
        assert "sid" in opened, opened
        sid = opened["sid"]
        out = bytearray()

        async def pump(seconds, until=None):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                result = await terms.read({"sid": sid, "wait": 1})
                chunk = base64.b64decode(result["data"])
                out.extend(chunk)
                if b"\x1b[6n" in chunk:  # ConPTY asks where the cursor is; a terminal answers
                    await terms.write({"sid": sid, "data": B64(b"\x1b[1;1R")})
                if result.get("exited"):
                    return result
                if until is not None and until in out:
                    return result
            return None

        await pump(2)
        if sys.platform == "win32":
            command, marker = b"echo anx-term-ok%PATHEXT:~0,0%\r", b"anx-term-ok\r"
        else:
            command, marker = b"echo anx-term-$((6*7))\r", b"anx-term-42"
        assert (await terms.write({"sid": sid, "data": B64(command)}))["ok"]
        assert (await terms.resize({"sid": sid, "cols": 100, "rows": 30}))["ok"]
        await pump(15, marker)
        assert marker in out, bytes(out[-400:])
        await terms.write({"sid": sid, "data": B64(b"exit\r")})
        finished = await pump(15)
        assert finished is not None and finished.get("exited"), bytes(out[-400:])
        assert sid not in terms.sessions
        with pytest.raises(terminal.TermError):
            await terms.read({"sid": sid})

    asyncio.run(scenario())


def test_handlers_turn_errors_into_results_and_limit_sessions(monkeypatch):
    async def scenario():
        terms = terminal.Terminals()
        handlers = terms.handlers()
        assert set(handlers) == {"term_info", "term_open", "term_write", "term_read", "term_resize", "term_close"}
        assert "error" in await handlers["term_read"]({"sid": "missing"})
        assert "error" in await handlers["term_open"]({"shell": "no-such-shell"})
        monkeypatch.setattr(terminal, "MAX_SESSIONS", 0)
        assert "already has" in (await handlers["term_open"]({}))["error"]
        assert (await handlers["term_close"]({"sid": "missing"}))["ok"]

    asyncio.run(scenario())


# --------------------------------------------------------------------------- gateway bridge

class FakeDevice:
    """A device on /ingress that answers term_* like the real one, echoing input back as output."""

    def __init__(self, ws):
        self.ws = ws
        self.lock = threading.Lock()
        self.output: list[bytes] = [b"welcome\r\n"]
        self.calls: list[tuple[str, dict]] = []
        self.exited = False
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def send(self, message):
        with self.lock:
            self.ws.send_json(message)

    def serve(self):
        while True:
            try:
                message = self.ws.receive_json()
            except Exception:
                return
            if "id" not in message:
                continue
            threading.Thread(target=self.answer, args=(message,), daemon=True).start()

    def answer(self, message):
        method, params = message["method"], message.get("params", {})
        self.calls.append((method, params))
        if method == "term_info":
            result = {"shells": [{"id": "bash", "name": "Bash", "command": "/bin/bash -l", "default": True}],
                      "clis": [{"id": "git", "name": "Git", "path": "/usr/bin/git", "version": "2.43.0"}]}
        elif method == "term_open":
            result = {"sid": "s1", "shell": {"id": "bash", "name": "Bash"}, "cols": params["cols"], "rows": params["rows"]}
        elif method == "term_write":
            data = base64.b64decode(params["data"])
            if data == b"exit\r":
                self.exited = True
            else:
                self.output.append(b"echo:" + data)
            result = {"ok": True}
        elif method == "term_read":
            for _ in range(20):
                if self.output or self.exited:
                    break
                time.sleep(0.05)
            data = b"".join(self.output)
            self.output.clear()
            result = {"data": B64(data), "dropped": 0}
            if self.exited and not data:
                result.update(exited=True, code=0)
        else:
            result = {"ok": True}
        self.send({"id": message["id"], "result": result})


def connect_device(client, features):
    ws = client.websocket_connect("/ingress/pc-main", headers={"Authorization": "Bearer " + "a" * 40}).__enter__()
    ws.send_json({"protocol": 1, "agent_id": "pc-main", "catalog": {"workspaces": {}, "mcps": {}},
                  "anx": {"version": "0.3.0", "features": features}})
    assert ws.receive_json()["method"] == "ready"
    return ws


def test_bridge_runs_a_session_end_to_end(tmp_path, monkeypatch):
    with TestClient(build_cloud_app(bearer_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
        ws = connect_device(client, ["term/1"])
        device = FakeDevice(ws)
        device.thread.start()
        try:
            listed = client.get("/api/devices", headers=auth).json()["devices"][0]
            assert listed["terminal"] is True
            assert client.get("/api/devices/pc-main/terminal").status_code == 401
            info = client.get("/api/devices/pc-main/terminal", headers=auth).json()
            assert info["shells"][0]["id"] == "bash" and info["clis"][0]["version"] == "2.43.0"

            with client.websocket_connect("/api/devices/pc-main/terminal/ws?shell=bash&cols=90&rows=20", headers=auth) as term:
                ready = json.loads(term.receive_text())
                assert ready["type"] == "ready" and ready["shell"]["name"] == "Bash"
                assert term.receive_bytes() == b"welcome\r\n"
                term.send_bytes(b"ls\r")
                assert term.receive_bytes() == b"echo:ls\r"
                term.send_text(json.dumps({"type": "input", "data": "pwd\r"}))
                assert term.receive_bytes() == b"echo:pwd\r"
                term.send_text(json.dumps({"type": "resize", "cols": 100, "rows": 40}))
                term.send_bytes(b"exit\r")
                assert json.loads(term.receive_text()) == {"type": "exit", "code": 0}
            time.sleep(0.2)
            methods = [method for method, _ in device.calls]
            assert methods[:2] == ["term_info", "term_open"]
            assert ("term_open", {"shell": "bash", "cols": 90, "rows": 20}) in device.calls
            assert ("term_resize", {"sid": "s1", "cols": 100, "rows": 40}) in device.calls
            assert "term_close" in methods
        finally:
            ws.__exit__(None, None, None)


def test_bridge_refuses_without_owner_or_feature(tmp_path, monkeypatch):
    with TestClient(build_cloud_app(oauth_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        ws = connect_device(client, [])  # an older client: no term/1
        try:
            from starlette.websockets import WebSocketDisconnect
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect("/api/devices/pc-main/terminal/ws") as term:
                    term.receive_text()
            assert refused.value.code == 4401
            assert login(client).status_code == 303
            from agent_nexus.inbox_web import COOKIE
            cookie = {"Cookie": f"{COOKIE}={client.cookies.get(COOKIE)}"}  # the test client keeps Secure cookies off ws://
            # the cookie works from the console's own origin only
            with pytest.raises(WebSocketDisconnect) as foreign:
                with client.websocket_connect("/api/devices/pc-main/terminal/ws", headers={**cookie, "Origin": "https://evil.test"}) as term:
                    term.receive_text()
            assert foreign.value.code in (4401, 1008, 403)
            with client.websocket_connect("/api/devices/pc-main/terminal/ws", headers={**cookie, "Origin": ORIGIN}) as term:
                message = json.loads(term.receive_text())
                assert message["type"] == "error" and "0.3.0" in message["error"]
            assert client.get("/api/devices", headers={"Origin": ORIGIN}).json()["devices"][0]["terminal"] is False
            assert client.get("/api/devices/pc-main/terminal").status_code == 409
        finally:
            ws.__exit__(None, None, None)


# --------------------------------------------------------------------------- owner token for `anx term`

def test_token_api_issues_an_owner_bearer_token(tmp_path, monkeypatch):
    with TestClient(build_cloud_app(oauth_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        assert client.post("/api/auth/token", data={"password": PASSWORD}).status_code == 415
        assert client.post("/api/auth/token", json={"password": "nope"}).status_code == 401
        assert client.post("/api/auth/token", json={"password": PASSWORD},
                           headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        issued = client.post("/api/auth/token", json={"password": PASSWORD, "remember": True})
        assert issued.status_code == 200 and issued.json()["expires_in"] == 30 * 86400
        token = issued.json()["access_token"]
        client.cookies.clear()
        assert client.get("/api/devices", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        for _ in range(8):
            client.post("/api/auth/token", json={"password": "nope"})
        assert client.post("/api/auth/token", json={"password": PASSWORD}).status_code == 429


def test_cli_gateway_origin_rules(tmp_path, monkeypatch):
    from agent_nexus.term_cli import TermCliError, gateway_origin, _pick_device

    monkeypatch.delenv("ANX_GATEWAY", raising=False)
    assert gateway_origin(tmp_path, "wss://hub.example.test") == "https://hub.example.test"
    assert gateway_origin(tmp_path, "hub.example.test") == "https://hub.example.test"
    assert gateway_origin(tmp_path, "http://127.0.0.1:8443") == "http://127.0.0.1:8443"
    with pytest.raises(TermCliError):
        gateway_origin(tmp_path, "http://hub.example.test")
    with pytest.raises(TermCliError):
        gateway_origin(tmp_path, None)
    devices = [{"device_id": "a", "display_name": "A", "online": True, "terminal": True},
               {"device_id": "b", "display_name": "B", "online": True, "terminal": False},
               {"device_id": "c", "display_name": "C", "online": False, "terminal": True}]
    assert _pick_device(devices, "A")["device_id"] == "a"
    for wanted in ("b", "c", "zzz"):
        with pytest.raises(TermCliError):
            _pick_device(devices, wanted)


def test_info_never_waits_for_the_cli_scan(monkeypatch):
    """Opening a terminal asked for the CLI list, and the ~30 ``--version`` probes took seconds."""
    release = threading.Event()
    scans = []

    def slow_scan():
        scans.append(1)
        release.wait(5)
        return [{"id": "git", "name": "Git", "path": "/usr/bin/git", "version": "2.45"}]

    monkeypatch.setattr(terminal, "detect_clis", slow_scan)
    monkeypatch.setattr(terminal, "detect_shells", lambda *_: [terminal.Shell("sh", "sh", ["/bin/sh"])])
    terms = terminal.Terminals(home="/tmp")

    async def run():
        started = time.monotonic()
        first = await terms.info({})
        assert time.monotonic() - started < 1 and first["clis"] == [] and first["clis_scanning"]
        scanning = terms._clis_task
        again = await terms.info({})  # still scanning: no second scan
        assert again["clis_scanning"] and terms._clis_task is scanning
        release.set()
        await terms._clis_task
        assert scans == [1]
        done = await terms.info({})
        assert done["clis"][0]["id"] == "git" and not done["clis_scanning"]
        terms._clis = (time.monotonic() - 601, done["clis"])  # stale: rescanned behind the answer
        stale = await terms.info({})
        assert stale["clis"][0]["id"] == "git" and stale["clis_scanning"]
        await terms._clis_task
        assert scans == [1, 1]
        refreshed = await terms.info({"refresh": True})  # 刷新 waits for a fresh scan
        assert refreshed["clis"] and scans == [1, 1, 1]

    asyncio.run(run())


def test_warm_scans_ahead():
    terms = terminal.Terminals(home="/tmp")
    calls = []
    terms.shells = lambda: _done(calls.append("shells"))
    terms._scan_clis = lambda: calls.append("clis")

    async def run():
        await terms.warm()

    asyncio.run(run())
    assert calls == ["shells", "clis"]


async def _done(_value=None):
    return []


# --------------------------------------------------------------------------- latency (term/2)

class RecordingPty:
    def __init__(self):
        self.written: list[bytes] = []

    async def write(self, data):
        self.written.append(data)


def _terminals_with_session():
    terms = terminal.Terminals()
    session = terminal._Session(sid="s1", shell=terminal.Shell("sh", "sh", ["/bin/sh"]), pty=RecordingPty())
    terms.sessions["s1"] = session
    return terms, session


def test_numbered_writes_go_in_in_order_and_once():
    async def scenario():
        terms, session = _terminals_with_session()
        # sent without waiting for each other: they may run in any order on the device
        calls = [terms.write({"sid": "s1", "data": B64(ch.encode()), "seq": n}) for n, ch in enumerate("abcdef")]
        results = await asyncio.gather(*reversed(calls))
        assert all(result["ok"] for result in results)
        assert b"".join(session.pty.written) == b"abcdef"
        again = await terms.write({"sid": "s1", "data": B64(b"c"), "seq": 2})  # a duplicate
        assert again.get("duplicate") and b"".join(session.pty.written) == b"abcdef"
        await terms.write({"sid": "s1", "data": B64(b"!")})  # unnumbered (term/1 gateways) still works
        assert b"".join(session.pty.written) == b"abcdef!"

    asyncio.run(scenario())


def test_a_second_waiting_read_does_not_answer_empty():
    async def scenario():
        terms, session = _terminals_with_session()
        first = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        second = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        await asyncio.sleep(0.05)
        session.buffer += b"one"
        session.event.set()
        assert base64.b64decode((await first)["data"]) == b"one"
        await asyncio.sleep(0.05)
        assert not second.done(), "the other read keeps waiting for output"
        session.buffer += b"two"
        session.event.set()
        assert base64.b64decode((await second)["data"]) == b"two"

    asyncio.run(scenario())


class SlowDevice(FakeDevice):
    """A device a long way off: every answer takes ROUND_TRIP."""
    ROUND_TRIP = 0.3

    def answer(self, message):
        time.sleep(self.ROUND_TRIP / 2)  # the call's way there
        if message["method"] == "term_read":
            for _ in range(200):  # a long poll: answers as soon as there is output
                if self.output or self.exited:
                    break
                time.sleep(0.005)
            message = {**message, "params": {**message.get("params", {})}}
        super().answer(message)


def test_keystrokes_echo_in_about_one_round_trip_through_the_gateway(tmp_path, monkeypatch):
    """Before: each key waited for the previous write's answer, and its echo for the next poll."""
    with TestClient(build_cloud_app(bearer_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
        ws = connect_device(client, ["term/1", "term/2"])
        device = SlowDevice(ws)
        device.output.clear()
        device.thread.start()
        try:
            with client.websocket_connect("/api/devices/pc-main/terminal/ws?shell=bash&cols=90&rows=20", headers=auth) as term:
                assert json.loads(term.receive_text())["type"] == "ready"
                time.sleep(0.5)  # both polls wait on the device
                started = time.monotonic()
                for ch in "abcde":
                    term.send_bytes(ch.encode())
                    time.sleep(0.02)
                echoed = b""
                while echoed.count(b"echo:") < 5 and b"e" not in echoed.split(b"echo:")[-1]:
                    echoed += term.receive_bytes()
                elapsed = time.monotonic() - started
                assert elapsed < 3 * SlowDevice.ROUND_TRIP, f"five keys took {elapsed:.2f}s"
                term.send_bytes(b"exit\r")
                while True:
                    message = term.receive()
                    if message.get("text") and json.loads(message["text"]).get("type") == "exit":
                        break
            writes = [params for method, params in device.calls if method == "term_write"]
            assert [w.get("seq") for w in writes] == list(range(len(writes)))
            assert b"".join(base64.b64decode(w["data"]) for w in writes).startswith(b"abcde")
        finally:
            ws.__exit__(None, None, None)


def test_output_goes_to_the_oldest_waiting_read():
    """A read that arrives with the output must not take it ahead of one that waits already: the gateway
    forwards the answers in the order it asked, so that would reorder the output or hold it back."""
    async def scenario():
        terms, session = _terminals_with_session()
        older = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        await asyncio.sleep(0.05)
        # in one go: output arrives and a newer read starts (same loop iteration on the device)
        session.buffer += b"B"
        session.event.set()
        newer = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        assert base64.b64decode((await older)["data"]) == b"B"
        await asyncio.sleep(0.05)
        assert not newer.done()
        session.buffer += b"C"
        session.event.set()
        assert base64.b64decode((await newer)["data"]) == b"C"
        # on exit the oldest read reports it
        first = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        second = asyncio.create_task(terms.read({"sid": "s1", "wait": 2}))
        await asyncio.sleep(0.02)
        session.buffer += b"bye"
        session.exited, session.exit_code = True, 0
        session.event.set()
        result = await first
        assert base64.b64decode(result["data"]) == b"bye" and result.get("exited")
        assert (await second).get("data") == ""

    asyncio.run(scenario())


def test_resizes_are_coalesced_one_at_a_time():
    from agent_nexus.terminal_bridge import _Resizer

    class Peer:
        def __init__(self):
            self.calls, self.running = [], 0

        async def call(self, method, params):
            self.running += 1
            assert self.running == 1, "one resize at a time"
            await asyncio.sleep(0.05)
            self.calls.append((params["cols"], params["rows"]))
            self.running -= 1
            return {"ok": True}

    async def scenario():
        peer = Peer()
        resizer = _Resizer(peer, "s1")
        for size in [(100, 30), (101, 30), (102, 31), (120, 40)]:
            resizer.want(size)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert peer.calls[0] == (100, 30) and peer.calls[-1] == (120, 40) and len(peer.calls) <= 2

    asyncio.run(scenario())
