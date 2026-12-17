"""Exercise the shipped local console with isolated Edge and synthetic local/gateway responses."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "agent_nexus" / "static"
ORIGIN = "http://127.0.0.1:28399"


@pytest.fixture
def console():
    data = {
        "/api/cloud": {"state": "connected", "hub": "https://hub.example.test", "agent_id": "self"},
        "/api/plugins": {"plugins": []},
        "/api/services": {"manager": {"anx": "test"}},
        "/api/agents/local/agent_sessions": {"sessions": [
            {"kind": "claude", "id": "c 1", "title": "优化帧率", "cwd": "/path/hidden-dir", "updated_at": 1700000000}]},
        "/api/projects": {"projects": [
            {"id": "old", "name": "旧项目", "state": "archived", "updated_at": 1700000002},
            {"id": "p1", "name": "活动项目", "updated_at": 1700000001}]},
        "/api/inbox/summary": {"unread": 1, "open_asks": 1},
        "/api/inbox/threads": {"unread": 1, "open_asks": [{"state": "open", "thread_id": "t1"}],
                               "threads": [{"thread_id": "t2", "subject": "已读"},
                                           {"thread_id": "t1", "subject": "请确认"},
                                           {"thread_id": "t3", "subject": "新消息", "unread": 1}]},
        "/api/inbox/threads/t1": {"messages": [{"id": "m1", "from": "bot", "subject": "请确认", "body": "测试正文"}]},
        "/api/devices": {"devices": [
            {"device_id": "self", "display_name": "本机", "self": True, "online": True},
            {"device_id": "d1", "display_name": "测试电脑", "online": True, "desktop": True, "terminal": True},
            {"device_id": "d2", "display_name": "已离线", "online": False},
            {"device_id": "d3", "display_name": "已吊销", "online": True, "revoked": True}]},
    }

    def handle(route):
        url = route.request.url
        if not url.startswith(ORIGIN + "/"):
            return route.abort()
        path = urlsplit(url).path
        asset = STATIC / (path.lstrip("/") or "index.html")
        if STATIC in asset.resolve().parents and asset.is_file():
            mime = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}.get(asset.suffix)
            return route.fulfill(path=asset, content_type=mime)
        route.fulfill(json=data.get(path, {}))

    errors = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Microsoft Edge is not available: {exc}")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.set_default_timeout(12000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", handle)
            page.route_web_socket("**/*", lambda ws: ws.send('{"type":"ready"}'))
            yield page, data
        finally:
            browser.close()
    assert not errors


def test_workbench_navigation(console):
    page, data = console
    page.goto(ORIGIN + "/#/")
    sidebar = page.locator(".sidebar")
    expect(sidebar.locator(".nav-label")).to_have_text(
        ["Agent 工作台", "对话", "项目", "Agent 配置", "设备与连接", "设备", "连接器", "网关", "设置"])
    expect(sidebar.locator(".sidebar-foot a")).to_have_attribute("href", "#/settings")
    expect(page.locator(".chat-card-item")).to_have_attribute("href", "#/chat?device=local&kind=claude&session=c+1")
    expect(page.locator(".chat-card-item")).not_to_contain_text("hidden-dir")
    expect(page.locator(".chat-card-item")).to_have_attribute("title", "/path/hidden-dir")
    expect(page.locator('main a[href="#/projects/p1"]')).to_contain_text("活动项目")
    expect(page.locator("main")).not_to_contain_text("旧项目")
    expect(page.locator('main a[href="#/inbox/t1"]')).to_contain_text("待回答")
    expect(page.locator("main")).not_to_contain_text("已读")
    toggle = sidebar.locator(".nav-toggle").first
    toggle.press("Space")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(sidebar.locator('[data-nav="/chat"]')).not_to_be_visible()
    expect(sidebar.locator('[data-badge-for="/inbox"]')).to_have_text("2")
    expect(sidebar.locator('[data-badge-for="/inbox"]')).to_be_visible()
    page.reload()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    page.locator('main a[href="#/inbox/t1"]').click()
    expect(page.locator(".workbench-tabs .active")).to_have_text("收件箱")
    expect(page.locator(".message-body")).to_have_text("测试正文")
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/")
    page.reload()
    expect(page.locator(".message-body")).to_have_text("测试正文")
    sidebar.locator('[data-nav="/"]').click()
    expect(page.locator(".workbench-tabs .active")).to_have_text("最近活动")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    page.goto(ORIGIN + "/#/agent?tab=api")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/agent")
    expect(page.locator(".tab[aria-selected=true]")).to_have_text("模型与 API")
    sidebar.locator(".nav-toggle").last.click()
    sidebar.locator('[data-nav="/connections"]').click()
    expect(sidebar.locator(".nav-toggle").last).to_have_attribute("aria-expanded", "false")
    expect(page.locator("main")).to_contain_text("在线设备 · 1 / 2")
    expect(page.locator("main")).not_to_contain_text("已吊销")
    expect(page.locator("main")).not_to_contain_text("最近远程")
    page.locator('main a[href="#/terminal/d1"]').click()
    expect(sidebar.locator(".nav-toggle").last).to_have_attribute("aria-expanded", "true")
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/devices")
    page.wait_for_function("Object.keys(localStorage).some(k => k.startsWith('anx.recentRemote:'))")
    sidebar.locator('[data-nav="/connections"]').click()
    expect(page.locator("main")).to_contain_text("最近远程")
    expect(page.locator(".quick-device")).to_have_count(1)
    expect(page.locator(".quick-device .sub")).to_contain_text("终端")
    data["/api/devices"]["lock"] = {"locked": True}
    page.reload()
    expect(page.locator("main")).to_contain_text("本机已锁定")
    expect(page.locator(".quick-device a")).to_have_count(0)
    data["/api/cloud"]["state"] = "not_joined"
    page.goto(ORIGIN + "/?offline#/inbox/t1")
    expect(page.locator("main")).to_contain_text("收件箱需要连接网关")
    page.locator('.workbench-tabs a[href="#/"]').click()
    expect(page.locator(".chat-card-item")).to_contain_text("优化帧率")
    expect(page.locator("main")).not_to_contain_text("活动项目")


def test_responsive_shell(console):
    page, _ = console
    page.goto(ORIGIN + "/#/")
    for width in (1280, 820, 375, 320):
        page.set_viewport_size({"width": width, "height": 600})
        for path, target in (("/", ".chat-card-item"), ("/connections", ".quick-device")):
            page.goto(ORIGIN + "/#" + path)
            expect(page.locator(target)).to_be_visible()
            for style in ("pure", "adwaita", "mica"):
                page.evaluate("s => document.documentElement.dataset.style = s", style)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, style, path)
                if width > 768:
                    expect(page.locator(".nav-toggle").first).to_be_visible()
                    assert page.locator(".nav-groups").evaluate("n => n.scrollWidth <= n.clientWidth"), (width, style)
                else:
                    expect(page.locator(".tabbar")).to_be_visible()
    page.locator(".tabbar button").click()
    expect(page.locator(".sidebar")).to_be_visible()
    page.locator(".nav-toggle").first.click()
    expect(page.locator(".sidebar")).to_be_visible()
    page.locator('.sidebar [data-nav="/"]').click()
    expect(page.locator(".sidebar")).not_to_be_visible()
    expect(page.locator(".chat-card-item")).to_be_visible()
