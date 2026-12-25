import asyncio
import struct
import time
from types import SimpleNamespace
from unittest.mock import Mock
from agent_nexus import e2e, resume, vnc
from agent_nexus.vnc_frame_wire_timing import FrameWireTiming
from agent_nexus.vnc_product_media_trace import ProductMediaTrace

class Sink:
    def __init__(self, reader, delay=0):self.reader=reader;self.delay=delay
    def write(self,data):self.reader.feed_data(data)
    async def drain(self):
        if self.delay:await asyncio.sleep(self.delay)
    def close(self):pass

def test_actual_inline_frame_and_multirecord_wire():
    asyncio.run(_inline())
async def _inline():
    raw=asyncio.StreamReader()
    key=bytes(32)
    secure=e2e.SecureWriter(Sink(raw,.15),key)
    secure.enable_wire_cursor(0);secure.wire_loopback_source_port=12345
    reader=e2e.SecureReader(raw,key)
    stream=resume.ResumableStream(asyncio.StreamReader(),secure,"0"*32,e2e.TARGET)
    host=object.__new__(vnc.Session)
    host._media_trace=host._product_media_trace=trace=ProductMediaTrace()
    host._frame_wire_timing=FrameWireTiming()
    host._trace_pace_id=pace=trace.next_id();host._trace_last_raw_id=cap=trace.next_id()
    enc=trace.next_id()
    trace.stamp("flow_wait_begin",pace);trace.stamp("flow_wait_end",pace)
    trace.stamp("screen_grab_begin",cap);await asyncio.sleep(.12);trace.stamp("screen_grab_end",cap)
    trace.stamp("capture_selected",cap)
    trace.stamp("encode_queued",enc,cap);trace.stamp("encode_worker_begin",enc)
    await asyncio.sleep(.12);trace.stamp("encode_worker_end",enc);trace.stamp("encode_resume",enc)
    host.on_lane=False;host.continuous=False;host.ahead=None;host.pending=asyncio.Event()
    host.writer=stream.writer;host.flow=vnc.Flow();host.flow.enabled=False
    host.stats=SimpleNamespace(frame=Mock());host._interval=lambda:1/60
    data=b"x"*300000
    try:
        await host._write_h264_au(data,(1,1),False,time.monotonic(),None,trace=trace,encode_id=enc,observed_change=True)
        summary=host._frame_wire_timing.summary();row=summary["rows"][0]
        assert row["capture"]==cap and row["encode"]==enc
        assert row["wire_mapping"]=="exact" and row["wire_records"]==2
        assert row["wire_start"]==0 and row["app_start"]==0
        assert row["wire_end"]-row["wire_start"]==row["app_bytes"]+50
        assert row["loopback_source_port"]==12345
        assert row["screen_grab_end"]-row["screen_grab_begin"]>=100_000_000
        assert row["encode_worker_end"]-row["encode_worker_begin"]>=100_000_000
        assert row["drain_return"]-row["writer_return"]>=125_000_000
        payload=b""
        for _ in range(2):
            kind,length=struct.unpack(">BI",await reader.readexactly(5));assert kind==resume.DATA
            payload+=await reader.readexactly(length)
        assert len(payload)==row["app_bytes"] and payload.endswith(data)
        assert summary["dropped"]==0 and "payload" not in row
        print("frame controls",[(a,b,round((row[b]-row[a])/1e6,3)) for a,b in [("screen_grab_begin","screen_grab_end"),("encode_worker_begin","encode_worker_end"),("writer_return","drain_return")]])
    finally:
        stream.close();reader.cancel()

def test_unavailable_deferred_migration_and_ring():
    timing=FrameWireTiming(limit=2)
    assert timing.before(object(),10)[0]["wire_mapping"]=="unavailable"
    writer=SimpleNamespace(wire_cursor=100,wire_loopback_source_port=123)
    stream=SimpleNamespace(_writer=writer,state="frozen",sent=0,tx=0,swaps=0)
    wrapped=SimpleNamespace(_stream=stream)
    row,before=timing.before(wrapped,10);assert before is None and row["wire_mapping"]=="ambiguous"
    stream.state="attached"
    row,before=timing.before(wrapped,10);stream.tx=10;stream.sent=10;writer.wire_cursor=135
    timing.written(row,before);assert row["wire_mapping"]=="exact"
    stream.swaps=1;timing.confirm(row,before);assert row["wire_mapping"]=="ambiguous"
    for _ in range(3):timing.record(row)
    assert timing.summary()["dropped"]==1
