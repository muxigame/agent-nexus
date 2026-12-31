"""Bounded FIFO bridge for owner-side observation. No IO on the tool path."""
import asyncio
from collections import deque
from secrets import token_urlsafe

from .live_exec_audit_gateway import reply_status
from .live_exec_summary import safe_summary

QUEUE_CAPACITY=256
IN_FLIGHT_CAPACITY=256

class ExecObservationQueue:
    def __init__(self, observer, *, capacity=QUEUE_CAPACITY):
        self.observer=observer
        self.capacity=capacity
        self.pending=deque()
        self.inflight={}
        self.task=None
        self.dropped=0

    def push(self,event):
        if len(self.pending)>=self.capacity:
            self.dropped+=1
            return False
        loop=asyncio.get_running_loop()
        self.pending.append(event)
        if self.task is None or self.task.done():
            self.task=loop.create_task(self._run())
        return True

    def start(self,actor,peer,handle,tool,args):
        if not self.observer.is_eligible_request(actor,peer,handle,tool):
            return None
        grant=self.observer.grant_for_request(actor)
        if not grant:
            return None
        if tool=="exec_command":
            value=safe_summary(args.get("cmd"))
        else:
            value=args.get("session_id")
            if type(value) is not int or value<=0:
                return None
        ticket=token_urlsafe(10)
        return ticket if self.push(("start",ticket,actor,peer,handle,tool,grant,value,self.observer.clock())) else None

    def sent(self,ticket):
        self.push(("sent",ticket))

    def finish(self,ticket,result,*,final=True):
        state,code=reply_status(result)
        sid=result["structuredContent"]["session_id"] if state=="device_running" else None
        # Only fixed state, verified numeric receipt data, and an opaque key pass
        # here; MCPActivity adds what a call answered as an event of its own.
        self.push(("finish",ticket,state,code,sid,final,self.observer.clock()))

    async def drain_for_owner(self):
        # Owner UI may wait briefly to avoid showing a stale frame immediately
        # after a call. Callers dispatching tools never await the queue.
        if self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task),timeout=.035)
            except TimeoutError:
                pass

    async def _run(self):
        while self.pending:
            event=self.pending.popleft()
            try:
                await asyncio.to_thread(self._process,event)
            except Exception:
                self.dropped+=1

    def _process(self,event):
        kind,ticket,*rest=event
        if kind=="start":
            actor,peer,handle,tool,grant,value,observed_at=rest
            if len(self.inflight)>=IN_FLIGHT_CAPACITY:
                # A missing end receipt cannot cause an unbounded ticket map.
                self.inflight.pop(next(iter(self.inflight)))
            marker=self.observer.begin_prepared(actor,peer,handle,tool,grant,value,observed_at=observed_at)
            if marker:
                self.inflight[ticket]=marker
        elif kind=="sent" and ticket in self.inflight:
            self.observer.sent(self.inflight[ticket])
        elif kind=="answer" and ticket in self.inflight:
            self.observer.answered(self.inflight[ticket],rest[0])
        elif kind=="finish" and ticket in self.inflight:
            marker=self.inflight[ticket]
            state,code,session,final,observed_at=rest
            self.observer.finish_prepared(marker,state,code,session,observed_at=observed_at)
            if final:
                self.inflight.pop(ticket,None)
