"""The volume of this computer's sound, for a remote desktop's 控制中心 (docs/design.md §22.12)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys

log = logging.getLogger("agent_nexus.desktop")


def volume(level: object = None, muted: object = None) -> dict | None:
    """``{"level": 0..100, "muted": bool}`` after setting what is given. None: no sound output, or one without a volume
    (a screen's over HDMI, mostly). Blocks for up to a second or so."""
    level = max(0, min(100, int(level))) if isinstance(level, (int, float)) and not isinstance(level, bool) else None
    muted = muted if isinstance(muted, bool) else None
    try:
        return {"win32": _windows, "darwin": _mac}.get(sys.platform, _linux)(level, muted)
    except Exception as exc:  # no device, no such tool, a sound server that does not answer
        log.info("remote desktop: no volume here (%s)", exc)
        return None


def _run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=5, check=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, "LC_ALL": "C"}).stdout


def _mac(level: int | None, muted: bool | None) -> dict | None:
    script = [f"set volume output volume {level}"] if level is not None else []
    script += [f"set volume output muted {str(muted).lower()}"] if muted is not None else []
    said = _run("osascript", *(part for line in (*script, "get volume settings") for part in ("-e", line)))
    now = re.search(r"output volume:(\d+).*output muted:(\w+)", said)
    return {"level": int(now[1]), "muted": now[2] == "true"} if now else None


def _linux(level: int | None, muted: bool | None) -> dict | None:
    if shutil.which("wpctl"):  # PipeWire
        sink = "@DEFAULT_AUDIO_SINK@"
        if level is not None:
            _run("wpctl", "set-volume", sink, f"{level}%")
        if muted is not None:
            _run("wpctl", "set-mute", sink, str(int(muted)))
        said = _run("wpctl", "get-volume", sink)
        now = re.search(r"([\d.]+)", said)
        return {"level": round(float(now[1]) * 100), "muted": "MUTED" in said} if now else None
    sink = "@DEFAULT_SINK@"  # PulseAudio, and PipeWire's stand-in for it
    if level is not None:
        _run("pactl", "set-sink-volume", sink, f"{level}%")
    if muted is not None:
        _run("pactl", "set-sink-mute", sink, str(int(muted)))
    now = re.search(r"(\d+)%", _run("pactl", "get-sink-volume", sink))
    return {"level": int(now[1]), "muted": "yes" in _run("pactl", "get-sink-mute", sink)} if now else None


def _windows(level: int | None, muted: bool | None) -> dict | None:
    """IAudioEndpointVolume of the default output."""
    import ctypes
    from ctypes import byref

    from .vnc_dxgi import _call, _check, _guid, _release
    ole32 = ctypes.WinDLL("ole32")
    pointer, number, real = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_float
    opened: list = []

    def made(what: str, call) -> ctypes.c_void_p:
        out = pointer()
        _check(call(byref(out)), what)
        opened.append(out)
        return out

    started = ole32.CoInitializeEx(None, 0) >= 0  # a thread of our own (asyncio.to_thread)
    try:
        devices = made("MMDeviceEnumerator", lambda out: ole32.CoCreateInstance(
            byref(_guid("bcde0395-e52f-467c-8e3d-c4579291692e")), None, 23, byref(_guid("a95664d2-9614-4f35-a746-de8db63617e6")), out))
        device = made("GetDefaultAudioEndpoint", lambda out: _call(devices, 4, (number, number, pointer), 0, 1, out))
        endpoint = made("IAudioEndpointVolume", lambda out: _call(
            device, 3, (pointer, number, pointer, pointer), byref(_guid("5cdf2c82-841e-4546-9722-0cf74078229a")), 23, None, out))
        if level is not None:
            _check(_call(endpoint, 7, (real, pointer), level / 100, None), "SetMasterVolumeLevelScalar")
        if muted is not None:
            _check(_call(endpoint, 14, (ctypes.c_int, pointer), int(muted), None), "SetMute")
        now, quiet = real(), ctypes.c_int()
        _check(_call(endpoint, 9, (pointer,), byref(now)), "GetMasterVolumeLevelScalar")
        _check(_call(endpoint, 15, (pointer,), byref(quiet)), "GetMute")
        return {"level": round(now.value * 100), "muted": bool(quiet.value)}
    finally:
        for one in reversed(opened):
            _release(one)
        if started:
            ole32.CoUninitialize()
