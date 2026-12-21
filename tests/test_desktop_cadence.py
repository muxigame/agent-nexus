"""Content-free cadence and existing Fence behavior with a virtual clock."""

import asyncio
import json

import pytest

from agent_nexus import vnc
from agent_nexus.vnc_cadence import SendCadence, VIEWER_LIMITS


def test_keeps_the_two_second_active_gap_and_open_tail_without_double_counting():
    stats = vnc.SessionStats(0)
    stats.frame(80, 1 / 60, now=0)
    stats.cadence.observed(True, now=0.05)
    assert stats.cadence.report(2.0)["open_send_gap"] == {
        "state": "observed_pending_change", "at_least_ms": 2000}
    assert stats.cadence.report(2.0)["send_gaps"]["observed_pending_change"] == [0, 0]
    stats.frame(80, 1 / 60, now=2.1)
    assert stats.cadence.report(2.1)["send_gaps"]["observed_pending_change"] == [1, 2100]
    assert stats.cadence.report(2.1)["open_send_gap"] is None
    assert not stats.intervals  # old moving-percentile output remains unchanged


@pytest.mark.parametrize(("cadence", "kind"), [
    ([n / 10 for n in range(1, 20)], "observed_still"),
    ([0.1, 1.9], "unknown"),
    ([], "unknown"),
])
def test_does_not_turn_a_static_screen_or_missing_observations_into_latency(cadence, kind):
    observation = SendCadence()
    observation.sent(0.0)
    for at in cadence:
        observation.observed(False, at)
    assert observation.report(2.0)["open_send_gap"] == {"state": kind, "at_least_ms": 2000}
    observation.sent(2.0)
    stats = observation.report(2.0)
    assert stats["send_gaps"][kind] == [1, 2000]
    assert stats["send_gaps"]["observed_pending_change"] == [0, 0]


def test_surface_or_reconnect_resets_pending_intervals_and_viewer_generation():
    observer = SendCadence()
    observer.sent(0)
    observer.observed(True, 0.1)
    viewer = dict.fromkeys(VIEWER_LIMITS, 1)
    observer.viewer_report(viewer, 0.2)
    observer.boundary()
    observer.sent(3)
    report = observer.report(3)
    assert report["boundaries"] == 1 and report["viewer"] is None
    assert all(stats == [0, 0] for stats in report["send_gaps"].values())
    assert report["open_send_gap"] is None


def test_rejects_old_or_malformed_viewer_and_bounds_numeric_telemetry():
    session = vnc.Session(None, None, "local")
    cadence = session.stats.cadence
    session._ext_message(b'{"t":"fb","rx":10}')  # older renderer
    assert session.feedback.rx == 10 and cadence.viewer is None
    valid = {key: 10 for key in VIEWER_LIMITS}
    for invalid in (None, {"input": "not allowed"}, {**valid, "outGapMs": float("inf")},
                    {**valid, "decodeTimeouts": True}, {**valid, "residenceMs": 600_001}):
        session._ext_message(json.dumps({"t": "fb", "rx": 10, "cadence": invalid}).encode())
    assert cadence.viewer is None
    session._ext_message(json.dumps({"t": "fb", "rx": 10, "cadence": valid}).encode())
    assert cadence.viewer is not None
    cadence.viewer_report({**valid, "residenceMs": 100, "keyRequests": 1_000_000}, vnc.time.monotonic())
    assert cadence.viewer == {**valid, "residenceMs": 100, "decodeTimeouts": 20,
                              "firstBlocked": 20, "keyRequests": 1_000_000}
    assert session.feedback.rx == 10
    assert len(json.dumps(cadence.report(vnc.time.monotonic()))) < 512


def test_default_log_contains_only_fixed_numeric_timing_not_session_contents(caplog):
    import logging

    session = vnc.Session(None, None, "fixture-label-kept-local")
    session.flow.enabled = True
    session.stats.frame(80, 1 / 60, now=0)
    session.stats.cadence.observed(True, now=0.05)
    with caplog.at_level(logging.INFO, logger=vnc.__name__):
        session._log_cadence(2.0)
    assert len(caplog.records) == 1
    record = caplog.records[0].getMessage()
    assert "fixture-label-kept-local" not in record and len(record) < 768
    report = json.loads(record.removeprefix("remote desktop cadence: "))
    assert report["open_send_gap"] == {"state": "observed_pending_change", "at_least_ms": 2000}
    assert report["fence"]["ack_age_ms"] is None


@pytest.mark.parametrize("by_bytes", [True, False])
def test_real_flow_wait_tracks_one_two_second_episode_and_keeps_original_credit(monkeypatch, by_bytes):
    tick = [5.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: tick[0])
    flow = vnc.Flow()
    flow.enabled = True
    if by_bytes:
        reply = flow.fence(vnc.INITIAL_WINDOW)[-8:]
    else:
        for _ in range(vnc.MAX_INFLIGHT):
            reply = flow.fence(1)[-8:]
    waits = []

    async def fake_wait(waiter, budget):
        waiter.close()
        waits.append(budget)
        tick[0] += 1.0
        snapshot = flow.cadence.report(tick[0], flow.inflight[0][2])
        assert snapshot["wait_open_ms"] == snapshot["oldest_inflight_ms"] == 1000 * len(waits)
        if len(waits) == 1:
            raise asyncio.TimeoutError()
        flow.ack(reply)

    monkeypatch.setattr(vnc.asyncio, "wait_for", fake_wait)
    asyncio.run(flow.wait())
    assert flow.bytes == 0 and not flow.inflight
    assert waits == [1.0, 1.0]
    snapshot = flow.cadence.report(7.0)
    assert snapshot["max_rtt_ms"] == snapshot["wait_max_ms"] == 2000
    assert snapshot["wait_ge_100ms"] == 1
    assert snapshot["wait_open_ms"] is None and snapshot["ack_age_ms"] == 0
    assert snapshot["byte_wait_ms"] == (2000 if by_bytes else 0)
    assert snapshot["frame_wait_ms"] == (0 if by_bytes else 2000)
    assert flow.blocked == (2.0 if by_bytes else 0.0)


def test_old_route_replayed_credit_is_released_without_new_confirmation_measurement(monkeypatch):
    tick = [5.0]
    monkeypatch.setattr(vnc.time, "monotonic", lambda: tick[0])
    flow = vnc.Flow()
    token = flow.fence(123)[-8:]
    tick[0] += 1
    flow.ack(token)
    assert flow.cadence.report(6.0)["ack_age_ms"] == 0
    token = flow.fence(123)[-8:]
    flow.new_path()
    tick[0] += 2
    flow.ack(token)
    snapshot = flow.cadence.report(8.0)
    assert snapshot["ack_age_ms"] is None
    assert snapshot["acks"] == 1 and snapshot["max_rtt_ms"] == 1000
    assert flow.bytes == 0
