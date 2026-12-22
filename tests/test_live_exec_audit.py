import pytest

from agent_nexus.live_exec_audit import LiveExecAudit


def test_principal_and_device_are_required_for_every_event():
    meter = LiveExecAudit()
    session = meter.open(actor="owner-a", device="alpha", workspace="handle", label="latency")
    assert meter.live(actor="owner-b", device="alpha", workspace="handle") == []
    assert meter.live(actor="owner-a", device="beta", workspace="handle") == []
    for actor, device in [("owner-b", "alpha"), ("owner-a", "beta")]:
        assert meter.started(actor=actor, device=device, workspace="handle", session=session, command="git status") is None
        assert not meter.close(actor=actor, device=device, workspace="handle", session=session)
    execution = meter.started(actor="owner-a", device="alpha", workspace="handle", session=session, command="git status")
    assert execution
    assert meter.started(actor="owner-a", device="alpha", workspace="not-the-handle", session=session, command="git status") is None
    assert not meter.finished(device="beta", session=session, execution=execution, exit_code=0, duration_ms=125)
    assert meter.finished(device="alpha", session=session, execution=execution, exit_code=0, duration_ms=125)


def test_only_exact_public_commands_and_timing_are_returned():
    now = [1.0]
    meter = LiveExecAudit(clock=lambda: now[0])
    session = meter.open(actor="owner", device="a", workspace="handle", label="diagnostics")
    for command in ("git status", "git status; echo sensitive", "python --version --secret=sensitive"):
        execution = meter.started(actor="owner", device="a", workspace="handle", session=session, command=command)
        now[0] += 0.125
        assert meter.finished(device="a", session=session, execution=execution, exit_code=3, duration_ms=125)
        assert not meter.finished(device="a", session=session, execution=execution, exit_code=0, duration_ms=125)
    runs = meter.live(actor="owner", device="a", workspace="handle")
    commands = runs[0]["commands"]
    assert commands[0]["summary"] == "git status"
    assert commands[1]["summary"] == commands[2]["summary"] != commands[0]["summary"]
    assert all(item["exit_code"] == 3 and item["duration_ms"] == 125 for item in commands)
    assert "sensitive" not in repr(runs) and "_start" not in repr(runs)


def test_close_and_expiry_hide_without_dispatch_or_cancel():
    now = [1.0]
    meter = LiveExecAudit(clock=lambda: now[0])
    for close in (True, False):
        session = meter.open(actor="owner", device="a", workspace="handle", label="maintenance", ttl=5)
        execution = meter.started(actor="owner", device="a", workspace="handle", session=session, command="git status")
        if close:
            assert meter.close(actor="owner", device="a", workspace="handle", session=session)
        else:
            now[0] += 5
        assert meter.live(actor="owner", device="a", workspace="handle") == []
        assert not meter.finished(device="a", session=session, execution=execution, exit_code=0, duration_ms=125)
    with pytest.raises(ValueError):
        meter.open(actor="owner", device="a", workspace="handle", label="arbitrary secret", ttl=480)
