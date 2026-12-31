"""Headless private fixture for Gateway owner view rendering and sign-out."""
import os
from pathlib import Path

import pytest

from test_device_local_workbench import fixture_browser, pw


def test_owner_exec_view_copies_visible_summary_and_clears_on_logout(fixture_browser):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": 390, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/owner-view", lambda r: r.fulfill(
            content_type="text/html",
            body='<meta charset=utf-8><div id=owner-exec data-device=fixture data-route=/audit></div>'
                 '<script type=module src=/console/owner-exec.js></script>',
        ))
        rows = {"sessions": [
            {"device_id": "fixture", "state": "active", "task_label": "<img src=not-an-image>",
             "commands": [{"state": "device_exit", "exit_code": 0, "summary": "git --version",
                           "output": "must-not-render"}]},
            {"device_id": "different", "state": "active", "task_label": "wrong-device"},
        ]}
        context.route(origin + "/audit", lambda r: r.fulfill(json=rows))
        page = context.new_page()
        page.add_init_script("""
        Object.defineProperty(navigator, 'clipboard', {value: {
          writeText: async text => {window.copied = text}
        }});
        """)
        page.goto(origin + "/owner-view")
        pw.expect(page.locator("pre")).to_have_text("git --version")
        assert page.locator("#owner-exec img").count() == 0
        assert "wrong-device" not in page.locator("#owner-exec").inner_text()
        assert "must-not-render" not in page.locator("#owner-exec").inner_text()
        page.get_by_role("button", name="复制").click()
        assert page.evaluate("window.copied") == "git --version"
        page.evaluate("new BroadcastChannel('anx-owner-session').postMessage('logout')")
        pw.expect(page.locator("pre")).to_have_count(0)

@pytest.mark.parametrize("width", [1360, 390])
def test_owner_row_latest_command_ring_result_and_idle_expiry(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/owner-view", lambda r: r.fulfill(
            content_type="text/html",
            body='<meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
                 '<link rel=stylesheet href=/console/owner-exec.css>'
                 '<div id=owner-exec data-device=fixture data-route=/audit></div>'
                 '<script type=module src=/console/owner-exec.js></script>',
        ))
        data = {"sessions": []}
        pulls = []

        def response(route):
            pulls.append(True)
            route.fulfill(json=data)

        def command(seq, state, summary, **kw):
            return {"seq": seq, "state": state, "summary": summary, **kw}

        def update(*items):
            data["sessions"] = [{
                "id": "stable-session", "device_id": "fixture", "state": "active",
                "task_label": "Workspace fixture", "commands": list(items),
            }]

        context.route(origin + "/audit", response)
        page = context.new_page()
        page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
          writeText: async text => {window.copied = text}
        }});""")
        page.goto(origin + "/owner-view")
        pw.expect(page.get_by_text("当前没有活跃连接")).to_be_visible()
        first = command(1, "device_exit", "git status", exit_code=0, completed_age_ms=400)
        update(first)
        row, pre, ring, mark = (page.locator(q) for q in
            [".owner-exec-row", ".owner-exec-line pre", ".owner-exec-ring", ".owner-exec-result"])
        pw.expect(pre).to_have_text("git status")
        pw.expect(mark).to_have_text("✓")
        assert ring.evaluate("(el)=>getComputedStyle(el).animationIterationCount") == "infinite"

        long_summary = "git safe summary " + ("synthetic redacted segment " * 64)
        second = command(2, "device_running", long_summary)
        update(second, first)  # old delayed completion is last, not the latest command
        pw.expect(pre).to_have_text(long_summary)
        pw.expect(row).to_have_count(1)
        assert pre.evaluate("(el)=> el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow === 'ellipsis'")
        assert pre.evaluate("(el)=> getComputedStyle(el).direction === 'ltr' && getComputedStyle(el).animationName === 'owner-exec-reveal'")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        pw.expect(mark).to_have_text("")
        row.get_by_role("button", name="复制").click()
        assert page.evaluate("window.copied") == long_summary

        before = len(pulls)
        update(first)
        page.wait_for_timeout(1150)
        assert len(pulls) > before
        pw.expect(pre).to_have_text(long_summary)
        pw.expect(mark).to_have_text("")
        update(command(2, "device_exit", long_summary, exit_code=3, completed_age_ms=1250))
        pw.expect(mark).to_have_text("×")
        pw.expect(mark).to_have_text("", timeout=3000)
        pw.expect(row).to_have_count(1)
        assert ring.evaluate("(el)=>getComputedStyle(el).animationIterationCount") == "infinite"

        recent = command(3, "unconfirmed", "Workspace 命令", output="fixture must not render")
        update(recent)
        data["sessions"][0]["history"] = [recent, {
            **first, "summary": "<img src=fixture-not-a-node>", "duration_ms": 42,
            "stderr": "fixture must not render", "exit_code": 5,
        }]
        pw.expect(pre).to_have_text("Workspace 命令")
        pw.expect(mark).to_have_text("")
        history = page.locator(".owner-exec-history")
        pw.expect(history).to_be_hidden()
        pre.click()  # The row expands even when clicking the visible command, not just the caret.
        pw.expect(history).to_be_visible()
        pw.expect(history.locator("details.chat-tool")).to_have_count(2)
        assert history.locator("pre").count() == 0  # one line each until it is opened
        history.locator("details.chat-tool > summary").evaluate_all("(rows) => rows.forEach(row => row.click())")
        assert history.locator("pre").all_text_contents() == ["Workspace 命令", "<img src=fixture-not-a-node>"]
        pw.expect(history.get_by_text("退出码 5", exact=True)).to_be_visible()
        assert "fixture must not render" not in history.inner_text()
        assert history.locator("img").count() == 0
        if directory := os.environ.get("ANX_OWNER_EXEC_TEST_SCREENSHOTS"):
            dest = Path(directory)
            dest.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=dest / f"owner-execution-{width}.png")
        pw.expect(history.get_by_role("button", name="复制")).to_have_count(0)
        row.get_by_role("button", name="Workspace fixture").click()
        pw.expect(history).to_be_hidden()
        assert history.locator("pre").count() == 0
        pre.click()
        pw.expect(history).to_be_visible()
        data["sessions"] = []
        pw.expect(row).to_have_count(0)
        pw.expect(page.get_by_text("当前没有活跃连接")).to_be_visible()


@pytest.mark.parametrize("width", [1280, 390])
def test_gateway_devices_inline_execution_is_exact_revocable_and_disposable(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/gateway-devices", lambda r: r.fulfill(content_type="text/html", body="""
          <!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
          <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
          <main class=page></main><script type=module>
          import {devicesPage} from "/console/pages.js";
          devicesPage({page:document.querySelector("main"), onLeave(fn){window.leaveFixture=fn},
            every(ms,fn){window.refreshCatalog=fn}}, {query:new URLSearchParams()});
          </script>"""))
        devices = {"active_exec_shares": True, "devices": [
            dict(device_id="work a", display_name="Fixture Work", online=True),
            dict(device_id="work-b", display_name="Fixture Peer", online=True),
        ]}
        context.route(origin + "/api/devices", lambda r: r.fulfill(json=devices))
        context.route(origin + "/api/invites", lambda r: r.fulfill(json={"invites": []}))
        page = context.new_page()
        page.add_init_script("""
          window.requests = [];
          const original = window.fetch;
          window.fetch = (resource, init) => {
            const url = String(resource);
            if (!url.startsWith("/api/owner/active-exec/")) return original(resource, init);
            window.requests.push(url);
            if (url.endsWith("work%20a")) return new Promise(resolve => {
              window.finishOld = () => resolve(new Response(JSON.stringify({sessions:[{
                id:"old", state:"active", device_id:"work a", task_label:"wrong session",
                commands:[{seq:1,state:"device_running",summary:"git wrong"}]}]})));
            });
            return original(resource, init);
          };
        """)
        allowed = True
        availability = "ready"

        def owner_response(route):
            if not allowed:
                return route.fulfill(status=401, json={"error": "unauthorized"})
            route.fulfill(json={"enabled": True, "availability": availability, "sessions": [
                {"id": "other", "state": "active", "device_id": "work a", "task_label": "wrong device",
                 "commands": [{"seq": 1, "state": "device_running", "summary": "git wrong"}]},
                {"id": "peer", "state": "active", "device_id": "work-b", "task_label": "Workspace",
                 "commands": [{"seq": 1, "state": "device_running", "summary": "git status --short"}]},
            ]})

        context.route(origin + "/api/owner/active-exec/work-b", owner_response)
        page.goto(origin + "/gateway-devices")
        actions = page.get_by_role("button", name="活跃连接", exact=True)
        pw.expect(actions).to_have_count(2)
        assert page.evaluate("window.requests") == []
        actions.first.click()
        page.wait_for_function("Boolean(window.finishOld)")
        actions.last.click()
        panel = page.locator(".owner-exec-device-panel")
        pw.expect(panel.get_by_role("heading", name="活跃连接 · Fixture Peer")).to_be_visible()
        pw.expect(panel.locator("pre")).to_have_text("git status --short")
        page.evaluate("window.finishOld()")
        pw.expect(panel.locator("pre")).to_have_text("git status --short")
        assert "wrong" not in panel.inner_text()
        assert page.evaluate("window.requests")[:2] == ["/api/owner/active-exec/work%20a", "/api/owner/active-exec/work-b"]
        panel.locator("pre").click()
        pw.expect(panel.get_by_role("heading", name="执行历史")).to_be_visible()
        availability = "not_authorized"
        pw.expect(panel.get_by_text("这台设备的执行记录未授权。")).to_be_visible()
        pw.expect(panel.locator("pre")).to_have_count(0)
        allowed = False
        pw.expect(panel.get_by_text("登录已过期或查看权限已撤销。")).to_be_visible()
        pw.expect(panel.locator("pre")).to_have_count(0)
        allowed = True
        devices["devices"][1]["revoked"] = True
        page.evaluate("window.refreshCatalog()")
        pw.expect(panel).to_have_count(0)
        pw.expect(actions).to_have_count(1)
        actions.first.click()
        page.evaluate("window.leaveFixture()")
        pw.expect(panel).to_have_count(0)
        final_count = page.evaluate("window.requests.length")
        page.wait_for_timeout(1100)
        assert page.evaluate("window.requests.length") == final_count


@pytest.mark.parametrize("width", [1280, 390])
def test_mcp_connections_show_real_targets_and_separate_same_actor_connections(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width": width, "height": 820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/mcp-connections", lambda r: r.fulfill(content_type="text/html", body="""
          <!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
          <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
          <main class=page></main><script type=module>
          import {devicesPage} from "/console/pages.js";
          devicesPage({page:document.querySelector("main"), onLeave(){}, every(){}}, {query:new URLSearchParams()});
          </script>"""))
        devices = {"active_exec_sessions": True, "devices": [
            dict(device_id="work-a", display_name="Fixture A", online=True),
            dict(device_id="work-b", display_name="Fixture B", online=True),
        ]}
        context.route(origin + "/api/devices", lambda r: r.fulfill(json=devices))
        context.route(origin + "/api/invites", lambda r: r.fulfill(json={"invites": []}))
        a = dict(seq=1, kind="exec", target_device_id="work-a", tool_name="exec_command",
                 summary="git status --short", state="device_exit", exit_code=0, completed_age_ms=8000, duration_ms=190)
        b = dict(seq=2, kind="file", target_device_id="work-b", tool_name="edit_file",
                 summary="file-token-fixture-must-not-render", state="tool_succeeded",
                 completed_age_ms=300, duration_ms=32, exit_code=77)
        other = dict(seq=1, kind="tool", target_device_id="work-b", tool_name="device_info", state="tool_failed",
                     completed_age_ms=300, duration_ms=61, output="tool-token-fixture-must-not-render")
        local = dict(seq=1, kind="tool", target_device_id=None, tool_name="device_list", state="unconfirmed")

        def session(id_, source, latest, history, scopes):
            return dict(id=id_, source=source, state="active", task_label="same supplied actor fixture",
                        commands=[latest], history=history, device_ids=scopes)

        across = session("connection-id-1", "mcp-session", b, [b, a], ["work-a", "work-b"])
        separate = session("connection-id-2", "mcp-session", other, [other], ["work-b"])
        unlinked = session("request-id", "unlinked-mcp-call", local, [local], [])
        alias = session("assigned-workspace", "workspace-context", a, [a], ["work-a"])
        payload = {"enabled": True, "availability": "ready", "sessions": [across, separate, unlinked, alias]}
        calls = []

        def global_fetch(route):
            calls.append("all")
            route.fulfill(json=payload)

        def only_a(route):
            calls.append("a")
            # Simulates a malformed global response accidentally fed into the device endpoint.
            # The renderer may still use only actual operations for this exact selected device.
            route.fulfill(json={"enabled": True, "availability": "ready", "sessions": [across, separate, unlinked]})

        context.route(origin + "/api/owner/active-exec", global_fetch)
        context.route(origin + "/api/owner/active-exec/work-a", only_a)
        page = context.new_page()
        page.goto(origin + "/mcp-connections")
        page.get_by_role("button",name="全部活跃连接").click()
        main = page.locator("#owner-exec-all")
        rows = main.locator(".owner-exec-row")
        pw.expect(rows).to_have_count(4)
        assert rows.locator(".owner-exec-command").all_text_contents() == [
            "编辑", "设备信息", "设备列表", "git status --short"]
        assert rows.locator(".owner-exec-destination-text").all_text_contents() == [
            "Fixture B", "Fixture B", "网关", "Fixture A"]
        assert "same supplied actor fixture" not in main.inner_text()
        pw.expect(rows.nth(0).get_by_role("button",name="MCP 连接 01")).to_be_visible()
        pw.expect(rows.nth(1).get_by_role("button",name="MCP 连接 02")).to_be_visible()
        pw.expect(rows.nth(2).get_by_role("button",name="单次调用 03")).to_be_visible()
        pw.expect(rows.nth(3).get_by_role("button",name="工作区连接 04")).to_be_visible()
        pw.expect(rows.nth(0).locator(".owner-exec-result")).to_have_text("✓")
        pw.expect(rows.nth(1).locator(".owner-exec-result")).to_have_text("×")
        pw.expect(rows.nth(2).locator(".owner-exec-result")).to_have_text("")

        rows.first.locator(".owner-exec-command").click()
        history = rows.first.locator(".owner-exec-history")
        history.locator("details.chat-tool > summary").evaluate_all("(rows) => rows.forEach(row => row.click())")
        assert history.locator("pre").all_text_contents() == ["git status --short"]
        pw.expect(history.get_by_text("成功", exact=True)).to_be_visible()
        pw.expect(history.get_by_text("退出码 0", exact=True)).to_be_visible()
        assert "退出码 77" not in history.inner_text()
        assert "fixture-must-not-render" not in main.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.locator('[data-owner-exec="work-a"]').click()
        pw.expect(main).to_have_count(0)
        pane = page.locator(".owner-exec-device-panel")
        pw.expect(pane.locator(".owner-exec-command")).to_have_text("git status --short")
        pw.expect(pane.locator(".owner-exec-row")).to_have_count(1)
        pane.locator(".owner-exec-command").click()
        pane.locator(".owner-exec-history summary").first.click()
        assert pane.locator(".owner-exec-history pre").all_text_contents() == ["git status --short"]
        assert set(calls) == {"all", "a"}


@pytest.mark.parametrize("width", [1360, 390])
def test_workspace_activity_uses_chat_tool_cards_with_chinese_intents(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width":width, "height":820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/styled-activity", lambda r: r.fulfill(content_type="text/html",
            body='<meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
            '<link rel=stylesheet href=/ui/ui.css><link rel=stylesheet href=/console/owner-exec.css>'
            '<main><h1>活跃连接</h1><p>设备执行与工具调用</p>'
            '<div id=owner-exec data-scope=gateway data-route=/fixture-execution></div></main>'
            '<script type=module src=/console/owner-exec.js></script>'))
        def event(seq, tool, kind, state, **other):
            return dict(id=str(seq), seq=seq, tool_name=tool, kind=kind, state=state,
                        target_device_id="工作电脑", duration_ms=83, **other)
        choose=event(4,"use_device","tool","tool_succeeded",intent="选择测试设备",completed_age_ms=0)
        execute=event(3,"exec_command","exec","device_exit",summary="git status --short",exit_code=0)
        error=event(2,"exec_command","exec","device_exit",summary="python -B -m pytest",exit_code=3)
        running=event(1,"file_read","file","gateway_sent",output="fixture-private-raw")
        reply={"sessions":[{"source":"mcp-session","state":"active","id":"fixture",
                            "commands":[choose],"history":[choose,execute,error,running]}]}
        context.route(origin + "/fixture-execution", lambda r: r.fulfill(json=reply))
        page=context.new_page()
        page.goto(origin + "/styled-activity")
        row=page.locator(".owner-exec-row")
        pw.expect(row.locator(".owner-exec-command")).to_have_text("选择设备 工作电脑")
        pw.expect(row.locator(".owner-exec-result")).to_have_text("✓")
        row.locator(".owner-exec-toggle").click()
        history=row.locator(".owner-exec-history")
        pw.expect(history.locator("details.chat-tool")).to_have_count(4)
        pw.expect(history.locator(".chat-tool-ok")).to_have_count(2)
        pw.expect(history.locator(".chat-tool-bad")).to_have_count(1)
        pw.expect(history.locator(".chat-tool-spin")).to_have_count(1)
        pw.expect(history.get_by_text("选择设备",exact=True)).to_be_visible()
        pw.expect(history.get_by_text("工作电脑",exact=True)).to_be_visible()
        history.locator("summary").first.click()
        pw.expect(history.get_by_text("选择测试设备",exact=True)).to_be_visible()  # what the caller said it is for
        pw.expect(row.locator(".owner-exec-destination")).to_be_hidden()
        pw.expect(row.get_by_role("button", name="复制")).to_have_count(0)
        assert "fixture-private-raw" not in history.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if destination:=os.environ.get("ANX_CHAT_ACTIVITY_SCREENSHOTS"):
            target=Path(destination)
            target.mkdir(parents=True,exist_ok=True)
            page.screenshot(path=target/f"activity-chat-card-{width}.png")
        reply["sessions"][0]["commands"]=[event(5,"file_read","file","device_running")]
        pw.expect(row.locator(".owner-exec-command")).to_have_text("读取")
        pw.expect(row.locator(".owner-exec-result")).to_have_text("")


@pytest.mark.parametrize("width", [1360,390])
def test_progress_is_pinned_in_collapsed_row_and_in_ordered_history(fixture_browser, width):
    browser, origin = fixture_browser
    with browser.new_context(viewport={"width":width,"height":820}) as context:
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        context.route(origin + "/progress-view", lambda r: r.fulfill(content_type="text/html", body=
            '<meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
            '<link rel=stylesheet href=/ui/ui.css><link rel=stylesheet href=/console/owner-exec.css>'
            '<main><h1>活跃连接</h1><div id=owner-exec data-device=fixture data-route=/reports></div></main>'
            '<script type=module src=/console/owner-exec.js></script>'))
        def progress(seq,text,device="fixture"):
            return dict(id="report-"+str(seq),seq=seq,kind="report",state="reported",tool_name="report_progress",
                        target_device_id=device,intent=text,summary=text,exit_code=0,output="hidden")
        def command(seq,state="device_running"):
            return dict(id="exec-"+str(seq),seq=seq,kind="exec",state=state,tool_name="exec_command",
                        target_device_id="fixture",summary="git status",exit_code=3,completed_age_ms=200)
        first=progress(1,"正在检查测试配置")
        second=progress(3,"已读取必要配置，接下来运行定向测试")
        foreign=progress(99,"外部设备不应显示",device="another")
        session=dict(id="progress", source="mcp-session",state="active",device_ids=["fixture"],
                     commands=[first],history=[first],report=first)
        result={"sessions":[session]}
        context.route(origin + "/reports", lambda r: r.fulfill(json=result))
        page=context.new_page()
        page.goto(origin+"/progress-view")
        row=page.locator(".owner-exec-row")
        preview=row.locator(".owner-exec-report")
        history=row.locator(".owner-exec-history")
        mark=row.locator(".owner-exec-result")
        pw.expect(preview).to_have_text("汇报正在检查测试配置")
        pw.expect(mark).to_be_hidden()
        pw.expect(history).to_be_hidden()
        preview.click()
        pw.expect(history.locator('[data-status="reported"]')).to_have_count(1)
        pw.expect(history.locator(".chat-tool-ok, .chat-tool-bad")).to_have_count(0)

        session.update(commands=[command(4,"device_exit")],history=[first,command(2),foreign,second,command(4,"device_exit")],
                       report=second)
        pw.expect(preview).to_have_text("汇报已读取必要配置，接下来运行定向测试")
        pw.expect(mark).to_have_text("×")
        assert history.locator("details").evaluate_all("(rows)=>rows.map(r=>r.dataset.status)")==[
            "error","reported","running","reported"]
        pw.expect(history.get_by_text("外部设备不应显示")).to_have_count(0)
        pw.expect(history.get_by_role("button",name="复制")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # Once bounded history has rolled over, the separate current report is still
        # visible on both sides, without reviving old or other-device records.
        long="新汇报"+"测试内容"*150+"不要渲染尾部"
        session.update(commands=[command(48)], report=progress(5,long), history=[command(i) for i in range(6,49)])
        pw.expect(preview.locator(".owner-exec-report-text")).to_have_text(long[:319]+"…")
        pw.expect(mark).to_have_text("")
        assert history.locator("details").count()==40
        pw.expect(history.locator(".owner-exec-report-full")).to_have_text(long[:319]+"…")
        assert "不要渲染尾部" not in row.inner_text()
        result["sessions"]=[]
        pw.expect(row).to_have_count(0)
