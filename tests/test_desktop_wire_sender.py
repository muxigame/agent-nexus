"""Actual isolated encrypted forwarding records; never inspect real desktop payload."""
import asyncio
import contextlib
import struct
from types import SimpleNamespace

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from agent_nexus import e2e, resume
from agent_nexus.remote import DesktopSession
from agent_nexus.remote_hub import Path, RemoteHub
from agent_nexus.vnc_bridge_timing import BridgeTiming
from test_resume import Desktop, Local, _until


class Proxy:
    def __init__(self, target):
        self.target = target
        self.wire = bytearray()
        self.port = None
        self.finished = asyncio.Event()
        self.server = None

    async def start(self):
        async def handle(reader, writer):
            peer = writer.get_extra_info("peername")
            assert peer[0] == "127.0.0.1"
            self.port = peer[1]
            target_reader, target_writer = await asyncio.open_connection("127.0.0.1", self.target)
            async def copy(source, sink, capture=False):
                while chunk := await source.read(65536):
                    if capture:
                        self.wire += chunk
                    sink.write(chunk)
                    await sink.drain()
            tasks = [asyncio.create_task(copy(reader, target_writer, True)),
                     asyncio.create_task(copy(target_reader, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(BaseException):
                        await task
                writer.close()
                target_writer.close()
                self.finished.set()
        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        if self.port is not None:
            await asyncio.wait_for(self.finished.wait(), 5)


def assert_exact_record(proxy, row, ticket, pointer):
    assert row["wire_mapping"] == "exact"
    start, end = row["wire_start"], row["wire_end"]
    assert end - start == 31
    assert row["loopback_source_port"] == proxy.port
    wire = bytes(proxy.wire)  # synthetic fixture wire only
    cursor = wire.index(b"\n") + 1
    counter = 0
    while cursor < start:
        size, = struct.unpack(">I", wire[cursor:cursor + 4])
        cursor += 4 + size
        counter += 1
    assert cursor == start, "candidate begins at a real encrypted record boundary"
    size, = struct.unpack(">I", wire[start:start + 4])
    assert size == 27 and start + 4 + size == end
    plain = ChaCha20Poly1305(e2e.key(ticket, b"c2t")).decrypt(
        struct.pack(">4xQ", counter), wire[start + 4:end], None)
    assert plain == struct.pack(">BI", resume.DATA, len(pointer)) + pointer


def test_actual_sender_wire_cursor_exact_multiple_records_and_resume_generation(monkeypatch):
    monkeypatch.setenv("ANX_DESKTOP_BRIDGE_TIMING", "1")
    monkeypatch.setenv("ANX_DESKTOP_WIRE_TIMING", "1")
    desktop = Desktop(1024)

    async def run():
        hub = RemoteHub(terminals=None, desktop=desktop)
        target = await hub.start()
        first, second = Proxy(target), Proxy(target)
        first_port, second_port = await first.start(), await second.start()
        tickets = []
        async def fresh():
            value = (await hub.issue({"service": "desktop", "from": "fixture"}))["ticket"]
            tickets.append(value)
            return value
        local = Local()
        viewer = DesktopSession(Path(first_port, resume=True), await fresh(), fresh_ticket=fresh)
        running = asyncio.create_task(viewer.run(local))
        def rows():
            return viewer._bridge_timing.summary()["rows"]
        async def send(data):
            await local.inbox.put({"type": "websocket.receive", "bytes": data})
        p1, p2, p3, p4 = [bytes([5, 0, 0, i, 0, i]) for i in range(1, 5)]
        unrelated = p1 + p2  # coalesced multiple RFB messages: not a complete single pointer candidate
        try:
            await _until(lambda: len(local.got) == 1024)
            await send(unrelated)
            await send(p1)
            await _until(lambda: bytes(desktop.up) == unrelated + p1 and len(rows()) == 1)
            r1 = rows()[0]
            assert (r1["app_start"], r1["app_end"], r1["wire_generation"]) == (12, 18, 0)
            assert_exact_record(first, r1, tickets[0], p1)

            stream = viewer.stream
            stream.freeze()
            asyncio.get_running_loop().call_later(.05, stream.thaw)
            await send(p2)
            await _until(lambda: bytes(desktop.up) == unrelated + p1 + p2 and len(rows()) == 2)
            assert rows()[1]["wire_mapping"] == "ambiguous"
            assert "wire_start" not in rows()[1]

            await _until(lambda: stream.peer_acked >= stream.tx)
            assert await viewer.migrate(Path(second_port, resume=True))
            await send(p3)
            await _until(lambda: bytes(desktop.up) == unrelated + p1 + p2 + p3 and len(rows()) == 3)
            r3 = rows()[2]
            assert (r3["app_start"], r3["app_end"], r3["wire_generation"]) == (24, 30, 1)
            assert_exact_record(second, r3, tickets[1], p3)
            assert r3["loopback_source_port"] != r1["loopback_source_port"]
            await send(p4)
            await _until(lambda: bytes(desktop.up) == unrelated + p1 + p2 + p3 + p4 and len(rows()) == 4)
            r4 = rows()[3]
            assert r4["wire_start"] >= r3["wire_end"]  # ACK records may be interposed
            assert_exact_record(second, r4, tickets[1], p4)
            assert viewer._bridge_timing.summary()["pointer_candidates"] == 4
        finally:
            await local.inbox.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(running, 5)
            await hub.close()
            await first.close()
            await second.close()

    asyncio.run(run())


def test_wire_mapping_no_cursor_different_writer_and_multi_record_are_not_unique():
    timing = BridgeTiming(wire_enabled=True)
    pointer = bytes([5, 0, 1, 2, 3, 4])
    def row():
        value = timing.begin(timing.now(), pointer)
        value["unchanged"] = True
        return value
    raw = SimpleNamespace(wire_cursor=100, wire_loopback_source_port=12345)
    stream = SimpleNamespace(_writer=raw, state="attached", tx=10, swaps=0)
    a = row()
    before = timing.wire_begin(a, stream)
    raw.wire_cursor += 62  # two encrypted records, not one
    stream.tx += 6
    timing.wire_written(a, stream, before)
    assert a["wire_mapping"] == "ambiguous" and "wire_start" not in a

    b = row()
    before = timing.wire_begin(b, stream)
    raw.wire_cursor += 31
    stream.tx += 6
    timing.wire_written(b, stream, before)
    assert b["wire_mapping"] == "exact"
    stream._writer = SimpleNamespace(wire_cursor=0)
    stream.swaps += 1
    timing.wire_confirm(b, stream, before)
    assert b["wire_mapping"] == "ambiguous"

    c = row()
    stream._writer = object()
    assert timing.wire_begin(c, stream) is None and c["wire_mapping"] == "unavailable"
    assert "wire_mapping" not in BridgeTiming().begin(0, pointer)
