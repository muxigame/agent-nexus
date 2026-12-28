"""Real windows of remote tabs (desktop/src-tauri/src/tab_windows.rs with ui/tab-window.js): opened, torn, merged.

Set ANX_NATIVE_VIEWER_FIXTURE to the built console_lifecycle example. On Windows the windows live on a private,
never-selected desktop; on macOS they show for a few seconds. The pointer is played by the fixture -- the real one is
neither read nor moved -- and every device, shell byte and pixel is synthetic. The terminal sessions are the core's
own (agent_nexus/term_sessions.py), so a tab that moves really takes its running shell along.
"""
import contextlib
import ctypes
import json
import mimetypes
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "agent_nexus/static"
MAC = sys.platform == "darwin"


def until(f, desc, timeout=8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := f():
            return result
        time.sleep(.03)
    raise AssertionError("timed out: " + desc)


@contextlib.contextmanager
def fixture_app(binary, origin, d):
    command = list(map(str, (binary, origin, d / "webview", d / "control", d / "status")))
    if sys.platform != "win32":
        process = subprocess.Popen(command, cwd=d)
        try:
            yield
        finally:
            (d / "control").write_text('{"id":999999,"action":"exit"}')
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
        return
    import win32event
    import win32process

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    u.CreateDesktopW.restype = ctypes.c_void_p
    u.CloseDesktop.argtypes = [ctypes.c_void_p]
    name = "AnxViewerTest-" + uuid.uuid4().hex
    hdesk = u.CreateDesktopW(name, None, None, 0, 0x1ff, None)
    if not hdesk:
        raise ctypes.WinError(ctypes.get_last_error())
    pi = None
    try:
        si = win32process.STARTUPINFO()
        si.lpDesktop = name  # no SwitchDesktop, input injection or real screen capture
        pi = win32process.CreateProcess(str(binary), subprocess.list2cmdline(command), None, None, False, 0, None, str(d), si)
        yield
    finally:
        if pi:
            (d / "control").write_text('{"id":999999,"action":"exit"}')
            if win32event.WaitForSingleObject(pi[0], 10000) == 258:
                win32process.TerminateProcess(pi[0], 1)
                win32event.WaitForSingleObject(pi[0], 5000)
            pi[0].Close()
            pi[1].Close()
        u.CloseDesktop(hdesk)


class Devices:
    """The synthetic core: two devices, their shells (behind real terminal sessions) and their desktops."""

    def __init__(self):
        from starlette.applications import Starlette
        from starlette.routing import Route, WebSocketRoute

        from agent_nexus.term_sessions import TerminalSessions

        self.sessions = TerminalSessions()
        self.shells: list[dict] = []
        self.desktops: list[dict] = []
        self.proof: dict = {}
        self.errors: list[str] = []
        self.app = Starlette(routes=[WebSocketRoute("/api/remote/devices/{id}/{kind}/ws", self.ws),
                                     Route("/{path:path}", self.http, methods=["GET", "POST"])])

    async def http(self, req):
        from starlette.responses import FileResponse, JSONResponse, Response
        path = req.url.path
        if path == "/proof":
            note = await req.json()
            self.proof[note["name"]] = note["value"]
            return JSONResponse({})
        if path.startswith("/api/"):
            devices = [dict(device_id=i, display_name=i.title(), terminal=True, desktop=True, online=True, os_family="windows") for i in ("alpha", "beta", "gamma")]
            if path.endswith("/desktop/prepare"):
                return JSONResponse({"route": "synthetic", "relayed": False})
            if path.endswith("/terminal"):
                return JSONResponse({"shells": [{"id": "sh", "name": "Shell", "default": True}], "clis": []})
            return JSONResponse({"/api/cloud": {"state": "connected", "hub": "https://fixture.invalid", "agent_id": "self"},
                                 "/api/devices": {"devices": devices, "gateway_id": "epoch", "lock": {"locked": False}, "remote": True},
                                 "/api/plugins": {"plugins": []}, "/api/services": {"manager": {}}, "/api/projects": {"projects": []}}.get(path, {}))
        f = (STATIC / (path.lstrip("/") or "index.html")).resolve()
        if STATIC in f.parents and f.is_file():
            return FileResponse(f, media_type="text/javascript" if f.suffix == ".js" else mimetypes.guess_type(f)[0])
        return Response(status_code=404)

    async def ws(self, sock):
        try:
            await (self.terminal(sock) if sock.path_params["kind"] == "terminal" else self.desktop(sock))
        except Exception as exc:  # noqa: BLE001
            if "Disconnect" not in type(exc).__name__:
                self.errors.append(repr(exc))

    async def terminal(self, sock):
        await sock.accept()
        device, taken = sock.path_params["id"], sock.query_params.get("session")
        if taken:
            session = self.sessions.get(taken, device)
            if session is None:
                await sock.send_json({"type": "gone"})
                await sock.close()
                return
            await session.attach(sock)
            return
        shell = {"device": device, "typed": "", "open": True, "sizes": []}
        self.shells.append(shell)
        session = self.sessions.open(device, cols=sock.query_params["cols"], rows=sock.query_params["rows"])

        async def bridge(local):
            await local.send_text(json.dumps({"type": "ready", "shell": {"id": "sh", "name": "Shell"}}))
            await local.send_bytes(f"shell {len(self.shells)} on {device}\r\n".encode())
            while (message := await local.receive())["type"] != "websocket.disconnect":
                if message.get("bytes"):
                    shell["typed"] += message["bytes"].decode()
                    await local.send_bytes(message["bytes"])
                elif message.get("text"):
                    shell["sizes"].append(json.loads(message["text"]))
            shell["open"] = False
        session.start(bridge)
        await session.attach(sock)

    async def desktop(self, sock):
        """RFB 3.8, no security, one 32x24 square; "gamma" has two monitors (the extension of agent_nexus/vnc.py).
        Never a real desktop."""
        await sock.accept(subprotocol="binary")
        two = sock.path_params["id"] == "gamma"
        view = {"device": sock.path_params["id"], "screen": int(sock.query_params.get("screen", 0))}
        self.desktops.append(view)
        try:
            buf = b""

            async def take(n):
                nonlocal buf
                while len(buf) < n:
                    buf += await sock.receive_bytes()
                result, buf = buf[:n], buf[n:]
                return result

            async def tell(message):
                body = json.dumps(message).encode()
                await sock.send_bytes(b"\xfb\0\0\0" + struct.pack(">I", len(body)) + body)

            async def screens():
                await tell({"t": "screens", "current": view["screen"], "screens": [
                    {"index": i, "name": f"Display {i + 1}", "width": 32, "height": 24, "left": 32 * i, "top": 0, "primary": i == 0} for i in range(2)]})
            await sock.send_bytes(b"RFB 003.008\n")
            await take(12)
            await sock.send_bytes(b"\x01\x01")
            await take(1)
            await sock.send_bytes(bytes(4))
            await take(1)
            await sock.send_bytes(struct.pack(">HH", 32, 24) + bytes.fromhex("20180001 00ff00ff00ff 000810000000") + struct.pack(">I", 4) + b"test")
            await sock.send_bytes(struct.pack(">BBHHHHHi", 0, 0, 1, 0, 0, 32, 24, 0) + bytes([220, 90, 60, 0]) * 32 * 24)
            while True:
                kind = (await take(1))[0]
                if kind == 2:
                    count = struct.unpack(">xH", await take(3))[0]
                    await take(4 * count)
                    if two and "said" not in view:
                        view["said"] = True
                        await tell({"t": "hello", "v": 1, "features": ["screens"], "host_os": "windows"})
                        await screens()
                elif kind == 251:
                    message = json.loads(await take(struct.unpack(">3xI", await take(7))[0]))
                    if message.get("t") == "screen":
                        view["screen"] = message["index"]
                        await screens()
                elif kind == 248:
                    await take(struct.unpack(">3xIB", await take(8))[1])
                else:
                    await take({0: 19, 3: 9, 4: 7, 5: 5, 6: 7, 150: 9}[kind])
        finally:
            self.desktops.remove(view)

    def views(self):
        return sorted((v["device"], v["screen"]) for v in self.desktops)


class App:
    """The fixture: its control file, its windows, and the pointer it plays."""

    def __init__(self, d, devices):
        self.d, self.devices, self.seq = d, devices, 0

    def status(self):
        """The fixture's last report; Windows refuses the file for a moment while it is being replaced."""
        end = time.monotonic() + 1
        while time.monotonic() < end:
            with contextlib.suppress(FileNotFoundError, ValueError, PermissionError):
                return json.loads((self.d / "status").read_text(encoding="utf-8"))
            time.sleep(.005)
        return {}

    def command(self, action, **kw):
        self.seq += 1
        temp = self.d / "next.json"
        temp.write_text(json.dumps({"id": self.seq, "action": action, **kw}))
        until(lambda: _replaced(temp, self.d / "control"), "control file")
        done = until(lambda: (s if (s := self.status()).get("last_command") == self.seq else None), action)
        assert not done["error"], done

    def js(self, script, label=None):
        self.command("eval", script=script, **({"label": label} if label else {}))

    def ask(self, expr, label=None):
        name = f"p{self.seq + 1}"
        self.js(f"Promise.resolve({expr}).then(value => fetch('/proof',{{method:'POST',body:JSON.stringify({{name:'{name}',value:value===undefined?null:value}})}}))", label)
        until(lambda: name in self.devices.proof, expr)
        return self.devices.proof[name]

    def await_js(self, expr, label=None):
        return until(lambda: self.ask(expr, label), expr)

    def windows(self):
        """label -> { x, y, width, height } in the pointer's units, for the windows that are shown"""
        out = {}
        for w in self.status().get("tab_windows", []):
            if w["visible"]:
                unit = w["scale"] if MAC else 1
                out[w["label"]] = {**w, **{k: w[k] / unit for k in ("x", "y", "width", "height")}}
        return out

    def pointer(self, x, y, down):
        self.command("pointer", x=x, y=y, down=down)

    def tabs(self, label):
        return self.ask("[...document.querySelectorAll('.tw-tab:not(.ghost) .tw-text')].map(t => t.textContent)", label)

    def screen(self, label):
        return self.ask("[...document.querySelectorAll('.tw-view:not(.hidden) .xterm-rows > div')].map(r => r.textContent.trimEnd()).join('\\n').trimEnd()", label)

    def grab(self, label, index):
        """Press on a tab and pull it below the bar; where the played pointer is on the screen."""
        place = self.ask(f"(() => {{ const b = document.querySelectorAll('.tw-tab')[{index}].getBoundingClientRect(); return [b.left + 40, b.top + 15, devicePixelRatio]; }})()", label)
        w = self.windows()[label]
        unit = place[2] / w["scale"] if MAC else place[2]
        x, y = w["x"] + place[0] * unit, w["y"] + place[1] * unit
        self.pointer(x, y, True)
        self.js(f"""(() => {{ const tab = document.querySelectorAll('.tw-tab')[{index}], [x, y] = {json.dumps(place[:2])};
            const fire = (target, type, dy) => target.dispatchEvent(new PointerEvent(type, {{ bubbles: true, pointerId: 7, pointerType: 'mouse', button: 0, buttons: 1, clientX: x, clientY: y + dy }}));
            fire(tab, 'pointerdown', 0); const strip = document.querySelector('.tw-strip'); fire(strip, 'pointermove', 8); fire(strip, 'pointermove', 90); }})()""", label)
        return x, y

    def bar_of(self, label):
        """A place in the bar of ``label``'s window, right of its first tab, in the pointer's units"""
        at = self.ask("(() => { const b = document.querySelector('.tw-tab').getBoundingClientRect(); return [b.right - 20, b.top + 15, devicePixelRatio]; })()", label)
        w = self.windows()[label]
        unit = at[2] / w["scale"] if MAC else at[2]
        return w["x"] + at[0] * unit, w["y"] + at[1] * unit


def _replaced(source, target):
    try:
        source.replace(target)
        return True
    except PermissionError:
        return False


@pytest.mark.skipif(not os.getenv("ANX_NATIVE_VIEWER_FIXTURE"), reason="set ANX_NATIVE_VIEWER_FIXTURE to the console_lifecycle example")
def test_tabs_move_between_real_windows(tmp_path):
    import uvicorn

    binary = Path(os.environ["ANX_NATIVE_VIEWER_FIXTURE"]).resolve(strict=True)
    devices = Devices()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(devices.app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        until(lambda: server.started, "fixture http")
        try:
            with fixture_app(binary, origin, tmp_path):
                app = App(tmp_path, devices)
                until(lambda: app.status().get("windows") == 1, "main native window")
                shells = devices.shells

                def launch(kind, device):
                    before = set(app.windows())
                    app.js(f"window.open('#/{kind}/{device}?viewer=1&gateway=epoch', '{kind}-{device}', 'popup=yes,width=900,height=560')")
                    return before

                def opened(before, what):
                    return until(lambda: next(iter(set(app.windows()) - before), None), what)

                # each link gets a window; the same link again goes back to it
                alpha = opened(launch("terminal", "alpha"), "alpha's terminal")
                app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", alpha)
                beta = opened(launch("terminal", "beta"), "beta's terminal")
                app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", beta)
                launch("terminal", "alpha")
                time.sleep(.4)
                assert set(app.windows()) == {alpha, beta} and len(shells) == 2
                assert app.tabs(alpha) == ["AlphaShell"] and app.tabs(beta) == ["BetaShell"]
                # one centre line for everything in the bar, macOS's own buttons included
                middles = app.ask("""['.tw-icon', '.tw-text', '.tw-x', '.tw-add', '.tw-more', '.tw-status .pill', '.tw-view-right .tw-btn', '.winbar-cap svg'].map(s => {
                    const b = document.querySelector(s)?.getBoundingClientRect(); return b ? b.top + b.height / 2 : null; })""", alpha)
                lights = next(w["lights"] for w in app.status()["tab_windows"] if w["label"] == alpha)
                assert (lights is not None) == MAC and (middles[-1] is None) == MAC
                assert all(abs(m - 20) <= .5 for m in [*middles, lights] if m is not None), (middles, lights)

                app.command("place", label=alpha, x=40, y=60)  # side by side: a covered bar takes no tab
                app.command("place", label=beta, x=40, y=400)

                # a second shell, pulled out of the window: it becomes one, with the shell still running in it
                app.js("document.querySelector('.tw-add').click()", alpha)
                until(lambda: len(shells) == 3, "a second shell")
                app.await_js("document.querySelectorAll('.tw-tab[data-state=online]').length === 2", alpha)
                before = set(app.windows())
                x, y = app.grab(alpha, 1)
                torn = opened(before, "the torn-off window")
                until(lambda: app.tabs(alpha) == ["AlphaShell"], "the tab left its window")
                until(lambda: "shell 3 on alpha" in app.screen(torn), "everything printed so far, in the new window")
                assert len(shells) == 3 and all(s["open"] for s in shells), "no shell was restarted"
                app.pointer(x + 150, y + 160, True)
                here = until(lambda: (w if abs((w := app.windows()[torn])["x"] - (x + 150)) < 140 and abs(w["y"] - (y + 160)) < 60 else None), "the window follows the pointer")

                # held over another window's bar: a place opens there, and closes again when it leaves
                bx, by = app.bar_of(beta)
                app.pointer(bx, by, True)
                app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", beta)
                if not MAC:  # there it turns transparent instead
                    until(lambda: app.windows()[torn]["x"] < -5000, "the window makes way for the place in the bar")
                app.pointer(x + 150, y + 160, True)
                app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 0", beta)
                until(lambda: abs(app.windows()[torn]["x"] - here["x"]) < 3, "the window is back")

                # let go over the bar: the tab joins that window
                app.pointer(bx, by, True)
                app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", beta)
                app.pointer(bx, by, False)
                until(lambda: app.tabs(beta) == ["BetaShell", "AlphaShell"], "merged")
                until(lambda: torn not in app.windows(), "its window is gone")
                app.js("document.querySelector('.tw-view:not(.hidden) .term-keys button:nth-child(2)').click()", beta)
                until(lambda: shells[2]["typed"] == "\t", "the merged tab still types into the same shell")
                assert len(shells) == 3 and all(s["open"] for s in shells) and len(devices.sessions) == 3

                # a window's only tab takes the window along, and into another one
                app.command("place", label=alpha, x=40, y=60)  # in front of whatever else is on this screen
                desktop = opened(launch("desktop", "beta"), "beta's desktop")
                app.await_js("document.querySelector('.desktop-overlay')?.hidden", desktop)
                start = app.windows()[desktop]
                x, y = app.grab(desktop, 0)
                app.pointer(x + 60, y + 80, True)
                until(lambda: abs(app.windows()[desktop]["x"] - start["x"] - 60) < 3 and abs(app.windows()[desktop]["y"] - start["y"] - 80) < 3, "the window itself moves")
                ax, ay = app.bar_of(alpha)
                app.pointer(ax, ay, True)
                app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", alpha)
                app.pointer(ax, ay, False)
                until(lambda: app.tabs(alpha) == ["AlphaShell", "Beta远程桌面"], "a desktop beside a terminal")
                until(lambda: desktop not in app.windows() and devices.views() == [("beta", 0)], "one connection to it")
                app.await_js("document.querySelector('.desktop-overlay')?.hidden", alpha)

                # a host's monitors: a tab each on one connection; one pulled out has its own, and gives it up on the way back
                gamma = opened(launch("desktop", "gamma"), "gamma's desktop")
                until(lambda: app.tabs(gamma) == ["Gamma屏幕 1", "Gamma屏幕 2"], "a tab per monitor")
                assert devices.views() == [("beta", 0), ("gamma", 0)]
                app.command("place", label=gamma, x=700, y=60)
                before = set(app.windows())
                app.grab(gamma, 1)
                second = opened(before, "the second monitor's window")
                until(lambda: app.tabs(gamma) == ["Gamma屏幕 1"] and app.tabs(second) == ["Gamma屏幕 2"], "one monitor each")
                until(lambda: devices.views() == [("beta", 0), ("gamma", 0), ("gamma", 1)], "each window shows its own")
                gx, gy = app.bar_of(gamma)
                app.pointer(gx, gy, True)
                app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", gamma)
                app.pointer(gx, gy, False)
                until(lambda: app.tabs(gamma) == ["Gamma屏幕 1", "Gamma屏幕 2"] and second not in app.windows(), "both in one window again")
                until(lambda: devices.views() == [("beta", 0), ("gamma", 1)], "on one connection, showing the one that was dropped")
                app.command("close", label=gamma)
                until(lambda: devices.views() == [("beta", 0)], "gamma's window closed")

                # closing windows ends what was in them, and nothing else
                app.command("close", label=beta)
                until(lambda: [s["open"] for s in shells] == [True, False, False], "beta's window took both its shells")
                app.js("document.querySelectorAll('.tw-x')[1].click()", alpha)
                until(lambda: not devices.desktops and app.tabs(alpha) == ["AlphaShell"], "the desktop's tab closed")
                app.js("document.querySelector('.tw-x').click()", alpha)
                until(lambda: app.status().get("windows") == 1 and not any(s["open"] for s in shells), "only the console is left, no spare window either")
                assert len(devices.sessions) == 0 and not devices.errors, devices.errors
        finally:
            server.should_exit = True
            thread.join(8)
