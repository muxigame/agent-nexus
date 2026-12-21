import json
import logging

from agent_nexus.vnc_cadence import SendCadence, FenceCadence, CADENCE_MESSAGE
from agent_nexus.session_cadence_log import _allow


def row(host, seq, h, v, e, a):
    host.confirmed(a / 1000, (a - h) / 1000, seq)
    return [seq, v, e]


def test_clock_join_matches_actual_host_peak_and_keeps_relative_boundaries_only():
    f = FenceCadence()
    anchor = row(f, 22, 10000, 1003, 1003, 10010)
    slow = row(f, 25, 15000, 7940, 7940, 16947)
    f.clock_edges([1, [anchor]])
    f.clock_edges([1, [slow]])
    assert f.report(20)["viewer_outer_pair"] == [25, 22, 10, 6937, 1937, 0]
    assert f.report(20)["viewer_fence_peak"] == [25, 1947, None]


def test_clock_reverse_gap_and_visible_log_allowlist():
    f = FenceCadence()
    a = row(f, 5, 0, 2003, 2003, 10)
    s = row(f, 6, 5000, 7003, 7003, 6940)
    f.clock_edges([0, [a, s]])
    assert f.report(7)["viewer_outer_pair"][-2:] == [0, 1930]
    c = SendCadence(); c.commit_report([2,102, [[1900, -1, 2], [2000, 5000, 1]]])
    report = c.report(20); report["fence"] = f.report(20)
    rec = logging.LogRecord("agent_nexus.vnc", 20, "", 1, CADENCE_MESSAGE, (json.dumps(report, separators=(",", ":")),), None)
    assert _allow(rec)


def test_epoch_boundary_stale_rows_slow_anchor_invalid_type_or_unseen_peak_are_unknown():
    f=FenceCadence(); a=row(f, 5, 0, 2003, 2003, 10); s=row(f, 6, 5000, 7003, 7003, 6940)
    f.clock_edges([0,[a]]); f.clock_edges([1,[s]]); assert f.outer_pair is None
    f.clock_edges([1,[[False,0,0]]]); f.clock_edges([1,[a,a]]); assert f.outer_pair is None
    f.boundary(); f.clock_edges([1,[a,s]]); assert f.outer_pair is None
    a=row(f,7,10000,8000,8000,10150); s=row(f,8,15000,13000,13000,17500)
    f.clock_edges([2,[a,s]]); assert f.outer_pair is None


def test_commit_stays_bounded_and_boundary_resets():
    c=SendCadence()
    for i in range(10): c.commit_report([1,1,[[2000,i+5000,2]]])
    assert c.paint_count == 10 and len(c.paint_rows)==8 and c.paint_rows[0][1]==5002
    for bogus in ([1,1,[[0,0,2]]],[1,1,[[1999,-4,1]]],[1,1,[[1000,-1,True]]],[1,True,[]],[1,1,["pixels"]]):
        c.commit_report(bogus)
    assert c.paint_count==10
    c.boundary(); assert "viewer_canvas" not in c.report(10)


def test_real_join_rejects_reverse_js_admission_and_impossible_ordered_legs():
    for v in (500, 1100):
        f=FenceCadence()
        a=row(f, 5, 0, 1000, 1000, 10)
        s=row(f, 6, 1000, v, v, 2940)
        f.clock_edges([1,[a,s]])
        assert f.rtt_peak == [6, 1940, None]
        assert "viewer_outer_pair" not in f.report(3)


def test_canvas_report_is_visibly_current_window_independent_of_matching_fences():
    c=SendCadence()
    c.commit_report([20,5,[[2000,-1,2],[2000,5000,2]]])
    c.commit_report([20,3,[]])
    assert c.report(20)["viewer_canvas"] == [20,8,[[2000,-1,2],[2000,5000,2]]]
    c.commit_report([21,0,[]])
    assert c.report(21)["viewer_canvas"] == [21,0,[]]
    c.commit_report([22,1,[[1800,-1,0]]])
    assert c.report(22)["viewer_canvas"] == [22,1,[[1800,-1,0]]]
