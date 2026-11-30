"""Drives the real Ubuntu launcher window (GTK 3 + WebKitGTK 4.1) with synthetic key events and prints what happened
as JSON. Run by tests/test_window_bar.py (test_ubuntu_keys_in_the_real_window) with a system Python that has gi,
under a display (xvfb-run). Arguments: the console's URL, a scratch directory.

The keys go through the launcher's own key_press (the page first, then GTK's accelerators), so this checks what the
source-level tests cannot: which keys WebKitGTK hands back to the window (docs/design.md §9.9)."""
import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONSOLE, SCRATCH = sys.argv[1], Path(sys.argv[2])
(SCRATCH / "root").mkdir(parents=True, exist_ok=True)
os.environ["ANX_ROOT"] = str(SCRATCH / "root")
os.environ["XDG_CONFIG_HOME"] = str(SCRATCH / "config")
os.environ["XDG_DATA_HOME"] = str(SCRATCH / "data")  # WebKit's website data (localStorage) too
os.environ["XDG_CACHE_HOME"] = str(SCRATCH / "cache")
spec = importlib.util.spec_from_file_location("ubuntu_launcher_keys", REPO / "packaging/ubuntu/ubuntu_launcher.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
launcher.HERE = SCRATCH
(SCRATCH / "startup.html").write_text((REPO / "desktop/dist/index.html").read_text(encoding="utf-8"), encoding="utf-8")
launcher.base_url = lambda: CONSOLE

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

app = launcher.create_desktop_application()
app.start_bootstrap = lambda: None
results, commands = {}, []
_command = app.command
app.command = lambda name: (commands.append(name), _command(name))[1]
CTRL, ALT = Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.MOD1_MASK


def later(ms, fn):
    GLib.timeout_add(ms, lambda: (fn(), False)[1])


def js(script, key=None):
    def done(view, result):
        try:
            value = view.run_javascript_finish(result).get_js_value().to_string()
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            value = "ERR " + str(exc)
        if key:
            results[key] = value
    app.view.run_javascript(script, None, done)


def key(keyval, state=0):
    """A key press and release as the X server would deliver them (Gdk.Event.put: the window's own key handling)."""
    display = Gdk.Display.get_default()
    found, entries = Gdk.Keymap.get_for_display(display).get_entries_for_keyval(keyval)
    for kind in (Gdk.EventType.KEY_PRESS, Gdk.EventType.KEY_RELEASE):
        event = Gdk.Event.new(kind)
        event.key.window = app.window.get_window()
        event.key.send_event = 0
        event.key.keyval = keyval
        event.key.state = state
        event.key.time = Gtk.get_current_event_time()
        if found and entries:
            event.key.hardware_keycode = entries[0].keycode
            event.key.group = entries[0].group
        event.set_device(display.get_default_seat().get_keyboard())
        event.put()


SIDEBAR = "String(document.documentElement.dataset.sidebar)"
PROBE = """(function () {
  var old = document.querySelector('#anx-probe'); if (old) old.remove();
  var box = document.createElement('div'); box.id = 'anx-probe';
  var field = document.createElement('textarea'); field.id = 'anx-field'; field.value = 'one two';
  var term = document.createElement('div'); term.className = 'xterm';
  var keys = document.createElement('textarea'); keys.id = 'anx-term'; term.append(keys);
  window.__termKeys = [];
  keys.addEventListener('keydown', function (e) { if (e.ctrlKey) { e.preventDefault(); window.__termKeys.push(e.key); } });
  box.append(field, term); document.body.prepend(box); return 1;
})()"""


def step_console():
    app.connected = True
    app.show_console(CONSOLE)
    later(4000, step_history)


def step_history():
    js("location.hash = '#/settings'; 1")
    later(700, lambda: js("location.hash = '#/plugins'; 1"))
    later(1500, step_probe)


def step_probe():
    app.view.grab_focus()
    js(PROBE)
    js("document.querySelector('#anx-field').focus(); document.querySelector('#anx-field').setSelectionRange(7, 7); 1")
    js(SIDEBAR, "sidebar_before")
    later(500, lambda: (key(Gdk.KEY_b, CTRL), later(900, step_terminal)))


def step_terminal():
    js(SIDEBAR, "sidebar_after_ctrl_b_in_text_field")
    js("document.querySelector('#anx-term').focus(); 1")
    later(400, lambda: (key(Gdk.KEY_b, CTRL), later(900, step_alt_in_field)))


def step_alt_in_field():
    js(SIDEBAR + " + ' ' + window.__termKeys.join(',')", "after_ctrl_b_in_terminal")
    js("document.querySelector('#anx-field').focus(); 1")
    later(400, lambda: (key(Gdk.KEY_Left, ALT), later(900, step_alt_in_body)))


def step_alt_in_body():
    js("location.hash", "hash_after_alt_left_in_text_field")
    js("document.querySelector('#anx-probe').remove(); document.activeElement && document.activeElement.blur(); "
       "document.activeElement.tagName", "focus_for_alt_left")
    later(400, lambda: (key(Gdk.KEY_Left, ALT), later(1200, step_forward)))


def step_forward():
    js("location.hash", "hash_after_alt_left_in_body")
    later(300, lambda: (key(Gdk.KEY_Right, ALT), later(1200, step_done)))


def step_done():
    js("location.hash", "hash_after_alt_right_in_body")
    later(400, finish)


def finish():
    results["commands"] = commands
    print("RESULT " + json.dumps(results, ensure_ascii=False), flush=True)
    app.closing = True
    app.quit()


GLib.timeout_add(1500, lambda: (step_console(), False)[1])
GLib.timeout_add(45000, lambda: (finish(), False)[1])
app.run([sys.argv[0]])
