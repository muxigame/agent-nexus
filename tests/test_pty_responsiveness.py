"""A closing POSIX PTY must not stall the hub, or free a live process's quota slot."""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
import time

import pytest

from agent_nexus import remote_hub as hub, terminal

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY hangup")


def _shell(terms, program):
    terms._shells = [terminal.Shell("fixture", "fixture", [sys.executable, "-c", program], default=True)]
    terms._shells_for = None


async def _next(reader, kind, marker=b""):
    while True:
        got, payload = await asyncio.wait_for(hub.read_frame(reader), 5)
        if got == kind and marker in payload:
            return payload
        assert got != hub.EXIT, payload


@posix
def test_pty_closing_output_does_not_stall_sibling_hub_ping(tmp_path):
    async def scenario():
        terms = terminal.Terminals(home=str(tmp_path))
        _shell(terms, "import os,sys,time,tty; tty.setraw(0); print('fixture ready',flush=True); "
                      "os.read(0,1); print('closing pty',flush=True); "
                      "[os.close(i) for i in (0,1,2)]; time.sleep(.65); sys.exit(17)")
        server = hub.RemoteHub(terms)
        port = await server.start()
        writer = probe = None
        try:
            ticket = (await server.issue({"service": "terminal", "from": "loopback-test"}))["ticket"]
            reader, writer = await hub.Path(port, resume=True).open("terminal", ticket)
            await _next(reader, hub.READY)
            await _next(reader, hub.DATA, b"fixture ready")
            probe_reader, probe = await asyncio.open_connection("127.0.0.1", port)
            probe.write(hub.PING)
            assert await asyncio.wait_for(probe_reader.readexactly(len(hub.PONG)), 1) == hub.PONG
            writer.write(hub.frame(hub.DATA, b"x"))
            # Start measuring before giving the shell a chance to close its PTY.
            started = time.monotonic()
            await asyncio.sleep(.06)
            probe.write(hub.PING)
            assert await asyncio.wait_for(probe_reader.readexactly(len(hub.PONG)), 2) == hub.PONG
            elapsed = time.monotonic() - started
            print(f"scheduled sibling PONG: {elapsed * 1000:.1f} ms (includes a deliberate 60 ms wait)")
            assert elapsed < .35
            await _next(reader, hub.DATA, b"closing pty")
            assert json.loads(await _next(reader, hub.EXIT))["code"] == 17
        finally:
            for stream in (writer, probe):
                if stream is not None:
                    stream.close()
                    with contextlib.suppress(Exception):
                        await stream.wait_closed()
            await server.close()
            terms.close_all()
            await asyncio.gather(*getattr(terms, "_closing", ()), return_exceptions=True)

    asyncio.run(scenario())


@posix
def test_terminal_close_does_not_wait_and_keeps_quota_until_reaped(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
        monkeypatch.setattr(terminal, "PTY_TERM_GRACE_S", .20, raising=False)
        terms = terminal.Terminals(home=str(tmp_path))
        _shell(terms, "import time, signal; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                      "print('fixture ready',flush=True); time.sleep(6)")
        sid = (await terms.open({}))["sid"]
        proc = terms.sessions[sid].pty.proc
        try:
            assert (await terms.read({"sid": sid, "wait": 5}))["data"]  # handler is installed
            started = time.monotonic()
            assert (await terms.close({"sid": sid}))["ok"]
            elapsed = time.monotonic() - started
            print(f"PTY close request: {elapsed * 1000:.1f} ms")
            assert elapsed < .15
            assert sid not in terms.sessions
            with pytest.raises(terminal.TermError, match="already has"):
                await terms.open({})
            await asyncio.wait_for(asyncio.gather(*terms._closing), 2)
            assert proc.returncode is not None
            assert not terms._closing
        finally:
            terms.close_all()
            await asyncio.gather(*getattr(terms, "_closing", ()), return_exceptions=True)
            if proc.poll() is None:  # just this test's child
                proc.terminate()
                proc.wait(2)

    asyncio.run(scenario())


def test_cancelled_windows_close_keeps_quota_and_does_not_touch_loop_state_from_worker(monkeypatch):
    async def scenario():
        monkeypatch.setattr(terminal, "WINDOWS", True)
        monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
        terms = terminal.Terminals()
        started, finish = threading.Event(), threading.Event()

        class SlowPty:
            def close(self):
                started.set()
                assert finish.wait(3)

        shell = terminal.Shell("fixture", "fixture", ["fixture"])
        session = terminal._Session("fixture", shell, pty=SlowPty())
        terms.sessions[session.sid] = session
        waiting = asyncio.create_task(session.event.wait())
        closing = asyncio.create_task(terms.close({"sid": session.sid}))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert await asyncio.wait_for(waiting, .4)  # session.event was set on the event loop
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            with pytest.raises(terminal.TermError, match="already has"):
                await terms.open({})
        finally:
            finish.set()
            await asyncio.gather(waiting, closing, *getattr(terms, "_closing", ()), return_exceptions=True)
        assert not terms._closing

    asyncio.run(scenario(), debug=True)


@posix
def test_small_input_reaches_real_pty_while_shared_executor_is_busy(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        terms = terminal.Terminals(home=str(tmp_path))
        _shell(terms, "import os,tty; tty.setraw(0); os.write(1,b'R'); os.write(1,os.read(0,1))")
        sid = (await terms.open({}))["sid"]
        occupied, release = asyncio.Event(), threading.Event()

        def occupy():
            loop.call_soon_threadsafe(occupied.set)
            release.wait(5)

        job = None
        try:
            assert (await terms.read({"sid": sid, "wait": 2}))["data"] == "Ug=="
            job = loop.run_in_executor(None, occupy)
            await occupied.wait()
            # Do not release the worker until the keystroke has been echoed.
            await asyncio.wait_for(terms.write({"sid": sid, "data": "WA=="}), 1)
            assert (await terms.read({"sid": sid, "wait": 2}))["data"] == "WA=="
        finally:
            release.set()
            if job is not None:
                await job
            terms.close_all()
            await asyncio.gather(*terms._closing, return_exceptions=True)

    asyncio.run(scenario())


@posix
@pytest.mark.parametrize("first", [0, 2])
def test_short_or_blocked_posix_write_sends_only_unsent_tail_off_loop(monkeypatch, first):
    pty = object.__new__(terminal._Pty)
    pty.fd, pty._fd_lock, pty._reading_pty = -123, threading.Lock(), True
    actual = terminal.os.write
    calls = []
    loop_thread = threading.get_ident()

    def write(fd, data):
        if fd != pty.fd:
            return actual(fd, data)
        calls.append((threading.get_ident() == loop_thread, bytes(data)))
        if len(calls) == 1:
            if first == 0:
                raise BlockingIOError()
            return first
        return len(data)

    monkeypatch.setattr(terminal.os, "write", write)
    asyncio.run(pty.write(b"abcdef"))
    assert calls == [(True, b"abcdef"), (False, b"abcdef"[first:])]
