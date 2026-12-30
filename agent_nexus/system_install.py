"""A per-user Windows installation turns itself into the system service (docs/design.md 9.7).

Up to 0.8.77 Agent Nexus could be installed for one user. The update to a later version keeps its own
installer as ``%LOCALAPPDATA%\\AgentNexus\\system-setup.exe``, wherever the data folder is
(desktop/src-tauri/nsis/hooks.nsh). This core starts it through UAC when that disturbs least and is likely
to be answered: nothing is running here, and somebody is using the computer. The prompt is all there is to
see. Declined or left alone, it is not shown again for :data:`ASK_AGAIN_S`, and the per-user installation
goes on running and updating.

The core stays up while the prompt is open. The installer then stops it, moves its data into the service's root
and removes the per-user installation (``--setup-system``, system.rs): nothing here may wait for the installer,
which waits for this process to end.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import p2p_firewall

log = logging.getLogger(__name__)
SETUP = Path("AgentNexus") / "system-setup.exe"
ARGUMENTS = "/S /UPDATE /R"
#: when the prompt was last shown (the file's time)
ASKED_FILE = ".anx/system-setup.asked"
ASK_AGAIN_S = 24 * 3600
#: keyboard or mouse used within this: somebody is there to answer
PRESENT_S = 60


def kept_setup() -> Path | None:
    """The installer to run, when this core is one its user runs and the update left it here."""
    if sys.platform != "win32" or p2p_firewall.system_service():
        return None
    base = os.environ.get("LOCALAPPDATA")
    setup = Path(base) / SETUP if base else None
    return setup if setup and setup.is_file() else None


def asked_lately(root: Path, now: float) -> bool:
    try:
        return 0 <= now - (Path(root) / ASKED_FILE).stat().st_mtime < ASK_AGAIN_S
    except OSError:
        return False


def somebody_there() -> bool:
    """Somebody works at this session: input within :data:`PRESENT_S`, not locked, no full-screen program."""
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    last = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(last)):
        return False
    if (ctypes.windll.kernel32.GetTickCount() - last.dwTime) & 0xFFFFFFFF > PRESENT_S * 1000:
        return False
    state = ctypes.c_int()
    QUNS_ACCEPTS_NOTIFICATIONS, QUNS_QUIET_TIME = 5, 6
    return (ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0
            and state.value in (QUNS_ACCEPTS_NOTIFICATIONS, QUNS_QUIET_TIME))


async def offer(root: Path, *, wall: Callable[[], float] = time.time, present: Callable[[], bool] = somebody_there,
                run: Callable = p2p_firewall.run_elevated) -> bool:
    """One look, by the update loop while the device is idle; whether the prompt was shown."""
    setup = kept_setup()
    if setup is None or asked_lately(root, wall()) or not present():
        return False
    asked = Path(root) / ASKED_FILE
    asked.parent.mkdir(parents=True, exist_ok=True)
    asked.touch()
    log.info("system install: asking for administrator rights")

    def ask() -> None:
        started = run(setup, ARGUMENTS, timeout_s=0, foreground=True)
        log.info("system install: %s", "not granted" if started is None else "the installer runs")

    # A daemon thread, not an executor's: the interpreter does not wait for it when this core is told to stop.
    prompt = threading.Thread(target=ask, name="system-install", daemon=True)
    prompt.start()
    while prompt.is_alive():
        await asyncio.sleep(0.2)
    return True
