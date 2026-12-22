#!/usr/bin/env bash
# Opt-in sandbox check; not a release workflow or an Android production deployment.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:?Android SDK directory required}}"
ndk="${ANDROID_NDK_HOME:-$sdk/ndk/27.3.13750724}"
arch="${ANX_AUDIO_EMULATOR_ABI:-x86_64}"
image="${ANX_AUDIO_SYSTEM_IMAGE:-system-images;android-35;google_apis;$arch}"
case "$arch" in
  x86_64) target=x86_64-linux-android ;;
  arm64-v8a) target=aarch64-linux-android ;;
  *) echo "Use x86_64 or arm64-v8a system image" >&2; exit 2 ;;
esac
case "$(uname -m):$arch" in
  x86_64:x86_64|aarch64:arm64-v8a|arm64:arm64-v8a) ;;
  *) echo "Run this smoke on a native host for the selected emulator architecture" >&2; exit 2 ;;
esac
test -r /dev/kvm && test -w /dev/kvm || {
  echo "This isolated test requires an already accessible /dev/kvm; no permissions are changed" >&2
  exit 2
}
image_dir="$sdk/${image//;/\/}"
[[ -f "$image_dir/system.img" ]] || { echo "Preinstall $image in the runner SDK" >&2; exit 2; }
grep -Fx "SystemImage.Abi=$arch" "$image_dir/source.properties"
adb="$sdk/platform-tools/adb"
emulator="$sdk/emulator/emulator"
avdmanager="$sdk/cmdline-tools/latest/bin/avdmanager"
[[ -x "$avdmanager" ]] || avdmanager="$(command -v avdmanager)"
compiler="$ndk/toolchains/llvm/prebuilt/linux-x86_64/bin/${target}29-clang"
[[ -x "$compiler" ]] || compiler="$ndk/toolchains/llvm/prebuilt/linux-aarch64/bin/${target}29-clang"
for item in "$adb" "$emulator" "$avdmanager" "$compiler"; do
  [[ -x "$item" ]] || { echo "Required preinstalled tool missing: $item" >&2; exit 2; }
done
for item in ffmpeg setsid python3 timeout; do command -v "$item" >/dev/null; done

lab="$(mktemp -d "${TMPDIR:-/tmp}/anx-android-audio-ci.XXXXXXXX")"
adb_pid= emu_pid=
cleanup() {
  status=$?
  trap - EXIT INT TERM
  for pid in "$emu_pid" "$adb_pid"; do
    [[ -z "$pid" ]] || kill -TERM -- "-$pid" 2>/dev/null || true
  done
  for _ in 1 2 3 4 5; do
    active=false
    for pid in "$emu_pid" "$adb_pid"; do
      if [[ -n "$pid" ]] && kill -0 -- "-$pid" 2>/dev/null; then active=true; fi
    done
    if [[ "$active" == false ]]; then break; fi
    sleep .2
  done
  for pid in "$emu_pid" "$adb_pid"; do
    if [[ -n "$pid" ]]; then
      kill -KILL -- "-$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  if ((status)); then
    # Print only recognized startup diagnostic categories, never raw ADB logs.
    python3 - "$lab" <<'PYLOG' || true
from pathlib import Path
import sys
root = Path(sys.argv[1])
checks = {
    "adb.log": ("listening on specified hostname currently unsupported", "address already in use",
                "cannot bind", "could not install", "permission denied", "failed to start"),
    "emulator.log": ("kvm", "failed to initialize", "no space left on device", "address already in use",
                     "permission denied", "error:"),
}
for name, messages in checks.items():
    try:
        with (root / name).open("rb") as f:
            f.seek(max(0, (root / name).stat().st_size - 8192))
            data = f.read(8192).decode("utf-8", "replace").lower()
    except OSError:
        continue
    print(f"{name} diagnostic categories:", ", ".join(m for m in messages if m in data) or "none recognized")
PYLOG
  fi
  rm -rf -- "$lab"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$lab/home" "$lab/avd" "$lab/guest"
export HOME="$lab/home" ANDROID_USER_HOME="$lab/home" ANDROID_EMULATOR_HOME="$lab/home"
export ANDROID_AVD_HOME="$lab/avd" ANDROID_HOME="$sdk" ANDROID_SDK_ROOT="$sdk"
unset ADB_VENDOR_KEYS ADB_SERVER_SOCKET ANDROID_SDK_HOME ANDROID_ADB_SERVER_PORT ANDROID_ADB_SERVER_ADDRESS ADB_TRACE
console_port="${ANX_AUDIO_CONSOLE_PORT:-5558}"
server_port="${ANX_AUDIO_ADB_SERVER_PORT:-15037}"
python3 - "$console_port" "$server_port" <<'PY'
import socket,sys
console, server = map(int, sys.argv[1:])
assert console % 2 == 0 and 5554 <= console <= 5584 and 1024 <= server <= 65535
assert server not in (console, console + 1, 5037)
sockets = []
for port in (console, console + 1, server):
    sock = socket.socket()
    sock.bind(("127.0.0.1", port))
    sockets.append(sock)
PY
export ANDROID_ADB_SERVER_PORT="$server_port"
timeout 30 "$avdmanager" create avd --name AnxAudioSmoke --package "$image" --path "$lab/avd/AnxAudioSmoke.avd" <<<no
"$compiler" -O2 -Wall -Wextra -Werror -std=c11 -D_FILE_OFFSET_BITS=64 -DANX_AUDIO_SMOKE_TRACE -fPIE -pie \
  -Wl,-z,max-page-size=16384 "$repo/android/native/audio_preview.c" -lmediandk -o "$lab/libanxaudio.so"
for spec in "mp3:libmp3lame" "m4a:aac" "ogg:libvorbis" "opus:libopus"; do
  ext="${spec%:*}"; codec="${spec#*:}"
  ffmpeg -hide_banner -loglevel error -f lavfi -i "sine=frequency=440:duration=3:sample_rate=48000" \
    -ac 1 -c:a "$codec" "$lab/clip.$ext"
done

# ADB's listener accepts an empty hostname or "localhost", not a numeric IPv4
# hostname in -L. -P selects the default loopback listener on our private port.
ulimit -c 0
setsid "$adb" -P "$server_port" nodaemon server >"$lab/adb.log" 2>&1 & adb_pid=$!
timeout 15 python3 - "$server_port" "$adb_pid" <<'PY'
import os, socket, sys, time
port, pid = map(int, sys.argv[1:])
until = time.monotonic() + 10
while time.monotonic() < until:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise SystemExit("Private ADB process exited before readiness")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=.5) as sock:
            sock.sendall(b"000chost:version")
            with sock.makefile("rb") as protocol:
                if protocol.read(4) == b"OKAY" and protocol.read(4) == b"0004":
                    version = protocol.read(4)
                    if len(version) == 4 and int(version, 16) > 0:
                        break
    except (OSError, ValueError):
        pass
    time.sleep(.2)
else:
    raise SystemExit("Private ADB server did not complete its loopback version handshake")
PY
kill -0 "$adb_pid"
setsid "$emulator" -avd AnxAudioSmoke -port "$console_port" -datadir "$lab/guest" \
  -no-window -no-audio -no-metrics -no-snapshot -read-only -no-boot-anim -gpu swiftshader_indirect \
  -camera-front none -camera-back none -qemu -net none >"$lab/emulator.log" 2>&1 & emu_pid=$!
serial="emulator-$console_port"
guest="/data/local/tmp/${lab##*/}"
device() { timeout 20 "$adb" -P "$server_port" -s "$serial" "$@"; }
timeout 150 bash -c 'until [ "$(timeout 3 "$1" -P "$2" -s "$3" shell getprop sys.boot_completed 2>/dev/null | tr -d "\r")" = 1 ]; do sleep 2; done' _ "$adb" "$server_port" "$serial"
[[ "$(device shell getprop ro.product.cpu.abi | tr -d '\r')" == "$arch" ]]
device shell "mkdir -m 700 '$guest'"
device push "$lab/libanxaudio.so" "$guest/"
device shell "chmod 700 '$guest/libanxaudio.so'"
failures=0
for spec in mp3:1 m4a:2 ogg:3 opus:3; do
  ext="${spec%:*}"; kind="${spec#*:}"
  device push "$lab/clip.$ext" "$guest/"
  if [[ "$ext" == mp3 ]]; then
    # A one-off contrast with the old invocation: Android mksh may mark a
    # separately assigned FD >2 close-on-exec. This never counts as the codec result.
    old_rc=0
    device shell -T "exec 3<'$guest/clip.mp3' || exit 91; exec '$guest/libanxaudio.so' 3 1 8000 16000 >'$guest/old-fd-probe'"       >/dev/null 2>"$lab/old-fd-probe.trace" || old_rc=$?
    printf 'legacy_fd3_probe_exit=%d\n' "$old_rc"
    LC_ALL=C grep -Ex 'ANX_AUDIO_INPUT_REJECT stage=[1-4] errno=[0-9]{1,4}' "$lab/old-fd-probe.trace" || true
  fi
  spans=(preview:8000 tail:44000)
  if [[ "$ext" == m4a ]]; then spans+=(origin:0); fi
  for span in "${spans[@]}"; do
    label="${span%:*}"; start="${span#*:}"
    # shell v2 checks the worker's exit status. Keep binary PCM separate from
    # codec/linker stderr and retrieve it with the ADB file-transfer protocol.
    if device shell -T "exec '$guest/libanxaudio.so' 0 '$kind' '$start' 16000 <'$guest/clip.$ext' >'$guest/$ext.$label'" > /dev/null 2>"$lab/$ext.$label.trace"; then
      device pull "$guest/$ext.$label" "$lab/$ext.$label"
    else
      rc=$?
      printf '%s %s: remote command exit=%d\n' "$ext" "$label" "$rc"
      failures=1
    fi
    LC_ALL=C grep -Ex 'ANX_AUDIO_TRACE( [a-z_]+=-?[0-9]{1,16}){1,16}|ANX_AUDIO_INIT( [a-z_]+=-?[0-9]{1,16}){1,8}|ANX_AUDIO_INPUT_REJECT stage=[1-4] errno=[0-9]{1,4}' "$lab/$ext.$label.trace" | head -2 || true
  done
done
printf 'bad' >"$lab/bad.mp3"
device push "$lab/bad.mp3" "$guest/"
expect_refusal() {
  local label="$1" file="$2" kind="$3" start="$4" stage="$5" rc=0
  device shell -T "exec '$guest/libanxaudio.so' 0 '$kind' '$start' 16000 <'$guest/$file' >'$guest/$label.output'"     >/dev/null 2>"$lab/$label.trace" || rc=$?
  if [[ "$rc" != 2 ]] || ! grep -Fxq "ANX_AUDIO_INPUT_REJECT stage=$stage errno=0" "$lab/$label.trace"; then
    printf '%s: expected worker rejection stage=%s (exit=%d)\n' "$label" "$stage" "$rc" >&2
    return 1
  fi
  device shell -T "test -f '$guest/$label.output' && test ! -s '$guest/$label.output'"
}
expect_refusal bad bad.mp3 1 0 4
expect_refusal spoof clip.mp3 2 0 4
expect_refusal seek clip.mp3 1 1920001 1
device shell -T "truncate -s 8388609 '$guest/large.mp3'"
expect_refusal large large.mp3 1 0 3
python3 - "$lab" <<'PY'
from pathlib import Path
import struct, sys
root = Path(sys.argv[1])
errors = []
for ext in ("mp3", "m4a", "ogg", "opus"):
    p, t = (root / (ext + "." + span) for span in ("preview", "tail"))
    preview = p.read_bytes() if p.is_file() else b""
    tail = t.read_bytes() if t.is_file() else b""
    samples = tuple(v for (v,) in struct.iter_unpack("<h", preview[1:])) if len(preview) % 2 else ()
    crossings = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
    peak = max(samples, default=0)
    head = samples[:1600]
    head_crossings = sum(a < 0 <= b for a, b in zip(head, head[1:]))
    print(f"{ext}: preview_bytes={len(preview)} preview_more={preview[0] if preview else None} "
          f"tail_bytes={len(tail)} tail_more={tail[0] if tail else None} peak={peak} rising_crossings={crossings} first_100ms_crossings={head_crossings}", flush=True)
    if len(preview) != 32001 or preview[0] != 1:
        errors.append(f"{ext}: wrong preview size / more bit")
    if not (3001 <= len(tail) < 16001 and len(tail) % 2 and tail[0] == 0):
        errors.append(f"{ext}: wrong EOF framing")
    if not (420 < crossings < 460 and peak > 1000 and 35 <= head_crossings <= 47):
        errors.append(f"{ext}: expected real 440 Hz audio")
initial = root / "m4a.origin"
origin = initial.read_bytes() if initial.is_file() else b""
samples = tuple(v for (v,) in struct.iter_unpack("<h", origin[1:])) if len(origin) % 2 else ()
crossings = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
peak = max(samples, default=0)
print(f"m4a origin: bytes={len(origin)} more={origin[0] if origin else None} peak={peak} crossings={crossings}", flush=True)
if len(origin) != 32001 or origin[0] != 1 or not (420 < crossings < 460 and peak > 1000):
    errors.append("m4a: gapless AAC origin did not produce expected 440 Hz audio")
if errors:
    raise SystemExit("\n".join(errors))
PY
device shell "rm -rf -- '$guest'"
(( failures == 0 ))
echo "System-codec Android $arch smoke PASS (4 synthetic formats and refusal boundaries)"
