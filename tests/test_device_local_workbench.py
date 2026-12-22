"""Private loopback browser smoke: local device ordering and detail."""
from pathlib import Path
import functools
import http.server
import json
import os
import threading

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "agent_nexus/static"
PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
<link rel=stylesheet href=/local/local.css><main></main><script type=module>
import {devicesPage} from "/local/devices.js";
const listeners = [];
const activitySource = new URLSearchParams(location.search).has("fixture-activity")
  ? { subscribe(device, render) {
    listeners.push({device, render, detached:false});
    return () => { listeners.at(-1).detached = true; };
  } } : undefined;
window.fixtureListeners = listeners;
devicesPage({page:document.querySelector("main"), onLeave(){}, every(){}}, {activitySource});
</script>"""
PEERS = [
    dict(device_id="peer", display_name="Peer", online=True, desktop=True, terminal=True, port_mapping=True),
    dict(device_id="local", display_name="Duplicate", online=False),
    dict(device_id="offline", display_name="Offline", online=False),
    dict(device_id="local", display_name="This device", online=True, self=True, port_mapping=True, version="0.8.61"),
]


class Fixture(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        routes = {
            "/api/devices": {"devices": PEERS, "lock": {}, "remote": True, "gateway_id": "fixture"},
            "/api/remote/connections": {"gateway": {"online": True}},
            "/api/port-mapping/grants": {"grants": []},
        }
        if self.path.split("?", 1)[0] == "/":
            payload, mime = PAGE.encode(), "text/html; charset=utf-8"
        elif self.path in routes:
            payload, mime = json.dumps(routes[self.path]).encode(), "application/json"
        else:
            super().do_GET()
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture(scope="module")
def fixture_browser():
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Fixture, directory=str(STATIC))) as server:
        server.timeout = 0.15
        done = threading.Event()

        def handle():
            while not done.is_set():
                server.handle_request()

        thread = threading.Thread(target=handle, daemon=True)
        thread.start()
        try:
            with pw.sync_playwright() as driver:
                with driver.chromium.launch(channel="msedge", headless=True,
                                            args=["--disable-background-networking"]) as browser:
                    yield browser, f"http://127.0.0.1:{server.server_port}"
        finally:
            done.set()
            thread.join()


@pytest.mark.parametrize("width", [1360, 390])
def test_own_device_detail(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin)
        rows = page.locator(".device-row")
        pw.expect(rows).to_have_count(3)
        assert rows.evaluate_all("(rows) => rows.map(row => row.dataset.device)") == ["local", "peer", "offline"]
        pw.expect(page.locator('[aria-current="true"]')).to_have_attribute("data-device", "peer")
        search = page.get_by_role("searchbox")
        search.fill("本机")
        pw.expect(page.locator(".device-row:visible")).to_have_count(1)
        search.fill("")
        rows.first.click()
        detail = page.locator(".device-detail")
        pw.expect(detail.get_by_role("heading", name="This device")).to_be_visible()
        pw.expect(detail.get_by_text("Agent Nexus 0.8.61")).to_be_visible()
        pw.expect(detail.get_by_role("heading", name="活跃连接")).to_be_visible()
        pw.expect(detail.get_by_text("暂时无法显示", exact=False)).to_be_visible()
        pw.expect(detail.get_by_role("link", name="查看网关")).to_have_attribute("href", "#/network")
        assert detail.get_by_role("button", name="更多操作").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if target := os.environ.get("ANX_DEVICE_TEST_SCREENSHOTS"):
            output = Path(target)
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / f"local-device-{width}.png")
        detail.get_by_role("button", name="授权本机端口").click()
        dialog = page.get_by_role("dialog")
        pw.expect(dialog.get_by_label("授权给")).to_be_visible()
        pw.expect(dialog.get_by_label("授权给").locator("option")).to_have_count(2)
        dialog.get_by_role("button", name="完成").click()
        if width < 680:
            detail.get_by_role("button", name="设备列表").click()
        rows.nth(1).click()
        pw.expect(detail.get_by_role("heading", name="Peer")).to_be_visible()
        pw.expect(detail.get_by_role("button", name="端口映射")).to_be_enabled()
        assert not errors


# This fixed sanitized response matches the real ASGI/Exec browser-independent
# lifecycle test (git version, long opaque command, scoped read-only close).
def live_response(state="running"):
    return {"sessions": [{"id": "fixture-session", "task_label": "诊断", "device_id": "local", "state": "active",
                          "commands": [
                              {"id": "version", "summary": "git --version", "state": "finished",
                               "exit_code": 0, "duration_ms": 57},
                              {"id": "delayed", "summary": "Workspace 命令（详情未记录）", "state": state,
                               **({"exit_code": 3, "duration_ms": 1805} if state == "finished" else {})},
                          ]}]}


@pytest.mark.parametrize("width", [1360, 390])
def test_injected_activity_lifecycle(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.add_init_script("""Object.defineProperty(navigator, "clipboard", {
          value: {writeText: async (text) => { window.fixtureCopied = text; }}
        });""")
        page = context.new_page()
        page.goto(origin + "/?fixture-activity=1")
        rows = page.locator(".device-row")
        pw.expect(rows).to_have_count(3)
        rows.first.click()
        card = page.get_by_role("region", name="活跃连接")
        pw.expect(card.get_by_role("status")).to_have_text("正在加载活跃连接…")

        def render(result, callback=0):
            page.evaluate("([i,data]) => window.fixtureListeners[i].render(data)", [callback, result])

        render({"sessions": []})
        pw.expect(card.get_by_role("status")).to_have_text("当前没有活跃连接。")
        response = live_response()
        other = {"id": "other", "device_id": "peer", "task_label": "维护", "state": "active"}
        ended = {"id": "ended", "device_id": "local", "task_label": "设备检查", "state": "closed"}
        response["sessions"] += [other, ended]
        render(response)
        pw.expect(card.get_by_role("heading", name="诊断")).to_be_visible()
        pw.expect(card.get_by_role("heading", name="维护")).to_have_count(0)
        pw.expect(card.get_by_role("heading", name="设备检查")).to_have_count(0)
        pw.expect(card.get_by_text("运行中", exact=True)).to_be_visible()
        pw.expect(card.get_by_role("button", name="复制命令")).to_have_count(1)
        card.get_by_role("button", name="复制命令").click()
        assert page.evaluate("window.fixtureCopied") == "git --version"
        render(live_response("finished"))
        pw.expect(card.get_by_text("退出码 3 · 1805 ms")).to_be_visible()
        gateway = live_response()
        gateway["sessions"][0]["commands"] = [
            {"state": "gateway_sent", "summary": "git --version"},
            {"state": "device_running"},
            {"state": "device_exit", "exit_code": 7},
            {"state": "unconfirmed"},
        ]
        render(gateway)
        for state in ("已发给设备", "设备确认仍运行", "设备已返回退出码 7", "状态未确认"):
            pw.expect(card.get_by_text(state, exact=True)).to_be_visible()
        render({"sessions": []})
        pw.expect(card.get_by_role("heading", name="诊断")).to_have_count(0)
        if width < 680:
            page.get_by_role("button", name="设备列表").click()
        rows.nth(1).click()
        assert page.evaluate("window.fixtureListeners[0].detached")
        render(live_response())  # Late reply from the previous selected device.
        pw.expect(card.get_by_role("heading", name="诊断")).to_have_count(0)
        pw.expect(card.get_by_text("暂时无法显示活跃连接", exact=False)).to_be_visible()
        if width < 680:
            page.get_by_role("button", name="设备列表").click()
        rows.first.click()
        pw.expect(card.get_by_role("status")).to_have_text("正在加载活跃连接…")
        render(live_response(), callback=0)
        pw.expect(card.get_by_role("heading", name="诊断")).to_have_count(0)
        render(live_response(), callback=1)
        pw.expect(card.get_by_role("heading", name="诊断")).to_be_visible()
        page.evaluate('window.dispatchEvent(new Event("anx:unauthorized"))')
        pw.expect(card.get_by_role("status")).to_have_text("执行记录暂不可用。")
        render(live_response(), callback=1)
        pw.expect(card.get_by_role("heading", name="诊断")).to_have_count(0)

@pytest.mark.parametrize("width", [1360, 390])
def test_owner_execution_link_on_local_and_remote_device(fixture_browser, width):
    browser, origin = fixture_browser
    gateway = origin.replace("127.0.0.1", "localhost")
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        requests = []

        def route_request(route):
            url = route.request.url
            if url.startswith(origin + "/"):
                route.continue_()
            elif url.startswith(gateway + "/devices/"):
                requests.append(dict(route.request.headers))
                route.fulfill(content_type="text/plain", body="Owner console for the selected device")
            else:
                route.abort()

        context.route("**/*", route_request)
        devices = {"devices": [*PEERS, dict(device_id="revoked", display_name="Revoked", revoked=True)],
                   "lock": {}, "remote": True, "gateway_id": "fixture", "owner_exec_origin": gateway}
        context.route(origin + "/api/devices", lambda route: route.fulfill(json=devices))
        page = context.new_page()
        page.goto(origin)
        detail = page.locator(".device-detail")
        link = detail.get_by_role("link", name="查看执行")
        for ident in ("local", "peer"):
            page.locator(f'.device-row[data-device="{ident}"]').click()
            pw.expect(link).to_have_attribute("href", gateway + "/devices/" + ident + "/active-exec")
            pw.expect(link).to_have_attribute("rel", "noopener noreferrer")
            if width < 680:
                detail.get_by_role("button", name="设备列表").click()
        assert not requests  # selection and hover cause no console request
        page.locator('.device-row[data-device="local"]').click()
        with context.expect_page() as opened:
            link.click()
        console = opened.value
        console.wait_for_load_state()
        assert console.url == gateway + "/devices/local/active-exec"
        assert console.evaluate("window.opener === null")
        assert requests and "referer" not in requests[-1]
        console.close()

        devices["owner_exec_origin"] = "https://account:secret@example.invalid"
        page.reload()
        page.locator('.device-row[data-device="local"]').click()
        pw.expect(link).to_have_count(0)
        pw.expect(detail.get_by_text("暂时无法显示活跃连接", exact=False)).to_be_visible()
        devices["owner_exec_origin"] = gateway
        devices["lock"] = {"locked": True}
        page.reload()
        page.locator('.device-row[data-device="local"]').click()
        pw.expect(link).to_have_count(0)
        pw.expect(detail.get_by_text("解锁本机后可查看。")).to_be_visible()
