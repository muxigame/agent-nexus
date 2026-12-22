"""Actual Edge: source and device filters, deep link, network-scoped fork ids."""
import re

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


def test_sidebar_requests_internal_summaries_and_keeps_peer_keys_separate(console):
    page, data = console
    n1, n2 = "a" * 64, "b" * 64
    d1, d2 = f"peer.{n1}.{'d' * 64}", f"peer.{n2}.{'e' * 64}"
    names = {d1: "样机 A", d2: "样机 B"}
    owners = {d: f"peer.{n}.{'f' * 64}" for d, n in ((d1, n1), (d2, n2))}
    data["/api/cloud"] = {"state": "not_joined"}
    data["/api/agents/peer-catalog"] = {"devices": [
        {"id": dev, "name": title, "online": True, "agents": True, "cli": True, "peerNetwork": net, "self_id": owners[dev]}
        for (dev, title), net in zip(names.items(), (n1, n2))]}
    pulls, opens = [], []

    def local(route):
        source = route.request.post_data_json["source"]
        pulls.append(("local", source))
        route.fulfill(json={"available": True, "next": None, "sessions": [
            {"id": "old", "title": "Desktop 原生会话", "kind": "codex", "source": "external"}]})

    def peer(route):
        _, dev, op = route.request.url.rsplit("/", 2)
        if op == "agent_sidebar":
            params = route.request.post_data_json
            pulls.append((dev, params["source"]))
            if params.get("cursor") == 40:
                route.fulfill(json={"available": True, "next": None, "sessions": [
                    {"id": "same", "title": "会话 " + names[dev], "kind": "claude", "source": "agent-nexus"},
                    {"id": "page2", "title": "第二页 " + names[dev], "kind": "codex", "source": "agent-nexus"}]})
                return
            route.fulfill(json={"available": True, "next": 40 if dev == d1 else None, "sessions": [
                {"id": "same", "title": "会话 " + names[dev], "kind": "claude", "source": "agent-nexus", "updated_at": 1711120000},
                {"id": "fork", "title": "分叉 " + names[dev], "kind": "claude", "source": "agent-nexus", "updated_at": 1711120050,
                 "forked_from": "same"}]})
        elif op == "agent_info":
            route.fulfill(json={"agents": [{"kind": "claude", "login": "ok", "installed": True}]})
        elif op == "agent_session_read":
            assert route.request.post_data_json["restore_workspace"] is True
            opens.append((dev, route.request.post_data_json["id"]))
            route.fulfill(json={"session": {"kind": "claude", "id": "fork", "title": "该会话正文"}, "events": [],
                                "resume_binding": {"context": {"mode": "gateway", "device": owners[dev],
                                                               "workdir": f"C:/scratch/{'first-board' if dev == d1 else 'second-board'}"}}})
        else:
            route.fulfill(json={})
    page.route("**/api/agents/local/agent_sidebar", local)
    page.route("**/api/agents/remote/**", peer)
    page.goto(ORIGIN + "/#/chat")
    side = page.get_by_role("complementary", name="会话列表")
    for text in ("会话 样机 A", "会话 样机 B", "分叉 样机 A", "分叉 样机 B"):
        expect(side.get_by_text(text, exact=True)).to_be_visible()
    expect(side.get_by_text("Desktop 原生会话")).to_have_count(0)
    assert pulls and {source for _, source in pulls} == {"agent-nexus", "mine"}
    expect(side.locator(".chat-kind")).to_have_count(0)
    side.get_by_role("button", name="加载更多会话").click()
    expect(side.get_by_text("第二页 样机 A", exact=True)).to_be_visible()
    expect(side.get_by_text("会话 样机 A", exact=True)).to_have_count(1)
    with page.expect_response(f"**/{d2}/agent_session_read"):
        side.get_by_text("分叉 样机 B", exact=True).click()
    assert opens[0] == (d2, "fork")
    data["/api/agents/peer-catalog"]["devices"][0]["online"] = False
    page.get_by_role("button", name="筛选会话", exact=True).click()
    page.get_by_role("button", name="刷新设备与会话").click()
    cached = side.get_by_text("会话 样机 A", exact=True).locator("xpath=ancestor::*[@role='listitem']")
    expect(cached).to_contain_text("离线")
    expect(cached.get_by_role("button")).to_have_attribute("aria-disabled", "true")
    page.keyboard.press("Escape")
    page.goto(ORIGIN + "/#/chat?device=" + d1 + "&kind=claude&session=fork")
    expect(page.get_by_text("不会改用其他设备").first).to_be_visible()
    assert opens == [(d2, "fork")]  # never open the same kind/id from B for A's link
    data["/api/agents/peer-catalog"]["devices"][0]["online"] = True
    page.goto(ORIGIN + "/#/chat")
    page.get_by_role("button", name="筛选会话", exact=True).click()
    with page.expect_response("**/api/agents/peer-catalog"):
        page.get_by_role("button", name="刷新设备与会话").click()
    filters = page.get_by_role("dialog", name="筛选会话")
    filters.get_by_label("会话设备", exact=True).select_option("null")
    filters.get_by_label("会话来源").select_option("external")
    expect(side.get_by_text("Desktop 原生会话")).to_be_visible()
    assert [(d, source) for d, source in pulls if source not in ("agent-nexus", "mine")] == [("local", "external")]
    page.keyboard.press("Escape")
    with page.expect_response(f"**/{d1}/agent_session_read"):
        page.goto(ORIGIN + "/#/chat?device=" + d1 + "&kind=claude&session=fork")
    assert (d1, "fork") in opens
    expect(page.get_by_role("button", name=re.compile(r"对话配置：.*first-board"))).to_be_visible()


@pytest.mark.parametrize("width", [1280, 390])
def test_sidebar_origin_and_registered_device_filters_open_exact_remote_history(console, width):
    page, data = console
    page.set_viewport_size({"width": width, "height": 800})
    data["/api/devices"] = {"gateway_id": "fixture-gateway", "devices": [
        {"device_id": "self", "self": True, "display_name": "本机", "online": True, "agents": True},
        {"device_id": "desk-a", "display_name": "构建机 A", "online": True, "agents": True},
        {"device_id": "desk-b", "display_name": "构建机 B", "online": True, "agents": True},
        {"device_id": "offline", "display_name": "离线机", "online": False, "agents": True},
        {"device_id": "legacy", "display_name": "旧客户端", "online": True},
        {"device_id": "revoked", "display_name": "吊销机", "online": True, "agents": True, "revoked": True},
    ]}
    events, opens = [], []
    session_data = {
        "self": [("local", "本机的 Agent-Nexus 会话", "agent-nexus")],
        "desk-a": [("same-id", "A 的 Agent-Nexus 会话", "agent-nexus"), ("external-a", "A 的外部会话", "external")],
        "desk-b": [("same-id", "B 的 Agent-Nexus 会话", "agent-nexus"), ("external-b", "B 的外部会话", "external"),
                   ("unknown-b", "B 的未分类历史", None)],
    }

    def handle_agent(route):
        parts = route.request.url.split("/")
        dev = "self" if parts[-2] == "local" else parts[-2]
        op = parts[-1]
        body = route.request.post_data_json or {}
        if op == "agent_sidebar":
            source = body["source"]
            events.append((dev, source))
            result = [{"kind": "claude", "id": ident, "title": title, "source": origin, "updated_at": 1711110000}
                      for ident, title, origin in session_data[dev] if origin == source or source == "all"]
            route.fulfill(json={"sessions": result, "available": True, "next": None})
        elif op == "agent_info":
            route.fulfill(json={"agents": [{"kind":"claude", "login":"ok", "installed": True}]})
        elif op == "agent_session_read":
            opens.append((dev, body["id"]))
            assert dev == "desk-b" and body["id"] == "external-b" and body["restore_workspace"] is True
            route.fulfill(json={
                "events": [{"type": "user", "text": "B 机原始会话用户消息"}, {"type": "message", "text": "B 机原始会话回复"}],
                "resume_binding": {"cwd": "C:/fixture/remote-b"},
            })
        else:
            route.fulfill(json={})

    page.route("**/api/agents/local/**", handle_agent)
    page.route("**/api/agents/remote/**", handle_agent)
    page.add_init_script("""
      const actual = window.fetch;
      window.fetch = (resource, init) => {
        if (window.installDelay && String(resource).endsWith("/desk-a/agent_sidebar") &&
            JSON.parse(init?.body || "{}").source === "external") {
          return new Promise(resolve => { window.deliverOld = () => resolve(new Response(JSON.stringify({
            available:true, sessions:[{source:"external",kind:"claude",id:"late",title:"过期的 A 返回"}]
          }), {headers:{"Content-Type":"application/json"}})); });
        }
        return actual(resource, init);
      };
    """)
    page.goto(ORIGIN + "/#/chat")
    if width == 390:
        toggle = page.get_by_role("button", name="会话列表", exact=True)
        expect(toggle.locator("svg")).to_be_visible()
        assert toggle.locator("svg path").count() > 0
        toggle.click()
    side = page.get_by_role("complementary", name="会话列表")
    expect(side.get_by_text("A 的 Agent-Nexus 会话")).to_be_visible()
    expect(side.get_by_text("B 的 Agent-Nexus 会话")).to_be_visible()
    expect(side.get_by_text("部分设备的会话暂不可用，已显示其余设备。")).to_be_visible()
    expect(side.get_by_text("B 的外部会话")).to_have_count(0)
    filter_button = side.get_by_role("button", name="筛选会话", exact=True)
    expect(filter_button).to_have_text("筛选")
    assert filter_button.locator("svg path").count() > 0
    filter_button.click()
    filters = page.get_by_role("dialog", name="筛选会话")
    source = filters.get_by_label("会话来源")
    device = filters.get_by_label("会话设备")
    expect(source).to_have_value("agent-nexus")
    expect(source.locator("option")).to_have_text(["Agent-Nexus", "外部", "全部"])
    expect(device).to_have_value("")
    expect(device.locator("option").first).to_have_text("全部")
    assert "吊销机" not in device.inner_text()
    assert "离线机" in device.inner_text()

    source.press("ArrowDown")  # the popover must not intercept native select navigation
    expect(source).to_have_value("external")
    expect(side.get_by_text("A 的外部会话")).to_be_visible()
    expect(side.get_by_text("B 的外部会话")).to_be_visible()
    expect(side.get_by_text("本机的 Agent-Nexus 会话")).to_have_count(0)
    page.evaluate("window.installDelay = true")
    device.select_option('"desk-a"')
    page.wait_for_function("Boolean(window.deliverOld)")
    device.select_option('"desk-b"')
    expect(side.get_by_text("B 的外部会话")).to_be_visible()
    page.evaluate("window.deliverOld()")
    expect(side.get_by_text("过期的 A 返回")).to_have_count(0)
    expect(side.get_by_text("A 的外部会话")).to_have_count(0)
    source.select_option("all")
    expect(side.get_by_text("B 的未分类历史")).to_be_visible()
    expect(side.get_by_text("B 的 Agent-Nexus 会话")).to_be_visible()
    expect(side.get_by_text("A 的 Agent-Nexus 会话")).to_have_count(0)
    device.select_option("")
    expect(side.get_by_text("A 的 Agent-Nexus 会话")).to_be_visible()
    expect(side.get_by_text("B 的外部会话")).to_be_visible()
    assert set(d for d, s in events if s == "all") == {"self", "desk-a", "desk-b"}
    assert not opens  # summaries never materialize other conversations' history
    page.keyboard.press("Escape")
    side.get_by_text("B 的外部会话").click()
    stream = page.get_by_role("log", name="对话内容")
    expect(stream.get_by_text("B 机原始会话用户消息")).to_be_visible()
    expect(stream.get_by_text("B 机原始会话回复")).to_be_visible()
    assert opens == [("desk-b", "external-b")]


def test_gateway_conversation_index_only_opens_exact_selected_history(console):
    from urllib.parse import parse_qs, urlsplit

    page, data = console
    data["/api/devices"] = {"devices": [
        {"device_id": "a", "display_name": "A 机", "online": True, "agents": True},
        {"device_id": "b", "display_name": "B 机", "online": True, "agents": True},
        {"device_id": "offline", "display_name": "离线机", "online": False, "agents": True},
    ]}
    calls, history, pages = [], [], []
    rows = [
        {"id": "same", "kind": "claude", "source": "agent-nexus", "title": "网关 A 会话", "device_id": "a"},
        {"id": "same", "kind": "claude", "source": "agent-nexus", "title": "网关 B 会话", "device_id": "b"},
        {"id": "ext", "kind": "claude", "source": "external", "title": "网关 B 外部会话", "device_id": "b"},
        {"id": "not-enrolled", "kind": "claude", "source": "agent-nexus",
         "title": "未登记设备的伪摘要", "device_id": "outside"},
    ]

    def list_index(route):
        query = parse_qs(urlsplit(route.request.url).query)
        source, device = query["source"][0], query.get("device", [None])[0]
        calls.append((source, device))
        matched = [r for r in rows if (device is None or r["device_id"] == device)
                   and (source == "all" or r["source"] == source)]
        statuses = [{"device_id": d["device_id"], "online": d["online"], "available": d["online"], "next": None}
                    for d in data["/api/devices"]["devices"] if device is None or d["device_id"] == device]
        for status in statuses:
            if status["device_id"] == "a" and source == "agent-nexus":
                status["next"] = 80
            if status["device_id"] == "b":
                status["legacy_cursors"] = {"desktop" if source == "external" else "mine": 40}
        route.fulfill(json={"sessions": matched, "devices": statuses,
                            "truncated": any(d["next"] or d.get("legacy_cursors") for d in statuses)})

    def agent_op(route):
        dev, _, op = urlsplit(route.request.url).path.rsplit("/", 3)[1:]
        params = route.request.post_data_json or {}
        if op == "agent_sidebar" and params.get("cursor"):
            scope, cursor = params["source"], params["cursor"]
            pages.append((dev, scope, cursor))
            if dev == "a":
                assert (scope, cursor) == ("agent-nexus", 80)
                row = {"id": "late-a", "kind": "claude", "source": "agent-nexus", "title": "网关 A 第81条"}
            else:
                assert cursor == 40 and scope in {"mine", "desktop"}
                row = {"id": "late-" + scope, "kind": "claude", "ownership": scope,
                       "title": "网关 B 外部第41条" if scope == "desktop" else "网关 B 第41条"}
            route.fulfill(json={"sessions":[row], "next":None, "available":True})
        elif op == "agent_session_read":
            history.append((dev, route.request.post_data_json["id"]))
            route.fulfill(json={"events": [{"type": "message", "text": "只读取 B 的精确远端会话"}]})
        else:
            route.fulfill(json={"agents": [{"kind":"claude", "login":"ok", "installed": True}]})

    page.route("**/api/agents/conversations?**", list_index)
    page.route("**/api/devices/*/agents/*", agent_op)

    def product_module_shell(route):
        route.fulfill(content_type="text/html", body="""
            <!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
            <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css><main></main>
            <script type=module>
            import {chatPage} from "/ui/chat-page.js";
            import {cloudAgentApi} from "/ui/agent-wire.js";
            chatPage({page:document.querySelector("main"),onLeave(){}}, {query:new URLSearchParams()},
              {api:cloudAgentApi(),local:false});
            </script>""")

    page.route("**/fixture-gateway-chat", product_module_shell)
    page.add_init_script("""
      const actual = window.fetch;
      window.fetch = (resource, init) => {
        if (window.holdNext && String(resource).endsWith("/a/agents/agent_sidebar") &&
            JSON.parse(init?.body || "{}").cursor === 80) {
          return new Promise(resolve => { window.deliverLatePage = () => resolve(new Response(JSON.stringify({
            available:true, sessions:[{source:"agent-nexus",kind:"claude",id:"stale",title:"过期的 A 分页"}]
          }), {headers:{"Content-Type":"application/json"}})); });
        }
        return actual(resource, init);
      };
    """)
    page.goto(ORIGIN + "/fixture-gateway-chat")
    side = page.get_by_role("complementary", name="会话列表")
    expect(side.get_by_text("网关 A 会话")).to_be_visible()
    expect(side.get_by_text("网关 B 会话")).to_be_visible()
    assert ("agent-nexus", None) in calls and not history
    expect(side.get_by_text("未登记设备的伪摘要")).to_have_count(0)
    more = side.get_by_role("button", name="加载更多会话")
    expect(more).to_be_visible()
    more.click()
    expect(side.get_by_text("网关 A 第81条")).to_be_visible()
    expect(side.get_by_text("网关 B 第41条")).to_be_visible()
    expect(more).to_have_count(0)
    assert set(pages) == {("a", "agent-nexus", 80), ("b", "mine", 40)}
    side.get_by_role("button", name="筛选会话").click()
    page.get_by_label("会话设备").select_option('"a"')
    page.keyboard.press("Escape")
    expect(more).to_be_visible()
    page.evaluate("window.holdNext = true")
    more.click()
    page.wait_for_function("Boolean(window.deliverLatePage)")
    side.get_by_role("button", name="筛选会话").click()
    page.get_by_label("会话设备").select_option('"b"')
    page.get_by_label("会话来源").select_option("external")
    page.evaluate("window.deliverLatePage()")
    expect(side.get_by_text("过期的 A 分页")).to_have_count(0)
    expect(side.get_by_text("网关 B 外部会话")).to_be_visible()
    expect(side.get_by_text("网关 A 会话")).to_have_count(0)
    assert ("external", "b") in calls and not history
    page.keyboard.press("Escape")
    more.click()
    expect(side.get_by_text("网关 B 外部第41条")).to_be_visible()
    assert pages[-1] == ("b", "desktop", 40)
    expect(side.get_by_text("网关 A 第81条")).to_have_count(0)
    side.get_by_text("网关 B 外部会话").click()
    expect(page.get_by_role("log", name="对话内容").get_by_text("只读取 B 的精确远端会话")).to_be_visible()
    assert history == [("b", "ext")]
