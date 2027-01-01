#!/bin/bash
# desktop.sh <folder> <command...>: run it in a GNOME desktop of its own that no screen shows (gnome-shell --headless,
# 42 or newer; SIZE, 1600x1000). It has its own buses and folders: nothing of the user's session or the system's
# services is reached. Its shell answers org.gnome.Shell.Eval, for the windows' places (windows.py).
set -u
here=$1; shift
mkdir -p "$here"/{run,home,config,cache,services,share/gnome-shell/{modes,extensions/anx-test@local}}
chmod 700 "$here/run"
while read -r name; do case $name in PATH|LANG|LC_*|TERM|ANX_*|GDK_BACKEND|LIBGL_*|SIZE|PYTHON*) ;; *) unset "$name" 2>/dev/null ;; esac; done < <(compgen -e)
export HOME=$here/home XDG_CONFIG_HOME=$here/config XDG_DATA_HOME=$here/share XDG_CACHE_HOME=$here/cache XDG_RUNTIME_DIR=$here/run \
  XDG_DATA_DIRS=$here/share:/usr/share XDG_CURRENT_DESKTOP=GNOME GSETTINGS_BACKEND=memory GIO_USE_VFS=local NO_AT_BRIDGE=1
export XWAYLAND_NO_GLAMOR=1  # it ends at the first window of a program that draws with NVIDIA's driver
share=$here/share/gnome-shell
echo '{"parentMode": "user", "hasOverview": false, "enabledExtensions": ["anx-test@local"]}' > "$share/modes/anx-test.json"
echo '{"uuid": "anx-test@local", "name": "test", "description": "for tests", "shell-version": ["42", "43", "44"], "version": 1}' > "$share/extensions/anx-test@local/metadata.json"
echo 'function init() {} function enable() { global.context.unsafe_mode = true; imports.ui.main.messageTray.bannerBlocked = true; } function disable() {}' > "$share/extensions/anx-test@local/extension.js"
# a bus without services to start
for kind in session system; do
  cat > "$here/$kind.conf" <<C
<busconfig><type>session</type><listen>unix:path=$here/run/$kind</listen><policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>
C
  dbus-daemon --config-file="$here/$kind.conf" --nofork >> "$here/bus.log" 2>&1 &
done
export DBUS_SESSION_BUS_ADDRESS=unix:path=$here/run/session DBUS_SYSTEM_BUS_ADDRESS=unix:path=$here/run/system
trap 'kill $(jobs -p) 2>/dev/null; wait' EXIT
for _ in $(seq 50); do [ -S "$here/run/session" ] && [ -S "$here/run/system" ] && break; sleep .05; done
gnome-shell --headless --wayland --mode=anx-test --wayland-display=anx-test --virtual-monitor "${SIZE:-1600x1000}" > "$here/shell.log" 2>&1 &
for _ in $(seq 100); do grep -q "GNOME Shell started" "$here/shell.log" && break; sleep .1; done
export WAYLAND_DISPLAY=anx-test DISPLAY=:$(grep -ao 'public X11 display :[0-9]*' "$here/shell.log" | grep -o '[0-9]*$')
export XAUTHORITY=$(echo "$here"/run/.mutter-Xwaylandauth.*)
"$@"
