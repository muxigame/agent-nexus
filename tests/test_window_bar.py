"""The desktop window bar (docs/ui-spec.md §1.8, docs/design.md §9.9).

* who may act on the window: the Tauri capability files and the Ubuntu launcher's message checks;
* the Ubuntu launcher's bridge script and messages (no GTK needed);
* the bar in a real browser (Playwright): absent without the shell's bridge; with a simulated bridge it drags,
  maximises, takes its accelerators and opens its menus from the keyboard. Playwright is not a dev dependency,
  so a plain ``uv run pytest`` SKIPS that test; run it as the other browser tests are run:
  ``xvfb-run -a uv run --with playwright pytest tests/test_window_bar.py`` (after ``playwright install chromium``,
  or with ``ANX_PW_CHROMIUM`` naming a Chromium executable).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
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
    assert 'AppManifest::new().commands(&["window_shell"])' in build
    shell = (TAURI / "src" / "window_shell.rs").read_text(encoding="utf-8")
    assert '.remote(pattern.clone()).local(false).window(LABEL).permission(PERMISSION)' in shell
    assert 'format!("http://{host}:{port}/*")' in shell


def test_the_ubuntu_window_is_named_agent_nexus_and_hides_only_its_header_bar(launcher):
    source = LAUNCHER.read_text(encoding="utf-8")
    assert 'title="Agent Nexus"' in source and "MCP 管理器" not in source
    assert "self.window.set_titlebar(self.titlebar)" in source
    assert "keeping the native header bar" in source  # anything failing keeps GNOME's own bar


def test_ubuntu_bridge_messages_are_checked(launcher):
    token = launcher.BRIDGE_TOKEN
    msg = lambda body: json.dumps({"token": token, **body})  # noqa: E731
    assert len(token) >= 32
    assert launcher.window_message(msg({"action": "minimize"})) == ("minimize", None)
    assert launcher.window_message(msg({"action": "zoom", "value": 9})) == ("zoom", 2.0)
    assert launcher.window_message(msg({"action": "zoom", "value": 0.1})) == ("zoom", 0.5)
    for bad in (msg({"action": "zoom"}), msg({"action": "zoom", "value": True}), msg({"action": "eval", "value": 1}),
                msg({"action": "open", "value": "file:///etc"}), "[]", "nonsense", None, '"minimize"'):
        assert launcher.window_message(bad) is None, bad
    # the message handler is visible to every frame and page: without this launch's token nothing happens
    for bad in ('{"action": "quit"}', json.dumps({"token": "", "action": "quit"}), json.dumps({"token": token[:-1] + "x", "action": "quit"}),
                json.dumps({"token": 1, "action": "quit"})):
        assert launcher.window_message(bad) is None, bad
    assert launcher.window_message(json.dumps({"token": "t", "action": "quit"}), token="t") == ("quit", None)
    console = "http://127.0.0.1:8399"
    for ok in ("http://127.0.0.1:8399/#/settings", "http://localhost:8399/", launcher.STARTUP_BASE):
        assert launcher.bridge_allowed(ok, console), ok
    for bad in ("http://127.0.0.1:9999/", "https://127.0.0.1:8399/", "http://evil.example:8399/", "http://user@127.0.0.1:8399/",
                "file:///home/me/page.html", "about:blank", "", None):
        assert not launcher.bridge_allowed(bad, console), bad
    script = launcher.bridge_script("user")
    assert '"shell": "gtk"' in script and '"install": "user"' in script and "window.webkit.messageHandlers.anx" in script
    assert "window.top !== window" in script and 'l.hostname === "127.0.0.1"' in script
    # the token is written after the page check, kept in the closure (not on __ANX_DESKTOP__) and sent each time
    assert script.index(json.dumps(token)) > script.index("if (!startup && !loopback) return;")
    assert "token: token, action:" in script and "info.token" not in script
    assert launcher.FALLBACK_BAR in script and "anx-fallback-bar" in script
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
    # the drag starts from the press that asked for it (Wayland needs it), the console replaces the startup page,
    # navigation is limited, and a console that fails to load because the core is gone shows the startup page
    assert 'self.view.connect("button-press-event", self.remember_press)' in source
    assert "begin_move_drag_for_device(device, 1, int(x), int(y), stamp)" in source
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
        check(not errors, f"page errors {errors}")
        await browser.close()
    return problems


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
