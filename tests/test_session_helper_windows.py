"""Windows installed for all users: the core (LocalSystem, session 0) starts the desktop helper as LocalSystem
inside the person's session. That helper must run there, and one that never connects must not leave the
device without a remote desktop (0.8.72-0.8.77: it refused to run as SYSTEM and exited at once)."""

from __future__ import annotations

import asyncio
import contextlib
import sys

import pytest

from agent_nexus import session_helper, winsession

ACTIVE = {"id": "1", "uid": 1, "user": "me", "type": "console"}


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(session_helper, "WINDOWS", True)
    monkeypatch.setattr(winsession, "is_system", lambda: True)


@pytest.mark.parametrize("session, code", [(0, 2), (1, 0), (3, 0), (None, 0)])
def test_the_helper_runs_as_system_in_a_login_but_not_in_the_services_session(windows, monkeypatch, session, code):
    ran = []
    monkeypatch.setattr(winsession, "process_session", lambda _pid: session)
    monkeypatch.setattr(session_helper, "_single_instance", lambda: object())
    monkeypatch.setattr(session_helper, "helper_cadence_log", lambda enabled: contextlib.nullcontext())
    monkeypatch.setattr(session_helper.asyncio, "run", lambda coroutine: (coroutine.close(), ran.append(1)))
    assert session_helper.main() == code
    assert len(ran) == (code == 0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX")
def test_root_is_still_refused_elsewhere(monkeypatch):
    monkeypatch.setattr(session_helper, "WINDOWS", False)
    monkeypatch.setattr(session_helper.os, "geteuid", lambda: 0)
    assert session_helper.main() == 2


@pytest.fixture
def spawned(windows, monkeypatch):
    calls = []
    monkeypatch.setattr(winsession, "environment", lambda _session: {"USERNAME": "me"})
    monkeypatch.setattr(winsession, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(winsession, "spawn", lambda *a, **k: calls.append(("user", a[0], a[3]["ANX_ROOT"])))
    monkeypatch.setattr(winsession, "spawn_system_in_session",
                        lambda *a, **k: calls.append(("system", a[0], a[3]["ANX_ROOT"])))
    return calls


def test_the_core_starts_it_as_system_or_when_asked_as_the_user(spawned, tmp_path):
    assert session_helper.launch_helper(tmp_path, ACTIVE)
    assert session_helper.launch_helper(tmp_path, ACTIVE, as_user=True)
    assert spawned == [("system", 1, str(tmp_path)), ("user", 1, str(tmp_path))]


def test_a_failed_start_as_system_goes_on_as_the_user(spawned, monkeypatch, tmp_path):
    def refuse(*_a, **_k):
        raise OSError(1314, "a required privilege is not held")

    monkeypatch.setattr(winsession, "spawn_system_in_session", refuse)
    assert session_helper.launch_helper(tmp_path, ACTIVE)
    assert spawned == [("user", 1, str(tmp_path))]


def start(launch, tmp_path):
    registry = session_helper.SessionRegistry(tmp_path / "x.sock", root=tmp_path, active=lambda: ACTIVE,
                                              launch=lambda root, active, **k: launch(registry, **k))
    return asyncio.run(registry._start_helper(ACTIVE))


def connect(registry):
    registry.helpers.append(session_helper._Helper(uid=1, hello={"session": "1"}, writer=None))
    return True


def test_a_system_helper_that_never_connects_is_replaced_by_the_users(windows, monkeypatch, tmp_path):
    monkeypatch.setattr(session_helper, "HELPER_START_S", 0.5)
    asked = []

    def launch(registry, as_user=False):
        asked.append(as_user)
        return connect(registry) if as_user else True

    assert start(launch, tmp_path) is not None
    assert asked == [False, True]


def test_a_helper_that_connects_is_started_once(windows, monkeypatch, tmp_path):
    asked = []

    def launch(registry, as_user=False):
        asked.append(as_user)
        return connect(registry)

    assert start(launch, tmp_path) is not None
    assert asked == [False]


def test_linux_has_one_way_to_start_it(monkeypatch, tmp_path):
    monkeypatch.setattr(session_helper, "WINDOWS", False)
    monkeypatch.setattr(session_helper, "HELPER_START_S", 0.25)
    asked = []
    assert start(lambda _registry, as_user: asked.append(as_user) or True, tmp_path) is None
    assert asked == [False]
