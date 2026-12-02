"""desktop.update.mode = auto: the switch, and one unattended round on each platform."""
from __future__ import annotations

import asyncio
import json

from agent_nexus import auto_update, desktop, linux_update


def test_switch_is_saved_in_the_config(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_update, "headless", lambda: False)
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"manager": {"port": 1}}), encoding="utf-8")
    assert auto_update.mode(tmp_path) == "auto"  # the default on a desktop too
    assert auto_update.set_mode(tmp_path, "notify") == "notify"
    assert auto_update.mode(tmp_path) == "notify"
    assert auto_update.set_mode(tmp_path, "auto") == "auto"
    data = json.loads((tmp_path / "agent-nexus.json").read_text(encoding="utf-8"))
    assert data["desktop"]["update"]["mode"] == "auto" and data["manager"] == {"port": 1}
    assert auto_update.mode(tmp_path) == "auto"
    try:
        auto_update.set_mode(tmp_path, "sometimes")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown mode accepted")


def test_ubuntu_round_installs_without_a_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "desktop_app", lambda: None)
    monkeypatch.setattr(linux_update, "supported", lambda: True)
    monkeypatch.setattr(linux_update, "check", lambda root: {"available": True, "version": "9.9.9"})
    seen = {}

    def apply(root, *, unattended=False):
        seen["unattended"] = unattended
        return {"installed": True, "version": "9.9.9", "restart": "service"}

    monkeypatch.setattr(linux_update, "apply", apply)
    outcome = asyncio.run(auto_update.run_once(tmp_path))
    assert outcome["result"] == "installed" and seen == {"unattended": True}


def test_unattended_apply_never_uses_pkexec(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(linux_update.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(linux_update.shutil, "which", lambda name: "/usr/bin/" + name)

    class Done:
        returncode = 1

    monkeypatch.setattr(linux_update.subprocess, "run", lambda *a, **k: Done())  # sudo -n refuses
    assert linux_update._privileged(unattended=True) is None
    assert linux_update._privileged(unattended=False) == ["pkexec"]
    monkeypatch.setattr(linux_update.os, "geteuid", lambda: 0, raising=False)
    assert linux_update._privileged(unattended=True) == []


def test_windows_round_uses_the_desktop_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "desktop_app", lambda: tmp_path / "agent-nexus.exe")
    verbs = []
    state = {"checked_at": None, "available": False}

    def run_verb(*args):
        verbs.append(args[0])
        if args[0] == "--check-update":
            state.update(checked_at="now", available=True, version="9.9.9")
        return True

    monkeypatch.setattr(desktop, "run_verb", run_verb)
    monkeypatch.setattr(desktop, "read_update", lambda root: dict(state))
    monkeypatch.setattr(auto_update.asyncio, "sleep", _no_sleep)
    outcome = asyncio.run(auto_update.run_once(tmp_path))
    assert verbs == ["--check-update", "--apply-update"] and outcome["result"] == "installing"


async def _no_sleep(_seconds):
    return None


class Clock:
    """A fake monotonic clock that ``asyncio.sleep`` (patched) advances."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _drive(monkeypatch, tmp_path, *, busy, until, found=None, notify=None, ticks=400, available=None, mode=None):
    """Run auto_update.loop on a fake clock (monotonic and wall alike); ``busy(t)`` gives the labels,
    ``until(applies)`` stops it. ``found(t)`` / ``available(t)`` / ``mode(t)`` vary the check, the
    recorded update and the switch over time (``t``: seconds since the start).

    Returns (applies as clock times, checks as clock times, clock)."""
    clock = Clock()
    applies, checks = [], []
    monkeypatch.setattr(auto_update, "mode", lambda root: mode(clock.now - 1000.0) if mode else "auto")
    monkeypatch.setattr(auto_update.linux_update, "ANDROID", False)
    monkeypatch.setattr(desktop, "read_update", lambda root, current=None: {
        "available": available(clock.now - 1000.0) if available else True, "version": "9.9.9"})

    async def check_once(root):
        checks.append(clock.now)
        if callable(found):
            return dict(found(clock.now - 1000.0))
        return dict(found or {"result": "available", "version": "9.9.9", "via": "package"})

    async def apply_once(root, via):
        applies.append(clock.now)
        return {"result": "installed", "version": auto_update.deferral_status(root).get("version")}

    monkeypatch.setattr(auto_update, "check_once", check_once)
    monkeypatch.setattr(auto_update, "apply_once", apply_once)
    count = {"n": 0}

    async def sleep(seconds):
        clock.now += seconds
        count["n"] += 1
        if until(applies) or count["n"] > ticks:
            raise asyncio.CancelledError
    monkeypatch.setattr(auto_update.asyncio, "sleep", sleep)
    try:
        asyncio.run(auto_update.loop(tmp_path, busy=lambda: busy(clock.now - 1000.0), notify=notify, clock=clock,
                                     wall=clock))
    except asyncio.CancelledError:
        pass
    return applies, checks, clock


def test_an_idle_device_installs_at_the_first_check(tmp_path, monkeypatch):
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [], until=lambda a: a)
    assert checks == [1000.0 + auto_update.FIRST_CHECK_S] and applies == checks


def test_a_busy_device_postpones_the_install_until_idle_for_two_minutes(tmp_path, monkeypatch):
    """Busy (an agent turn, a remote session...) for 10 minutes: the update waits, then 2 idle minutes."""
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT] if t < 600 else [],
                                until=lambda a: a)
    # still checking while it waits (a newer release would replace the one found first)
    assert checks == [1000.0 + auto_update.FIRST_CHECK_S + i * auto_update.INTERVAL_S for i in range(len(checks))]
    assert len(checks) >= 2
    # idle from the sample at 600 s, installs two idle minutes later
    assert applies == [1000.0 + 600 + auto_update.IDLE_S]


def test_a_short_idle_gap_does_not_install(tmp_path, monkeypatch):
    """Idle for one sample between two busy stretches (reading the answer, typing the next message)."""
    def busy(t):
        return [] if 300 <= t < 360 else ([auto_update.BUSY_TERMINAL] if t < 900 else [])
    applies, _, _ = _drive(monkeypatch, tmp_path, busy=busy, until=lambda a: a)
    assert applies == [1000.0 + 900 + auto_update.IDLE_S]


def test_the_wait_is_capped_with_a_warning_first(tmp_path, monkeypatch):
    """Busy for good: after 24 h the owner gets a toast, and the install comes 5 minutes later."""
    notices = []

    async def notify(payload):
        notices.append((clock_ref["clock"].now, payload))
    clock_ref = {}
    original = Clock.__init__

    def init(self):
        original(self)
        clock_ref["clock"] = self
    monkeypatch.setattr(Clock, "__init__", init)
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_DESKTOP], until=lambda a: a,
                                notify=notify, ticks=3000)
    found = checks[0]
    assert len(notices) == 1
    warned, payload = notices[0]
    assert found + auto_update.MAX_DEFER_S <= warned < found + auto_update.MAX_DEFER_S + auto_update.TICK_S
    assert "5 分钟后" in payload["title"] and "远程桌面已连接" in payload["body"] and "level" not in payload
    assert applies == [warned + auto_update.WARN_S]


def test_after_the_cap_an_idle_sample_installs_at_once(tmp_path, monkeypatch):
    cap = auto_update.FIRST_CHECK_S + auto_update.MAX_DEFER_S
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_COPY] if t < cap + 30 else [],
                                until=lambda a: a, ticks=3000)
    assert applies and applies[0] - checks[0] >= auto_update.MAX_DEFER_S
    assert applies[0] < 1000.0 + cap + 30 + auto_update.IDLE_S  # no two idle minutes needed any more


def test_the_deferral_is_shown_and_cleared(tmp_path, monkeypatch):
    seen = {}

    def until(applies):
        status = auto_update.deferral_status(tmp_path)
        if status.get("deferred"):
            seen.setdefault("first", status)
        return bool(applies)
    _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT, auto_update.BUSY_TERMINAL] if t < 400 else [],
           until=until)
    first = seen["first"]
    assert first["deferred"] and first["version"] == "9.9.9"
    assert first["busy"] == ["Agent 对话进行中", "远程终端已连接"]
    assert first["deadline"] - first["since"] == auto_update.MAX_DEFER_S
    assert auto_update.deferral_status(tmp_path)["deferred"] is False  # installed


def test_installing_by_hand_clears_the_wait(tmp_path, monkeypatch):
    """立即更新 bypasses the deferral (forget), but keeps the start of the wait for a failed install."""
    wall = {"t": 5000.0}
    state = auto_update.Deferral(clock=lambda: 50.0, wall=lambda: wall["t"], root=tmp_path)
    auto_update._deferrals[tmp_path] = state
    state.sample([auto_update.BUSY_AGENT])
    state.hold("9.9.9", "app")
    assert auto_update.deferral_status(tmp_path)["deferred"]
    auto_update.forget(tmp_path)
    assert auto_update.deferral_status(tmp_path) == {"deferred": False, "busy": ["Agent 对话进行中"], "installing": False}
    assert state.next_check >= 50.0 + auto_update.INTERVAL_S  # the round stands aside for a check interval
    wall["t"] += 3600  # the manual install failed (pkexec dismissed): the next check holds it again
    state.hold("9.9.9", "app")
    assert state.pending_wall == 5000.0 and state.waited() == 3600


def test_the_wait_survives_a_restart(tmp_path, monkeypatch):
    """The 24 hours are wall-clock time kept on disk: a restart (or a night asleep) does not reset them."""
    from agent_nexus import __version__
    first = auto_update.Deferral(clock=lambda: 10.0, wall=lambda: 1_000_000.0, root=tmp_path)
    first.hold("9.9.9", "package")
    saved = json.loads((tmp_path / auto_update.DEFERRAL_FILE).read_text(encoding="utf-8"))
    assert saved == {"from": __version__, "version": "9.9.9", "since": 1_000_000.0}
    later = auto_update.Deferral(clock=lambda: 3.0, wall=lambda: 1_000_000.0 + 20 * 3600, root=tmp_path)
    later.hold("9.9.9", "package")
    assert later.pending_wall == 1_000_000.0 and later.waited() == 20 * 3600
    # a record written by another version is from before an install: a new wait
    saved["from"] = "0.0.1"
    (tmp_path / auto_update.DEFERRAL_FILE).write_text(json.dumps(saved), encoding="utf-8")
    fresh = auto_update.Deferral(clock=lambda: 3.0, wall=lambda: 2_000_000.0, root=tmp_path)
    fresh.hold("9.9.9", "package")
    assert fresh.pending_wall == 2_000_000.0
    fresh.clear()
    assert not (tmp_path / auto_update.DEFERRAL_FILE).exists()


def test_a_restarted_manager_warns_at_once_after_the_cap(tmp_path, monkeypatch):
    """The wait began a day ago in an earlier run: the first round after the restart warns."""
    from agent_nexus import __version__
    (tmp_path / ".anx").mkdir()
    (tmp_path / auto_update.DEFERRAL_FILE).write_text(json.dumps(
        {"from": __version__, "version": "9.9.9", "since": 1000.0 - auto_update.MAX_DEFER_S}), encoding="utf-8")
    notices = []

    async def notify(payload):
        notices.append(payload)
        return {"shown": True}
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT], until=lambda a: a,
                                notify=notify)
    assert len(notices) == 1 and applies == [checks[0] + auto_update.WARN_S]


def test_a_newer_release_found_while_waiting_replaces_the_first(tmp_path, monkeypatch):
    """A hotfix out during the wait: that one is installed, and the wait is not restarted."""
    def found(t):
        return {"result": "available", "version": "9.9.9" if t < 1000 else "9.9.10", "via": "package"}
    seen = []

    def until(applies):
        status = auto_update.deferral_status(tmp_path)
        if status.get("deferred"):
            seen.append((status["version"], status["since"]))
        return bool(applies)
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_DESKTOP] if t < 2000 else [],
                                until=until, found=found)
    assert seen[0] == ("9.9.9", checks[0]) and seen[-1] == ("9.9.10", checks[0])
    saved = json.loads((tmp_path / auto_update.DEFERRAL_FILE).read_text(encoding="utf-8"))
    assert saved["version"] == "9.9.10" and saved["since"] == checks[0]


def test_an_update_installed_meanwhile_ends_the_wait(tmp_path, monkeypatch):
    """The record stops showing the update (installed by hand): the wait ends and a new check follows."""
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT],
                                available=lambda t: not 300 <= t < 330, until=lambda a: a, ticks=6)
    assert checks[0] == 1000.0 + auto_update.FIRST_CHECK_S
    # the sample at 300 s saw no update: checked at once, not at the next interval (420 s)
    assert checks[1] == 1000.0 + 300
    assert not applies


def test_switching_away_from_auto_drops_the_wait(tmp_path, monkeypatch):
    seen = []

    def until(applies):
        seen.append(auto_update.deferral_status(tmp_path)["deferred"])
        return len(seen) > 10
    _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT], until=until,
           mode=lambda t: "auto" if t < 400 else "notify")
    assert True in seen and seen[-1] is False
    assert not (tmp_path / auto_update.DEFERRAL_FILE).exists()


def test_the_notice_goes_through_the_gateway_links_notify():
    hub = type("Hub", (), {"local_notify": None})()
    notice = auto_update.hub_notify(hub)
    try:
        asyncio.run(notice({"title": "x"}))
    except RuntimeError as exc:
        assert "notify" in str(exc)
    else:
        raise AssertionError("no channel, no error")
    shown = []

    async def local_notify(payload):
        shown.append(payload)
        return {"shown": True}
    hub.local_notify = local_notify  # agent.run_agent while connected
    assert asyncio.run(notice({"title": "x"})) == {"shown": True} and shown == [{"title": "x"}]
    assert asyncio.run(auto_update._notify(notice, {"title": "x"})) is True


def test_a_notice_that_was_not_shown_is_logged(caplog):
    async def refused(payload):
        return {"shown": False, "reason": "no device plugin on this machine"}

    async def shown(payload):
        return {"shown": True}
    payload = auto_update.warning_notice("9.9.9", [auto_update.BUSY_AGENT])
    with caplog.at_level("WARNING", logger="agent_nexus.auto_update"):
        assert asyncio.run(auto_update._notify(refused, payload)) is False
        assert asyncio.run(auto_update._notify(None, payload)) is False
    assert "no device plugin" in caplog.text
    assert asyncio.run(auto_update._notify(shown, payload)) is True


def test_the_manual_apply_route_never_waits(tmp_path, monkeypatch):
    """POST /api/app/update/apply runs the installer at once even with an automatic install waiting."""
    from starlette.testclient import TestClient

    from agent_nexus.supervisor import Supervisor
    from agent_nexus.web import build_app
    (tmp_path / "agent-nexus.json").write_text(json.dumps({"desktop": {"update": {"mode": "auto"}}}), encoding="utf-8")
    sup = Supervisor(tmp_path)
    monkeypatch.setattr(desktop, "desktop_app", lambda: tmp_path / "agent-nexus.exe")
    monkeypatch.setattr(desktop, "read_update", lambda root, current=None: {"available": True, "version": "9.9.9"})
    verbs = []
    monkeypatch.setattr(desktop, "run_verb", lambda *args: verbs.append((*args, waiting.manual)) or True)
    waiting = auto_update.Deferral()
    auto_update._deferrals[sup.cfg.root] = waiting
    waiting.sample([auto_update.BUSY_AGENT])
    waiting.hold("9.9.9", "app")
    client = TestClient(build_app(sup), base_url="http://127.0.0.1:8399")
    headers = {"X-ANX": "1"}
    status = client.get("/api/app/update", headers=headers).json()
    assert status["deferral"]["deferred"] is True and status["deferral"]["busy"] == ["Agent 对话进行中"]
    assert client.get("/api/services", headers=headers).json()["manager"]["app_update"]["deferral"]["deferred"] is True
    response = client.post("/api/app/update/apply", headers=headers)
    # run at once, with the automatic round standing aside meanwhile (manual == 1)
    assert response.status_code == 200 and verbs == [("--apply-update", 1)]
    assert auto_update.deferral_status(sup.cfg.root)["deferred"] is False and waiting.manual == 0
    waiting.applying = True  # the automatic round is running the installer: no second one
    response = client.post("/api/app/update/apply", headers=headers)
    assert response.status_code == 409 and "自动更新正在安装" in response.json()["error"]
    assert len(verbs) == 1


def test_decide():
    d = auto_update.decide
    idle, cap, warn = auto_update.IDLE_S, auto_update.MAX_DEFER_S, auto_update.WARN_S
    assert d(100.0, busy=True, waited=100.0, idle_since=None, warned_at=None) == "wait"
    assert d(100.0, busy=False, waited=100.0, idle_since=100.0 - idle + 1, warned_at=None) == "wait"
    assert d(100.0, busy=False, waited=100.0, idle_since=100.0 - idle, warned_at=None) == "apply"
    assert d(cap, busy=True, waited=cap, idle_since=None, warned_at=None) == "warn"
    assert d(cap + 60, busy=True, waited=cap + 60, idle_since=None, warned_at=cap) == "wait"
    assert d(cap + warn, busy=True, waited=cap + warn, idle_since=None, warned_at=cap) == "apply"
    assert d(cap + 60, busy=False, waited=cap + 60, idle_since=cap + 60, warned_at=cap) == "apply"
    # the cap counts wall time: a short monotonic span after a restart is still past it
    assert d(5.0, busy=True, waited=cap + 1, idle_since=None, warned_at=None) == "warn"


class _Adapter:
    def __init__(self, pending=()):
        self._pending = list(pending)

    def pending_approvals(self):
        return self._pending


class _Run:
    def __init__(self, *, busy=False, active=0.0, approvals=None, pending=()):
        self.busy, self.active, self.approvals, self.adapter = busy, active, approvals or {}, _Adapter(pending)


class _Hub:
    def __init__(self, *runs):
        self.runs = type("Runs", (), {"runs": {str(i): run for i, run in enumerate(runs)}})()


class _Term:
    def __init__(self, *, touched, exited=False, readers=()):
        self.touched, self.exited, self.readers = touched, exited, list(readers)


class _Copies:
    def __init__(self, running):
        self._running = running

    def running(self):
        return self._running


def test_busy_reasons_reads_every_source():
    now = 10_000.0
    reasons = auto_update.busy_reasons
    assert reasons(now=now) == []
    idle_run = _Run(active=now - auto_update.AGENT_RECENT_S - 1)
    assert reasons(agents=_Hub(idle_run), now=now) == []
    assert reasons(agents=_Hub(idle_run, _Run(busy=True, active=0.0)), now=now) == ["Agent 对话进行中"]
    assert reasons(agents=_Hub(_Run(active=now - 30)), now=now) == ["Agent 对话进行中"]  # just answered
    assert reasons(agents=_Hub(_Run(pending=["a1"])), now=now) == ["Agent 对话进行中"]  # waiting for an approval
    remote = type("Remote", (), {"active": {"desktop": 1, "terminal": 0, "files": 2}})()
    assert reasons(remote=remote, now=now) == ["远程桌面已连接", "文件传输进行中"]
    terms = type("Terms", (), {"sessions": {"a": _Term(touched=now - 600), "b": _Term(touched=now - 5, exited=True)}})()
    assert reasons(terminals=terms, now=now) == []
    terms.sessions["c"] = _Term(touched=now - 30)
    assert reasons(terminals=terms, now=now) == ["远程终端已连接"]
    assert reasons(copies=_Copies(True), now=now) == ["文件复制进行中"]
    assert reasons(copies=_Copies(False), now=now) == []
    share = type("Share", (), {"read_at": now - 10, "uploads": {}})()
    assert reasons(share=share, now=now) == ["文件传输进行中"]  # a relayed download being served
    share.read_at = now - auto_update.TRANSFER_RECENT_S - 1
    assert reasons(share=share, now=now) == []
    share.uploads = {"u": type("Up", (), {"touched": now - 5})()}
    assert reasons(share=share, now=now) == ["文件传输进行中"]
    assert reasons(transfers=lambda: 1, now=now) == ["文件传输进行中"]  # this console downloading
    assert reasons(transfers=lambda: 0, now=now) == []


def test_a_broken_source_counts_as_idle():
    class Broken:
        @property
        def runs(self):
            raise RuntimeError("boom")

        def running(self):
            raise RuntimeError("boom")
    assert auto_update.busy_reasons(agents=Broken(), copies=Broken(), remote=object(), terminals=object()) == []


def test_remote_hub_counts_connected_sessions():
    from agent_nexus import remote_hub

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class Desktop:
            async def serve(self, request, reader, writer):
                entered.set()
                await release.wait()

        hub = remote_hub.RemoteHub(terminals=None, desktop=Desktop())
        await hub.start()
        ticket = (await hub.issue({"service": "desktop", "from": "phone"}))["ticket"]
        reader, writer = await asyncio.open_connection("127.0.0.1", hub.port)
        writer.write(remote_hub.hello("desktop", ticket))
        await writer.drain()
        await asyncio.wait_for(entered.wait(), 5)
        during = dict(hub.active)
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.02)
            if not hub.active.get("desktop"):
                break
        writer.close()
        await hub.close()
        return during, dict(hub.active)

    during, after = asyncio.run(scenario())
    assert during == {"desktop": 1} and after == {"desktop": 0}
    assert auto_update.busy_reasons(remote=type("R", (), {"active": during})()) == ["远程桌面已连接"]


def test_android_installs_without_waiting(tmp_path, monkeypatch):
    """The Android installer asks the user anyway: an automatic round offers it at once."""
    monkeypatch.setattr(auto_update.linux_update, "ANDROID", True)
    clock = Clock()
    applied = []
    monkeypatch.setattr(auto_update, "mode", lambda root: "auto")

    async def check_once(root):
        return {"result": "available", "version": "9.9.9", "via": "package"}

    async def apply_once(root, via):
        applied.append(clock.now)
        return {"result": "prompted", "version": "9.9.9"}
    monkeypatch.setattr(auto_update, "check_once", check_once)
    monkeypatch.setattr(auto_update, "apply_once", apply_once)

    async def sleep(seconds):
        clock.now += seconds
        if applied:
            raise asyncio.CancelledError
    monkeypatch.setattr(auto_update.asyncio, "sleep", sleep)
    try:
        asyncio.run(auto_update.loop(tmp_path, busy=lambda: [auto_update.BUSY_AGENT], clock=clock))
    except asyncio.CancelledError:
        pass
    assert applied == [1000.0 + auto_update.FIRST_CHECK_S]


def test_the_windows_installer_task_runs_once_and_starts_the_service(tmp_path, monkeypatch):
    calls = []

    class Done:
        returncode = 0
        stdout = stderr = ""

    monkeypatch.setattr(linux_update.subprocess, "run", lambda args, **kwargs: calls.append(args) or Done())
    package = tmp_path / "agent-nexus_9.9.9_x64-setup.exe"
    data = {"available": True, "version": "9.9.9", "checked_at": "now"}
    outcome = linux_update._apply_windows(tmp_path, data, package)
    assert outcome == {"installed": True, "version": "9.9.9", "restart": "system"}
    create, run = calls
    assert create[:3] == ["schtasks", "/Create", "/TN"] and run == ["schtasks", "/Run", "/TN", linux_update.TASK]
    # The trigger is already past (00:00 today): only /Run starts it, so the installer runs exactly once.
    assert create[create.index("/SC") + 1] == "ONCE" and create[create.index("/ST") + 1] == "00:00"
    command = create[create.index("/TR") + 1]
    assert command.startswith('cmd.exe /c "start "" /wait "') and f'"{package}" /S /AllUsers /UPDATE' in command
    assert command.endswith(' & sc.exe start AgentNexus"')  # the service is started even if the installer was not
    assert len(command) < 262  # schtasks /TR limit
    assert json.loads((tmp_path / desktop.UPDATE_FILE).read_text(encoding="utf-8"))["available"] is False


def test_a_task_that_cannot_be_created_is_an_error(tmp_path, monkeypatch):
    class Refused:
        returncode = 1
        stdout = ""
        stderr = "ERROR: Access is denied."

    monkeypatch.setattr(linux_update.subprocess, "run", lambda args, **kwargs: Refused())
    try:
        linux_update._apply_windows(tmp_path, {"version": "9.9.9"}, tmp_path / "setup.exe")
    except linux_update.UpdateError as exc:
        assert "Access is denied" in str(exc)
    else:
        raise AssertionError("a refused schtasks was reported as installed")
