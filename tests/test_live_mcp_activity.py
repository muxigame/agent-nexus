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

def test_only_safe_catalog_names_are_displayed():
    from agent_nexus.live_mcp_activity import display_tool
    assert display_tool("fixture_index_query",True)=="fixture_index_query"
    assert display_tool("fixture_index_query",False)=="MCP tool"
    for unsafe in ("ghp_012345678abcd","sk_secret123_fixture","my_api-key","reallylongsinglewordthatlooksencoded",
                   "foo bar","foo\nbar","foo/bar","foo='.env'", "a_0951342812197","t_"+("a"*51),None):
        assert display_tool(unsafe,True)=="MCP tool"
