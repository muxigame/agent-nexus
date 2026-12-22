from __future__ import annotations

import os
import subprocess
import sys

import psutil
import pytest

from agent_nexus.win_process_tree import AncestryUnavailable, ListenerAncestry


def test_direct_owner_checks_exact_epoch_without_table():
    t = ListenerAncestry(clock=lambda: 100, monotonic=lambda: 1,
                         table=lambda: pytest.fail("table unnecessary"), birth=lambda _: 90)
    assert t.owns(10, 90, 10)
    with pytest.raises(AncestryUnavailable):
        t.owns(10, 89.99, 10)
    with pytest.raises(AncestryUnavailable):
        t.owns(10, None, 10)


def test_child_nonchild_and_cached_failure():
    calls = 0

    def table():
        nonlocal calls
        calls += 1
        return {10: 9, 11: 10, 12: 11, 13: 9, 9: 0}

    t = ListenerAncestry(clock=lambda: 100, monotonic=lambda: 1, table=table,
                         birth={9: 80, 10: 90, 11: 91, 12: 92, 13: 93}.__getitem__)
    assert t.owns(10, 90, 12)
    assert not t.owns(10, 90, 13)
    assert calls == 1


@pytest.mark.parametrize("births", [
    {10: 90, 11: 100},    # new owner after listener observation
    {10: 90, 11: 89},     # stale PPID now points to a younger parent
    {10: 91, 11: 92},     # root reused
])
def test_ambiguous_births_not_owned(births):
    t = ListenerAncestry(clock=lambda: 100, monotonic=lambda: 1,
                         table=lambda: {10: 5, 11: 10}, birth=births.__getitem__)
    with pytest.raises(AncestryUnavailable):
        t.owns(10, 90, 11)


def test_late_epoch_change_and_snapshot_failure():
    n = iter((91, 92))

    def birth(pid):
        return 90 if pid == 10 else next(n)

    t = ListenerAncestry(clock=lambda: 100, monotonic=lambda: 1,
                         table=lambda: {10: 5, 11: 10}, birth=birth)
    with pytest.raises(AncestryUnavailable):
        t.owns(10, 90, 11)

    def denied():
        raise AncestryUnavailable("access denied")

    t = ListenerAncestry(clock=lambda: 100, monotonic=lambda: 1, table=denied, birth=birth)
    for _ in range(2):
        with pytest.raises(AncestryUnavailable, match="access denied"):
            t.owns(10, 90, 11)


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows process table")
def test_real_reaped_child_does_not_remain_owned():
    parent = os.getpid()
    born = psutil.Process(parent).create_time()
    flags = subprocess.CREATE_NO_WINDOW
    with subprocess.Popen([sys.executable, "-c", "import sys; print('ready',flush=True); sys.stdin.read()"],
                          stdout=subprocess.PIPE, stdin=subprocess.PIPE, creationflags=flags) as child:
        assert child.stdout.readline().strip() == b"ready"
        snapshot = ListenerAncestry()
        assert snapshot.owns(parent, born, child.pid)
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        with pytest.raises(AncestryUnavailable):
            snapshot.owns(parent, born, child.pid)


def test_unverified_listener_does_not_probe_restart_or_forget():
    from types import SimpleNamespace
    from agent_nexus.supervisor import Runtime, Supervisor

    rt = Runtime(pid=10, create_time=90, status="running", want_running=True)
    sup = SimpleNamespace(_alive=lambda _: True,
                          _probe=lambda *_: pytest.fail("unknown owner must not be probed"))
    spec = SimpleNamespace(observed=False, host="127.0.0.1", port=1)
    ancestry = ListenerAncestry(clock=lambda:100, monotonic=lambda:1, birth=lambda _:91)
    Supervisor._refresh(sup, "synthetic", spec, rt, 100, lambda *_: (True, 10), ancestry)
    assert rt.status == "unhealthy" and "unverified" in rt.message
    assert rt.listener_pid is None and rt.pid == 10 and rt.want_running and rt.restart_at is None


def test_real_wall_jump_still_refuses_claim():
    walls=iter((100,100.525))
    monos=iter((1,1,1.5,1.5))
    t=ListenerAncestry(clock=lambda:next(walls),monotonic=lambda:next(monos),birth=lambda _:90)
    with pytest.raises(AncestryUnavailable,match="wall clock changed"):
        t.owns(10,90,10)


def test_interrupted_initial_clock_fails_closed_without_stopping_tick():
    monos=iter((1,1.02))
    t=ListenerAncestry(clock=lambda:100,monotonic=lambda:next(monos),birth=lambda _:90)
    with pytest.raises(AncestryUnavailable,match="initial wall clock"):
        t.owns(10,90,10)
