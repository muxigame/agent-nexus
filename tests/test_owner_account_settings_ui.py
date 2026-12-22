"""Browser tests for the account settings UI with synthetic REST responses."""
from pathlib import Path
import functools
import http.server
import json
import threading

import pytest

pw = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1] / "agent_nexus/static"
PAGE = """<!doctype html><meta charset=utf-8><main></main><script type=module>
import {accountsCard} from "/local/settings.js";
const node = await accountsCard({onLeave(callback) { window.fixtureLeave = callback; }});
if (node) document.querySelector("main").append(node);
</script>"""


class Fixture(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path != "/":
            return super().do_GET()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=UTF-8")
        self.end_headers()
        self.wfile.write(PAGE.encode())


@pytest.fixture(scope="module")
def browser_fixture():
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Fixture, directory=str(ROOT))) as server:
        server.timeout = .1
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                server.handle_request()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with pw.sync_playwright() as driver:
                with driver.chromium.launch(channel="msedge", headless=True,
                                            args=["--disable-background-networking"]) as browser:
                    yield browser, f"http://127.0.0.1:{server.server_port}"
        finally:
            stop.set()
            thread.join()


def state(revision="old"):
    data = {"supported": True, "accounts": {"mcp": "fixture-a", "terminal": "fixture-a"},
            "users": [{"name": "fixture-a"}, {"name": "fixture-b"}]}
    if revision is not None:
        data["revision"] = revision
    return data


@pytest.mark.parametrize("width", [1360, 390])
def test_stale_revision_refresh_and_partial_result(browser_fixture, width):
    browser, origin = browser_fixture
    gets, puts = [], []
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())

        def route(r):
            if r.request.method == "GET":
                gets.append(1)
                r.fulfill(json=state("old" if len(gets) == 1 else "fresh"))
                return
            assert r.request.headers["x-anx"] == "1"
            puts.append(r.request.post_data_json)
            if len(puts) == 1:
                r.fulfill(status=409, json={"revision": "fresh", "outcome": "refused", "services": []})
            else:
                r.fulfill(status=207, json={"revision": "next", "outcome": "partial",
                    "accounts": {"mcp": "fixture-b", "terminal": "fixture-a"},
                    "services": [{"name": "affected", "outcome": "failed"},
                                 {"name": "moved", "outcome": "restarted"}]})

        context.route("**/api/accounts", route)
        page = context.new_page()
        page.goto(origin)
        mcp, terminal = (
            page.get_by_role("combobox", name="Agent 和 MCP 插件"), page.get_by_role("combobox", name="远程终端"))
        mcp.select_option("fixture-b")
        pw.expect(page.get_by_role("status")).to_contain_text("本次修改未保存")
        pw.expect(mcp).to_be_disabled()
        pw.expect(terminal).to_be_disabled()
        page.get_by_role("button", name="刷新账户状态").click()
        pw.expect(mcp).to_be_enabled()
        assert len(puts) == 1
        mcp.select_option("fixture-b")
        pw.expect(page.get_by_role("status")).to_contain_text("账户策略已保存，但部分服务未成功切换")
        pw.expect(page.get_by_text("affected：重启失败")).to_be_visible()
        pw.expect(page.get_by_text("moved")).to_have_count(0)
        pw.expect(mcp).to_have_value("fixture-b")
        assert gets == [1, 1]
        assert puts == [{"expected_revision": "old", "changes": {"mcp": "fixture-b"}},
                        {"expected_revision": "fresh", "changes": {"mcp": "fixture-b"}}]


@pytest.mark.parametrize("mode", ["disconnect", "leave", "legacy"])
def test_unknown_does_not_replay_and_legacy_stays_flat(browser_fixture, mode):
    browser, origin = browser_fixture
    puts = []
    with browser.new_context() as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        page = context.new_page()

        def route(r):
            if r.request.method == "GET":
                r.fulfill(json=state(None if mode == "legacy" else "old"))
                return
            puts.append(r.request.post_data_json)
            if mode == "disconnect":
                r.abort("connectionreset")
            elif mode == "leave":
                page.evaluate("window.fixtureLeave()")
                r.fulfill(json={"revision": "new", "outcome": "committed",
                               "accounts": {"mcp": "fixture-a", "terminal": "fixture-b"}, "services": []})
            else:
                r.fulfill(json={"accounts": {"mcp": "fixture-a", "terminal": "fixture-b"}})

        context.route("**/api/accounts", route)
        page.goto(origin)
        select = page.get_by_role("combobox", name="远程终端")
        select.select_option("fixture-b")
        if mode == "disconnect":
            pw.expect(page.get_by_role("status")).to_contain_text("账户变更未确认")
            pw.expect(select).to_be_disabled()
            pw.expect(page.get_by_role("combobox", name="Agent 和 MCP 插件")).to_be_disabled()
        elif mode == "leave":
            pw.expect(page.get_by_role("status")).not_to_contain_text("账户策略已保存")
            pw.expect(select).to_be_disabled()
        else:
            pw.expect(select).to_have_value("fixture-b")
            pw.expect(select).to_be_enabled()
            assert puts == [{"terminal": "fixture-b"}]
        assert len(puts) == 1
