"""Private opt-in frame receive/send boundaries; never retains media bytes."""
from collections import deque
from time import perf_counter_ns
from .resume import CHUNK

def pace_state(session, interval, wait):
    """Snapshot only numbers already used by the controller; no controller writes."""
    rate = session.encoder.bitrate if session.encoder is not None else session._bitrate()
    hz = session._refresh_hz()
    selected = round(1/interval)
    bitrate_cap = 15 if rate < 1_200_000 else 30 if rate < 3_000_000 else 0
    decoder_cap = session.decoder_fps or 0
    lane_cap = session.lane_fps if session.on_lane and session.lane_fps else 0
    # Multiple equal limiting candidates remain explicit. 1 viewer, 2 bitrate,
    # 4 decoder, 8 lane, 16 refresh. Zero means none of these or fallback.
    limits = 1 if session.fps else (2 if bitrate_cap == selected else 0) | (
        4 if decoder_cap == selected else 0) | (8 if lane_cap == selected else 0) | (16 if hz == selected else 0)
    v=session.feedback.values
    return {"pace_interval_ns":round(interval*1e9),"pace_wait_requested_ns":round(max(0,wait)*1e9),
            "pace_selected_fps":selected,"pace_limit_mask":limits,
            "pace_explicit_fps":session.fps,"pace_decoder_fps":decoder_cap,"pace_lane_fps":lane_cap,
            "pace_refresh_hz":hz,"pace_encoder_bps":int(rate),"pace_target_bps":int(session.target),
            "pace_feedback_fresh":session.feedback.fresh(),"pace_feedback_q":round(v["q"]),
            "pace_feedback_rq":round(v["rq"]),"pace_feedback_dec_us":round(v["dec"]*1000),
            "pace_feedback_rx_bps":round(v["rx"]*8),"pace_feedback_fps_milli":round(v["fps"]*1000),
            "pace_flow_blocked_ns":round(session.flow.blocked*1e9),
            "pace_rtt_min_ns":round(session.flow.rtt_min()*1e9),
            "pace_rtt_recent_ns":round(session.flow.rtt_recent()*1e9)}
class FlowWaitReason:
    """Bounded numeric credit wait aggregate, only for opt-in frame receipts.

    Reasons are count=1 and byte budget=2 (both may hold). ACK aggregates are
    valid received fence sequences, not application content; no per-ACK list
    is retained. All durations use the same local monotonic clock.
    """
    def __init__(self):
        self.start = perf_counter_ns()
        self.last_ack_at = None
        self.row = {
            "flow_wait_reason_mask": 0, "flow_wait_first_reason": 0,
            "flow_wait_iterations": 0, "flow_wait_first_count": 0,
            "flow_wait_first_bytes": 0, "flow_wait_first_budget": 0,
            "flow_wait_first_oldest_seq": 0, "flow_wait_first_newest_seq": 0,
            "flow_wait_max_count": 0, "flow_wait_max_bytes": 0,
            "flow_wait_min_budget": 0, "flow_wait_max_budget": 0,
            "flow_wait_acks": 0, "flow_wait_fences_released": 0,
            "flow_wait_bytes_released": 0, "flow_wait_first_ack_seq": 0,
            "flow_wait_last_ack_seq": 0, "flow_wait_first_ack_ns": 0,
            "flow_wait_last_ack_ns": 0, "flow_wait_ack_resume_max_ns": 0,
            "flow_wait_timeouts": 0, "flow_wait_path_swaps": 0,
            "flow_wait_byte_pressure_ns": 0, "flow_wait_count_pressure_ns": 0,
            "flow_wait_end_count": 0, "flow_wait_end_bytes": 0,
            "flow_wait_elapsed_ns": 0,
        }

    def pressure(self, flow, mask, budget):
        r = self.row
        r["flow_wait_reason_mask"] |= mask
        if not r["flow_wait_iterations"]:
            r.update(flow_wait_first_reason=mask, flow_wait_first_count=len(flow.inflight),
                     flow_wait_first_bytes=flow.bytes, flow_wait_first_budget=budget,
                     flow_wait_first_oldest_seq=flow.inflight[0][0],
                     flow_wait_first_newest_seq=flow.inflight[-1][0],
                     flow_wait_min_budget=budget)
        r["flow_wait_iterations"] += 1
        r["flow_wait_max_count"] = max(r["flow_wait_max_count"], len(flow.inflight))
        r["flow_wait_max_bytes"] = max(r["flow_wait_max_bytes"], flow.bytes)
        r["flow_wait_min_budget"] = min(r["flow_wait_min_budget"], budget)
        r["flow_wait_max_budget"] = max(r["flow_wait_max_budget"], budget)
        self.last_ack_at = None

    def ack(self, seq, fences, size):
        r = self.row
        now = perf_counter_ns()
        if not r["flow_wait_acks"]:
            r["flow_wait_first_ack_seq"] = seq
            r["flow_wait_first_ack_ns"] = now - self.start
        r["flow_wait_acks"] += 1
        r["flow_wait_fences_released"] += fences
        r["flow_wait_bytes_released"] += size
        r["flow_wait_last_ack_seq"] = seq
        r["flow_wait_last_ack_ns"] = now - self.start
        self.last_ack_at = now

    def woke(self, timed_out, by_bytes, duration):
        r = self.row
        r["flow_wait_byte_pressure_ns" if by_bytes else "flow_wait_count_pressure_ns"] += round(duration*1e9)
        if timed_out:
            r["flow_wait_timeouts"] += 1
        if self.last_ack_at is not None:
            r["flow_wait_ack_resume_max_ns"] = max(
                r["flow_wait_ack_resume_max_ns"], perf_counter_ns() - self.last_ack_at)

    def finish(self, flow):
        self.row.update(flow_wait_end_count=len(flow.inflight), flow_wait_end_bytes=flow.bytes,
                        flow_wait_elapsed_ns=perf_counter_ns()-self.start)


class FrameWireTiming:
    def __init__(self, limit=1024):
        self.rows=deque(maxlen=limit)
        self.count=0

    def before(self, writer, size):
        stream=getattr(writer, "_stream", None)
        raw=getattr(stream, "_writer", None)
        cursor=getattr(raw, "wire_cursor", None)
        row={"wire_mapping":"unavailable", "app_bytes":size}
        if type(cursor) is not int or stream is None:
            return row,None
        row["wire_mapping"]="ambiguous"
        if stream.state!="attached" or stream.sent!=stream.tx:
            return row,None
        return row,(stream,raw,cursor,stream.tx,stream.swaps)

    def written(self,row,before):
        if before is None:return
        stream,raw,cursor,app,generation=before
        size=row["app_bytes"]
        end=getattr(raw,"wire_cursor",None)
        expected=size+25*((size+CHUNK-1)//CHUNK)
        if (stream._writer is raw and stream.state=="attached" and stream.swaps==generation
            and stream.tx==app+size and stream.sent==stream.tx and end==cursor+expected):
            port=getattr(raw,"wire_loopback_source_port",None)
            row.update(wire_start=cursor,wire_end=end,wire_generation=generation,
                       app_start=app,app_end=app+size,wire_records=(size+CHUNK-1)//CHUNK)
            if type(port) is int and 0<port<=65535:
                row.update(wire_mapping="exact",loopback_source_port=port)

    def confirm(self,row,before):
        if before is not None and row.get("wire_mapping")=="exact":
            stream,raw,_,_,generation=before
            if stream._writer is not raw or stream.swaps!=generation or stream.state!="attached":
                row["wire_mapping"]="ambiguous"

    def record(self,row):
        self.count+=1
        self.rows.append(dict(row))

    def summary(self):
        return {"version":1,"unit":"ns","count":self.count,"dropped":self.count-len(self.rows),
                "rows":list(self.rows)}
