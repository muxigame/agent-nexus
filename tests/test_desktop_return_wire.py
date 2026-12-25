"""Actual synthetic encrypted RemoteHub reverse path; no user desktop."""
import asyncio
import contextlib
import struct

import pytest
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from agent_nexus import e2e, resume
from agent_nexus.host_wire_timing import WireRanges
from agent_nexus.remote import DesktopSession
from agent_nexus.remote_hub import Path, RemoteHub
from agent_nexus.vnc_return_timing import ReturnTiming
from test_resume import Desktop, Local, _until, _pattern


class ReverseProxy:
    def __init__(self,target):
        self.target=target
        self.wire=bytearray()
        self.port=None
        self.finished=asyncio.Event()

    async def start(self):
        async def handle(reader,writer):
            peer=writer.get_extra_info("peername")
            assert peer[0]=="127.0.0.1"
            self.port=peer[1]
            target_reader,target_writer=await asyncio.open_connection("127.0.0.1",self.target)
            async def copy(src,dst,capture=False):
                while chunk:=await src.read(65536):
                    if capture:self.wire+=chunk
                    dst.write(chunk)
                    await dst.drain()
            tasks=[asyncio.create_task(copy(reader,target_writer)),
                   asyncio.create_task(copy(target_reader,writer,True))]
            try:await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:task.cancel()
                for task in tasks:
                    with contextlib.suppress(BaseException):await task
                writer.close();target_writer.close();self.finished.set()
        self.server=await asyncio.start_server(handle,"127.0.0.1",0)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        if self.port is not None:await asyncio.wait_for(self.finished.wait(),5)


def records(wire,ticket):
    records={}
    cursor=counter=0
    cipher=ChaCha20Poly1305(e2e.key(ticket,b"t2c"))
    while cursor+4<=len(wire):
        size,=struct.unpack(">I",wire[cursor:cursor+4])
        end=cursor+4+size
        if end>len(wire):break
        plain=cipher.decrypt(struct.pack(">4xQ",counter),wire[cursor+4:end],None)
        records[cursor]=(end,plain)
        cursor=end;counter+=1
    return records


@pytest.mark.parametrize("delay",[False,True])
def test_real_encrypted_reverse_wire_offsets_and_send_stage(monkeypatch,delay):
    monkeypatch.setenv("ANX_DESKTOP_FRAME_WIRE_TIMING","1")
    desktop=Desktop(64*1024)
    class Sink(Local):
        async def send_bytes(self,data):
            if delay and not self.got:await asyncio.sleep(.12)
            await super().send_bytes(data)

    async def run():
        hub=RemoteHub(terminals=None,desktop=desktop)
        port=await hub.start()
        proxy=ReverseProxy(port)
        via=await proxy.start()
        ticket=(await hub.issue({"service":"desktop","from":"fixture"}))["ticket"]
        local=Sink()
        viewer=DesktopSession(Path(via,resume=True),ticket)
        running=asyncio.create_task(viewer.run(local))
        try:
            await _until(lambda: len(local.got)>=desktop.size)
            await _until(lambda: viewer._return_timing.ws_tail>=desktop.size)
            report=viewer._return_timing.summary()
            assert bytes(local.got)==_pattern(desktop.size)
            assert report["dropped"]==0 and report["ws_bytes"]==desktop.size
            rows=report["rows"]
            assert rows and rows[0]["ws_start"]==0 and rows[-1]["ws_end"]==desktop.size
            assert rows[0]["app_start"]>0  # service READY already consumed before browser bytes
            offset=rows[0]["app_start"]
            for row in rows:
                assert row["mapping"]=="exact" and row["app_start"]-row["ws_start"]==offset
                assert row["app_end"]-row["ws_end"]==offset
                assert row["read_ready"]<=row["read_complete"]<=row["ws_send_begin"]<=row["ws_send_end"]
            # Fixture bytes captured on the reverse proxy, sliced only for private synthetic assertions.
            decoded=records(bytes(proxy.wire),ticket)
            spans=[span for row in rows for span in row["ranges"]]
            assert spans and all(v["mapping"] in ("exact","ambiguous") for v in spans)
            for span in spans:
                assert span["loopback_source_port"]==proxy.port
                assert span["wire_generation"]==0
                assert span["raw_complete"]<=span["auth_complete"]<=span["resume_accept"]
                end,plain=decoded[span["wire_start"]]
                assert end==span["wire_end"]
                kind,length=struct.unpack(">BI",plain[:5])
                assert kind==resume.DATA and length==span["app_end"]-span["app_start"]
                begin=max(span["overlap_start"],offset)-span["app_start"]
                finish=span["overlap_end"]-span["app_start"]
                destination=max(span["overlap_start"],offset)-offset
                expected=bytes(local.got)[destination:destination+finish-begin]
                assert plain[5+begin:5+finish]==expected
            first=rows[0]
            duration=(first["ws_send_end"]-first["ws_send_begin"])/1e6
            if delay:assert duration>=100
            else:assert duration<100
            print("reverse fixture",delay,"rows",len(rows),"first_send_ms",round(duration,3))
        finally:
            await local.inbox.put({"type":"websocket.disconnect"})
            await asyncio.wait_for(running,5)
            await hub.close();await proxy.close()
    asyncio.run(run())


def test_return_mapping_bounded_and_ambiguous_splice():
    clock=[100]
    trace=ReturnTiming(clock=lambda:clock[0],limit=2,span_limit=2)
    ranges=WireRanges()
    # Two DATA records with a wire gap due to control traffic. Both app spans
    # are retained separately; a subset of one record is not an exact wire boundary.
    ranges.append(6,10,41,101,102,0,True,12345,103)
    ranges.append(6,60,91,104,105,0,True,12345,106)
    class Reader:
        _wire_ranges=ranges
        _buffer=b""
    reader=Reader()
    clock[0]=110
    row=trace.begin(105,reader,8,True)
    assert row["mapping"]=="exact" and row["app_start"]==4
    assert [x["mapping"] for x in row["ranges"]]==["ambiguous","exact"]
    trace.ws_begin(row);trace.ws_done(row,8);trace.finish(row,8)
    row=trace.begin(111,reader,8,False)
    assert row["mapping"]=="ambiguous" and row["ranges"]==[]
    trace.ws_begin(row);trace.ws_done(row,7);trace.finish(row,8)
    row=trace.begin(112,reader,8,True)
    trace.ws_begin(row);trace.ws_done(row,8);trace.finish(row,8)
    assert trace.summary()["dropped"]==1 and trace.summary()["span_count"]==2


def test_return_diagnostics_default_off(monkeypatch):
    monkeypatch.delenv("ANX_DESKTOP_FRAME_WIRE_TIMING",raising=False)
    assert DesktopSession(None,"fixture")._return_timing is None
    monkeypatch.setenv("ANX_DESKTOP_FRAME_WIRE_TIMING","1")
    assert DesktopSession(None,"fixture",passive=True)._return_timing is None
