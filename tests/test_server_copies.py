"""A server desktop's copies through this computer (server_copies.py): onto its clipboard, and into another server."""
from __future__ import annotations

import asyncio
import os
import types
from pathlib import Path

import pytest

from agent_nexus import desktop_clipboard as dc
from agent_nexus import server_copies, session_helper
from agent_nexus.file_copy import CopyError, LocalEndpoint
from agent_nexus.file_share import FileShare
from test_desktop_ext import FakeClipboard

pytestmark = pytest.mark.skipif(os.name != "posix", reason="servers are Linux: their paths are POSIX")


def fetched_files(tmp_path):
    board = FakeClipboard()
    return board, dc.FetchedFiles(dc.ClipBridge(opener=lambda: board, clip_dir=dc.ClipDir(tmp_path / "clip")))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Two "servers" that are folders here, and a clipboard that is a list."""
    account = types.SimpleNamespace(home=str(tmp_path), session=None, uid=os.getuid(), gid=os.getgid())
    share = FileShare(account=lambda: account)
    monkeypatch.setattr(server_copies, "LinkEndpoint", lambda device, features, links, client: LocalEndpoint(share))
    board, fetched = fetched_files(tmp_path)

    async def clip(do, **args):
        answer = await fetched.ask(do, args)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return answer["ok"]

    one = tmp_path / "one"
    (one / "site" / "css").mkdir(parents=True)
    (one / "site" / "css" / "a.css").write_text("a{}")
    (one / "site" / "empty").mkdir()
    (one / "notes.md").write_text("hello")
    (tmp_path / "two").mkdir()
    copies = server_copies.ServerCopies(None, lambda device: None, clip)
    yield types.SimpleNamespace(copies=copies, board=board, one=one, two=tmp_path / "two", fetched=fetched)
    fetched.close()


async def finish(copies, body):
    now = copies.start(body)
    while now["state"] == "running":
        now = await copies.status(now["id"], 1)
    return now


def names(paths):
    return [os.path.basename(path) for path in paths]


def test_files_and_folders_go_onto_this_computers_clipboard(rig):
    body = {"from": {"device": "s1", "paths": [f"{rig.one}/site", f"{rig.one}/notes.md"]}, "to": "clipboard"}
    done = asyncio.run(finish(rig.copies, body))
    assert (done["state"], done["kept"], done["files"], done["bytes"]) == ("done", False, 2, 8), done
    (kind, paths), = rig.board.writes
    assert kind == "files" and names(paths) == ["notes.md", "site"]
    assert open(os.path.join(paths[1], "css", "a.css")).read() == "a{}" and os.path.isdir(os.path.join(paths[1], "empty"))


def test_what_was_copied_here_meanwhile_stays_on_the_clipboard(rig):
    body = {"from": {"device": "s1", "paths": [f"{rig.one}/notes.md"]}, "to": "clipboard", "expect": "/srv/a\n/srv/b"}

    async def run():
        rig.board._set({"kind": "text", "text": "/srv/a\r\n/srv/b"})  # Windows gives a text back like this
        first = await finish(rig.copies, body)
        rig.board._set({"kind": "text", "text": "something else"})
        return first, await finish(rig.copies, body)

    first, second = asyncio.run(run())
    assert first["state"] == second["state"] == "done"
    assert (first["kept"], second["kept"], len(rig.board.writes)) == (False, True, 1)


def test_another_server_gets_them_beside_what_it_has(rig):
    (rig.two / "notes.md").write_text("its own")
    body = {"from": {"device": "s1", "paths": [f"{rig.one}/notes.md", f"{rig.one}/site"]}, "to": {"device": "s2", "path": str(rig.two)}}
    done = asyncio.run(finish(rig.copies, body))
    assert done["state"] == "done" and names(done["made"]) == ["notes (2).md", "site"]
    assert (rig.two / "notes.md").read_text() == "its own" and (rig.two / "notes (2).md").read_text() == "hello"
    assert (rig.two / "site" / "css" / "a.css").read_text() == "a{}"
    assert not rig.board.writes


def test_a_copy_that_cannot_be_read_says_so_and_leaves_the_clipboard(rig):
    done = asyncio.run(finish(rig.copies, {"from": {"device": "s1", "paths": [f"{rig.one}/gone"]}, "to": "clipboard"}))
    assert done["state"] == "failed" and done["message"] and not rig.board.writes


def test_a_copy_can_be_stopped(rig, monkeypatch):
    async def slow(self, path):
        await asyncio.sleep(30)
        yield {}
    monkeypatch.setattr(LocalEndpoint, "walk", slow)

    async def run():
        now = rig.copies.start({"from": {"device": "s1", "paths": [f"{rig.one}/site"]}, "to": "clipboard"})
        await asyncio.sleep(0.05)
        assert rig.copies.running() == 1 and rig.copies.stop(now["id"])
        now = await rig.copies.status(now["id"], 2)
        assert not rig.copies.stop(now["id"]) and rig.copies.running() == 0
        return now
    assert asyncio.run(run())["state"] == "stopped"


@pytest.mark.parametrize("body", [
    {}, {"from": {"device": "s1", "paths": []}, "to": "clipboard"}, {"from": {"device": "s1", "paths": ["a"]}, "to": "clipboard"},
    {"from": {"device": "s1", "paths": ["/"]}, "to": "clipboard"}, {"from": {"device": "", "paths": ["/a"]}, "to": "clipboard"},
    {"from": {"device": "s1", "paths": ["/a"]}}, {"from": {"device": "s1", "paths": ["/a"]}, "to": {"device": "s2", "path": "b"}}])
def test_a_request_must_be_complete(rig, body):
    with pytest.raises(CopyError):
        rig.copies.start(body)


def test_the_folder_before_last_goes_and_one_the_system_cleaned_comes_back(tmp_path):
    import shutil
    board, fetched = fetched_files(tmp_path)

    async def run():
        some = [await fetched.folder() for _ in range(3)]
        assert [os.path.isdir(path) for path in some] == [False, True, True]
        assert "error" in await fetched.ask("put", {"folder": str(tmp_path)}), "only its own folders"
        shutil.rmtree(tmp_path / "clip")
        assert os.path.isdir(await fetched.folder())
    try:
        asyncio.run(run())
    finally:
        fetched.close()


def test_the_core_reaches_the_clipboard_of_the_login_at_the_screen(monkeypatch, tmp_path):
    """Through the session helper's connection, which otherwise only opens desktops."""
    import tempfile
    board, clip_dir = FakeClipboard(), dc.ClipDir(tmp_path / "clip")
    monkeypatch.setattr(dc, "open_clipboard", lambda platform=None: board)
    monkeypatch.setattr(dc, "ClipDir", lambda: clip_dir)
    monkeypatch.setattr(session_helper, "_peer_uid", lambda writer: 7)
    monkeypatch.setattr(session_helper, "_media_port", lambda: asyncio.sleep(0, 0))
    active = {"id": "1", "uid": 7, "user": "me", "type": "x11"}

    async def run():
        with tempfile.TemporaryDirectory(dir="/tmp") as short:
            monkeypatch.setattr(session_helper, "socket_path", lambda: Path(short) / "s")
            registry = session_helper.SessionRegistry(Path(short) / "s", root=None, active=lambda: active)
            server = await asyncio.start_unix_server(registry._accept, f"{short}/s")
            assert await registry.clip("folder", {}) == {"error": "没有人登录这台电脑的桌面"}
            helper = asyncio.create_task(session_helper.run_helper())
            while not registry.helpers:
                await asyncio.sleep(0.01)
            folder = (await registry.clip("folder", {}))["ok"]
            open(os.path.join(folder, "a.txt"), "w").close()
            assert (await registry.clip("put", {"folder": folder}))["ok"] == {}
            assert "error" in await registry.clip("put", {"folder": "/etc"})
            assert not registry.helpers[0].pending
            helper.cancel()
            server.close()
    asyncio.run(asyncio.wait_for(run(), 10))
    assert names(board.writes[0][1]) == ["a.txt"] and len(board.writes) == 1
