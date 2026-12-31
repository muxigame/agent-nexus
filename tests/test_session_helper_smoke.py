"""scripts/session_helper_smoke.py: CI runs it as SYSTEM on a Windows runner. Here its viewer and its verdict are
checked against the real registry, helper loop and desktop server, all in this process with a drawn screen."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
from pathlib import Path

import psutil  # noqa: F401  (for this platform, before the test names another)
import pytest

from agent_nexus import desktop_clipboard, join, session_helper, vnc, winsession
from agent_nexus.clip_shelf import Shelf
from test_desktop_ext import FakeClipboard

SPEC = importlib.util.spec_from_file_location(
    "session_helper_smoke", Path(__file__).resolve().parents[1] / "scripts" / "session_helper_smoke.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


class Screen:
    left = top = 0
    width, height = 64, 48

    def __init__(self, index=None):
        pass

    def grab_raw(self):
        return b"\x10" * (64 * 48 * 4), (64, 48)

    def grab(self):
        from PIL import Image
        return Image.new("RGB", (64, 48))

    def cursor(self, known=None):
        return known, None, None

    def close(self):
        pass


class Copied:
    """In the place of the system's part of the shelf: a folder that has the files."""

    def __init__(self, shelf):
        self.shelf, self.base = shelf, shelf.root / "clip"

    async def start(self): ...

    async def added(self, tree):
        for node in await self.shelf.list(tree.root):
            path = self.base / tree.id / node.name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"".join([await self.shelf.read(node, at, 1 << 18) for at in range(0, node.size, 1 << 18)]))

    async def dropped(self, tree): ...

    async def stop(self): ...


def test_the_first_picture_comes_from_the_real_desktop_server(monkeypatch, tmp_path):
    active = {"id": "1", "uid": 1, "user": "me", "type": "console"}
    monkeypatch.setattr(session_helper, "WINDOWS", True)
    monkeypatch.setattr(session_helper, "_peer_uid", lambda writer: 1)
    monkeypatch.setattr(winsession, "active_desktop_session", lambda: active)
    monkeypatch.setattr(winsession, "process_session", lambda pid: 1)
    monkeypatch.setattr(winsession, "is_system", lambda: False)
    monkeypatch.setattr(smoke.tempfile, "mkdtemp", lambda prefix="": str(tmp_path))
    monkeypatch.setenv("ANX_ROOT", str(tmp_path))
    monkeypatch.setenv("ANX_DESKTOP_CAPTURE", "gdi")
    monkeypatch.setattr(vnc, "available", lambda: (True, "", ""))
    monkeypatch.setattr(vnc, "session_disconnected", lambda: False)
    monkeypatch.setattr(vnc, "Screen", Screen)
    monkeypatch.setattr(vnc, "make_input", lambda screen: None)
    monkeypatch.setattr(vnc, "h264_available", lambda: (False, "test"))
    monkeypatch.setattr(vnc, "list_screens", lambda platform=None: [])
    monkeypatch.setattr(desktop_clipboard, "open_clipboard", lambda platform=None: FakeClipboard())
    monkeypatch.setattr(smoke.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(winsession, "session_user", lambda session: ("PC", "me"))
    monkeypatch.setattr(smoke, "rights", lambda path: f"{path} PC\\me:(I)(RX)")
    monkeypatch.setattr(Shelf, "_system", staticmethod(Copied))
    monkeypatch.setattr(join, "local_hostname", lambda: "host")
    monkeypatch.setattr(vnc.sys, "platform", "linux")  # everywhere: no backend of the machine running the test

    async def scenario():
        loop, running = asyncio.get_running_loop(), []

        def launch(root, session, as_user=False):
            running.append(asyncio.run_coroutine_threadsafe(session_helper.run_helper(), loop))
            return True

        report = await asyncio.wait_for(smoke.inner(launch), 20)
        monkeypatch.setattr(session_helper, "_launch_windows", launch)
        (tmp_path / "process").mkdir()
        monkeypatch.setattr(smoke.tempfile, "mkdtemp", lambda prefix="": str(tmp_path / "process"))
        monkeypatch.setenv("ANX_ROOT", str(tmp_path / "process"))
        return {**report, "process": await asyncio.wait_for(smoke.through_the_process(), 20)}

    report = asyncio.run(scenario())
    assert report["process"]["picture"] == report["picture"] and report["clipboard"] == CLIPBOARD
    assert report["picture"]["screen"] == [64, 48] and report["picture"]["rects"] >= 1
    assert report["picture"]["pixel_bytes"] > 0
    assert report["starts"] == ["system"] and report["helper_sessions"] == [1]


CLIPBOARD = {"put": True, "read": smoke.SIZE, "readable": True}
GOOD = {"active": {"uid": 1}, "service_session": 0, "system": True, "starts": ["system"], "helper_sessions": [1],
        "clipboard": CLIPBOARD, "picture": {"rfb": "RFB 003.008", "screen": [1024, 768], "rects": 1, "first": [1024, 768, 0], "pixel_bytes": 1}}
GOOD["process"] = {"pid": 1, "picture": GOOD["picture"]}


def test_a_working_helper_passes():
    assert smoke.check(copy.deepcopy(GOOD)) == []


@pytest.mark.parametrize("change", [
    {"starts": ["system", "user"]},  # what 0.8.72-0.8.77 would do with this version's core
    {"helper_sessions": [0]},
    {"helper_sessions": []},
    {"system": False},
    {"picture": {**GOOD["picture"], "rects": 0}},
    {"process": None},
    {"clipboard": {**CLIPBOARD, "readable": False}}, {"clipboard": {**CLIPBOARD, "read": 0}},
    {"error": "IncompleteReadError"},
])
def test_anything_less_fails(change):
    assert smoke.check({**copy.deepcopy(GOOD), **change})


def test_it_refuses_to_run_outside_ci(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(smoke, "run_task", lambda out: pytest.fail("created a SYSTEM task"))
    assert smoke.main([]) == 2
