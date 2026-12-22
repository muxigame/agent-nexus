"""Actual Edge: source and device filters, deep link, network-scoped fork ids."""
import re

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect
from test_workbench_smoke import ORIGIN, console


def test_sidebar_requests_owned_summaries_and_keeps_peer_keys_separate(console):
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
            {"id": "old", "title": "Desktop 原生会话", "kind": "codex", "ownership": "desktop"}]})

    def peer(route):
        _, dev, op = route.request.url.rsplit("/", 2)
        if op == "agent_sidebar":
            params = route.request.post_data_json
            pulls.append((dev, params["source"]))
            if params.get("cursor") == 40:
                route.fulfill(json={"available": True, "next": None, "sessions": [
                    {"id": "same", "title": "会话 " + names[dev], "kind": "claude", "ownership": "mine"},
                    {"id": "page2", "title": "第二页 " + names[dev], "kind": "codex", "ownership": "mine"}]})
                return
            route.fulfill(json={"available": True, "next": 40 if dev == d1 else None, "sessions": [
                {"id": "same", "title": "会话 " + names[dev], "kind": "claude", "ownership": "mine", "updated_at": 1711120000},
                {"id": "fork", "title": "分叉 " + names[dev], "kind": "claude", "ownership": "mine", "updated_at": 1711120050,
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
    assert pulls and {source for _, source in pulls} == {"mine"}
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
    filters.get_by_label("会话来源").select_option("desktop")
    expect(side.get_by_text("Desktop 原生会话")).to_be_visible()
    assert [(d, source) for d, source in pulls if source != "mine"] == [("local", "desktop")]
    page.keyboard.press("Escape")
    with page.expect_response(f"**/{d1}/agent_session_read"):
        page.goto(ORIGIN + "/#/chat?device=" + d1 + "&kind=claude&session=fork")
    assert (d1, "fork") in opens
    expect(page.get_by_role("button", name=re.compile(r"对话配置：.*first-board"))).to_be_visible()
