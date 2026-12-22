from types import SimpleNamespace

from agent_nexus.live_exec_workspace import HISTORY_LIMIT,OwnerWorkspaceExec,safe_summary

def fixture():
    now=[100.]
    grant=["fixed-grant"]
    valid={"fixed-grant","renewed"}
    peer=SimpleNamespace(agent_id="device",locked=False,_closed=False,enrolled_via="invite",features=("exec-audit/1",))
    row={"expires_at":9999,"client_id":"oauth","agent_id":"device"}
    gateway=SimpleNamespace(hub=SimpleNamespace(peers={"device":peer}),store=SimpleNamespace(
        clock=lambda:now[0], device=lambda d:{"id":d},handle_record=lambda h:row if h=="handle" else None))
    audit=OwnerWorkspaceExec(gateway,{"oauth":["device"]},lambda a,g:g in valid,lambda a:grant[0],clock=lambda:now[0])
    return audit,peer,now,grant,valid

def invoke(audit,peer,cmd="git status"):
    return audit.begin("oauth",peer,"handle","exec_command",{"cmd":cmd})

def result(**data):
    return {"structuredContent":data}

def test_out_of_order_completion_updates_only_history():
    audit,peer,now,_,_=fixture()
    first=invoke(audit,peer)
    audit.sent(first)
    audit.finish(first,result(session_id=3))
    old_wait=audit.begin("oauth",peer,"handle","exec_wait",{"session_id":3})
    now[0]+=1
    second=invoke(audit,peer,"git --version")
    audit.sent(second)
    audit.finish(second,result(session_id=4))
    now[0]+=2
    audit.finish(old_wait,result(exit_code=9))
    row=audit.shared_for_owner("device")[0]
    assert row["commands"]==[row["history"][0]]
    assert row["commands"][0]["seq"]==2 and row["commands"][0]["state"]=="device_running"
    old=row["history"][1]
    assert old["seq"]==1 and old["exit_code"]==9 and old["duration_ms"]==3000
    assert old["completed_age_ms"]==0
    audit.finish(second,result(exit_code=0))
    now[0]+=44
    assert audit.shared_for_owner("device")[0]["commands"][0]["completed_age_ms"]==44000
    now[0]+=2
    assert audit.shared_for_owner("device")==[]

def test_historical_limit_revocation_and_latest_per_workspace():
    audit,peer,_,grant,valid=fixture()
    for i in range(HISTORY_LIMIT+5):
        marker=invoke(audit,peer,"git status")
        audit.finish(marker,result(exit_code=0))
    row=audit.shared_for_owner("device")[0]
    assert len(row["history"])==HISTORY_LIMIT
    assert row["commands"][0]["seq"]==HISTORY_LIMIT+5
    grant[0]="renewed"
    latest=invoke(audit,peer,"node --version")
    audit.finish(latest,result(session_id=11))
    valid.remove("fixed-grant")
    rows=audit.shared_for_owner("device")
    assert len(rows)==1 and rows[0]["id"]==row["id"] and len(rows[0]["history"])==1
    valid.clear()
    assert not audit.shared_for_owner("device")

def test_actual_running_survives_recent_window_but_expires_without_receipt():
    audit,peer,now,_,_=fixture()
    first=invoke(audit,peer)
    audit.finish(first,result(session_id=51))
    now[0]+=5
    latest=invoke(audit,peer)
    audit.finish(latest,result(exit_code=0))
    now[0]+=60
    row=audit.shared_for_owner("device")[0]
    assert row["commands"][0]["state"]=="device_exit"
    assert row["history"][1]["state"]=="device_running"
    now[0]+=240
    assert not audit.shared_for_owner("device")

def test_terminals_never_guessed_and_summary_is_allowlisted():
    audit,peer,now,_,_=fixture()
    first=invoke(audit,peer,"git status && synthetic-private-token")
    audit.finish(first,result(session_id=7))
    kill=audit.begin("oauth",peer,"handle","exec_kill",{"session_id":7})
    audit.finish(kill,result(session_id=7))
    item=audit.shared_for_owner("device")[0]["commands"][0]
    assert item["state"]=="unconfirmed" and "exit_code" not in item
    assert item["summary"]=="git status \u2026 \u53c2\u6570\u9690\u85cf"
    assert safe_summary("different-secret")=="exec_command \u2026 \u53c2\u6570\u9690\u85cf"
    assert safe_summary("python -c sensitive")=="python \u2026 \u53c2\u6570\u9690\u85cf"
    assert safe_summary("python --version")=="python --version"

def test_owner_availability_is_not_a_blank_active_feed():
    audit,peer,_,_,_=fixture()
    assert audit.owner_payload("other")=={"enabled":False,"availability":"not_allowed","sessions":[]}
    assert audit.owner_payload("device")["availability"]=="ready"
    peer.locked=True
    assert audit.owner_payload("device")["availability"]=="locked"
    peer.locked=False
    peer.features=()
    assert audit.owner_payload("device")["availability"]=="unsupported"
    peer._closed=True
    assert audit.owner_payload("device")["availability"]=="offline"
    audit.gateway.store.device=lambda d:None
    assert audit.owner_payload("device")["availability"]=="not_authorized"
