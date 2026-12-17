"""Exercise the actual local and gateway consoles with isolated, synthetic registries.

Route every request in Playwright: no real device, provider, browser profile or gateway.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "agent_nexus" / "static"
ORIGIN = "http://127.0.0.1:8399"
BASE = "/api/gateway/connectors"


@pytest.fixture
def catalog():
    state = {"session": "a" * 32, "writes": [], "gateway": [], "console": False}

    def handle(route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(ORIGIN + "/"):
            route.abort()
            return
        if path == "/":
            path = "/console.html" if state["console"] else "/index.html"
        asset = STATIC / path.lstrip("/")
        if STATIC in asset.resolve().parents and asset.is_file():
            mime = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}.get(asset.suffix)
            route.fulfill(path=asset, content_type=mime)
            return
        if req.method != "GET":
            body = req.post_data_json if req.post_data else {}
            state["writes"].append((req.method, path, body, req.headers.get("x-anx-gateway")))
            if path.startswith(BASE):
                if req.headers.get("x-anx-gateway") != state["session"]:
                    route.fulfill(status=409, json={"code": "gateway_changed", "message": "网关已切换，请刷新"})
                    return
                if path.endswith("/probe"):
                    route.fulfill(json={"transport": "http", "tools_count": 3})
                    return
                if req.method == "DELETE":
                    state["gateway"].clear()
                    route.fulfill(status=204)
                    return
                if req.method == "POST":
                    state["gateway"].append({"state": "ok", "enabled": True, "tools_count": 3})
                item = state["gateway"][0]
                item.update(body)
                item["auth"] = {"type": item["auth"]["type"]}
                route.fulfill(json={"connector": item})
                return
        if path == BASE and not state["session"]:
            route.fulfill(status=409, json={"code": "no_gateway"})
            return
        fixtures = {
            BASE: {"gateway_id": state["session"], "gateway_origin": "https://hub.example.test", "connectors": state["gateway"]},
            "/api/connectors": {"connectors": state["gateway"]},
            "/api/cloud": {"state": "connected", "hub": "https://hub.example.test"},
            "/api/plugins": {"plugins": [{"name": "device", "title": "我的电脑", "installed": True, "builtin": True,
                                          "status": "running", "enabled": True}]},
            "/api/local-connectors": {"connectors": [{"name": "shared", "title": "GitHub", "enabled": True,
                                                       "transport": "stdio", "command": ["github-mcp-server", "stdio"]}]},
            "/api/plugin-repo": {"packages": [{"name": "device", "title": "我的电脑", "latest": True, "version": "1"}]},
            "/api/devices": {"devices": []},
        }
        route.fulfill(json=fixtures.get(path, {}))

    errors = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Microsoft Edge is not available: {exc}")
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.set_default_timeout(20000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", handle)
        yield page, state
        browser.close()
    assert not errors


def test_gateway_and_local_names_do_not_change_the_write_target(catalog):
    page, state = catalog
    page.goto(ORIGIN + "/#/plugins/device")
    expect(page.locator(".drawer")).to_contain_text("内置", timeout=30000)
    page.keyboard.press("Escape")
    expect(page.locator(".plugin-row")).to_have_count(1)
    expect(page.locator('[data-nav="/plugins"]')).to_have_count(0)
    expect(page.locator(".page-head")).to_contain_text("hub.example.test")
    add = page.get_by_role("button", name="添加连接器")
    add.click()
    page.locator('[data-method="api"]').click()
    expect(page.locator(".drawer")).to_contain_text("hub.example.test")
    page.locator("#c-url").fill("https://api.githubcopilot.com/mcp/")
    page.locator("#c-url").blur()  # let the form suggest a name before overriding it
    page.locator("#c-name").fill("shared")
    expect(page.locator("#c-name")).to_have_value("shared")
    page.locator("#c-title").fill("GitHub")
    page.get_by_role("button", name="探测", exact=True).click()
    expect(page.locator(".drawer")).to_contain_text("探测成功")
    page.locator('[data-value="bearer"]').click()
    page.locator("#c-token").fill("test-only")
    page.get_by_role("button", name="保存并连接").click()
    card = page.locator('[data-service="GitHub"]')
    expect(card.locator(".connector-row")).to_have_count(2)
    expect(card).to_contain_text("本机 · CLI")
    expect(card).to_contain_text("网关 · API")
    assert "test-only" not in page.content()
    search = page.get_by_label("搜索连接器")
    search.fill("开发与运维")
    expect(page.locator(".plugin-row")).to_have_count(0)
    search.fill("")
    page.set_viewport_size({"width": 375, "height": 812})
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
    remote = page.locator('[data-scope="gateway"]')
    remote.get_by_role("button", name="编辑").click()
    expect(page.locator("#c-token")).to_have_value("")
    page.locator("#c-title").fill("工作用")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(remote).to_contain_text("工作用")
    assert "auth" not in state["writes"][-1][2]
    remote.get_by_role("button", name="删除").click()
    expect(page.locator(".modal")).to_contain_text("hub/shared")
    page.get_by_role("button", name="从网关删除").click()
    expect(remote).to_have_count(0)
    expect(page.locator('[data-scope="local"]')).to_be_visible()
    writes = state["writes"]
    assert [(m, p) for m, p, _, _ in writes] == [
        ("POST", BASE + "/probe"), ("POST", BASE), ("PUT", BASE + "/shared"), ("DELETE", BASE + "/shared")]
    assert writes[1][2]["run_on"] == "gateway"
    assert all(session == "a" * 32 for _, _, _, session in writes)

    add.click()
    page.locator('[data-method="api"]').click()
    page.locator("#c-url").fill("https://example.test/mcp")
    page.locator("#c-url").blur()
    page.locator("#c-name").fill("second")
    state["session"] = "b" * 32
    page.get_by_role("button", name="保存并连接").click()
    expect(page.get_by_text("网关已切换，请刷新")).to_be_visible()
    expect(page.locator(".drawer")).to_be_visible()
    assert writes[-1][3] == "a" * 32 and not state["gateway"]
    assert not any(path.startswith("/api/local-connectors") for _, path, _, _ in writes)


def test_no_gateway_disables_only_api_and_console_legacy_route_survives(catalog):
    page, state = catalog
    state["session"] = None
    page.goto(ORIGIN + "/#/connectors?open=add-connector")
    expect(page.locator('[data-method="api"]')).to_be_disabled(timeout=30000)
    page.locator('[data-method="cli"]').click()
    expect(page.locator("select").first).to_have_value("stdio")
    expect(page.locator(".modal")).to_contain_text("运行位置：本机")
    page.keyboard.press("Escape")
    assert not state["writes"]
    state["console"] = True
    page.goto(ORIGIN + "/?console#/plugins/device-a")
    expect(page.locator('[role="tab"][aria-selected="true"]')).to_contain_text("设备与插件库", timeout=30000)
    expect(page.locator(".repo-card")).to_contain_text("我的电脑")
    page.get_by_role("tab", name="网关服务").click()
    expect(page.locator(".page-head")).to_contain_text("网关 API")
    page.locator(".page-head").get_by_role("button", name="添加连接器").click()
    expect(page.locator(".drawer")).to_contain_text("API · 网关")
    assert not state["writes"]
