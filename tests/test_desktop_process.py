"""The remote desktop process and the link to it (agent_nexus/child.py, desktop_part.py, desktop_process.py)."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from agent_nexus import remote_hub as rh
from agent_nexus.child import Child, Link, LinkError
from agent_nexus.desktop_process import DesktopProcess, Viewing
from agent_nexus.features import PASSIVE_SERVICE
from agent_nexus.file_transfer import bulk_pacer
from agent_nexus.remote import RemoteError

CONSOLE = 8399


async def _until(condition, timeout=20.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end
        await asyncio.sleep(0.02)


def _pair(ours: dict, theirs: dict) -> tuple[Link, Link]:
    loop = asyncio.get_running_loop()
    a = Link(lambda line: loop.call_soon(b.received, line), ours)
    b = Link(lambda line: loop.call_soon(a.received, line), theirs)
    return a, b


async def test_a_call_gets_its_answer_or_the_error_and_a_note_neither():
    seen = []

    async def slow(value):
        await asyncio.sleep(0.05)
        return value

    def refuse():
        raise RemoteError(409, "不行", "not_now")
    a, _ = _pair({}, {"slow": slow, "quick": lambda value: value, "refuse": refuse, "note": seen.append})
    # the quick one overtakes: a call that waits holds up nothing
    order = []

    async def ask(op, value):
        order.append(await a.call(op, value=value))
    await asyncio.gather(ask("slow", 1), ask("quick", {"b": [2]}))
    assert order == [{"b": [2]}, 1]
    with pytest.raises(LinkError) as refused:
        await a.call("refuse")
    assert (str(refused.value), refused.value.code, refused.value.gone) == ("不行", "not_now", False)
    with pytest.raises(LinkError, match="unknown operation"):
        await a.call("nothing")
    with pytest.raises(LinkError) as silent:
        await a.call("slow", 0.01, value=3)
    assert silent.value.code == "timeout"
    a.note("refuse")  # logged on the other side, nobody is told
    a.received(b"not json\n")
    assert await a.call("quick", value=4) == 4


async def test_everyone_waiting_hears_that_the_other_side_is_gone():
    a, _ = _pair({}, {"never": lambda: asyncio.get_running_loop().create_future()})
    waiting = asyncio.ensure_future(a.call("never"))
    await asyncio.sleep(0.01)
    a.close()
    with pytest.raises(LinkError) as gone:
        await waiting
    assert gone.value.gone
    with pytest.raises(LinkError):
        await a.call("never")
    a.note("never")  # nobody there: nothing to say


def _process(tmp_path, service=None, **kw) -> DesktopProcess:
    made = DesktopProcess(tmp_path, name="fixture", service=service, host="127.0.0.1", console_port=CONSOLE,
                          lane=lambda: {"mode": "on", "setting": "on", "reflectors": []}, connector=lambda: None,
                          routes_changed=lambda: made.told.append((dict(made.ports), list(made.media))), **kw)
    made.told = []
    return made


def _socket(offered: dict, origin=f"http://127.0.0.1:{CONSOLE}"):
    return connect(f"ws://127.0.0.1:{offered['port']}/desktop/ws?token={offered['token']}", origin=origin,
                   subprotocols=["binary"], proxy=None)


async def _closed(offered: dict, **kw) -> tuple[int, str]:
    async with _socket(offered, **kw) as page:
        with pytest.raises(ConnectionClosed) as info:
            await page.recv()
    return info.value.rcvd.code, info.value.rcvd.reason


@pytest.mark.real_process
async def test_the_real_process_serves_the_page_restarts_after_a_crash_and_ends_with_the_core(tmp_path):
    desktop = _process(tmp_path, stderr=tmp_path / "logs" / "desktop.stderr.log")
    asked = []

    async def refuse(viewing):
        asked.append(viewing.device_id)
        raise RemoteError(502, "没有路", "p2p_failed")
    desktop.connect = refuse
    try:
        offered = await desktop.offer(Viewing("pc-b"))
        pid = desktop.child.pid
        assert pid != os.getpid()
        assert await _closed(offered) == (4404, "code:p2p_failed 没有路")
        assert (await _closed(offered))[0] == 4404 and asked == ["pc-b"], "a token opens one socket"
        with pytest.raises(Exception, match="403"):  # another site's page in the user's browser
            await _closed(await desktop.offer(Viewing("pc-b")), origin="http://evil.example")
        assert asked == ["pc-b"]
        await _until(lambda: desktop.told[-1][1] != [])  # its own lane endpoint, for the tunnel agent
        assert await desktop.report() == {"lanes": [], "lane_totals": (await desktop.report())["lane_totals"]}

        os.kill(pid, signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
        await _until(lambda: desktop.told[-1] == ({}, []))
        assert desktop.viewings == {}
        again = await desktop.offer(Viewing("pc-c"))
        assert desktop.child.pid not in (None, pid)
        assert (await _closed(again))[0] == 4404 and asked == ["pc-b", "pc-c"]
        pid = desktop.child.pid
    finally:
        started = time.monotonic()
        await desktop.stop()
    assert time.monotonic() - started < 6 and desktop.child.pid is None
    import psutil
    assert not psutil.pid_exists(pid)
    assert (tmp_path / "logs" / "desktop.stderr.log").read_text("utf-8") == ""


class _Screen:
    """A desktop service that greets and echoes."""

    def __init__(self):
        self.ended = []

    def end(self, visit):
        self.ended.append(visit)

    async def serve(self, request, reader, writer):
        writer.write(rh.frame(rh.READY, {"service": "desktop"}) + b"RFB 003.008\n")
        await writer.drain()
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()


async def test_this_computers_screen_is_reached_through_the_processs_own_hub(tmp_path, monkeypatch):
    """The gateway's ticket for a desktop comes from there, the tunnel's desktop streams go there, a stream that
    ends in the core (an independent network's) is handed over, and the core knows that somebody is watching."""
    from agent_nexus import vnc
    screen = _Screen()
    monkeypatch.setattr(vnc, "DesktopService", lambda name, root=None: screen)
    desktop = _process(tmp_path, service="own")
    try:
        assert await desktop.end_visit("x") is False
        issued = await desktop.ticket({"service": "desktop", "from": "pc-a", "from_name": "甲"})
        port = desktop.ports["desktop"]
        assert port and desktop.ports == dict.fromkeys(("desktop", "resume", PASSIVE_SERVICE), port) == desktop.told[-1][0]
        reader, writer = await rh.Path(port, resume=True).open("desktop", issued["ticket"])
        assert (await rh.read_frame(reader))[0] == rh.READY
        await _until(lambda: desktop.hosting.get("desktop") == 1)
        assert bulk_pacer.elsewhere >= 1, "a file copy in the core leaves room for the picture"
        assert [(visit["service"], visit["caller"], visit["name"]) for visit in desktop.visits] == [("desktop", "pc-a", "甲")]
        assert await desktop.end_visit("x") is False and screen.ended == []
        assert await desktop.end_visit(desktop.visits[0]["id"]) is True and screen.ended == [desktop.visits[0]["id"]]
        came = []
        desktop.on_visits = lambda: came.append(len(desktop.visits))
        writer.close()
        await _until(lambda: desktop.hosting.get("desktop") == 0 and bulk_pacer.elsewhere == 0)
        await _until(lambda: came == [0])

        async def peer(reader, writer):
            await desktop.serve({"screen": None}, reader, writer)
        server = await asyncio.start_server(peer, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        kind, body = await rh.read_frame(reader)
        assert kind == rh.READY and json.loads(body) == {"service": "desktop"}
        assert await reader.readexactly(12) == b"RFB 003.008\n"
        writer.write(b"typed")
        assert await reader.readexactly(5) == b"typed"
        writer.close()
        server.close()
        await _until(lambda: desktop.hosting.get("desktop") == 0)
    finally:
        await desktop.stop()


async def test_whoever_views_this_screen_hears_what_is_open_on_it_and_may_take_it_over(tmp_path, monkeypatch):
    from agent_nexus import vnc
    from agent_nexus.nested import nested
    monkeypatch.setattr(vnc, "DesktopService", lambda name, root=None: _Screen())
    monkeypatch.setattr("agent_nexus.desktop_process.PAGE_S", 0.3)
    far = rh.RemoteHub(None, desktop=_Screen())
    await far.start()
    desktop = _process(tmp_path, service="own")
    told = []

    async def viewer(message):
        told.append(message["devices"])

    async def to_far(viewing):
        return rh.Path(far.port), (await far.issue({"service": "desktop", "from": "me"}))["ticket"]
    desktop.connect = to_far
    nested.join(viewer)
    try:
        offered = await desktop.offer(Viewing("pc-c"))
        async with _socket(offered) as page:
            assert await page.recv() == b"RFB 003.008\n"
            await _until(lambda: told == [[{"id": "pc-c", "kind": "desktop"}]])
            desktop.looked_at("server-d")
            await _until(lambda: told[-1] == [{"id": "server-d", "kind": "server"}, {"id": "pc-c", "kind": "desktop"}])
            await _until(lambda: told[-1] == [{"id": "pc-c", "kind": "desktop"}])  # its page is closed
            nested.taken("pc-x")
            nested.taken("pc-c")
            with pytest.raises(ConnectionClosed) as info:
                await page.recv()
            assert (info.value.rcvd.code, info.value.rcvd.reason) == (4404, "code:taken")
        await _until(lambda: told[-1] == [])
        assert len(told) == 4 and not desktop.viewings
    finally:
        nested.viewers.clear()
        await desktop.stop()
        await far.close()


async def test_a_device_without_a_screen_offers_none_and_starts_nothing(tmp_path):
    desktop = _process(tmp_path)
    assert "error" in await desktop.ticket({"service": "desktop", "from": "pc-a"})
    assert not desktop.child.running and await desktop.report() == {}
    await desktop.stop()


async def test_an_unused_offer_expires(tmp_path, monkeypatch):
    desktop = _process(tmp_path)
    try:
        old = Viewing("pc-b", until=time.monotonic() - 1)
        offered = await desktop.offer(old)
        assert (await _closed(offered)) == (4404, "code:no_session no such desktop session")
        await desktop.offer(Viewing("pc-b"))
        assert old not in desktop.viewings.values()
    finally:
        await desktop.stop()


async def test_a_part_that_cannot_start_is_reported_not_waited_for_for_ever(tmp_path):
    child = Child("__nothing", {}, dict)

    async def refuses(self):
        raise OSError("no such program")
    child._open = refuses.__get__(child)
    with pytest.raises(LinkError, match="did not start"):
        await child.up(0.2)
    await child.stop()
