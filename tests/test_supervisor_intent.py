from dataclasses import replace
import subprocess
import sys

import pytest

from agent_nexus.supervisor_intent import (
    Intent, JournalUnavailable, Ledger, Ownership, ProcessEpoch, Recovery, Snapshot, decide,
)


def prior(state="running"):
    assert state in ("running","pending","stopped")
    epoch=ProcessEpoch(123,1000.5) if state=="running" else None
    return Snapshot("1"*32,False,{"fixture":Intent(state,"2"*64,"3"*32,epoch)})


def decision(book, **kw):
    return decide(book,"fixture",**{
        "enabled":True,"contract":"2"*64,"identity_generation":"3"*32,"ownership":Ownership.EMPTY,**kw})


@pytest.mark.parametrize(("settings","verdict"),[
    ({},Recovery.START),
    ({"ownership":Ownership.OWNED,"current":ProcessEpoch(123,1000.5)},Recovery.KEEP),
    ({"ownership":Ownership.OWNED,"current":ProcessEpoch(123,1000.6)},Recovery.HOLD),
    ({"ownership":Ownership.EMPTY,"current":ProcessEpoch(123,1000.5)},Recovery.HOLD),
    ({"ownership":Ownership.UNKNOWN},Recovery.HOLD),
    ({"ownership":Ownership.FOREIGN},Recovery.HOLD),
    ({"contract":"4"*64},Recovery.HOLD),
    ({"identity_generation":"5"*32},Recovery.HOLD),
    ({"enabled":False},Recovery.HOLD),
    ({"enabled":"true"},Recovery.HOLD),
])
def test_recovery_requires_exact_known_preconditions(settings,verdict):
    assert decision(prior(),**settings) is verdict


def test_pending_stopped_and_clean_never_replay():
    assert decision(prior("pending")) is Recovery.HOLD
    assert decision(prior("stopped")) is Recovery.HOLD
    assert decision(replace(prior(),clean=True)) is Recovery.HOLD


def test_atomic_preimage_check_and_failed_replace(tmp_path,monkeypatch):
    journal=Ledger(tmp_path)
    old,new=prior(),prior("pending")
    assert journal.read() is None
    journal.write(None,old)
    assert journal.read()==old
    with pytest.raises(JournalUnavailable,match="preimage"):
        journal.write(None,new)
    with monkeypatch.context() as patch:
        def denied(*_):
            raise OSError("synthetic write failure")
        patch.setattr("agent_nexus.supervisor_intent.os.replace",denied)
        with pytest.raises(JournalUnavailable,match="commit"):
            journal.write(old,new)
    assert journal.read()==old
    assert not list(journal.path.parent.glob(".supervisor-intent-*.tmp"))
    journal.write(old,new)
    assert journal.read()==new and decision(journal.read()) is Recovery.HOLD


@pytest.mark.parametrize("bad",[
    b"truncated{", b'{"schema":1,"schema":1}', b'{"schema":2,"generation":"a","clean":true,"services":{}}',
    b"x"*(128*1024+1),
],ids=["truncated","duplicate","bad-schema","oversize"])
def test_bad_file_cannot_be_overwritten_as_a_fresh_owner(tmp_path,bad):
    journal=Ledger(tmp_path)
    journal.path.parent.mkdir()
    journal.path.write_bytes(bad)
    with pytest.raises(JournalUnavailable):
        journal.write(None,prior())
    assert journal.path.read_bytes()==bad


@pytest.mark.parametrize(("end","verdict"),[("crash", Recovery.START),("clean", Recovery.HOLD)])
def test_explicit_fixture_exit_leaves_distinct_recovery_state(tmp_path,end,verdict):
    # The child runs no managed service. Its own PID epoch is the fixture witness.
    code=r"""
import sys,psutil
from pathlib import Path
from agent_nexus.supervisor_intent import Ledger,Snapshot,Intent,ProcessEpoch
journal=Ledger(Path(sys.argv[1]))
proc=psutil.Process()
live=Snapshot("1"*32,False,{"fixture":Intent("running","2"*64,"3"*32,ProcessEpoch(proc.pid,proc.create_time()))})
journal.write(None,live)
if sys.argv[2]=="clean":
    journal.write(live,Snapshot("1"*32,True,{}))
    raise SystemExit(0)
# Deliberately bypass a graceful owner exit, not an actual app/service.
import os
os._exit(27)
"""
    done=subprocess.run([sys.executable,"-B","-c",code,str(tmp_path),end],timeout=10,capture_output=True)
    assert done.returncode==(0 if end=="clean" else 27)
    snapshot=Ledger(tmp_path).read()
    # EMPTY is a synthetic fact here; real native and listener reconciliation is not tested.
    assert decision(snapshot) is verdict
