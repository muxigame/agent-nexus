"""Run the real Ubuntu application lifecycle with deterministic GTK callbacks."""
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import unittest
from unittest.mock import patch
from contextlib import ExitStack
from tempfile import TemporaryDirectory


def build_desktop(monkeypatch, tmp_path):
    queue, workers, timers, views, contexts, indicators = [], [], {}, [], [], []
    idle_id = [0]

    def idle_add(callback, *args):
        idle_id[0] += 1
        queue.append((callback, args))
        return idle_id[0]

    def drain():
        while queue:
            callback, args = queue.pop(0)
            assert not callback(*args), "one-shot idle callback must not repeat"

    def timeout_add_seconds(seconds, callback):
        idle_id[0] += 1
        timers[idle_id[0]] = callback
        return idle_id[0]

    class Thread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            workers.append(self.target)

    class Application:
        def __init__(self, **kwargs):
            self.holds = 0
            self.quits = 0
            self.app_actions, self.accels = {}, {}

        def hold(self):
            self.holds += 1

        def quit(self):
            self.quits += 1

        def add_action(self, action):
            self.app_actions[action.name] = action

        def set_accels_for_action(self, name, accels):
            self.accels[name] = list(accels)

        def activate_action(self, name, parameter=None):
            self.app_actions[name].activate(parameter)

    class Variant:
        def __init__(self, kind, value):
            self.kind, self.value = kind, value

        def get_string(self):
            return self.value

    class SimpleAction:
        def __init__(self, name, state=None):
            self.name, self.state, self.enabled, self.handlers = name, state, True, {}

        @classmethod
        def new(cls, name, _type):
            return cls(name)

        @classmethod
        def new_stateful(cls, name, _type, state):
            return cls(name, state)

        def connect(self, signal, callback):
            self.handlers[signal] = callback

        def activate(self, parameter=None):
            if self.state is not None:
                self.handlers["change-state"](self, parameter)
            else:
                self.handlers["activate"](self, parameter)

        def get_name(self):
            return self.name

        def set_state(self, state):
            self.state = state

        def get_state(self):
            return self.state

        def set_enabled(self, enabled):
            self.enabled = enabled

        def get_enabled(self):
            return self.enabled

    class GioMenu:
        def __init__(self):
            self.items = []

        def append(self, label, action):
            self.items.append((label, action))

        def append_submenu(self, label, menu):
            self.items.append((label, menu))

        def append_section(self, label, menu):
            self.items.append((label, menu))

        def append_item(self, item):
            self.items.append(item)

        def remove(self, index):
            self.items.pop(index)

        def insert_item(self, index, item):
            self.items.insert(index, item)

    class GioMenuItem:
        def __init__(self, label=None, action=None, section=None):
            self.label, self.action, self.section, self.attributes = label, action, section, {}

        @classmethod
        def new(cls, label, action):
            return cls(label, action)

        @classmethod
        def new_section(cls, label, section):
            return cls(label, section=section)

        def set_attribute_value(self, name, value):
            self.attributes[name] = value.value

    class Widget:
        """Header bar pieces: they only record what was put where."""
        def __init__(self, **kwargs):
            self.props, self.start, self.end, self.children, self.classes = dict(kwargs), [], [], [], []

        @classmethod
        def new_from_icon_name(cls, icon, _size):
            return cls(icon=icon)

        def __getattr__(self, name):
            if name.startswith("set_"):
                return lambda *args: self.props.__setitem__(name[4:], args[0] if len(args) == 1 else args)
            raise AttributeError(name)

        def get_title(self):
            return self.props.get("title")

        def pack_start(self, child):
            self.start.append(child)

        def pack_end(self, child):
            self.end.append(child)

        def add(self, child):
            self.children.append(child)

        def get_style_context(self):
            return types.SimpleNamespace(add_class=self.classes.append)

    class BackForwardList:
        def connect(self, *_):
            pass

    class Window:
        def __init__(self, **kwargs):
            self.title = kwargs.get("title")
            self.titlebar = None
            self.handlers = {}
            self.visible = False
            self.mapped = False
            self.destroyed = False
            self.size = (1100, 760)
            self.child = None
            self.maximize_calls = 0

        def connect(self, signal, callback):
            self.handlers[signal] = callback

        def emit(self, signal, *args):
            if signal in self.handlers:
                return self.handlers[signal](self, *args)

        def set_default_size(self, *size):
            self.size = size

        def get_size(self):
            assert not self.destroyed
            return self.size

        def add(self, child):
            self.child = child

        def set_titlebar(self, widget):
            self.titlebar = widget

        def get_visible(self):
            return self.visible

        def get_mapped(self):
            return self.mapped

        def show_all(self):
            assert not self.destroyed
            self.visible = self.mapped = True
            self.emit("map-event", None)

        def deiconify(self):
            self.emit("window-state-event", types.SimpleNamespace(new_window_state=0))

        def present(self):
            assert not self.destroyed

        def maximize(self):
            self.maximize_calls += 1
            self.emit("window-state-event", types.SimpleNamespace(new_window_state=2))

        def destroy(self):
            self.destroyed = True
            self.visible = self.mapped = False
            if self.child is not None:
                self.child.destroyed = True
            self.emit("destroy")

    class WebContext:
        def __init__(self, manager):
            self.manager = manager
            self.views = []
            contexts.append(self)

        def get_website_data_manager(self):
            return self.manager

        @classmethod
        def get_default(cls):
            return default_context

        @classmethod
        def new_with_website_data_manager(cls, manager):
            return cls(manager)

    default_context = WebContext(object())

    class WebView:
        @classmethod
        def new_with_context(cls, context):
            view = cls()
            view.context = context
            context.views.append(view)
            views.append(view)
            return view

        def __init__(self, web_context=None, user_content_manager=None):
            if web_context is not None:  # WebKit2.WebView(web_context=..., user_content_manager=...)
                self.context = web_context
                web_context.views.append(self)
                views.append(self)
            self.content = user_content_manager
            self.handlers = {}
            self.destroyed = False
            self.terminated = 0
            self.stopped = 0
            self.scripts = []
            self.uris = []
            self.html = []
            self.zoom = 1
            self.history = BackForwardList()
            self.back = self.forward = False

        def connect(self, signal, callback):
            self.handlers[signal] = callback

        def run_javascript(self, script, *_):
            assert not self.destroyed, "callback touched an already destroyed view"
            self.scripts.append(script)
            if script.startswith("location.replace("):  # the console replacing the startup page
                self.load_uri(json.loads(script[len("location.replace("):-2]))

        def load_html(self, *args):
            assert not self.destroyed
            self.html.append(args)
            self.uri = args[1]

        def load_uri(self, uri):
            assert not self.destroyed
            self.uris.append(uri)
            self.uri = uri

        def get_uri(self):
            return getattr(self, "uri", None)

        def get_back_forward_list(self):
            return self.history

        def can_go_back(self):
            return self.back

        def can_go_forward(self):
            return self.forward

        def set_zoom_level(self, value):
            self.zoom = value

        def stop_loading(self):
            assert not self.destroyed
            self.stopped += 1

        def terminate_web_process(self):
            assert not self.destroyed
            for view in self.context.views:
                view.terminated += 1

    class UserContentManager:
        def __init__(self):
            self.handlers, self.scripts, self.registered = {}, [], []

        def register_script_message_handler(self, name):
            self.registered.append(name)
            return True

        def connect(self, signal, callback):
            self.handlers[signal] = callback

        def add_script(self, script):
            self.scripts.append(script)

    class UserScript:
        @classmethod
        def new(cls, source, *_):
            script = cls()
            script.source = source
            return script

    class Menu:
        def __init__(self):
            self.entries = []

        def append(self, entry):
            self.entries.append(entry)

        def show_all(self):
            pass

    class MenuItem:
        def __init__(self, label):
            self.label = label

        def connect(self, *args):
            pass

        def set_submenu(self, menu):
            pass

    class Indicator:
        @classmethod
        def new(cls, *args):
            result = cls()
            indicators.append(result)
            return result

        def set_status(self, status):
            pass

        def set_menu(self, menu):
            self.menu = menu
            self.menus = getattr(self, "menus", 0) + 1

    gtk_settings = Widget()

    class Interface:
        """org.gnome.desktop.interface: color-scheme, and who listens to it."""
        def __init__(self):
            self.scheme, self.handlers = "default", {}

        def get_string(self, key):
            assert key == "color-scheme"
            return self.scheme

        def connect(self, signal, callback):
            self.handlers[signal] = callback

        def change(self, scheme):
            self.scheme = scheme
            self.handlers["changed::color-scheme"](self, "color-scheme")

    interface = Interface()
    gi = types.ModuleType("gi")
    gi.require_version = lambda *_: None
    repository = types.ModuleType("gi.repository")
    repository.Gtk = types.SimpleNamespace(Application=Application, ApplicationWindow=Window,
                                          Menu=Menu, MenuItem=MenuItem, HeaderBar=Widget, Button=Widget, Box=Widget,
                                          MenuButton=Widget, Image=Widget, Orientation=types.SimpleNamespace(HORIZONTAL=0),
                                          IconSize=types.SimpleNamespace(BUTTON=1),
                                          Settings=types.SimpleNamespace(get_default=lambda: gtk_settings))
    repository.Gdk = types.SimpleNamespace(WindowState=types.SimpleNamespace(ICONIFIED=1, MAXIMIZED=2, FULLSCREEN=4, FOCUSED=8),
                                          KEY_F11=0xffc8)
    repository.Gio = types.SimpleNamespace(ApplicationFlags=types.SimpleNamespace(FLAGS_NONE=0), SimpleAction=SimpleAction,
                                          Menu=GioMenu, MenuItem=GioMenuItem)
    repository.GLib = types.SimpleNamespace(idle_add=idle_add, timeout_add_seconds=timeout_add_seconds,
                                           source_remove=lambda source: timers.pop(source, None),
                                           Variant=Variant, VariantType=types.SimpleNamespace(new=lambda kind: kind))
    repository.WebKit2 = types.SimpleNamespace(WebContext=WebContext, WebView=WebView,
                                              LoadEvent=types.SimpleNamespace(FINISHED=3),
                                              UserContentManager=UserContentManager, UserScript=UserScript,
                                              UserContentInjectedFrames=types.SimpleNamespace(TOP_FRAME=1),
                                              UserScriptInjectionTime=types.SimpleNamespace(START=0))
    repository.AyatanaAppIndicator3 = types.SimpleNamespace(
        Indicator=Indicator, IndicatorCategory=types.SimpleNamespace(APPLICATION_STATUS=1),
        IndicatorStatus=types.SimpleNamespace(ACTIVE=1))
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    source = Path(os.environ.get("MCPM_UBUNTU_SOURCE", str(
        Path(__file__).resolve().parents[1] / "packaging/ubuntu/ubuntu_launcher.py")))
    spec = importlib.util.spec_from_file_location("ubuntu_lifecycle_under_test", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.threading, "Thread", Thread)
    monkeypatch.setattr(module, "HERE", tmp_path)
    (tmp_path / "startup.html").write_text("<html>startup</html>", encoding="utf-8")
    monkeypatch.setattr(module, "base_url", lambda: "http://127.0.0.1:8399")
    monkeypatch.setattr(module, "prepare", lambda: None)
    monkeypatch.setattr(module, "prefs_path", lambda: tmp_path / "config" / "desktop.json")
    monkeypatch.setattr(module, "interface_settings", lambda: interface)
    calls = []

    def api(path, method="GET"):
        calls.append((path, method))
        if path == "/api/ping":
            return {"mcpm": True, "frozen": True, "root": str(module.ROOT)}
        if path == "/api/services":
            return {"services": []}
        return {}

    monkeypatch.setattr(module, "api", api)
    monkeypatch.setattr(module, "install_unit", lambda: (_ for _ in ()).throw(AssertionError("must not start an existing manager")))
    app = module.create_desktop_application()
    return types.SimpleNamespace(app=app, module=module, workers=workers, queue=queue, drain=drain,
                                 timers=timers, views=views, contexts=contexts, indicators=indicators,
                                 default_context=default_context, calls=calls, webview=WebView,
                                 gtk_settings=gtk_settings, interface=interface)


def finish_start(desktop):
    desktop.workers.pop(0)()
    desktop.drain()
    assert desktop.app.connected



class MonkeyPatch:
    def __init__(self):
        self.stack = ExitStack()

    def setitem(self, mapping, key, value):
        self.stack.enter_context(patch.dict(mapping, {key: value}))

    def setattr(self, target, name, value):
        self.stack.enter_context(patch.object(target, name, value))

    def undo(self):
        self.stack.close()


class UbuntuLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.monkeypatch = MonkeyPatch()
        self.addCleanup(self.monkeypatch.undo)
        self.temporary = TemporaryDirectory(prefix="mcpm-ubuntu-lifecycle-")
        self.addCleanup(self.temporary.cleanup)
        self.desktop = build_desktop(self.monkeypatch, Path(self.temporary.name))

    def test_the_window_has_a_gtk_header_bar_with_the_primary_menu(self):
        """docs/design.md §9.9: title, 侧边栏 / 后退 / 前进, the primary menu; the page bridge on every view."""
        app, module = self.desktop.app, self.desktop.module
        app.do_activate()
        for _ in range(2):
            window, view = app.window, app.view
            header = window.titlebar
            assert window.title == "Agent Nexus" and header is app.header
            assert header.get_title() == "Agent Nexus" and header.props["show_close_button"] is True
            assert header.start[0].props["icon"] == "sidebar-show-symbolic"
            assert header.start[0].props["action_name"] == "app.toggle-sidebar"
            history = header.start[1]
            assert history.classes == ["linked"]
            assert [(b.props["icon"], b.props["action_name"]) for b in history.children] == [
                ("go-previous-symbolic", "app.back"), ("go-next-symbolic", "app.forward")]
            menu = header.end[0]
            assert menu.props["menu_model"] is app.menu_model and menu.props["image"].props["icon"] == "open-menu-symbolic"
            assert view.content.registered == ["anx"] and "script-message-received::anx" in view.content.handlers
            assert '"platform": "linux-gtk"' in view.content.scripts[0].source
            assert view.context is app.web_context and view in app.web_context.views
            assert {"load-changed", "decide-policy", "load-failed"} <= set(view.handlers)
            assert "key-press-event" in window.handlers
            app.close_window(window)
            app.reopen()
        # the menu: the sections of GTK_MENU, the zoom row as buttons
        sections = [item[1] if isinstance(item, tuple) else item.section for item in app.menu_model.items]
        assert len(sections) == len(module.GTK_MENU)
        zoom = app.menu_model.items[3]
        assert zoom.attributes["display-hint"] == "horizontal-buttons"
        assert [i.label for i in zoom.section.items] == ["缩小", "100%", "放大", "全屏"]
        assert zoom.section.items[0].attributes["verb-icon"] == "zoom-out-symbolic"
        # accelerators
        assert app.accels["app.new-chat"] == ["<Primary>n"] and app.accels["app.toggle-sidebar"] == ["<Primary>b"]
        assert app.accels["app.back"] == ["<Alt>Left"] and app.accels["app.fullscreen"] == ["F11"]
        assert app.accels["app.zoom-in"][:2] == ["<Primary>equal", "<Primary>plus"]

    def test_header_bar_commands_reach_the_page_or_the_launcher(self):
        desktop = self.desktop
        app, module = desktop.app, desktop.module
        app.do_activate()
        view = app.view
        # on the startup page nothing runs in the page
        app.activate_action("new-chat")
        assert not [s for s in view.scripts if "__ANX_RUN__" in s]
        finish_start(desktop)
        assert view.get_uri() == "http://127.0.0.1:8399"
        for name in ("new-chat", "find", "toggle-sidebar", "reload", "check-update"):
            app.activate_action(name)
            assert view.scripts[-1] == 'window.__ANX_RUN__ && window.__ANX_RUN__("%s");' % name
        app.activate_action("theme", sys.modules["gi.repository"].GLib.Variant("s", "dark"))
        assert view.scripts[-1].endswith('("theme:dark");') and app.theme == "dark"
        # zoom is the view's own
        app.activate_action("zoom-in")
        assert view.zoom == 1.1 and app.zoom_section.items[1].label == "110%"
        app.activate_action("zoom-reset")
        assert view.zoom == 1
        # back / forward follow the WebView history
        assert not app.actions["back"].get_enabled()
        view.back = True
        app.history_changed()
        assert app.actions["back"].get_enabled() and not app.actions["forward"].get_enabled()
        # the page reports its 外观 / 风格 (menu_state, token-checked)
        message = lambda body: types.SimpleNamespace(get_js_value=lambda: types.SimpleNamespace(to_string=lambda: json.dumps(body)))  # noqa: E731
        app.page_message(None, message({"token": module.BRIDGE_TOKEN, "action": "menu_state", "value": 1 + 3 * 3}))
        assert (app.theme, app.style) == ("light", "adwaita")
        assert app.actions["style"].get_state().get_string() == "adwaita"
        app.page_message(None, message({"token": "forged", "action": "menu_state", "value": 2}))
        assert app.theme == "light"

    def test_zoom_is_remembered_and_the_header_bar_follows_the_dark_setting(self):
        desktop = self.desktop
        app, module = desktop.app, desktop.module
        dark = lambda: desktop.gtk_settings.props["property"] == ("gtk-application-prefer-dark-theme", True)  # noqa: E731
        app.do_activate()
        # before the first frame: the system's style (跟随系统), and it is followed while the app runs
        assert "property" in desktop.gtk_settings.props and not dark()
        desktop.interface.change("prefer-dark")
        assert dark()
        app.activate_action("theme", sys.modules["gi.repository"].GLib.Variant("s", "light"))
        assert not dark() and app.theme == "light"
        desktop.interface.change("prefer-dark")
        assert not dark(), "浅色 is the app's choice, not the system's"
        # a value the menu never offers (the actions are on the session bus) changes nothing
        for name, bad in (("theme", "evil"), ("style", "x\"); alert(1)//"), ("theme", "")):
            scripts = len(app.view.scripts)
            app.activate_action(name, sys.modules["gi.repository"].GLib.Variant("s", bad))
            assert (app.theme, app.style) == ("light", "auto") and len(app.view.scripts) == scripts
            assert app.actions[name].get_state().get_string() == ("light" if name == "theme" else "auto")
        assert module.appearance_value("style", "adwaita") == "adwaita" and module.appearance_value("theme", "adwaita") is None
        # the zoom outlives the launcher (the page no longer keeps it under the header bar)
        finish_start(desktop)
        app.activate_action("zoom-in")
        app.activate_action("zoom-in")
        assert app.view.zoom == 1.25
        assert json.loads(module.prefs_path().read_text(encoding="utf-8")) == {"zoom": 1.25}
        assert module.load_zoom() == 1.25 and module.create_desktop_application().zoom == 1.25
        for stored in ('{"zoom": 3}', '{"zoom": true}', "[]", "nonsense"):
            module.prefs_path().write_text(stored, encoding="utf-8")
            assert module.load_zoom() == 1, stored
        module.save_zoom(0.9)
        assert module.load_zoom() == 0.9

    def test_close_and_reopen_releases_view_without_restarting_manager(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        finish_start(desktop)
        for _ in range(20):
            window, view, context = app.window, app.view, app.web_context
            assert app.close_window(window) is True
            assert window.destroyed and view.destroyed and view.terminated == 1
            assert view.stopped == 1
            assert app.window is app.view is app.web_context is None
            assert app.quits == 0 and not app.closing
            app.reopen()
            assert app.web_context is not context
            assert app.view.uris == ["http://127.0.0.1:8399"]
            assert app.web_context.manager is desktop.default_context.manager
        assert app.holds == 1 and len(desktop.indicators) == 1
        assert len(desktop.timers) == 1 and not desktop.workers
        assert desktop.calls == [("/api/ping", "GET")]

    def test_startup_callbacks_after_close_do_not_touch_dead_view_or_reopen(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        window, view = app.window, app.view
        app.progress("queued before close")
        app.close_window(window)
        finish_start(desktop)
        assert app.window is None and view.destroyed
        assert len(desktop.timers) == 1
        app.reopen()
        assert app.view is not view and app.view.uris
        assert not desktop.workers

    def test_queued_progress_uses_current_view_and_old_load_callback_is_ignored(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        old = app.view
        app.progress("latest startup state")
        app.close_window(app.window)
        app.reopen()
        desktop.drain()
        assert any("latest startup state" in script for script in app.view.scripts)
        before = list(app.view.scripts)
        app.page_loaded(old, 3)
        assert app.view.scripts == before
        app.page_loaded(app.view, 3)
        assert "latest startup state" in app.view.scripts[-1]

    def test_repeated_activate_coalesces_startup_and_ready_timers(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        for _ in range(25):
            app.do_activate()
        assert len(desktop.workers) == 1
        assert len(desktop.views) == 1 and len(desktop.indicators) == 1
        finish_start(desktop)
        for _ in range(10):
            app.ready()
            app.reopen()
        assert len(desktop.timers) == 1 and not desktop.workers
        assert app.view.uris == ["http://127.0.0.1:8399"]

    def test_minimize_unmap_and_page_load_deliver_native_visibility(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        view, window = app.view, app.window
        app.window_state(window, types.SimpleNamespace(new_window_state=1))
        assert "__mcpmNativeVisible=false" in view.scripts[-1]
        app.page_loaded(view, 3)
        assert "__mcpmNativeVisible=false" in view.scripts[-1]
        app.window_state(window, types.SimpleNamespace(new_window_state=0))
        assert "__mcpmNativeVisible=true" in view.scripts[-1]
        window.mapped = False
        app.visibility_changed(window)
        assert "__mcpmNativeVisible=false" in view.scripts[-1]
        window.mapped = True
        app.visibility_changed(window)
        assert "mcpmvisibilitychange" in view.scripts[-1]
        assert "__mcpmNativeVisible=true" in view.scripts[-1]

    def test_refresh_has_one_pending_worker_and_recovers_from_error(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        finish_start(desktop)
        for _ in range(5):
            assert app.refresh() is True
        assert len(desktop.workers) == 1
        desktop.workers.pop(0)()
        desktop.drain()
        assert not app.refresh_pending
        monkeypatch.setattr(desktop.module, "api", lambda *_: (_ for _ in ()).throw(TimeoutError()))
        app.refresh()
        desktop.workers.pop(0)()
        desktop.drain()
        assert not app.refresh_pending
        assert app.refresh() is True and len(desktop.workers) == 1

    def test_stop_removes_timer_destroys_view_and_ignores_late_callbacks(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        finish_start(desktop)
        subprocess_calls = []
        monkeypatch.setattr(desktop.module.subprocess, "run", lambda *args, **kwargs: subprocess_calls.append(args))
        app.progress("late")
        app.refresh()
        app.stop()
        app.stop()
        app.reopen()
        assert app.window is None and not desktop.timers
        assert len(desktop.workers) == 2  # one refresh and one explicit shutdown
        while desktop.workers:
            desktop.workers.pop(0)()
        desktop.drain()
        assert app.quits == 1 and len(subprocess_calls) == 1
        assert not app.refresh_pending and not desktop.timers
        assert app.ready() is False and app.window is None

    def test_saved_size_maximize_and_stale_window_events(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        finish_start(desktop)
        old = app.window
        old.size = (900, 700)
        app.remember_size(old)
        app.window_state(old, types.SimpleNamespace(new_window_state=2))
        old.size = (1920, 1080)
        app.close_window(old)
        app.reopen()
        assert app.window.size == (900, 700)
        assert app.window.maximize_calls == 1
        new = app.window
        app.close_window(old)
        app.window_destroyed(old)
        app.window_state(old, types.SimpleNamespace(new_window_state=1))
        assert app.window is new and not new.destroyed and not app.minimized

    def test_failed_web_process_termination_still_destroys_window(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        window, view = app.window, app.view
        def fail():
            raise RuntimeError("synthetic native failure")
        monkeypatch.setattr(view, "terminate_web_process", fail)
        with self.assertLogs(desktop.module.LOG, level="WARNING"):
            assert app.close_window(window) is True
        assert window.destroyed and app.window is app.view is app.web_context is None

    def test_native_cleanup_failures_do_not_block_explicit_stop(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        finish_start(desktop)
        attempts, subprocess_calls = [], []

        def failure(operation):
            def run():
                attempts.append(operation)
                raise RuntimeError("synthetic native failure")
            return run

        monkeypatch.setattr(app.window, "get_size", failure("get_size"))
        monkeypatch.setattr(app.view, "stop_loading", failure("stop_loading"))
        monkeypatch.setattr(app.view, "terminate_web_process", failure("terminate_web_process"))
        monkeypatch.setattr(app.window, "destroy", failure("destroy"))
        monkeypatch.setattr(desktop.module.subprocess, "run", lambda *args, **kwargs: subprocess_calls.append(args))
        with self.assertLogs(desktop.module.LOG, level="WARNING") as captured:
            app.stop()
        app.stop()
        assert attempts == ["get_size", "stop_loading", "terminate_web_process", "destroy"]
        assert len(captured.records) == 4
        assert app.window is app.view is app.web_context is None
        assert not desktop.timers and len(desktop.workers) == 1
        desktop.workers.pop(0)()
        desktop.drain()
        assert app.quits == 1 and len(subprocess_calls) == 1
        assert ("/api/manager/shutdown", "POST") in desktop.calls

    def test_console_process_is_separate_from_default_context_views(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        other = desktop.webview.new_with_context(desktop.default_context)
        app = desktop.app
        app.do_activate()
        own = app.view
        assert own.context is not other.context
        app.close_window(app.window)
        assert own.terminated == 1 and other.terminated == 0 and not other.destroyed

    def test_external_destroy_only_drops_references(self):
        desktop, monkeypatch = self.desktop, self.monkeypatch
        app = desktop.app
        app.do_activate()
        window, view = app.window, app.view
        window.destroy()
        assert app.window is app.view is app.web_context is None
        assert view.destroyed and view.terminated == 0

    def test_a_device_opens_in_a_remote_window_and_other_pages_in_the_browser(self):
        opened, browser, made = [], [], []

        class RemoteWindows:
            def __init__(self, folder, console, allowed, *_):
                made.append(folder)
                assert allowed(console() + "/#/viewer?viewer=1") and not allowed("https://example.com/")

            def open(self, uri):
                opened.append(uri)
                return "viewer=1" in uri

            def close_all(self):
                made.append("closed")

        self.monkeypatch.setitem(sys.modules, "remote_windows", types.SimpleNamespace(RemoteWindows=RemoteWindows))
        sys.modules["gi.repository"].Gio.AppInfo = types.SimpleNamespace(launch_default_for_uri=lambda uri, _: browser.append(uri))
        app = self.desktop.app
        app.do_activate()
        console = "http://127.0.0.1:8399"
        for uri in (console + "/#/terminal/a?viewer=1", console + "/#/desktop/b?viewer=1", console + "/#/devices", "https://example.com/"):
            action = types.SimpleNamespace(get_request=lambda uri=uri: types.SimpleNamespace(get_uri=lambda: uri))
            assert app.create_view(app.view, action) is None
        assert made == [self.desktop.module.HERE] and len(opened) == 3
        assert browser == [console + "/#/devices", "https://example.com/"]
        app.stop()
        assert made[-1] == "closed"


if __name__ == "__main__":
    unittest.main()


def test_the_tray_menu_is_rebuilt_only_when_what_it_shows_changes(monkeypatch, tmp_path):
    """The 3 s service poll must not re-export the tray menu each time: every set_menu() made GNOME Shell's
    AppIndicator extension build the menu again without freeing the old one (gnome-shell grew to ~21 GB)."""
    desktop = build_desktop(monkeypatch, tmp_path)
    app = desktop.app
    app.do_activate()
    indicator = desktop.indicators[0]
    first = indicator.menus
    services = [{"name": "device", "status": "running", "kind": "mcp", "supported": True}]
    for _ in range(20):
        app.refresh_finished([dict(s) for s in services])
    assert indicator.menus == first + 1
    app.refresh_finished([{**services[0], "status": "stopped"}])
    assert indicator.menus == first + 2
    app.refresh_finished([{**services[0], "status": "stopped"}])
    assert indicator.menus == first + 2
