"""The person at a computer that is controlled: the notice on its screen, their own mouse and keyboard first, ending it
(agent_nexus/controlled.py, notice.py, and what vnc.Session and the hub do for it)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import struct
import sys
import time

import pytest
from test_desktop_ext import FakeClipboard, _ext, _server_messages, _session_env
from test_desktop_video import _handshake

from agent_nexus import controlled as controlled_mod
from agent_nexus import notice, volume
from agent_nexus import remote_hub as rh
from agent_nexus.child import Child, Link
from agent_nexus.controlled import NO_SCREEN, Controlled


async def _until(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end
        await asyncio.sleep(0.01)


class _Session:
    def __init__(self):
        self.ways, self.ended = [], False

    def give_way(self, on):
        self.ways.append(on)

    def end(self):
        self.ended = True


async def test_the_person_here_goes_first_and_ends_one_or_all(monkeypatch):
    monkeypatch.setattr(controlled_mod, "HOLD_S", 0.08)
    here, a, b = Controlled(), _Session(), _Session()
    here.local()
    assert not here.busy, "nobody controls it"
    with here.by(a, {"id": "pc-a", "name": "甲", "visit": "v1"}, passive=False):
        for _ in range(6):
            here.local()
            await asyncio.sleep(0.03)
        assert a.ways == [True], "said once, however long they go on"
        with here.by(b, None, passive=True):
            assert b.ways == [True], "whoever comes meanwhile waits as well"
            assert [(one["name"], one["passive"]) for one in here._shown()["viewers"]] == [("甲", False), ("另一台设备", True)]
            await _until(lambda: a.ways == [True, False] and b.ways == [True, False])
            here.end("v1")
            assert a.ended and not b.ended
            here.end()
            assert b.ended
    assert not here.sessions


async def test_the_notice_runs_while_somebody_is_here_and_not_again_without_a_screen(monkeypatch):
    monkeypatch.setenv("ANX_DESKTOP_NOTICE", "1")
    opened = []

    async def no_screen(child):
        opened.append(child)
        link = Link(lambda line: link.close(), {})

        async def end():
            child.code = NO_SCREEN
        return link, asyncio.get_running_loop().create_future(), end
    monkeypatch.setattr(Child, "_open", no_screen)
    here = Controlled()
    with here.by(_Session(), {}, passive=False):
        await asyncio.wait_for(here.notice.finished(), 5)
        with here.by(_Session(), {}, passive=False):
            await asyncio.sleep(0.05)
    assert len(opened) == 1 and here.notice is None


class _Said(list):
    def __call__(self, op):
        self.append(op)


def _pill(*viewers, local=False):
    said = _Said()
    pill = notice.Pill(said)
    pill.show(viewers=list(viewers), local=local)
    return pill, said


def _viewer(name, **more):
    return {"name": name, "passive": False, "since": time.time(), "visit": name, **more}


def test_the_notice_says_who_and_hides_until_somebody_else_comes():
    pill, said = _pill(_viewer("书房电脑"))
    assert pill.tick() and pill.visible and pill.open
    wide = pill.image(1.0)
    assert pill._look()[0] == "书房电脑 正在控制这台电脑" and list(pill.buttons) == ["hide", "end"]
    assert not pill.tick(), "drawn already"
    pill.at(sum(pill.buttons["hide"]) / 2)
    assert pill.tick() and pill.hot == "hide" and pill._look()[1] == "刚刚"
    pill.click(sum(pill.buttons["hide"]) / 2)
    assert not pill.visible and not pill.tick() and said == []
    pill.show(viewers=pill.viewers, local=True)  # the person here goes on: it stays away
    assert not pill.tick() and not pill.visible
    pill.show(viewers=[*pill.viewers, _viewer("笔记本", passive=True)], local=False)
    assert pill.tick() and pill.visible and pill._look()[0] == "书房电脑、笔记本 正在控制这台电脑"
    pill.image(2.0)
    pill.click(sum(pill.buttons["end"]) / 2)
    assert said == ["end"]
    pill.open_until = 0
    assert pill.tick() and pill._look()[0] == "书房电脑、笔记本 控制中" and pill.image(1.0).width < wide.width and pill.buttons == {}
    pill.show(viewers=[], local=False)
    assert not pill.tick() and not pill.visible


def test_what_it_says_while_the_person_here_uses_it_or_somebody_only_looks():
    pill, _ = _pill(_viewer("甲"), local=True)
    pill.tick()
    assert pill._look()[0] == "你在操作，甲 暂停控制"
    pill.open_until = 0
    assert pill._look()[0] == "甲 已暂停"
    pill, _ = _pill(_viewer("甲", passive=True))
    pill.tick()
    assert pill._look()[0] == "甲 正在查看这台电脑"
    assert notice.names([_viewer("甲"), _viewer("乙"), _viewer("甲"), _viewer("丙")]) == "甲 等 3 台设备"
    assert [notice.since(seconds) for seconds in (20, 125, 3700)] == ["刚刚", "2 分钟", "1 小时 1 分钟"]


def test_a_desk_that_shook_is_not_somebody_using_the_mouse(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(notice.time, "monotonic", lambda: now[0])
    pill, said = _pill()
    for _ in range(5):  # a pixel now and then
        now[0] += 1
        pill.used(2)
    assert said == []
    for _ in range(5):
        now[0] += 0.02
        pill.used(3)
    assert said == ["local"]
    pill.used()  # a key right after it: said already
    now[0] += 0.5
    pill.used()
    assert said == ["local", "local"]


def _viewer_of(monkeypatch, tmp_path):
    vnc, _screen = _session_env(monkeypatch, tmp_path, FakeClipboard())
    events = []

    class Input:
        def __init__(self, screen):
            pass

        def pointer(self, mask, x, y):
            events.append(("pointer", mask, x))

        def key(self, down, keysym):
            events.append(("down" if down else "up", chr(keysym)))
    monkeypatch.setattr(vnc, "make_input", Input)

    async def start():
        held = {}

        async def serve(reader, writer):
            held["session"] = vnc.Session(reader, writer, "host")
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                await held["session"].run()
            writer.close()
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        await _handshake(reader, writer)
        writer.write(struct.pack(">BxH2i", 2, 2, 0, vnc.ANX_EXT))
        hello = (await _server_messages(reader, lambda kind, body: kind == 251 and body["t"] == "screens"))[0][1]
        return reader, writer, held["session"], hello
    return start, events


def _said(kind):
    return lambda code, body: code == 251 and body["t"] == kind


def _pointer(mask, x):
    return struct.pack(">BBHH", 5, mask, x, 1)


def _key(down, letter):
    return struct.pack(">BBxxI", 4, down, ord(letter))


async def test_a_viewers_input_is_dropped_while_the_person_here_uses_the_computer(monkeypatch, tmp_path):
    start, events = _viewer_of(monkeypatch, tmp_path)
    reader, writer, session, _hello = await start()
    writer.write(_key(1, "a") + _pointer(1, 5))
    await _until(lambda: events == [("down", "a"), ("pointer", 1, 5)])
    session.give_way(True)
    assert (await _server_messages(reader, _said("yield")))[-1][1] == {"t": "yield", "on": True}
    await _until(lambda: {("up", "a"), ("pointer", 0, 5)} <= set(events))  # nothing stays pressed
    events.clear()
    writer.write(_pointer(1, 9) + _key(1, "b") + _key(0, "b") + _pointer(4, 9))
    await asyncio.sleep(0.1)
    assert events == []
    session.give_way(False)
    assert (await _server_messages(reader, _said("yield")))[-1][1] == {"t": "yield", "on": False}
    # a button that went down meanwhile counts again once it was let go
    writer.write(_pointer(4, 10) + _pointer(0, 11) + _pointer(4, 12) + _key(1, "c"))
    await _until(lambda: ("down", "c") in events)
    assert [event for event in events if event[0] == "pointer" and event[1]] == [("pointer", 4, 12)]
    writer.close()


async def test_a_viewer_hears_that_it_was_ended_before_the_connection_closes(monkeypatch, tmp_path):
    start, _events = _viewer_of(monkeypatch, tmp_path)
    reader, _writer, session, _hello = await start()
    session.end()
    await _server_messages(reader, _said("ended"))
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        while True:
            await asyncio.wait_for(reader.readexactly(1), 5)


async def test_a_viewer_sets_the_volume(monkeypatch, tmp_path):
    asked = []

    def sound(level=None, muted=None):
        asked.append((level, muted))
        return {"level": 40, "muted": False} if len(asked) < 3 else None
    monkeypatch.setattr(volume, "volume", sound)
    start, _events = _viewer_of(monkeypatch, tmp_path)
    reader, writer, _session, hello = await start()
    assert "volume" in hello["features"]
    for message in ({}, {"level": 40}, {"muted": True}):
        writer.write(_ext({"t": "volume", **message}))
        answer = (await _server_messages(reader, _said("volume")))[-1][1]
        assert answer == ({"t": "volume", "level": 40, "muted": False} if len(asked) < 3 else {"t": "volume", "level": None})
    assert asked == [(None, None), (40, None), (None, True)]
    writer.close()


def test_the_systems_tools_for_the_volume(monkeypatch):
    ran = []

    def run(said):
        def one(*argv):
            ran.append(argv)
            return said(argv) if callable(said) else said
        return one
    monkeypatch.setattr(volume.sys, "platform", "darwin")
    monkeypatch.setattr(volume, "_run", run("output volume:30, input volume:75, alert volume:100, output muted:true\n"))
    assert volume.volume(30.4, True) == {"level": 30, "muted": True}
    assert ran.pop() == ("osascript", "-e", "set volume output volume 30", "-e", "set volume output muted true", "-e", "get volume settings")
    monkeypatch.setattr(volume, "_run", run("output volume:missing value, input volume:75, alert volume:100, output muted:missing value\n"))
    assert volume.volume() is None  # a screen's sound over HDMI
    monkeypatch.setattr(volume.sys, "platform", "linux")
    monkeypatch.setattr(volume.shutil, "which", lambda name: name)
    ran.clear()
    monkeypatch.setattr(volume, "_run", run("Volume: 0.45 [MUTED]\n"))
    assert volume.volume(level=45) == {"level": 45, "muted": True} and ran[0][1:] == ("set-volume", "@DEFAULT_AUDIO_SINK@", "45%")
    monkeypatch.setattr(volume.shutil, "which", lambda name: None)
    monkeypatch.setattr(volume, "_run", run(lambda argv: "Mute: no\n" if argv[1] == "get-sink-mute" else
                                            "Volume: front-left: 61604 /  94% / -1.61 dB,   front-right: 61604 /  94% / -1.61 dB\n"))
    assert volume.volume() == {"level": 94, "muted": False}

    def missing(*_argv):
        raise FileNotFoundError("pactl")
    monkeypatch.setattr(volume, "_run", missing)
    assert volume.volume("loud", "yes") is None


async def test_the_hub_shows_a_terminals_user_out_and_hands_a_desktops_end_on():
    class Terminals:
        closed = []

        async def open(self, params):
            return {"sid": "s", "shell": "sh", "cwd": "/"}

        async def read_raw(self, sid, wait):
            await asyncio.sleep(wait)

        async def close(self, params):
            self.closed.append(params["sid"])

    class Desktop:
        ended = []

        async def serve(self, request, reader, writer):
            self.viewer = request["_viewer"]
            writer.write(rh.frame(rh.READY, {"service": "desktop"}))
            await reader.read(1)

        def end(self, visit):
            self.ended.append(visit)
    desktop = Desktop()
    hub = rh.RemoteHub(Terminals(), desktop=desktop)
    await hub.start()
    try:
        ticket = await hub.issue({"service": "terminal", "from": "pc-a", "from_name": "甲"})
        reader, writer = await rh.Path(hub.port).open("terminal", ticket["ticket"])
        assert (await rh.read_frame(reader))[0] == rh.READY
        (visit,) = hub.visits.values()
        assert (visit["caller"], visit["name"]) == ("pc-a", "甲")
        assert not hub.end("nobody") and hub.end(visit["id"])
        kind, body = await rh.read_frame(reader)
        assert (kind, json.loads(body)) == (rh.ERROR, {"error": "对方断开了这次连接"})
        await _until(lambda: not hub.visits and not hub.visiting and Terminals.closed == ["s"])
        writer.close()

        ticket = await hub.issue({"service": "desktop", "from": "pc-b"})  # a device that does not say its name yet
        reader, writer = await rh.Path(hub.port).open("desktop", ticket["ticket"])
        assert (await rh.read_frame(reader))[0] == rh.READY
        (visit,) = hub.visits
        assert desktop.viewer == {"id": "pc-b", "name": "pc-b", "visit": visit}
        assert hub.end(visit) and desktop.ended == [visit] and visit in hub.visits
        writer.close()
    finally:
        await hub.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the other systems' notices need a person's desktop")
def test_who_moved_the_mouse_from_an_x11_raw_event():
    pytest.importorskip("Xlib")
    from agent_nexus.notice_x11 import raw_event
    axes = struct.pack("=iIiI", 3, 0, -2, 1 << 31)
    body = struct.pack("=HIIHHIxxxx", 2, 0, 0, 11, 1, 0) + struct.pack("=I", 0b11) + axes + axes
    assert raw_event(body) == (11, {0: 3.0, 1: -1.5})


@pytest.mark.real_process
@pytest.mark.skipif(not sys.platform.startswith("linux") or not os.environ.get("DISPLAY"), reason="needs an X display")
async def test_the_real_notice_on_an_x11_screen(monkeypatch):
    xdisplay = pytest.importorskip("Xlib.display")
    from agent_nexus import vnc
    monkeypatch.setenv("ANX_DESKTOP_NOTICE", "1")
    screen = xdisplay.Display()

    def place():
        for window in screen.screen().root.query_tree().children:
            with contextlib.suppress(Exception):
                if window.get_wm_name() == "Agent Nexus" and window.get_attributes().map_state:
                    at = window.get_geometry()
                    return at.x, at.y, at.width, at.height
        return None
    viewer = vnc.X11Input(type("Screen", (), {"left": 0, "top": 0})())
    here, session = Controlled(), _Session()
    with here.by(session, _viewer("测试电脑"), passive=False):
        await _until(place, 20)
        pid = here.notice.pid
        for step in range(20):  # a viewer's mouse is not the person's
            viewer.pointer(0, 100 + 10 * step, 100)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.4)
        assert session.ways == []
        left, top, width, height = place()
        viewer.pointer(0, left + width - 28, top + height // 2)
        await asyncio.sleep(0.3)
        left, top, width, height = place()
        for mask in (0, 1, 0):
            viewer.pointer(mask, left + width - 28, top + height // 2)
            await asyncio.sleep(0.05)
        await _until(lambda: session.ended)
    import psutil
    await _until(lambda: not psutil.pid_exists(pid), 10)
    screen.close()
