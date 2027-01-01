"""The Ubuntu launcher's remote windows (packaging/ubuntu/remote_windows.py): what they make of addresses and messages,
and on Linux the real ones -- opened, torn, merged, with the remote desktop's picture behind the page.

The real windows are in a GNOME desktop of their own that no screen shows (tests/gtk/desktop.sh); its pointer is moved
like a real one, so a tab is dragged by the system as it is for a user. Set ANX_PICTURE_LIBRARY to the built
libanx_picture.so (cargo rustc --release --lib --crate-type cdylib in desktop/picture) and ANX_FFMPEG to the folder with
FFmpeg's libraries; it needs gnome-shell 42-44, GTK 3 and WebKitGTK 4.1 with the system's Python. ANX_GTK_X11=1: the
windows are X11's (Xwayland). The devices are those of test_tab_windows_native.py.
"""
import contextlib
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from test_tab_windows_native import PLACES, App, Devices, Host, console, launch, near, until

REPO = Path(__file__).resolve().parents[1]
RED, BLUE = (200, 30, 40), (30, 60, 200)


@pytest.fixture(scope="module")
def remote_windows():
    """The module without GTK: its addresses, messages and pictures' ownership need none."""
    import importlib.util
    gi = types.ModuleType("gi")
    gi.require_version = lambda *_: None
    gi.repository = types.ModuleType("gi.repository")
    for name in ("Gdk", "GLib", "Gtk", "WebKit2"):
        setattr(gi.repository, name, types.SimpleNamespace())
    before = {name: sys.modules.get(name) for name in ("gi", "gi.repository")}
    sys.modules.update({"gi": gi, "gi.repository": gi.repository})
    try:
        spec = importlib.util.spec_from_file_location("remote_windows_under_test", REPO / "packaging/ubuntu/remote_windows.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, old in before.items():
            sys.modules.pop(name) if old is None else sys.modules.__setitem__(name, old)


def test_a_viewers_address_names_its_tab(remote_windows):
    tab = lambda text: remote_windows.viewer_tab("http://127.0.0.1:8399/#" + text)
    assert tab("/terminal/alpha?viewer=1&gateway=g&run=codex") == {"kind": "terminal", "device": "alpha", "gateway": "g", "shell": "", "run": "codex"}
    assert tab("/desktop/a%2Fb?viewer=1&screen=2")["device"] == "a/b" and tab("/desktop/b?viewer=1&screen=2")["screen"] == 2
    assert tab("/desktop/b?solo=1&screen=1")["only"] is True
    assert tab("/viewer?viewer=1") == {}
    for other in ("/terminal/alpha", "/devices?viewer=1", "/terminal/a/b?viewer=1", "/terminal/a?solo=1", "/viewer", ""):
        assert tab(other) is None, other
    # as tab-layout.js tabKey and tab_windows.rs tab_key
    assert remote_windows.tab_key({"kind": "desktop", "device": "peer.x", "gateway": "g", "screen": 1}) == '["desktop","peer.x","",null]'
    assert remote_windows.tab_key({"kind": "desktop", "device": "b", "gateway": "g", "screen": 1, "only": True}) == '["desktop","b","g",1]'


def test_a_message_is_the_page_scripts_own(remote_windows):
    said = lambda **kw: remote_windows.message_of(json.dumps(kw), "secret")
    assert said(token="secret", ask=1, action="state") == {"ask": 1, "action": "state"}
    assert said(token="other", ask=1) is None and said(ask=1) is None and said(token=5) is None
    assert remote_windows.message_of("[1]", "secret") is None and remote_windows.message_of("{", "secret") is None
    script = remote_windows.page_script('{"h264":"software"}', "secret")
    for name in ("__ANX_VIEWER_CAPTION__", "__ANX_PICTURE__", "__ANX_ANSWER__", "__ANX_NATIVE_POPUPS__"):
        assert name in script


def test_every_message_of_the_page_is_known_here():
    page = (REPO / "agent_nexus/static/local/desktop-native.js").read_text(encoding="utf-8")
    source = (REPO / "packaging/ubuntu/remote_windows.py").read_text(encoding="utf-8")
    words = {part.split('"')[0] for part in page.split('do: "')[1:]}
    assert len(words) >= 5 and all(f'"{word}"' in source for word in words)
    host = (REPO / "agent_nexus/static/ui/tab-host.js").read_text(encoding="utf-8")
    actions = {part.split('"')[0] for part in host.split('ask("')[1:]}
    assert {"tear", "lift", "open", "adopted", "sync", "ready"} == actions and all(f'"{word}"' in source for word in actions)


@pytest.fixture
def pictures(remote_windows, monkeypatch):
    """Pictures with a library that only notes what it is told."""
    told = []

    class Library:
        def __init__(self, *_):
            pass

        def __getattr__(self, name):
            def call(*arguments):
                told.append((name, *arguments))
                return 1000 + len(told)
            return call
    monkeypatch.setattr(remote_windows, "Library", Library)
    monkeypatch.setattr(remote_windows, "threading", types.SimpleNamespace(Thread=lambda target, args, daemon=False: types.SimpleNamespace(start=lambda: target(*args))))
    made = remote_windows.Pictures("/nowhere")
    made.told = told
    return made


def test_a_picture_belongs_to_one_window_and_goes_with_its_tab(pictures):
    one, two = (types.SimpleNamespace(number=n) for n in (1, 2))
    a, b = "a" * 32, "b" * 32
    box = {"x": 0, "y": 40, "width": 800, "height": 450}
    show = {"id": a, "do": "show", "whole": box, "shown": box, "dpr": 2}
    names = lambda: [name for name, *_ in pictures.told]
    pictures.message(one, {"id": a, "do": "take", "port": 8400, "sid": "s" * 32, "session": 5})
    assert pictures.told[1][0] == "take" and pictures.told[1][3:] == (5, 8400, b"/desktop/video?sid=" + b"s" * 32)
    pictures.message(one, {**show, "n": 2})
    pictures.message(one, {"id": a, "do": "hide", "n": 1})  # overtaken on its way
    assert names() == ["new", "take", "show"] and list(pictures.told[2][3]) == [0, 80, 1600, 900]
    pictures.go({"picture": a}, two, True)
    pictures.message(one, {"id": a, "do": "close"})  # the window it came from has no say any more
    pictures.message(two, {**show, "n": 1})
    assert names()[3:] == ["move", "show"] and pictures.all[a].window is two
    tab = {"picture": b, "copy": a}  # one of its monitors goes back
    pictures.go(tab, one, True)
    assert "copy" not in tab and names()[-1] == "split" and pictures.all[b].window is one
    pictures.end(one, but=b)
    pictures.end(two)
    assert set(pictures.all) == {b}
    for bad in ({"id": "x", "do": "take"}, {"id": a, "do": "take", "port": 0, "sid": "s" * 32, "session": 1}, {"id": a, "do": "fly"}):
        with pytest.raises(ValueError):
            pictures.message(one, bad)


# ---------------------------------------------------------------- the real windows

real = pytest.mark.skipif(not (sys.platform == "linux" and os.getenv("ANX_PICTURE_LIBRARY") and os.getenv("ANX_FFMPEG")),
                          reason="Linux with ANX_PICTURE_LIBRARY and ANX_FFMPEG")


@contextlib.contextmanager
def gtk_app(origin, d):
    env = {**os.environ, **({"GDK_BACKEND": "x11"} if os.getenv("ANX_GTK_X11") else {})}
    command = [str(REPO / "tests/gtk/desktop.sh"), str(d / "desktop"), str(REPO / "tests/gtk/windows.py"), origin, str(d), str(d / "control"), str(d / "status")]
    with (d / "app.log").open("w") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
        try:
            yield
        finally:
            (d / "control").write_text('{"id":999999,"action":"exit"}')
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.terminate()


class Gtk(App):
    """The same windows with a real pointer: a tab is pressed and pulled, not told to go."""

    def at(self, label, index):
        x, y = self.ask(f"(() => {{ const b = document.querySelectorAll('.tw-tab')[{index}].getBoundingClientRect(); return [b.left + 40, b.top + 15]; }})()", label)
        w = self.windows()[label]
        return w["x"] + x, w["y"] + y

    def way(self, start, end, down=True, steps=12):
        for i in range(1, steps + 1):
            self.pointer(*(a + (b - a) * i / steps for a, b in zip(start, end)), down)

    def pull(self, label, index, to):
        start = self.at(label, index)
        self.pointer(*start, False)
        self.pointer(*start, True)
        self.way(start, (start[0], start[1] + 60))
        self.way((start[0], start[1] + 60), to)


def until_shown(app, label, what):
    """Red and blue are where the page has the host's screen, and black beside it."""
    def shown():
        places = app.ask(PLACES, label)
        seen = app.colours(label, places["left"], places["right"], places["beside"])
        return near(seen[0], RED, 8) and near(seen[1], BLUE, 8) and near(seen[2], (0, 0, 0)) and seen
    app.await_js("Boolean(document.querySelector('.desktop-screen canvas'))", label)
    return until(shown, what)


@real
def test_a_desktops_picture_is_behind_its_page_and_goes_with_its_tab(tmp_path):
    devices = Devices()
    with console(tmp_path, devices, gtk_app) as app:
        app.__class__ = Gtk
        alpha = launch(app, "terminal", "alpha")
        app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", alpha)
        app.command("place", label=alpha, x=20, y=40)
        delta = launch(app, "desktop", "delta")
        app.command("place", label=delta, x=20, y=500)
        app.js("window.addEventListener('anx:picture', (e) => { window.said = e.detail; })", delta)
        until_shown(app, delta, "the picture is on the screen, behind the page")
        app.await_js("window.said?.drawn > 5 && window.said.codec === 'h264'", delta)

        # the page is in front of the picture for the pointer as well
        (x, y), w = app.ask(PLACES, delta)["right"], app.windows()[delta]
        app.pointer(w["x"] + x, w["y"] + y, False)
        app.pointer(w["x"] + x, w["y"] + y, True)
        until(lambda: (at := devices.desktops[0].get("pointer")) and at[0] == 1 and near(at[1:], (192, 72), 2), "a click on the host's screen")
        app.pointer(w["x"] + x, w["y"] + y, False)
        until(lambda: devices.desktops[0]["pointer"][0] == 0, "let go")

        # its window's only tab, into the other window
        over = app.at(alpha, 0)
        app.pull(delta, 0, (over[0] + 150, over[1]))
        app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", alpha)
        app.pointer(over[0] + 150, over[1], False)
        until(lambda: app.tabs(alpha) == ["AlphaShell", "Delta远程桌面"] and delta not in app.windows(), "merged")
        until_shown(app, alpha, "the picture came along")
        until(lambda: len(devices.pictures) == 1, "one connection to it")

        # out of it again: the new window has the picture before its page has a connection
        devices.delay = .8
        before = set(app.windows())
        app.pull(alpha, 1, (900, 560))
        app.pointer(900, 560, False)
        torn = until(lambda: next(iter(set(app.windows()) - before), None), "a window where it was let go")
        seen = []
        while not devices.desktops and len(seen) < 60:
            app.command("look", label=torn, points=[[.3, .6], [.7, .6]])
            seen.append(app.status()["look"])
        until(lambda: app.tabs(alpha) == ["AlphaShell"] and app.tabs(torn) == ["Delta远程桌面"], "the tab left its window")
        until_shown(app, torn, "the picture in the new window")
        assert [look for look in seen if near(look[0], RED, 8) and near(look[1], BLUE, 8)], seen
        until(lambda: len(devices.pictures) == 1, "still one connection")
        app.command("close", label=torn)
        until(lambda: not devices.pictures and not devices.desktops, "closed with its window")

        # one of two monitors: both windows have a picture
        devices.delay = 0
        zeta = launch(app, "desktop", "zeta")
        app.command("place", label=zeta, x=700, y=40)
        until(lambda: app.tabs(zeta) == ["Zeta屏幕 1", "Zeta屏幕 2"], "a desktop with two monitors")
        until_shown(app, zeta, "its picture")
        before = set(app.windows())
        app.pull(zeta, 1, (900, 560))
        app.pointer(900, 560, False)
        second = until(lambda: next(iter(set(app.windows()) - before), None), "the second monitor's window")
        app.command("place", label=second, x=700, y=560)
        until(lambda: len(devices.pictures) == 2, "one monitor each")
        until_shown(app, zeta, "the first one's picture")
        until_shown(app, second, "the second one's picture")
        for label in (second, zeta, alpha):
            app.command("close", label=label)
        until(lambda: app.status().get("windows") == 1 and not devices.pictures and not devices.desktops, "only the console is left")
        assert not devices.errors, devices.errors


@real
def test_what_a_real_host_sends_is_on_the_screen(tmp_path, monkeypatch):
    """From the host's encoder to the window's colours (test_tab_windows_native.Host)."""
    devices = Host(monkeypatch)
    with console(tmp_path, devices, gtk_app) as app:
        app.__class__ = Gtk
        delta = launch(app, "desktop", "delta")
        app.js("window.addEventListener('anx:picture', (e) => { window.said = e.detail; })", delta)
        until_shown(app, delta, "the host's picture")
        said = app.await_js("window.said?.drawn > 5 && window.said", delta)
        assert (said["width"], said["height"]) == (640, 360) and not said["error"] and not said["unfit"]
        app.command("close", label=delta)
        until(lambda: not devices.cores, "the session ends with its window")
        assert not devices.errors, devices.errors


@real
def test_tabs_are_dragged_between_real_windows(tmp_path):
    devices = Devices()
    with console(tmp_path, devices, gtk_app) as app:
        app.__class__ = Gtk
        shells = devices.shells
        alpha = launch(app, "terminal", "alpha")
        app.command("place", label=alpha, x=20, y=40)
        beta = launch(app, "terminal", "beta")
        app.command("place", label=beta, x=20, y=500)
        for label in (alpha, beta):
            app.await_js("document.querySelector('.tw-status')?.textContent === '已连接'", label)
        app.js("window.open('#/terminal/alpha?viewer=1&gateway=epoch')")  # the same link again goes back to it
        time.sleep(.4)
        assert set(app.windows()) == {alpha, beta} and len(shells) == 2
        app.js("document.querySelector('.tw-add').click()", alpha)
        app.await_js("document.querySelectorAll('.tw-tab[data-state=online]').length === 2", alpha)

        # let go over its own bar, or given up with Escape's answer: it stays
        home = app.at(alpha, 0)
        app.pull(alpha, 1, (home[0] + 200, home[1]))
        app.pointer(home[0] + 200, home[1], False)
        time.sleep(.5)
        assert len(app.tabs(alpha)) == 2 and set(app.windows()) == {alpha, beta}

        # out of the window: it becomes one, with the shell still running in it
        before = set(app.windows())
        app.pull(alpha, 1, (1000, 300))
        app.pointer(1000, 300, False)
        torn = until(lambda: next(iter(set(app.windows()) - before), None), "the torn-off window")
        until(lambda: app.tabs(alpha) == ["AlphaShell"], "the tab left its window")
        until(lambda: "shell 3 on alpha" in app.screen(torn), "everything printed so far, in the new window")
        if os.getenv("ANX_GTK_X11"):
            assert abs(app.windows()[torn]["x"] - 950) < 30 and abs(app.windows()[torn]["y"] - 280) < 30, "where it was let go"
        app.command("place", label=torn, x=800, y=40)

        # held over another window's bar a place opens, which closes again when it leaves; let go there it joins
        over = app.at(beta, 0)
        app.pull(torn, 0, (over[0] + 150, over[1]))
        app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 1", beta)
        app.way((over[0] + 150, over[1]), (over[0] + 150, over[1] + 120))
        app.await_js("document.querySelectorAll('.tw-tab.ghost').length === 0", beta)
        app.way((over[0] + 150, over[1] + 120), (over[0] + 150, over[1]))
        app.pointer(over[0] + 150, over[1], False)
        until(lambda: app.tabs(beta) == ["BetaShell", "AlphaShell"] and torn not in app.windows(), "merged")
        app.js("document.querySelector('.tw-view:not(.hidden) .term-keys button:nth-child(2)').click()", beta)
        until(lambda: shells[2]["typed"] == "\t", "the merged tab still types into the same shell")
        assert len(shells) == 3 and all(s["open"] for s in shells)

        # the page is its old self after the drags: a click on a tab selects it
        app.pointer(*app.at(beta, 0), False)
        app.pointer(*app.at(beta, 0), True)
        app.pointer(*app.at(beta, 0), False)
        app.await_js("document.querySelectorAll('.tw-tab')[0].classList.contains('active')", beta)
        # and the bar's empty part moves the window
        x, y = app.ask("(() => { const b = document.querySelector('.tw-drag').getBoundingClientRect(); return [b.left + b.width / 2, b.top + 15]; })()", beta)
        w = app.windows()[beta]
        start = (w["x"] + x, w["y"] + y)
        app.pointer(*start, False)
        app.pointer(*start, True)
        time.sleep(.2)
        app.way(start, (start[0] + 200, start[1] - 60))
        app.pointer(start[0] + 200, start[1] - 60, False)
        until(lambda: abs(app.windows()[beta]["x"] - w["x"] - 200) < 30 and abs(app.windows()[beta]["y"] - w["y"] + 60) < 30, "the window moved")
        for label in (alpha, beta):
            app.command("close", label=label)
        until(lambda: app.status().get("windows") == 1 and not any(s["open"] for s in shells), "the shells end with their windows")
        assert not devices.errors, devices.errors
