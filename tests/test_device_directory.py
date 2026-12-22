"""Exercise the actual local device directory in Edge using synthetic devices only."""
from __future__ import annotations

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect  # noqa: E402

from test_workbench_smoke import ORIGIN, console  # noqa: E402,F401


@pytest.fixture
def directory(console):
    page, data = console
    data["/api/devices"] = {
        "gateway_id": "test-session",
        "devices": [
            {"device_id": "self", "display_name": "工作电脑", "self": True, "online": True, "os_family": "windows"},
            {"device_id": "mac 1", "display_name": "客厅的 Mac mini", "online": True, "desktop": True, "files": True,
             "terminal": True, "relay_capable": True, "relay_managed": True, "os": "macOS Hidden Version", "os_family": "macos", "gateway_rtt_ms": 12},
            {"device_id": "linux", "display_name": "开发服务器", "online": True, "os_family": "ubuntu", "terminal": True},
            {"device_id": "pc", "display_name": "笔记本", "online": False, "os_family": "windows"},
            {"device_id": "bad", "display_name": "旧电脑", "online": True, "revoked": True, "desktop": True,
             "terminal": True, "files": True, "os_family": "windows"},
        ],
    }
    data["/api/remote/connections"] = {"me": "self", "gateway": {"origin": "https://hub.example.test", "online": True}}
    return page, data["/api/devices"]


def test_device_directory_and_quick_links(directory):
    page, data = directory
    page.goto(ORIGIN + "/#/connections")
    quick = page.locator('.quick-device[data-device="mac 1"]')
    expect(quick).not_to_contain_text("Hidden Version")
    expect(quick.locator(".pill")).to_have_count(1)
    for width in [320, 375, 540, 768, 1280]:
        page.set_viewport_size({"width": width, "height": 800})
        assert quick.evaluate("""row => {
            const a=row.getBoundingClientRect(), b=row.querySelector('.pill').getBoundingClientRect();
            return Math.abs(a.left + a.right - b.left - b.right) < 2 &&
                   Math.abs(a.top + a.bottom - b.top - b.bottom) < 2 && row.scrollWidth <= row.clientWidth + 1;
        }"""), width
    page.evaluate("localStorage.setItem('anx.devices.view', 'topology')")
    quick.locator(".quick-open").click()
    expect(page.locator(".device-name h2")).to_have_text("客厅的 Mac mini")
    expect(page.locator("main")).not_to_contain_text("Hidden Version")
    expect(page.locator(".device-rows .device-row")).to_have_count(5)
    expect(page.locator('.device-row[aria-current="true"]')).to_have_attribute("data-device", "mac 1")
    expect(page.locator(".device-name .pill")).to_have_text("在线")
    expect(page.locator(".device-meta")).not_to_contain_text("mac 1")
    expect(page.locator(".device-name h2")).to_have_attribute("title", "客厅的 Mac mini · 设备 ID：mac 1")
    expect(page.locator(".device-enter")).to_have_attribute("href", "#/desktop/mac%201?viewer=1&gateway=test-session")
    expect(page.get_by_role("link", name="终端", exact=True)).to_have_attribute("href", "#/terminal/mac%201?viewer=1&gateway=test-session")
    expect(page.get_by_role("button", name="文件传输")).to_be_enabled()
    page.get_by_role("button", name="更多操作").click()
    expect(page.get_by_role("menuitem", name="吊销")).to_be_enabled()
    expect(page.get_by_role("menuitem", name="删除")).to_be_disabled()
    expect(page.get_by_role("menuitem", name="启动 Codex")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("menuitem", name="在本机终端打开")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.get_by_role("button", name="更多操作")).to_be_focused()
    expect(page.get_by_role("menu")).not_to_be_visible()
    page.locator('[data-device="linux"]').press("Enter")
    expect(page.locator(".device-name h2")).to_have_text("开发服务器")
    expect(page.locator(".device-enter")).to_have_count(0)
    expect(page.get_by_role("button", name="文件传输")).to_be_disabled()
    expect(page.locator(".device-actions a[href]")).to_have_count(1)
    expect(page.get_by_role("button", name="中转配置")).to_be_disabled()
    page.locator('[data-device="pc"]').press("Space")
    expect(page.locator(".device-name .pill")).to_have_text("离线")
    expect(page.get_by_role("button", name="中转配置")).to_be_enabled()
    expect(page.locator(".device-detail a[href]")).to_have_count(0)
    page.reload()
    expect(page.locator(".device-name h2")).to_have_text("笔记本")
    page.locator('[data-device="bad"]').click()
    expect(page.locator(".device-name .pill")).to_have_text("已吊销")
    expect(page.get_by_role("button", name="中转配置")).to_be_disabled()
    expect(page.locator(".device-detail a[href]")).to_have_count(0)
    expect(page.get_by_role("button", name="文件传输")).to_be_disabled()
    page.locator('[data-device="self"]').click()
    expect(page.locator(".device-row").first).to_have_attribute("data-device", "self")
    expect(page.locator(".device-name .tag")).to_have_text("本机")
    expect(page.locator(".device-detail .device-screen")).to_have_count(1)
    expect(page.get_by_role("region", name="本机概况")).to_be_visible()
    expect(page.get_by_role("region", name="活跃连接")).to_be_visible()
    expect(page.locator(".device-detail .device-stage")).to_have_count(0)
    page.locator(".device-rail input").fill("linux")
    expect(page.locator(".device-row:visible")).to_have_count(1)
    page.locator(".device-row:visible").click()
    page.get_by_role("button", name="拓扑", exact=True).click()
    expect(page.locator(".topo")).to_be_visible()
    page.get_by_role("button", name="列表", exact=True).click()
    expect(page.locator(".device-name h2")).to_have_text("开发服务器")
    expect(page.locator(".device-rail input")).to_have_value("linux")


def test_device_actions_target_selected_device(directory):
    page, data = directory
    writes = []
    commands = []

    def terminal(socket):
        socket.on_message(lambda command: commands.append(command))
        socket.send('{"type":"ready"}')

    page.context.route_web_socket("**/remote/devices/mac%201/terminal/ws?*", terminal)
    page.context.route("**/api/remote/devices/mac%201/terminal", lambda route: route.fulfill(json={
        "platform": "darwin", "clis": [{"id": "codex", "name": "Codex", "signed_in": True, "command": "codex"}]
    }))

    def save(route):
        writes.append((route.request.method, route.request.post_data_json))
        route.fulfill(json={})

    page.route("**/api/devices/mac%201/relay", save)
    page.route("**/api/remote/devices/mac%201/files?*", lambda route: route.fulfill(json={
        "route": "直连", "path": "/", "entries": [], "roots": []
    }))
    page.goto(ORIGIN + "/#/devices?device=mac%201")
    actions = page.get_by_role("group", name="设备操作")
    expect(actions.locator(".device-action-copy")).to_have_text(["文件传输", "终端", "端口映射暂不支持", "中转配置"])
    port = actions.get_by_role("button", name="端口映射", exact=False)
    expect(port).to_be_disabled()
    expect(port).to_have_attribute("title", "这台设备或网关尚不支持端口映射")
    more = actions.get_by_role("button", name="更多操作")
    expect(more.locator("svg rect")).to_have_count(4)
    expect(actions.get_by_text("启动 Codex")).to_have_count(0)

    files_url = ORIGIN + "/api/remote/devices/mac%201/files?path="
    with page.expect_request(files_url):
        actions.get_by_role("button", name="文件传输").click()
    expect(page.get_by_role("dialog", name="文件 · 客厅的 Mac mini")).to_be_visible()
    page.keyboard.press("Escape")

    relay = actions.get_by_role("button", name="中转配置")
    relay.press("Enter")
    dialog = page.get_by_role("dialog", name="中转设置 · 客厅的 Mac mini")
    expect(dialog).to_be_visible()
    assert writes == []
    dialog.get_by_role("button", name="取消").click()
    expect(relay).to_be_focused()
    assert writes == []
    relay.click()
    dialog.get_by_text("开启", exact=True).click()
    expect(dialog.get_by_role("radio", name="开启", exact=True)).to_be_checked()
    dialog.get_by_role("button", name="保存").click()
    expect(dialog).not_to_be_visible()
    assert writes == [("PUT", {"relay": {"mode": "on", "allow": None, "max_streams": None, "max_members": None}})]

    with page.expect_popup() as launch:
        actions.get_by_role("link", name="终端", exact=True).click()
    expect(launch.value).to_have_url(ORIGIN + "/#/terminal/mac%201?viewer=1&gateway=test-session")
    expect(page).to_have_url(ORIGIN + "/#/devices?device=mac%201")
    more.press("Space")
    with page.expect_popup() as cli:
        page.get_by_role("menuitem", name="启动 Codex").press("Enter")
    expect(cli.value).to_have_url(ORIGIN + "/#/terminal/mac%201?viewer=1&gateway=test-session&run=codex")
    for _ in range(80):
        if b"codex\r" in commands:
            break
        page.wait_for_timeout(25)
    assert commands.count(b"codex\r") == 1

    page.goto(ORIGIN + "/#/devices?device=mac%201")
    more.click()
    data["lock"] = {"locked": True}
    page.evaluate("window.dispatchEvent(new Event('anx:lockchange'))")
    expect(relay).to_be_disabled()
    expect(more).to_be_disabled()
    expect(page.get_by_role("menu")).to_have_count(0)
    assert len(writes) == 1


def test_device_detail_paints_with_connection_metrics_hung(directory):
    page, _ = directory
    held = []
    page.route("**/api/remote/connections", lambda route: held.append(route))
    page.goto(ORIGIN + "/#/devices?device=mac%201", wait_until="domcontentloaded")
    expect(page.locator(".device-name h2")).to_have_text("客厅的 Mac mini", timeout=2500)
    assert held


def test_device_disconnected_and_mobile(directory):
    page, data = directory
    data["devices"][1]["display_name"] = "桌面" * 50
    page.goto(ORIGIN + "/#/devices")
    for width in [1280, 920, 768, 680, 375, 320]:
        page.set_viewport_size({"width": width, "height": 680})
        for style in ["pure", "mica", "adwaita"]:
            page.evaluate("s => document.documentElement.dataset.style=s", style)
            if width <= 680:
                expect(page.locator(".device-detail")).not_to_be_visible()
            page.locator('[data-device="mac 1"]').click()
            expect(page.locator(".device-enter")).to_be_visible()
            assert page.evaluate("""() => document.documentElement.scrollWidth <= innerWidth &&
                ['.device-detail', '.device-screen', '.device-rows'].every(s => {
                    const e = document.querySelector(s); return e.scrollWidth <= e.clientWidth + 1;
                })"""), (width, style)
            assert page.locator(".device-actions").evaluate("""group => {
                const widths = [...group.children].map(e => e.getBoundingClientRect().width);
                return widths.length === 5 && Math.max(...widths.slice(0,4)) - Math.min(...widths.slice(0,4)) < 1
                    && widths[4] < widths[0] && [...group.children].every(e => e.scrollWidth <= e.clientWidth+1);
            }"""), (width, style)
            if width <= 680:
                expect(page.locator(".device-back")).to_be_focused()
                page.keyboard.press("Enter")
                expect(page.locator('[data-device="mac 1"]')).to_be_focused()
                expect(page.locator(".device-rail")).to_be_visible()
            elif width == 768:
                page.goto(ORIGIN + "/#/devices")
    data["devices"] = []
    page.reload()
    expect(page.locator("main")).to_contain_text("暂无设备")
    page.route("**/api/devices", lambda route: route.fulfill(status=409, json={"error": "offline"}))
    page.reload()
    expect(page.locator("main")).to_contain_text("还没有连接网关")
    expect(page.get_by_role("link", name="打开组网", exact=True)).to_have_attribute("href", "#/network")


def test_device_previews_are_explicit_ephemeral_and_bound(directory):
    page, data = directory
    # Stub just the frame producer; no screen or remote connection is used in this test.
    page.route("**/local/device-preview.js", lambda route: route.fulfill(content_type="text/javascript", body="""
        export async function loadDesktopPreview(device, {signal, gatewayId}) {
          if (gatewayId !== 'test-session' || device.device_id !== 'mac 1') throw new Error();
          window.calls = (window.calls || 0) + 1;
          if (window.hold) await new Promise(resolve => window.release = resolve);
          const frame = document.createElement('canvas');
          window.lastFrame = frame;
          return frame;
        }
    """))
    page.goto(ORIGIN + "/#/devices")
    preview = page.get_by_role("button", name="预览桌面", exact=True)
    image = page.locator(".device-stage canvas")
    expect(preview).to_be_visible()
    assert not page.evaluate("window.calls")
    preview.click()
    expect(image).to_have_count(1)
    assert page.evaluate("window.calls") == 1
    for width in [1280, 920, 768]:
        page.set_viewport_size({"width": width, "height": 680})
        assert page.evaluate("""() => {
            const [note, buttons, enter] = ['.device-preview-note', '.device-preview-controls','.device-enter-label']
                .map(selector => document.querySelector(selector).getBoundingClientRect());
            return note.right <= buttons.left && enter.top > buttons.bottom;
        }"""), width
    page.evaluate("window.dispatchEvent(new Event('offline'))")
    expect(image).to_have_count(0)
    assert page.evaluate("window.lastFrame.width === 0 && window.lastFrame.height === 0")
    page.evaluate("window.hold = true")
    preview.click()
    page.wait_for_function("window.calls === 2")
    page.locator('[data-device="pc"]').click()
    page.evaluate("() => {window.hold = false; window.release()}")
    expect(image).to_have_count(0)
    assert page.evaluate("window.lastFrame.width === 0 && window.lastFrame.height === 0")
    page.locator('[data-device="mac 1"]').click()
    expect(preview).to_be_visible()
    preview.click()
    expect(image).to_have_count(1)
    data["gateway_id"] = "replacement"
    page.evaluate("window.dispatchEvent(new Event('mcpmvisibilitychange'))")
    expect(image).to_have_count(0)
    assert page.evaluate("window.lastFrame.width === 0 && window.calls === 3")
    preview.click()
    expect(page.locator(".device-preview-note")).to_have_text("暂时无法预览")
    expect(page.locator(".device-enter")).to_be_visible()
    data["gateway_id"] = "test-session"
    page.evaluate("window.dispatchEvent(new Event('mcpmvisibilitychange'))")
    expect(page.locator(".device-preview-note")).to_be_empty()
    preview.click()
    expect(image).to_have_count(1)
    page.evaluate("window.dispatchEvent(new Event('anx:unauthorized'))")
    expect(image).to_have_count(0)
    preview.click()
    expect(image).to_have_count(1)
    data["lock"] = {"locked": True}
    page.evaluate("window.dispatchEvent(new Event('anx:lockchange'))")
    expect(image).to_have_count(0)
    expect(page.locator(".device-detail a[href]")).to_have_count(0)
    expect(page.get_by_role("button", name="文件传输")).to_be_disabled()
    del data["lock"]
    del data["gateway_id"]
    page.reload()
    expect(page.locator(".device-enter")).to_be_visible()
    expect(preview).to_have_count(0)
    data["gateway_id"] = "test-session"
    data["devices"][1]["desktop_mac_permissions"] = {"screen": False}
    page.reload()
    expect(page.locator(".device-detail")).to_contain_text("需要屏幕录制权限")
    expect(preview).to_have_count(0)
    data["remote"] = False
    page.reload()
    expect(page.locator(".device-detail a[href]")).to_have_count(0)
    expect(page.locator(".device-stage")).to_be_visible()


def test_temporary_port_mapping_and_owner_grant(directory):
    page, data = directory
    data["devices"][0]["port_mapping"] = True
    data["devices"][2]["port_mapping"] = True
    writes = []
    state = {"grants": [], "mappings": []}

    def serve(route):
        from urllib.parse import urlsplit
        path, method = urlsplit(route.request.url).path, route.request.method
        if method == "GET":
            return route.fulfill(json=state)
        assert route.request.headers["x-anx-gateway"] == "test-session"
        kind = path.split("/")[3]
        payload = route.request.post_data_json
        writes.append((kind, method, payload))
        if method == "POST":
            record = {"id": "egress", "remaining_s": 900, "local_port": 57289, **{
                k: val for k, val in payload.items() if k != "local_port"
            }}
            state[kind].append(record)
            return route.fulfill(status=201, json=record)
        state[kind].clear()
        route.fulfill(json=state)

    import re

    page.route(re.compile(r"/api/port-mapping(?:/|$)"), serve)
    page.goto(ORIGIN + "/#/devices?device=linux")
    page.get_by_role("button", name="端口映射", exact=True).click()
    dialog = page.get_by_role("dialog", name="端口映射")
    expect(dialog).to_contain_text("开发服务器")
    dialog.get_by_label("目标服务端口（TCP）").fill("3000")
    dialog.get_by_role("button", name="开启映射").click()
    expect(dialog).to_contain_text("已开启：请连接 127.0.0.1:57289。")
    dialog.get_by_role("button", name="停止映射").click()
    expect(dialog).to_contain_text("已停止映射")
    dialog.get_by_role("button", name="完成").click()
    page.locator('.device-row[data-device="self"]').click()
    page.get_by_role("button", name="授权本机端口", exact=True).click()
    dialog = page.get_by_role("dialog", name="授权本机端口")
    dialog.get_by_label("授权给", exact=True).select_option("linux")
    dialog.get_by_label("本机服务端口（TCP）").fill("3001")
    dialog.get_by_role("button", name="授权 15 分钟").click()
    expect(dialog).to_contain_text("开发服务器 → 127.0.0.1:3001")
    dialog.get_by_role("button", name="撤销授权").click()
    expect(dialog).to_contain_text("已撤销授权")
    assert writes == [
        ("mappings", "POST", {"peer": "linux", "port": 3000, "local_port": 0}),
        ("mappings", "DELETE", None),
        ("grants", "POST", {"peer": "linux", "port": 3001}),
        ("grants", "DELETE", None),
    ]
