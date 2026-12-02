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


def _drive(monkeypatch, tmp_path, *, busy, until, found=None, notify=None, ticks=400):
    """Run auto_update.loop on a fake clock; ``busy(clock)`` gives the labels, ``until(state)`` stops it.

    Returns (applies as clock times, checks as clock times, clock)."""
    clock = Clock()
    applies, checks = [], []
    monkeypatch.setattr(auto_update, "mode", lambda root: "auto")
    monkeypatch.setattr(auto_update.linux_update, "ANDROID", False)
    monkeypatch.setattr(desktop, "read_update", lambda root, current=None: {"available": True, "version": "9.9.9"})

    async def check_once(root):
        checks.append(clock.now)
        return dict(found or {"result": "available", "version": "9.9.9", "via": "package"})

    async def apply_once(root, via):
        applies.append(clock.now)
        return {"result": "installed", "version": "9.9.9"}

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
        asyncio.run(auto_update.loop(tmp_path, busy=lambda: busy(clock.now - 1000.0), notify=notify, clock=clock))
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
    assert len(checks) == 1  # pending: no new checks while it waits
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
    assert "5 分钟后" in payload["title"] and "远程桌面已连接" in payload["body"] and payload["level"] == "warn"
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
    """立即更新 bypasses the deferral (forget), and a state file without the update ends the wait too."""
    state = auto_update.Deferral(clock=lambda: 50.0)
    auto_update._deferrals[tmp_path] = state
    state.sample([auto_update.BUSY_AGENT])
    state.hold("9.9.9", "app")
    assert auto_update.deferral_status(tmp_path)["deferred"]
    auto_update.forget(tmp_path)
    assert auto_update.deferral_status(tmp_path) == {"deferred": False, "busy": ["Agent 对话进行中"]}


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
    monkeypatch.setattr(desktop, "run_verb", lambda *args: verbs.append(args) or True)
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
    assert response.status_code == 200 and verbs == [("--apply-update",)]
    assert auto_update.deferral_status(sup.cfg.root)["deferred"] is False


def test_decide():
    d = auto_update.decide
    idle, cap, warn = auto_update.IDLE_S, auto_update.MAX_DEFER_S, auto_update.WARN_S
    assert d(100.0, busy=True, pending_since=0.0, idle_since=None, warned_at=None) == "wait"
    assert d(100.0, busy=False, pending_since=0.0, idle_since=100.0 - idle + 1, warned_at=None) == "wait"
    assert d(100.0, busy=False, pending_since=0.0, idle_since=100.0 - idle, warned_at=None) == "apply"
    assert d(cap, busy=True, pending_since=0.0, idle_since=None, warned_at=None) == "warn"
    assert d(cap + 60, busy=True, pending_since=0.0, idle_since=None, warned_at=cap) == "wait"
    assert d(cap + warn, busy=True, pending_since=0.0, idle_since=None, warned_at=cap) == "apply"
    assert d(cap + 60, busy=False, pending_since=0.0, idle_since=cap + 60, warned_at=cap) == "apply"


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
