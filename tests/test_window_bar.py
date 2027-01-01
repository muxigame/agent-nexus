"""The desktop window bar (docs/ui-spec.md §1.8, docs/design.md §9.9).

* who may act on the window: the Tauri capability files and the Ubuntu launcher's message checks;
* the Ubuntu launcher's header bar (its menu table, accelerators, keys) and its one page message (no GTK needed);
* the bar in a real browser (Playwright): absent without the shell's bridge; with a simulated Windows bridge it
  drags, maximises, takes its accelerators and opens its menus from the keyboard; with a macOS bridge it is only a
  drag strip that takes no keys; with the GTK bridge the page draws nothing. Playwright is not a dev dependency,
  so a plain ``uv run pytest`` SKIPS that test; run it as the other browser tests are run:
  ``xvfb-run -a uv run --with playwright pytest tests/test_window_bar.py`` (after ``playwright install chromium``,
  or with ``ANX_PW_CHROMIUM`` naming a Chromium executable).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import socket
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_nexus.supervisor import Supervisor
from agent_nexus.web import build_app

REPO = Path(__file__).resolve().parents[1]
TAURI = REPO / "desktop" / "src-tauri"
LAUNCHER = REPO / "packaging" / "ubuntu" / "ubuntu_launcher.py"


@pytest.fixture()
def launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("ANX_ROOT", str(tmp_path / "root"))
    spec = importlib.util.spec_from_file_location("ubuntu_launcher_winbar", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_the_startup_page_has_a_static_capability_and_it_grants_only_the_window_command():
    files = sorted(p.name for p in (TAURI / "capabilities").iterdir())
    assert files == ["startup.json"]
    capability = json.loads((TAURI / "capabilities" / "startup.json").read_text(encoding="utf-8"))
    assert capability["windows"] == ["main"] and capability["permissions"] == ["allow-window-shell"]
    assert capability.get("local", True) is True and "remote" not in capability
    # the app's commands need a capability at all (an ACL manifest), and the console's is added for its origin only
    build = (TAURI / "build.rs").read_text(encoding="utf-8")
    assert 'AppManifest::new().commands(&["window_shell", "tab_window", "remote_picture"])' in build
    shell = (TAURI / "src" / "window_shell.rs").read_text(encoding="utf-8")
    assert ".remote(pattern.clone()).local(false).window(LABEL).permission(PERMISSION)" in shell
    # the windows of remote tabs have a command of their own, for their labels and the console's exact origin
    tabs = (TAURI / "src" / "tab_windows.rs").read_text(encoding="utf-8")
    assert re.search(r'\.remote\(pattern\.clone\(\)\)\.local\(false\)\s+\.window\(format!\("\{PREFIX\}\*"\)\)\.permission\(PERMISSION\)', tabs)
    window = (TAURI / "src" / "console_window.rs").read_text(encoding="utf-8")
    # the console asks for the remote desktop's macOS permissions over HTTP (POST /api/desktop/permissions), not IPC
    assert 'macos' not in build and 'crate::macos::PERMISSION' not in shell
    assert 'format!("http://{host}:{port}/*")' in window


def test_the_ubuntu_window_has_a_gtk_header_bar(launcher):
    source = LAUNCHER.read_text(encoding="utf-8")
    assert 'title="Agent Nexus"' in source and "MCP 管理器" not in source
    assert 'Gtk.HeaderBar(title="Agent Nexus", show_close_button=True)' in source
    assert "self.window.set_titlebar(self.header)" in source
    for icon in ("sidebar-show-symbolic", "go-previous-symbolic", "go-next-symbolic", "open-menu-symbolic"):
        assert '"%s"' % icon in source, icon
    # the page draws no bar: the web bar's machinery is gone
    for gone in ("anx-fallback-bar", "begin_move_drag", "start_dragging", "set_decorated", "sync_window_bar"):
        assert gone not in source, gone
    # the primary menu: GNOME's sections, every command once, the page's commands through its own API
    ids = [name for section in launcher.GTK_MENU for (name, _label, _accel) in section] + [k[0] for k in launcher.GTK_KEYS]
    assert len(ids) == len(set(ids))
    assert [name for (name, _l, _a) in launcher.GTK_MENU[-1]] == ["quit"]
    assert set(launcher.PAGE_COMMANDS) <= set(ids)
    assert launcher.page_script("new-chat") == 'window.__ANX_RUN__ && window.__ANX_RUN__("new-chat");'
    assert launcher.accelerators("zoom-in") == ["<Primary>equal", "<Primary>plus", "<Primary>KP_Add"]
    assert launcher.accelerators("new-terminal") == []
    assert launcher.next_zoom(1, 1) == 1.1 and launcher.next_zoom(0.5, -1) == 0.5 and launcher.next_zoom(1.75, 0) == 1
    ui = launcher.shortcuts_ui()
    assert 'class="GtkShortcutsWindow" id="shortcuts"' in ui and "&lt;Primary&gt;question" in ui and "显示/隐藏侧边栏" in ui


def test_ubuntu_keys_go_to_the_page_first():
    """GTK runs accelerators before the focused widget; the launcher reverses that for the WebView, so text fields and
    the terminal keep their keys (WebKit hands back what the page did not use)."""
    source = LAUNCHER.read_text(encoding="utf-8")
    assert 'self.window.connect("key-press-event", self.key_press)' in source
    body = source[source.index("        def key_press(self, window, event):"):source.index("        def page_bridge(self):")]
    assert "window.get_focus() is not view" in body and "Gdk.KEY_F11" in body
    assert body.index("window.propagate_key_event(event)") < body.index("window.activate_key(event)")
    assert body.rstrip().endswith("return True  # never the default handler: it would hand the same key to the page again")


def _gtk_python():
    """A Python with gi, GTK 3 and WebKitGTK 4.1 (the system's: the project's virtualenv has no gi), or None."""
    import shutil
    import subprocess
    probe = "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('WebKit2', '4.1'); from gi.repository import Gtk, WebKit2"
    for candidate in (os.environ.get("ANX_GTK_PYTHON"), "/usr/bin/python3", "/usr/bin/python3.12", "/usr/bin/python3.11"):
        if candidate and shutil.which(candidate) and subprocess.run([candidate, "-c", probe], capture_output=True, timeout=60).returncode == 0:
            return candidate
    return None


def test_ubuntu_keys_in_the_real_window(tmp_path):
    """The real GTK window under a display (xvfb-run): synthetic key events through the launcher's key_press.
    Ctrl+B in a text field reaches the accelerator, a terminal keeps it; Alt+← / Alt+→ go back / forward from the page
    (WebKitGTK never hands Alt+arrow back to GTK) but not in a text field (tests/gtk_keys_harness.py)."""
    import subprocess
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("no display (run under xvfb-run)")
    python = _gtk_python()
    if python is None:
        pytest.skip("no Python with GTK 3 and WebKitGTK 4.1")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"manager": {"host": "127.0.0.1", "port": port}, "builtins": False,
                                                           "scan": [], "cloud": {"enabled": False}}), encoding="utf-8")

    async def run():
        import uvicorn
        server = uvicorn.Server(uvicorn.Config(build_app(Supervisor(tmp_path)), log_level="error", lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.05)
        try:
            process = await asyncio.create_subprocess_exec(
                python, str(REPO / "tests" / "gtk_keys_harness.py"), f"http://127.0.0.1:{port}", str(tmp_path / "gtk"),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await asyncio.wait_for(process.communicate(), timeout=120)
            return output.decode("utf-8", "replace")
        finally:
            server.should_exit = True
            await task

    output = asyncio.run(run())
    lines = [line for line in output.splitlines() if line.startswith("RESULT ")]
    assert lines, output[-3000:]
    result = json.loads(lines[-1][len("RESULT "):])
    assert result["sidebar_after_ctrl_b_in_text_field"] != result["sidebar_before"], result
    assert result["after_ctrl_b_in_terminal"] == result["sidebar_after_ctrl_b_in_text_field"] + " b", result
    assert result["hash_after_alt_left_in_text_field"] == "#/plugins", result
    assert result["focus_for_alt_left"] == "BODY", result
    assert result["hash_after_alt_left_in_body"] == "#/settings", result
    assert result["hash_after_alt_right_in_body"] == "#/plugins", result
    # the page went back itself: the accelerators did not run as well (no double handling)
    assert result["commands"] == ["toggle-sidebar"], result


def test_ubuntu_bridge_messages_are_checked(launcher):
    token = launcher.BRIDGE_TOKEN
    msg = lambda body: json.dumps({"token": token, **body})  # noqa: E731
    assert len(token) >= 32
    assert launcher.WINDOW_ACTIONS == ("menu_state",)
    assert launcher.window_message(msg({"action": "menu_state", "value": 23})) == ("dark", "adwaita", True, False)
    assert launcher.window_message(msg({"action": "menu_state", "value": 0})) == ("system", "auto", False, False)
    for bad in (msg({"action": "menu_state"}), msg({"action": "menu_state", "value": 48}), msg({"action": "menu_state", "value": True}),
                msg({"action": "menu_state", "value": 1.5}), msg({"action": "zoom", "value": 1}), msg({"action": "quit"}),
                msg({"action": "open", "value": "file:///etc"}), "[]", "nonsense", None, '"menu_state"'):
        assert launcher.window_message(bad) is None, bad
    # the message handler is visible to every frame and page: without this launch's token nothing happens
    for bad in ('{"action": "menu_state", "value": 1}', json.dumps({"token": "", "action": "menu_state", "value": 1}),
                json.dumps({"token": token[:-1] + ("y" if token.endswith("x") else "x"), "action": "menu_state", "value": 1}), json.dumps({"token": 1, "action": "menu_state", "value": 1})):
        assert launcher.window_message(bad) is None, bad
    assert launcher.window_message(json.dumps({"token": "t", "action": "menu_state", "value": 2}), token="t") == ("dark", "auto", False, False)
    console = "http://127.0.0.1:8399"
    for ok in ("http://127.0.0.1:8399/#/settings", "http://localhost:8399/", launcher.STARTUP_BASE):
        assert launcher.bridge_allowed(ok, console), ok
    for bad in ("http://127.0.0.1:9999/", "https://127.0.0.1:8399/", "http://evil.example:8399/", "http://user@127.0.0.1:8399/",
                "file:///home/me/page.html", "about:blank", "", None):
        assert not launcher.bridge_allowed(bad, console), bad
    script = launcher.bridge_script("user")
    assert '"shell": "gtk"' in script and '"platform": "linux-gtk"' in script and '"controls": false' in script
    assert '"install": "user"' in script and "window.webkit.messageHandlers.anx" in script
    assert "window.top !== window" in script and 'l.hostname === "127.0.0.1"' in script
    # the token is written after the page check, kept in the closure (not on __ANX_DESKTOP__) and sent each time
    assert script.index(json.dumps(token)) > script.index("if (!startup && !loopback) return;")
    assert "token: token, action:" in script and "info.token" not in script
    # the window follows only the startup page and its console; links elsewhere open in the browser
    for ok in ("http://127.0.0.1:8399/#/x", launcher.STARTUP_BASE, "about:blank"):
        assert launcher.may_show(ok, console), ok
    for bad in ("https://github.com/muxigame/agent-nexus", "http://127.0.0.1:9000/", "file:///etc/passwd"):
        assert not launcher.may_show(bad, console), bad


def test_ubuntu_core_probe(launcher):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    assert launcher.core_listens("http://127.0.0.1:%d" % port)
    server.close()
    assert not launcher.core_listens("http://127.0.0.1:%d" % port)


def test_ubuntu_window_never_strands_the_window(launcher):
    source = LAUNCHER.read_text(encoding="utf-8")
    # the console replaces the startup page, navigation is limited, and a console that fails to load because the
    # core is gone shows the startup page
    assert 'self.view.connect("decide-policy", self.decide_policy)' in source
    assert 'self.view.connect("load-failed", self.console_load_failed)' in source
    assert 'view.run_javascript("location.replace(%s);" % json.dumps(console), None, replaced, None)' in source
    assert "self.show_console(base_url())" in source


def test_the_bar_module_is_served_by_the_local_console(tmp_path):
    with TestClient(build_app(Supervisor(tmp_path)), base_url="http://127.0.0.1:8399") as client:
        response = client.get("/ui/winbar.js")
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/javascript")
        assert "export function mountWindowBar" in response.text


# ---------------------------------------------------------------- in a browser

BRIDGE = """
window.__ANX_CALLS__ = [];
window.__ANX_DESKTOP__ = Object.freeze({shell: "tauri", platform: "windows", controls: true, version: "0.0.0", install: "user",
  call: function (action, value) { window.__ANX_CALLS__.push(value === undefined || value === null ? action : action + ":" + value);
    return Promise.resolve(null); }});
"""


async def _browser_checks(base: str, executable: str | None) -> list[str]:
    from playwright.async_api import async_playwright
    problems: list[str] = []

    def check(ok, what):
        if not ok:
            problems.append(what)

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(executable_path=executable) if executable else await pw.chromium.launch()
        except Exception as exc:  # no browser download
            pytest.skip(f"no Chromium for Playwright: {str(exc).splitlines()[0]}")
        # a normal browser: no bar, the brand stays
        page = await browser.new_page(viewport={"width": 1100, "height": 720})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base + "/#/settings")
        await page.wait_for_selector(".sidebar-brand")
        check(await page.locator(".winbar").count() == 0, "a browser got the bar")
        check(await page.locator(".sidebar-brand").is_visible(), "a browser lost the brand")
        await page.close()
        # the desktop app
        context = await browser.new_context(viewport={"width": 1100, "height": 720})
        await context.add_init_script(BRIDGE)
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base + "/#/settings")
        await page.wait_for_selector(".winbar")
        calls = lambda: page.evaluate("window.__ANX_CALLS__.slice()")  # noqa: E731
        box = await page.locator(".winbar").bounding_box()
        check(box and box["height"] == 40 and box["y"] == 0, f"bar box {box}")
        check(not await page.locator(".sidebar-brand").is_visible(), "the brand is still in the sidebar")
        check((await page.locator(".sidebar").bounding_box())["y"] == 40, "the sidebar starts under the bar")
        check("state" in await calls(), "the bar did not ask for the window state")
        drag = await page.locator(".winbar-drag").bounding_box()
        await page.mouse.move(drag["x"] + drag["width"] / 2, 20)
        await page.mouse.down(); await page.mouse.up()
        check((await calls())[-1] == "start_dragging", "mousedown on the empty bar does not drag")
        await page.mouse.dblclick(drag["x"] + drag["width"] / 2, 20)
        check("toggle_maximize" in await calls(), "double-click does not maximise")
        await page.evaluate("window.dispatchEvent(new CustomEvent('anx:window', {detail: {maximized: true, focused: true}}))")
        check(await page.locator(".winbar-cap.max").get_attribute("aria-label") == "向下还原", "the maximise button does not turn into restore")
        await page.click(".winbar-cap.min"); await page.click(".winbar-cap.close")
        check((await calls())[-2:] == ["minimize", "close"], "the caption buttons")
        # accelerators
        await page.keyboard.press("Control+b")
        check(await page.evaluate("document.documentElement.dataset.sidebar") == "hidden", "Ctrl+B does not hide the sidebar")
        check((await page.locator(".app").bounding_box())["x"] == 0 and not await page.locator(".sidebar").is_visible(), "hidden sidebar")
        await page.keyboard.press("Control+b")
        check(await page.evaluate("document.documentElement.dataset.sidebar") is None, "Ctrl+B does not show it again")
        await page.keyboard.press("Control+Equal")
        check((await calls())[-1] == "zoom:1.1", "Ctrl+= does not zoom in")
        check(await page.evaluate("localStorage.getItem('anx-zoom')") == "1.1", "the zoom is not remembered")
        await page.keyboard.press("Control+0")
        check((await calls())[-1] == "zoom:1", "Ctrl+0 does not reset the zoom")
        await page.keyboard.press("F11")
        check((await calls())[-1] == "toggle_fullscreen", "F11")
        await page.keyboard.press("Control+n")
        check("#/chat" in page.url, "Ctrl+N does not open a new chat")
        # menus from the keyboard: Alt focuses the bar, arrows move, Down opens, Escape closes
        await page.keyboard.press("Alt")
        check(await page.evaluate("document.activeElement.textContent") == "文件", "Alt does not focus 文件")
        await page.keyboard.press("ArrowRight")
        check(await page.evaluate("document.activeElement.textContent") == "编辑", "ArrowRight does not move to 编辑")
        await page.keyboard.press("ArrowDown")
        check(await page.locator(".winbar-popup").count() == 1, "ArrowDown does not open the menu")
        check(await page.evaluate("document.activeElement.dataset.command") == "undo", "the first item is not focused")
        await page.keyboard.press("ArrowUp")
        check(await page.evaluate("document.activeElement.dataset.command") == "find", "ArrowUp does not wrap to 查找")
        await page.keyboard.press("Escape")
        check(await page.locator(".winbar-popup").count() == 0, "Escape does not close the menu")
        await page.keyboard.press("Escape")
        await page.keyboard.press("F10")
        check(await page.evaluate("document.activeElement.textContent") == "文件", "F10 does not focus the menu bar")
        await page.keyboard.press("Escape")
        # the terminal keeps F10 and a lone Alt; a text field keeps Alt+← (word moves)
        await page.evaluate("""() => { const t = document.createElement('textarea'); t.id = 'term';
            const box = document.createElement('div'); box.className = 'xterm'; box.append(t);
            document.querySelector('#page').prepend(box); t.focus(); }""")
        for k in ("F10", "Alt"):
            await page.keyboard.press(k)
            check(await page.evaluate("document.activeElement.id") == "term", f"{k} pulled the focus out of the terminal")
        await page.evaluate("document.querySelector('.xterm').remove()")
        before = page.url
        await page.evaluate("""() => { const i = document.createElement('input'); i.id = 'word'; i.value = 'one two';
            document.querySelector('#page').prepend(i); i.focus(); }""")
        await page.keyboard.press("Alt+ArrowLeft")
        await page.wait_for_timeout(200)
        check(page.url == before and await page.evaluate("document.activeElement.id") == "word", "Alt+← in a text field went back")
        await page.evaluate("document.querySelector('#word').remove()")
        # the mouse: click opens, hover switches, a submenu, outside click closes
        await page.click(".winbar-menu[data-menu=view]")
        await page.hover(".winbar-menu[data-menu=help]")
        check(await page.locator(".winbar-popup [data-command=about]").count() == 1, "hover does not switch menus")
        await page.hover(".winbar-menu[data-menu=view]")  # back to 视图 (clicking an open menu closes it, as natively)
        await page.hover(".winbar-item[data-command=theme]")
        await page.click(".winbar-sub [data-command='theme:dark']")
        check(await page.evaluate("document.documentElement.dataset.theme") == "dark", "外观 → 深色")
        check(await page.locator(".winbar-popup").count() == 0, "the menu stays open after a command")
        await page.click(".winbar-menu[data-menu=file]")
        await page.mouse.click(700, 400)
        check(await page.locator(".winbar-popup").count() == 0, "an outside click does not close the menu")
        # 编辑 → 全选 acts on the field that had the focus
        await page.evaluate("""() => { const i = document.createElement('input'); i.id = 'probe'; i.value = 'hello';
            document.querySelector('#page').prepend(i); i.focus(); i.setSelectionRange(0, 0); }""")
        await page.click(".winbar-menu[data-menu=edit]")
        await page.click(".winbar-item[data-command=select-all]")
        check(await page.evaluate("[document.activeElement.id, document.activeElement.selectionEnd]") == ["probe", 5], "全选")
        # 查找: a page's own search box when it has one (对话, after Ctrl+N above), else the find bar
        await page.keyboard.press("Control+f")
        check(await page.evaluate("document.activeElement.type") == "search" and await page.locator(".winbar-find").count() == 0,
              "Ctrl+F does not use the page's search box")
        await page.goto(base + "/#/settings")
        await page.wait_for_selector(".winbar")
        await page.keyboard.press("Control+f")
        check(await page.locator(".winbar-find").is_visible(), "Ctrl+F does not open the find bar")
        await page.keyboard.press("Escape")
        check(await page.locator(".winbar-find").count() == 0, "Escape does not close the find bar")
        width = await page.evaluate("document.documentElement.scrollWidth")
        check(width <= 1100, f"horizontal overflow {width}")
        await context.close()
        # macOS: the menus are the system's; the page keeps a drag strip with 侧边栏 / 后退 / 前进 and takes no keys
        context = await browser.new_context(viewport={"width": 1100, "height": 720})
        await context.add_init_script(BRIDGE.replace('platform: "windows", controls: true', 'platform: "macos", controls: false'))
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base + "/#/settings")
        await page.wait_for_selector(".winbar")
        check(await page.locator(".winbar-menu, .winbar-cap").count() == 0, "macOS got in-app menus or caption buttons")
        check(await page.locator(".winbar-nav .winbar-btn").count() == 3, "macOS lost the navigation buttons")
        check(await page.evaluate("getComputedStyle(document.querySelector('.winbar')).paddingLeft") == "78px", "no room for the traffic lights")
        check(not await page.locator(".sidebar-brand").is_visible(), "macOS shows the brand")
        drag = await page.locator(".winbar-drag").bounding_box()
        await page.mouse.move(drag["x"] + drag["width"] / 2, 20)
        await page.mouse.down(); await page.mouse.up()
        check((await calls())[-1] == "start_dragging", "the macOS strip does not drag")
        for k in ("Meta+b", "Control+Meta+s", "Meta+Equal", "F10", "Control+F2"):  # the native menu has these
            await page.keyboard.press(k)
        await page.wait_for_timeout(100)
        check(await page.evaluate("document.documentElement.dataset.sidebar") is None, "the page acted on a menu key")
        check(not any(c.startswith("zoom") for c in await calls()), "the page zoomed on a menu key")
        check(await page.evaluate("document.activeElement === document.body"), "a menu key moved the focus")
        # the native menu's way in: a command id
        await page.evaluate("window.__ANX_RUN__('toggle-sidebar')")
        check(await page.evaluate("document.documentElement.dataset.sidebar") == "hidden", "__ANX_RUN__ toggle-sidebar")
        await page.evaluate("window.__ANX_RUN__('toggle-sidebar'); window.__ANX_RUN__('nope'); window.__ANX_RUN__({})")
        await page.evaluate("window.__ANX_RUN__('theme:dark')")
        check(await page.evaluate("document.documentElement.dataset.theme") == "dark", "__ANX_RUN__ theme:dark")
        states = [c for c in await calls() if c.startswith("menu_state:")]
        check(states and states[-1] == "menu_state:2", f"menu_state after 深色: {states}")
        await page.evaluate("import('/ui/ui.js').then((m) => m.setStyle('mica'))")
        await page.wait_for_timeout(100)
        check((await calls())[-1] == "menu_state:5", "the page's own 风格 control does not reach the native menu")
        await page.evaluate("window.__ANX_RUN__('zoom-in')")
        check((await calls())[-1].startswith("zoom:1.1"), "__ANX_RUN__ zoom-in")
        await context.close()
        # the Ubuntu launcher's GTK window: a native header bar, the page draws nothing and takes no keys
        context = await browser.new_context(viewport={"width": 1100, "height": 720})
        await context.add_init_script(BRIDGE.replace('shell: "tauri", platform: "windows", controls: true', 'shell: "gtk", platform: "linux-gtk", controls: false'))
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base + "/#/settings")
        await page.wait_for_selector(".sidebar")
        await page.wait_for_timeout(200)
        check(await page.locator(".winbar").count() == 0, "a web bar under the GTK header bar")
        check((await page.locator(".sidebar").bounding_box())["y"] == 0 and not await page.locator(".sidebar-brand").is_visible(), "GTK layout")
        await page.keyboard.press("Control+b")
        check(await page.evaluate("document.documentElement.dataset.sidebar") is None, "the page took Ctrl+B from GTK")
        check(all(c.startswith("menu_state:") for c in await calls()), f"the GTK page asked for window actions: {await calls()}")
        await context.close()
        check(not errors, f"page errors {errors}")
        await browser.close()
    return problems


def test_remote_caption_without_a_live_viewer():
    """Real Chromium CSS and DOM; all requests are intercepted, no real session."""
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    origin = "https://caption-fixture.invalid"
    static = (REPO / "agent_nexus/static").resolve()
    blocked = []

    with sync_playwright() as p:
        executable = os.environ.get("ANX_PW_CHROMIUM")
        browser = p.chromium.launch(executable_path=executable, chromium_sandbox=True)
        try:
            context = browser.new_context(viewport={"width": 1000, "height": 550}, service_workers="block")

            def serve(route):
                url = route.request.url
                if route.request.method == "GET" and url.startswith(origin + "/"):
                    path = url[len(origin):].split("?")[0]
                    if path == "/":
                        return route.fulfill(content_type="text/html; charset=utf-8", body="""<!doctype html><meta charset=utf-8>
                          <link rel=stylesheet href=/ui/tokens.css><link rel=stylesheet href=/ui/ui.css>
                          <link rel=stylesheet href=/local/local.css>
                          <body><main class="tabwin"><header class="tw-bar" id="bar"><div class="tw-strip"><div class="tw-tabs">
                          <div class="tw-tab active"><span class="tw-icon"></span><span class="tw-text"><span class="tw-name">模拟工作台</span><span class="tw-detail">屏幕 1</span></span></div></div></div>
                          <div id="drag" class="tw-drag"></div><div class="tw-right"><div class="tw-view-right"><span class="desktop-chip is-warn">屏幕权限待确认</span>
                          <span class="tw-status"><span class="pill">正在直连</span></span>
                          <button class="tw-btn" id="tools" aria-label="控制中心">⚙</button></div></div>
                          </header></main></body>""")
                    if path == "/favicon.ico":
                        return route.fulfill(status=204)
                    item = (static / path.lstrip("/")).resolve()
                    if static in item.parents and item.suffix in (".css", ".js") and item.is_file():
                        return route.fulfill(path=item)
                blocked.append(url)
                return route.abort()

            context.route("**/*", serve)
            page = context.new_page()
            page.goto(origin + "/")
            page.evaluate("""async () => {
                const { mountViewerCaption } = await import("/ui/winbar.js");
                const bar = document.querySelector("#bar"), drag = document.querySelector("#drag");
                if (mountViewerCaption(bar, drag, () => {}) !== null) throw Error("browser exception enabled");
                window.actions = [];
                let maximized = false;
                window.__ANX_VIEWER_CAPTION__ = { call(action) {
                    actions.push(action);
                    if (action === "toggle_maximize") maximized = !maximized;
                    return { maximized };
                } };
                window.detach = mountViewerCaption(bar, drag, () => actions.push("own-viewer-close"));
                document.querySelector("#tools").onclick = () => actions.push("tools");
            }""")
            for width in (1000, 400):
                page.set_viewport_size({"width": width, "height": 550})
                boxes = page.evaluate("""() => Object.fromEntries(
                  ["#drag", "#tools", ".winbar-caps", ".winbar-cap.close"].map(key => {
                    const b = document.querySelector(key).getBoundingClientRect();
                    return [key, {left: b.left, right: b.right, width: b.width, height: b.height}];
                  }))""")
                assert boxes["#drag"]["width"] >= 18
                assert boxes["#tools"]["right"] + 5 <= boxes[".winbar-caps"]["left"]
                assert boxes[".winbar-cap.close"]["right"] <= width
                assert boxes[".winbar-cap.close"]["height"] >= 36
                print(f"caption {width}px: {boxes}")
            page.locator("#tools").click()
            page.get_by_role("button", name="最小化").click()
            page.get_by_role("button", name="最大化").click()
            page.get_by_role("button", name="向下还原").click()
            page.locator("#drag").dblclick()
            page.get_by_role("button", name="向下还原").wait_for()
            page.get_by_role("button", name="关闭").click()
            assert page.evaluate("window.actions") == [
                "state", "tools", "minimize", "toggle_maximize", "toggle_maximize",
                "start_dragging", "toggle_maximize", "own-viewer-close",
            ]
            page.evaluate("""() => {
              window.detach();
              window.dispatchEvent(new CustomEvent("anx:window", {detail: {maximized: false}}));
            }""")
            assert page.get_by_role("button", name="向下还原").count() == 1
        finally:
            browser.close()
    assert blocked == []


def test_the_bar_in_a_browser(tmp_path):
    pytest.importorskip("playwright")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"manager": {"host": "127.0.0.1", "port": port}, "builtins": False,
                                                           "scan": [], "cloud": {"enabled": False}}), encoding="utf-8")

    async def run():
        import uvicorn
        server = uvicorn.Server(uvicorn.Config(build_app(Supervisor(tmp_path)), log_level="error", lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.05)
        try:
            return await _browser_checks(f"http://127.0.0.1:{port}", os.environ.get("ANX_PW_CHROMIUM"))
        finally:
            server.should_exit = True
            await task

    assert asyncio.run(run()) == []
