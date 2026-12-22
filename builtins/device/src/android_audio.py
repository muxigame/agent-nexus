
"""Android-only access to the APK's bounded, system-codec audio worker."""

from __future__ import annotations

import math
import os
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RATE = 16_000
MAX_INPUT = 8 * 1024 * 1024
MAX_SECONDS = 8
MAX_START = 120
TOOL_TIMEOUT = 7
WORKER = "libanxaudio.so"
FORMATS = {".mp3": 1, ".m4a": 2, ".ogg": 3, ".opus": 3}


class AndroidAudioError(ValueError):
    pass


def _paths() -> tuple[Path, Path]:
    # Both paths are supplied by Runtime.java at APK launch, never by the tool caller.
    native, temporary = os.environ.get("ANX_ANDROID_NATIVE_LIBS"), os.environ.get("TMPDIR")
    if sys.platform != "android" or not native or not temporary:
        raise AndroidAudioError("Android audio decoder unavailable")
    if not Path(native).is_absolute() or not Path(temporary).is_absolute():
        raise AndroidAudioError("Android audio decoder unavailable")
    exe, cache = Path(native) / WORKER, Path(temporary)
    if exe.is_symlink() or not exe.is_file() or not cache.is_dir():
        raise AndroidAudioError("Android audio decoder unavailable")
    return exe, cache


def _bounds(suffix: str, start: float, seconds: float) -> tuple[int, int, int]:
    kind = FORMATS.get(suffix)
    if (kind is None or type(start) not in (int, float) or type(seconds) not in (int, float)
            or not 0 <= start <= MAX_START or not 0 < seconds <= MAX_SECONDS
            or not math.isfinite(start) or not math.isfinite(seconds)):
        raise AndroidAudioError("Unsupported Android audio format or preview window")
    return kind, round(start * RATE), max(1, round(seconds * RATE))


def _parse(data: bytes, samples: int) -> tuple[bytes, bool]:
    pcm = data[1:]
    if data[:1] not in (b"\x00", b"\x01") or not pcm or len(pcm) % 2 or len(pcm) > 2 * samples:
        raise AndroidAudioError("Android audio could not be decoded")
    if data[:1] == b"\x01" and len(pcm) != 2 * samples:
        raise AndroidAudioError("Android audio could not be decoded")
    return pcm, data[:1] == b"\x01"


def _run(exe: Path, cache: Path, source: int, kind: int, offset: int, samples: int) -> bytes:
    limit = 1 + 2 * samples
    deadline = time.monotonic() + TOOL_TIMEOUT
    with subprocess.Popen(
        [str(exe), str(source), str(kind), str(offset), str(samples)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        pass_fds=(source,), close_fds=True, cwd=cache, env={"PATH": "/system/bin"},
    ) as child:
        try:
            out = bytearray()
            with selectors.DefaultSelector() as ready:
                assert child.stdout is not None
                ready.register(child.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not ready.select(left):
                        raise subprocess.TimeoutExpired(child.args, TOOL_TIMEOUT)
                    chunk = os.read(child.stdout.fileno(), min(8192, limit + 1 - len(out)))
                    if not chunk:
                        break
                    out.extend(chunk)
                    if len(out) > limit:
                        raise AndroidAudioError("Android audio decoder exceeded the preview limit")
            if child.wait(timeout=max(0, deadline - time.monotonic())):
                raise AndroidAudioError("Android audio could not be decoded")
            return bytes(out)
        finally:
            if child.poll() is None:
                child.kill()  # Only this bounded job, never the Android service or its codec provider.


def decode_pcm(data: bytes, suffix: str, start: float, seconds: float) -> tuple[bytes, bool]:
    """Decode checked content to mono s16le/16kHz, with at most one worker per APK."""
    if type(data) is not bytes or not data or len(data) > MAX_INPUT:
        raise AndroidAudioError("Unsupported Android audio input size")
    kind, offset, samples = _bounds(suffix, start, seconds)
    exe, cache = _paths()
    import fcntl  # Android/Linux only; this module is safe to collect on desktop.

    fd = None
    try:
        # An empty, app-private lock coordinates device plugin processes.
        # Keep the inode across operations so no two parents lock different files.
        fd = os.open(cache / ".anx-audio-preview.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        lock = os.fstat(fd)
        if not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.getuid() or lock.st_nlink != 1:
            raise AndroidAudioError("Android audio decoder unavailable")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AndroidAudioError("Android audio decoder busy") from None
        with tempfile.TemporaryFile(dir=cache) as encoded:
            encoded.write(data)
            encoded.flush()
            encoded.seek(0)
            # Reopen the process-owned descriptor read-only; never pass a user path or credential.
            source = os.open(f"/proc/self/fd/{encoded.fileno()}", os.O_RDONLY | os.O_CLOEXEC)
            try:
                result = _run(exe, cache, source, kind, offset, samples)
            finally:
                os.close(source)
        return _parse(result, samples)
    except subprocess.TimeoutExpired:
        raise AndroidAudioError("Android audio preview timed out") from None
    except OSError:
        raise AndroidAudioError("Android audio could not be decoded") from None
    finally:
        if fd is not None:
            os.close(fd)
