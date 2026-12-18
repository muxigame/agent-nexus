"""Isolated Edge, real shipped viewer, synthetic JPEG. No device, gateway or desktop."""
from __future__ import annotations

import io
import struct
from http import HTTPStatus
from threading import Thread
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright")
from PIL import Image  # noqa: E402
from playwright.sync_api import Error as PlaywrightError, sync_playwright  # noqa: E402

from websockets.sync.server import serve  # noqa: E402
from agent_nexus.desktop_preview import _PREFIX  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "agent_nexus" / "static"
API = "/api/remote/devices/test-pc/desktop/"
WIDTH, HEIGHT = 1280, 720


def picture():
    image = Image.new("RGB", (WIDTH, HEIGHT), "red")
    image.paste("blue", (WIDTH // 2, 0, WIDTH, HEIGHT))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=75)
    return buffer.getvalue()


def test_browser_single_frame():
    jpeg = picture()
    state = {"prepares": 0, "mode": "ok", "closed": 0}
    sessions, errors = [], []

    def handle(route):
        url = route.request.url
        if not url.startswith(origin + "/"):
            return route.abort()
        if url == origin + "/":
            return route.continue_()
        if url == origin + API + "prepare?preview=1":
            assert route.request.method == "POST"
            assert route.request.headers.get("x-anx-gateway") == "epoch"
            assert route.request.headers.get("x-anx") == "1"
            state["prepares"] += 1
            return route.fulfill(json={"device_id": "test-pc",
                                      "gateway_id": "changed" if state["mode"] == "switch" else "epoch"})
        path = (STATIC / urlsplit(url).path.lstrip("/")).resolve()
        if STATIC in path.parents and path.suffix == ".js":
            return route.fulfill(path=path, content_type="text/javascript")
        return route.abort()

    def index(connection, request):
        if request.path == "/":
            response = connection.respond(HTTPStatus.OK, "<link rel='icon' href='data:,'><button id='load'>preview</button>")
            del response.headers["Content-Type"]
            response.headers["Content-Type"] = "text/html"
            return response

    def socket(ws):
        assert ws.request.path == API + "ws?preview=1&gateway_id=epoch"
        out = bytearray()
        sessions.append(out)
        mode = state["mode"]

        def answer(data):
            out.extend(data)
            if len(out) == 12:
                ws.send(b"\x01\x01")
            elif len(out) == 13:
                ws.send(bytes(4))
            elif len(out) == 14:
                size = (65535, HEIGHT) if mode == "oversize" else (WIDTH, HEIGHT)
                ws.send(struct.pack(">HH", *size) + _PREFIX[18:34] + struct.pack(">I", 1) + b"x")
            elif len(out) == len(_PREFIX) + 4 and mode not in ("hang", "abort"):
                data = jpeg
                if mode == "mismatch":
                    data = data.replace(struct.pack(">HH", HEIGHT, WIDTH), struct.pack(">HH", HEIGHT, 65535), 1)
                assert len(data) < 16384
                fbu = struct.pack(">BBHHHHHi", 0, 0, 1, 0, 0, WIDTH, HEIGHT, 7)
                payload = fbu + bytes([0x90, 128 | (len(data) & 127), len(data) >> 7]) + data
                for part in [payload[:1], payload[1:10], payload[10:31], payload[31:]]:
                    ws.send(part)

        try:
            ws.send(b"RFB 003.008\n")
            for message in ws:
                answer(message)
        finally:
            state["closed"] += 1

    # Browser's real binary WebSocket. Playwright's WS shim doesn't expose
    # every native prototype property that noVNC requires.
    with serve(socket, "127.0.0.1", 0, subprotocols=["binary"], process_request=index) as server, sync_playwright() as p:
        origin = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Microsoft Edge is unavailable: {exc}")
        try:
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", handle)
            page.goto(origin)
            page.evaluate("""async () => {
              const {loadDesktopPreview} = await import("/local/device-preview.js");
              const device = {device_id:"test-pc", online:true, desktop:true};
              window.start = async (changes={}) => {
                window.controller = new AbortController();
                try {
                  const image = await loadDesktopPreview({...device, ...changes}, {
                    gatewayId:"epoch", signal:controller.signal });
                  const ctx = image.getContext("2d");
                  return [image.width, image.height, ctx.getImageData(15,15,1,1).data[0],
                    ctx.getImageData(825,15,1,1).data[2], image.isConnected];
                } catch(e) { return e.name; }
              };
              document.querySelector("button").onclick = () => { window.result = start() };
            }""")
            for changes in [{"online": False}, {"desktop": False}, {"self": True}, {"revoked": True},
                            {"desktop_mac_permissions": {"screen": False}}]:
                assert page.evaluate("(d) => start(d)", changes) == "Error"
            assert not state["prepares"] and not sessions
            page.click("#load")
            result = page.evaluate("result")
            assert result[:2] == [960, 540] and min(result[2:4]) > 240 and not result[4], (result, sessions, errors)
            expected = _PREFIX + struct.pack(">HH", WIDTH, HEIGHT)
            assert sessions == [expected]
            assert page.evaluate("() => [localStorage.length,sessionStorage.length,document.querySelectorAll('canvas').length]") == [0, 0, 0]
            state["mode"] = "switch"
            assert page.evaluate("start()") == "Error" and len(sessions) == 1
            for mode in ("oversize", "mismatch"):
                state["mode"] = mode
                assert page.evaluate("start()") == "Error"
            assert sessions[1] == _PREFIX[:14] and sessions[2] == expected
            state["mode"] = "abort"
            page.click("#load")
            for _ in range(100):
                page.wait_for_timeout(15)
                if len(sessions) == 4 and sessions[-1] == expected:
                    break
            assert len(sessions) == 4 and sessions[-1] == expected
            page.evaluate("controller.abort()")
            assert page.evaluate("result") == "AbortError"
            state["mode"] = "hang"
            page.evaluate("""() => {
              const orig = window.setTimeout;
              window.setTimeout = (fn,t,...rest) => orig(fn,t===12000 ? 600 : t,...rest);
            }""")
            assert page.evaluate("start()") == "Error"
            for _ in range(100):
                page.wait_for_timeout(15)
                if state["closed"] == 5:
                    break
            assert len(sessions) == state["closed"] == 5 and sessions[-1] == expected
            assert not errors
        finally:
            browser.close()
            server.shutdown()
