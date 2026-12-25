import asyncio
import struct
import time
from agent_nexus import e2e, resume
from agent_nexus.host_wire_timing import receipt, WireRanges, loopback_source_port

class Sink:
    def __init__(self, reader): self.reader=reader
    def write(self, data): self.reader.feed_data(data)
    async def drain(self): pass
    def close(self): pass

def test_real_secure_resume_cursor_and_wait():
    asyncio.run(_test_real_secure_resume_cursor_and_wait())

async def _test_real_secure_resume_cursor_and_wait():
    raw=asyncio.StreamReader()
    key=bytes(32)
    reader=e2e.SecureReader(raw,key)
    reader.enable_rx_wire_timing(77, 31234)
    writer=e2e.SecureWriter(Sink(raw),key)
    stream=resume.ResumableStream(reader, Sink(asyncio.StreamReader()), "0"*32, e2e.TARGET)
    zero=time.perf_counter_ns()
    try:
        msg=struct.pack(">BI",resume.DATA,6)+b"abcdef"
        task=asyncio.create_task(stream.reader.readexactly(6))
        await asyncio.sleep(.15)
        writer.write(msg)
        assert await task==b"abcdef"
        row=receipt(stream.reader,6,zero)
        assert row["wire_mapping"]=="exact" and row["loopback_source_port"]==31234
        assert (row["wire_start"],row["wire_end"])==(77,108)
        assert row["wire_raw_complete"]>=120_000_000
        assert row["wire_auth_complete"]>=row["wire_raw_complete"]
        writer.write(struct.pack(">BI",resume.DATA,12)+b"abcdefghijkl")
        assert await stream.reader.readexactly(6)==b"abcdef"
        assert receipt(stream.reader,6,zero)["wire_mapping"]=="ambiguous"
        assert await stream.reader.readexactly(6)==b"ghijkl"
        assert receipt(stream.reader,6,zero)["wire_mapping"]=="ambiguous"
        # A DATA frame crossing authenticated record boundaries remains range-addressable.
        msg=struct.pack(">BI",resume.DATA,6)+b"ABCDEF"
        writer.write(msg[:3]); writer.write(msg[3:])
        assert await stream.reader.readexactly(6)==b"ABCDEF"
        result=receipt(stream.reader,6,zero)
        assert result["wire_mapping"]=="exact"
        assert result["wire_end"]-result["wire_start"]==51
        print("real authenticated records + resume: delay ns",row["wire_raw_complete"])
    finally:
        stream.close();reader.cancel()

def test_secure_without_resume_and_default_off():
    asyncio.run(_test_secure_without_resume_and_default_off())

async def _test_secure_without_resume_and_default_off():
    raw=asyncio.StreamReader();key=bytes(32)
    reader=e2e.SecureReader(raw,key);writer=e2e.SecureWriter(Sink(raw),key)
    writer.write(b"ABCDEF");assert await reader.readexactly(6)==b"ABCDEF"
    assert receipt(reader,6,0)=={"wire_mapping":"unavailable"}
    reader.cancel()
    raw=asyncio.StreamReader();reader=e2e.SecureReader(raw,key);reader.enable_rx_wire_timing(10)
    writer=e2e.SecureWriter(Sink(raw),key)
    writer.write(b"ABCDEF");assert await reader.readexactly(6)==b"ABCDEF"
    row=receipt(reader,6,0);assert (row["wire_start"],row["wire_end"])==(10,36)
    assert row["wire_mapping"]=="exact";reader.cancel()

def test_range_gaps_and_generation_are_not_exact():
    x=WireRanges();x.append(6,0,26,0,0,0);x.append(6,0,26,0,0,1)
    assert x.find(0,12) is None
    assert x.find(6,12)[4]==1
    x.append(6,None,None,None,None,1,False)
    assert x.find(12,18) is None
    for n in range(4096):x.append(1,n,n+1,0,0)
    assert x.find(0,6) is None and len(x.rows)==4096


def test_loopback_source_port_only():
    class Peer:
        def __init__(self, peer): self.peer=peer
        def get_extra_info(self, _): return self.peer
    assert loopback_source_port(Peer(("127.0.0.1",31337)))==31337
    assert loopback_source_port(Peer(("::1",31337,0,0)))==31337
    assert loopback_source_port(Peer(("192.168.1.2",31337))) is None
    assert loopback_source_port(Peer(None)) is None
