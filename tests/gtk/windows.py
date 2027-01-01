#!/usr/bin/python3
"""The Ubuntu launcher's real windows for tests/test_remote_windows_gtk.py, with the commands of
desktop/src-tauri/examples/console_lifecycle.rs: a control file, a status file. Run by the system's Python (gi) in the
desktop of desktop.sh, whose shell says where the windows are and how they look; the pointer is that desktop's own.
Arguments: the console's address, a folder, the control file, the status file. ANX_PICTURE_LIBRARY: the built
libanx_picture.so; ANX_FFMPEG: the folder with FFmpeg's libraries."""
import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ORIGIN, FOLDER, CONTROL, STATUS = sys.argv[1].rstrip("/"), *map(Path, sys.argv[2:5])
HERE = FOLDER / "program"
(HERE / "core/_internal").mkdir(parents=True)
for name, source in (("startup.html", REPO / "desktop/dist/index.html"), ("remote_windows.py", REPO / "packaging/ubuntu/remote_windows.py"),
                     ("libanx_picture.so", os.environ["ANX_PICTURE_LIBRARY"]), ("core/_internal/av.libs", os.environ["ANX_FFMPEG"])):
    (HERE / name).symlink_to(source)
spec = importlib.util.spec_from_file_location("ubuntu_launcher_windows", REPO / "packaging/ubuntu/ubuntu_launcher.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
launcher.HERE, launcher.base_url = HERE, lambda: ORIGIN
sys.path.insert(0, str(HERE))

import gi  # noqa: E402

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

app = launcher.create_desktop_application()
app.start_bootstrap = lambda: None
app.connected = True
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
done = {"id": 0, "error": "", "look": None}


def call(name, path, interface, method, *given):
    """``given``: the arguments' type and then they."""
    return bus.call_sync(name, path, interface, method, GLib.Variant(given[0], given[1:]) if given else None, None, Gio.DBusCallFlags.NONE, 5000, None).unpack()


def shell(script):
    ok, text = call("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell", "Eval", "(s)", script)
    if not ok:
        raise RuntimeError(text)
    return json.loads(text) if text else None


OWN = "global.get_window_actors().map((a) => a.meta_window).filter((w) => w.get_pid() === %d && w.get_window_type() === 0)" \
      ".sort((a, b) => a.get_stable_sequence() - b.get_stable_sequence())" % os.getpid()


def tab_windows():
    return sorted(app.remote_windows.order, key=lambda w: w.number) if app.remote_windows else []


def places():
    """label -> the window's place on the desktop, by the order they were made in."""
    found = shell(OWN + ".map((w) => { const r = w.get_frame_rect(); return [r.x, r.y, r.width, r.height]; })")
    return dict(zip(["main", *(w.label for w in tab_windows())], found))


class Pointer:
    """The pointer of this desktop: real events, over no one's real screen."""

    def __init__(self):
        name = "org.gnome.Mutter.RemoteDesktop"
        path, = call(name, "/org/gnome/Mutter/RemoteDesktop", name, "CreateSession")
        self.say = lambda *said: call(name, path, name + ".Session", *said)
        self.say("Start")
        self.at, self.down = (0, 0), False
        self._move(-9999, -9999)

    def _move(self, dx, dy):
        self.say("NotifyPointerMotionRelative", "(dd)", float(dx), float(dy))

    def to(self, x, y, down):
        self._move(x - self.at[0], y - self.at[1])
        self.at = (x, y)
        if down != self.down:
            self.down = down
            self.say("NotifyPointerButton", "(ib)", 0x110, down)


pointer = None


def act(command):
    global pointer
    action, label = command["action"], command.get("label")
    window = next((w for w in tab_windows() if w.label == label), None)
    if action == "eval":
        (window.view if window else app.view).run_javascript(command["script"], None, None, None)
    elif action == "place":
        at = list(places()).index(label)
        shell(OWN + f"[{at}].move_resize_frame(true, {command['x']}, {command['y']}, {command.get('width', 620)}, {command.get('height', 300)}); 1")
        window.window.present()
    elif action == "pointer":
        pointer = pointer or Pointer()
        pointer.to(command["x"], command["y"], command["down"])
    elif action == "look":
        x, y, width, height = places()[label]
        file = str(FOLDER / "look.png")
        call("org.gnome.Shell", "/org/gnome/Shell/Screenshot", "org.gnome.Shell.Screenshot", "Screenshot", "(bbs)", False, False, file)
        picture = GdkPixbuf.Pixbuf.new_from_file(file)
        data, row, size = picture.get_pixels(), picture.get_rowstride(), picture.get_n_channels()
        spots = ((int(x + px * width), int(y + py * height)) for px, py in command["points"])
        done["look"] = [[*data[sy * row + sx * size:][:3], 255] for sx, sy in spots]
    elif action == "close":
        window.window.close()
    elif action == "exit":
        if app.remote_windows:
            app.remote_windows.close_all()
        app.quit()
    else:
        raise ValueError(f"unknown test command: {action}")


def step():
    try:
        command = json.loads(CONTROL.read_text())
        if command["id"] > done["id"]:
            done["id"] = command["id"]
            try:
                act(command)
            except Exception as error:  # noqa: BLE001 - the test reads it
                done["error"] = repr(error)
    except (OSError, ValueError):
        pass
    return True


def status():
    now, windows = places(), tab_windows()
    for window in windows:  # what its page has to say is in the log
        window.view.get_settings().set_enable_write_console_messages_to_stdout(True)
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps({"last_command": done["id"], "windows": len(windows) + (app.window is not None), "error": done["error"], "look": done["look"],
        "tab_windows": [{"label": w.label, "visible": w.label in now and w.bar is not None, "title": w.window.get_title(), "focused": w.window.is_active(), "lights": None, "scale": 1,
                         **dict(zip(("x", "y", "width", "height"), now.get(w.label, (0, 0, 0, 0))))} for w in windows]}))
    temporary.replace(STATUS)
    return True


app.connect_after("activate", lambda *_: (GLib.timeout_add(20, step), GLib.timeout_add(40, status)))
GLib.timeout_add_seconds(240, app.quit)
app.run([])
