"""The lane's rate controller (lane.RateController): the rules alone, and the whole sender/receiver loop
against a simulated bottleneck (deterministic, virtual time)."""
from __future__ import annotations

import pytest
from lane_sim import Sim
from net_impair import Impairment

from agent_nexus import lane


def _fb(owd=(0.0,), recv=40_000, pkts=35, lost=0, jb=0, decode=0, sent=None, span=0.05):
    return lane.FbSample(tuple(owd), recv, pkts, lost, span, jb, decode, sent)


def test_decrease_on_queueing_delay_then_hold():
    ctl = lane.RateController(5_000_000, now=0.0)
    ctl.on_feedback(_fb(owd=(10.0,), recv=31_250), 0.05)  # 5 Mbit/s received, the floor at 10 ms
    rate, _ = ctl.on_feedback(_fb(owd=(75.0,), recv=31_250), 0.10)  # qd 65 ms >= 60
    assert ctl.last == "decrease" and rate == pytest.approx(0.85 * 5_000_000, rel=0.02)
    rate2, _ = ctl.on_feedback(_fb(owd=(90.0,), recv=31_250), 0.20)  # held for 300 ms: no second cut
    assert rate2 == rate
    rate3, _ = ctl.on_feedback(_fb(owd=(90.0,), recv=31_250), 0.45)
    assert rate3 < rate


def test_a_rising_queue_of_25_ms_over_three_reports_decreases():
    ctl = lane.RateController(4_000_000, now=0.0)
    ctl.on_feedback(_fb(owd=(0.0,)), 0.05)
    for t, qd in ((0.10, 30.0), (0.15, 30.0), (0.20, 29.0), (0.25, 30.0)):  # 25-60 ms but not rising: hold
        ctl.on_feedback(_fb(owd=(qd,)), t)
        assert ctl.last == "steady"
    ctl.on_feedback(_fb(owd=(33.0,)), 0.30)  # 29 < 30 < 33: rising over three reports
    assert ctl.last == "decrease"


def test_loss_over_ten_percent_decreases_and_fec_follows_loss():
    ctl = lane.RateController(4_000_000, now=0.0)
    assert ctl.fec_level() == 0
    ctl.on_feedback(_fb(pkts=80, lost=20), 0.05)
    assert ctl.last == "decrease"
    for i in range(30):
        ctl.on_feedback(_fb(pkts=98, lost=2), 1 + i * 0.05)
    assert ctl.fec_level() == 1
    for i in range(30):
        ctl.on_feedback(_fb(pkts=95, lost=5), 3 + i * 0.05)
    assert ctl.fec_level() == 2
    for i in range(30):
        ctl.on_feedback(_fb(pkts=89, lost=11), 5 + i * 0.05)
    assert ctl.fec_level() == 3
    for i in range(30):
        ctl.on_feedback(_fb(pkts=85, lost=15), 7 + i * 0.05)
    assert ctl.fec_level() == 4
    for i in range(80):
        ctl.on_feedback(_fb(pkts=100, lost=0), 9 + i * 0.05)
    assert ctl.fec_level() == 0


def test_random_12_percent_isp_loss_without_queueing_does_not_collapse_rate():
    ctl = lane.RateController(4_000_000, now=0.0)
    for i in range(40):
        ctl.on_feedback(_fb(owd=(2.0,), recv=22_000, pkts=88, lost=12, sent=4_000_000), (i + 1) * 0.05)
    assert ctl.fec_level() >= 3
    assert ctl.rate >= 3_500_000, "flat-queue random 12% ISP loss must not panic-cut to 300 kbps"
    # When queueing delay rises alongside 12% loss, congestion backoff still engages immediately.
    before = ctl.rate
    ctl.on_feedback(_fb(owd=(40.0,), recv=22_000, pkts=88, lost=12, sent=4_000_000), 2.10)
    assert ctl.last == "decrease" and ctl.rate < before


def test_increase_multiplicative_then_additive_near_the_last_congestion():
    ctl = lane.RateController(2_000_000, now=0.0)
    t = 0.0
    for _ in range(20):  # 1 s, clean, not app-limited
        t = round(t + 0.05, 6)
        ctl.on_feedback(_fb(recv=int(ctl.rate / 8 * 0.05), sent=ctl.rate), t)
    assert ctl.rate == pytest.approx(2_000_000 * 1.08 ** 5, rel=0.03)
    ctl.congested = ctl.rate
    before = ctl.rate
    for _ in range(20):
        t = round(t + 0.05, 6)
        ctl.on_feedback(_fb(recv=int(ctl.rate / 8 * 0.05), sent=ctl.rate), t)
    assert ctl.rate - before == pytest.approx(300_000, rel=0.15)


def test_hold_on_a_slow_decoder_steps_the_frame_rate_down_and_back():
    ctl = lane.RateController(8_000_000, now=0.0)
    assert ctl.fps() == 60
    rate, fps = ctl.on_feedback(_fb(decode=20), 0.6)  # 20 ms > 0.8 x 16.7 ms
    assert ctl.last == "hold" and fps == 30 and rate == 8_000_000
    _, fps = ctl.on_feedback(_fb(jb=150), 1.2)
    assert fps == 15
    for i in range(50):
        _, fps = ctl.on_feedback(_fb(sent=ctl.rate, recv=int(ctl.rate / 8 * 0.05)), 1.3 + i * 0.05)
    assert fps == 30, "one rung up after 2 s without a hold"
    for i in range(50):
        _, fps = ctl.on_feedback(_fb(sent=ctl.rate, recv=int(ctl.rate / 8 * 0.05)), 4.0 + i * 0.05)
    assert fps == 60


def test_app_limited_does_not_climb_nor_collapse_to_the_received_rate():
    ctl = lane.RateController(6_000_000, now=0.0)
    for i in range(40):  # a still screen: little sent, little received
        rate, _ = ctl.on_feedback(_fb(recv=2_000, sent=200_000), 0.05 * (i + 1))
    assert rate == 6_000_000 and ctl.last == "app-limited"


def test_a_sparse_feedback_period_does_not_turn_a_fast_link_into_a_15_fps_link():
    ctl = lane.RateController(4_000_000, now=0)
    for i in range(5):
        ctl.on_feedback(_fb(owd=(2.0,), pkts=25, sent=4_000_000), (i + 1) * .05)
    # What the host saw on a LAN: a few sparse reports with an inflated delay while the sender's
    # trailing rate still includes the preceding burst, and NO packets actually reported lost.
    for i in range(4):
        ctl.on_feedback(_fb(owd=(20.0 + i * 4,), recv=1100, pkts=1, sent=3_700_000), .55 + i * .05)
    assert ctl.rate >= 2_600_000
    assert ctl.congested is not None
    # Once the encoder is content-limited, a sporadic slow sample is not a congested network.
    limited = ctl.rate
    for i in range(10):
        ctl.on_feedback(_fb(owd=(67.0, 68.0), recv=1100, pkts=2, sent=350_000), .80 + i * .05)
    assert ctl.rate == limited
    assert ctl.fps() > 15


def test_clamps_and_the_frame_rate_ladder():
    assert lane.RateController(10).rate == lane.RateController.MIN_RATE
    assert lane.RateController(1e9).rate == lane.RateController.MAX_RATE
    assert lane.RateController(1_000_000).fps() == 15
    assert lane.RateController(2_000_000).fps() == 30
    assert lane.RateController(3_000_000).fps() == 60


def test_a_5_mbps_bottleneck_converges_with_little_queueing():
    """From 3 Mbit/s into a 5 Mbit/s bottleneck: within 5 s the delivered rate is in 3.5-5 Mbit/s and the
    queueing delay at the bottleneck stays below 60 ms at the 95th percentile."""
    link = Impairment(1, delay=0.02, rate_bps=5_000_000, queue_s=0.3)
    sim = Sim(link, Impairment(2, delay=0.02), rate=3_000_000)
    arrivals = []
    deliver = sim._to_viewer
    sim._to_viewer = lambda packet: (arrivals.append((sim.net.now, len(packet))), deliver(packet))
    sim.run(8.0)

    def rate(a, b):
        return sum(n for t, n in arrivals if a <= t < b) * 8 / (b - a)

    assert 3_500_000 <= rate(5.0, 8.0) <= 5_000_000
    assert 3_500_000 <= rate(4.0, 5.0)
    settled = sorted(link.queue_delays[len(link.queue_delays) // 3:])
    assert settled[int(len(settled) * 0.95)] < 0.060
    sim.check_integrity()
    assert sim.on_time(1.0) > 0.99


def test_the_bottleneck_stepping_down_to_1_mbps_backs_off_within_a_second():
    link = Impairment(3, delay=0.02, rate_bps=5_000_000, queue_s=0.3)
    sim = Sim(link, Impairment(4, delay=0.02), rate=3_000_000)

    def step(s, t):
        if abs(t - 5.0) < 1e-9:
            link.rate_bps = 1_000_000

    sim.run(9.0, hook=step)
    before = [r for t, r, _ in sim.rates if 4.5 <= t < 5.0]
    after = [r for t, r, _ in sim.rates if 5.0 <= t < 6.0]
    assert min(before) > 3_000_000
    assert min(after) <= 1_000_000, "backed off below the new bottleneck within a second"
    assert next(t for t, r, _ in sim.rates if t >= 5.0 and r <= 1_000_000) < 6.0
    late = sorted(link.queue_delays[-200:])
    assert late[len(late) // 2] < 0.1, "and the queue drained afterwards"
    sim.check_integrity()


def test_in_the_hole_the_paths_own_loss_never_cuts_the_rate():
    ctl = lane.RateController(3_300_000, now=0.0)
    ctl.rtt = 0.208
    ctl.set_hole(lane.HoleState(True, None, 0.001, 0.12), 0.0)
    for i in range(1, 100):  # 12 % here, delays that jump about: 0.5 Mbit/s was the end of that
        ctl.on_feedback(_fb(owd=(0.0, 45.0, 60.0), recv=22_000, pkts=88, lost=12, sent=4_000_000), i * 0.05)
    assert ctl.decreases == 0 and ctl.rate >= 6_000_000


def test_in_the_hole_the_rate_follows_the_room_and_comes_back_quickly():
    ctl = lane.RateController(3_300_000, now=0.0)
    ctl.rtt = 0.208
    t = 0.0

    def run(seconds, room, mbps):
        nonlocal t
        for _ in range(int(seconds / 0.05)):
            t += 0.05
            ctl.set_hole(lane.HoleState(True, room, 0.0, 0.09), t)
            ctl.on_feedback(_fb(recv=int(mbps * 1e6 * 0.05 / 8), pkts=60, sent=int(mbps * 1e6)), t)
    run(8, None, 8)
    assert ctl.rate >= 7_000_000
    run(0.5, 1_000_000, 1)
    assert ctl.rate <= 1_000_000
    run(2.0, None, 4)
    assert ctl.rate >= 7_000_000, "a stall is not paid for with minutes of a bad picture"


def test_one_stall_outside_the_hole_takes_at_most_half():
    ctl = lane.RateController(8_000_000, now=0.0)
    ctl.rtt = 0.208
    for i in range(1, 40):
        ctl.on_feedback(_fb(recv=50_000, pkts=60, sent=8_000_000), i * 0.05)
    before = ctl.rate
    ctl.on_feedback(_fb(owd=(500.0,), recv=500, pkts=60, lost=0, sent=8_000_000), 2.05)
    assert ctl.rate >= 0.85 * lane.RateController.CUT_MAX * before


def test_the_loss_a_path_always_has_is_not_congestion():
    ctl = lane.RateController(4_000_000, now=0.0)
    ctl.rtt = 0.208
    import random
    rnd = random.Random(3)
    for i in range(1, 400):
        lost = sum(rnd.random() < 0.13 for _ in range(60))
        ctl.on_feedback(_fb(owd=(0.0, 12.0, 30.0, 8.0), recv=(60 - lost) * 1100, pkts=60 - lost, lost=lost,
                            sent=9_000_000), i * 0.05)
    assert ctl.decreases == 0
