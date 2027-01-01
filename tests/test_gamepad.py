"""The viewer's game pads at the computer that is controlled (agent_nexus/gamepad.py and what hands them on)."""
from __future__ import annotations

import os
import re
import struct
import sys
from pathlib import Path

import pytest
from test_controlled import _said, _until, _viewer_of
from test_desktop_ext import _ext, _server_messages

from agent_nexus import gamepad

A = (0x1000, 0, 255, 32767, -32768, 0, 1)


class _Pad:
    made: list = []

    def __init__(self, rumble):
        self.rumble, self.states = rumble, []
        self.made.append(self)

    def set(self, state):
        self.states.append(tuple(state))

    def close(self):
        self.states.append(None)


@pytest.fixture
def made(monkeypatch):
    monkeypatch.setattr(_Pad, "made", [])
    monkeypatch.setattr(gamepad, "_make", _Pad)
    return _Pad.made


def _done(pads):
    pads.thread.submit(lambda: None).result()


def test_a_viewers_pads(made):
    shaken = []
    pads = gamepad.Pads(lambda *args: shaken.append(args))
    for index, state in ((4, A), (-1, A), (True, A), ("0", A), (0, A[:-1]), (0, (70000, *A[1:])), (0, "buttons"), (0, 5), (0, [None] * 7)):
        pads.set(index, state)
    assert pads.thread is None, "nothing a pad can have"
    pads.set(2, None)
    pads.set(2, list(A))
    pads.set(0, A)
    _done(pads)
    assert [pad.states for pad in made] == [[A], [A]]
    made[0].rumble(255, 0)
    assert shaken == [(2, 255, 0)]
    pads.rest()
    pads.set(2, None)
    pads.set(2, None)
    _done(pads)
    assert [pad.states[1:] for pad in made] == [[gamepad.RESTING, None], [gamepad.RESTING]]
    pads.close()
    pads.thread.shutdown()
    assert made[1].states[-1] is None and len(made) == 2


def test_one_that_cannot_be_made_is_tried_once_and_again_when_it_comes_back(monkeypatch):
    tried = []

    def fails(rumble):
        tried.append(rumble)
        raise OSError("no driver")
    monkeypatch.setattr(gamepad, "_make", fails)
    pads = gamepad.Pads()
    for state in (A, A, None, A):
        pads.set(0, state)
    _done(pads)
    assert len(tried) == 2
    pads.close()


async def test_a_viewer_plays_unless_the_person_here_does(monkeypatch, tmp_path, made):
    monkeypatch.setattr(gamepad, "offered", lambda: "yes")
    start, _events = _viewer_of(monkeypatch, tmp_path)
    reader, writer, session, hello = await start()
    assert hello["pads"] == "yes"
    writer.write(_ext({"t": "pad", "i": 0, "s": A}))
    await _until(lambda: made and made[0].states == [A])
    made[0].rumble(128, 64)
    assert (await _server_messages(reader, _said("rumble")))[-1][1] == {"t": "rumble", "i": 0, "s": [128, 64]}
    session.give_way(True)
    writer.write(_ext({"t": "pad", "i": 0, "s": A}))
    writer.write(_ext({"t": "ping", "id": 1}))
    await _server_messages(reader, _said("pong"))
    session.give_way(False)
    _done(session.pads)
    assert made[0].states == [A, gamepad.RESTING]
    writer.close()
    await _until(lambda: made[0].states[-1] is None)


def test_a_login_has_the_core_make_them(monkeypatch):
    told = []
    monkeypatch.setattr(gamepad, "core", core := gamepad.Core())
    core.tell = lambda index, state: told.append((index, state))
    a, b = gamepad.Pads(), gamepad.Pads()
    for pads in (a, b):
        pads.set(0, A)
        _done(pads)
    a.close()
    a.thread.shutdown()
    a = gamepad.Pads()
    a.set(3, A)
    _done(a)
    assert told == [(0, A), (1, A), (0, None), (0, A)], "each viewer's gets a number that is free"
    for pads in (a, b):
        pads.close()
        pads.thread.shutdown()


def test_what_uinput_gets(monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    asked, written = [], []
    monkeypatch.setattr(os, "open", lambda path, flags: 99)
    monkeypatch.setattr(os, "close", lambda fd: written.append("closed"))
    monkeypatch.setattr(os, "write", lambda fd, data: written.append([struct.unpack("@llHHi", data[at:at + 24])[2:] for at in range(0, len(data), 24)]))
    monkeypatch.setattr(fcntl, "ioctl", lambda fd, request, *args: asked.append((request, *args)))
    pad = gamepad._UinputPad(lambda strong, weak: None)
    for request, *args in asked:  # the structures are as long as the requests say
        size = request >> 16 & 0x3FFF
        assert size == (4 if args and isinstance(args[0], int) else len(args[0]) if args else 0)
    assert asked[-1] == (0x5501,) and len(asked) == 2 + 11 + 8 + 2
    pad.set(gamepad.RESTING)
    pad.set((0x1000 | 1 | 4, 0, 9, 100, 200, 0, -32768))
    pad.set((0x1000 | 1 | 4, 0, 9, 100, 200, 0, -32768))
    pad.close()
    assert written[1:] == [[(1, 0x130, 1), (3, 5, 9), (3, 0, 100), (3, 1, -201), (3, 4, 32767), (3, 16, -1), (3, 17, -1), (0, 0, 0)], "closed"]


@pytest.mark.skipif(sys.platform != "linux" or not os.access("/dev/uinput", os.W_OK), reason="only root may make one here")
def test_a_real_one_on_linux():
    pad = gamepad._UinputPad(lambda strong, weak: None)
    try:
        block = next(part for part in Path("/proc/bus/input/devices").read_text().split("\n\n") if "Microsoft X-Box 360 pad" in part)
        assert "Vendor=045e Product=028e" in block and re.search(r"js\d|event\d", block)
        pad.set(A)
    finally:
        pad.close()
    assert "Microsoft X-Box 360 pad" not in Path("/proc/bus/input/devices").read_text()
