"""The Ubuntu launcher's windows of remote tabs (agent_nexus/static/ui/tab-window.js, docs/design.md §22.12) and the
remote desktops' pictures behind their pages (§22.14): what desktop/src-tauri/src/tab_windows.rs and picture.rs are on
Windows and macOS. The pages and what they say are the same; the pictures come from the same library, desktop/picture.

A window is a GL area with the picture and over it the page, which is transparent there.

On Wayland a program neither knows where the pointer is nor places its windows, so here the system drags a tab that
left its bar (GTK's drag and drop, on X11 too). Over another window's bar a place opens, and the tab joins that window
when the button is let go; anywhere else it becomes a window. Until then it stays where it was.
"""
import ctypes
import hmac
import json
import logging
import secrets
import threading
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2  # noqa: E402

LOG = logging.getLogger("agent-nexus")
LIBRARY = "libanx_picture.so"
#: FFmpeg, which the core has for its own side
FFMPEG = "core/_internal/av.libs"
HANDLER = "anxRemoteWindow"
#: This launch's secret: page_script hands it only to the closure that talks to us (ubuntu_launcher.BRIDGE_TOKEN).
TOKEN = secrets.token_urlsafe(18)
SIZE = (1100, 740)
#: A tab that is dragged, for these windows only.
DRAGGED = "application/x-agent-nexus-tab"
#: While a tab is held over a bar it may wander this far off it before the place closes again.
LINGER = 14
#: A window that took a tab says so within this time, else the tab stays where it was.
ADOPT_SECONDS = 6


# ---------------------------------------------------------------- addresses and messages

def viewer_tab(url):
    """What a viewer's address asks for (viewer-window.js viewerRoute): the tab, {} for a window that is given one;
    None when it is not a viewer's."""
    route, _, query = urlsplit(url).fragment.partition("?")
    if len(url) > 4096 or not query:
        return None
    query = dict(parse_qsl(query, keep_blank_values=True))
    if route == "/viewer":
        return {} if query.get("viewer") == "1" else None
    kind, _, device = route.removeprefix("/").partition("/")
    if kind not in ("terminal", "desktop", "server") or not device or "/" in device:
        return None
    solo = kind == "desktop" and query.get("solo") == "1"
    if query.get("viewer") != "1" and not solo:
        return None
    tab = {"kind": kind, "device": unquote(device), **{key: query.get(key, "") for key in ("gateway", "shell", "run")}}
    screen = query.get("screen", "")
    if screen.isdecimal() and int(screen) < 100:
        tab.update(screen=int(screen), only=solo)
    return tab


def tab_key(tab):
    """The link a tab answers to, as tab-layout.js tabKey writes it: opening it again goes to the window that has it."""
    gateway = "" if tab["device"].startswith("peer.") else tab.get("gateway") or ""
    return json.dumps([tab["kind"], tab["device"], gateway, tab.get("screen") if tab.get("only") else None], ensure_ascii=False, separators=(",", ":"))


def tab_of(payload):
    """A tab a page describes, which goes on to another page."""
    tab = payload.get("tab")
    if not isinstance(tab, dict) or tab.get("kind") not in ("terminal", "desktop", "server") or not tab.get("device") or not isinstance(tab["device"], str):
        raise ValueError("not a tab")
    return dict(tab)


def id_of(value):
    return value if isinstance(value, str) and 16 <= len(value) <= 64 and value.isascii() and value.isalnum() else None


def page_script(decodes, token=TOKEN):
    """``__ANX_VIEWER_CAPTION__`` (the page draws the window's bar and can talk about tabs: winbar.js, tab-host.js) and
    ``__ANX_PICTURE__`` (the app draws the remote desktops' pictures: desktop-native.js). Top frame only."""
    return """(function () {
  if (window.top !== window) return;
  var handler = window.webkit.messageHandlers.%(handler)s, asked = new Map(), last = 0;
  var post = function (message) { handler.postMessage(JSON.stringify(Object.assign({ token: %(token)s }, message))); };
  var ask = function (action, payload) {
    return new Promise(function (resolve, reject) {
      asked.set(++last, [resolve, reject]);
      post({ ask: last, action: String(action), payload: payload || {} });
    });
  };
  var define = function (name, value) { Object.defineProperty(window, name, { value: value }); };
  define("__ANX_ANSWER__", function (id, ok, value) {
    var waiting = asked.get(id);
    asked.delete(id);
    if (waiting) waiting[ok ? 0 : 1](ok ? value : new Error(value));
  });
  define("__ANX_VIEWER_CAPTION__", Object.freeze({ platform: "linux", controls: true, call: function (action) { return ask(action); }, tabs: ask }));
  define("__ANX_PICTURE__", Object.freeze({ decodes: %(decodes)s, tell: function (message) {
    post({ picture: Object.assign({ dpr: window.devicePixelRatio || 1 }, message) });
  } }));
  window.__ANX_NATIVE_POPUPS__ = true;
  window.close = function () { ask("close"); };
})();""" % {"handler": HANDLER, "token": json.dumps(token), "decodes": decodes}


def message_of(text, token=TOKEN):
    """A page's message, or None for one that is not from page_script."""
    try:
        message = json.loads(text)
        said = message.pop("token")
        return message if hmac.compare_digest(said.encode(), token.encode()) else None
    except (ValueError, KeyError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------- the pictures

class Library:
    """desktop/picture/src/launcher.rs. ``wake(window)``, ``report(picture, json)`` and ``ended(picture, session)`` are
    called on its threads."""

    def __init__(self, folder, wake, report, ended):
        number, pointer, text = ctypes.c_uint64, ctypes.c_void_p, ctypes.c_char_p
        rect = ctypes.POINTER(ctypes.c_double * 4)
        self._library = library = ctypes.CDLL(str(folder / LIBRARY))
        heard = (ctypes.CFUNCTYPE(None, number)(wake), ctypes.CFUNCTYPE(None, number, text)(report), ctypes.CFUNCTYPE(None, number, number)(ended))
        self._heard = heard  # the library keeps them
        for name, result, *arguments in (
                ("start", None, text, *map(type, heard)), ("decodes", text), ("new", pointer, number), ("end", None, pointer),
                ("take", None, pointer, number, number, ctypes.c_uint16, text), ("leave", None, pointer),
                ("show", None, pointer, number, rect, rect), ("hide", None, pointer), ("move", None, pointer, number),
                ("split", pointer, pointer, number, number, number), ("draw", ctypes.c_bool, number, ctypes.c_int, ctypes.c_int),
                ("undraw", None, number), ("forget", None, number)):
            function = getattr(library, "anx_" + name)
            function.restype, function.argtypes = result, arguments
            setattr(self, name, function)
        self.start(str(folder / FFMPEG).encode(), *heard)


class Picture:
    def __init__(self, id, number, pointer, window):
        self.id, self.number, self.pointer, self.window = id, number, pointer, window
        self.told = 0  # the number of the last message about its place


class Pictures:
    """The pictures by the ids their pages gave them. A picture belongs to one window and goes with its tab: the tab's
    description has the id (tab-layout.js cleanSpec)."""

    def __init__(self, folder):
        later = lambda act: lambda *said: GLib.idle_add(act, *said, priority=GLib.PRIORITY_DEFAULT)
        self.windows = {}  # by number
        self.all = {}
        self.count = 0
        self.library = Library(folder, later(self._wake), later(self._report), later(self._ended))

    def _wake(self, number):
        if window := self.windows.get(number):
            window.area.queue_render()

    def _tell(self, number, rest):
        picture = next((p for p in self.all.values() if p.number == number), None)
        if picture:
            picture.window.run("window.dispatchEvent(new CustomEvent('anx:picture',{detail:Object.assign({id:%s},%s)}));" % (json.dumps(picture.id), rest))

    def _report(self, number, counters):
        self._tell(number, counters.decode())

    def _ended(self, number, session):
        self._tell(number, json.dumps({"session": session, "ended": True}))

    def _add(self, id, window, make):
        self.count += 1
        pointer = make(self.count)
        if not pointer:
            raise ValueError("no picture")
        self.all[id] = picture = Picture(id, self.count, pointer, window)
        return picture

    def drop(self, picture):
        del self.all[picture.id]
        # its end waits for its drawing thread, and the program's end for both
        threading.Thread(target=self.library.end, args=(picture.pointer,)).start()

    def end(self, window, but=None):
        """The window is closed, or its page began anew (``but``: the tab it waits for)."""
        for picture in [p for p in self.all.values() if p.window is window and p.id != but]:
            self.drop(picture)

    def go(self, tab, window, shown):
        """A tab goes to another window. ``shown``: that window has no other picture, so it is there at once; otherwise
        its page says where it goes. ``copy`` in a tab: it was one of several monitors of a connection that stays."""
        id, copy = id_of(tab.get("picture")), self.all.get(tab.pop("copy", None))
        if copy and id:
            self._add(id, window, lambda number: self.library.split(copy.pointer, copy.window.number, window.number, number))
        elif picture := self.all.get(id):
            picture.window, picture.told = window, 0  # the next page counts its own messages
            if shown:
                self.library.move(picture.pointer, window.number)

    def message(self, window, message):
        """One message of a page (desktop-native.js)."""
        id, what = id_of(message.get("id")), message.get("do")
        if not id:
            raise ValueError("no picture")
        picture = self.all.get(id)
        if picture and picture.window is not window:
            return  # it went to another one
        if what == "close":
            if picture:
                self.drop(picture)
            return
        picture = picture or self._add(id, window, self.library.new)
        if what == "take":
            sid, port, session = id_of(message.get("sid")), message.get("port"), message.get("session")
            if not sid or type(port) is not int or not 0 < port < 65536 or type(session) is not int or not 0 < session < 1 << 63:
                raise ValueError("take needs a port, a sid and a session")
            # the remote desktop process's socket, or the console's own for a device of an independent network
            path = "/api/remote/desktop/video" if message.get("peer") is True else "/desktop/video"
            self.library.take(picture.pointer, picture.number, session, port, f"{path}?sid={sid}".encode())
        elif what == "leave":
            self.library.leave(picture.pointer)
        elif what in ("show", "hide"):
            if message.get("n", 0) <= picture.told:
                return
            picture.told = message["n"]
            if what == "hide":
                self.library.hide(picture.pointer)
            else:
                rect = lambda box: (ctypes.c_double * 4)(*(float(box[key]) * message["dpr"] for key in ("x", "y", "width", "height")))
                self.library.show(picture.pointer, window.number, rect(message["whole"]), rect(message["shown"]))
        else:
            raise ValueError(f"unknown picture message {what!r}")


# ---------------------------------------------------------------- the windows

class Window:
    """One window: ``bar`` is where its page says its tabs are (None before it did), ``tab`` the one its page has not
    asked for yet."""

    def __init__(self, number, tab):
        self.number, self.label, self.tab = number, f"view-{number}", tab
        self.bar, self.keys, self.press, self.state = None, [], None, Gdk.WindowState(0)

    def run(self, script):
        self.view.run_javascript(script, None, None, None)

    def tell(self, **detail):
        self.run("window.dispatchEvent(new CustomEvent('anx:tabs',{detail:%s}));" % json.dumps(detail))

    def said(self):
        return {"maximized": bool(self.state & Gdk.WindowState.MAXIMIZED), "fullscreen": bool(self.state & Gdk.WindowState.FULLSCREEN),
                "focused": bool(self.state & Gdk.WindowState.FOCUSED)}


class Drag:
    """A tab on its way out of ``source``. ``alone``: it is that window's only one, so the window goes with it.
    ``answer(left)``: once it is known whether it stays."""

    def __init__(self, source, tab, grab, alone, answer):
        self.source, self.tab, self.grab, self.alone, self.answer = source, tab, grab, alone, answer
        self.copy = bool(tab.get("copy"))
        self.context = self.over = self.timeout = None


class RemoteWindows:
    """``console()``: the console's address; ``allowed(uri)``: a page of it; ``policy`` and ``popup``: the launcher's
    handlers for links and for window.open (which come back here with `open`)."""

    def __init__(self, folder, console, allowed, policy, popup):
        self.console, self.allowed, self.policy, self.popup = console, allowed, policy, popup
        self.pictures = Pictures(Path(folder))
        self.windows = self.pictures.windows
        # what this computer decodes: the first window needs it at once, and it takes the graphics driver up to a second
        threading.Thread(target=self.pictures.library.decodes, name="decoders").start()
        self.count = 0
        self.order = []  # the window used last at the end
        self.drag = None
        self.leaving = None  # the Drag whose tab another window takes over

    def open(self, uri):
        """Open a viewer's address. False when it is none. A tab that is open already is shown instead."""
        tab = viewer_tab(uri)
        if tab is None:
            return False
        key = tab_key(tab) if tab else None
        for window in reversed(self.order):
            if key in window.keys:
                window.window.present()
                window.tell(type="select", key=key)
                return True
        self._new(tab, SIZE)
        return True

    def close_all(self):
        for window in list(self.order):
            self.close(window)

    def _new(self, tab, size):
        self.count += 1
        made = Window(self.count, tab)
        content = WebKit2.UserContentManager()
        content.register_script_message_handler(HANDLER)
        content.connect("script-message-received::" + HANDLER, lambda _, result: self._heard(made, result.get_js_value().to_string()))
        content.add_script(WebKit2.UserScript.new(page_script(self.pictures.library.decodes().decode()), WebKit2.UserContentInjectedFrames.TOP_FRAME,
                                                  WebKit2.UserScriptInjectionTime.START, None, None))
        # a context of its own, as the console's window has: closing one ends its web process and no other's
        context = WebKit2.WebContext.new_with_website_data_manager(WebKit2.WebContext.get_default().get_website_data_manager())
        made.view = view = WebKit2.WebView(web_context=context, user_content_manager=content)
        view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        view.get_settings().set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ALWAYS)  # the other way never clears
        view.connect("decide-policy", self.policy)
        view.connect("create", self.popup)
        view.connect("web-process-terminated", lambda *_: self.close(made))
        view.connect("notify::title", lambda *_: made.window.set_title(view.get_title() or "Agent Nexus"))
        view.connect("button-press-event", lambda _, event: setattr(made, "press", event.copy()))
        for signal, handler in (("drag-motion", self._drag_motion), ("drag-leave", self._drag_leave), ("drag-drop", self._drag_drop),
                                ("drag-failed", self._drag_failed), ("drag-end", self._drag_end)):
            view.connect(signal, lambda _, *said, handler=handler: handler(made, *said))

        made.area = area = Gtk.GLArea()
        area.set_auto_render(False)
        area.connect("render", lambda *_: self._render(made))
        area.connect("unrealize", lambda *_: (area.make_current(), self.pictures.library.undraw(made.number)))
        layers = Gtk.Overlay()
        layers.add(area)
        layers.add_overlay(view)

        made.window = window = Gtk.Window(title="Agent Nexus")
        window.set_titlebar(Gtk.Box(no_show_all=True))  # the page draws the bar; the frame to resize by stays
        window.set_default_size(*size)
        window.set_size_request(420, 280)
        window.add(layers)
        window.connect("window-state-event", lambda _, event: self._state(made, event.new_window_state))
        window.connect("destroy", lambda *_: self._gone(made))
        self.windows[made.number] = made
        self.order.append(made)
        self.pictures.go(tab, made, True)
        view.load_uri(self.console() + "#/viewer?viewer=1")
        window.show_all()
        window.present()
        return made

    def _render(self, window):
        scale = window.area.get_scale_factor()
        self.pictures.library.draw(window.number, window.area.get_allocated_width() * scale, window.area.get_allocated_height() * scale)
        return True

    def _state(self, window, state):
        window.state = state
        if state & Gdk.WindowState.FOCUSED and window in self.order:
            self.order.remove(window)
            self.order.append(window)
        window.run("window.__ANX_WINDOW__=%s;window.dispatchEvent(new CustomEvent('anx:window',{detail:window.__ANX_WINDOW__}));" % json.dumps(window.said()))

    def close(self, window):
        if window in self.order:
            self.order.remove(window)
            window.view.terminate_web_process()
            window.window.destroy()

    def _gone(self, window):
        if window in self.order:
            self.order.remove(window)
        if self.drag and self.drag.source is window:
            self.drag = None
        self.pictures.end(window)
        self.windows.pop(window.number, None)
        self.pictures.library.forget(window.number)

    # -- what the pages say

    def _heard(self, window, text):
        message = message_of(text)
        if message is None or window not in self.order or not self.allowed(window.view.get_uri()):
            return
        try:
            if "picture" in message:
                self.pictures.message(window, message["picture"])
                return
            answer = lambda ok, value=None: window.run("window.__ANX_ANSWER__(%d,%s);" % (message["ask"], f"{json.dumps(ok)},{json.dumps(value)}"))
            action, payload = message["action"], message["payload"]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            LOG.warning("A remote window's message: %s", error)
            return
        try:
            if action in ("tear", "lift"):
                self._begin(Drag(window, tab_of(payload), (float(payload["grab"]["x"]), float(payload["grab"]["y"])), action == "lift", lambda left: answer(True, left)))
            else:
                answer(True, self._do(window, action, payload))
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            answer(False, str(error))

    def _do(self, window, action, payload):
        own = window.window
        if action == "minimize":
            own.iconify()
        elif action == "toggle_maximize":
            (own.unmaximize if window.state & Gdk.WindowState.MAXIMIZED else own.maximize)()
        elif action == "start_dragging":
            own.begin_move_drag(1, int(window.press.x_root), int(window.press.y_root), window.press.time)
        elif action == "close":
            GLib.idle_add(self.close, window)
        elif action == "sync":
            window.bar, window.first = payload["bar"], payload["tab"]
            window.keys = payload["keys"]
            return None
        elif action == "ready":
            tab, window.tab = window.tab, None
            self.pictures.end(window, but=(tab or {}).get("picture"))
            return {"tab": tab}
        elif action == "open":
            self._new(tab_of(payload), own.get_size())
            return None
        elif action == "adopted":
            if self.leaving and self.leaving.source.label == payload.get("from"):
                self._left(True)
            return None
        elif action != "state":
            raise ValueError(f"unknown remote window action {action!r}")
        return window.said()

    # -- a tab on its way

    def _begin(self, drag):
        if self.drag or self.leaving:
            raise ValueError("another tab is being dragged")
        view = drag.source.view
        targets = Gtk.TargetList.new([Gtk.TargetEntry.new(DRAGGED, 0, 0)])
        drag.context = view.drag_begin_with_coordinates(targets, Gdk.DragAction.MOVE, 1, drag.source.press, -1, -1)
        if drag.context is None:
            raise ValueError("the system does not drag")
        self.drag = drag
        name = Gtk.Label(label=drag.tab.get("name") or drag.tab["device"], margin=10)
        name.show()
        Gtk.drag_set_icon_widget(drag.context, name, 20, 20)
        # the system has the button now: to the page it is let go, or the next press would be none to it
        release = drag.source.press.copy()
        release.type = Gdk.EventType.BUTTON_RELEASE
        view.event(release)

    def _over(self, window, x, y):
        """Whether the dragged tab is over this window's bar."""
        bar, slack = window.bar, LINGER if self.drag.over is window else 0
        return bool(bar) and bar["x"] - slack <= x < bar["x"] + bar["width"] + slack and bar["y"] - slack <= y < bar["y"] + bar["height"] + slack

    def _drag_motion(self, window, context, x, y, time):
        if not self.drag:
            return False  # a drag of the page's own
        over = self._over(window, x, y)
        if over and window is not self.drag.source:
            self.drag.over = window
            window.tell(type="over", tab={key: value for key, value in self.drag.tab.items() if key != "poster"}, x=x)
        elif not over:
            self._off(window)
        Gdk.drag_status(context, Gdk.DragAction.MOVE if over else Gdk.DragAction(0), time)
        return True

    def _off(self, window):
        if self.drag.over is window:
            self.drag.over = None
            window.tell(type="leave")

    def _drag_leave(self, window, _context, _time):
        if self.drag:
            window.view.stop_emission_by_name("drag-leave")
            self._off(window)

    def _drag_drop(self, window, context, x, y, time):
        if not self.drag or not self._over(window, x, y):
            return False
        drag, self.drag = self.drag, None
        Gtk.drag_finish(context, True, False, time)
        if window is drag.source:
            drag.answer(False)  # back in its own bar
            return True
        self.leaving = drag
        self.pictures.go(drag.tab, window, False)
        window.tell(type="adopt", tab=drag.tab, x=x, **{"from": drag.source.label})
        window.window.present_with_time(time)
        drag.timeout = GLib.timeout_add_seconds(ADOPT_SECONDS, self._left, False)
        return True

    def _left(self, adopted):
        """The other window has the tab, or did not answer."""
        drag, self.leaving = self.leaving, None
        if adopted:
            GLib.source_remove(drag.timeout)
        elif drag.copy:
            self.pictures.drop(self.pictures.all[drag.tab["picture"]])
        else:
            self.pictures.go(drag.tab, drag.source, True)
        drag.answer(adopted)
        if adopted and drag.alone:
            self.close(drag.source)
        return False

    def _drag_failed(self, window, context, result):
        """Let go where no window of ours took it (which Wayland does not tell from Escape)."""
        if not self.drag or self.drag.context is not context:
            return False
        drag, self.drag = self.drag, None
        away = result != Gtk.DragResult.USER_CANCELLED
        if away:
            at_pointer(drag.source if drag.alone else self._new(drag.tab, drag.source.window.get_size()), drag)
        drag.answer(away)
        return True  # no picture of it flying back

    def _drag_end(self, window, context):
        if self.drag and self.drag.context is context:
            self.drag.answer(False)
            self.drag = None


def at_pointer(window, drag):
    """X11: the window with its tab where the pointer held it. Elsewhere the system places it."""
    display = Gdk.Display.get_default()
    if "X11" in type(display).__name__:
        _, x, y = display.get_default_seat().get_pointer().get_position()
        first = drag.source.first
        window.window.move(int(x - first["x"] - drag.grab[0]), int(y - first["y"] - drag.grab[1]))
