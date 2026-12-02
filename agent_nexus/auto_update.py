"""Automatic updates of the client (``desktop.update.mode``: ``auto`` / ``notify`` / ``off``).

* ``auto`` (the default everywhere): check 2 minutes after start and every 5 minutes, and
  install what is found -- the Windows app through its updater (``agent-nexus.exe
  --check-update`` / ``--apply-update``, a silent installer: no window), the Ubuntu package
  with apt (as root, or with passwordless sudo; never a password prompt), the Android app by
  downloading the APK and offering it to the system installer (Android always asks the user).
* ``notify``: the settings page shows the update, installing is a click.
* ``off``: no checks.

An update the automatic round finds waits while the device is in use -- an agent chat turn, a
connected remote desktop or terminal, a file transfer or copy job -- until nothing has been busy
for two minutes, at most 24 hours of wall-clock time, kept across restarts (then a toast, and the
install five minutes later). Installing by hand is never postponed. See "忙时推迟" below and docs/design.md §9.4.

The default used to be ``notify`` on a desktop. Devices of one network must run versions that
understand each other (P2P, file transfer), and a desktop nobody clicks on fell behind for days.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

from . import desktop, linux_update, paths

log = logging.getLogger(__name__)
MODES = ("auto", "notify", "off")
FIRST_CHECK_S = 120
INTERVAL_S = 5 * 60


def headless() -> bool:
    return sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _config(root: Path) -> dict:
    try:
        data = json.loads(paths.config_path(Path(root)).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mode(root: Path) -> str:
    value = (((_config(root).get("desktop") or {}).get("update") or {}).get("mode"))
    if value in MODES:
        return value
    return "auto"


def set_mode(root: Path, value: str) -> str:
    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    data = _config(root)
    section = data.setdefault("desktop", {}) if isinstance(data.get("desktop", {}), dict) else {}
    data["desktop"] = section
    update = section.setdefault("update", {}) if isinstance(section.get("update", {}), dict) else {}
    section["update"] = update
    update["mode"] = value
    target = paths.write_path(Path(root))
    temporary = target.with_suffix(".json.update.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)
    return value


async def check_once(root: Path) -> dict:
    """Look for an update; ``{"result": "available", "version", "via"}`` when there is one."""
    if desktop.desktop_app() is not None:
        before = desktop.read_update(root).get("checked_at")
        if not await asyncio.to_thread(desktop.run_verb, "--check-update"):
            return {"result": "no-app"}
        for _ in range(60):
            await asyncio.sleep(2)
            state = desktop.read_update(root)
            if state.get("checked_at") != before:
                break
        state = desktop.read_update(root)
        if not state.get("available"):
            return {"result": "current"}
        return {"result": "available", "version": state.get("version"), "via": "app"}
    if linux_update.supported():
        found = await asyncio.to_thread(linux_update.check, root)
        if not found.get("available"):
            return {"result": "current" if not found.get("error") else "error", "error": found.get("error")}
        return {"result": "available", "version": found.get("version"), "via": "package"}
    return {"result": "unsupported"}


async def apply_once(root: Path, via: str) -> dict:
    """Install what :func:`check_once` found (``via``: ``app`` or ``package``)."""
    if via == "app":
        version = desktop.read_update(root).get("version")
        await asyncio.to_thread(desktop.run_verb, "--apply-update")
        return {"result": "installing", "version": version}
    result = await asyncio.to_thread(linux_update.apply, root, unattended=True)
    if result.get("prompted"):  # Android: downloaded; the app asks the user to install it
        return {"result": "prompted", **result}
    if result.get("deferred"):  # Android on a metered network: download later, on Wi-Fi
        return {"result": "deferred", **result}
    return {"result": "installed" if result.get("installed") else "needs-root", **result}


async def run_once(root: Path) -> dict:
    """One automatic check-and-install, without the busy check; what happened, for the log and the tests."""
    found = await check_once(root)
    if found["result"] != "available":
        return found
    return await apply_once(root, found["via"])


# -- postponing an update while the device is in use (docs/design.md §9.4 "忙时推迟") --
#
# Installing restarts the manager: agent chats, remote desktops and terminals, copy jobs all drop.
# An update found by the automatic round therefore waits until the device has been idle (nothing
# busy) for IDLE_S, sampling every TICK_S. After MAX_DEFER_S of waiting the owner is told (toast)
# and it installs at the first idle sample, or WARN_S after the notice at the latest. Installing
# by hand (立即更新 / 更新到 vX, the tray) never waits.
#
# The start of the wait is wall-clock time kept in DEFERRAL_FILE (with the version it updates
# from), so a restart of the manager, a logoff or a night of sleep does not start the 24 hours
# again; the idle window and the warning use the monotonic clock. While waiting, the round keeps
# checking every INTERVAL_S, so a newer release found meanwhile is the one installed.

#: how often the busy sources are sampled (and a pending update reconsidered)
TICK_S = 60
#: an update waits for this long without anything busy
IDLE_S = 120
#: the longest an update waits for the device to be idle
MAX_DEFER_S = 24 * 3600
#: after that, the notice comes this long before installing anyway
WARN_S = 5 * 60
#: an agent run whose last turn activity is this recent still counts as a conversation in progress
AGENT_RECENT_S = 5 * 60
#: a terminal read within this long has a viewer (the console long-polls every 20-25 s)
TERMINAL_VIEWER_S = 90
#: a file chunk served (relayed or direct) within this long: a transfer is under way
TRANSFER_RECENT_S = 60
#: when the current wait started (wall clock), across restarts of the manager
DEFERRAL_FILE = Path(".anx") / "update-deferral.json"

BUSY_AGENT = "Agent 对话进行中"
BUSY_DESKTOP = "远程桌面已连接"
BUSY_TERMINAL = "远程终端已连接"
BUSY_FILES = "文件传输进行中"
BUSY_COPY = "文件复制进行中"


def busy_reasons(*, agents=None, remote=None, terminals=None, copies=None, share=None,
                 transfers: Callable[[], int] | None = None, now: float | None = None) -> list[str]:
    """What keeps this device busy right now, as short labels for the console; [] when idle.

    * ``agents`` (agents.hub.AgentHub): a run with a turn in progress (``busy``: the CLI working or
      the next turn settling), waiting for an approval, or whose last turn activity is within
      :data:`AGENT_RECENT_S` (the owner is reading the answer and typing the next message);
    * ``remote`` (remote_hub.RemoteHub): connected remote desktop, terminal and file sessions
      (``active``; streams this device only relays for others do not count);
    * ``terminals`` (terminal.Terminals): a terminal someone read from in the last
      :data:`TERMINAL_VIEWER_S` (the console's own terminal page, or one through the gateway);
    * ``copies`` (file_copy_device.CopyJobs): a running copy job;
    * ``share`` (file_share.FileShare): another device reading or uploading a file here, through
      the gateway relay or P2P -- a chunk within :data:`TRANSFER_RECENT_S`;
    * ``transfers``: how many downloads / uploads this console has running to another device
      (``/api/remote/devices/{id}/files/download|upload``, either route).

    Each source is read defensively: one that fails counts as idle."""
    now = time.monotonic() if now is None else now
    reasons: list[str] = []

    def add(label: str) -> None:
        if label not in reasons:
            reasons.append(label)

    try:
        runs = getattr(getattr(agents, "runs", None), "runs", None) or {}
        for run in list(runs.values()):
            approvals = len(getattr(run, "approvals", None) or {})
            with contextlib.suppress(Exception):
                approvals += len(run.adapter.pending_approvals())
            if getattr(run, "busy", False) or approvals or now - float(getattr(run, "active", 0) or 0) < AGENT_RECENT_S:
                add(BUSY_AGENT)
                break
    except Exception:
        pass
    try:
        active = dict(getattr(remote, "active", None) or {})
        if active.get("desktop"):
            add(BUSY_DESKTOP)
        if active.get("terminal"):
            add(BUSY_TERMINAL)
        if active.get("files"):
            add(BUSY_FILES)
    except Exception:
        pass
    try:
        for session in list((getattr(terminals, "sessions", None) or {}).values()):
            if getattr(session, "exited", False):
                continue
            if getattr(session, "readers", None) or now - float(getattr(session, "touched", 0) or 0) < TERMINAL_VIEWER_S:
                add(BUSY_TERMINAL)
                break
    except Exception:
        pass
    try:
        if copies is not None and copies.running():
            add(BUSY_COPY)
    except Exception:
        pass
    try:
        if share is not None:
            recent = now - float(getattr(share, "read_at", 0) or 0) < TRANSFER_RECENT_S
            for upload in list((getattr(share, "uploads", None) or {}).values()):
                recent = recent or now - float(getattr(upload, "touched", 0) or 0) < TRANSFER_RECENT_S
            if recent:
                add(BUSY_FILES)
    except Exception:
        pass
    try:
        if transfers is not None and transfers():
            add(BUSY_FILES)
    except Exception:
        pass
    return reasons


def _sample(busy: Callable[[], object] | None) -> list[str]:
    """The busy callable's answer as labels: a list of them, or a bool (older callers)."""
    if busy is None:
        return []
    try:
        value = busy()
    except Exception:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if item]
    return ["忙"] if value else []


def decide(now: float, *, busy: bool, waited: float, idle_since: float | None,
           warned_at: float | None) -> str:
    """What to do with a pending update: ``apply``, ``wait`` or ``warn`` (notify, then wait).

    ``waited``: wall-clock seconds since the update was first held back; ``now``, ``idle_since``
    and ``warned_at`` on the monotonic clock. Idle for :data:`IDLE_S`: install. Waited
    :data:`MAX_DEFER_S`: install at the first idle sample; still busy, ``warn`` once and install
    :data:`WARN_S` later regardless."""
    if not busy and idle_since is not None and now - idle_since >= IDLE_S:
        return "apply"
    if waited < MAX_DEFER_S:
        return "wait"
    if not busy:
        return "apply"
    if warned_at is None:
        return "warn"
    return "apply" if now - warned_at >= WARN_S else "wait"


def _load_since(root: Path | None) -> float | None:
    """The persisted start of the wait, if it was recorded by this very version (an older record
    is from before an install: that wait is over)."""
    if root is None:
        return None
    from . import __version__
    try:
        data = json.loads((Path(root) / DEFERRAL_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("from") != __version__:
        return None
    since = data.get("since")
    return float(since) if isinstance(since, (int, float)) and not isinstance(since, bool) else None


def _save_since(root: Path | None, since: float, version: str | None) -> None:
    if root is None:
        return
    from . import __version__
    target = Path(root) / DEFERRAL_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps({"from": __version__, "version": version, "since": since}) + "\n",
                             encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        log.info("auto update: the start of the wait not saved: %s", exc)


def _drop_since(root: Path | None) -> None:
    if root is None:
        return
    with contextlib.suppress(OSError):
        (Path(root) / DEFERRAL_FILE).unlink(missing_ok=True)


class Deferral:
    """The automatic round's state, for ``GET /api/app/update`` (``deferral``).

    ``pending_wall`` (wall clock, also in :data:`DEFERRAL_FILE`) is when the wait began; ``release``
    forgets the update here but keeps that start on disk, ``clear`` drops both (no update any more)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 root: Path | None = None) -> None:
        self.clock, self.wall, self.root = clock, wall, root
        self.reasons: list[str] = []
        self.idle_since: float | None = clock()
        self.version: str | None = None
        self.via: str | None = None
        self.pending_wall: float | None = None
        self.warned_at: float | None = None
        #: when the next check is due (monotonic)
        self.next_check: float = clock() + FIRST_CHECK_S
        #: the owner is installing by hand (:func:`by_hand`) / the round is installing
        self.manual = 0
        self.applying = False

    @property
    def pending(self) -> bool:
        return self.pending_wall is not None

    def sample(self, reasons: list[str]) -> None:
        self.reasons = list(reasons)
        if reasons:
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = self.clock()

    def hold(self, version: str | None, via: str) -> None:
        """An update is waiting; a newer one found meanwhile replaces it, the wait goes on."""
        if self.pending_wall is None:
            self.pending_wall = _load_since(self.root)
            if self.pending_wall is None:
                self.pending_wall = self.wall()
                self.warned_at = None
        if self.version != version:
            if self.version is not None:
                log.info("auto update: %s found while %s was waiting; installing that one", version, self.version)
            _save_since(self.root, self.pending_wall, version)
        self.version, self.via = version, via

    def waited(self) -> float:
        return 0.0 if self.pending_wall is None else self.wall() - self.pending_wall

    def release(self) -> None:
        self.version = self.via = None
        self.pending_wall = self.warned_at = None

    def clear(self) -> None:
        self.release()
        _drop_since(self.root)

    def view(self) -> dict:
        if self.pending_wall is None:
            return {"deferred": False, "busy": list(self.reasons), "installing": self.applying}
        now = self.clock()
        out = {"deferred": True, "version": self.version, "busy": list(self.reasons),
               "since": self.pending_wall, "deadline": self.pending_wall + MAX_DEFER_S,
               "installing": self.applying}
        if self.warned_at is not None:
            out["install_at"] = time.time() + max(0.0, WARN_S - (now - self.warned_at))
        elif not self.reasons and self.idle_since is not None:
            out["install_at"] = time.time() + max(0.0, IDLE_S - (now - self.idle_since))
        return out


_deferrals: dict[Path, Deferral] = {}


def deferral_status(root: Path) -> dict:
    """The pending automatic install, if any (``deferred``, ``version``, ``busy`` labels, ``since``,
    ``deadline`` / ``install_at`` as epoch seconds, ``installing``)."""
    current = _deferrals.get(Path(root))
    return current.view() if current is not None else {"deferred": False, "busy": [], "installing": False}


def forget(root: Path) -> None:
    """The owner installs by hand: no automatic install is pending here any more, and the round
    leaves it alone for a check interval. The start of the wait stays on disk, so a failed or
    cancelled manual install does not start the 24 hours again."""
    current = _deferrals.get(Path(root))
    if current is not None:
        current.release()
        current.next_check = max(current.next_check, current.clock() + INTERVAL_S)


def installing(root: Path) -> bool:
    """The automatic round is running the installer right now."""
    current = _deferrals.get(Path(root))
    return bool(current is not None and current.applying)


@contextlib.contextmanager
def by_hand(root: Path):
    """Around the owner's manual install: the automatic round does not check or install meanwhile."""
    current = _deferrals.get(Path(root))
    forget(root)
    if current is None:
        yield
        return
    current.manual += 1
    try:
        yield
    finally:
        current.manual -= 1
        current.next_check = max(current.next_check, current.clock() + INTERVAL_S)


def _log_outcome(outcome: dict) -> None:
    if outcome["result"] == "prompted":
        log.info("auto update: %s downloaded, waiting for the user to install it", outcome.get("version"))
    elif outcome["result"] == "deferred":
        log.info("auto update: %s available, waiting for an unmetered network", outcome.get("version"))
    elif outcome["result"] in ("installing", "installed"):
        log.warning("auto update: installing %s", outcome.get("version"))
    elif outcome["result"] in ("error", "needs-root"):
        log.warning("auto update: %s", outcome.get("error") or outcome.get("manual"))


async def _notify(notify: Callable[[dict], Awaitable[object]] | None, payload: dict) -> bool:
    """Show a toast; whether it was shown (``DeviceNotifyToaster.show`` answers ``shown``)."""
    if notify is None:
        log.warning("auto update: no notice channel: %s", payload.get("title"))
        return False
    try:
        result = await notify(payload)
    except Exception as exc:  # a notice is best effort
        log.warning("auto update: notice not shown (%s): %s", exc, payload.get("title"))
        return False
    if isinstance(result, dict) and result.get("shown") is False:
        log.warning("auto update: notice not shown (%s): %s", result.get("reason") or "the notify backend refused",
                    payload.get("title"))
        return False
    return True


def hub_notify(hub) -> Callable[[dict], Awaitable[object]]:
    """The toast channel of the manager's gateway link: the device plugin's ``notify``, which
    ``agent.run_agent`` puts on ``hub.local_notify`` while it is connected."""
    async def notice(payload: dict):
        show = getattr(hub, "local_notify", None)
        if show is None:
            raise RuntimeError("no gateway connection: the device plugin's notify is not reachable")
        return await show(payload)
    return notice


def warning_notice(version: str | None, reasons: list[str]) -> dict:
    """The toast at the end of the longest wait (the owner's notify channel, toast.py)."""
    why = "、".join(reasons) or "设备一直在使用"
    return {"tag": "anx-auto-update",
            "title": f"Agent Nexus 将在 {WARN_S // 60} 分钟后更新到 v{version}",
            "body": f"新版本已经等了 {MAX_DEFER_S // 3600} 小时（{why}）。{WARN_S // 60} 分钟后自动安装并重启，"
                    "进行中的对话和远程会话会断开。也可以在设置里立即更新。"}


async def loop(root: Path, busy: Callable[[], object] | None = None,
               notify: Callable[[dict], Awaitable[object]] | None = None,
               clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
    """The automatic rounds: sample ``busy`` every :data:`TICK_S`, check :data:`FIRST_CHECK_S` after
    start and every :data:`INTERVAL_S` (also while an update waits), install once :func:`decide`
    says so.

    ``busy`` returns the labels of :func:`busy_reasons` (or a bool); ``notify`` shows a toast."""
    state = _deferrals[Path(root)] = Deferral(clock, wall, Path(root))
    while True:
        await asyncio.sleep(TICK_S)
        state.sample(_sample(busy))
        now = clock()
        if mode(root) != "auto":
            state.clear()
            continue
        if state.manual:
            continue  # the owner is installing by hand
        try:
            if state.pending and not desktop.read_update(root).get("available"):
                state.clear()  # installed by hand meanwhile (or the record went away): check again
                state.next_check = now
            if now >= state.next_check:
                state.next_check = now + INTERVAL_S
                found = await check_once(root)
                if found["result"] == "available":
                    if linux_update.ANDROID:
                        # The system installer asks the user anyway, and nothing restarts before that.
                        _log_outcome(await apply_once(root, found["via"]))
                        continue
                    state.hold(found.get("version"), found["via"])
                else:
                    _log_outcome(found)
                    if found["result"] == "current":
                        state.clear()
            if not state.pending or state.manual:
                continue
            action = decide(clock(), busy=bool(state.reasons), waited=state.waited(),
                            idle_since=state.idle_since, warned_at=state.warned_at)
            if action == "warn":
                state.warned_at = clock()
                log.warning("auto update: %s waited %d h (%s); installing in %d min", state.version,
                            MAX_DEFER_S // 3600, ", ".join(state.reasons), WARN_S // 60)
                await _notify(notify, warning_notice(state.version, state.reasons))
                continue
            if action == "wait":
                if state.reasons:
                    log.info("auto update: %s postponed (%s)", state.version, ", ".join(state.reasons))
                continue
            via = state.via or "package"
            state.applying = True
            try:
                outcome = await apply_once(root, via)
            finally:
                state.applying = False
            # A good install restarts the manager. If it did not (no root, an error), the next check
            # finds the update again and the wait goes on from the start kept on disk.
            state.release()
            state.next_check = clock() + INTERVAL_S
            _log_outcome(outcome)
        except Exception as exc:  # never let an update problem stop the manager
            log.warning("auto update failed: %s", exc)


def status(root: Path) -> dict:
    return {"mode": mode(root), "headless": headless(), "checked": time.time()}
