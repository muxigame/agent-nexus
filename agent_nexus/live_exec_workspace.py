"""Bounded, owner-only metadata from normal Workspace execution receipts."""
from collections import deque
from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import RLock
from time import monotonic
from .live_exec_summary import safe_summary
from .live_exec_audit_gateway import reply_status
from .live_exec_audit_scope import negotiated_device,resolve_live_workspace

TOOLS=frozenset(("exec_command","exec_wait","exec_kill"))
_SAFE_NAMES=frozenset(("git","python","python3","node","npm","py","dotnet","cargo","go","pytest","rg"))
RECENT_SECONDS=45
HISTORY_LIMIT=40
# Fresh exec_wait receipts extend this. Without any receipt no listener can
# know the process is still alive indefinitely or claim that it completed.
RUNNING_SECONDS=300

@dataclass
class _Command:
    ident:str
    seq:int
    grant:str
    summary:str
    started:float
    until:float
    state:str="request_pending"
    session:int|None=None
    finished:float|None=None
    exit_code:int|None=None

@dataclass
class _Workspace:
    ident:str
    peer:object
    latest:_Command
    history:deque=field(default_factory=lambda: deque(maxlen=HISTORY_LIMIT))

class OwnerWorkspaceExec:
    enabled=True

    def __init__(self,gateway,allowed,valid_grant,grant_for_request,*,clock=monotonic):
        self.gateway=gateway
        self.allowed={actor:frozenset(devices) for actor,devices in allowed.items()}
        self.valid_grant=valid_grant
        self.grant_for_request=grant_for_request
        self.clock=clock
        self._lock=RLock()
        self._runs={}
        from .live_exec_queue import ExecObservationQueue
        self.events=ExecObservationQueue(self)
        self.enabled_devices=frozenset(d for devices in self.allowed.values() for d in devices)

    def _valid(self,key,peer,grant,valid_grant=None):
        actor,device,handle=key
        if device not in self.allowed.get(actor,()) or not grant:
            return False
        if not negotiated_device(self.gateway.hub,peer,enabled=True) or peer.locked:
            return False
        device_row=self.gateway.store.device(device)
        row=resolve_live_workspace(self.gateway.store,handle)
        return bool(device_row and not device_row.get("revoked_at")
                    and row and row["client_id"]==actor and row["agent_id"]==device
                    and (valid_grant or self.valid_grant)(actor,grant))

    def _trim(self,now):
        for key,run in list(self._runs.items()):
            active_old=any(x.state=="device_running" and x.until>now for x in run.history)
            if run.latest.until<=now and not active_old:
                self._runs.pop(key,None)

    def is_eligible_request(self,actor,peer,handle,tool):
        return tool in TOOLS and bool(handle) and peer.agent_id in self.allowed.get(actor,())

    def begin(self,actor,peer,handle,tool,args):
        if not self.is_eligible_request(actor,peer,handle,tool):
            return None
        value=safe_summary(args.get("cmd")) if tool=="exec_command" else args.get("session_id")
        return self.begin_prepared(actor,peer,handle,tool,self.grant_for_request(actor),value)

    def begin_prepared(self,actor,peer,handle,tool,grant,value,*,observed_at=None):
        key=(actor,peer.agent_id,handle)
        with self._lock:
            if not self._valid(key,peer,grant):
                return None
            now=self.clock()
            self._trim(now)
            run=self._runs.get(key)
            if run is not None and run.peer is not peer:
                del self._runs[key]
                run=None
            if tool=="exec_command":
                if run is None and len(self._runs)>=128:
                    return None
                seq=run.latest.seq+1 if run else 1
                started=now if observed_at is None else min(now,observed_at)
                latest=_Command(token_urlsafe(10),seq,grant,value,started,started+RECENT_SECONDS)
                if run:
                    run.latest=latest
                else:
                    run=self._runs[key]=_Workspace(token_urlsafe(12),peer,latest)
                run.history.appendleft(latest)
                return (key,latest.ident,tool,grant)
            sid=value
            if run is None or type(sid) is not int or sid<=0:
                return None
            matches=[x for x in run.history if x.until>now and x.session==sid
                     and x.state=="device_running" and x.grant==grant]
            return (key,matches[0].ident,tool,grant) if len(matches)==1 else None

    def sent(self,marker):
        with self._lock:
            item=self._lookup(marker)
            if item and item.state=="request_pending":
                item.state="gateway_sent"

    def _lookup(self,marker):
        key,ident,_,grant=marker
        run=self._runs.get(key)
        if not run:
            return None
        # A late result updates its own historical command only.
        item=next((x for x in run.history if x.ident==ident and x.grant==grant),None)
        if item is None or item.until<=self.clock() or not self._valid(key,run.peer,grant):
            return None
        return item

    def finish(self,marker,result):
        state,code=reply_status(result)
        session=result["structuredContent"]["session_id"] if state=="device_running" else None
        self.finish_prepared(marker,state,code,session)

    def finish_prepared(self,marker,state,code,session,*,observed_at=None):
        tool=marker[2]
        with self._lock:
            item=self._lookup(marker)
            if not item or item.finished is not None:
                return
            if (tool=="exec_wait" and state=="device_running"
                    and item.session!=session):
                state="unconfirmed"
            if tool=="exec_kill":
                state="device_terminated" if state=="device_exit" else "unconfirmed"
            now=self.clock()
            moment=now if observed_at is None else max(item.started,min(now,observed_at))
            item.state=state
            if state=="device_running":
                item.session=session
                item.until=moment+RUNNING_SECONDS
            else:
                item.session=None
                item.finished=moment
                item.until=item.finished+RECENT_SECONDS
                item.exit_code=code

    def availability(self,device):
        if device not in self.enabled_devices:
            return False,"not_allowed"
        row=self.gateway.store.device(device)
        if not row or row.get("revoked_at"):
            return False,"not_authorized"
        peer=self.gateway.hub.peers.get(device)
        if peer is None or peer._closed:
            return True,"offline"
        if peer.locked:
            return True,"locked"
        if not negotiated_device(self.gateway.hub,peer,enabled=True):
            return True,"unsupported"
        return True,"ready"

    def owner_payload(self,device):
        enabled,availability=self.availability(device)
        return {"enabled":enabled,"availability":availability,
                "sessions":self.shared_for_owner(device)}

    def shared_for_owner(self,device):
        with self._lock:
            now=self.clock()
            self._trim(now)
            rows=[]
            grants={}
            def valid(actor,grant):
                key=actor,grant
                if key not in grants:
                    grants[key]=self.valid_grant(actor,grant)
                return grants[key]
            for key,run in list(self._runs.items()):
                if key[1]!=device:
                    continue
                if not self._valid(key,run.peer,run.latest.grant,valid):
                    del self._runs[key]
                    continue
                if run.latest.until<=now and not any(x.state=="device_running" and x.until>now
                       and valid(key[0],x.grant) for x in run.history):
                    del self._runs[key]
                    continue
                def project(item):
                    state="unconfirmed" if item.finished is None and item.until<=now else item.state
                    cmd={"id":item.ident,"seq":item.seq,"summary":item.summary,"state":state,
                         "age_ms":max(0,int((now-item.started)*1000))}
                    if item.finished is not None:
                        cmd["completed_age_ms"]=max(0,int((now-item.finished)*1000))
                        cmd["duration_ms"]=max(0,int((item.finished-item.started)*1000))
                    if item.exit_code is not None:
                        cmd["exit_code"]=item.exit_code
                    return cmd

                history=[project(x) for x in run.history if valid(key[0],x.grant)]
                rows.append({"id":run.ident,"device_id":device,"state":"active","task_label":"Workspace \u4f1a\u8bdd",
                             "commands":[project(run.latest)],"history":history})
            return rows
