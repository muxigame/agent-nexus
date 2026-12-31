from types import SimpleNamespace
from agent_nexus.live_mcp_activity import MCPActivity

def fixture():
    now=[100.]
    active={"grant"}
    rows={"h1":{"client_id":"client","agent_id":"device","expires_at":1000,
                "meta":{"mcp_activity_group":"f"*32}}}
    peer=SimpleNamespace(agent_id="device",_closed=False,locked=False)
    gw=SimpleNamespace(store=SimpleNamespace(handle_record=rows.get,clock=lambda:now[0]),
                       hub=SimpleNamespace(peers={"device":peer}))
    return MCPActivity(gw,lambda actor,grant:actor=="client" and grant in active,clock=lambda:now[0]),peer,rows,now,active

def test_explicit_retirement_preserves_only_peer_bound_historical_provenance():
    from agent_nexus.gateway_workspace import WorkspaceWrites

    activity, peer, stored, clock, active = fixture()
    # Even a legacy read-capable device can contribute historical activity.
    # Its retirement must not manufacture command control.
    stored["h1"]["workspace"] = "default"
    stored["h1"]["meta"]["workspace_actor"] = "verified-actor"
    writes = activity.gateway._workspace_writes = WorkspaceWrites(activity.gateway)
    writes.park("h1", peer, "verified-actor")
    stored.pop("h1")  # Commands on an expired handle can purge the persisted row.
    assert writes.observe("h1", "verified-actor", "exec_wait") is None
    assert writes.historical_activity("h1", "different-client", peer) is None

    key = activity.begin_prepared("client", peer, (None, "h1"), "file_read", "grant",
                                  ("safe summary", None, False), observed_at=clock[0])
    activity.finish_prepared(key, "tool_succeeded", None, None, observed_at=clock[0])
    rows = activity.owner_payload()["sessions"]
    assert len(rows) == 1 and rows[0]["source"] == "workspace-context"
    assert rows[0]["history"][0]["summary"] == "safe summary"
    assert activity.begin_prepared("client", peer, (None, "h1"), "report_progress", "grant",
                                   ("no new report", None, False), observed_at=clock[0]) is None

    replacement = SimpleNamespace(agent_id=peer.agent_id, _closed=False, locked=False)
    activity.gateway.hub.peers[peer.agent_id] = replacement
    assert writes.historical_activity("h1", "client", peer) is None
    assert writes.historical_activity("h1", "client", replacement) is None
    assert not activity.owner_payload()["sessions"]
    active.clear()


def test_unlinked_calls_with_same_grant_never_fake_connection():
    a,p,_,clock,_=fixture()
    for _ in range(2):
        key=a.begin_prepared("client",p,(None,None),"file_read","grant",("file_read",None,False),observed_at=clock[0])
        a.finish_prepared(key,"tool_succeeded",None,None,observed_at=clock[0])
    rows=a.owner_payload()["sessions"]
    assert len(rows)==2 and {x["source"] for x in rows}=={"unlinked-mcp-call"}
    assert len({x["id"] for x in rows})==2
    assert all("exit_code" not in x["history"][0] for x in rows)

def test_group_ttl_and_handle_expiry_refuse_late_revival():
    a,p,h,clock,_=fixture()
    key=a.begin_prepared("client",p,(None,"h1"),"file_read","grant",("file_read",None,False),observed_at=clock[0])
    a.finish_prepared(key,"tool_succeeded",None,None,observed_at=clock[0])
    assert a.owner_payload()["sessions"][0]["source"]=="workspace-context"
    clock[0]+=46
    a.finish_prepared(key,"tool_succeeded",None,None,observed_at=clock[0])
    assert not a.owner_payload()["sessions"]
    late=a.begin_prepared("client",p,(None,"h1"),"file_read","grant",("file_read",None,False),observed_at=clock[0])
    h["h1"]["expires_at"]=clock[0]
    a.finish_prepared(late,"tool_succeeded",None,None,observed_at=clock[0])
    assert not a.owner_payload()["sessions"]


def test_pending_receipt_after_45_seconds_is_still_valid_but_budget_expiry_is_unknown():
    a,p,_,clock,_=fixture()
    key=a.begin_prepared("client",p,(None,"h1"),"file_read","grant",("file_read",None,False),observed_at=clock[0])
    a.sent(key)
    clock[0]+=90
    assert a.owner_payload()["sessions"][0]["commands"][0]["state"]=="gateway_sent"
    a.finish_prepared(key,"tool_succeeded",None,None,observed_at=clock[0])
    row=a.owner_payload()["sessions"][0]["commands"][0]
    assert row["duration_ms"]==90000 and row["state"]=="tool_succeeded"
    second=a.begin_prepared("client",p,(None,"h1"),"file_read","grant",("file_read",None,False),observed_at=clock[0])
    clock[0]+=301
    row=a.owner_payload()["sessions"][0]["commands"][0]
    assert row["state"]=="unconfirmed" and row["completed_age_ms"]==1000 and "exit_code" not in row
    a.finish_prepared(second,"tool_succeeded",None,None,observed_at=clock[0])
    assert a.owner_payload()["sessions"][0]["commands"][0]["state"]=="unconfirmed"
    clock[0]+=45
    assert not a.owner_payload()["sessions"]

def test_only_tools_that_exist_are_named():
    from agent_nexus.live_mcp_activity import display_tool
    assert display_tool("fixture_index_query",True)=="fixture_index_query"
    assert display_tool("fixture_index_query",False)=="MCP tool"
    assert display_tool("exec_command")=="exec_command" and display_tool(None,True)=="MCP tool"


async def test_a_call_is_kept_as_it_was_and_its_output_fetched_by_id(monkeypatch):
    from agent_nexus import live_mcp_activity as live
    a,p,_,clock,grants=fixture()
    def call(tool,args,result,execution=True,final=True,**extra):
        attempt=live.Attempt(a,"client","grant",None,clock[0])
        attempt.route(p,tool,args,"h1",registered=True,execution=execution)
        attempt.sent()
        attempt.finish({"isError":False,"content":[],**result},final=final,confirmed=True)
    long="printf '%s' "+"x"*600
    call("exec_command",{"cmd":long,"workdir":"/srv/demo"},{"structuredContent":{"session_id":7,"output":"first\n"}})
    call("exec_wait",{"session_id":7},{"structuredContent":{"exit_code":0,"output":"second\n"}})
    call("file_read",{"path":"/srv/demo/notes.txt"},{"content":[{"type":"text","text":"the notes"},
                                                              {"type":"image","data":"A"*4096,"mimeType":"image/png"}]},False)
    await a.events.drain_for_owner()
    read,command=a.owner_payload("device")["sessions"][0]["history"]
    assert command["summary"]==long[:live.TITLE] and command["exit_code"]==0
    assert command["input"]["workdir"]=="/srv/demo" and command["input"]["cmd"].endswith(f"…（共 {len(long)} 字）")
    assert read["input"]=={"path":"/srv/demo/notes.txt"} and "the notes" not in repr(a.owner_payload())
    # the list says there is more (and that there is more than before); one call whole, by its id
    assert command["detail"]==1+len("first\nsecond\n")
    assert a.detail(command["id"])=={"id":command["id"],"input":{"cmd":long,"workdir":"/srv/demo"},"output":"first\nsecond\n"}
    assert a.detail(read["id"],"device")["output"]=="the notes\n[image/png，3 KB]"
    assert a.detail(read["id"],"another") is None and a.detail("unknown") is None
    # all of them together stay under a limit: the oldest call loses its texts, not its line
    monkeypatch.setattr(live,"KEPT",300)
    call("file_read",{"path":"/srv/demo/big.txt"},{"content":[{"type":"text","text":"y"*200}]},False)
    await a.events.drain_for_owner()
    history=a.owner_payload("device")["sessions"][0]["history"]
    assert len(history)==3 and "detail" in history[0] and "detail" not in history[2] and a.detail(command["id"]) is None
    grants.clear()
    assert a.detail(history[0]["id"]) is None


def test_live_report_remains_pinned_after_history_wrap_and_never_creates_a_running_call():
    a,p,_,clock,grants=fixture()
    label="\u68c0\u67e5\u76ee\u524d\u8fdb\u5ea6"
    assert a.begin_prepared("client",p,(None,"h1"),"report_progress","grant",(label,None,False,label),
                            observed_at=clock[0]) is None
    for index in range(45):
        key=a.begin_prepared("client",p,(None,"h1"),"file_read","grant",("file_read",None,False),
                             observed_at=clock[0]+1+(index/100))
        a.finish_prepared(key,"tool_succeeded",None,None,observed_at=clock[0]+1+(index/100))
    clock[0]+=2
    row=a.owner_payload("device")["sessions"][0]
    assert row["commands"][0]["kind"]=="file"
    assert row["report"]["state"]=="reported" and row["report"]["summary"]==label
    assert "sid" not in row["report"] and "exit_code" not in row["report"]
    assert any(x["id"]==row["report"]["id"] for x in row["history"])
    clock[0]+=43.1
    row=a.owner_payload("device")["sessions"][0]
    assert row["report"]["summary"] == label  # ongoing valid work keeps the pinned description
    replacement = label+"\u540e"
    assert a.begin_prepared("client",p,(None,"h1"),"report_progress","grant",(replacement,None,False,replacement),
                            observed_at=clock[0]) is None
    assert a.owner_payload("device")["sessions"][0]["report"]["summary"] == replacement
    grants.clear()
    assert not a.owner_payload("device")["sessions"]

def test_report_without_later_activity_expires_with_the_connection():
    a,p,_,clock,_=fixture()
    label="\u68c0\u67e5\u76ee\u524d\u8fdb\u5ea6"
    a.begin_prepared("client",p,(None,"h1"),"report_progress","grant",(label,None,False,label),
                     observed_at=clock[0])
    assert a.owner_payload()["sessions"][0]["report"]["summary"] == label
    clock[0]+=46
    assert not a.owner_payload()["sessions"]
