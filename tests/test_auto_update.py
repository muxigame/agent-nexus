"""desktop.update.mode = auto: the switch, and one unattended round on each platform."""
from __future__ import annotations

import asyncio
import json

import pytest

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


def _drive(monkeypatch, tmp_path, *, busy, until, found=None, ticks=400, available=None, mode=None):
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
        asyncio.run(auto_update.loop(tmp_path, busy=lambda: busy(clock.now - 1000.0), clock=clock,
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


def test_a_busy_device_is_never_interrupted(tmp_path, monkeypatch):
    """Busy for good: the update keeps waiting past 24 h, silently -- no notice, no forced install."""
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_DESKTOP], until=lambda a: a,
                                ticks=3000)
    assert checks and not applies
    assert not hasattr(auto_update, "warning_notice") and not hasattr(auto_update, "WARN_S")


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


def test_a_restarted_manager_installs_at_the_first_idle_sample_after_the_cap(tmp_path, monkeypatch):
    """The wait began a day ago in an earlier run: busy, it still waits; the first idle sample installs."""
    from agent_nexus import __version__
    (tmp_path / ".anx").mkdir()
    (tmp_path / auto_update.DEFERRAL_FILE).write_text(json.dumps(
        {"from": __version__, "version": "9.9.9", "since": 1000.0 - auto_update.MAX_DEFER_S}), encoding="utf-8")
    applies, checks, _ = _drive(monkeypatch, tmp_path, busy=lambda t: [auto_update.BUSY_AGENT] if t < 600 else [],
                                until=lambda a: a)
    assert applies and 1000.0 + 600 <= applies[0] < 1000.0 + 600 + auto_update.TICK_S + 1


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
    idle, cap = auto_update.IDLE_S, auto_update.MAX_DEFER_S
    assert d(100.0, busy=True, waited=100.0, idle_since=None) == "wait"
    assert d(100.0, busy=False, waited=100.0, idle_since=100.0 - idle + 1) == "wait"
    assert d(100.0, busy=False, waited=100.0, idle_since=100.0 - idle) == "apply"
    # past the cap: a busy device still waits (silent, never interrupted); idle installs at once
    assert d(cap, busy=True, waited=cap, idle_since=None) == "wait"
    assert d(cap * 3, busy=True, waited=cap * 3, idle_since=None) == "wait"
    assert d(cap + 60, busy=False, waited=cap + 60, idle_since=cap + 60) == "apply"
    # the cap counts wall time: a short monotonic span after a restart is still past it
    assert d(5.0, busy=False, waited=cap + 1, idle_since=5.0) == "apply"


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


def test_mcp_update_defers_during_real_local_call_and_recent_completion(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from agent_nexus.agent import LocalGateway, _SessionOwner
    from agent_nexus.local_mcp_busy import LocalMcpBusy

    async def scenario():
        now = 10_000.0
        activity = LocalMcpBusy(lambda: now)
        gateway = LocalGateway(tmp_path, {"workspaces": {}}, transports={})
        gateway.update_mcp_activity = activity
        started = asyncio.Event()

        class Client:
            proc = None

            async def list_tools(self):
                return [SimpleNamespace(name=name, input_schema={}) for name in ("exec_command", "exec_tail")]

            async def call_tool_mcp(self, tool, arguments):
                if tool == "exec_command":
                    self.proc = await asyncio.create_subprocess_exec(
                        sys.executable, "-B", "-c", "import sys; sys.stdin.buffer.read(1)",
                        stdin=asyncio.subprocess.PIPE)
                    started.set()
                    assert await self.proc.wait() == 0
                return SimpleNamespace(model_dump=lambda **kwargs: {"isError": False})

        client = Client()

        async def client_for(_name, _scope):
            return client

        monkeypatch.setattr(gateway, "resolve_mcp", lambda name: name)
        monkeypatch.setattr(gateway, "client", client_for)

        async def dispatch(tool):
            return await gateway.dispatch("tool_call", {"mcp": "device", "tool": tool, "arguments": {}})

        def sample(**kwargs):
            return auto_update.busy_reasons(mcp_gateway=activity, now=now, **kwargs)

        # A remote forwarding transport may also await a lengthy real call, but
        # it must not hold this machine's update or mark a recent completion.
        gateway.client_owners[id(client)] = _SessionOwner(local_runtime=False)
        remote_call = asyncio.create_task(dispatch("exec_command"))
        try:
            await asyncio.wait_for(started.wait(), 8)
            assert client.proc.returncode is None
            assert sample() == []
            client.proc.stdin.write(b"x")
            await client.proc.stdin.drain()
            client.proc.stdin.close()
            assert await asyncio.wait_for(remote_call, 8) == {"isError": False}
            assert sample() == [] and activity.last_active_at is None
        finally:
            if client.proc and client.proc.returncode is None:
                client.proc.kill()
                await client.proc.wait()
            await asyncio.gather(remote_call, return_exceptions=True)
        started.clear()
        gateway.client_owners[id(client)] = _SessionOwner(local_runtime=True)
        # Keep other activity reasons intact; passive reads do not defer updates.
        await dispatch("exec_tail")
        assert sample() == []
        call = asyncio.create_task(dispatch("exec_command"))
        try:
            await asyncio.wait_for(started.wait(), 8)
            assert client.proc.returncode is None
            assert sample() == [auto_update.BUSY_MCP]
            remote = SimpleNamespace(active={"desktop": 1})
            assert sample(remote=remote) == [auto_update.BUSY_DESKTOP, auto_update.BUSY_MCP]
            now += auto_update.MCP_RECENT_S * 3
            assert sample() == [auto_update.BUSY_MCP]  # never expires while the call is active
            assert auto_update.decide(now, busy=bool(sample()), waited=90_000, idle_since=None) == "wait"
            client.proc.stdin.write(b"x")
            await client.proc.stdin.drain()
            client.proc.stdin.close()
            assert await asyncio.wait_for(call, 8) == {"isError": False}
            assert activity.active_calls == 0
            assert sample() == [auto_update.BUSY_MCP]
            now += auto_update.MCP_RECENT_S
            assert sample() == []
            assert auto_update.decide(now, busy=bool(sample()), waited=90_000, idle_since=now) == "apply"
            source = SimpleNamespace(active_calls=1, last_active_at=None)
            assert sample(mcp_local=source) == [auto_update.BUSY_MCP]
            assert sample() == []  # no remote activity, regardless of gateway UI state
        finally:
            if client.proc and client.proc.returncode is None:
                client.proc.kill()
                await client.proc.wait()
            await asyncio.gather(call, return_exceptions=True)
            await gateway.close()

    asyncio.run(scenario())


def test_update_locality_is_bound_by_the_manager_transport(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent_nexus import agent, local_device

    managed = {
        name: SimpleNamespace(description="", endpoint=endpoint, dir=tmp_path / name,
                              kind="process", source="config", runnable=True)
        for name, endpoint in [("owned", "http://127.0.0.1:4321/mcp"),
                               ("foreign", "http://192.0.2.8:4321/mcp"),
                               ("replaced", "http://127.0.0.1:4322/mcp")]
    }
    monkeypatch.setattr(agent, "load_manager_config", lambda root: None)
    monkeypatch.setattr(agent, "discover", lambda config: managed)
    monkeypatch.setattr(local_device, "plugin_endpoint", lambda spec, root: (spec.endpoint, spec.endpoint, None))
    cloud = {"mcps": {
        "remote": {"url": "https://example.invalid/mcp"},
        "replaced": {"url": "https://example.invalid/override"},
        "child": {"command": ["not-executed-in-this-test"]},
    }}
    targets = agent.LocalGateway(tmp_path, cloud).configured_targets()
    assert {name for name, target in targets.items() if getattr(target, "_anx_update_local", False)} == {"owned", "child"}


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


@pytest.mark.parametrize("busy_for_ticks", [0, 5])
def test_android_prompts_at_first_idle_sample(tmp_path, monkeypatch, busy_for_ticks):
    """Android offers its system installer promptly, but stays silent while busy."""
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

    monkeypatch.setattr(desktop, "read_update", lambda root: {"available": True})
    idle_at = 1000 + auto_update.FIRST_CHECK_S + busy_for_ticks * auto_update.TICK_S

    async def sleep(seconds):
        clock.now += seconds
        if applied or clock.now > idle_at + auto_update.TICK_S:
            raise asyncio.CancelledError
    monkeypatch.setattr(auto_update.asyncio, "sleep", sleep)
    try:
        asyncio.run(auto_update.loop(tmp_path, busy=lambda: [
            auto_update.BUSY_AGENT] if clock.now < idle_at else [], clock=clock))
    except asyncio.CancelledError:
        pass
    assert applied == [idle_at]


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


def test_only_an_installed_package_is_updated_through_apt(monkeypatch):
    import subprocess
    monkeypatch.setattr(linux_update.shutil, "which", lambda name: "/usr/bin/" + name)
    seen = []

    def query(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, 1, state, "dpkg-query: no packages found matching x\n")

    monkeypatch.setattr(linux_update.subprocess, "run", query)
    for state, installed in (("agent-nexus ii \n", True), ("agent-nexus-private ii \n", True),
                             ("agent-nexus rc \n", False), ("", False), ("someone-else ii \n", False)):
        assert linux_update.package_installed() is installed, state
    assert seen[0][:2] == ["dpkg-query", "-W"] and seen[0][-2:] == ["agent-nexus", "agent-nexus-private"]
    monkeypatch.setattr(linux_update.shutil, "which", lambda name: None)
    assert linux_update.package_installed() is False


def test_the_system_service_runs_apt_in_its_own_unit(tmp_path, monkeypatch):
    """prerm stops agent-nexus.service on an upgrade: apt, started by the core, must not be in its cgroup."""
    import subprocess
    package = tmp_path / "agent-nexus_9.9.9_amd64.deb"
    package.write_bytes(b"deb")
    (tmp_path / ".anx").mkdir()
    linux_update._write(tmp_path, {"available": True, "version": "9.9.9", "deb": {"url": "https://x/y.deb"}})
    monkeypatch.setattr(linux_update, "WINDOWS", False)
    monkeypatch.setattr(linux_update, "ANDROID", False)
    monkeypatch.setattr(linux_update, "_download", lambda deb: package)
    monkeypatch.setattr(linux_update, "_privileged", lambda unattended: [])
    monkeypatch.setattr(linux_update, "_systemd", lambda: True)
    monkeypatch.setattr(linux_update, "_restart", lambda: "system")
    runs = []
    monkeypatch.setattr(linux_update.subprocess, "run",
                        lambda command, **kwargs: runs.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
    assert linux_update.apply(tmp_path, unattended=True)["installed"] is True
    command = runs[0]
    assert command[0] == "systemd-run" and "--unit=agent-nexus-update" in command and "--collect" in command
    assert "--wait" in command and command[-5:] == ["apt-get", "install", "-y", "--no-install-recommends", str(package)]
    # apt's output goes to a file, not through pipes the core reads: prerm stops the core, and dpkg must not die of
    # SIGPIPE half-way
    log = tmp_path / ".anx" / "logs" / linux_update.APT_LOG
    assert "--pipe" not in command and f"--property=StandardOutput=append:{log}" in command and log.is_file()
    # without systemd (a container) apt runs directly, its output into the same file
    monkeypatch.setattr(linux_update, "_systemd", lambda: False)
    linux_update._write(tmp_path, {"available": True, "version": "9.9.9", "deb": {"url": "https://x/y.deb"}})
    seen = {}
    monkeypatch.setattr(linux_update.subprocess, "run", lambda command, **kwargs: seen.update(kwargs, command=command)
                        or subprocess.CompletedProcess(command, 0))
    linux_update.apply(tmp_path, unattended=True)
    assert seen["command"][0] == "apt-get" and "capture_output" not in seen
    assert seen["stdout"].name == str(log)


def test_a_desktop_update_restarts_through_a_watcher_started_before_apt(tmp_path, monkeypatch):
    """prerm stops this user's desktop core (it runs the program dpkg replaces): the restart is set up before apt,
    outside the core, and waits for dpkg to report the new version configured."""
    import subprocess
    package = tmp_path / "agent-nexus_9.9.9_amd64.deb"
    package.write_bytes(b"deb")
    linux_update._write(tmp_path, {"available": True, "version": "9.9.9", "deb": {"url": "https://x/y.deb"}})
    monkeypatch.setattr(linux_update, "WINDOWS", False)
    monkeypatch.setattr(linux_update, "ANDROID", False)
    monkeypatch.setattr(linux_update, "_download", lambda deb: package)
    monkeypatch.setattr(linux_update, "_privileged", lambda unattended: ["sudo", "-n"])
    monkeypatch.setattr(linux_update, "_systemd", lambda: True)
    monkeypatch.setattr(linux_update, "_user_unit_active", lambda: False)
    monkeypatch.setattr(linux_update, "_restart", lambda: (_ for _ in ()).throw(AssertionError("restart after apt")))
    events = []
    monkeypatch.setattr(linux_update.subprocess, "Popen", lambda command, **kwargs: events.append(("watcher", command)))
    monkeypatch.setattr(linux_update.subprocess, "run", lambda command, **kwargs: events.append(("apt", command))
                        or subprocess.CompletedProcess(command, 0, "", ""))
    assert linux_update.apply(tmp_path)["restart"] == "desktop"
    assert [kind for kind, _ in events] == ["watcher", "apt"]
    assert events[1][1][:3] == ["sudo", "-n", "systemd-run"]
    script = events[0][1][-1]
    assert "grep -Eq '^ii +9\\.9\\.9$'" in script and "nohup agent-nexus" in script


def test_the_desktop_restart_stops_the_launcher_and_this_roots_frozen_core(monkeypatch):
    import subprocess
    monkeypatch.setattr(linux_update.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setenv("ANX_ROOT", "/home/me/.local/share/agent-nexus")
    monkeypatch.setattr(linux_update.subprocess, "run",
                        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "inactive\n", ""))
    started = []
    monkeypatch.setattr(linux_update.subprocess, "Popen", lambda command, **kwargs: started.append(command))
    assert linux_update._restart() == "desktop"
    script = started[0][-1]
    assert "pkill -f '/usr/lib/agent\\-nexus/ubuntu_launcher\\.py'" in script
    assert "pkill -f '^/usr/lib/agent\\-nexus/core/anx --root /home/me/\\.local/share/agent\\-nexus serve'" in script
    assert script.endswith("nohup agent-nexus >/dev/null 2>&1 &")
