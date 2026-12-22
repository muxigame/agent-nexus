from __future__ import annotations

import asyncio
import json
import os
import socket
import sys

import psutil
import pytest

from agent_nexus.supervisor_intent import Ledger
from agent_nexus.supervisor_pipe import MAX_LINE, PipeClient, WorkerUnavailable
from agent_nexus.supervisor_recovery import trial_identity


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows owner and Job")


def test_system_active_or_unknown_has_no_restart_identity(tmp_path,monkeypatch):
    from agent_nexus import winsession
    config=tmp_path/"agent-nexus.json"
    monkeypatch.setattr(winsession,"process_logon_scope",lambda pid=None:("S-1-5-18",0,0,900))
    config.write_text(json.dumps({"accounts":{"mcp":"active"}}),encoding="utf-8")
    assert trial_identity(tmp_path) is None
    config.write_text(json.dumps({"accounts":{"mcp":"SYSTEM"}}),encoding="utf-8")
    first=trial_identity(tmp_path)
    assert first is not None
    monkeypatch.setattr(winsession,"process_logon_scope",lambda pid=None:("S-1-5-18",0,0,901))
    assert trial_identity(tmp_path) not in {None,first}
    monkeypatch.setattr(winsession,"process_logon_scope",lambda pid=None:None)
    assert trial_identity(tmp_path) is None


OWNER = """
import sys
from pathlib import Path
from agent_nexus.supervisor_owner import own
from agent_nexus.supervisor_intent import ProcessEpoch
root=Path(sys.argv[1])
controller=ProcessEpoch(int(sys.argv[2]),float(sys.argv[3]))
if len(sys.argv) == 5 and sys.argv[4] == "scope-fixture":
    import json,os,psutil
    from agent_nexus import paths,winsession
    from agent_nexus.supervisor_intent import Ledger
    from agent_nexus.supervisor_recovery import RecoverySession,trial_identity,verified_controller
    expected=json.loads(sys.stdin.buffer.readline())
    original_init,original_recover=RecoverySession.__init__,RecoverySession.recover
    def witness(self, location, declared):
        previous=Ledger(location).read()
        row=previous.services.get("fixture") if previous else None
        parent=psutil.Process(os.getppid())
        scope=winsession.process_logon_scope()
        current=trial_identity(location,declared)
        report={"scope_present":scope is not None,
                "sid_same_as_fixture_parent":bool(scope and expected["scope"] and scope[0]==expected["scope"][0]),
                "session_same_as_fixture_parent":bool(scope and expected["scope"] and scope[1]==expected["scope"][1]),
                "logon_same_as_fixture_parent":bool(scope and expected["scope"] and list(scope[2:])==expected["scope"][2:]),
                "parent_pid_same":parent.pid==expected["pid"],
                "parent_birth_same":parent.create_time()==expected["born"],
                "policy_same":paths.read_config(location).get("accounts",{}).get("mcp")==expected["policy"],
                "prior_row_present":row is not None,"identity_present":current is not None,
                "controller_proved":verified_controller(declared)==declared,
                "prior_identity_matches":bool(row and current==row.identity_generation)}
        self._fixture_witness=report
        original_init(self,location,declared)
        report["retained"]=("fixture" in self.state.services)
    def recover(self,sup):
        report=self._fixture_witness
        row=self.state.services.get("fixture")
        if row is not None:
            report["contract_matches"]=self._contract(sup,"fixture")==row.contract
            if row.process is not None:
                report["ownership"]=self._ownership(sup,"fixture",row.process)[0].value
        original_recover(self,sup)
        result=self.state.services.get("fixture")
        report["running_after_reconcile"]=bool(result and result.state=="running")
        report["recovery_consumed"]=bool(result and result.recovered)
        print("owner-scope-fixture "+json.dumps(report),file=sys.stderr,flush=True)
    RecoverySession.__init__,RecoverySession.recover=witness,recover
own(root,sys.stdin.buffer,sys.stdout.buffer,controller=controller)
"""
SERVER = """
import socket,sys,pathlib
port=int(sys.argv[1])
with socket.socket() as listener:
    listener.bind(("127.0.0.1",port))
    listener.listen()
    with pathlib.Path("starts.txt").open("a",encoding="ascii") as log:
        log.write("start\\n")
    while True:
        c,_=listener.accept()
        c.close()
"""


@pytest.mark.asyncio
async def test_controller_rejects_right_pid_with_wrong_birth_before_journal(tmp_path):
    root=tmp_path.resolve()
    process=psutil.Process()
    worker=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",OWNER,str(root),str(process.pid),
              repr(process.create_time()+1),stdin=asyncio.subprocess.PIPE,
              stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=MAX_LINE)
    try:
        with pytest.raises(WorkerUnavailable):
            await PipeClient(worker).call("hello",{"protocol":1},5)
        assert await asyncio.wait_for(worker.wait(),5)!=0
        assert Ledger(root).read() is None
    finally:
        if worker.returncode is None:
            worker.terminate()
            await asyncio.wait_for(worker.wait(),5)


def _port():
    with socket.socket() as check:
        check.bind(("127.0.0.1",0))
        return check.getsockname()[1]


async def _until(call, seconds=5):
    async with asyncio.timeout(seconds):
        while True:
            found = await call()
            if found:
                return found
            await asyncio.sleep(.06)


def _alive(epoch):
    try:
        return psutil.Process(epoch.pid).create_time() == epoch.born
    except psutil.NoSuchProcess:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["crash-once", "eof", "clean", "account-change", "stopped"])
async def test_recovery_only_restarts_proven_owned_fixture_once(tmp_path,kind):
    root=tmp_path/"isolated"
    scan=root/"scan"
    scan.mkdir(parents=True)
    (scan/"serve.py").write_text(SERVER,encoding="utf-8")
    port=_port()
    cfg={"builtins":False,"plugin_paths":["scan"],"accounts":{"mcp":"SYSTEM"},
         "plugins":{"fixture":{"dir":"scan","command":[sys.executable,"-B","serve.py","{port}"],
            "host":"127.0.0.1","port":port,"enabled":True,"autostart":False,"autorestart":False}}}
    config=root/"agent-nexus.json"
    config.write_text(json.dumps(cfg),encoding="utf-8")
    assert trial_identity(root) is not None
    processes=[]
    epochs=[]
    ledger=Ledger(root)

    async def launch():
        debug=os.environ.get("ANX_TEST_RECOVERY_IDENTITY")=="1"
        proc=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",OWNER,str(root),
              str(os.getpid()),repr(psutil.Process().create_time()),*(["scope-fixture"] if debug else []),stdin=asyncio.subprocess.PIPE,
              stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE if debug else asyncio.subprocess.DEVNULL,
              limit=MAX_LINE)
        processes.append(proc)
        if debug:
            from agent_nexus import winsession
            # Private memory/anonymous pipe only; never print tokens, names or hashes.
            view={"pid":os.getpid(),"born":psutil.Process().create_time(),"scope":winsession.process_logon_scope(),
                  "policy":cfg["accounts"]["mcp"]}
            proc.stdin.write(json.dumps(view).encode()+b"\n")
            await proc.stdin.drain()
        client=PipeClient(proc)
        await client.call("hello",{"protocol":1},7)
        if debug:
            async with asyncio.timeout(2):
                while True:
                    line=await proc.stderr.readline()
                    assert line
                    if line.startswith(b"owner-scope-fixture "):
                        data=json.loads(line.split(b" ",1)[1])
                        break
            allowed={"owned","empty","foreign","unknown"}
            assert all(type(v) is bool or (k=="ownership" and v in allowed) for k,v in data.items())
            print("owner-scope-fixture",json.dumps(data,sort_keys=True),flush=True)
        return proc,client

    async def started(count):
        receipt=scan/"starts.txt"
        return receipt.read_text().count("start")>=count if receipt.is_file() else False

    async def ended(epoch):
        return not _alive(epoch)

    try:
        first, one=await launch()
        await one.call("start",{"name":"fixture"},7)
        await _until(lambda: started(1))
        intent=ledger.read().services["fixture"]
        assert intent.state=="running" and intent.process is not None
        epochs.append(intent.process)
        if kind=="clean":
            await one.call("close",{},8)
        elif kind=="eof":
            first.stdin.close()
        elif kind=="stopped":
            await one.call("stop",{"name":"fixture"},8)
            assert ledger.read().services["fixture"].state=="stopped"
            first.terminate()
        else:
            first.terminate()
        await asyncio.wait_for(first.wait(),8)
        await _until(lambda: ended(intent.process))
        assert ledger.read().clean is (kind=="clean")
        if kind=="account-change":
            cfg["accounts"]["mcp"]="root"
            config.write_text(json.dumps(cfg),encoding="utf-8")
        second,two=await launch()
        if kind in {"eof","crash-once"}:
            await _until(lambda: started(2))
            recovered=ledger.read().services["fixture"]
            assert recovered.recovered and recovered.state=="running"
            epochs.append(recovered.process)
            assert recovered.process != intent.process and not _alive(intent.process)
            assert _alive(recovered.process)
            second.terminate()
            await asyncio.wait_for(second.wait(),8)
            await _until(lambda: ended(recovered.process))
            third,three=await launch()
            rows=await three.call("snapshot",{},5)
            assert rows[0]["pid"] is None
            assert (scan/"starts.txt").read_text().count("start")==2
            await three.call("close",{},8)
            await asyncio.wait_for(third.wait(),8)
        else:
            rows=await two.call("snapshot",{},5)
            assert rows[0]["pid"] is None
            assert (scan/"starts.txt").read_text().count("start")==1
            await two.call("close",{},8)
            await asyncio.wait_for(second.wait(),8)
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.terminate()
                await asyncio.wait_for(proc.wait(),8)
        for epoch in epochs:
            if epoch is not None:
                await _until(lambda: ended(epoch))
