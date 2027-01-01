"""Private loopback browser smoke: local device ordering and detail."""
from pathlib import Path
import functools
import http.server
import json
import os
import re
import threading

import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "agent_nexus/static"
PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
<link rel=stylesheet href=/local/local.css><link rel=stylesheet href=/ui/owner-exec.css>
<main></main><script type=module>
import {devicesPage} from "/local/devices.js";
window.disposeFixturePage = null;
devicesPage({page:document.querySelector("main"), onLeave(fn){window.disposeFixturePage=fn;}, every(){}});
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
        pw.expect(detail.get_by_role("heading", name="This device")).to_have_attribute("title", re.compile("0\\.8\\.61"))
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


# The browser hits the actual local page over loopback. The first-party Manager
# response uses the same owner reader projection as the Gateway; only synthetic data.
def connection(device, state="device_running", *, seq=2, label=None):
    summary = label or "git status"
    command = {"id": f"command-{seq}", "seq": seq, "summary": summary, "kind": "exec",
               "state": state, "target_device_id": device, "output": "private-raw-output"}
    if state == "device_exit":
        command.update(exit_code=0, completed_age_ms=650, duration_ms=83)
    history = [{"id": "file-1", "seq": 1, "kind": "file", "tool_name": "读取文件",
                "state": "tool_succeeded", "target_device_id": device, "duration_ms": 15}]
    return {"id": "same-connection", "source": "mcp-session", "state": "active",
            "device_ids": [device], "commands": [command], "history": [command, *history]}


@pytest.mark.parametrize("width", [1360, 390])
def test_trusted_device_exec_is_inline_and_scoped(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        catalog = {"devices": [*PEERS, dict(device_id="revoked", display_name="Revoked", revoked=True),
                               dict(device_id="locked", display_name="Locked", online=True, locked=True)],
                   "lock": {}, "remote": True, "gateway_id": "fixture", "active_exec_local": True,
                   "owner_exec_origin": "https://console-must-not-be-contacted.invalid"}
        context.route(origin + "/api/devices", lambda route: route.fulfill(json=catalog))
        responses = {
            "local": {"sessions": [connection("local", "device_exit")]},
            "peer": {"sessions": [connection("peer", label="python -B -m pytest -q tests"),
                                  {**connection("local", label="foreign item"), "id": "foreign"}]},
        }
        requests, pending = [], []
        delayed = {"local": False}

        def api(route):
            target = route.request.url.rsplit("/", 1)[-1]
            requests.append((target, route.request.headers.get("x-anx")))
            if delayed.get(target):
                pending.append(route)
                return
            status = responses[target].get("status", 200)
            route.fulfill(status=status, json=responses[target])

        context.route(origin + "/api/active-exec/*", api)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("""Object.defineProperty(navigator,"clipboard",{value:{
            writeText: async (text) => {window.fixtureCopied = text;}
        }});""")
        page.goto(origin)
        detail = page.locator(".device-detail")
        card = detail.get_by_role("region", name="活跃连接")

        def choose(ident):
            if width < 680 and detail.get_by_role("button", name="设备列表").is_visible():
                detail.get_by_role("button", name="设备列表").click()
            page.locator(f'.device-row[data-device="{ident}"]').click()

        choose("local")
        latest = card.locator(".owner-exec-command")
        ring = card.locator(".owner-exec-ring")
        mark = card.locator(".owner-exec-result")
        pw.expect(latest).to_have_text("git status")
        pw.expect(mark).to_have_text("✓")
        assert ring.evaluate("(el) => getComputedStyle(el).animationIterationCount") == "infinite"
        card.get_by_role("button", name="复制").click()
        assert page.evaluate("window.fixtureCopied") == "git status"

        long = "git safe summary " + ("synthetic redacted words " * 48)
        responses["local"] = {"sessions": [connection("local", seq=3, label=long)]}
        pw.expect(latest).to_have_text(long)
        pw.expect(mark).to_have_text("")
        assert latest.evaluate("(el) => el.scrollWidth>el.clientWidth && getComputedStyle(el).textOverflow==='ellipsis'")
        assert latest.evaluate("(el) => getComputedStyle(el).animationName") == "owner-exec-reveal"
        card.get_by_role("button", name="MCP 连接 01").click()
        pw.expect(card.locator(".owner-exec-history").get_by_text("读取文件")).to_be_visible()
        assert "private-raw-output" not in card.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # Hang the next local response, switch away, then deliver stale data.
        delayed["local"] = True
        for _ in range(7):
            if pending:
                break
            page.wait_for_timeout(200)
        assert pending
        delayed["local"] = False
        choose("peer")
        pw.expect(latest).to_have_text("python -B -m pytest -q tests")
        for old in pending:
            try:
                old.fulfill(json={"sessions": [connection("local", seq=9, label="stale data")]})
            except pw.Error:
                pass  # actual network abort wins
        pw.expect(latest).to_have_text("python -B -m pytest -q tests")
        assert "foreign item" not in card.inner_text()
        assert not errors
        assert all(header == "1" for _, header in requests)
        assert len(context.pages) == 1 and page.url.split("#", 1)[0] == origin + "/"

        # True permission errors, unavailable mode, valid empty data, and
        # device catalog flags all clear any previously expanded history.
        for status, text in [(403, "访问被拒绝"), (503, "暂未提供"), (404, "已不在当前网关")]:
            card.locator(".owner-exec-toggle").click()
            pw.expect(card.locator(".owner-exec-calls")).to_be_visible()
            responses["peer"] = {"status": status, "sessions": [connection("peer")]}
            pw.expect(card.get_by_text(text, exact=False)).to_be_visible()
            pw.expect(card.locator("pre")).to_have_count(0)
            responses["peer"] = {"sessions": [connection("peer")]}
            pw.expect(latest).to_have_text("git status")
        responses["peer"] = {"sessions": []}
        pw.expect(card.get_by_text("当前没有活跃连接")).to_be_visible()
        choose("revoked")
        pw.expect(card.get_by_text("设备已吊销，无法查看。")).to_be_visible()
        choose("locked")
        pw.expect(card.get_by_text("设备已锁定", exact=False)).to_be_visible()
        choose("offline")
        pw.expect(card.get_by_text("设备已离线", exact=False)).to_be_visible()
        assert not {"revoked","locked","offline"} & {ident for ident,_ in requests}

        choose("local")
        pw.expect(latest).to_have_text(long)
        page.evaluate('window.dispatchEvent(new Event("offline"))')
        pw.expect(card.get_by_text("已断开连接", exact=False)).to_be_visible()
        pw.expect(card.locator("pre")).to_have_count(0)
        catalog["lock"] = {"locked": True}
        page.evaluate('window.dispatchEvent(new Event("anx:lockchange"))')
        pw.expect(card.get_by_text("解锁本机后可查看。")).to_be_visible()
        page.evaluate("window.disposeFixturePage?.()")


def test_old_gateway_never_redirects_to_owner_login(fixture_browser):
    browser, origin = fixture_browser
    with browser.new_context() as context:
        requests = []
        def capture(route):
            requests.append(route.request.url)
            route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
        context.route("**/*", capture)
        context.route(origin + "/api/devices", lambda r: r.fulfill(json={
            "devices": PEERS, "gateway_id": "fixture", "owner_exec_origin": "https://old.invalid"}))
        page = context.new_page()
        page.goto(origin)
        page.locator('.device-row[data-device="local"]').click()
        card = page.get_by_role("region", name="活跃连接")
        pw.expect(card.get_by_text("暂时无法显示", exact=False)).to_be_visible()
        assert not card.locator("a").count()
        assert all(url.startswith(origin + "/") and "/api/active-exec" not in url for url in requests)


@pytest.mark.parametrize("width", [1360, 390])
def test_global_active_exec_and_no_gateway_hides_entry(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        catalog = {"devices": PEERS, "lock": {}, "remote": True, "gateway_id": "fixture", "active_exec_local": True}
        context.route(origin + "/api/devices", lambda route: route.fulfill(json=catalog))
        context.route(origin + "/api/topology", lambda route: route.fulfill(json={"devices": PEERS, "edges": []}))
        seen = []
        local, peer = connection("local"), connection("peer", seq=3, label="python -m pytest -q tests")
        row = {**peer, "device_ids": ["local","peer"], "history": [*peer["history"],*local["history"]]}
        def api(route):
            seen.append(route.request.headers.get("x-anx"))
            route.fulfill(json={"sessions": [row]})
        context.route(origin + "/api/active-exec", api)
        page = context.new_page()
        page.goto(origin)
        page.get_by_role("button", name="拓扑").click()
        global_card = page.get_by_role("region", name="全网活跃连接")
        pw.expect(global_card).to_have_count(0)
        page.get_by_role("button", name="全网").click()
        pw.expect(global_card.locator(".owner-exec-command")).to_have_text("python -m pytest -q tests")
        global_card.locator(".owner-exec-toggle").click()
        global_card.locator(".owner-exec-history details.chat-tool > summary").evaluate_all("(rows) => rows.forEach(row => row.click())")
        pw.expect(global_card.locator(".owner-exec-history pre").get_by_text("git status")).to_be_visible()
        pw.expect(global_card.locator(".owner-exec-history pre").get_by_text("python -m pytest -q tests")).to_be_visible()
        assert seen and set(seen) == {"1"}
        page.get_by_role("button", name="本机", exact=True).click()
        pw.expect(global_card).to_have_count(0)
        # No enrolled gateway: neither the local detail nor network-wide UI exposes an entry,
        # even if the advertised capability reached the browser in a stale catalog.
        catalog.pop("gateway_id")
        page.reload()
        page.get_by_role("button", name="全网").click()
        pw.expect(global_card).to_have_count(0)
        page.get_by_role("button", name="列表").click()
        page.locator('.device-row[data-device="local"]').click()
        pw.expect(page.get_by_role("region", name="活跃连接")).to_have_count(0)


@pytest.mark.parametrize("width", [1360, 390])
def test_standalone_only_local_device_has_activity_and_recovers_mode_transition(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        traffic = []
        def same_origin(route):
            traffic.append(route.request.url)
            route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
        context.route("**/*", same_origin)
        catalog = {"devices": PEERS, "lock":{}, "active_exec_self":True}
        gateway = {"online": False}
        context.route(origin + "/api/devices", lambda route: route.fulfill(json=catalog))
        context.route(origin + "/api/remote/connections", lambda route: route.fulfill(json={"gateway": gateway}))
        captured = []
        def history(route):
            path = route.request.url.removeprefix(origin)
            captured.append((path, route.request.headers.get("x-anx")))
            summary = "git --version" if path == "/api/active-exec-self" else "python -B -m pytest -q tests"
            route.fulfill(json={"sessions": [connection("local", label=summary),
                         {**connection("peer", label="foreign command"), "id": "foreign"}]})
        context.route(origin + "/api/active-exec-self", history)
        context.route(origin + "/api/active-exec/local", history)
        page = context.new_page()
        page.goto(origin)
        detail = page.locator(".device-detail")
        card = detail.get_by_role("region", name="活跃连接")

        def choose(ident):
            if width < 680 and detail.get_by_role("button", name="设备列表").is_visible():
                detail.get_by_role("button", name="设备列表").click()
            page.locator(f'.device-row[data-device="{ident}"]').click()

        choose("local")
        pw.expect(card.locator(".owner-exec-command")).to_have_text("git --version")
        pw.expect(card.get_by_text("仅本机")).to_be_visible()
        card.locator(".owner-exec-toggle").click()
        pw.expect(card.locator(".owner-exec-calls")).to_be_visible()
        assert "foreign command" not in card.inner_text()
        assert captured and set(captured) == {("/api/active-exec-self","1")}
        choose("peer")
        pw.expect(card).to_have_count(0)

        page.get_by_role("button", name="拓扑").click()
        pw.expect(page.get_by_role("region", name="活跃连接").locator(".owner-exec-command")).to_have_text("git --version")
        page.get_by_role("button", name="全网").click()
        pw.expect(page.get_by_role("region", name="全网活跃连接")).to_have_count(0)
        pw.expect(page.get_by_role("region", name="活跃连接")).to_have_count(0)
        assert all("/api/active-exec/" not in url for url in traffic)

        # The same local device switches back to the gateway aggregate if it connects.
        catalog.update(gateway_id="new-gateway",active_exec_local=True)
        gateway["online"] = True
        page.get_by_role("button", name="列表").click()
        page.evaluate('window.dispatchEvent(new Event("online"))')
        choose("local")
        pw.expect(card.locator(".owner-exec-command")).to_have_text("python -B -m pytest -q tests")
        pw.expect(card.get_by_text("仅本机")).to_have_count(0)
        assert ("/api/active-exec/local","1") in captured
        catalog["lock"] = {"locked":True}
        page.evaluate('window.dispatchEvent(new Event("anx:lockchange"))')
        pw.expect(card.get_by_text("解锁本机后可查看。")).to_be_visible()
        pw.expect(card.locator("pre")).to_have_count(0)
        assert all(url.startswith(origin + "/") for url in traffic)


def test_a_call_opens_to_its_input_and_output_and_remote_control_is_listed(fixture_browser):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": 1360, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/api/devices", lambda route: route.fulfill(json={
            "devices": PEERS, "lock": {}, "remote": True, "gateway_id": "fixture", "active_exec_local": True}))
        row = connection("local", "device_exit", label="make -C /srv/demo test")
        row["history"] = [{**row["commands"][0], "tool_name": "exec_command", "detail": 9,
                           "input": {"cmd": "make -C /srv/demo test", "workdir": "/srv/demo"}}]
        row["commands"] = row["history"]
        visits = [{"id": "v1", "service": "desktop", "age_ms": 125_000, "way": {"kind": "direct", "via": "", "rtt_ms": 18},
                   "caller_device_id": "peer", "caller_device_label": "Peer", "target_device_id": "local", "target_device_label": "This device"},
                  {"id": "v2", "service": "terminal", "age_ms": 9_000, "way": {"kind": "relay", "via": "Relay", "rtt_ms": None},
                   "caller_device_id": "local", "caller_device_label": "This device", "target_device_id": "peer", "target_device_label": "Peer"}]
        asked = []

        def api(route):
            if "?event=" in route.request.url:
                asked.append(route.request.url.split("?event=")[1])
                return route.fulfill(json={"id": "command-2", "input": row["history"][0]["input"], "output": "all <b>12</b> passed"})
            route.fulfill(json={"sessions": [row], "remote": visits})
        context.route(re.compile(re.escape(origin) + r"/api/active-exec/local(\?.*)?$"), api)
        page = context.new_page()
        page.goto(origin)
        page.locator('.device-row[data-device="local"]').click()
        card = page.get_by_role("region", name="活跃连接")
        rows = card.locator(".owner-visit")
        pw.expect(rows).to_have_count(2)
        pw.expect(card.locator(".owner-visit-who")).to_have_text(["来自 Peer", "正在控制 Peer"])
        pw.expect(rows.first.locator(".owner-visit-time")).to_have_text("2 分钟")
        rows.first.locator("summary").click()
        pw.expect(rows.first.get_by_text("直连 · 18 ms")).to_be_visible()
        refused = []
        context.route(origin + "/api/remote-sessions/v1/end", lambda route: (
            refused.append(route.request.method), route.fulfill(status=502, json={"error": "设备没有回应"})))
        rows.first.get_by_role("button", name="断开").click()
        pw.expect(rows.first.locator(".owner-visit-note")).to_have_text("没能断开：设备没有回应")
        assert refused == ["POST"]
        pw.expect(rows.first.get_by_text("直连 · 18 ms")).to_be_visible()  # the row stays open
        card.locator(".owner-exec-toggle").click()
        assert not asked
        call = card.locator(".owner-exec-calls > details")
        call.locator("summary").click()
        pw.expect(call.locator(".chat-tool-output")).to_have_text("all <b>12</b> passed")
        pw.expect(call.locator(".chat-tool-input")).to_have_text("make -C /srv/demo test")
        pw.expect(call.locator(".chat-tool-fields dd")).to_have_text(["/srv/demo"])
        page.wait_for_timeout(2300)  # two more answers: it stays open, and is not asked for again
        pw.expect(call.locator(".chat-tool-output")).to_be_visible()
        assert asked == ["command-2"]
        visits.clear()
        pw.expect(rows).to_have_count(0)
