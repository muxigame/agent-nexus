"""Actual controller inputs; no desktop, display, network, or encoder state changes."""
from types import SimpleNamespace
from agent_nexus import vnc
from agent_nexus.vnc_frame_wire_timing import pace_state

def test_reason_fields_distinguish_bitrate_decoder_tie_and_explicit(monkeypatch):
    s=vnc.Session(None,None,"synthetic")
    s.screen=SimpleNamespace(width=2560,height=1440,refresh_hz=60)
    s.encoder=SimpleNamespace(bitrate=1_100_000)
    s.encodings=[vnc.H264];monkeypatch.setattr(vnc,"h264_available",lambda:(True,""))
    s.fps=0
    x=pace_state(s,s._interval(),.04)
    assert x["pace_selected_fps"]==15 and x["pace_limit_mask"]==2
    s.encoder.bitrate=6_000_000;s.decoder_fps=15
    x=pace_state(s,s._interval(),.04)
    assert x["pace_selected_fps"]==15 and x["pace_limit_mask"]==4
    s.encoder.bitrate=1_100_000
    assert pace_state(s,s._interval(),.04)["pace_limit_mask"]==6
    s.fps=60
    assert pace_state(s,s._interval(),0)["pace_limit_mask"]==1
    assert s.encoder.bitrate==1_100_000 and s.decoder_fps==15

def test_static_rate_not_capacity_when_clean_and_decoder_lag_is_distinct(monkeypatch):
    from test_desktop_quality import Encoder
    clock=[1000.]
    monkeypatch.setattr(vnc.time,"monotonic",lambda:clock[0])
    monkeypatch.setattr(vnc,"h264_available",lambda:(True,""))
    s=vnc.Session(None,None,"synthetic")
    s.screen=SimpleNamespace(width=2560,height=1440,refresh_hz=60)
    s.quality=8;s.video=True;s.encodings=[vnc.H264,vnc.ANX_VIDEO];s.flow.enabled=True
    s.target=6_000_000;s.encoder=Encoder(6_000_000)
    def advance(q,rx,fps,rtt=.02,blocked=0):
        clock[0]+=.5
        s.flow.rtts.append((clock[0],rtt));s.flow.blocked=blocked
        s.feedback.update({"q":q,"rq":0,"dec":5 if q==0 else 90,"rx":rx,"fps":fps},now=clock[0])
        for r in (s.flow.acked,s.flow.sent):
            r.clear()
            for i in range(5):r.append((clock[0]-1+i*.25,1000))
        s._control()
    for _ in range(12):advance(0,4000,1)
    clean=pace_state(s,s._interval(),0)
    assert clean["pace_selected_fps"]==60 and clean["pace_encoder_bps"]>=6_000_000
    for _ in range(50):advance(5,4000,15)
    slow=pace_state(s,s._interval(),0)
    assert slow["pace_selected_fps"]==15 and slow["pace_limit_mask"]&4
    assert slow["pace_encoder_bps"]>=3_000_000
    for _ in range(5):advance(0,4000,1)
    # No immediate global floor: retain decoder hold while keeping-up recovery is still pending.
    held=pace_state(s,s._interval(),0)
    assert held["pace_selected_fps"]==15
    print("static clean fps",clean["pace_selected_fps"],"decoder backlog fps",slow["pace_selected_fps"],"bps",slow["pace_encoder_bps"])
