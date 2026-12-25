"""Annex B transport-only padding cleanup; coded slices/headers are never edited."""
import pytest
from agent_nexus.vnc_h264 import strip_annexb_filler

S3=b"\0\0\1"; S4=b"\0\0\0\1"
SPS=S4+b"\x67\x64\x00\x29\x80"
PPS=S3+b"\x68\x80"
SEI=S3+b"\x06\x05\x80"
IDR=S4+b"\x65\x10\x00\x00\x03\x01\x80"
DELTA=S3+b"\x41\x10\x80"
FILLER=S3+b"\x0c"+b"\xff"*104000+b"\x80"
FILLER4=S4+b"\x0c\xff\x80"

def test_idr_and_parameter_sets_survive_exactly():
    original=SPS+PPS+SEI+IDR+FILLER
    assert strip_annexb_filler(original)==SPS+PPS+SEI+IDR

def test_multiple_mixed_start_codes_and_interleaved_filler():
    original=FILLER4+SPS+FILLER+PPS+SEI+FILLER+IDR+FILLER4
    assert strip_annexb_filler(original)==SPS+PPS+SEI+IDR
    assert strip_annexb_filler(DELTA+FILLER4+DELTA)==DELTA+DELTA

def test_filler_trailing_zeros_and_empty_filler_rbsp():
    assert strip_annexb_filler(IDR+FILLER+b"\0\0")==IDR
    assert strip_annexb_filler(IDR+S4+b"\x0c\x80")==IDR

@pytest.mark.parametrize("data",[
    b"",IDR, SPS+PPS, FILLER, SPS+FILLER,
    b"not annex b"+IDR+FILLER,b"\0\0\0\x10"+IDR+FILLER,
    IDR+S3+b"\x0c\x80\x80",IDR+S3+b"\x0c\xfe\x80",
    IDR+S3+b"\x2c\xff\x80",IDR+S3+b"\x8c\xff\x80",
    IDR+S3+b"\x0c\xff",IDR+S3+b"\x0c",
    IDR+FILLER+S4,IDR+FILLER+S4+b"\x81\x80",
    IDR+S4+b"\x00\x80"+FILLER,IDR+S4+b"\x7f\x80"+FILLER,
], ids=lambda data: f"bytes-{len(data)}")
def test_unchanged_identity_if_not_certain_picture_filler(data):
    assert strip_annexb_filler(data) is data

def test_session_preserves_original_settle_size_but_fences_only_actual_payload(monkeypatch):
    import asyncio
    from test_desktop_video import FakeScreen, FakeEncoder, _push_session, _session_pair, _messages
    plan=[6000,6000,3000,100,50,50]
    encoded=[];charged=[]
    class PaddedEncoder(FakeEncoder):
        holds=False
        def encode(self,raw,size,keyframe=False):
            n=plan.pop(0) if plan else 50
            encoded.append(n)
            data=IDR if keyframe else DELTA
            padded=data+S3+b"\x0c"+b"\xff"*n+b"\x80"
            self.encoded_bytes_before_transport=len(padded)
            return strip_annexb_filler(padded)
    vnc=_push_session(monkeypatch,FakeScreen)
    monkeypatch.setattr(vnc,"H264Encoder",PaddedEncoder)
    original=vnc.Flow.fence
    def fence(self,size):
        charged.append(size);return original(self,size)
    monkeypatch.setattr(vnc.Flow,"fence",fence)
    async def scenario():
        server,reader,writer=await _session_pair(vnc,[vnc.H264,vnc.CONTINUOUS_UPDATES,vnc.FENCE,vnc.QUALITY_BASE+9])
        updates,_=await _messages(reader,writer,1.0)
        writer.close();server.close()
        return updates
    # The coded-size heuristic keeps the four original refinements. Fence and
    # actual VNC payload only charge real coded slices plus RFB header.
    assert asyncio.run(scenario())==4
    assert encoded==[6000,6000,3000,100]
    actual=[s for s in charged if s]
    assert len(actual)==4 and max(actual)<128
