"""Real Windows Tauri/WebView2 windows on a private, never-selected Win32 desktop.

Set ANX_NATIVE_VIEWER_FIXTURE to the built console_lifecycle example. All peers, shell
bytes and image pixels below are synthetic; the fixture never contacts an enrolled host.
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


def until(f, desc, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := f():
            return result
        time.sleep(.075)
    raise AssertionError("timed out: " + desc)


@contextlib.contextmanager
def private_shell(binary, origin, d):
    import win32event
    import win32process

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                 ctypes.c_ulong, ctypes.c_void_p]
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
        command = subprocess.list2cmdline(list(map(str, (binary, origin, d / "webview", d / "control", d / "status"))))
        pi = win32process.CreateProcess(str(binary), command, None, None, False, 0, None, str(d), si)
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


@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("ANX_NATIVE_VIEWER_FIXTURE"),
                    reason="set ANX_NATIVE_VIEWER_FIXTURE to the Windows console_lifecycle example")
def test_real_detached_viewers(tmp_path):
    import asyncio
    from collections import Counter

    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import FileResponse, JSONResponse, Response
    from starlette.routing import Route, WebSocketRoute
    from starlette.websockets import WebSocketDisconnect

    binary = Path(os.environ["ANX_NATIVE_VIEWER_FIXTURE"]).resolve(strict=True)
    devices = [dict(device_id=id, display_name=id.upper(), terminal=True, desktop=True, online=True)
               for id in ("alpha", "beta")]
    active, starts = Counter(), Counter()
    streams, echoed = {}, Counter()
    proof = {}
    errs = []

    async def http(req):
        path = req.url.path
        if path == "/next-frame":
            await streams["alpha", "desktop"].send_bytes(
                struct.pack(">BBHHHHHi", 0, 0, 1, 0, 0, 32, 24, 0) + bytes([0, 200, 0, 0])*32*24)
            return JSONResponse({})
        if path == "/proof":
            note = await req.json()
            proof[note["name"]] = note["value"]
            return JSONResponse({})
        if path.startswith("/api/"):
            catalog = {"devices": devices, "gateway_id": "fixture-epoch", "lock": {"locked": False}, "remote": True}
            data = {"/api/cloud": {"state": "connected", "hub": "https://fixture.invalid", "agent_id": "self"},
                    "/api/devices": catalog, "/api/plugins": {"plugins": []}, "/api/services": {"manager": {}},
                    "/api/projects": {"projects": []}}
            if path.endswith("/desktop/prepare"):
                assert req.headers["x-anx-gateway"] == "fixture-epoch"
                return JSONResponse({"route": "synthetic", "relayed": False})
            if path.endswith("/terminal"):
                return JSONResponse({"shells": [], "clis": []})
            return JSONResponse(data.get(path, {}))
        f = (STATIC / (path.lstrip("/") or "index.html")).resolve()
        if STATIC in f.parents and f.is_file():
            return FileResponse(f, media_type="text/javascript" if f.suffix == ".js" else mimetypes.guess_type(f)[0])
        return Response(status_code=404)

    async def ws(sock):
        id, kind = sock.path_params["id"], sock.path_params["kind"]
        assert id in ("alpha", "beta") and kind in ("terminal", "desktop")
        assert sock.query_params["gateway_id"] == "fixture-epoch"
        key = (id, kind)
        await sock.accept(subprotocol="binary" if kind == "desktop" else None)
        active[key] += 1
        starts[key] += 1
        streams[key] = sock
        try:
            if kind == "terminal":
                await sock.send_json({"type": "ready", "shell": {"id": "fixture", "name": "fixture-" + id}})
                await sock.send_bytes(("synthetic " + id + "\r\n").encode())
            else:
                # RFB 3.8 none security; small synthetic RGB square. Never read a real desktop.
                await sock.send_bytes(b"RFB 003.008\n")
                buf = b""

                async def take(n):
                    nonlocal buf
                    while len(buf) < n:
                        buf += await sock.receive_bytes()
                    result, buf = buf[:n], buf[n:]
                    return result

                assert await take(12) == b"RFB 003.008\n"
                await sock.send_bytes(b"\x01\x01")
                assert await take(1) == b"\x01"
                await sock.send_bytes(bytes(4))
                await take(1)
                pixel_format = bytes.fromhex("20180001 00ff00ff00ff 000810000000")
                await sock.send_bytes(struct.pack(">HH", 32, 24) + pixel_format + struct.pack(">I", 4) + b"test")
                await asyncio.sleep(.2)
                await sock.send_bytes(struct.pack(">BBHHHHHi", 0, 0, 1, 0, 0, 32, 24, 0) + bytes([220, 90, 60, 0])*32*24)
            while True:
                msg = await sock.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if kind == "terminal" and msg.get("bytes"):
                    echoed[key] += 1
                    await sock.send_bytes(msg["bytes"])
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            errs.append(repr(exc))
        finally:
            streams.pop(key, None)
            active[key] -= 1

    app = Starlette(routes=[WebSocketRoute("/api/remote/devices/{id}/{kind}/ws", ws),
                            Route("/{path:path}", http, methods=["GET", "POST"])])
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        until(lambda: server.started, "fixture http")
        try:
            with private_shell(binary, origin, tmp_path):
                seq = 0

                def status():
                    try:
                        return json.loads((tmp_path / "status").read_text())
                    except (FileNotFoundError, ValueError, PermissionError):
                        return {}

                def command(action, **kw):
                    nonlocal seq
                    seq += 1
                    content = json.dumps({"id": seq, "action": action, **kw}, ensure_ascii=True)
                    temp = tmp_path / "next.json"
                    temp.write_text(content)
                    temp.replace(tmp_path / "control")
                    received = until(lambda: (s if (s := status()).get("last_command") == seq else None), action)
                    assert not received["error"], received

                def js(script, frag=None):
                    command("eval", script=script, **({"fragment": frag} if frag else {}))

                def inspect(expr, frag=None):
                    name = str(seq + 1)
                    js("fetch('/proof',{method:'POST',body:JSON.stringify({name:'" + name + "',value:(" + expr + ")})})", frag)
                    until(lambda: name in proof, expr)
                    return proof[name]

                def await_expr(expr, frag=None):
                    return until(lambda: inspect(expr, frag), expr)

                def launch(id, kind):
                    sel = f'.quick-device[data-device="{id}"] a[href^="#/{kind}/"]'
                    await_expr("!!document.querySelector(" + json.dumps(sel) + ")")
                    js("document.querySelector(" + json.dumps(sel) + ").click()")

                def frag(id, kind):
                    return f"/{kind}/{id}?viewer=1&gateway=fixture-epoch"

                until(lambda: status().get("windows") == 1, "main native window")
                for id, kind in (("alpha", "terminal"), ("alpha", "desktop"), ("beta", "desktop"), ("beta", "terminal")):
                    launch(id, kind)
                    until(lambda: active[id, kind] == 1, f"{id} {kind} socket")
                until(lambda: status().get("windows") == 5, "four native viewer windows")
                assert inspect("location.hash") == "#/connections"
                for id in ("alpha", "beta"):
                    await_expr("document.querySelector('.term-status')?.textContent.includes('fixture-')", frag(id, "terminal"))
                    await_expr("""[...document.querySelectorAll('canvas')].some(c => {
                       const p=c.getContext('2d')?.getImageData(1,1,1,1).data;
                       return p && Math.max(p[0],p[1],p[2])>150;
                    })""", frag(id, "desktop"))
                launch("alpha", "desktop")
                js("""document.querySelector('.sidebar a[href="#/devices"]').click()""")
                await_expr("location.hash === '#/devices'")
                js("window.dispatchEvent(new Event('mcpmvisibilitychange'))")
                assert status()["windows"] == 5 and all(v == 1 for v in starts.values())
                js("fetch('/next-frame',{method:'POST'})")
                await_expr("""[...document.querySelectorAll('canvas')].some(c => {
                    const p=c.getContext('2d')?.getImageData(1,1,1,1).data;
                    return p && p[1]>180 && p[0]<10 && p[2]<10;
                })""", frag("alpha", "desktop"))
                js("document.querySelector('.term-keys button').click()", frag("beta", "terminal"))
                until(lambda: echoed["beta", "terminal"] == 1, "active terminal after switching main tabs")
                assert echoed["alpha", "terminal"] == 0
                # A native X and an in-view Exit both clean just their own connections.
                command("close", fragment=frag("alpha", "terminal"))
                until(lambda: active["alpha", "terminal"] == 0 and status().get("windows") == 4, "single terminal closed")
                assert sum(active.values()) == 3
                js("document.querySelector('[data-action=exit]').click()", frag("beta", "desktop"))
                until(lambda: active["beta", "desktop"] == 0 and status().get("windows") == 3, "single desktop closed")
                js("location.hash='#/connections'")
                launch("alpha", "terminal")
                until(lambda: starts["alpha", "terminal"] == 2 and status().get("windows") == 4, "fresh terminal")
                assert starts["beta", "terminal"] == starts["alpha", "desktop"] == starts["beta", "desktop"] == 1
                launch("beta", "desktop")
                until(lambda: starts["beta", "desktop"] == 2 and status().get("windows") == 5, "fresh desktop")
                for id, kind in (("alpha", "desktop"), ("beta", "terminal"), ("alpha", "terminal"), ("beta", "desktop")):
                    command("close", fragment=frag(id, kind))
                until(lambda: not sum(active.values()) and status().get("windows") == 1, "zero viewer sockets/windows")
                assert not errs, errs
        finally:
            server.should_exit = True
            thread.join(8)
