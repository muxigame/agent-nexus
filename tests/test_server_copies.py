"""A server desktop's copies through this computer (server_copies.py): from here or another server into its folder."""
from __future__ import annotations

import asyncio
import os
import types

import pytest

from agent_nexus import server_copies
from agent_nexus.file_copy import CopyError, LocalEndpoint
from agent_nexus.file_share import FileShare

pytestmark = pytest.mark.skipif(os.name != "posix", reason="servers are Linux: their paths are POSIX")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Two "servers" that are folders here."""
    account = types.SimpleNamespace(home=str(tmp_path), session=None, uid=os.getuid(), gid=os.getgid())
    share = FileShare(account=lambda: account)
    monkeypatch.setattr(server_copies, "LinkEndpoint", lambda device, features, links, client: LocalEndpoint(share))
    one = tmp_path / "one"
    (one / "site" / "css").mkdir(parents=True)
    (one / "site" / "css" / "a.css").write_text("a{}")
    (one / "site" / "empty").mkdir()
    (one / "notes.md").write_text("hello")
    (tmp_path / "two").mkdir()
    return types.SimpleNamespace(copies=server_copies.ServerCopies(None, lambda device: None, share), one=one, two=tmp_path / "two")


async def finish(copies, body):
    now = copies.start(body)
    while now["state"] == "running":
        now = await copies.status(now["id"], 1)
    return now


def names(paths):
    return [os.path.basename(path) for path in paths]


@pytest.mark.parametrize("device", ["s1", ""], ids=["another server's", "this computer's"])
def test_a_server_gets_them_beside_what_it_has(rig, device):
    (rig.two / "notes.md").write_text("its own")
    body = {"from": {"device": device, "paths": [f"{rig.one}/notes.md", f"{rig.one}/site/"]}, "to": {"device": "s2", "path": str(rig.two)}}
    done = asyncio.run(finish(rig.copies, body))
    assert done["state"] == "done" and names(done["made"]) == ["notes (2).md", "site"]
    assert (rig.two / "notes.md").read_text() == "its own" and (rig.two / "notes (2).md").read_text() == "hello"
    assert (rig.two / "site" / "css" / "a.css").read_text() == "a{}"
    assert os.path.isdir(rig.two / "site" / "empty")


def test_a_copy_that_cannot_be_read_says_so(rig):
    done = asyncio.run(finish(rig.copies, {"from": {"device": "s1", "paths": [f"{rig.one}/gone"]}, "to": {"device": "s2", "path": str(rig.two)}}))
    assert done["state"] == "failed" and done["message"] and not done["made"]


def test_a_copy_can_be_stopped(rig, monkeypatch):
    async def slow(self, path):
        await asyncio.sleep(30)
        yield {}
    monkeypatch.setattr(LocalEndpoint, "walk", slow)

    async def run():
        now = rig.copies.start({"from": {"device": "s1", "paths": [f"{rig.one}/site"]}, "to": {"device": "s2", "path": str(rig.two)}})
        await asyncio.sleep(0.05)
        assert rig.copies.running() == 1 and rig.copies.stop(now["id"])
        now = await rig.copies.status(now["id"], 2)
        assert not rig.copies.stop(now["id"]) and rig.copies.running() == 0
        return now
    assert asyncio.run(run())["state"] == "stopped"


THERE = {"device": "s2", "path": "/srv"}


@pytest.mark.parametrize("body", [
    {}, {"from": {"device": "s1", "paths": []}, "to": THERE}, {"from": {"device": "s1", "paths": ["/"]}, "to": THERE},
    {"from": {"paths": ["/a"]}, "to": THERE}, {"from": {"device": "s1", "paths": ["/a"]}}, {"from": {"device": "s1", "paths": ["/a"]}, "to": "clipboard"},
    {"from": {"device": "s1", "paths": ["/a"]}, "to": {"device": "", "path": "/srv"}}, {"from": {"device": "s1", "paths": ["/a"]}, "to": {"device": "s2", "path": "b"}}])
def test_a_request_must_be_complete(rig, body):
    with pytest.raises(CopyError):
        rig.copies.start(body)
