"""Remote desktop extension (ANX_EXT): framing and negotiation, monitor switching, the host clipboard
(echo suppression, the paste folder, Windows' DROPFILES / DIB) -- docs/design.md §22.6."""
from __future__ import annotations

import asyncio
import contextlib
import base64
import io
import json
import os
import struct

import pytest
from test_desktop_video import _handshake

# --------------------------------------------------------------------------- fakes

class FakeClipboard:
    """A clipboard with a change counter (like Windows / macOS)."""

    features = ("clip-text", "clip-image", "clip-files")
    hashed = False

    def __init__(self):
        self.count = 1
        self.item = None
        self.writes = []

    def counter(self):
        return self.count

    def _set(self, item):
        self.item = item
        self.count += 1

    def write_text(self, text):
        self.writes.append(("text", text))
        self._set({"kind": "text", "text": text})

    def write_image(self, png):
        self.writes.append(("image", png))
        self._set({"kind": "image", "data": png})

    def write_files(self, paths):
        self.writes.append(("files", paths))
        self._set({"kind": "files", "paths": paths})

    def read(self):
        return self.item

    def close(self):
        pass


class HashedClipboard(FakeClipboard):
    """Linux-like: no counter, the contents' fingerprint is it (and it shows a write one look late)."""

    hashed = True

    def __init__(self):
        super().__init__()
        self.last = None
        self.lag = None

    def _set(self, item):
        self.lag = item  # xclip forks: the new owner shows up a moment later

    def counter(self):
        from agent_nexus import desktop_clipboard as dc
        self.last = self.item
        if self.lag is not None:
            self.item, self.lag = self.lag, None
        return dc.digest(self.last) or ""


def _png(color=(255, 0, 0, 128), size=(3, 2)):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def _ext(message: dict) -> bytes:
    data = json.dumps(message).encode()
    return struct.pack(">B3xI", 251, len(data)) + data


# --------------------------------------------------------------------------- pure helpers

def test_dropfiles_round_trip_and_layout():
    from agent_nexus import desktop_clipboard as dc
    paths = ["C:\\临时\\a.txt", "D:\\b c\\d"]
    block = dc.dropfiles(paths)
    assert struct.unpack_from("<IiiII", block) == (20, 0, 0, 0, 1)  # pFiles, pt, fNC, fWide
    assert block.endswith(b"\0\0\0\0")  # the last path's NUL and the list's
    assert block[20:].decode("utf-16-le") == "C:\\临时\\a.txt\0D:\\b c\\d\0\0"
    assert dc.parse_dropfiles(block) == paths
    ansi = struct.pack("<IiiII", 20, 0, 0, 0, 0) + b"C:\\x.txt\0\0"
    assert dc.parse_dropfiles(ansi) == ["C:\\x.txt"]
    assert dc.parse_dropfiles(b"short") == []


def test_dib_round_trip():
    from PIL import Image

    from agent_nexus import desktop_clipboard as dc
    png = _png((10, 20, 30, 255), (5, 4))
    dib = dc.dib_from_image(png)
    size, width, height, planes, bits = struct.unpack_from("<IiiHH", dib)
    assert (size, width, height, planes) == (40, 5, 4, 1) and bits in (24, 32)  # BITMAPINFOHEADER, no file header
    back = Image.open(io.BytesIO(dc.png_from_dib(dib)))
    assert back.size == (5, 4) and back.convert("RGB").getpixel((0, 0)) == (10, 20, 30)
    # an 8-bit DIB with a colour table: the pixels start after it
    out = io.BytesIO()
    paletted = Image.new("P", (3, 3), 1)
    paletted.putpalette([0, 0, 0, 200, 100, 50] + [0] * 762)
    paletted.save(out, "BMP")
    assert Image.open(io.BytesIO(dc.png_from_dib(out.getvalue()[14:]))).size == (3, 3)
    jpeg = io.BytesIO()
    Image.new("RGB", (2, 2), (0, 255, 0)).save(jpeg, "JPEG")
    assert dc.to_png(jpeg.getvalue())[:8] == b"\x89PNG\r\n\x1a\n"


def test_dib_without_alpha_is_opaque_and_png_padding_is_cut():
    from PIL import Image

    from agent_nexus import desktop_clipboard as dc
    # a 32-bit bitmap whose fourth byte is 0 everywhere (screenshot tools): not a transparent picture
    out = io.BytesIO()
    Image.new("RGBA", (3, 2), (10, 20, 30, 0)).save(out, "BMP")
    back = Image.open(io.BytesIO(dc.png_from_dib(out.getvalue()[14:])))
    assert back.mode == "RGB" and back.getpixel((0, 0)) == (10, 20, 30)
    png = _png()
    assert dc.trim_png(png + b"\0" * 13) == png
    assert dc.trim_png(b"not a png") == b"not a png"


def test_a_copy_that_does_not_read_is_read_again(tmp_path):
    from agent_nexus import desktop_clipboard as dc
    board = FakeClipboard()
    fails = {"n": 2}
    read = board.read

    def flaky():
        if fails["n"]:
            fails["n"] -= 1
            raise dc.ClipError("剪贴板被其他程序占用")
        return read()
    board.read = flaky
    bridge = dc.ClipBridge(opener=lambda: board, clip_dir=dc.ClipDir(tmp_path / "clip"))

    async def run():
        await bridge.start()
        board._set({"kind": "text", "text": "host"})
        assert await bridge.poll() is None and await bridge.poll() is None  # held by the copying program
        assert await bridge.poll() == {"t": "clip", "kind": "text", "text": "host"}
        assert await bridge.poll() is None
    try:
        asyncio.run(run())
    finally:
        bridge.close()


def test_uri_lists():
    from agent_nexus import desktop_clipboard as dc
    uris = dc.file_uris(["/tmp/a b/文件.txt"])
    assert uris == ["file:///tmp/a%20b/%E6%96%87%E4%BB%B6.txt"]
    assert dc.paths_from_uris("copy\n" + "\n".join(uris)) == ["/tmp/a b/文件.txt"]
    assert dc.paths_from_uris("# comment\r\nfile:///x\r\nhttp://h/y\r\n") == ["/x"]


# --------------------------------------------------------------------------- the paste folder

def test_clip_dir_checks_paths_and_cleans_up(tmp_path):
    from agent_nexus import desktop_clipboard as dc
    base = tmp_path / "clip"
    stale = base / "999999999-dead"  # a session of a process that is gone
    stale.mkdir(parents=True)
    other = dc.ClipDir(base)
    other.create()  # this process, another session: kept
    clip = dc.ClipDir(base)
    folder = clip.create()
    assert not stale.exists() and other.path.exists() and folder.parent == base
    (folder / "a.txt").write_text("x")
    (folder / "sub").mkdir()
    (folder / "sub" / "b.txt").write_text("y")
    assert clip.check(str(folder / "a.txt")) == str(folder / "a.txt")
    assert clip.check(str(folder / "sub")) == str(folder / "sub")
    outside = tmp_path / "secret.txt"
    outside.write_text("no")
    for bad in (str(outside), str(folder), str(folder / ".." / "x"), "relative/a.txt", "", str(folder / "missing"),
                str(other.path / "a.txt")):
        with pytest.raises(dc.ClipError):
            clip.check(bad)
    os.symlink(outside, folder / "link.txt")
    os.symlink(tmp_path, folder / "dirlink")
    with pytest.raises(dc.ClipError):
        clip.check(str(folder / "link.txt"))
    with pytest.raises(dc.ClipError):
        clip.check(str(folder / "dirlink" / "secret.txt"))
    clip.remove()
    assert not folder.exists() and outside.exists()  # links removed, never followed
    other.remove()


def test_clip_dir_refuses_a_linked_base(tmp_path):
    from agent_nexus import desktop_clipboard as dc
    os.symlink(tmp_path, tmp_path / "base")
    with pytest.raises(dc.ClipError):
        dc.ClipDir(tmp_path / "base").create()


# --------------------------------------------------------------------------- the bridge

@pytest.mark.parametrize("backend", [FakeClipboard, HashedClipboard])
def test_the_viewers_paste_is_not_echoed_back(tmp_path, backend):
    from agent_nexus import desktop_clipboard as dc

    async def go():
        board = backend()
        bridge = dc.ClipBridge(opener=lambda: board, clip_dir=dc.ClipDir(tmp_path / "c"))
        await bridge.start()
        assert bridge.features == ["clip-text", "clip-image", "clip-files"]
        assert await bridge.apply({"t": "clip", "id": 1, "kind": "text", "text": "你好"}) == {"t": "clip-ok", "id": 1}
        assert board.writes == [("text", "你好")]
        for _ in range(3):
            assert await bridge.poll() is None  # our own paste: not sent back
        png = _png()
        reply = await bridge.apply({"t": "clip", "id": 2, "kind": "image", "mime": "image/png",
                                    "data": base64.b64encode(png).decode()})
        assert reply == {"t": "clip-ok", "id": 2} and board.writes[-1] == ("image", png)
        for _ in range(3):
            assert await bridge.poll() is None
        # a copy made on the host
        board.item, board.lag = {"kind": "text", "text": "host"}, None
        board.count += 1
        assert await bridge.poll() == {"t": "clip", "kind": "text", "text": "host"}
        assert await bridge.poll() is None
        bridge.close()

    asyncio.run(go())


def test_clip_messages_are_checked(tmp_path):
    from agent_nexus import desktop_clipboard as dc

    async def go():
        board = FakeClipboard()
        bridge = dc.ClipBridge(opener=lambda: board, clip_dir=dc.ClipDir(tmp_path / "c"))
        await bridge.start()
        folder = bridge.clip_dir.path
        (folder / "a.txt").write_text("x")
        ok = await bridge.apply({"t": "clip", "id": 3, "kind": "files", "paths": [str(folder / "a.txt")]})
        assert ok == {"t": "clip-ok", "id": 3} and board.writes[-1] == ("files", [str(folder / "a.txt")])
        bad = await bridge.apply({"t": "clip", "id": 4, "kind": "files", "paths": [str(tmp_path)]})
        assert bad["t"] == "clip-error" and bad["id"] == 4 and bad["error"]
        assert (await bridge.apply({"t": "clip", "id": 5, "kind": "image", "mime": "image/gif", "data": ""}))["t"] \
            == "clip-error"
        assert (await bridge.apply({"t": "clip", "id": 6, "kind": "image", "mime": "image/png",
                                    "data": "not base64!"}))["t"] == "clip-error"
        assert (await bridge.apply({"t": "clip", "id": 7, "kind": "nope"}))["t"] == "clip-error"
        assert len(board.writes) == 1
        jpeg = io.BytesIO()
        from PIL import Image
        Image.new("RGB", (2, 2)).save(jpeg, "JPEG")
        ok = await bridge.apply({"t": "clip", "id": 8, "kind": "image", "mime": "image/jpeg",
                                 "data": base64.b64encode(jpeg.getvalue()).decode()})
        assert ok["t"] == "clip-ok" and board.writes[-1][1][:8] == b"\x89PNG\r\n\x1a\n"  # stored as PNG
        bridge.close()
        await asyncio.sleep(0.05)
        assert not folder.exists()

    asyncio.run(go())


def test_host_copies_become_messages(tmp_path):
    from agent_nexus import desktop_clipboard as dc
    (tmp_path / "f.txt").write_bytes(b"12345")
    msg = dc.ClipBridge._message({"kind": "files", "paths": [str(tmp_path / "f.txt"), str(tmp_path)]})
    assert msg == {"t": "clip", "kind": "files", "files": [
        {"path": str(tmp_path / "f.txt"), "name": "f.txt", "size": 5, "dir": False},
        {"path": str(tmp_path), "name": tmp_path.name, "size": 0, "dir": True}]}
    dib = dc.dib_from_image(_png((1, 2, 3, 255)))
    msg = dc.ClipBridge._message({"kind": "image", "dib": dib})
    assert msg["mime"] == "image/png" and base64.b64decode(msg["data"])[:8] == b"\x89PNG\r\n\x1a\n"
    text = dc.ClipBridge._message({"kind": "text", "text": "x" * (dc.MAX_TEXT + 1)})
    assert text == {"t": "clip", "kind": "text", "omitted": True, "bytes": dc.MAX_TEXT + 1}
    big = dc.ClipBridge._message({"kind": "image", "data": b"\x89PNG\r\n\x1a\n" + b"0" * dc.MAX_IMAGE})
    assert big == {"t": "clip", "kind": "image", "omitted": True, "bytes": dc.MAX_IMAGE + 8}


def test_no_clipboard_means_no_features():
    from agent_nexus import desktop_clipboard as dc

    async def go():
        bridge = dc.ClipBridge(opener=lambda: None)
        await bridge.start()
        assert bridge.features == []
        assert (await bridge.apply({"t": "clip", "id": 1, "kind": "text", "text": "x"}))["t"] == "clip-error"
        bridge.close()

    asyncio.run(go())


# --------------------------------------------------------------------------- the session

SCREENS = [
    {"index": 0, "name": "显示器 1", "width": 64, "height": 48, "left": 0, "top": 0, "primary": True, "scale": 1.0},
    {"index": 1, "name": "显示器 2", "width": 32, "height": 24, "left": -32, "top": -10, "primary": False, "scale": 1.5},
]


def _monitor_screen():
    class MonitorScreen:
        opened = []

        def __init__(self, index=None, rect=None):
            chosen = SCREENS[index or 0]
            self.index = index or 0
            self.left, self.top, self.width, self.height = chosen["left"], chosen["top"], chosen["width"], chosen["height"]
            self.closed = False
            MonitorScreen.opened.append(self)

        def grab_raw(self):
            return bytes([self.index + 1]) * (self.width * self.height * 4), (self.width, self.height)

        def grab(self):
            from PIL import Image
            return Image.new("RGB", (self.width, self.height), (self.index * 100, 0, 0))

        def cursor(self, known=None):
            return None

        def close(self):
            self.closed = True

    return MonitorScreen


class RecordingInput:
    made: list = []

    def __init__(self, screen):
        self.screen = screen
        self.events = []

    def pointer(self, mask, x, y):
        self.events.append((self.screen.left + x, self.screen.top + y))

    def key(self, down, keysym):
        pass


async def _server_messages(reader, want, timeout=5.0):
    """Server messages until ``want(kind, payload)`` is true: [(kind, payload)] -- 251 -> dict, 0 -> rects."""
    seen = []
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        kind = (await asyncio.wait_for(reader.readexactly(1), max(0.05, end - loop.time())))[0]
        if kind == 251:
            length = struct.unpack(">3xI", await reader.readexactly(7))[0]
            payload = json.loads(await reader.readexactly(length))
        elif kind == 0:
            payload = []
            for _ in range(struct.unpack(">xH", await reader.readexactly(3))[0]):
                x, y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
                if encoding == 0:
                    await reader.readexactly(w * h * 4)
                payload.append((w, h, encoding))
        elif kind == 150:
            payload = None
        else:
            raise AssertionError(f"unexpected server message {kind}")
        seen.append((kind, payload))
        if want(kind, payload):
            return seen


def _session_env(monkeypatch, tmp_path, board):
    from agent_nexus import desktop_clipboard as dc
    from agent_nexus import vnc
    screen_cls = _monitor_screen()
    monkeypatch.setattr(vnc, "Screen", screen_cls)
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")  # DXGI is the Windows default: use the fake Screen
    monkeypatch.setattr(vnc, "make_input", lambda screen: RecordingInput.made.append(RecordingInput(screen))
                        or RecordingInput.made[-1])
    monkeypatch.setattr(vnc, "h264_available", lambda: (False, "test"))
    monkeypatch.setattr(vnc, "list_screens", lambda platform=None: [dict(s) for s in SCREENS])
    monkeypatch.setattr(vnc, "SCREENS_POLL", 0.05)
    monkeypatch.setattr(dc, "open_clipboard", lambda platform=None: board)
    monkeypatch.setattr(dc, "POLL_S", 0.02)
    monkeypatch.setattr(vnc.sys, "platform", "linux")
    return vnc, screen_cls


def test_ext_negotiation_screens_and_clipboard(monkeypatch, tmp_path):
    from agent_nexus import desktop_clipboard as dc
    from agent_nexus.nested import nested
    real_clip_dir = dc.ClipDir
    board = FakeClipboard()
    vnc, screen_cls = _session_env(monkeypatch, tmp_path, board)
    monkeypatch.setattr(dc, "ClipDir", lambda base=None: real_clip_dir(tmp_path / "clip"))

    async def scenario():
        ended = asyncio.get_running_loop().create_future()

        async def serve(reader, writer):
            try:
                await vnc.Session(reader, writer, "host").run()
            except BaseException as exc:
                ended.set_result(exc)
            else:
                ended.set_result(None)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [0, vnc.DESKTOP_SIZE, vnc.ANX_EXT]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "screens")
        hello = seen[0][1]
        assert hello["t"] == "hello" and hello["v"] == 1 and hello["host_os"] == "linux"
        assert hello["features"] == ["screens", "clip-text", "clip-image", "clip-files", "volume"]
        clip_dir = hello["clip_dir"]
        assert os.path.isdir(clip_dir) and clip_dir.startswith(str(tmp_path / "clip"))
        assert seen[-1][1] == {"t": "screens", "screens": SCREENS, "current": 0}

        # a paste: on the clipboard, answered, not echoed back
        writer.write(_ext({"t": "clip", "id": 7, "kind": "text", "text": "粘贴"}))
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "clip-ok")
        assert seen[-1][1] == {"t": "clip-ok", "id": 7} and board.writes == [("text", "粘贴")]
        # a file pasted from the clip folder; one from elsewhere is refused
        with open(os.path.join(clip_dir, "a.txt"), "w") as handle:
            handle.write("x")
        writer.write(_ext({"t": "clip", "id": 8, "kind": "files", "paths": [os.path.join(clip_dir, "a.txt")]}))
        writer.write(_ext({"t": "clip", "id": 9, "kind": "files", "paths": [str(tmp_path)]}))
        replies = {}  # each clip is answered by its id (not necessarily in order)

        def answered(kind, payload):
            if kind == 251 and "id" in payload:
                replies[payload["id"]] = payload["t"]
            return len(replies) == 2
        await _server_messages(reader, answered)
        assert replies == {8: "clip-ok", 9: "clip-error"}
        # a copy on the host reaches the viewer
        board.item = {"kind": "text", "text": "复制"}
        board.count += 1
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "clip")
        assert seen[-1][1] == {"t": "clip", "kind": "text", "text": "复制"}
        assert not any(k == 251 and p["t"] == "clip" and p.get("text") == "粘贴" for k, p in seen)

        # another device's desktop opens on this screen: the viewer hears it, and takes it over
        taken = []
        monkeypatch.setattr(nested, "on_taken", taken.append)
        nested.changed([{"id": "dev-c", "kind": "desktop"}])
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "nested")
        assert seen[-1][1] == {"t": "nested", "devices": [{"id": "dev-c", "kind": "desktop"}]}
        writer.write(_ext({"t": "nested-take", "id": "dev-x"}) + _ext({"t": "nested-take", "id": "dev-c"}))

        # switch to the second monitor: DesktopSize, then screens with current=1; input maps onto it
        writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, 64, 48))
        await _server_messages(reader, lambda k, p: k == 0)
        writer.write(_ext({"t": "screen", "index": 1}))
        writer.write(struct.pack(">BBHHHH", 3, 1, 0, 0, 64, 48))
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "screens")
        assert (0, [(32, 24, vnc.DESKTOP_SIZE)]) in seen
        assert seen[-1][1]["current"] == 1
        assert screen_cls.opened[0].closed and not screen_cls.opened[-1].closed
        writer.write(struct.pack(">BBHH", 5, 0, 3, 4))
        writer.write(struct.pack(">BBHHHH", 3, 1, 0, 0, 32, 24))
        await _server_messages(reader, lambda k, p: k == 0)
        writer.close()
        result = await asyncio.wait_for(ended, 5)
        assert result is None or isinstance(result, (asyncio.IncompleteReadError, ConnectionError))
        server.close()
        await asyncio.sleep(0.1)
        assert not os.path.exists(clip_dir)  # removed with the session
        assert taken == ["dev-c"] and not nested.viewers
        nested.changed([])
        return screen_cls.opened[-1]

    RecordingInput.made.clear()
    screen = asyncio.run(scenario())
    assert screen.index == 1
    assert RecordingInput.made[-1].events == [(-32 + 3, -10 + 4)]  # on the second monitor, left of the first


def test_ext_messages_need_ext_and_stay_under_the_cap(monkeypatch):
    from agent_nexus import vnc

    async def read_with(data):
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        session = vnc.Session(reader, None, "host")
        session.input = None
        try:
            await session._messages()
        finally:
            for task in list(session.ext_tasks):
                task.cancel()
        return session

    with pytest.raises(ValueError, match="ANX_EXT"):
        asyncio.run(read_with(_ext({"t": "screen", "index": 1})))
    encodings = struct.pack(">BxH", 2, 1) + struct.pack(">i", vnc.ANX_EXT)
    monkeypatch.setattr(vnc.Session, "_ext_start", lambda self: asyncio.sleep(0))
    with pytest.raises(ValueError, match="too large"):
        asyncio.run(read_with(encodings + struct.pack(">B3xI", 251, vnc.EXT_MAX + 1)))
    # a viewer with the extension: a screen message asks for a switch; nonsense is ignored
    with pytest.raises(asyncio.IncompleteReadError):
        asyncio.run(read_with(encodings + _ext({"t": "screen", "index": 2}) + struct.pack(">B3xI", 251, 3) + b"{{{"))
    alt = struct.pack(">BxH", 2, 1) + struct.pack(">i", vnc.ANX_EXT_ALT)

    async def switch_asked():
        reader = asyncio.StreamReader()
        reader.feed_data(alt + _ext({"t": "screen", "index": 2}))
        reader.feed_eof()
        session = vnc.Session(reader, None, "host")
        with pytest.raises(asyncio.IncompleteReadError):
            await session._messages()
        return session.ext, session.switch_to, session.relayout

    assert asyncio.run(switch_asked()) == (True, 2, True)


def test_legacy_client_cut_text_sets_host_text(monkeypatch):
    from agent_nexus import desktop_clipboard as dc
    from agent_nexus import vnc
    board = FakeClipboard()
    monkeypatch.setattr(dc, "open_clipboard", lambda platform=None: board)

    async def go(prefix):
        reader = asyncio.StreamReader()
        text = "café".encode("latin-1")
        reader.feed_data(prefix + struct.pack(">B3xI", 6, len(text)) + text)
        reader.feed_eof()
        session = vnc.Session(reader, None, "host")
        monkeypatch.setattr(session, "_ext_start", lambda: asyncio.sleep(0))
        with pytest.raises(asyncio.IncompleteReadError):
            await session._messages()
        await asyncio.gather(*session.ext_tasks, return_exceptions=True)
        if session.clip is not None:
            session.clip.close()

    asyncio.run(go(b""))
    assert board.writes == [("text", "café")]
    asyncio.run(go(struct.pack(">BxH", 2, 1) + struct.pack(">i", vnc.ANX_EXT)))
    assert board.writes == [("text", "café")]  # with the extension the clip messages carry the clipboard


def test_screen_index_from_the_hello_and_the_route():
    from agent_nexus import remote_hub as rh
    from agent_nexus import vnc
    assert vnc.screen_index({"screen": 2}) == 2
    assert vnc.screen_index({"screen": "1"}) == 1
    for bad in ({}, {"screen": -1}, {"screen": 99}, {"screen": True}, {"screen": "x"}, {"screen": "²"}, {"screen": "١"}, None):
        assert vnc.screen_index(bad) is None
    line = rh.hello("desktop", "t", screen=1)
    assert json.loads(line[len(rh.MAGIC):])["screen"] == 1


def test_describe_monitors_and_dxgi_output_by_rect():
    from agent_nexus import vnc, vnc_dxgi
    monitors = [{"left": 1920, "top": 0, "width": 1280, "height": 1024},
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                {"left": -1600, "top": -200, "width": 1600, "height": 900}]
    screens = vnc.describe_monitors(monitors)
    assert [s["primary"] for s in screens] == [False, True, False]
    assert screens[2] == {"index": 2, "name": "显示器 3", "width": 1600, "height": 900, "left": -1600, "top": -200,
                          "primary": False, "scale": 1.0}
    outputs = [{"rect": (0, 0, 1920, 1080), "attached": True, "vendor": 0x10DE},
               {"rect": (-1600, -200, 0, 700), "attached": True, "vendor": 0x10DE}]
    assert vnc_dxgi.pick_output(outputs, (-1600, -200, 1600, 900)) is outputs[1]
    assert vnc_dxgi.pick_output(outputs, (5000, 0, 10, 10)) is None
    assert vnc_dxgi.pick_output(outputs) is outputs[0]


def test_open_screen_passes_the_monitor_to_each_backend(monkeypatch):
    import sys
    import types

    from agent_nexus import vnc

    made = []

    class Gdi:
        def __init__(self, index=None, rect=None):
            made.append(("gdi", index, rect))

    class Dxgi:
        def __init__(self, rect=None):
            made.append(("dxgi", rect))

    class Mac:
        def __init__(self, index=None):
            made.append(("mac", index))

    monkeypatch.setattr(vnc, "Screen", Gdi)
    monkeypatch.setattr(vnc, "list_screens", lambda platform=None: [dict(s) for s in SCREENS])
    monkeypatch.setitem(sys.modules, "agent_nexus.vnc_dxgi", types.SimpleNamespace(DxgiScreen=Dxgi, DEFAULT=True))
    monkeypatch.setitem(sys.modules, "agent_nexus.vnc_mac", types.SimpleNamespace(MacScreen=Mac))
    monkeypatch.delenv("ANX_DESKTOP_CAPTURE", raising=False)
    vnc.open_screen("win32", index=1)
    vnc.open_screen("darwin", index=1)
    vnc.open_screen("linux", index=1)
    vnc.open_screen("linux")
    assert made == [("dxgi", (-32, -10, 32, 24)), ("mac", 1), ("gdi", 1, None), ("gdi", None, None)]


def test_mac_screen_captures_the_chosen_display():
    from agent_nexus import vnc_mac

    class TwoDisplays:
        def main_display(self):
            return 7

        def displays(self):
            return [7, 9]

        def bounds(self, display):
            return (0.0, 0.0, 1440.0, 900.0) if display == 7 else (-1920.0, 100.0, 1920.0, 1080.0)

        def mode(self, display):
            return (2880, 1800, 60.0) if display == 7 else (1920, 1080, 75.0)

        def capture(self, display):
            w, h = self.mode(display)[:2]
            return bytes([display]) * (w * h * 4), (w, h)

    screen = vnc_mac.MacScreen(TwoDisplays(), index=1)
    assert (screen.display, screen.left, screen.top, screen.width, screen.point_scale, screen.refresh_hz) == \
        (9, -1920, 100, 1920, 1.0, 75)
    assert vnc_mac.MacScreen(TwoDisplays()).display == 7
    listed = vnc_mac.list_displays(TwoDisplays())
    assert listed[0] == {"index": 0, "name": "显示器 1", "width": 2880, "height": 1800, "left": 0, "top": 0,
                         "primary": True, "scale": 2.0}
    assert listed[1]["left"] == -1920 and not listed[1]["primary"]
    screen.close()


def test_the_screen_watch_follows_the_captured_monitor_by_its_origin(monkeypatch):
    from types import SimpleNamespace

    from agent_nexus import vnc
    three = vnc.describe_monitors([{"left": 0, "top": 0, "width": 800, "height": 600},
                                   {"left": 800, "top": 0, "width": 800, "height": 600},
                                   {"left": 1600, "top": 0, "width": 800, "height": 600}])
    layout = {"screens": three}
    monkeypatch.setattr(vnc, "list_screens", lambda platform=None: layout["screens"])
    monkeypatch.setattr(vnc, "SCREENS_POLL", 0)
    session = object.__new__(vnc.Session)
    session.switch_to = None
    session.screen_index = 2
    session.screen = SimpleNamespace(left=1600, top=0, width=800, height=600)
    session.screens_sent = (three, 2)
    asked, sent = [], []
    session._request_screen = asked.append

    async def send_screens(screens=None):
        sent.append((screens, session._current_screen(screens)))
        session.screens_sent = sent[-1]
    session._send_screens = send_screens

    async def tick(screens):
        layout["screens"] = screens
        task = asyncio.ensure_future(session._screens_watch())
        for _ in range(5):
            await asyncio.sleep(0.01)
        task.cancel()

    # the monitor before it unplugged: the same monitor, now index 1 (a recapture by index reopens it)
    shifted = vnc.describe_monitors([{"left": 0, "top": 0, "width": 800, "height": 600},
                                     {"left": 1600, "top": 0, "width": 800, "height": 600}])
    asyncio.run(tick(shifted))
    assert asked == [] and session.screen_index == 1 and sent[-1][1] == 1
    # the captured one unplugged, the index still in range: back to the primary
    session.screen = SimpleNamespace(left=800, top=0, width=800, height=600)
    asyncio.run(tick(shifted))
    assert asked and asked[0] == 0


def test_ext_hello_offers_the_video_features_and_takes_feedback_and_chroma(monkeypatch, tmp_path):
    """hello.video keeps the legacy feature prefix and adds opt-in observation features; a viewer's
    {"t":"fb"} lands in the session's Feedback, {"t":"chroma"} asks for a new encoder at that chroma."""
    from agent_nexus import desktop_clipboard as dc
    real_clip_dir = dc.ClipDir
    vnc, _ = _session_env(monkeypatch, tmp_path, FakeClipboard())
    monkeypatch.setattr(dc, "ClipDir", lambda base=None: real_clip_dir(tmp_path / "clip"))
    sessions = []

    async def scenario():
        async def serve(reader, writer):
            session = vnc.Session(reader, writer, "host")
            sessions.append(session)
            with contextlib.suppress(BaseException):
                await session.run()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        encodings = [0, vnc.DESKTOP_SIZE, vnc.ANX_EXT]
        writer.write(struct.pack(">BxH", 2, len(encodings)) + struct.pack(f">{len(encodings)}i", *encodings))
        seen = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "screens")
        hello = seen[0][1]
        assert hello["video"] == ["feedback", "yuv444", "kf", "stats", "fence-join/1", "commit-gaps/1", "ping"]
        assert hello["features"] == ["screens", "clip-text", "clip-image", "clip-files", "volume"]
        writer.write(_ext({"t": "fb", "rx": 250000, "q": 4, "rq": 1, "dec": 7.5, "drop": 0, "skip": 2, "fps": 58}))
        writer.write(_ext({"t": "fb", "rx": "lots"}))  # not a report: ignored
        writer.write(_ext({"t": "chroma", "mode": "444"}))
        for _ in range(100):
            if sessions[0].chroma == "444":
                break
            await asyncio.sleep(0.01)
        session = sessions[0]
        assert session.feedback.reports == 1 and session.feedback.rx == 250000 and session.feedback.q == 4
        assert session.feedback.fresh() and session.feedback.behind(1 / 60)
        assert session.chroma == "444"  # (the next _pace reopens the encoder: _apply_rate)
        writer.write(_ext({"t": "ping", "id": 7}))
        pong = await _server_messages(reader, lambda k, p: k == 251 and p["t"] == "pong")
        assert pong[-1][1]["id"] == 7
        writer.close()
        server.close()

    asyncio.run(scenario())


def test_kf_asks_for_a_key_frame_at_most_once_per_gap(monkeypatch):
    """{"t":"kf"} (a viewer that skipped deltas behind a decoder backlog): a full picture now, but not more
    than one per KF_GAP however often it is sent -- one asked for within the gap is put off to its end, never
    dropped (the viewer skips every delta until a key frame comes)."""
    from agent_nexus import vnc
    clock = [100.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session.full = False
    session._ext_message(b'{"t":"kf"}')
    assert session.full and session.pending.is_set()
    session.full = False
    clock[0] += 0.1
    session._ext_message(b'{"t":"kf"}')
    session._ext_message(b'{"t":"kf"}')
    assert not session.full and session.kf_deferred, "throttled: put off, not dropped"
    session._key_frame_due()
    assert not session.full, "not before the gap is over"
    clock[0] += vnc.KF_GAP
    session._key_frame_due()
    assert session.full and not session.kf_deferred and session.kf_at == clock[0]
    session.full = False
    session._key_frame_due()
    assert not session.full, "once"
    clock[0] += vnc.KF_GAP + 0.01
    session._ext_message(b'{"t":"kf"}')
    assert session.full and not session.kf_deferred


def test_kf_put_off_comes_when_the_gap_is_over():
    """With the event loop running, a put-off {"t":"kf"} sets the full update by itself at the gap's end."""
    from agent_nexus import vnc

    async def scenario():
        session = vnc.Session(None, None, "host")
        session._ext_message(b'{"t":"kf"}')
        session.full = False
        session.pending.clear()
        session._ext_message(b'{"t":"kf"}')
        assert not session.full and session.kf_deferred
        await asyncio.wait_for(session.pending.wait(), vnc.KF_GAP * 5)
        assert session.full and not session.kf_deferred

    asyncio.run(scenario())


def test_kf_put_off_survives_a_timer_that_fires_a_tick_early(monkeypatch):
    """Windows: monotonic() moves in 15.6 ms steps and asyncio runs a timer up to a tick early, so the timer
    set for the gap's end can run while the gap still looks unfinished: the key frame must come anyway."""
    from agent_nexus import vnc
    clock = [100.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    timers = []

    class Loop:
        def call_later(self, delay, callback, *args):
            timers.append((delay, callback, *args))

    monkeypatch.setattr(vnc.asyncio, "get_running_loop", lambda: Loop())
    session._ext_message(b'{"t":"kf"}')
    session.full = False
    session.pending.clear()
    session._ext_message(b'{"t":"kf"}')
    assert session.kf_deferred and len(timers) == 1
    delay, callback, *args = timers[0]
    clock[0] += delay - 0.0156  # one coarse tick before the gap is over
    callback(*args)
    assert session.full and not session.kf_deferred and session.pending.is_set()

def test_stats_holds_a_lagging_viewer_at_30_fps_and_the_bit_rate(monkeypatch):
    """{"t":"stats"}: a decode queue over STATS_QUEUE (or drawing over STATS_LAG late) caps the frame rate at
    STATS_FPS and holds the bit rate (no raise right after); a viewer keeping up changes nothing; nonsense
    numbers count as 0."""
    from agent_nexus import vnc
    clock = [500.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: clock[0])
    session = vnc.Session(None, None, "host")
    session._ext_message(b'{"t":"stats","decode_q":1,"render_lag":20,"decoded":60,"dropped":0}')
    assert session.decoder_fps is None and session.feedback.reports == 1
    session._ext_message(b'{"t":"stats","decode_q":"x","render_lag":true}')
    assert session.decoder_fps is None
    session._ext_message(b'{"t":"stats","decode_q":5,"render_lag":20,"decoded":60,"dropped":3}')
    assert session.decoder_fps == vnc.STATS_FPS and session.raised_at == clock[0]
    assert session.feedback.q == 5 and session.feedback.drop == 3
    session.decoder_fps = 15  # already lower: stays lower
    session._ext_message(b'{"t":"stats","decode_q":0,"render_lag":250}')
    assert session.decoder_fps == 15
    session.decoder_fps = None
    session._ext_message(b'{"t":"stats","decode_q":0,"render_lag":250}')
    assert session.decoder_fps == 30
