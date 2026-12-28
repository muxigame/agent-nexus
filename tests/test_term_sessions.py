"""Terminals owned by the core, viewed by one page at a time (agent_nexus/term_sessions.py)."""
from __future__ import annotations

import asyncio
import json

import pytest

from agent_nexus import term_sessions as ts


class Page:
    """A page's socket: what it was sent, and what it says."""

    def __init__(self):
        self.sent: list = []
        self.closed = None
        self.says: asyncio.Queue = asyncio.Queue()

    async def send_text(self, text):
        assert self.closed is None
        self.sent.append(json.loads(text))

    async def send_bytes(self, data):
        assert self.closed is None
        self.sent.append(bytes(data))

    async def receive(self):
        return await self.says.get()

    async def close(self, code=1000):
        if self.closed is None:
            self.closed = code
            self.says.put_nowait({"type": "websocket.disconnect"})

    def say(self, message):
        kind = "text" if isinstance(message, dict) else "bytes"
        self.says.put_nowait({"type": "websocket.receive", kind: json.dumps(message) if kind == "text" else message})

    def leave(self):
        self.says.put_nowait({"type": "websocket.disconnect"})

    def output(self):
        return b"".join(m for m in self.sent if isinstance(m, bytes))

    def kinds(self):
        return ["data" if isinstance(m, bytes) else m["type"] for m in self.sent]


class Shell:
    """The device's end of the bridge: echoes what it is typed."""

    def __init__(self):
        self.typed, self.sizes, self.ended = b"", [], False

    async def bridge(self, local):
        await local.send_text(json.dumps({"type": "route", "route": "直连", "p2p": True}))
        await local.send_text(json.dumps({"type": "ready", "shell": {"id": "bash", "name": "Bash"}}))
        while True:
            message = await local.receive()
            if message["type"] == "websocket.disconnect":
                self.ended = True
                return
            if message.get("bytes") is not None:
                if message["bytes"] == b"exit\r":
                    await local.send_text(json.dumps({"type": "exit", "code": 0}))
                    return
                self.typed += message["bytes"]
                await local.send_bytes(b"<" + message["bytes"] + b">")
            elif message.get("text"):
                body = json.loads(message["text"])
                assert body["type"] == "resize", body
                self.sizes.append((body["cols"], body["rows"]))


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def started(sessions):
    shell, page = Shell(), Page()
    session = sessions.open("pc", cols="100", rows="30")
    session.start(shell.bridge)
    return shell, page, session, asyncio.ensure_future(session.attach(page))


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_a_page_opens_types_and_its_leaving_ends_the_shell():
    async def scenario():
        sessions = ts.TerminalSessions()
        shell, page, session, attached = started(sessions)
        await settle()
        assert page.kinds() == ["session", "live", "route", "ready"] or page.kinds()[0] == "session"
        assert page.sent[0] == {"type": "session", "id": session.id, "cols": 100, "rows": 30}
        page.say(b"ls\r")
        await settle()
        assert page.output() == b"<ls\r>" and len(sessions) == 1
        page.leave()
        await attached
        await settle()
        assert shell.ended and len(sessions) == 0
    run(scenario)


def test_another_page_takes_the_session_over_with_everything_printed_so_far():
    async def scenario():
        sessions = ts.TerminalSessions()
        shell, first, session, attached = started(sessions)
        await settle()
        first.say(b"one")
        first.say({"type": "resize", "cols": 90, "rows": 25})
        await settle()
        assert sessions.get(session.id, "another-device") is None, "an id opens its own device only"
        second = Page()
        taken = asyncio.ensure_future(sessions.get(session.id, "pc").attach(second))
        await settle()
        assert first.closed == ts.MOVED_CODE and first.sent[-1] == {"type": "moved"}
        await attached
        assert second.sent[0] == {"type": "session", "id": session.id, "cols": 90, "rows": 25}
        assert second.kinds() == ["session", "route", "ready", "data", "live"]
        assert second.output() == b"<one>"
        second.say(b"two")
        await settle()
        assert shell.typed == b"onetwo" and second.output() == b"<one><two>" and not shell.ended
        second.leave()
        await taken
        await settle()
        assert shell.ended and len(sessions) == 0
    run(scenario)


def test_a_held_session_waits_for_its_next_page_and_then_gives_up(monkeypatch):
    async def scenario():
        sessions = ts.TerminalSessions()
        shell, first, session, attached = started(sessions)
        await settle()
        first.say({"type": "hold"})
        first.leave()
        await attached
        await session.send_bytes(b"printed while nobody looked")
        await settle()
        assert not shell.ended and shell.sizes == [], "hold is for the core, not for the device"
        second = Page()
        taken = asyncio.ensure_future(session.attach(second))
        await settle()
        assert second.output() == b"printed while nobody looked"
        monkeypatch.setattr(ts, "GRACE_S", 0.02)
        second.say({"type": "hold"})
        second.leave()
        await taken
        await asyncio.sleep(0.05)
        await settle()
        assert shell.ended and sessions.get(session.id, "pc") is None
    run(scenario)


def test_what_happens_during_an_attach_is_heard_once():
    async def scenario():
        session = ts.TerminalSessions().open("pc")

        class Slow(Page):
            async def send_text(self, text):
                await asyncio.sleep(0.001)
                await super().send_text(text)
        page = Slow()
        attached = asyncio.ensure_future(session.attach(page))
        await asyncio.sleep(0)
        for kind in ("route", "ready", "error"):
            await session.send_text(json.dumps({"type": kind, "error": ""}))
        await asyncio.sleep(0.02)
        assert sorted(page.kinds()) == ["error", "live", "ready", "route", "session"]
        page.leave()
        await attached
    run(scenario)


def test_the_page_hears_the_exit_and_is_closed():
    async def scenario():
        sessions = ts.TerminalSessions()
        _shell, page, _session, attached = started(sessions)
        await settle()
        page.say(b"exit\r")
        await attached
        assert page.sent[-1] == {"type": "exit", "code": 0} and page.closed == 1000 and len(sessions) == 0
    run(scenario)


def test_a_bridge_that_breaks_tells_the_page_and_keeps_its_close_code():
    async def scenario():
        sessions = ts.TerminalSessions()
        broken, refused = sessions.open("pc"), sessions.open("pc")

        async def breaks(_local):
            raise OSError("no route")

        async def refuses(local):
            await local.send_text(json.dumps({"type": "error", "error": "未授权"}))
            await local.close(code=4404)
        for session, bridge, text, code in ((broken, breaks, "终端连接中断（OSError）", 1000), (refused, refuses, "未授权", 4404)):
            page = Page()
            attached = asyncio.ensure_future(session.attach(page))
            await settle()
            session.start(bridge)
            await attached
            assert page.sent[-1] == {"type": "error", "error": text} and page.closed == code
        assert len(sessions) == 0
    run(scenario)


def test_the_replay_is_bounded(monkeypatch):
    monkeypatch.setattr(ts, "REPLAY_LIMIT", 100)

    async def scenario():
        session = ts.TerminalSessions().open("pc")
        for i in range(30):
            await session.send_bytes(b"%02d--------" % i)
        page = Page()
        attached = asyncio.ensure_future(session.attach(page))
        await settle()
        assert page.output().startswith(b"20---") and page.output().endswith(b"29--------") and len(page.output()) == 100
        page.leave()
        await attached
    run(scenario)


@pytest.mark.parametrize("cols,rows,expected", [("80", "24", (80, 24)), (None, "x", (120, 32)), ("0", "99999", (1, 1000))])
def test_sizes_from_the_page_are_bounded(cols, rows, expected):
    async def scenario():
        session = ts.TerminalSessions().open("pc", cols=cols, rows=rows)
        assert (session.cols, session.rows) == expected
    run(scenario)
