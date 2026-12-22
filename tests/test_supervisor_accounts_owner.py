from __future__ import annotations

import asyncio
import json
import os
import sys

import psutil
import pytest

from agent_nexus.supervisor_intent import Ledger
from agent_nexus.supervisor_pipe import MAX_LINE, PipeClient, WorkerRejected


pytestmark=pytest.mark.skipif(sys.platform!="win32",reason="Windows private owner pipe")


OWNER_FIXTURE=r"""
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import sys
from agent_nexus import accounts, supervisor_accounts, supervisor_owner, supervisor_recovery
from agent_nexus.supervisor_intent import Intent, ProcessEpoch

root=Path(sys.argv[1])
controller=ProcessEpoch(int(sys.argv[2]),float(sys.argv[3]))
accounts.local_users=lambda:[{"name": x} for x in ("fixture-old", "fixture-new", "active", "SYSTEM")]
RealSession=supervisor_recovery.RecoverySession

class FixtureRecovery(RealSession):
    def __init__(self,root,controller):
        super().__init__(root,controller)
        self._put("fixture-a",Intent("running","a"*64,"b"*32,ProcessEpoch(101,1.0)))

class FixtureAuthority(supervisor_accounts.WindowsAccountAuthority):
    def supported(self): return True
    def target(self,label):
        value=(root/"synthetic-active.txt").read_text().strip()
        return "scope-"+value if value!="missing" else None
    def may_move(self,target): return target is not None
    def proof(self,rt):
        return ProcessEpoch(rt.pid,rt.create_time) if rt.proved else None
    def restart(self,sup,name,proof,target):
        assert self.proof(sup.rt[name])==proof
        with (root/"synthetic-moves.txt").open("a") as out:
            out.write(name+"\n")
        if name=="fixture-b":
            raise OSError("synthetic restart failed")
        sup.rt[name].pid+=100
        sup.rt[name].create_time+=1

class FixtureSupervisor:
    def __init__(self,root):
        self.cfg=SimpleNamespace(root=root)
        self.specs={key:SimpleNamespace(observed=(key=="fixture-observer"))
                    for key in ("fixture-a","fixture-b","fixture-foreign","fixture-observer")}
        self.rt={key:SimpleNamespace(proc=object(),pid=101+i,create_time=1.0,want_running=True,restart_at=None,
                  proved=(key!="fixture-foreign")) for i,key in enumerate(self.specs)}
        self._stop=Event()
        self._thread=None
    def run_background(self): pass
    def rescan(self): pass
    def tick(self): pass
    def shutdown(self): self._stop.set()

supervisor_owner.Supervisor=FixtureSupervisor
supervisor_accounts.WindowsAccountAuthority=FixtureAuthority
supervisor_recovery.RecoverySession=FixtureRecovery
supervisor_owner.own(root,sys.stdin.buffer,sys.stdout.buffer,controller=controller)
"""


@pytest.mark.asyncio
async def test_real_owner_account_rpc_reports_partial_dirty_and_deduplicates(tmp_path):
    root=tmp_path.resolve()
    cfg=root/"agent-nexus.json"
    cfg.write_text(json.dumps({"accounts":{"mcp":"fixture-old","terminal":"fixture-old"},"untouched":123}))
    stamp=root/"synthetic-active.txt"
    stamp.write_text("one")
    proc=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",OWNER_FIXTURE,str(root),
        str(os.getpid()),repr(psutil.Process().create_time()),stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=MAX_LINE)
    ctl=PipeClient(proc)
    try:
        await ctl.call("hello",{"protocol":1},7)
        old=(await ctl.call("accounts_state",{},3))["body"]["revision"]
        assert (await ctl.call("accounts_apply",{"expected_revision":"wrong","changes":{"mcp":"fixture-new"}}))["status"]==409
        assert not (root/"synthetic-moves.txt").exists()
        reply=await ctl.call("accounts_apply",{"expected_revision":old,"changes":{"mcp":"fixture-new"}})
        assert reply["status"]==207 and reply["body"]["outcome"]=="partial"
        assert [row["outcome"] for row in reply["body"]["services"]]==["restarted","failed","unverified"]
        assert Ledger(root).read().services["fixture-a"].state=="pending"
        assert json.loads(cfg.read_text())=={"accounts":{"mcp":"fixture-new","terminal":"fixture-old"},"untouched":123}
        stale=await ctl.call("accounts_apply",{"expected_revision":old,"changes":{"mcp":"fixture-old"}})
        assert stale["status"]==409
        with pytest.raises(WorkerRejected):
            await ctl.call("active_session_changed",{"uid":13})
        assert (root/"synthetic-moves.txt").read_text().splitlines()==["fixture-a","fixture-b"]
        assert (await ctl.call("active_session_changed",{}))["body"]["services"]==[]
        stamp.write_text("two")
        event=await ctl.call("active_session_changed",{})
        assert event["status"]==207 and event["body"]["outcome"]=="partial"
        assert (await ctl.call("active_session_changed",{}))["body"]["services"]==[]
        assert (root/"synthetic-moves.txt").read_text().splitlines()==["fixture-a","fixture-b"]*2
        stamp.write_text("missing")
        lost=await ctl.call("active_session_changed",{})
        assert lost["status"]==207 and all(row["outcome"]=="unverified" for row in lost["body"]["services"])
        assert (root/"synthetic-moves.txt").read_text().splitlines()==["fixture-a","fixture-b"]*2
        await ctl.call("close",{},5)
        assert await asyncio.wait_for(proc.wait(),5)==0
    finally:
        if proc.returncode is None:
            proc.terminate()
            await asyncio.wait_for(proc.wait(),5)
