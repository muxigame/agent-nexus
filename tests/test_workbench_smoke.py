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
        "/api/peer-network": {"network_mode": "none", "networks": [], "locked": False},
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
        asset = STATIC / ("index.html" if path in ("/", "/cloud") else path.lstrip("/"))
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
            page.context.route("**/*", handle)
            page.context.route_web_socket("**/*", lambda ws: ws.send('{"type":"ready"}'))
            yield page, data
        finally:
            browser.close()
    assert not errors


def test_connections_is_launch_page(console):
    page, data = console
    page.goto(ORIGIN + "/")
    expect(page).to_have_url(ORIGIN + "/#/connections")
    expect(page.locator("main h1")).to_have_text("设备与连接")
    expect(page.locator(".quick-device")).to_contain_text("测试电脑")
    expect(page.locator(".sidebar .active")).to_have_attribute("href", "#/connections")
    expect(page.locator(".sidebar-brand a")).to_have_attribute("href", "#/connections")
    page.goto(ORIGIN + "/#/unknown")
    expect(page).to_have_url(ORIGIN + "/#/connections")
    data["/api/cloud"]["state"] = "not_joined"
    page.add_init_script("""window.__ANX_DESKTOP__ = {
        shell: 'tauri', platform: 'windows', controls: true, call: async () => ({})
    }""")
    page.goto(ORIGIN + "/?desktop")
    expect(page).to_have_url(ORIGIN + "/?desktop#/connections")
    expect(page.locator("html")).to_have_attribute("data-desktop", "windows")
    expect(page.locator("main h1")).to_have_text("设备与连接")
    page.locator('main a[href="#/network"]').first.click()
    page.get_by_role("button", name="加入", exact=True).click()
    expect(page.locator("#invite")).to_be_visible()
    for route in ("/cloud?invite=test-code", "/?link#/enroll?invite=test-code"):
        page.goto(ORIGIN + route)
        expect(page.locator("#invite")).to_have_value("test-code")
        expect(page.locator(".sidebar .active")).to_have_attribute("href", "#/network")


@pytest.mark.parametrize("target,other,child", [
    ("/", "/connections", "/chat"),
    ("/connections", "/", "/devices"),
])
def test_group_heading_navigates_before_toggling(console, target, other, child):
    page, _ = console
    page.goto(ORIGIN + "/#" + other)
    sidebar = page.locator(".sidebar")
    group = sidebar.locator(f'[data-nav="{target}"]')
    target_child = sidebar.locator(f'[data-nav="{child}"]')
    expect(group).to_have_attribute("aria-expanded", "true")
    group.click()
    expect(page).to_have_url(ORIGIN + "/#" + target)
    expect(target_child).to_be_visible()
    group.click()
    expect(group).to_have_attribute("aria-expanded", "false")
    expect(target_child).not_to_be_visible()
    page.goto(ORIGIN + "/#" + other)
    expect(group).to_have_attribute("aria-expanded", "false")
    group.press("Enter")
    expect(page).to_have_url(ORIGIN + "/#" + target)
    expect(target_child).to_be_visible()
    page.goto(ORIGIN + "/#" + target + "?navtest=1")
    group.press("Space")
    expect(group).to_have_attribute("aria-expanded", "false")
    expect(page).to_have_url(ORIGIN + "/#" + target + "?navtest=1")
    group.press("Space")
    expect(group).to_have_attribute("aria-expanded", "true")
    expect(page).to_have_url(ORIGIN + "/#" + target + "?navtest=1")

def test_workbench_navigation(console):
    page, data = console
    page.goto(ORIGIN + "/#/")
    sidebar = page.locator(".sidebar")
    expect(sidebar.locator(".nav-label")).to_have_text(
        ["设备与连接", "设备", "连接器", "组网", "Agent 工作台", "对话", "项目", "Agent 配置", "设置"])
    expect(sidebar.locator(".sidebar-foot a")).to_have_attribute("href", "#/settings")
    expect(page.locator(".chat-card-item")).to_have_attribute("href", "#/chat?device=local&kind=claude&session=c+1")
    expect(page.locator(".chat-card-item")).not_to_contain_text("hidden-dir")
    expect(page.locator(".chat-card-item")).to_have_attribute("title", "/path/hidden-dir")
    expect(page.locator('main a[href="#/projects/p1"]')).to_contain_text("活动项目")
    expect(page.locator("main")).not_to_contain_text("旧项目")
    expect(page.locator('main a[href="#/inbox/t1"]')).to_contain_text("待回答")
    expect(page.locator("main")).not_to_contain_text("已读")
    workbench = sidebar.locator('[data-nav="/"]')
    connections = sidebar.locator('[data-nav="/connections"]')
    expect(sidebar.locator(".nav-groups button, .nav-toggle")).to_have_count(0)
    expect(sidebar.locator(".nav-heading[aria-controls]")).to_have_count(2)
    workbench.press("Space")
    expect(workbench).to_have_attribute("aria-expanded", "false")
    expect(sidebar.locator('[data-nav="/chat"]')).not_to_be_visible()
    expect(sidebar.locator('[data-badge-for="/inbox"]')).to_have_text("2")
    expect(sidebar.locator('[data-badge-for="/inbox"]')).to_be_visible()
    page.reload()
    expect(workbench).to_have_attribute("aria-expanded", "false")
    page.locator('main a[href="#/inbox/t1"]').click()
    expect(page.locator(".workbench-tabs .active")).to_have_text("收件箱")
    expect(page.locator(".message-body")).to_have_text("测试正文")
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/")
    page.reload()
    expect(page.locator(".message-body")).to_have_text("测试正文")
    workbench.press("Enter")
    expect(page.locator(".workbench-tabs .active")).to_have_text("最近活动")
    expect(workbench).to_have_attribute("aria-expanded", "true")
    workbench.locator(".nav-chevron").click()
    expect(workbench).to_have_attribute("aria-expanded", "false")
    page.goto(ORIGIN + "/#/agent?tab=api")
    expect(workbench).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("localStorage.getItem('anx.nav.folded:/')") == "true"
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/agent")
    expect(page.locator(".tab[aria-selected=true]")).to_have_text("模型与 API")
    connections.locator(".nav-label").click()
    expect(page).to_have_url(ORIGIN + "/#/connections")
    expect(connections).to_have_attribute("aria-expanded", "true")
    expect(sidebar.locator('[data-nav="/devices"]')).to_be_visible()
    connections.locator(".nav-label").click()
    expect(connections).to_have_attribute("aria-expanded", "false")
    expect(sidebar.locator('[data-nav="/devices"]')).not_to_be_visible()
    expect(page.locator("main")).to_contain_text("在线设备 · 1 / 2")
    expect(page.locator("main")).not_to_contain_text("已吊销")
    expect(page.locator("main")).not_to_contain_text("最近远程")
    with page.expect_popup() as launch:
        page.locator('main a[href^="#/terminal/d1?viewer=1"]').click()
    expect(launch.value.locator(".term-status")).to_contain_text("已连接")
    expect(page).to_have_url(ORIGIN + "/#/connections")
    expect(sidebar.locator(".active")).to_have_attribute("href", "#/connections")
    page.wait_for_function("Object.keys(localStorage).some(k => k.startsWith('anx.recentRemote:'))")
    launch.value.close()
    page.reload()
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
                    expect(page.locator(".nav-heading").first).to_be_visible()
                    assert page.locator(".nav-group").evaluate_all("""groups => groups.every(group => {
                        const left = group.querySelector('.nav-heading .icon').getBoundingClientRect().left;
                        return [...group.querySelectorAll('.nav-children .icon')].every(icon =>
                            Math.abs(icon.getBoundingClientRect().left - left) < 1);
                    })"""), (width, style, path)
                    assert page.locator(".nav-groups").evaluate("n => n.scrollWidth <= n.clientWidth"), (width, style)
                else:
                    expect(page.locator(".tabbar")).to_be_visible()
    page.locator(".tabbar button").click()
    expect(page.locator(".sidebar")).to_be_visible()
    page.locator('.sidebar [data-nav="/"]').click()
    expect(page).to_have_url(ORIGIN + "/#/")
    expect(page.locator('.sidebar [data-nav="/"]')).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".sidebar")).not_to_be_visible()
    expect(page.locator(".chat-card-item")).to_be_visible()
    page.locator(".tabbar button").click()
    page.locator('.sidebar [data-nav="/"]').click()
    expect(page.locator('.sidebar [data-nav="/"]')).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".sidebar")).to_be_visible()
    page.locator('.sidebar [data-nav="/"]').click()
    expect(page.locator('.sidebar [data-nav="/"]')).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".sidebar")).to_be_visible()
    expect(page).to_have_url(ORIGIN + "/#/")


def test_desktop_window_survives_workbench_navigation(console):
    page, _ = console
    page.goto(ORIGIN + "/#/connections")
    with page.expect_popup() as launch:
        page.locator('main a[href^="#/desktop/d1?viewer=1"]').click()
    child = launch.value
    expect(child).to_have_url(ORIGIN + "/#/desktop/d1?viewer=1")
    expect(child.locator('[data-action="exit"]')).to_be_attached()
    expect(child.locator('main')).not_to_contain_text('peer is not defined')
    expect(page).to_have_url(ORIGIN + "/#/connections")
    page.goto(ORIGIN + "/#/agent?tab=prompts")
    expect(page).to_have_url(ORIGIN + "/#/agent?tab=prompts")
    assert not child.is_closed()
    child.close()
    assert child.is_closed()
    expect(page).to_have_url(ORIGIN + "/#/agent?tab=prompts")



def test_clipboard_transfers_are_scoped_to_one_desktop_session(console):
    page, _ = console
    page.goto(ORIGIN + "/#/connections")
    result = page.evaluate("""async () => {
      const { desktopTransfers } = await import('/local/desktop-transfers.js');
      const old = {};
      const fresh = {};
      let live = old;
      const calls = [];
      const transfers = desktopTransfers(session => session === live);
      transfers.begin(old);
      let started;
      const firstStarted = new Promise(resolve => { started = resolve; });
      const uploading = transfers.upload(old, ['first', 'unexpected'], (file, signal) => {
        calls.push('old-upload:' + file);
        return new Promise((_, reject) => {
          signal.addEventListener('abort', () => reject(signal.reason), { once: true });
          started();
        });
      }).catch(error => error.name);
      let downloaded;
      const firstDownloaded = new Promise(resolve => { downloaded = resolve; });
      transfers.download(old, ['first', 'unexpected'], file => {
        calls.push('old-download:' + file);
        downloaded();
      });
      await Promise.all([firstStarted, firstDownloaded]);
      // Closing or switching to passive runs the production teardown. It doesn't
      // finish an old upload or dispatch the delayed second download.
      transfers.reset();
      live = null;
      const oldResult = await uploading;
      transfers.download(old, ['unexpected'], file => calls.push('old-download:' + file));
      transfers.begin(fresh);
      live = fresh;
      const freshUpload = await transfers.upload(fresh, ['one', 'two'], async (file, signal) => {
        if (!signal.aborted) calls.push('new-upload:' + file);
        return file;
      });
      await new Promise(resolve => {
        transfers.download(fresh, ['one', 'two'], file => {
          calls.push('new-download:' + file);
          if (file === 'two') resolve();
        });
      });
      transfers.reset();
      return { calls, oldResult, freshUpload };
    }""")
    assert result == {
        "calls": ["old-upload:first", "old-download:first", "new-upload:one",
                  "new-upload:two", "new-download:one", "new-download:two"],
        "oldResult": "AbortError", "freshUpload": ["one", "two"],
    }




def test_viewer_route_change_blocks_remaining_clipboard_uploads(console):
    page, data = console
    prefix = "/api/remote/devices/d1/desktop/"
    data[prefix + "prepare"] = {"route": "fixture"}
    data[prefix + "passive/prepare"] = {"passive_desktop": False}
    upload_urls = []
    aborted = []
    def hold_upload(route):
        upload_urls.append(route.request.url)
        # Deliberately leave the first upload in flight when the page exits.
    page.route("**/files/upload?**", hold_upload)
    page.on("requestfailed", lambda req: aborted.append(req.url))
    page.route("**/vendor/novnc/core/rfb.js", lambda route: route.fulfill(
        content_type="text/javascript", body="""
            export default class FakeRfb extends EventTarget {
              constructor() {
                super();
                this._decoders = {};
                this._sock = { sQpushBytes() {}, flush() {} };
                this._fbWidth = 1440;
                this._fbHeight = 900;
                window.fixtureRfb = this;
                setTimeout(() => {
                  this._rfbConnectionState = "connected";
                  this.dispatchEvent(new Event("connect"));
                  this.anxEvents.ext({t:"hello", features:["clip-files"], clip_dir:"test"});
                });
              }
              disconnect() {
                this._rfbConnectionState = "disconnected";
                this.dispatchEvent(new Event("disconnect"));
              }
              _sendEncodings() {}
              focus() {}
            }
        """))
    page.goto(ORIGIN + "/#/desktop/d1")
    page.wait_for_function("window.fixtureRfb?._rfbConnectionState === 'connected'")
    with page.expect_request(lambda req: "/files/upload?" in req.url):
        page.locator(".desktop-screen").evaluate("""node => {
          const payload = new DataTransfer();
          for (const name of ['first.txt', 'second.txt'])
            payload.items.add(new File(['fixture'], name, {type: 'text/plain'}));
          node.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, clipboardData: payload}));
        }""")
    page.goto(ORIGIN + "/#/desktop-passive/d1")
    expect(page.locator("main")).to_contain_text("Passive desktop unavailable")
    assert len(upload_urls) == 1
    assert "first.txt" in upload_urls[0]
    assert upload_urls[0] in aborted
