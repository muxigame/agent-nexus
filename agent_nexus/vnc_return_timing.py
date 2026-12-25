"""Explicit opt-in return path byte ranges/timing only; never parses or retains frame contents."""
from collections import deque
from time import perf_counter_ns

from .host_wire_timing import consumed


class ReturnTiming:
    def __init__(self, clock=perf_counter_ns, limit=4096, span_limit=8192):
        self.clock = clock
        self.zero = clock()
        self.limit = limit
        self.span_limit = span_limit
        self.rows = deque()
        self.count = self.dropped = self.spans = self.ws_tail = 0

    def now(self):
        return self.clock()-self.zero

    def relative(self, ns):
        return None if ns is None else ns-self.zero

    def begin(self, ready, reader, length, unchanged):
        self.count += 1
        row = {"ordinal": self.count, "read_ready": ready, "read_complete": self.now(),
               "ws_start": self.ws_tail, "mapping": "ambiguous" if not unchanged else "unavailable",
               "ranges":[]}
        end=consumed(reader)
        if end is None or end<length:
            return row
        start=end-length
        row.update(app_start=start,app_end=end)
        if not unchanged:
            return row
        spans=reader._wire_ranges.cover(start,end)
        if spans is None:
            return row
        row["mapping"]="exact"  # WS/app offsets, not necessarily complete encrypted records
        for span in spans:
            a,b,ws,we,raw,auth,generation,exact,port,accepted=span
            overlap_start=max(start,a)
            overlap_end=min(end,b)
            valid=(ws is not None and we is not None and raw is not None and auth is not None
                   and accepted is not None and type(port) is int and 1<=port<=65535)
            row["ranges"].append({"app_start":a,"app_end":b,"overlap_start":overlap_start,"overlap_end":overlap_end,
                                  "wire_start":ws,"wire_end":we,"wire_generation":generation,
                                  "loopback_source_port":port,"raw_complete":self.relative(raw),
                                  "auth_complete":self.relative(auth),"resume_accept":self.relative(accepted),
                                  "mapping":"exact" if valid and exact and a==overlap_start and b==overlap_end
                                            else "ambiguous" if valid else "unavailable"})
        return row

    def ws_begin(self,row):
        if "ws_send_begin" not in row:
            row["ws_send_begin"]=self.now()

    def ws_done(self,row,length):
        self.ws_tail+=length
        row["ws_end"]=self.ws_tail
        row["ws_send_end"]=self.now()

    def finish(self,row,expected_length):
        if row.get("ws_end",-1)-row["ws_start"]!=expected_length:
            row["mapping"]="ambiguous"
        count=len(row["ranges"])
        while self.rows and (len(self.rows)>=self.limit or self.spans+count>self.span_limit):
            self.spans-=len(self.rows.popleft()["ranges"])
            self.dropped+=1
        if count>self.span_limit:
            row["ranges"]=[]
            row["mapping"]="unavailable"
            count=0
        self.rows.append(row)
        self.spans+=count

    def summary(self):
        return {"version":1,"unit":"ns","count":self.count,"dropped":self.dropped,
                "span_count":self.spans,"ws_bytes":self.ws_tail,"rows":list(self.rows)}
