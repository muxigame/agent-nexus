"""Headless private fixture for Gateway owner view rendering and sign-out."""
import json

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
        page.locator("button").click()
        assert page.evaluate("window.copied") == "git --version"
        page.evaluate("new BroadcastChannel('anx-owner-session').postMessage('logout')")
        pw.expect(page.locator("pre")).to_have_count(0)
