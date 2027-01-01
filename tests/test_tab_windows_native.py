"""Real windows of remote tabs (desktop/src-tauri/src/tab_windows.rs with ui/tab-window.js): opened, torn, merged.

Set ANX_NATIVE_VIEWER_FIXTURE to the built console_lifecycle example. Nobody sees the windows: on Windows they live on
a private, never-selected desktop, on macOS under the desktop's own picture (ANX_NATIVE_VIEWER_SHOWN=1 shows them). The
pointer is played by the fixture -- the real one is
neither read nor moved -- and every device, shell byte and pixel is synthetic. The terminal sessions are the core's
own (agent_nexus/term_sessions.py), so a tab that moves really takes its running shell along.

The picture of a desktop is the app's own (desktop/picture): that test looks at the windows as the system composes
them. ANX_FFMPEG: the folder with FFmpeg's libraries (Windows).
"""
import asyncio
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
def fixture_app(origin, d):
    binary = Path(os.environ["ANX_NATIVE_VIEWER_FIXTURE"]).resolve(strict=True)
    command = list(map(str, (binary, origin, d / "webview", d / "control", d / "status")))
    if sys.platform != "win32" or os.getenv("ANX_NATIVE_VIEWER_SHOWN"):
        process = subprocess.Popen(command, cwd=d, env={**os.environ, "ANX_FIXTURE_UNSEEN": "" if os.getenv("ANX_NATIVE_VIEWER_SHOWN") else "1"})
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
        #: how long a desktop takes to answer
        self.delay = 0.
        #: the apps' sockets for the pictures (agent_nexus/desktop_video.py): sid -> how many were sent
        self.pictures: dict[str, int] = {}
        self.proof: dict = {}
        self.errors: list[str] = []
        self.app = Starlette(routes=[WebSocketRoute("/api/remote/devices/{id}/{kind}/ws", self.ws),
                                     WebSocketRoute("/desktop/video", self.video),
                                     Route("/{path:path}", self.http, methods=["GET", "POST"])])

    async def http(self, req):
        from starlette.responses import FileResponse, JSONResponse, Response
        path = req.url.path
        if path == "/proof":
            note = await req.json()
            self.proof[note["name"]] = note["value"]
            return JSONResponse({})
        if path.startswith("/api/"):
            devices = [dict(device_id=i, display_name=i.title(), terminal=True, desktop=True, online=True, os_family="windows") for i in ("alpha", "beta", "gamma", "delta", "zeta")]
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

    async def video(self, sock):
        """What the core sends the app: H.264, red on the left and blue on the right, 20 pictures a second."""
        from agent_nexus import desktop_video
        sid = sock.query_params["sid"]
        if sid not in {view.get("picture") for view in self.desktops}:
            self.errors.append("pictures asked for without a session")
            return
        await sock.accept()
        data, clip = (ROOT / "desktop/picture/testdata/h264.bin").read_bytes(), []
        while data:
            size = struct.unpack_from(">I", data)[0]
            clip.append(data[4:4 + size])
            data = data[4 + size:]
        asked = asyncio.ensure_future(sock.receive())
        with contextlib.suppress(Exception):  # the app closed it while a picture was on its way
            self.pictures[sid] = 0
            while not (asked.done() and asked.result()["type"] == "websocket.disconnect"):
                if asked.done():
                    asked = asyncio.ensure_future(sock.receive())
                number = self.pictures[sid]
                await sock.send_bytes(desktop_video.pack(number + 1, 0, 256, 144, clip[number % len(clip)], key=number % len(clip) == 0, reset=False))
                self.pictures[sid] += 1
                await asyncio.sleep(.05)
        asked.cancel()
        del self.pictures[sid]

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
        """RFB 3.8, no security, one 32x24 square; "gamma" and "zeta" have two monitors (the extension of
        agent_nexus/vnc.py); "delta" and "zeta" send video, which is not in this stream (``video``). Never a real desktop."""
        await asyncio.sleep(self.delay)
        await sock.accept(subprotocol="binary")
        two = sock.path_params["id"] in ("gamma", "zeta")
        video = sock.path_params["id"] in ("delta", "zeta")
        view = {"device": sock.path_params["id"], "screen": int(sock.query_params.get("screen", 0))}
        if "picture" in sock.query_params:
            view["picture"] = sock.query_params["picture"]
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
            await sock.send_bytes(struct.pack(">HH", *((256, 144) if video else (32, 24))) + bytes.fromhex("20180001 00ff00ff00ff 000810000000") + struct.pack(">I", 4) + b"test")
            if not video:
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
                    body = await take({0: 19, 3: 9, 4: 7, 5: 5, 6: 7, 150: 9}[kind])
                    if kind == 5:
                        view["pointer"] = struct.unpack(">BHH", body)  # the buttons, and where on the screen
        finally:
            self.desktops.remove(view)

    def views(self):
        return sorted((v["device"], v["screen"]) for v in self.desktops)


class Host(Devices):
    """The desktops are real sessions: this computer's encoders on the one side (agent_nexus/vnc.py), the core's part on
    the other (remote.DesktopSession, desktop_video.py). Only what there is to see is made up: red and blue, and a
    square that moves."""

    def __init__(self, monkeypatch):
        super().__init__()
        from PIL import Image

        from agent_nexus import desktop_clipboard, gamepad, sound, vnc, volume

        class Screen:
            left, top, width, height, n = 0, 0, 640, 360, 0

            def grab_raw(self):
                row = bytes((40, 30, 200, 255)) * 320 + bytes((200, 60, 30, 255)) * 320
                picture, self.n = bytearray(row * 360), self.n + 1
                for y in range(20, 50):
                    at = (y * 640 + self.n * 4 % 600) * 4
                    picture[at:at + 120] = bytes((255, 255, 255, 255)) * 30
                return bytes(picture), (640, 360)

            def cursor(self, known=None):
                return (7, None, None) if known == 7 else (7, (1, 0), Image.new("RGBA", (4, 2), (255, 255, 255, 255)))

            def close(self):
                pass

        monitor = {"index": 0, "name": "Display", "width": 640, "height": 360, "left": 0, "top": 0, "primary": True, "scale": 1.0}
        for module, name, value in ((vnc, "Screen", Screen), (vnc, "make_input", lambda screen: None), (vnc, "list_screens", lambda platform=None: [dict(monitor)]),
                                    (desktop_clipboard, "open_clipboard", lambda platform=None: None), (sound, "available", lambda: False),
                                    (volume, "volume", lambda *_: None), (gamepad, "offered", lambda: "no")):
            monkeypatch.setattr(module, name, value)
        monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")
        self.cores = []

    async def desktop(self, sock):
        from types import SimpleNamespace

        from agent_nexus import remote, vnc
        from agent_nexus import remote_hub as rh

        async def serve(reader, writer):
            writer.write(rh.frame(rh.READY, {"service": "desktop"}))
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                await vnc.Session(reader, writer, "host").run()
        await sock.accept(subprotocol="binary")
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            async def connect(service, ticket, **_):
                return await asyncio.open_connection(*server.sockets[0].getsockname())
            path = SimpleNamespace(resume=False, relayed=False, label="test", relay_id="", target="host", open=connect)
            session = remote.DesktopSession(path, "", picture=remote.picture_sid(sock))
            self.cores.append(session)
            try:
                await session.run(sock)
            finally:
                self.cores.remove(session)

    async def video(self, sock):
        from agent_nexus import desktop_video
        await sock.accept()
        await desktop_video.answer(sock, self.cores)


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

    def colours(self, label, *points):
        """The window's colours at ``points`` (CSS pixels of its page), as the system shows it."""
        size = self.ask("[innerWidth, innerHeight]", label)
        self.command("look", label=label, points=[[x / size[0], y / size[1]] for x, y in points])
        return self.status()["look"]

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


@contextlib.contextmanager
def console(tmp_path, devices, app=fixture_app):
    """The fixture with its console window, on ``devices``."""
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(devices.app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        until(lambda: server.started, "fixture http")
        try:
            with app(origin, tmp_path):
                app = App(tmp_path, devices)
                until(lambda: app.status().get("windows") == 1, "main native window")
                yield app
        finally:
            server.should_exit = True
            thread.join(8)


def open_link(app, kind, device):
    app.js(f"window.open('#/{kind}/{device}?viewer=1&gateway=epoch', '{kind}-{device}', 'popup=yes,width=900,height=560')")


def launch(app, kind, device):
    """A link to ``device`` in the console; the label of the window it opened."""
    before = set(app.windows())
    open_link(app, kind, device)
    return until(lambda: next(iter(set(app.windows()) - before), None), f"{device}'s {kind}")


PLACES = """(() => { const s = document.querySelector('.desktop-screen').getBoundingClientRect(), c = document.querySelector('.desktop-screen canvas').getBoundingClientRect();
    const y = c.top + c.height / 2;
    return { left: [c.left + c.width / 4, y], right: [c.left + c.width * 3 / 4, y], beside: c.left - s.left > 8 ? [s.left + 3, y] : [c.left + c.width / 2, s.top + 3] }; })()"""


def near(colour, want, by=6):
    return all(abs(a - b) <= by for a, b in zip(colour, want))


def red_and_blue(app, label):
    """The two colours of the pictures here as a page shows them on this display, which may have fewer than sRGB."""
    app.js("""document.body.insertAdjacentHTML('beforeend', ['200 30 40', '30 60 200'].map((c, i) =>
        `<i class="swatch" style="position:fixed;z-index:99;left:${100 + 40 * i}px;top:300px;width:30px;height:30px;background:rgb(${c})"></i>`).join(''))""", label)
    colours = until(lambda: (c if abs((c := app.colours(label, (115, 315), (155, 315)) or [(0, 0, 0)] * 2)[0][0] - 200) < 30 else None), "the page's colours")
    app.js("document.querySelectorAll('.swatch').forEach((e) => e.remove())", label)
    return colours


@pytest.mark.skipif(not os.getenv("ANX_NATIVE_VIEWER_FIXTURE"), reason="set ANX_NATIVE_VIEWER_FIXTURE to the console_lifecycle example")
def test_a_desktops_picture_is_the_apps_and_goes_with_its_tab(tmp_path):
    devices = Devices()

    def shown(app, label):
        """Red and blue are where the page has the host's screen, and black beside it."""
        places = app.ask(PLACES, label)
        seen = app.colours(label, places["left"], places["right"], places["beside"])
        return seen and near(seen[0], red) and near(seen[1], blue) and near(seen[2], (0, 0, 0)) and seen

    with console(tmp_path, devices) as app:
        alpha = launch(app, "terminal", "alpha")
        app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", alpha)
        red, blue = red_and_blue(app, alpha)
        delta = launch(app, "desktop", "delta")
        assert app.ask("Boolean(window.__ANX_PICTURE__.decodes.h264)", delta), "this computer decodes H.264"
        app.js("window.addEventListener('anx:picture', (e) => { window.said = e.detail; })", delta)
        app.await_js("document.querySelector('.desktop-overlay')?.hidden", delta)
        until(lambda: shown(app, delta), "the picture is on the screen, behind the page")
        app.await_js("window.said?.drawn > 5 && window.said.codec === 'h264'", delta)
        assert len(devices.pictures) == 1

        # into the terminal's window: shown there beside the terminal, over nothing when the terminal is in front
        app.command("place", label=alpha, x=40, y=60)
        app.command("place", label=delta, x=40, y=400)
        until(lambda: shown(app, delta), "it keeps to its place in a smaller window")
        app.grab(delta, 0)
        ax, ay = app.bar_of(alpha)
        app.pointer(ax, ay, True)
        app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", alpha)
        app.pointer(ax, ay, False)
        until(lambda: app.tabs(alpha) == ["AlphaShell", "Delta远程桌面"] and delta not in app.windows(), "merged")
        until(lambda: shown(app, alpha), "the picture came along")
        until(lambda: len(devices.pictures) == 1, "one connection to it")
        app.js("document.querySelectorAll('.tw-tab')[0].dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }))", alpha)
        app.await_js("document.querySelector('.desktop-view').classList.contains('hidden')", alpha)
        until(lambda: not near(app.colours(alpha, (450, 200))[0], red, 40) and not near(app.colours(alpha, (450, 200))[0], blue, 40), "the terminal's own background")
        app.js("document.querySelectorAll('.tw-tab')[1].dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }))", alpha)
        until(lambda: shown(app, alpha), "and back")

        # torn out: the window has the picture before its page has a connection
        time.sleep(1.2)  # the window kept ready
        devices.delay = .6
        before = set(app.windows())
        x, y = app.grab(alpha, 1)
        torn = until(lambda: next(iter(set(app.windows()) - before), None), "the torn-off window")
        app.pointer(x + 150, y + 160, True)  # off the bar it came from, which would take it back
        seen = []
        while not devices.desktops and len(seen) < 60:
            app.command("look", label=torn, points=[[.3, .6], [.7, .6]])
            seen.append(app.status()["look"])
        app.pointer(x + 150, y + 160, False)
        until(lambda: app.tabs(alpha) == ["AlphaShell"], "the tab left its window")
        until(lambda: shown(app, torn), "the picture in the new window")
        drawn = [look for look in seen if look[0][3] == 255]
        assert all(near(left, red) and near(right, blue) for left, right in drawn) and len(drawn) > 2, seen
        until(lambda: len(devices.pictures) == 1, "still one connection")
        app.command("close", label=torn)
        until(lambda: not devices.pictures and not devices.desktops, "closed with its window")

        # one of two monitors torn out: both windows have a picture all the while
        devices.delay = 0
        zeta = launch(app, "desktop", "zeta")
        until(lambda: app.tabs(zeta) == ["Zeta屏幕 1", "Zeta屏幕 2"] and shown(app, zeta), "a desktop with two monitors")
        app.command("place", label=zeta, x=700, y=60)
        until(lambda: shown(app, zeta), "its place")
        time.sleep(1.2)
        devices.delay = .6
        before = set(app.windows())
        x, y = app.grab(zeta, 1)
        second = until(lambda: next(iter(set(app.windows()) - before), None), "the second monitor's window")
        app.pointer(x + 150, y + 200, True)
        seen = {zeta: [], second: []}
        while len(devices.desktops) < 2 and len(seen[zeta]) < 60:
            for label, looks in seen.items():
                app.command("look", label=label, points=[[.3, .6], [.7, .6]])
                looks.append(app.status()["look"])
        app.pointer(x + 150, y + 200, False)
        for looks in seen.values():
            bad = [look for look in looks if look[0][3] == 255 and not (near(look[0], red) and near(look[1], blue))]
            assert len(looks) > 2 and not bad, looks
        until(lambda: len(devices.pictures) == 2 and shown(app, zeta) and shown(app, second), "one monitor each")
        app.command("close", label=second)
        app.command("close", label=zeta)
        until(lambda: not devices.pictures and not devices.desktops, "closed with their windows")
        app.command("close", label=alpha)
        until(lambda: app.status().get("windows") == 1, "only the console is left")
        assert not devices.errors, devices.errors


@pytest.mark.skipif(not os.getenv("ANX_NATIVE_VIEWER_FIXTURE"), reason="set ANX_NATIVE_VIEWER_FIXTURE to the console_lifecycle example")
def test_what_a_real_host_sends_is_on_the_screen(tmp_path, monkeypatch):
    """From the host's encoder to the window's colours, in the best codec the two have."""
    devices = Host(monkeypatch)
    with console(tmp_path, devices) as app:
        delta = launch(app, "desktop", "delta")
        app.js("window.addEventListener('anx:picture', (e) => { window.said = e.detail; })", delta)
        app.await_js("document.querySelector('.desktop-overlay')?.hidden", delta)
        red, blue = red_and_blue(app, delta)

        def shown():
            places = app.ask(PLACES, delta)
            seen = app.colours(delta, places["left"], places["right"], places["beside"])
            return seen and near(seen[0], red) and near(seen[1], blue) and near(seen[2], (0, 0, 0))
        until(shown, "the host's picture")
        said = app.await_js("window.said?.drawn > 5 && window.said", delta)
        assert (said["width"], said["height"]) == (640, 360) and not said["error"] and not said["unfit"]
        decodes = app.ask("window.__ANX_PICTURE__.decodes", delta)
        from agent_nexus import vnc_h264
        best = next((codec for codec in ("av1", "hevc") if codec in vnc_h264.better_codecs() and decodes.get(codec) == "hardware"), "h264")
        app.await_js(f"window.said.codec === '{best}'", delta)
        app.command("close", label=delta)
        until(lambda: not devices.cores, "the session ends with its window")
        assert not devices.errors, devices.errors


@pytest.mark.skipif(not os.getenv("ANX_NATIVE_VIEWER_FIXTURE"), reason="set ANX_NATIVE_VIEWER_FIXTURE to the console_lifecycle example")
def test_tabs_move_between_real_windows(tmp_path):
    devices = Devices()
    with console(tmp_path, devices) as app:
        shells = devices.shells

        def opened(before, what):
            return until(lambda: next(iter(set(app.windows()) - before), None), what)

        # each link gets a window; the same link again goes back to it
        alpha = launch(app, "terminal", "alpha")
        app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", alpha)
        beta = launch(app, "terminal", "beta")
        app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", beta)
        open_link(app, "terminal", "alpha")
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
        desktop = launch(app, "desktop", "beta")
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
        gamma = launch(app, "desktop", "gamma")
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
