"""One clipboard for several computers (clip_share.py): here they are folders of this one, each with its own files service,
clipboard and shelf; what lies between them is the remote hub's real streams."""
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from agent_nexus import clip_share, clip_shelf
from agent_nexus.clip_source import BLOCK, DiskSource, Entry, Source, SourceError, named
from agent_nexus.features import CLIP
from agent_nexus.file_copy_device import Links
from agent_nexus.file_share import FileShare
from agent_nexus.remote_hub import RemoteHub

HERE = types.SimpleNamespace(home=str(Path.home()), session=None, uid=getattr(os, "getuid", int)(), gid=getattr(os, "getgid", int)())


class Paper:
    """A shelf that serves nothing: what a program would read is asked of the shelf itself (``pasted``)."""

    def __init__(self, shelf):
        self.shelf, self.base = shelf, shelf.root / "clip"

    async def start(self): ...
    async def added(self, tree): ...
    async def dropped(self, tree): ...
    async def stop(self): ...


class Computer:
    """``net``: name -> Computer, everything each can reach."""

    def __init__(self, name: str, net: dict, root: Path, backend=Paper):
        self.name, self.net, self.home = name, net, root / name
        self.home.mkdir()
        self.board: dict = {"kind": None}
        self.copies = 0
        self.features = [CLIP]
        self.online = True
        self.opened = 0
        self.held = 0
        self.relayed: list[dict] = []
        share = FileShare(account=lambda: HERE)
        self.clips = clip_share.ClipShare(self.home, share=share, links=Links(self.link, lambda device: None, self.hold),
                                          client=lambda device: Relay(self, net[device]), clip=self.clip, features=self.asked)
        if backend is not None:
            self.clips.shelf._make = backend
        self.share = share
        self.hub = RemoteHub(None, files=share, clips=self.clips)
        net[name] = self

    async def asked(self, device):
        return self.net[device].features

    @contextlib.contextmanager
    def hold(self, _device):
        self.held += 1
        yield
        self.held -= 1

    async def link(self, device):
        other = self.net[device]
        if not other.online:
            return None, "网关中转"
        self.opened += 1
        ticket = (await other.hub.issue({"service": "files", "from": self.name}))["ticket"]
        return (other.hub.port, "直连", ticket), "直连"

    async def clip(self, do, **args):
        if do == "login":
            return [HERE.uid, HERE.gid] if os.name == "posix" else None
        if do == "files":
            self.copy(*args["paths"])
            return {}
        return dict(self.board)

    def copy(self, *paths):
        self.copies += 1
        self.board = {"kind": "files", "paths": [str(path) for path in paths], "n": self.copies}

    async def pasted(self) -> dict:
        """Everything on the clipboard, read off the shelf: path -> contents (None: a folder)."""
        tree, names = self.clips.shelf.find(self.board["paths"])
        out: dict = {}

        async def visit(node, path):
            if not node.dir:
                data = b""
                while piece := await self.clips.shelf.read(node, len(data), 100_000):
                    data += piece
                out[path] = data
                return
            out[path] = None
            for child in await self.clips.shelf.list(node):
                await visit(child, f"{path}/{child.name}")
        for node in await self.clips.shelf.list(tree.root):
            if node.rel[0] in names:
                await visit(node, node.name)
        return out


class Relay:
    """The gateway's relay: the other one's files service, call by call."""

    def __init__(self, caller, target):
        self.caller, self.target = caller, target

    async def rpc(self, method, params):
        self.caller.relayed.append(params)
        return self.target.share.list(params)

    async def read(self, params):
        from agent_nexus.file_share import FileShareError
        from agent_nexus.file_transfer import TransferError
        self.caller.relayed.append(params)
        try:
            data, path, size, mtime_ns = self.target.share.piece(params)
        except FileShareError as exc:
            raise TransferError(str(exc), 422) from None
        return data, {"size": size, "name": path.name, "mtime_ns": mtime_ns}

    async def close(self): ...


@contextlib.asynccontextmanager
async def computers(root, *names, backend=Paper):
    net: dict = {}
    made = [Computer(name, net, root, backend) for name in names]
    for one in made:
        await one.hub.start()
    try:
        yield made
    finally:
        for one in made:
            await one.clips.close()
        for one in made:
            await one.hub.close()


def run(coroutine):
    asyncio.run(asyncio.wait_for(coroutine, float(os.environ.get("ANX_TEST_LIMIT_S", 60))))


def site(home: Path) -> Path:
    folder = home / "网站"
    (folder / "css" / "空").mkdir(parents=True)
    (folder / "css" / "a.css").write_bytes(b"a{}")
    (folder / "大.bin").write_bytes(os.urandom(BLOCK * 3 + 17))
    for n in range(40):
        (folder / f"f{n:02}.txt").write_bytes(str(n).encode() * 50)
    (folder / "none").write_bytes(b"")
    return folder


def contents(folder: Path) -> dict:
    return {folder.name: None, **{f"{folder.name}/{p.relative_to(folder).as_posix()}": None if p.is_dir() else p.read_bytes()
                                  for p in folder.rglob("*")}}


def test_what_is_copied_over_there_is_pasted_here(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            folder = site(far.home)
            (far.home / "b.txt").write_text("b")
            answer = await me.clips.take("far", [str(folder), str(far.home / "b.txt")])
            assert answer["kind"] == "files" and me.board["paths"][0].endswith(os.path.join(answer["id"], "网站"))
            assert me.opened == 1 and far.share.read_at == 0, "only the names came so far"
            assert await me.pasted() == {**contents(folder), "b.txt": b"b"}
            assert me.opened == 1, "one stream for all of it"
            assert await me.clips.now() == {"kind": "files", "device": "far", "paths": [str(folder), str(far.home / "b.txt")], "id": answer["id"], "n": 1}
            assert await me.clips.give("far") == {"kind": "files", "state": "ready"}
            assert far.board["paths"] == [str(folder), str(far.home / "b.txt")], "pasted where it was copied: the files themselves"
            assert not far.clips.shelf.trees
    run(go())


def test_what_is_copied_here_is_pasted_over_there(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            folder = site(me.home)
            me.copy(folder)
            assert await me.clips.give("far") == {"kind": "files", "state": "ready"}
            assert me.share.read_at == 0
            assert await far.pasted() == contents(folder)
            first, opened = far.board["paths"], me.opened
            assert await me.clips.give("far") == {"kind": "files", "state": "ready"}
            assert far.board["paths"] == first and me.opened == opened, "it is there already"
            assert await me.clips.take("far", first) == {"kind": "files", "id": ""}, "its own files, seen on the other clipboard"
            assert me.board["paths"] == [str(folder)]
            me.board = {"kind": "text"}
            assert await me.clips.give("far") == {"kind": "text"} and (await me.clips.now())["kind"] == "text"
            assert far.board["paths"] == first, "words go another way (the viewer's own)"
    run(go())


def test_from_one_remote_computer_to_another(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far", "third") as (me, far, third):
            folder = site(far.home)
            await me.clips.take("far", [str(folder)])
            await me.clips.give("third")
            assert await third.pasted() == contents(folder)
            assert (await third.clips.now())["device"] == "far", "it knows where they really are"
            assert not me.clips.shelf.top.children[(await me.clips.now())["id"]].tree.source.stream is None
    run(go())


def test_the_last_copy_wins_and_the_one_before_can_still_be_read(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            for name in ("a", "b"):
                (far.home / name).write_text(name * 10)
            first = await me.clips.take("far", [str(far.home / "a")])
            old = me.clips.shelf.trees[first["id"]]
            await me.clips.take("far", [str(far.home / "b")])
            assert await me.pasted() == {"b": b"b" * 10}
            assert not old.current and await me.clips.shelf.read(next(iter(old.root.children.values())), 0, 5) == b"aaaaa"
            with pytest.raises(SourceError):
                await me.clips.take("far", [str(far.home / "gone")])
            assert me.board["paths"][0].endswith("b"), "a copy that cannot be read leaves the clipboard alone"
    run(go())


def test_a_lost_connection_is_opened_again(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            folder = site(far.home)
            await me.clips.take("far", [str(folder)])
            me.clips.shelf.trees[(await me.clips.now())["id"]].source.stream.writer.close()
            assert await me.pasted() == contents(folder) and me.opened == 2
            mine = site(me.home)
            me.copy(mine)
            await me.clips.give("far")
            lending, tree = me.clips.lending["far"], far.board["paths"]
            source = far.clips.offers[lending.id]
            source.stream.writer.close()
            assert await far.pasted() == contents(mine) and far.board["paths"] == tree, "the same folder, over a new stream"
    run(go())


def test_through_the_gateway(tmp_path):
    """No stream gets there, or its version has none: call by call, and nothing can be given."""
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            folder = site(far.home)
            far.features = []
            me.board = {"kind": "files", "paths": [str(folder)]}
            assert await me.clips.give("far") == {"kind": "files", "state": "old"}
            await me.clips.take("far", [str(folder), str(folder / "none")])
            assert await me.pasted() == {**contents(folder), "none": b""} and me.relayed and not me.opened
            far.features, far.online = ["clip/1"], False
            async with asyncio.timeout(1):  # somebody waits for the paste, and the page can upload
                assert await me.clips.give("far") == {"kind": "files", "state": "failed", "error": "连不上那台电脑"}
    run(go())


def test_a_computer_without_a_clipboard_says_so(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            async def none(do, **args):
                raise RuntimeError("这台电脑的剪贴板不可用")
            far.clips.clip = none
            (me.home / "a").write_text("a")
            me.copy(me.home / "a")
            assert await me.clips.give("far") == {"kind": "files", "state": "failed", "error": "那台电脑的剪贴板放不了文件"}
            await asyncio.sleep(0.05)
            assert not far.clips.shelf.trees and not me.clips.lending
    run(go())


def test_a_newer_copy_leaves_a_running_paste_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(clip_share, "OLD_IDLE_S", 0.3)

    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            for name in ("a", "b"):
                (me.home / name).write_text(name * 1000)
            me.copy(me.home / "a")
            await me.clips.give("far")
            first = far.clips.shelf.find(far.board["paths"])[0]
            me.copy(me.home / "b")
            await me.clips.give("far")
            assert await far.pasted() == {"b": b"b" * 1000}
            for _ in range(5):  # still under way over there, a piece now and then
                assert await first.source.read(["a"], 0, 10) == b"a" * 10
                await asyncio.sleep(0.1)
            await asyncio.wait(me.clips.past, timeout=5)
            assert not me.clips.past and len(me.clips.lending) == 1 and me.held == 1
    run(go())


def test_the_same_copy_again_after_something_else_was_put_there(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far") as (me, far):
            (me.home / "a").write_text("a")
            me.copy(me.home / "a")
            await me.clips.give("far")
            far.board = {"kind": "text", "n": -1}
            await me.clips.give("far")
            assert far.board["kind"] == "text", "somebody copied over there: looking at the window changes nothing"
            await me.clips.give("far", again=True)
            assert await far.pasted() == {"a": b"a"}
    run(go())


def test_the_core_reaches_the_clipboard_of_the_login_at_the_screen(monkeypatch):
    """Through the session helper's connection, which otherwise only opens desktops; and what nested.py tells goes there too."""
    if os.name != "posix":
        pytest.skip("over a Unix socket here")
    import tempfile
    from agent_nexus import desktop_clipboard, session_helper
    from agent_nexus.nested import nested
    from test_desktop_ext import FakeClipboard
    board, taken, told = FakeClipboard(), [], []
    monkeypatch.setattr(desktop_clipboard, "open_clipboard", lambda platform=None: board)
    monkeypatch.setattr(session_helper, "_peer_uid", lambda writer: 7)
    monkeypatch.setattr(session_helper, "_media_port", lambda: asyncio.sleep(0, 0))
    active = {"id": "1", "uid": 7, "user": "me", "type": "x11"}

    async def go():
        with tempfile.TemporaryDirectory(dir="/tmp") as short:
            monkeypatch.setattr(session_helper, "socket_path", lambda: Path(short) / "s")
            registry = session_helper.SessionRegistry(Path(short) / "s", root=None, active=lambda: active)
            registry.on_nested_taken = taken.append
            server = await asyncio.start_unix_server(registry._accept, f"{short}/s")
            assert await registry.clip("look", {}) == {"error": "没有人登录这台电脑的桌面"}
            registry.nested_changed([{"id": "c", "kind": "desktop"}])

            async def viewer(message):
                told.append(message["devices"])
            nested.join(viewer)
            helper = asyncio.create_task(session_helper.run_helper())
            while not told:
                await asyncio.sleep(0.01)
            nested.taken("c")
            assert (await registry.clip("login", {}))["ok"] == [os.getuid(), os.getgid()]
            assert (await registry.clip("files", {"paths": ["/tmp/a"]}))["ok"] == {}
            held = (await registry.clip("look", {}))["ok"]
            assert (held["kind"], held["paths"]) == ("files", ["/tmp/a"]) and board.writes == [("files", ["/tmp/a"])]
            board.item, board.count = {"kind": "text", "text": "secret"}, board.count + 1
            later = (await registry.clip("look", {}))["ok"]
            assert later == {"kind": "text", "n": later["n"]} and later["n"] != held["n"], "what was typed stays there"
            assert "error" in await registry.clip("nothing", {})
            assert not registry.helpers[0].pending and taken == ["c"]
            nested.viewers.clear()
            nested.changed([])
            helper.cancel()
            server.close()
    run(go())


def test_names_a_system_cannot_write():
    assert [clip_shelf.allowed(name, True) for name in ("a:b?.txt", "aux", "com1.log", "尾. ", "ok", "...")] == \
        ["a_b_.txt", "_aux", "_com1.log", "尾", "ok", "_"]
    assert clip_shelf.allowed("a:b?.txt", False) == "a:b?.txt"
    assert named(["C:\\x\\a.txt", "D:\\a.txt", "D:\\", "/srv/a.txt/"]) == {"a.txt": "C:\\x\\a.txt", "a (2).txt": "D:\\a.txt", "D": "D:\\", "a (3).txt": "/srv/a.txt/"}


def test_links_inside_a_folder_are_left_out(tmp_path):
    if os.name != "posix":
        pytest.skip("links need rights on Windows")
    (tmp_path / "d").mkdir()
    (tmp_path / "secret").write_text("x")
    (tmp_path / "d" / "link").symlink_to(tmp_path / "secret")
    (tmp_path / "d" / "run.sh").write_text("#!/bin/sh")
    (tmp_path / "d" / "run.sh").chmod(0o755)

    async def go():
        source = DiskSource(FileShare(account=lambda: HERE), [str(tmp_path / "d")])
        assert [(e.name, e.run) for e in await source.list(["d"])] == [("run.sh", True)]
        for rel in (["d", "link"], ["d", "..", "secret"], ["other"]):
            with pytest.raises(SourceError):
                await source.read(rel, 0, 10)
    run(go())


class Slow(Source):
    """Every answer takes a moment, as over a long way."""

    def __init__(self, files: dict[str, int]):
        self.files, self.asked, self.at_once, self.most = files, [], 0, 0

    async def list(self, rel):
        return [Entry(name, False, size, 1.0) for name, size in self.files.items()] if rel else [Entry("d", True, 0, 1.0)]

    async def read(self, rel, offset, length):
        self.asked.append((rel[-1], offset))
        self.at_once += 1
        self.most = max(self.most, self.at_once)
        await asyncio.sleep(0.01)
        self.at_once -= 1
        return bytes([offset // BLOCK % 251]) * length


def test_reading_ahead(tmp_path):
    async def go():
        source = Slow({"big": BLOCK * 100, **{f"s{n}": 100 for n in range(60)}})
        shelf = clip_shelf.Shelf(tmp_path, backend=Paper)
        tree, _paths = await shelf.put(source, "far", {})
        nodes = {node.name: node for node in await shelf.list(tree.root.children["d"])}
        data = b"".join([await shelf.read(nodes["big"], at, BLOCK // 2) for at in range(0, BLOCK * 100, BLOCK // 2)])
        assert all(data[n * BLOCK] == n for n in range(100)) and len(source.asked) == 100, "each piece once"
        assert source.most > 20, "many at a time once a program reads straight on"
        source.asked.clear(); source.most = 0
        await shelf.read(nodes["big"], BLOCK * 50, 10)
        await shelf.read(nodes["big"], BLOCK * 7, 10)
        assert len(source.asked) <= 4, "here and there: nothing is fetched for nothing"
        source.asked.clear()
        for n in range(60):
            await shelf.read(nodes[f"s{n}"], 0, 4096)
        assert source.most > 10 and len(source.asked) == 60, "the next small files are on their way"
        await shelf.close()
        assert not shelf.nodes.keys() - {shelf.top.id}
    run(go())


def test_what_shrank_is_an_error(tmp_path):
    async def go():
        (tmp_path / "a").write_bytes(b"x" * 1000)
        shelf = clip_shelf.Shelf(tmp_path / "s", backend=Paper)
        tree, _paths = await shelf.put(DiskSource(FileShare(account=lambda: HERE), [str(tmp_path / "a")]), "", {})
        (tmp_path / "a").write_bytes(b"x")
        with pytest.raises(SourceError, match="改动"):
            await shelf.read(tree.root.children["a"], 0, 1000)
        await shelf.close()
    run(go())


def _served() -> bool:
    if sys.platform == "win32":
        return sys.getwindowsversion().build >= 16299
    if sys.platform == "darwin":
        return os.path.exists("/sbin/mount_nfs")
    return os.path.exists("/dev/fuse") and bool(os.geteuid() == 0 or shutil.which("fusermount3") or shutil.which("fusermount"))


@pytest.mark.skipif(not _served(), reason="this system serves no such folder")
def test_another_program_reads_the_real_folder(tmp_path):
    async def go():
        async with computers(tmp_path, "me", "far", backend=None) as (me, far):
            folder = site(far.home)
            try:
                await me.clips.take("far", [str(folder)])
            except SourceError:
                raise
            except OSError as exc:
                pytest.skip(f"not allowed here: {exc}")
            code = "import shutil, sys; shutil.copytree(sys.argv[1], sys.argv[2])"
            done = await asyncio.create_subprocess_exec(sys.executable, "-c", code, me.board["paths"][0], str(tmp_path / "网站"),
                                                        stderr=subprocess.PIPE)
            _out, error = await asyncio.wait_for(done.communicate(), 40)
            assert done.returncode == 0, error.decode(errors="replace")
            assert contents(tmp_path / "网站") == contents(folder)
            assert os.access(tmp_path / "网站" / "css", os.W_OK), "a copy is an ordinary folder"
            base = me.clips.shelf.backend.base
            await me.clips.close()
            assert not os.path.ismount(base) and not os.listdir(base)
    run(go())
