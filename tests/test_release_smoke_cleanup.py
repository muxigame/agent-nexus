"""Verify owned release fixtures clean up even if their subprocess holds the cache lock."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not all(shutil.which(x) for x in ("bash", "setsid", "flock", "ps")),
    reason="Linux process groups and real flock")

ROOT = Path(__file__).resolve().parents[1]


def test_release_cleanup_reaps_only_owned_process_group(tmp_path):
    code = tmp_path / "gateway.py"
    code.write_text(
        "import fcntl, os, pathlib, signal, subprocess, sys, time\n"
        "root=pathlib.Path(sys.argv[1])\n"
        "if len(sys.argv)==2:\n"
        "    subprocess.run([sys.executable,__file__,str(root),'worker'], check=False)\n"
        "else:\n"
        "    signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
        "    with (root/'cache.lock').open('w') as handle:\n"
        "        fcntl.flock(handle,fcntl.LOCK_EX)\n"
        "        (root/'ready').write_text(str(os.getpid()))\n"
        "        time.sleep(30)\n", encoding="utf-8")
    script = r'''
set -euo pipefail
source "$1"
scratch="$2"
other=
cleanup() {
    smoke_stop_group
    if [[ -n "$other" ]]; then kill "$other" 2>/dev/null || true; wait "$other" 2>/dev/null || true; fi
}
trap cleanup EXIT
sleep 30 &
other=$!
smoke_start_group "$3" "$scratch/gateway.py" "$scratch"
owner="$SMOKE_PROCESS_GROUP"
for _ in {1..100}; do [[ ! -e "$scratch/ready" ]] || break; sleep .02; done
worker="$(cat "$scratch/ready")"
test "$(ps -o pgid= -p "$worker" | tr -d ' ')" = "$owner"
if flock -n "$scratch/cache.lock" -c true; then exit 1; fi
smoke_stop_group
flock -n "$scratch/cache.lock" -c true
if kill -0 "$owner" 2>/dev/null; then exit 1; fi
kill -0 "$other"
if smoke_start_group bash -c 'exit 23'; then :; fi
smoke_stop_group
kill -0 "$other"
'''
    subprocess.run(["bash", "-c", script, "bash", str(ROOT / "scripts/owned_smoke_process.sh"),
                    str(tmp_path), sys.executable], check=True, timeout=15)
