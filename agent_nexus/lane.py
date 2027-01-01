"""UDP media lane (``lane/1``): the endpoint, the host's sender, the viewer's receiver, congestion
control, and one lane per desktop session on each side.

The remote desktop's RFB stream (TCP: a direct tunnel or a relay, end to end encrypted) keeps the
cursor, clipboard, input and the extension messages; with a lane up, the host's H.264 access units go
over UDP straight between the two cores instead (``lane_wire`` packets). A lost packet then costs one
retransmission or an FEC repair inside a frame deadline, never a TCP stall of everything behind it.

Signaling rides the E2E stream as extension messages (vnc.py, rfb_splice.py), each with the lane
negotiation's ``gen`` (messages of an older gen are ignored)::

    viewer core -> host   {"t":"lane-hello","gen","pub","cands","mode"[,"relay":{ip,port,key}][,"hole":1]}
    host -> viewer core   {"t":"lane-offer","gen","sid","pub","cands"[,"relay":1]}  (or lane-close)
    viewer core -> host   {"t":"lane-use","gen","pair"}   the checked pair to send on (again on a better one)
    either way            {"t":"lane-close","gen","why"}
    host -> viewer core   {"t":"lane-video","gen","on","frame"}  in the RFB stream where the video leaves
                          it (on, from lane frame ``frame``) or comes back to it (off)

The viewer *core* is the lane's viewer end (the browser keeps getting RFB: the core puts the lane's
access units back into the stream it forwards, rfb_splice.py). Keys: X25519 per lane, HKDF with the
desktop ticket's digest (lane_wire.keys). Fallback: no checked pair in CHECK_WINDOW, or SILENCE without
an authenticated packet -- the video goes back into the RFB stream with a key frame, and the viewer
asks again after RETRY_EVERY, at most RETRY_MAX times per session.

Relay (``relay-udp/1``, udp_relay.py): with an allocation on a cloud relay's UDP forwarder the viewer adds the
relay's address to its candidates and the allocation (address, key) to the hello; a host that knows relays
adds the same candidate to its offer and says ``relay``: both ends then BIND there, and the relay pair (the
lowest priority) carries the lane until a direct pair answers -- the viewer's ``lane-use`` moves it, the
pseq continuing, and RELAY_RELEASE later the ends stop binding. An older host ignores ``relay``.

The peer tunnel's hole: with a muxi-p2p tunnel open to the host the video shares its punched hole, next to QUIC and
under the same sliding-window code and pacer (``p2p_udp_fn``: the tunnel's datagram bridge on loopback; the hello says
``"hole":1``). No second hole is punched then, the lane adds no parities of its own, and the hole says how much the
video may send (HoleState). Only when nothing comes through it the next hello asks for a path of the lane's own.

The sender, receiver and rate controller are sans-IO (time passed in), so the impairment tests run
them in simulated time; :class:`LaneLink` drives them with asyncio over a :class:`LaneEndpoint`.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import ipaddress
import json
import logging
import math
import os
import secrets
import socket
import struct
import sys
import time
import typing
from collections import OrderedDict, deque
from dataclasses import dataclass

from . import lane_punch as lp
from . import lane_wire as lw

log = logging.getLogger(__name__)


@contextlib.contextmanager
def _high_res_timer():
    """Raise Windows timer resolution from 15.6 ms to 1 ms while a UDP lane pacer is active."""
    if sys.platform != "win32":
        yield
        return
    winmm = None
    try:
        winmm = ctypes.windll.winmm
        if winmm.timeBeginPeriod(1) != 0:
            winmm = None
    except Exception:
        winmm = None
    try:
        yield
    finally:
        if winmm is not None:
            with contextlib.suppress(Exception):
                winmm.timeEndPeriod(1)

FEATURE = "lane/1"
MODES = ("off", "lan", "on")

#: frame deadline: first arrival + clamp(srtt + 2 rttvar + 2 frame intervals + 10 ms, MIN, MAX) -- room for
#: the frame's own spread, the gap detection and one retransmission
DEADLINE_MIN, DEADLINE_MAX = 0.040, 0.150
#: on a long path (an ocean: 200 ms) DEADLINE_MAX is less than the one round trip a retransmission takes, and
#: every loss the parities did not cover cost a key frame: there a frame waits its round trip and
#: DEADLINE_ROOM, up to DEADLINE_LONG (:func:`deadline_max`)
DEADLINE_ROOM, DEADLINE_LONG = 0.080, 0.450
#: a round trip from here on: a retransmission is felt, so the parities are sized to make it rare
#: (:func:`parities_for`: at most one group in 1 / FEC_MISS lost for good, for at least FEC_LOSS_FLOOR loss)
LONG_RTT = 0.100
FEC_MISS = 1e-3
FEC_LOSS_FLOOR = 0.01
FEC_PARITIES_MAX = 10
#: the peer tunnel's datagram bridge carries the video only when its round trip is at most this -- unless both
#: ends share the punched hole between QUIC and the video (see muxi-p2p's SharedHole)
TUNNEL_RTT_MAX = 0.080
#: a missing pseq is NACKed once REORDER_DISTANCE later ones arrived and it is reorder_wait old
REORDER_DISTANCE = 3
REORDER_WAIT = 0.005
REORDER_WAIT_MAX = 0.040
FB_INTERVAL = 0.05
FB_PACKETS = 32
PLI_MIN = 0.150
#: a frame whose packets keep coming is given up only when none came for its budget, at most this long after its
#: first: on a line of 1 Mbit/s 250 KB (a key frame, or a delta after a page was scrolled) need 2 s, and given
#: up half way a key frame takes its place, as large, which goes the same way
ARRIVING_MAX = 3.0
RTX_BYTES = 4 << 20
RTX_MAX = 2
PACER_FACTOR = 1.25
PACER_BURST = 0.008
PACER_AGE = 0.150
KEY_BOOST = 4.0
SAFETY_IDR = 10.0
KEY_GAP = 0.3
KEEPALIVE = 0.25
SILENCE = 2.0
#: a sound datagram's packets (20 ms each): its own and the ones before it
SOUND_COPIES = 3
#: the hole speaks after every report of the far end while video goes through it (at most 0.1 s apart)
HOLE_STATE_LIFE = 5.0
CHECK_WINDOW = lp.CHECK_WINDOW
OFFER_WAIT = 5.0
RETRY_EVERY = 30.0
RETRY_MAX = 5
#: a lane that was up but died before WORKED_AFTER is asked for again after RETRY_EVERY, then twice as long
#: every further time, up to RETRY_SLOWEST (each one costs two key frames; a path that recovers is used again)
WORKED_AFTER = 60.0
RETRY_SLOWEST = 600.0
#: a cloud relay's forwarder (udp_relay.py): BIND every REBIND (every REBIND_FAST while the relay pair in use
#: has been quiet for REBIND_QUIET: a NAT that rebound is caught before SILENCE); a BIND's token is good for
#: BIND_LIFE (unix seconds, room for clock skew); RELAY_RELEASE on a direct pair and the ends stop binding,
#: so the allocation expires; the viewer waits at most RELAY_WAIT for one before it says hello without
REBIND = 10.0
REBIND_FAST = 0.5
#: BIND this often until the relay pair is checked (a lost first BIND must not cost the CHECK_WINDOW)
REBIND_CHECKING = 0.25
REBIND_QUIET = 0.75
BIND_LIFE = 60
RELAY_RELEASE = 5.0
RELAY_WAIT = 3.0
_U32 = 0xFFFFFFFF


def _before(a: int, b: int) -> bool:
    """Frame number ``a`` is older than ``b`` (modulo 2**32)."""
    return a != b and ((b - a) & _U32) < 1 << 31


def deadline_max(rtt: float) -> float:
    """The longest a frame may take on a path with this round trip: room for one retransmission."""
    return min(max(DEADLINE_MAX, rtt + DEADLINE_ROOM), max(DEADLINE_MAX, DEADLINE_LONG))


def parities_for(span: int, loss: float) -> int:
    """The fewest Reed-Solomon parities that let at most FEC_MISS of the groups of ``span`` fragments lose more
    packets than they can repair, with every packet (parities too) lost at the rate ``loss``."""
    loss = min(0.5, max(FEC_LOSS_FLOOR, loss))
    for parities in range(1, FEC_PARITIES_MAX):
        sent = span + parities
        kept = sum(math.comb(sent, k) * loss ** k * (1 - loss) ** (sent - k) for k in range(parities + 1))
        if 1 - kept <= FEC_MISS:
            return parities
    return FEC_PARITIES_MAX


def mode_of(value) -> str:
    return value if value in MODES else "off"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- congestion control

@dataclass(frozen=True)
class HoleState:
    """What the punched hole of the peer tunnel says about the path (muxi-p2p's SharedHole.State), many times
    a second while video goes through it. ``coded``: the video is under the hole's sliding-window code, next to
    QUIC: the path's own loss is repaired there. ``room``: bit/s the hole has for video, None while the path
    shows no limit. ``queue``: seconds packets wait in the network."""
    coded: bool = False
    room: float | None = None
    queue: float = 0.0
    loss: float = 0.0

    @classmethod
    def parse(cls, body) -> HoleState | None:
        def number(key: str) -> float:
            value = body.get(key)
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and 0 <= value < 1e12 else 0.0
        if not isinstance(body, dict):
            return None
        return cls(body.get("coded") is True, number("room") or None, number("queue_ms") / 1000, number("loss"))


@dataclass
class FbSample:
    """What one FB report says, from the sender's side: one-way delays of the sampled packets (ms, with
    an unknown constant clock offset: only differences count), counters since the previous report."""
    owd_ms: tuple = ()
    recv_bytes: int = 0
    recv_pkts: int = 0
    lost_pkts: int = 0
    span: float = FB_INTERVAL
    jb_ms: float = 0.0
    decode_ms: float = 0.0
    sent_bps: float | None = None


class RateController:
    """Delay-based rate control (pure): queueing delay qd = owd - min(owd over OWD_WINDOW).

    On each report, in order: DECREASE (qd >= 60 ms, or >= 25 ms and rising 3 reports, or loss > 10 %)
    to 0.85 x the received rate and hold 300 ms; HOLD (the viewer's decode time over 0.8 frame intervals
    or its jitter buffer over 120 ms: also a lower frame rate); INCREASE (qd < 15 ms and loss < 2 %) x1.08
    every 200 ms, +0.3 Mbit/s a second near the last congested rate. The measured delivery rate caps
    increases, not the current rate (sparse feedback is not loss). A delay-only cut is bounded and
    ignored when the sender is app-limited. Frame rate: 60 / 30 / 15 by rate. Loss a path always has
    (``usual``) with a flat queue is its own, not congestion: the rate still climbs, to FLAT_LOSS_RATE.

    Inside the peer tunnel's hole (``hole``, HoleState with ``coded``) one place decides what the path
    carries, for QUIC and the video together: the hole. It repairs the losses and says how much room there
    is; the rate follows that and is never cut for loss or delay seen here -- those are the hole's repairs
    at work, and a second controller on top once held the video at 0.5 Mbit/s on a line that had no queue."""

    MIN_RATE = 300_000
    MAX_RATE = 30_000_000
    OWD_WINDOW = 10.0
    RECV_WINDOW = 0.25
    LOSS_WINDOW = 0.5
    QD_DECREASE, QD_RISING, QD_INCREASE = 60.0, 25.0, 15.0
    LOSS_DECREASE, LOSS_DECREASE_UNCONGESTED, LOSS_INCREASE = 0.10, 0.195, 0.02
    #: the loss rule needs this many packets in LOSS_WINDOW: one packet late from a slower pair at the start
    #: (a relay's, while a direct probe already arrived) is not 33 % loss
    LOSS_MIN_PACKETS = 20
    #: a line from China to the US lost 7.0, 7.6 and 7.9 % at 1.5, 4 and 8 Mbit/s, with a flat queue
    FLAT_LOSS_RATE = 8_000_000
    #: one cut takes at most this much off: a stall of half a second (Wi-Fi) delivers next to nothing, which
    #: says nothing about the path; a path that really got thinner is cut again 0.3 s later
    CUT_MAX = 0.5
    #: the hole's room is for whole packets on the wire; the rate keeps this much below it
    ROOM_SHARE = 0.92
    REGAIN_FACTOR = 1.35
    #: with little on the screen nothing proves a higher rate: up to here, or twice what was carried lately
    UNPROVEN_RATE = 4_000_000
    HOLD_AFTER_DECREASE = 0.3
    INCREASE_EVERY = 0.2
    INCREASE_FACTOR = 1.08
    ADDITIVE_BPS = 300_000
    LADDER = (60, 30, 15)

    def __init__(self, rate: float = 3_000_000, now: float = 0.0, interval: float = 1 / 60):
        self.rate = _clamp(float(rate), self.MIN_RATE, self.MAX_RATE)
        self.interval = interval
        self.rtt = 0.05  # the path's (LaneSender.set_rtt)
        self.owd: deque = deque()  # (t, owd): increasing owd from the window's minimum
        self.qd = 0.0
        self.qds: deque = deque(maxlen=3)
        self.hold_until = -math.inf
        self.inc_at = now
        self.congested: float | None = None
        self.recv: deque = deque()  # (t, bytes, span)
        self.losses: deque = deque()  # (t, received, lost) over LOSS_WINDOW
        self.loss = 0.0  # smoothed
        self.last_loss = 0.0
        self.fps_cap = self.LADDER[0]
        self.fps_at = now
        self.held_at = -math.inf
        self.app_limited = False
        self.key_until = -math.inf
        self.last = "start"
        self.decreases = 0
        self.hole: HoleState | None = None
        self.usual: float | None = None  # the loss this path has anyway
        self.proven = 0.0  # the highest rate that arrived lately
        self.good = 0.0  # the rate before the last cut: back there without the proof a full sender gives

    def set_hole(self, hole: HoleState | None, now: float) -> None:
        """The hole spoke (None: the video is not in one that repairs it). Less room counts at once."""
        self.hole = hole if hole is not None and hole.coded else None
        if self.hole is not None and self.rate > self._ceiling():
            self._cut(self._ceiling(), now, "room")

    def _ceiling(self) -> float:
        """The highest rate the hole has room for."""
        room = self.hole.room
        return self.MAX_RATE if room is None else _clamp(self.ROOM_SHARE * room, self.MIN_RATE, self.MAX_RATE)

    def _cut(self, rate: float, now: float, why: str = "decrease") -> None:
        self.rate = rate
        self.inc_at = now
        self.last = why
        self.decreases += 1

    def r_recv(self) -> float | None:
        span = sum(s for _, _, s in self.recv)
        return sum(b for _, b, _ in self.recv) * 8 / span if span > 0 else None

    def fps(self) -> int:
        base = 60 if self.rate >= 3_000_000 else 30 if self.rate >= 1_200_000 else 15
        if self.hole is not None:
            return min(base, self.fps_cap)
        # Under heavy cross-border random loss (>7%), cap at 30 fps so RS FEC has ample headroom
        # and each second exposes half as many P-frame boundaries to burst drops.
        # (On a long path the parities follow the loss, see parities_for: there up to 12 %.)
        if self.loss > (0.07 if self.rtt < LONG_RTT or self.qd >= self.QD_RISING else 0.12):
            base = min(base, 30)
        return min(base, self.fps_cap)

    def fec_level(self) -> int:
        """Parities per 10 fragments by smoothed loss: 0 (<1%), 1 (<=3%), 2 (<=7%), 3 (<=12%), 4 (>12%).

        High-overhead FEC (3-4 parities) is used only when queueing delay is low (random ISP loss);
        pouring 30-40% extra parity into a congested bottleneck queue would slow queue drain.
        """
        if self.loss < 0.01:
            return 0
        if self.loss <= 0.03:
            return 1
        if self.loss <= 0.07 or self.qd >= self.QD_RISING:
            return 2
        if self.loss <= 0.12:
            return 3
        return 4

    def on_feedback(self, fb: FbSample, now: float) -> tuple[int, int]:
        keyed = now < self.key_until  # a key frame's own burst queues briefly: no delay-based cut for it
        if fb.owd_ms:
            for value in fb.owd_ms:
                while self.owd and self.owd[-1][1] >= value:
                    self.owd.pop()
                self.owd.append((now, value))
            while self.owd and self.owd[0][0] < now - self.OWD_WINDOW and len(self.owd) > 1:
                self.owd.popleft()
            floor = self.owd[0][1]
            # a queue delays every packet, jitter only some: the quicker quarter of the report tells
            quick = sorted(fb.owd_ms)[:max(1, len(fb.owd_ms) // 4)]
            self.qd = max(0.0, sum(quick) / len(quick) - floor)
            if not keyed:
                self.qds.append(self.qd)
        self.losses.append((now, fb.recv_pkts, max(0, fb.lost_pkts)))
        while len(self.losses) > 1 and self.losses[0][0] < now - self.LOSS_WINDOW:
            self.losses.popleft()
        total = sum(r + lo for _, r, lo in self.losses)
        loss = sum(lo for _, _, lo in self.losses) / total if total > 0 else 0.0
        self.last_loss = loss
        self.loss = 0.8 * self.loss + 0.2 * loss
        if fb.span > 0:
            self.recv.append((now, fb.recv_bytes, fb.span))
        while self.recv and self.recv[0][0] < now - self.RECV_WINDOW and len(self.recv) > 1:
            self.recv.popleft()
        received = self.r_recv()
        self.proven = max(received or 0.0, self.proven * math.exp(-max(0.0, fb.span) / 30))
        self.app_limited = fb.sent_bps is not None and fb.sent_bps < 0.6 * self.rate
        decode_slow = fb.decode_ms > 0.8 * self.interval * 1000
        judged = total >= self.LOSS_MIN_PACKETS  # fewer packets say nothing about the loss
        if self.hole is not None:
            return self._in_hole(fb, now, decode_slow, loss if judged else 0.0)
        previous_rate = self.rate
        rising = len(self.qds) == 3 and self.qds[0] < self.qds[1] < self.qds[2]
        delayed = not keyed and not self.app_limited and (
            self.qd >= self.QD_DECREASE or (self.qd >= self.QD_RISING and rising))
        lossy = judged and self._congested_loss(loss, total)
        if now >= self.hold_until and (delayed or lossy):
            # what got through says what the path carries -- unless the sender sent little (app-limited)
            base = received if received and not self.app_limited else self.rate
            if not lossy and self.qd < self.QD_DECREASE:
                # Sparse delivery samples and a slight delay rise can coincide without loss while
                # a scene stops moving or an encoder reconfigures. Step down, don't collapse.
                # A deep queue or substantial loss still needs an immediate, larger cut.
                base = max(base, 0.8 * self.rate)
            base = max(base, self.CUT_MAX * self.rate)
            self.good = max(self.rate, 0.9 * self.good)
            self.congested = base
            self.hold_until = now + self.HOLD_AFTER_DECREASE
            self._cut(0.85 * min(base, self.rate), now)
        elif decode_slow or fb.jb_ms > (120 if self.rtt < LONG_RTT else 1000 * deadline_max(self.rtt)):
            self._slow_viewer(now)
        elif self.qd < self.QD_INCREASE \
                and (loss < self.LOSS_INCREASE or (loss <= 0.16 and self.rate < self.FLAT_LOSS_RATE)) \
                and now >= self.hold_until and not keyed:
            if self.app_limited and self.rate >= 0.9 * self.good:
                self.inc_at = now
                self.last = "app-limited"
            elif now - self.inc_at >= self.INCREASE_EVERY - 1e-6:
                elapsed = min(1.0, now - self.inc_at)
                if loss >= self.LOSS_INCREASE:
                    # Flat-queue random ISP loss: gently recover up to FLAT_LOSS_RATE after any spike cut.
                    self.rate = min(self.FLAT_LOSS_RATE, self.rate + self.ADDITIVE_BPS * elapsed)
                elif self.congested and abs(self.rate - self.congested) <= 0.15 * self.congested:
                    self.rate += self.ADDITIVE_BPS * elapsed
                else:
                    self.rate *= self.INCREASE_FACTOR ** (elapsed / self.INCREASE_EVERY)
                self.inc_at = now
                self.last = "increase"
        else:
            self.last = "steady"
        high = self.MAX_RATE
        if received and not self.app_limited:
            high = min(high, max(1.5 * received, previous_rate))
        return self._settle(high, now)

    def _settle(self, high: float, now: float) -> tuple[int, int]:
        """A feedback's outcome: the rate, at most ``high``, and the frame rate."""
        self.rate = _clamp(self.rate, self.MIN_RATE, high)
        if self.fps_cap < self.LADDER[0] and now - self.held_at >= 2.0 and now - self.fps_at >= 2.0:
            higher = [f for f in self.LADDER if f > self.fps_cap]
            self.fps_cap = higher[-1] if higher else self.LADDER[0]
            self.fps_at = now
        return int(self.rate), self.fps()

    def _congested_loss(self, loss: float, total: int) -> bool:
        """Is this loss more than the path always has? Judged against ``usual``, learned slowly while there is
        no queue, with room for chance: of 40 packets on a line that loses 9 %, 8 are lost now and then."""
        if self.usual is None:
            self.usual = min(loss, self.LOSS_DECREASE / 2)
        elif self.qd < self.QD_RISING:
            self.usual += (loss - self.usual) * 0.01
        if self.qd >= self.QD_RISING:
            return loss > self.LOSS_DECREASE  # a queue and loss together: full, whatever is usual
        usual = min(self.usual, 0.3)
        chance = 3 * math.sqrt(max(usual, 0.02) * (1 - usual) / total)
        more = loss > max(self.LOSS_DECREASE, 1.5 * usual + chance)
        return more and (self.qd >= self.QD_INCREASE or loss > self.LOSS_DECREASE_UNCONGESTED)

    def _slow_viewer(self, now: float) -> None:
        """The viewer decodes too slowly: no higher rate, and fewer frames."""
        self.last = "hold"
        self.held_at = now
        self.inc_at = now
        if now - self.fps_at >= 0.5:
            lower = [f for f in self.LADDER if f < self.fps()]
            if lower:
                self.fps_cap = lower[0]
            self.fps_at = now

    def _in_hole(self, fb: FbSample, now: float, decode_slow: bool, loss: float) -> tuple[int, int]:
        """The rate for video under the hole's code: up while the hole has room, down only with it
        (:meth:`set_hole`) -- or when much is lost in spite of the repairs, which only the hole's own
        limit or a broken path does."""
        if loss > self.LOSS_DECREASE_UNCONGESTED and now >= self.hold_until:
            self.hold_until = now + max(self.HOLD_AFTER_DECREASE, self.rtt)
            self._cut(0.85 * self.rate, now)
        elif decode_slow or fb.jb_ms > 1000 * deadline_max(self.rtt):
            self._slow_viewer(now)
        elif now >= self.hold_until and self.hole.queue < self.QD_INCREASE / 1000:
            high = self._ceiling()
            if self.app_limited:
                high = min(high, max(self.UNPROVEN_RATE, 2 * self.proven))
            elapsed = min(1.0, now - self.inc_at)
            if self.rate >= high:
                self.inc_at = now
                self.last = "app-limited" if self.app_limited else "steady"
            elif elapsed >= self.INCREASE_EVERY - 1e-6:
                # quickly back to what this path carried lately, then on with care
                factor = self.REGAIN_FACTOR if self.rate < self.proven else self.INCREASE_FACTOR
                self.rate = min(high, self.rate * factor ** (elapsed / self.INCREASE_EVERY))
                self.inc_at = now
                self.last = "increase"
        else:
            self.last = "steady"
        return self._settle(self._ceiling(), now)


# --------------------------------------------------------------------------- the host's sender

class _Sent:
    __slots__ = ("at", "count", "msg", "size")

    def __init__(self, msg, at: float):
        self.msg, self.at, self.count = msg, at, 0
        self.size = len(msg.payload)

    def wanted(self, arrival: float) -> bool:
        """The viewer asks again only while it still waits for the frame: at most ARRIVING_MAX."""
        return arrival < self.at + ARRIVING_MAX


class LaneSender:
    """Host side (sans-IO): access units in (``submit``), paced datagrams out (``poll``), the viewer's
    NACK / FB / PLI in (``on_message``).

    Pacer: a token bucket at PACER_FACTOR x the rate with a PACER_BURST burst; a key frame may take two
    frame intervals. Queue older than PACER_AGE: flushed, and a key frame asked for (``on_key``). The
    retransmit buffer keeps ARRIVING_MAX and a round trip, up to RTX_BYTES; a fragment is sent again at most
    RTX_MAX times and only when that copy arrives within ARRIVING_MAX of the first (the viewer has given the
    frame up by then). Under more than 3 % loss the first retransmission goes twice, except in the peer
    tunnel's hole, which repairs the copies too."""

    def __init__(self, cipher: lw.LaneCipher, *, gen: int = 0, rate: float = 3_000_000, fps: int = 60,
                 now: float | None = None, on_key=None, on_rate=None):
        now = time.monotonic() if now is None else now
        self.cipher = cipher
        self.gen = gen & 0xFF
        self.ctl = RateController(rate, now, 1 / max(1, fps))
        self.interval = 1 / max(1, fps)
        self.queue: deque = deque()  # (enqueued at, msg, wire size)
        self.queued = 0  # bytes in the queue
        self.urgent: deque = deque()  # _Sent entries to send again
        self.rtx: OrderedDict[int, _Sent] = OrderedDict()
        self.rtx_bytes = 0
        self.sent_at: OrderedDict[int, int] = OrderedDict()  # pseq -> ms (for one-way delays)
        self.wire: deque = deque()  # (t, bytes) sent, for the app-limited test
        self.frame = 0
        self.tokens = 0.0
        self.tok_at = now
        self.boost = 0.0
        self.boost_until = -math.inf
        self.rtt = 0.05
        self.last_key = now  # the first frame on the lane is a key frame (the switch asks for it)
        self.last_key_frame: int | None = None
        self.key_size = 0  # bytes of the last key frame
        self.key_tx = 0.0
        self.key_req = -math.inf
        self.on_key = on_key
        self.on_rate = on_rate
        self.prev_fb: lw.Feedback | None = None
        self.prev_fb_at = now
        self.owd_base: int | None = None
        self.stats = {"frames": 0, "packets": 0, "bytes": 0, "rtx": 0, "nacked": 0, "flushes": 0, "plis": 0,
                      "keys": 0}

    @property
    def rate(self) -> int:
        return int(self.ctl.rate)

    @property
    def fps(self) -> int:
        return self.ctl.fps()

    def set_rtt(self, rtt: float) -> None:
        self.rtt = self.ctl.rtt = rtt

    def set_hole(self, hole: HoleState | None, now: float) -> None:
        old = (self.rate, self.fps)
        self.ctl.set_hole(hole, now)
        self._tell(old)

    def _tell(self, old: tuple[int, int]) -> None:
        if (self.rate, self.fps) != old and self.on_rate is not None:
            self.on_rate(self.rate, self.fps)

    def _fec_params(self, key: bool, frag_count: int = 10) -> tuple[int, int, bool]:
        """(group, parities, use_rs) for lane_wire FEC based on current fec_level().

        Levels 0-2 use lightweight interleaved XOR; levels 3-4 (>7% random ISP loss) use
        GF(256) Cauchy Reed-Solomon so ANY ``parities`` lost packets per group are recovered
        in 0 extra RTT without XOR stripe collisions. On a long path (LONG_RTT) every level is RS,
        sized by parities_for(): even 1% loss there is a freeze a second when only a round trip repairs it.
        In the peer tunnel's hole its sliding window repairs the loss: parities here would pay for it twice.
        """
        if self.ctl.hole is not None:
            return (10, 0, False)
        if self.rtt >= LONG_RTT:
            # (the smoothed loss trails a change: the last half second's counts when it is worse)
            return (10, parities_for(min(10, max(1, frag_count)), max(self.ctl.loss, self.ctl.last_loss)), True)
        level = self.ctl.fec_level()
        if level == 0:
            return (8, 1, False) if key else (10, 0, False)
        if level == 1:
            return (8, 1, False) if key else (10, 1, False)
        if level == 2:
            return (10, 2, False)
        # RS FEC for high cross-border random loss (7-16%+):
        # Small frames need a minimum floor of 4-5 parities because binomial variance is wider on small N.
        span = min(10, max(1, frag_count))
        if level == 3:
            parities = max(4, int(math.ceil(span * 0.6))) if not key else max(5, int(math.ceil(span * 0.7)))
            return (10, min(10, parities), True)
        parities = max(5, int(math.ceil(span * 0.8))) if not key else max(6, int(math.ceil(span * 0.9)))
        return (10, min(12, parities), True)

    def media_rate(self) -> int:
        """The encoder's bit rate: 0.9 x the lane's rate, less what the FEC parities add."""
        group, parities, _use_rs = self._fec_params(key=False, frag_count=10)
        overhead = 1.0 + (parities / group if parities else 0.0)
        return int(0.9 * self.ctl.rate / overhead)

    def submit(self, au: bytes, key: bool, cap_ts_ms: int | None = None, now: float | None = None,
               reset: bool | None = None) -> int:
        """Queue one access unit; returns its frame number."""
        now = time.monotonic() if now is None else now
        cap_ts_ms = int(now * 1000) if cap_ts_ms is None else cap_ts_ms
        frags = lw.fragment(au, self.frame, cap_ts_ms, key=key, reset=key if reset is None else reset, gen=self.gen)
        group, parities, use_rs = self._fec_params(key=key, frag_count=len(frags))
        fec = (lw.rs_fec_for(frags, group, parities) if use_rs else lw.fec_for(frags, group, parities)) if parities else []
        for msg in (*frags, *fec):
            size = len(msg.payload if isinstance(msg, lw.Media) else msg.parity) + 60
            self.queue.append((now, msg, size))
            self.queued += size
        if key:
            self.last_key = now
            self.last_key_frame = self.frame
            self.stats["keys"] += 1
            self.key_size = sum(len(m.payload) for m in frags)
            size = self.key_size * 8
            # over two frame intervals, but never faster than KEY_BOOST x the rate (a thin link would only
            # queue it): what the link needs to carry it is key_tx
            self.boost = min(size / (2 * self.interval), self._key_rate(), self._room())
            self.key_tx = size / max(self.boost, PACER_FACTOR * self.ctl.rate)
            self.boost_until = now + self.key_tx
            self.ctl.key_until = now + self.key_tx + self.rtt
        number = self.frame
        self.frame = (self.frame + 1) & _U32
        self.stats["frames"] += 1
        return number

    def request_key(self, now: float, force: bool = False) -> bool:
        if not force and now - self.key_req < KEY_GAP:
            return False
        self.key_req = now
        if self.on_key is not None:
            self.on_key()
        return True

    def _pace_rate(self, now: float) -> float:
        rate = PACER_FACTOR * self.ctl.rate
        if self.ctl.hole is not None:  # as fast as the path showed it can: a frame is there sooner, not more is sent
            rate = max(rate, self._key_rate())
        elif now < self.boost_until or (self.queue and self.queue[0][1].flags & lw.F_KEY):
            rate = max(rate, self.boost)
        return min(rate, self._room())

    def _key_rate(self) -> float:
        """How fast a key frame may go. The hole's limit only answers what was sent a round trip ago: while
        nothing shows what the path carries, 250 KB at four times the rate would overrun a thin one."""
        rate = KEY_BOOST * self.ctl.rate
        return rate if self.ctl.hole is None else min(rate, max(PACER_FACTOR * self.ctl.rate, 2 * self.ctl.proven))

    def _room(self) -> float:
        """What the hole takes without a queue of its own: what waits there for too long is dropped."""
        hole = self.ctl.hole
        return math.inf if hole is None or hole.room is None else max(RateController.MIN_RATE, hole.room)

    def backlog(self, now: float | None = None) -> float:
        """Seconds the pacer needs for what is queued."""
        now = time.monotonic() if now is None else now
        queued = self.queued + sum(e.size + 60 for e in self.urgent)
        return queued * 8 / self._pace_rate(now)

    def poll(self, now: float) -> list[bytes]:
        out: list[bytes] = []
        if self.queue and now - self.queue[0][0] > PACER_AGE:
            self._flush(now)
        if now - self.last_key >= SAFETY_IDR:
            self.request_key(now)
        rate = self._pace_rate(now)
        burst = max(rate / 8 * PACER_BURST, 2 * lw.MAX_PACKET)
        self.tokens = min(burst, self.tokens + (now - self.tok_at) * rate / 8)
        self.tok_at = now
        while (self.urgent or self.queue) and self.tokens > 0:
            if self.urgent:
                entry = self.urgent.popleft()
                if not entry.wanted(now + self.rtt / 2):
                    continue
                msg = entry.msg.rtx()
                self.stats["rtx"] += 1
            else:
                _, msg, size = self.queue.popleft()
                self.queued -= size
                entry = _Sent(msg, now) if isinstance(msg, lw.Media) else None
            packet = self.cipher.seal_msg(msg)
            pseq = self.cipher.next_pseq - 1
            self.tokens -= len(packet)
            self._sent(pseq, len(packet), now)
            if entry is not None:
                self.rtx[pseq] = entry
                self.rtx_bytes += entry.size
            out.append(packet)
        while self.rtx:
            pseq, entry = next(iter(self.rtx.items()))
            if entry.at >= now - self.rtt - ARRIVING_MAX and self.rtx_bytes <= RTX_BYTES:
                break
            self.rtx.popitem(last=False)
            self.rtx_bytes -= entry.size
        return out

    def _flush(self, now: float) -> None:
        """The pacer-age flush: what waited longer than PACER_AGE goes, and a key frame is asked for --
        except the packets of a key frame still queued (flushing those would only ask for the next one,
        which a thin link cannot carry in time either: a loop of flushes) and the deltas after it, which
        reference it (dropping those would leave the receiver a gap to freeze on until its PLI). Nor when
        the key frame would take longer than what waits: 300 KB of it in place of one 60 KB delta."""
        key_frame = next((m.frame for _, m, _ in reversed(self.queue) if m.flags & lw.F_KEY), None)
        if key_frame is not None:
            kept = [item for item in self.queue if not _before(item[1].frame, key_frame)]
        else:
            kept = list(self.queue) if self.queued < self.key_size else []
        if len(kept) == len(self.queue):  # waited long, all of it needed: stays
            self.queue = deque((now, msg, size) for _, msg, size in kept)
            return
        self.queue = deque(kept)
        self.queued = sum(size for _, _, size in kept)
        self.stats["flushes"] += 1
        if key_frame is None:
            self.request_key(now, force=True)

    def seal(self, msg, now: float) -> bytes:
        """A control packet (PROBE / PONG / BYE) for the link. The checks have a pseq sequence of their own
        (lane_wire.CHECK_TYPES): no send time is kept for them -- FB samples name the main sequence."""
        packet = self.cipher.seal_msg(msg)
        check = msg.ptype in lw.CHECK_TYPES
        self._sent(None if check else self.cipher.next_pseq - 1, len(packet), now)
        return packet

    def _sent(self, pseq: int | None, size: int, now: float) -> None:
        if pseq is not None:
            self.sent_at[pseq & _U32] = int(now * 1000) & _U32
            if len(self.sent_at) > 16384:
                self.sent_at.popitem(last=False)
        self.wire.append((now, size))
        while self.wire and self.wire[0][0] < now - 0.5:
            self.wire.popleft()
        self.stats["packets"] += 1
        self.stats["bytes"] += size

    def next_wake(self, now: float) -> float:
        wake = self.last_key + SAFETY_IDR
        if self.urgent or self.queue:
            wake = now if self.tokens > 0 else now + (-self.tokens) * 8 / self._pace_rate(now) + 0.0005
            if self.queue:
                wake = min(wake, self.queue[0][0] + PACER_AGE)
        return wake

    def on_message(self, msg, now: float) -> None:
        if isinstance(msg, lw.Nack):
            for pseq in msg.pseqs:
                entry = self.rtx.get(pseq)
                if entry is None or entry.count >= RTX_MAX or not entry.wanted(now + self.rtt / 2):
                    continue
                copies = 2 if entry.count == 0 and self.ctl.loss > 0.03 and self.ctl.hole is None else 1
                for _ in range(copies):
                    self.urgent.append(entry)
                entry.count += copies
                self.stats["nacked"] += 1
        elif isinstance(msg, lw.Feedback):
            self._feedback(msg, now)
        elif isinstance(msg, lw.Pli):
            self.stats["plis"] += 1
            # a viewer that has not yet decoded the last key frame (its last frame is older) asked before it
            # arrived: another key frame helps only if that one is likely lost (sent over a round trip and
            # a deadline ago) -- else PLIs and key frames feed each other on a thin link
            key_queued = any(m.flags & lw.F_KEY for _, m, _ in self.queue)
            if self.last_key_frame is not None and _before(msg.last_frame, self.last_key_frame) \
                    and (now - self.last_key < self.rtt + self.ctl.qd / 1000 + self.key_tx + 0.05 or key_queued):
                return
            if self.request_key(now) and not key_queued:
                self.queue.clear()  # deltas on a frame it does not have: they would only hold the key frame up
                self.queued = 0

    def _feedback(self, fb: lw.Feedback, now: float) -> None:
        prev = self.prev_fb
        if prev is None:
            d_bytes, d_pkts, d_lost = fb.recv_bytes, fb.recv_pkts, fb.lost_pkts
        else:
            d_bytes = (fb.recv_bytes - prev.recv_bytes) & _U32
            d_pkts = (fb.recv_pkts - prev.recv_pkts) & _U32
            d_lost = fb.lost_pkts - prev.lost_pkts
            if d_lost > 1 << 31:
                d_lost -= 1 << 32
        span = max(0.001, now - self.prev_fb_at)
        self.prev_fb, self.prev_fb_at = fb, now
        owd = []
        for pseq, arrival in fb.samples:
            sent = self.sent_at.get(pseq)
            if sent is None:
                continue
            delay = (arrival - sent) & _U32
            if self.owd_base is None:
                self.owd_base = delay
            owd.append(float(((delay - self.owd_base + (1 << 31)) & _U32) - (1 << 31)))
        # Match the controller's delivery window. Older content bursts must not keep reporting
        # "busy" while only sparse packets are now being encoded/sent.
        window = RateController.RECV_WINDOW
        sent_bps = sum(size for at, size in self.wire if now - at <= window) * 8 / window
        old = (self.rate, self.fps)
        self.ctl.interval = self.interval
        self.ctl.on_feedback(FbSample(tuple(owd), d_bytes, d_pkts, d_lost, span, fb.jb_ms, fb.decode_ms, sent_bps), now)
        self._tell(old)


# --------------------------------------------------------------------------- the viewer's receiver

class _Missing:
    __slots__ = ("at", "last", "nacks")

    def __init__(self, at: float):
        self.at, self.nacks, self.last = at, 0, -math.inf


class _Meta:
    __slots__ = ("deadline", "first", "key")

    def __init__(self, first: float, deadline: float, key: bool | None):
        self.first, self.deadline, self.key = first, deadline, key

    @property
    def until(self) -> float:
        """The longest its deadline may be put off."""
        return self.first + ARRIVING_MAX

    def wait(self, until: float) -> None:
        """Not given up before ``until``."""
        self.deadline = max(self.deadline, min(until, self.until))


class LaneReceiver:
    """Viewer side (sans-IO): sealed packets in (``on_packet``), whole decodable frames out (``out`` /
    ``pop_frames``) and NACK / PLI / FB datagrams (``poll``).

    Frames leave in order. One that misses its deadline (first arrival + clamp(srtt + 2 rttvar + a frame
    interval, 40, 150) ms; more on a long path: deadline_max) is dropped, and so is every later delta until
    a key frame (no corrupt delta is ever passed on); a PLI asks for it, again every max(rtt, 150 ms) until it comes. A missing pseq is
    NACKed once it is reorder_wait old and REORDER_DISTANCE later packets arrived (or twice that old),
    while the frame waiting for it can still make its deadline; a packet that turns up after its NACK
    widens reorder_wait (up to REORDER_WAIT_MAX). FB every FB_INTERVAL or FB_PACKETS packets."""

    def __init__(self, cipher: lw.LaneCipher | None = None, *, gen: int = 0, now: float | None = None,
                 interval: float = 1 / 60):
        now = time.monotonic() if now is None else now
        self.cipher = cipher
        self.gen = gen & 0xFF
        self.interval = interval
        self.reasm = lw.Reassembler(max_pending=128)
        self.meta: dict[int, _Meta] = {}
        self.ready: dict[int, lw.Frame] = {}
        self.out: deque = deque()
        self.next: int | None = None
        self.top_frame: int | None = None
        self.top_at = now
        self.need_key = True
        self.media_seen = False
        self.top: int | None = None
        self.first = 0
        self.received = 0
        self.missing: dict[int, _Missing] = {}
        self.pseq_frame: dict[int, int] = {}  # pseq -> frame of the media / FEC packets received
        self.recv_bytes = 0
        self.samples: list = []
        self.fb_at = now
        self.since_fb = 0
        self.srtt = 0.05
        self.rttvar = 0.01
        self.reorder_wait = REORDER_WAIT
        self.pli_at = -math.inf
        self.pli_force = False
        self.key_wanted = False  # a frame was given up: PLIs until a key frame comes
        self.pli_req = 0
        self.last_frame = 0
        self.jb: deque = deque(maxlen=32)
        self.stats = {"delivered": 0, "dropped": 0, "missed": 0, "nacked": 0, "spurious": 0, "plis": 0,
                      "recovered": 0, "keys": 0, "freezes": 0, "frozen_ms": 0}
        #: when the picture froze (a frame given up while frames were flowing: every later delta is dropped
        #: until a key frame); None while it flows (lane_metrics: the freeze count and the time frozen)
        self.frozen_at: float | None = None

    def set_rtt(self, srtt: float, rttvar: float) -> None:
        self.srtt, self.rttvar = srtt, rttvar

    def loss(self) -> float:
        """The share of the lane's packets lost since the first media packet (0..1; FEC and retransmissions
        may still have saved the frames)."""
        expected = (self.top - self.first + 1) if self.top is not None and self.media_seen else 0
        return max(0, expected - self.received) / expected if expected > 0 else 0.0

    def _freeze(self, now: float) -> None:
        if self.frozen_at is None and self.stats["delivered"] > 0:
            self.frozen_at = now
            self.stats["freezes"] += 1

    def _thaw(self, now: float) -> None:
        if self.frozen_at is not None:
            self.stats["frozen_ms"] += int((now - self.frozen_at) * 1000)
            self.frozen_at = None

    def budget(self) -> float:
        # the frame's own spread (paced over most of a frame interval), the gap detection and one
        # retransmission round trip must fit: see DEADLINE_MIN
        return _clamp(self.srtt + 2 * self.rttvar + 2 * self.interval + REORDER_WAIT * 2, DEADLINE_MIN,
                      deadline_max(self.srtt))

    def pop_frames(self) -> list[lw.Frame]:
        frames = list(self.out)
        self.out.clear()
        return frames

    def request_key(self) -> None:
        self.pli_force = True

    # -- packets
    def on_packet(self, pseq: int, msg, size: int, now: float) -> None:
        if isinstance(msg, (lw.Media, lw.Fec)) and not self.media_seen and msg.gen == self.gen:
            # count losses from the first media packet: the checks' probes to the peer's other candidates
            # never come here and are no loss of this path
            self.media_seen = True
            self.top, self.first, self.received, self.missing = pseq - 1, pseq, 0, {}
        self._count(pseq, size, now)
        if not isinstance(msg, (lw.Media, lw.Fec)) or msg.gen != self.gen:
            return
        frame = msg.frame
        self.pseq_frame[pseq] = frame
        if len(self.pseq_frame) > 8192:
            del self.pseq_frame[next(iter(self.pseq_frame))]
        if self.next is not None and frame < self.next:
            return
        self._note(frame, msg, now)
        done = self.reasm.push(msg)
        if done is not None:
            if done.key and self.next is not None and frame > self.next:
                # A complete, independently decodable picture is already here. Waiting for the
                # previous gap wastes a jitter budget (and a jump >256 may have no gap timer).
                self.stats["dropped"] += frame - self.next
                self._drop_through(frame)
                self.next = frame
            self.ready[frame] = done
            self.stats["recovered"] += done.recovered
            if self.meta.get(frame) is None:
                self.meta[frame] = _Meta(now, now + self.budget(), done.key)
        self._advance(now)

    def _count(self, pseq: int, size: int, now: float) -> None:
        self.received += 1
        self.recv_bytes += size
        self.since_fb += 1
        self.samples.append((pseq & _U32, int(now * 1000) & _U32))
        if len(self.samples) > lw.MAX_FB_SAMPLES:
            del self.samples[:-lw.MAX_FB_SAMPLES]
        if self.top is None:
            self.top = self.first = pseq
        elif pseq > self.top:
            if pseq - self.top - 1 <= 1024:
                for p in range(self.top + 1, pseq):
                    self.missing[p] = _Missing(now)
            self.top = pseq
        else:
            entry = self.missing.pop(pseq, None)
            if entry is not None and entry.nacks:
                self.stats["spurious"] += 1
                self.reorder_wait = min(REORDER_WAIT_MAX, max(self.reorder_wait, 1.25 * (now - entry.at)))

    def _note(self, frame: int, msg, now: float) -> None:
        budget = self.budget()
        meta = self.meta.get(frame)
        if meta is None and frame not in self.ready:
            self.meta[frame] = _Meta(now, now + budget, bool(msg.flags & lw.F_KEY))
        elif meta is not None:
            if meta.key is None:  # a gap until now: this is its first packet
                meta.key, meta.first = bool(msg.flags & lw.F_KEY), now
            if not msg.flags & lw.F_RTX:  # still being sent; for what is sent again _nacks() waits
                meta.wait(now + budget)
        if self.top_frame is not None and frame > self.top_frame + 1:
            for gap in range(max(self.top_frame + 1, frame - 256), frame):
                if gap not in self.meta and gap not in self.ready and (self.next is None or gap >= self.next):
                    self.meta[gap] = _Meta(now, now + budget, None)  # wholly unseen so far
        if self.top_frame is not None and frame == self.top_frame + 1:
            gap = now - self.top_at
            if 0 < gap < 0.2:
                self.interval = _clamp(0.9 * self.interval + 0.1 * gap, 1 / 240, 0.1)
        if self.top_frame is None or frame > self.top_frame:
            self.top_frame = frame
            self.top_at = now

    def _drop_through(self, frame: int) -> None:
        for f in [f for f in self.meta if f < frame]:
            del self.meta[f]
        for f in [f for f in self.ready if f < frame]:
            del self.ready[f]
        self.reasm.drop_before(frame)

    def _advance(self, now: float) -> None:
        while True:
            if self.next is None or self.need_key:
                keys = [f for f, fr in self.ready.items() if fr.key and (self.next is None or f >= self.next)]
                if keys:
                    first = min(keys)
                    dropped = sum(1 for f in self.ready if f < first and (self.next is None or f >= self.next))
                    self.stats["dropped"] += dropped
                    self._drop_through(first)
                    self.next = first
                elif self.next is None:
                    # nothing decodable yet: frames whose deadline passed are given up (a key frame is asked for)
                    for f in [f for f, m in self.meta.items() if now >= m.deadline]:
                        self.meta.pop(f, None)
                        self.ready.pop(f, None)
                        self.reasm.drop(f)
                        self.stats["missed"] += 1
                        self.key_wanted = True
                    return
            current = self.next
            if current in self.ready:
                frame = self.ready.pop(current)
                meta = self.meta.pop(current, None)
                if self.need_key and not frame.key:
                    self.stats["dropped"] += 1
                else:
                    self.out.append(frame)
                    self.need_key = False
                    self.last_frame = current
                    self.stats["delivered"] += 1
                    if frame.key:
                        self.stats["keys"] += 1
                        self.key_wanted = False
                        self._thaw(now)
                    if meta is not None:
                        self.jb.append((now - meta.first) * 1000)
                self.next = current + 1
                continue
            meta = self.meta.get(current)
            if meta is None:
                if not self.need_key and self.top_frame is not None and current < self.top_frame:
                    # A long interruption exceeds _note's bounded gap history. Give the first
                    # missing reference a deadline too, or no PLI is ever generated for it.
                    self.meta[current] = _Meta(now, now + self.budget(), None)
                return
            if self.need_key and meta.key is False:
                self.meta.pop(current, None)  # a delta while waiting for a key frame: useless anyway
                self.reasm.drop(current)
                self.stats["dropped"] += 1
                self.next = current + 1
                continue
            if now >= meta.deadline:
                self.meta.pop(current, None)
                self.reasm.drop(current)
                self.stats["missed"] += 1
                self._freeze(now)
                self.need_key = True
                self.key_wanted = True
                self.next = current + 1
                continue
            return

    # -- output
    def _seal(self, msg) -> bytes:
        return self.cipher.seal_msg(msg)

    def _pli_due(self, now: float) -> bool:
        if self.pli_force:
            return now - self.pli_at >= 0.05
        return self.key_wanted and now - self.pli_at >= max(self.srtt, PLI_MIN) and not self._key_arriving(now)

    def _key_arriving(self, now: float) -> bool:
        """The key frame asked for is on its way in: asking again would only put another one behind it."""
        return any(m.key and now < m.deadline for m in self._incomplete())

    def _incomplete(self):
        """The frames still waited for."""
        return (m for f, m in self.meta.items() if f not in self.ready and (self.next is None or f >= self.next))

    def poll(self, now: float) -> list[bytes]:
        self._advance(now)
        out: list[bytes] = []
        nacks = self._nacks(now)
        if nacks:
            packet = lw.Nack(tuple(nacks))
            out += [self._seal(packet), self._seal(packet)]  # twice: a lost NACK costs a frame
        if self._pli_due(now):
            self.pli_at = now
            self.pli_force = False
            self.pli_req += 1
            self.stats["plis"] += 1
            out.append(self._seal(lw.Pli(self.pli_req & _U32, self.last_frame & _U32)))
        if self.since_fb and (now - self.fb_at >= FB_INTERVAL or self.since_fb >= FB_PACKETS):
            out.append(self._seal(self.feedback(now)))
        return out

    def feedback(self, now: float) -> lw.Feedback:
        expected = (self.top - self.first + 1) if self.top is not None else 0
        lost = max(0, expected - self.received)
        jb = int(sum(self.jb) / len(self.jb)) if self.jb else 0
        fb = lw.Feedback(jb, 0, self.recv_bytes & _U32, self.received & _U32, lost & _U32, tuple(self.samples))
        self.samples = []
        self.fb_at = now
        self.since_fb = 0
        return fb

    def _waiting_deadline(self) -> float | None:
        if self.next is None:
            return min((m.deadline for m in self.meta.values()), default=None)
        return min((m.deadline for f, m in self.meta.items() if f >= self.next and f not in self.ready), default=None)

    def _nacks(self, now: float) -> list[int]:
        if not self.missing:
            return []
        for pseq in [p for p, m in self.missing.items() if now - m.at > ARRIVING_MAX]:
            del self.missing[pseq]
        if not any(m.until - now > self.srtt for m in self._incomplete()):
            return []
        out = []
        top = self.top if self.top is not None else 0
        for pseq in [p for p in self.missing if self._settled(p)]:
            del self.missing[pseq]  # its frame is whole (FEC) or given up: a retransmission is no use
        for pseq, entry in self.missing.items():
            age = now - entry.at
            if age < self.reorder_wait or (top - pseq < REORDER_DISTANCE and age < 2 * self.reorder_wait):
                continue
            if entry.nacks >= RTX_MAX or (entry.nacks and now - entry.last < max(1.5 * self.srtt, 0.02) + self.reorder_wait):
                continue
            entry.nacks += 1
            entry.last = now
            out.append(pseq)
        self.stats["nacked"] += len(out)
        # The answer is waited for: a key frame takes the same round trip, and hundreds of packets instead of these.
        # Only by the frames that miss them -- one that got no answer twice must not live on the others' requests.
        answer = now + 1.5 * self.srtt + 2 * self.reorder_wait + self.interval
        for frame in {f for p in out for f in self._frames_at(p)}:
            if frame in self.meta and frame not in self.ready:
                self.meta[frame].wait(answer)
        return out

    def _frames_at(self, pseq: int) -> range:
        """The frames a missing pseq can belong to: from the one sent before it to the one after it."""
        below, above = self._around(pseq)
        if below is None:
            below = above if above is not None else self.next or 0
        if above is None or above < below:
            above = below
        return range(below, min(above, below + 16) + 1)

    def _around(self, pseq: int) -> tuple[int | None, int | None]:
        """The frames of the packets that arrived next to it, before and after."""
        return (next((self.pseq_frame[p] for p in range(pseq - 1, pseq - 9, -1) if p in self.pseq_frame), None),
                next((self.pseq_frame[p] for p in range(pseq + 1, pseq + 9) if p in self.pseq_frame), None))

    def _settled(self, pseq: int) -> bool:
        """The frames on both sides of a missing pseq are done with (whole, or given up): so is it."""
        below, above = self._around(pseq)
        if below is None or above is None:
            return False
        # Complete neighbors do not settle a wholly missing AU between them.
        # Let existing NACK/RTX timing decide whether this pending gap is still recoverable.
        if (self.next is not None and below < self.next < above
                and self.next in self.meta and self.next not in self.ready):
            return False
        return all(f in self.ready or (self.next is not None and f < self.next) for f in {below, above})

    def next_wake(self, now: float) -> float:
        wake = self.fb_at + FB_INTERVAL if self.since_fb else now + 0.1
        deadline = self._waiting_deadline()
        if deadline is not None:
            wake = min(wake, deadline)
        if self.missing:
            first = next(iter(self.missing.values()))
            wake = min(wake, max(now, first.at + self.reorder_wait))
        if self.pli_force or self.key_wanted:
            wake = min(wake, self.pli_at + (0.05 if self.pli_force else max(self.srtt, PLI_MIN)))
        return max(now + 0.0005, wake)


# --------------------------------------------------------------------------- the endpoint

class _Proto(asyncio.DatagramProtocol):
    def __init__(self, endpoint: LaneEndpoint):
        self.endpoint = endpoint

    def datagram_received(self, data, addr):
        self.endpoint.received(data, addr)

    def error_received(self, exc):  # ICMP unreachable for a dead candidate: nothing to do
        pass


class LaneEndpoint:
    """One UDP socket (and one IPv6 socket when the system has it) per process, shared by every lane;
    packets go to the lane registered for their (sid, direction). Also asks the gateway's reflector
    what address its packets come from (``reflect``)."""

    _shared: typing.ClassVar[dict] = {}  # event loop -> the endpoint (or the future of the one being made)

    def __init__(self):
        self.handlers: dict[tuple[int, int], object] = {}
        self.transport = None
        self.transport6 = None
        self.transport_lo = None
        self.port = 0
        self.port6: int | None = None
        self.port_lo: int | None = None
        self.reflects: dict[str, asyncio.Future] = {}
        #: what the peer tunnel's datagram bridges on loopback say about their holes: (ip, port) -> (state, when)
        self.holes: dict[tuple, tuple[HoleState, float]] = {}
        self.closed = False

    @property
    def local_udp_port(self) -> int:
        """Loopback-reachable UDP port for local sidecar bridges (e.g. muxi-p2p --udp-target)."""
        return self.port_lo or self.port

    @classmethod
    async def get(cls) -> LaneEndpoint:
        loop = asyncio.get_running_loop()
        current = cls._shared.get(loop)
        if isinstance(current, asyncio.Future):
            return await asyncio.shield(current)
        if current is not None and not current.closed:
            return current
        making = loop.create_future()
        cls._shared = {k: v for k, v in cls._shared.items() if not k.is_closed()}
        cls._shared[loop] = making
        try:
            endpoint = await cls.create()
        except BaseException as exc:
            cls._shared.pop(loop, None)
            making.set_exception(exc if isinstance(exc, Exception) else ConnectionError("cancelled"))
            making.exception()  # retrieved: nobody else may be waiting
            raise
        cls._shared[loop] = endpoint
        making.set_result(endpoint)
        return endpoint

    @classmethod
    async def create(cls, host: str | None = None, port: int = 0, v6: bool = True) -> LaneEndpoint:
        endpoint = cls()
        loop = asyncio.get_running_loop()
        bind_host = physical_bind_ipv4() if host is None else host
        if sys.platform == "win32":
            with contextlib.ExitStack() as cleanup:
                sock = socket.socket(socket.AF_INET6 if ":" in bind_host else socket.AF_INET, socket.SOCK_DGRAM)
                cleanup.callback(sock.close)
                try:
                    sock.bind((bind_host, port))
                except OSError:
                    if host is None and bind_host != "0.0.0.0":
                        log.warning("lane: bind to physical IPv4 %s failed; falling back to 0.0.0.0", bind_host)
                        bind_host = "0.0.0.0"
                        sock.bind((bind_host, port))
                    else:
                        raise
                _without_udp_connreset(sock)
                endpoint.transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(endpoint), sock=sock)
                cleanup.pop_all()  # the event loop owns the socket
        else:
            endpoint.transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(endpoint), local_addr=(bind_host, port))
        endpoint.port = endpoint.transport.get_extra_info("sockname")[1]
        _buffers(endpoint.transport)
        # When bound to a specific physical IPv4 (Windows VPN bypass), open a companion loopback
        # UDP socket so local bridges (e.g. muxi-p2p datagram loopback port) remain reachable.
        if ":" not in bind_host and bind_host not in ("0.0.0.0", "127.0.0.1"):
            try:
                sock_lo = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock_lo.bind(("127.0.0.1", 0))
                    if sys.platform == "win32":
                        _without_udp_connreset(sock_lo)
                    endpoint.transport_lo, _ = await loop.create_datagram_endpoint(lambda: _Proto(endpoint), sock=sock_lo)
                except BaseException:
                    sock_lo.close()
                    raise
                endpoint.port_lo = endpoint.transport_lo.get_extra_info("sockname")[1]
                _buffers(endpoint.transport_lo)
            except OSError:
                endpoint.transport_lo = None
        if v6 and socket.has_ipv6 and (bind_host in ("0.0.0.0", "::") or (host is None and ":" not in bind_host)):
            try:
                sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                with contextlib.suppress(OSError, AttributeError):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                try:
                    sock.bind(("::", 0))
                    if sys.platform == "win32":
                        _without_udp_connreset(sock)
                    endpoint.transport6, _ = await loop.create_datagram_endpoint(lambda: _Proto(endpoint), sock=sock)
                except BaseException:
                    sock.close()
                    raise
                endpoint.port6 = endpoint.transport6.get_extra_info("sockname")[1]
                _buffers(endpoint.transport6)
            except OSError:
                endpoint.transport6 = None
        return endpoint

    def register(self, sid: int, direction: int, handler) -> None:
        self.handlers[(sid, direction)] = handler

    def unregister(self, sid: int, direction: int, handler=None) -> None:
        if handler is None or self.handlers.get((sid, direction)) is handler:
            self.handlers.pop((sid, direction), None)

    def sendto(self, data: bytes, addr) -> None:
        if ":" in addr[0]:
            transport = self.transport6
        elif addr[0].startswith("127.") and self.transport_lo is not None:
            transport = self.transport_lo
        else:
            transport = self.transport
        if transport is None or self.closed:
            return
        try:
            transport.sendto(data, (addr[0], addr[1]))
        except (OSError, ValueError, TypeError):
            pass

    def received(self, data: bytes, addr) -> None:
        if data[:1] == b"{":
            self._told(data, (addr[0], addr[1]))
            return
        header = lw.parse_header(data)
        if header is None:
            return
        handler = self.handlers.get((header.sid, header.dir))
        if handler is not None:
            try:
                handler(data, (addr[0], addr[1]))
            except Exception:
                log.exception("lane: packet handler failed")

    def hole(self, addr) -> HoleState | None:
        """What the hole behind the bridge at ``addr`` said last. Its limit counts for a while only; that the
        video is under its code does not change."""
        state, at = self.holes.get(tuple(addr), (None, 0.0))
        if state is not None and time.monotonic() - at > HOLE_STATE_LIFE:
            return HoleState(state.coded)
        return state

    def _told(self, data: bytes, addr: tuple) -> None:
        try:
            body = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(body, dict):
            return
        if "hole" in body:  # only this machine's own tunnel may say what the video's rate is
            state = HoleState.parse(body["hole"]) if addr[0].startswith("127.") else None
            if state is not None:
                if addr not in self.holes and len(self.holes) >= 64:
                    self.holes.pop(next(iter(self.holes)))
                self.holes[addr] = (state, time.monotonic())
            return
        future = self.reflects.get(str(body.get("nonce")))
        ip, port = body.get("ip"), body.get("port")
        if future is not None and not future.done() and isinstance(ip, str) and isinstance(port, int) \
                and not isinstance(port, bool) and 0 < port < 65536:
            future.set_result((ip, port))

    async def reflect(self, addr, timeout: float = lp.REFLECT_TIMEOUT):
        """(ip, port) the reflector at ``addr`` saw this socket's packets come from, or None."""
        nonce = "lane." + secrets.token_hex(8)
        future = asyncio.get_running_loop().create_future()
        self.reflects[nonce] = future
        try:
            for _ in range(2):
                self.sendto(b"MUXI-REFLECT/1 " + nonce.encode("ascii"), addr)
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout / 2)
                except TimeoutError:
                    continue
            return None
        finally:
            self.reflects.pop(nonce, None)

    def close(self) -> None:
        self.closed = True
        for transport in (self.transport, self.transport6, self.transport_lo):
            if transport is not None:
                transport.close()


def _without_udp_connreset(sock: socket.socket) -> None:
    """Keep ICMP Port Unreachable for one candidate from killing Windows' shared UDP receive loop.

    Older asyncio Proactor transports do not resubmit recvfrom after WinError 10054. This socket
    expects unreachable candidates; authenticated checks and the silence timer still decide whether
    a route works. The Winsock option is local to this socket, not a system or firewall change.
    """
    import ctypes
    from ctypes import wintypes

    ioctl = ctypes.WinDLL("Ws2_32.dll")
    configure = ioctl.WSAIoctl
    configure.argtypes = (ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                          ctypes.c_void_p, ctypes.c_void_p)
    configure.restype = ctypes.c_int
    # _WSAIOW(IOC_VENDOR, 12), defined by SIO_UDP_CONNRESET in winsock headers.
    report = wintypes.BOOL(False)
    used = wintypes.DWORD()
    if configure(sock.fileno(), 0x9800000C, ctypes.byref(report), ctypes.sizeof(report),
                 None, 0, ctypes.byref(used), None, None):
        log.debug("lane: could not turn off UDP port-unreachable reports (Winsock %d)", ioctl.WSAGetLastError())


def _buffers(transport) -> None:
    sock = transport.get_extra_info("socket")
    if sock is None:
        return
    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, option, 2 << 20)


# --------------------------------------------------------------------------- Windows VPN egress bypass

#: Virtual / container / VPN adapter substrings (mirrors muxi-p2p Egress.cs).
VIRTUAL_HINTS = (
    "hyper-v", "virtual", "vmware", "virtualbox", "vethernet", "wsl", "docker",
    "tap-", "tun", "meta", "mihomo", "clash", "wintun", "zerotier", "tailscale",
    "loopback", "teredo", "isatap", "wireguard", "openvpn", "sing-box",
    "radmin", "hamachi", "softether", "n2n", "easytier", "netbird", "nebula", "sakura",
    "br-", "veth", "virbr", "cni", "flannel", "calico", "kube", "lxc", "lxd", "podman", "vxlan",
)
VPN_HINTS = (
    "meta", "mihomo", "clash", "wintun", "tun", "tap-", "wireguard", "openvpn",
    "sing-box", "v2ray", "xray", "zerotier", "tailscale",
)
WIFI_HINTS = ("wi-fi", "wifi", "wlan", "wireless")


def _win_gateway_ipv4s() -> set[str]:
    """IPv4 addresses on Windows interfaces that have an IPv4 default gateway (0.0.0.0/0)."""
    if sys.platform != "win32":
        return set()
    try:
        from ctypes import wintypes
        iphlp = ctypes.WinDLL("iphlpapi.dll")

        # 1) Default-route interface indices from GetIpForwardTable (MIB_IPFORWARDROW is 56 bytes).
        size = wintypes.DWORD(0)
        iphlp.GetIpForwardTable(None, ctypes.byref(size), False)
        if not size.value:
            return set()
        buf = (ctypes.c_ubyte * size.value)()
        if iphlp.GetIpForwardTable(buf, ctypes.byref(size), False) != 0:
            return set()
        raw = bytes(buf)
        num = struct.unpack_from("<I", raw, 0)[0]
        gw_ifaces: set[int] = set()
        for i in range(num):
            off = 4 + i * 56
            if off + 56 > len(raw):
                break
            dest, _mask, _policy, next_hop, if_idx = struct.unpack_from("<IIIII", raw, off)
            if dest == 0 and next_hop != 0:
                gw_ifaces.add(if_idx)
        if not gw_ifaces:
            return set()

        # 2) Map those interface indices to their IPv4 addresses via GetIpAddrTable (MIB_IPADDRROW is 24 bytes).
        size2 = wintypes.DWORD(0)
        iphlp.GetIpAddrTable(None, ctypes.byref(size2), False)
        if not size2.value:
            return set()
        buf2 = (ctypes.c_ubyte * size2.value)()
        if iphlp.GetIpAddrTable(buf2, ctypes.byref(size2), False) != 0:
            return set()
        raw2 = bytes(buf2)
        num2 = struct.unpack_from("<I", raw2, 0)[0]
        out: set[str] = set()
        for i in range(num2):
            off = 4 + i * 24
            if off + 24 > len(raw2):
                break
            addr_u32, if_idx = struct.unpack_from("<II", raw2, off)
            if if_idx in gw_ifaces and addr_u32:
                out.add(socket.inet_ntoa(struct.pack("<I", addr_u32)))
        return out
    except Exception:
        return set()


def _select_physical_ipv4(ifaces: list[tuple[str, list[str]]], gateway_ips: set[str] | None = None) -> tuple[str | None, str | None]:
    """Pure selector: returns ``(physical_ipv4, vpn_name)`` when a VPN interface is UP, else ``(None, None)``."""
    vpn_name = None
    for name, ips in ifaces:
        low = name.lower()
        if ips and any(h in low for h in VPN_HINTS):
            vpn_name = name
            break
    if vpn_name is None:
        return None, None
    candidates: list[tuple[int, int, str]] = []
    for name, ips in ifaces:
        low = name.lower()
        if any(h in low for h in VIRTUAL_HINTS):
            continue
        is_wifi = 1 if any(h in low for h in WIFI_HINTS) else 0
        for ip in ips:
            try:
                addr = ipaddress.IPv4Address(ip)
            except ValueError:
                continue
            if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
                continue
            # Skip RFC 2544 benchmark / Clash Fake-IP range
            if addr.packed[0] == 198 and addr.packed[1] in (18, 19):
                continue
            has_gw = 0 if (not gateway_ips or ip in gateway_ips) else 1
            candidates.append((has_gw, is_wifi, ip))
    if not candidates:
        return None, vpn_name
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0][2], vpn_name


def physical_bind_ipv4() -> str:
    """IPv4 address to bind the shared UDP lane socket to.

    Mirrors muxi-p2p's Windows Strong Host Model VPN bypass: when a VPN TUN interface (Clash/Meta,
    WireGuard, OpenVPN, etc.) is UP on Windows, binding to the physical NIC IPv4 bypasses the TUN
    and avoids routing domestic/direct UDP traffic through an overseas VPN exit.
    Override with ``ANX_LANE_BIND_ADDRESS`` or ``MUXI_BIND_ADDRESS`` (``any`` disables bypass).
    """
    forced = (os.environ.get("ANX_LANE_BIND_ADDRESS") or os.environ.get("MUXI_BIND_ADDRESS") or "").strip()
    if forced:
        if forced.lower() in ("any", "0.0.0.0"):
            return "0.0.0.0"
        try:
            return str(ipaddress.IPv4Address(forced))
        except ValueError:
            pass
    if sys.platform != "win32":
        return "0.0.0.0"
    try:
        import psutil
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:
        return "0.0.0.0"
    up_ifaces: list[tuple[str, list[str]]] = []
    for name, items in addrs.items():
        st = stats.get(name)
        if st is not None and not st.isup:
            continue
        ips = [a.address for a in items if a.family == socket.AF_INET]
        if ips:
            up_ifaces.append((name, ips))
    chosen, vpn_name = _select_physical_ipv4(up_ifaces, _win_gateway_ipv4s())
    if chosen is not None:
        log.info("lane: VPN interface %r detected; binding UDP lane to physical IPv4 %s", vpn_name, chosen)
        return chosen
    return "0.0.0.0"


# --------------------------------------------------------------------------- one lane, driven

class LaneLink:
    """One lane on one side, on asyncio: the checks, the keepalive (a PROBE on the pair in use every
    KEEPALIVE: the round trip, and the NAT stays open), and the sender (host) or receiver (viewer).

    States: ``checking`` -> ``ready`` (viewer: a pair checked; host: the viewer said ``lane-use``) ->
    ``closed`` (``why``: no-pair, silent, bye, host, viewer, closed). ``on_change(link)`` after every
    state or pair change; the viewer's ``on_use(pair)`` when it picks a (better) pair; ``on_frames(link)``
    when frames are ready (viewer)."""

    def __init__(self, endpoint: LaneEndpoint, role: str, sid: int, h2v: bytes, v2h: bytes, gen: int,
                 remote: list, *, rate: float = 3_000_000, on_change=None, on_use=None, on_frames=None,
                 on_key=None, on_rate=None, on_sound=None, check_window: float = CHECK_WINDOW, silence: float = SILENCE,
                 relay: lp.Relay | None = None, tunnel: tuple | None = None):
        now = time.monotonic()
        self.endpoint = endpoint
        self.role = role
        #: viewer: the address of the peer tunnel's datagram bridge among ``remote``, unless that is plain UDP
        #: (see _consider)
        self.tunnel = tunnel
        self.sid = sid
        self.gen = gen & 0xFF
        self.cipher = lw.LaneCipher(sid, role, h2v, v2h)
        self.sender = LaneSender(self.cipher, gen=gen, rate=rate, now=now, on_key=on_key, on_rate=on_rate) \
            if role == lw.HOST else None
        self.receiver = LaneReceiver(self.cipher, gen=gen, now=now) if role == lw.VIEWER else None
        self.checker = lp.Checker(self._seal, gen, remote, now, window=check_window)
        self.check_window = check_window
        self.silence = silence
        self.remote = list(remote)
        self.state = "checking"
        self.why = ""
        self.dest = None
        self.pair: int | None = None
        self.pair_src: dict[int, tuple] = {}
        self.started = now
        self.last_rx = now
        self.srtt: float | None = None
        self.rttvar = 0.01
        self.ka_token = secrets.randbits(32)
        self.ka_at = -math.inf
        #: host: the video follows the viewer's control packets to a new source address (NAT rebinding, a
        #: move to another pair) only once that address answered a probe of ours (consent: an injected copy
        #: of a viewer packet from another source cannot aim the video there) and only for a packet newer
        #: than every control packet before it (a late one through the old path does not pull it back)
        self.consent_token = secrets.randbits(32)
        self.consent_pending: dict[tuple, tuple[int, float]] = {}
        self.consented: set[tuple] = set()
        self.ctl_top = -1
        self.on_change, self.on_use, self.on_frames = on_change, on_use, on_frames
        #: viewer: ``on_sound(number, packet)``, each once and in order; host: the last packets
        self.on_sound = on_sound
        self.sound_top = -1
        self.sounds: deque = deque(maxlen=SOUND_COPIES)
        self.wake: asyncio.Event | None = None
        self.task: asyncio.Task | None = None
        self.rx_dir = self.cipher.rx_dir
        #: the cloud relay's forwarder this lane may use (both ends BIND there), when the bind was last sent,
        #: since when the lane is on another pair, and whether the ends stopped binding (released)
        self.relay = relay
        self.relay_pair = next((i for i, c in enumerate(self.checker.remote) if c.addr == relay.addr), None) \
            if relay is not None else None
        self.bind_at = -math.inf
        self.off_relay_since: float | None = None
        self.relay_released = False

    @property
    def on_relay(self) -> bool:
        return self.relay is not None and self.dest is not None and tuple(self.dest) == self.relay.addr

    def _relay_tick(self, now: float) -> float:
        """BIND at the relay when due; the time of the next one (inf: no relay, or released)."""
        relay = self.relay
        if relay is None or self.state == "closed":
            return math.inf
        if self.state == "ready" and not self.on_relay:
            if self.off_relay_since is None:
                self.off_relay_since = now
            if now - self.off_relay_since >= RELAY_RELEASE:
                if not self.relay_released:
                    self.relay_released = True
                    log.info("lane %016x: on a direct pair; relay %s:%d released", self.sid, *relay.addr)
                return math.inf
        else:
            self.off_relay_since = None
            self.relay_released = False
        quiet = self.state == "ready" and self.on_relay and now - self.last_rx >= REBIND_QUIET
        # until the relay pair answered, the relay drops the checks through it: a lost BIND is retried soon
        unchecked = self.relay_pair is not None and self.relay_pair not in self.checker.valid
        checking = self.state != "ready" or (unchecked and self.checker.in_window(now))
        interval = REBIND_CHECKING if checking else REBIND_FAST if quiet else REBIND
        if now - self.bind_at >= interval:
            self.bind_at = now
            expiry = int(time.time()) + BIND_LIFE
            self.endpoint.sendto(lw.pack_bind(relay.key, self.sid, self.cipher.tx_dir, expiry), relay.addr)
        return self.bind_at + interval

    def add(self, candidate: lp.Candidate) -> None:
        """A path that opened while the lane is up (viewer: the peer tunnel's hole): checked, and used if better."""
        if self.state != "closed" and all(c.addr != candidate.addr for c in self.remote) \
                and len(self.remote) < lp.MAX_CANDIDATES:
            self.remote.append(candidate)
            self.checker.remote.append(candidate)

    def recheck(self) -> None:
        """Check the better candidates densely again (lane_punch.Checker.kick)."""
        if self.state == "closed":
            return
        self.checker.kick(time.monotonic())
        if self.wake is not None:
            self.wake.set()

    def _seal(self, msg) -> bytes:
        return self.sender.seal(msg, time.monotonic()) if self.sender is not None else self.cipher.seal_msg(msg)

    @property
    def rtt(self) -> float:
        return self.srtt if self.srtt is not None else 0.05

    def start(self) -> None:
        self.wake = asyncio.Event()
        self.endpoint.register(self.sid, self.rx_dir, self._datagram)
        self.task = asyncio.get_running_loop().create_task(self._run())

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self)
            except Exception:
                log.exception("lane: state callback failed")

    def _rtt(self, sample: float) -> None:
        if self.srtt is None:
            self.srtt, self.rttvar = sample, sample / 2
        else:
            self.rttvar = 0.75 * self.rttvar + 0.25 * abs(sample - self.srtt)
            self.srtt = 0.875 * self.srtt + 0.125 * sample
        if self.sender is not None:
            self.sender.set_rtt(self.srtt)
        if self.receiver is not None:
            self.receiver.set_rtt(self.srtt, self.rttvar)

    def _datagram(self, data: bytes, addr) -> None:
        if self.state == "closed":
            return
        opened = self.cipher.open_msg(data)
        if opened is None:
            return
        pseq, msg = opened
        now = time.monotonic()
        self.last_rx = now
        if self.receiver is not None and msg.ptype not in lw.CHECK_TYPES:
            # the checks count in a sequence of their own: only the main one measures loss
            self.receiver.on_packet(pseq, msg, len(data), now)
        if isinstance(msg, lw.Probe):
            self.endpoint.sendto(self._seal(lw.Pong(msg.gen, msg.pair, msg.token, msg.ts_us, 0)), addr)
            if self.role == lw.HOST and msg.pair != lp.KEEPALIVE_PAIR and msg.gen == self.gen:
                self.pair_src[msg.pair] = addr
        elif isinstance(msg, lw.Pong):
            if msg.token == self.consent_token and self.sender is not None:
                self._consent(msg, addr, now)
            elif msg.token == self.ka_token:
                self._rtt(max(0.0, now - msg.echo_ts_us / 1e6))
            elif self.checker.on_pong(msg, now) or msg.pair == self.pair:
                valid = self.checker.valid.get(msg.pair)
                if valid is not None:
                    self._rtt(valid.rtt)
                if self.role == lw.VIEWER:
                    self._consider()
        elif isinstance(msg, (lw.Nack, lw.Feedback, lw.Pli)) and self.sender is not None:
            if self.state == "ready":
                if tuple(addr) != tuple(self.dest or ()) and pseq > self.ctl_top:
                    self._latch(tuple(addr), now)  # NAT rebinding, or the viewer moved to another pair
                self.ctl_top = max(self.ctl_top, pseq)
                self.sender.on_message(msg, now)
        elif isinstance(msg, lw.Sound) and self.on_sound is not None:
            for number, packet in reversed(msg.packets):
                if number > self.sound_top:
                    self.sound_top = number
                    self.on_sound(number, packet)
        elif isinstance(msg, lw.Bye):
            self.close("bye", bye=False)
            return
        if self.receiver is not None and self.receiver.out and self.on_frames is not None:
            self.on_frames(self)
        if self.wake is not None:
            self.wake.set()

    def sound(self, number: int, packet: bytes) -> None:
        """Host: 20 ms of sound, at once and past the video's pacer. The peer tunnel's hole repairs what is lost;
        elsewhere the packets before it go along."""
        self.sounds.appendleft((number, packet))
        packets = tuple(self.sounds) if self.sender.ctl.hole is None else ((number, packet),)
        self.endpoint.sendto(self._seal(lw.Sound(packets)), self.dest)

    def _latch(self, addr: tuple, now: float) -> None:
        """Host: send the video to ``addr`` if it is a checked address, else check it first (``_consent``)."""
        if addr in self.consented or any(v.addr == addr for v in self.checker.valid.values()):
            self.dest = addr
            return
        pending = self.consent_pending.get(addr)
        if pending is not None and now - pending[1] < 0.1:
            return
        if pending is None and len(self.consent_pending) >= 4:
            self.consent_pending.pop(next(iter(self.consent_pending)))
        ts = int(now * 1e6) & 0xFFFFFFFFFFFFFFFF
        self.consent_pending[addr] = (ts, now)
        self.endpoint.sendto(self._seal(lw.Probe(self.gen, lp.KEEPALIVE_PAIR, self.consent_token, ts)), addr)

    def _consent(self, pong, addr, now: float) -> None:
        addr = tuple(addr)
        pending = self.consent_pending.get(addr)
        if pending is None or pong.echo_ts_us != pending[0] or now - pending[1] > 2.0:
            return
        del self.consent_pending[addr]
        if len(self.consented) >= 8:
            self.consented.clear()
        self.consented.add(addr)
        if self.state == "ready" and tuple(self.dest or ()) != addr:
            log.info("lane %016x: video follows the viewer to %s:%d", self.sid, *addr)
            self.dest = addr

    def _consider(self) -> None:
        # the tunnel's bridge on a long path: slower than the stream it would replace (see TUNNEL_RTT_MAX)
        far = [i for i, v in self.checker.valid.items() if v.addr == self.tunnel and v.rtt > TUNNEL_RTT_MAX]
        best = self.checker.best(skip=far)
        if best is None or best == self.pair:
            return
        self.pair = best
        self.dest = self.checker.valid[best].addr
        first = self.state != "ready"
        self.state = "ready"
        self.last_rx = time.monotonic()
        log.info("lane %016x: %s pair %s (%s %s:%d)", self.sid, "using" if first else "switching to", best,
                 self.remote[best].kind, *self.dest)
        if self.on_use is not None:
            self.on_use(best)
        self._changed()

    def use(self, pair) -> bool:
        """Host: send on the pair the viewer chose (where its checks on that pair came from)."""
        if not isinstance(pair, int) or isinstance(pair, bool) or self.state == "closed":
            return False
        addr = self.pair_src.get(pair)
        if addr is None:
            return False
        self.dest, self.pair = addr, pair
        if self.state != "ready":
            self.state = "ready"
            self.last_rx = time.monotonic()
            log.info("lane %016x: video to %s:%d (pair %d)", self.sid, *addr, pair)
        self._changed()
        if self.wake is not None:
            self.wake.set()
        return True

    async def _run(self) -> None:
        with _high_res_timer():
            await self._run_loop()

    async def _run_loop(self) -> None:
        try:
            while self.state != "closed":
                now = time.monotonic()
                wake = min(now + 0.25, self._relay_tick(now))  # the BIND first: the checks may go through it
                for packet, addr in self.checker.poll(now):
                    self.endpoint.sendto(packet, addr)
                if self.state == "ready" and self.dest is not None:
                    if now - self.ka_at >= KEEPALIVE:
                        self.ka_at = now
                        probe = lw.Probe(self.gen, lp.KEEPALIVE_PAIR, self.ka_token, int(now * 1e6))
                        self.endpoint.sendto(self._seal(probe), self.dest)
                    if self.sender is not None:
                        self.sender.set_hole(self.endpoint.hole(self.dest), now)
                    core = self.sender if self.sender is not None else self.receiver
                    for packet in core.poll(now):
                        self.endpoint.sendto(packet, self.dest)
                    if self.receiver is not None and self.receiver.out and self.on_frames is not None:
                        self.on_frames(self)
                    wake = min(wake, core.next_wake(now), self.ka_at + KEEPALIVE)
                    if now - self.last_rx >= self.silence:
                        self.close("silent")
                        return
                    wake = min(wake, self.last_rx + self.silence)
                else:
                    limit = self.check_window + (0.5 if self.role == lw.HOST else 0.0)
                    if now - self.started >= limit:
                        self.close("no-pair")
                        return
                    wake = min(wake, self.started + limit)
                checker_wake = self.checker.next_wake(now)
                if checker_wake is not None:
                    wake = min(wake, checker_wake)
                self.wake.clear()
                delay = max(0.0005, wake - time.monotonic())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lane %016x failed", self.sid)
            self.close("error")

    def close(self, why: str = "closed", bye: bool = True) -> None:
        if self.state == "closed":
            return
        if bye and self.dest is not None:
            with contextlib.suppress(Exception):
                self.endpoint.sendto(self._seal(lw.Bye(0)), self.dest)
        self.state = "closed"
        self.why = why
        self.endpoint.unregister(self.sid, self.rx_dir, self._datagram)
        if self.task is not None and self.task is not _current_task():
            self.task.cancel()
        log.info("lane %016x closed (%s)", self.sid, why)
        self._changed()

    def summary(self) -> dict:
        out = {"state": self.state, "why": self.why, "rtt_ms": round(self.rtt * 1000, 1),
               "on_relay": self.on_relay}
        if self.pair is not None and self.pair < len(self.remote):
            out["candidate"] = self.remote[self.pair].kind
        if self.sender is not None:
            out.update(rate=self.sender.rate, fps=self.sender.fps, **self.sender.stats)
            hole = self.sender.ctl.hole
            if hole is not None:
                out["hole"] = {"room": None if hole.room is None else int(hole.room), "loss": hole.loss}
        if self.receiver is not None:
            out.update(self.receiver.stats)
            out["loss"] = round(self.receiver.loss(), 4)
        if self.relay is not None:
            out["relay"] = "released" if self.relay_released else "in use" if self.on_relay else "bound"
        return out


def _current_task():
    with contextlib.suppress(RuntimeError):
        return asyncio.current_task()
    return None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text) -> bytes | None:
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        return None


def _gen(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 255 else None


def narrower(a: str, b: str) -> str:
    """The narrower of two lane modes (off < lan < on)."""
    return MODES[min(MODES.index(mode_of(a)), MODES.index(mode_of(b)))]


# --------------------------------------------------------------------------- the host's lane

class HostLane:
    """The host end of a desktop session's lane (vnc.Session): answers ``lane-hello`` with an offer,
    sends video once the viewer says ``lane-use``, tells the viewer ``lane-close`` when it gives up.

    ``config``: what the remote hub put in the stream's request (``_lane``: ``digest`` of the desktop
    ticket, ``mode``, ``reflectors``); ``post(message)`` sends an extension message (scheduled);
    ``on_change()`` after the lane became usable or stopped being so; ``on_key()`` for a key frame."""

    def __init__(self, config: dict, post, *, on_change=None, on_key=None, on_rate=None, endpoint=None,
                 gather_fn=None, rate: float = 3_000_000, check_window: float = CHECK_WINDOW):
        self.digest = bytes.fromhex(str(config.get("digest") or ""))
        self.mode = mode_of(config.get("mode"))
        self.reflectors = [r for r in (config.get("reflectors") or []) if isinstance(r, str)][:4]
        self.post = post
        self.on_change = on_change
        self.on_key = on_key
        self.on_rate = on_rate
        self.endpoint = endpoint
        self.gather_fn = gather_fn
        self.rate = rate
        self.check_window = check_window
        self.link: LaneLink | None = None
        self.gen = 0
        self.hello_at = -math.inf
        self.usable_was = False

    @property
    def usable(self) -> bool:
        return self.link is not None and self.link.state == "ready"

    @property
    def sender(self) -> LaneSender | None:
        return self.link.sender if self.link is not None else None

    def submit(self, au: bytes, key: bool, cap_ts_ms: int | None = None) -> int | None:
        link = self.link
        if link is None or link.state != "ready":
            return None
        frame = link.sender.submit(au, key, cap_ts_ms)
        if link.wake is not None:
            link.wake.set()
        return frame

    def sound(self, number: int, packet: bytes) -> bool:
        """False: not over the lane now."""
        if not self.usable:
            return False
        self.link.sound(number, packet)
        return True

    def backlogged(self, interval: float) -> bool:
        sender = self.sender
        return sender is not None and self.usable and sender.backlog() > interval

    async def on_message(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "lane-hello":
            await self._hello(message)
        elif kind == "lane-use" and self.link is not None and message.get("gen") == self.gen:
            self.link.use(message.get("pair"))
        elif kind == "lane-close" and self.link is not None and message.get("gen") == self.gen:
            self.link.close("viewer", bye=False)

    async def _hello(self, message: dict) -> None:
        gen = _gen(message.get("gen"))
        if gen is None:
            return
        now = time.monotonic()
        if self.mode == "off" or len(self.digest) != 32:
            self.post({"t": "lane-close", "gen": gen, "why": "off"})
            return
        if now - self.hello_at < 1.0:
            self.post({"t": "lane-close", "gen": gen, "why": "busy"})
            return
        self.hello_at = now
        peer = _unb64(message.get("pub"))
        mode = narrower(self.mode, message.get("mode") if message.get("mode") in MODES else "on")
        # the viewer's end of the peer tunnel shares its hole: the video goes in there, next to QUIC. It comes
        # to this end's loopback bridge by itself, so there is nothing to punch or to look for
        in_hole = message.get("hole") == 1
        remote = [] if in_hole else lp.parse_candidates(message.get("cands"), mode)
        if peer is None or len(peer) != 32 or not (remote or in_hole) or mode == "off":
            self.post({"t": "lane-close", "gen": gen, "why": "bad-hello"})
            return
        if self.link is not None:
            self.link.close("replaced")
        # the viewer's allocation on a cloud relay (udp_relay.py): only where the lane may cross NATs
        relay = lp.parse_relay(message.get("relay")) if mode == "on" and not in_hole else None
        endpoint = self.endpoint or await LaneEndpoint.get()
        gather = self.gather_fn or lp.gather
        cands = [] if in_hole else await gather(endpoint, mode, self.reflectors)
        if relay is not None:
            cands = [c for c in cands if c.addr != relay.addr][:lp.MAX_CANDIDATES - 1] + [relay.candidate()]
        private, public = lw.keypair()
        keys = lw.derive(private, peer, self.digest)
        if keys is None or not (cands or in_hole):
            self.post({"t": "lane-close", "gen": gen, "why": "bad-key" if keys is None else "no-candidates"})
            return
        sid = secrets.randbits(64) or 1
        self.gen = gen
        self.link = LaneLink(endpoint, lw.HOST, sid, *keys, gen, remote, rate=self.rate, on_change=self._changed,
                             on_key=self.on_key, on_rate=self.on_rate, check_window=self.check_window, relay=relay)
        self.link.start()
        log.info("lane %016x offered (%s; %s%s)", sid, mode, "in the tunnel's hole" if in_hole else
                 f"{len(cands)} candidates here, {len(remote)} there",
                 f"; relay {relay.ip}:{relay.port}" if relay is not None else "")
        offer = {"t": "lane-offer", "gen": gen, "sid": f"{sid:016x}", "pub": _b64(public),
                 "cands": [c.wire() for c in cands]}
        if relay is not None:
            offer["relay"] = 1
        self.post(offer)

    def _changed(self, link: LaneLink) -> None:
        if link is not self.link:
            return
        if link.state == "closed" and link.why not in ("viewer", "replaced", "closed"):
            self.post({"t": "lane-close", "gen": link.gen, "why": link.why})
        usable = self.usable
        if usable != self.usable_was or link.state == "ready":
            self.usable_was = usable
            if self.on_change is not None:
                self.on_change()

    def close(self) -> None:
        if self.link is not None:
            self.link.close("closed")


# --------------------------------------------------------------------------- the viewer's lane

class ViewerLane:
    """The viewer core's end of a desktop session's lane (rfb_splice / remote.DesktopSession).

    ``post(message)`` puts an extension message into the stream to the host. ``start()`` sends
    ``lane-hello``; ``on_message`` takes the host's lane messages; ``frames()`` yields the lane's frames
    (lane_wire.Frame, whole and decodable in order from a key frame). A lane that fails or falls silent
    is closed, the host told, and asked for again after ``retry_every`` (at most ``retry_max`` hellos)."""

    def __init__(self, mode: str, digest: bytes, post, *, reflectors=(), endpoint=None, gather_fn=None,
                 retry_every: float = RETRY_EVERY, retry_max: int = RETRY_MAX, check_window: float = CHECK_WINDOW,
                 on_change=None, on_sound=None, relay_fn=None, p2p_udp_fn=None):
        self.mode = mode_of(mode)
        self.digest = digest
        self.post = post
        self.reflectors = list(reflectors or [])[:4]
        self.endpoint = endpoint
        self.gather_fn = gather_fn
        self.retry_every = retry_every
        self.retry_max = retry_max
        self.check_window = check_window
        self.on_change = on_change
        self.on_sound = on_sound
        #: ``p2p_udp_fn()``: (loopback port, in a shared hole?) of the live peer tunnel's datagram bridge, or None
        self.p2p_udp_fn = p2p_udp_fn
        self.gen = 0
        self.attempts = 0
        #: since when the lane is up, and how many in a row died before WORKED_AFTER
        self.ready_at: float | None = None
        self.short_lived = 0
        self.private = None
        self.link: LaneLink | None = None
        self.closed = False
        self.queue: asyncio.Queue = asyncio.Queue()
        self.tasks: set[asyncio.Task] = set()
        self.offer_timer: asyncio.TimerHandle | None = None
        #: the one pending re-ask: a lane that dies is reported by both ends (its own close and the host's
        #: lane-close), and two hellos in flight make the host refuse the newer as busy and the viewer drop
        #: the older -- the retries then run out with the path working
        self.retry_timer: asyncio.TimerHandle | None = None
        self.history: list[str] = []
        #: ``relay_fn()``: a coroutine giving an allocation on a cloud relay's UDP forwarder ({ip, port, key};
        #: None: none) -- asked with every hello in mode "on"; the allocation of the hello in flight
        self.relay_fn = relay_fn
        self.relay: lp.Relay | None = None
        #: the hello in flight said the video goes through the peer tunnel's hole, and whether that failed once
        #: (the next hello then looks for a path of its own again)
        self.in_hole = False
        self.hole_failed = False

    def _bridge(self) -> tuple[lp.Candidate | None, bool]:
        """The datagram bridge of the live peer tunnel, if there is one, and whether it leads into a shared hole."""
        port, shared = (self.p2p_udp_fn() if self.p2p_udp_fn is not None else None) or (None, False)
        if port is None:
            return None, False
        return lp.Candidate("host", "127.0.0.1", port, lp.RAW_TUNNEL_RANK if shared else lp.TUNNEL_RANK), shared

    @property
    def usable(self) -> bool:
        return self.link is not None and self.link.state == "ready"

    async def _relay(self) -> lp.Relay | None:
        if self.relay_fn is None or self.mode != "on":
            return None
        try:
            return lp.parse_relay(await asyncio.wait_for(self.relay_fn(), RELAY_WAIT))
        except Exception as exc:  # noqa: BLE001 -- no relay: the direct candidates alone, as before
            log.info("lane: no relay allocation (%s)", exc or type(exc).__name__)
            return None

    def _task(self, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception() is None
                               or log.warning("lane: %s", t.exception()))

    def start(self) -> None:
        self.retry_timer = None
        if self.closed or self.mode == "off" or self.attempts >= self.retry_max:
            return
        self.attempts += 1
        self._task(self._hello())

    async def _hello(self) -> None:
        endpoint = self.endpoint or await LaneEndpoint.get()
        self.endpoint = endpoint
        gather = self.gather_fn or lp.gather
        # With a hole already open to the peer the video shares it: no second one is punched, and nobody is
        # asked for a relay. The addresses are only there for an older host, which insists on some.
        self.in_hole = self._bridge()[1] and not self.hole_failed
        if self.in_hole:
            cands, relay = await gather(endpoint, "lan", ()), None
        else:
            cands, relay = await asyncio.gather(gather(endpoint, self.mode, self.reflectors), self._relay())
        if self.closed:
            return
        if relay is not None:
            cands = [c for c in cands if c.addr != relay.addr][:lp.MAX_CANDIDATES - 1] + [relay.candidate()]
        self.relay = relay
        if not cands:
            self.history.append("no-candidates")
            self._retry()
            return
        self.gen = self.gen % 255 + 1
        self.private, public = lw.keypair()
        hello = {"t": "lane-hello", "gen": self.gen, "v": 1, "pub": _b64(public), "mode": self.mode,
                 "cands": [c.wire() for c in cands]}
        if relay is not None:
            hello["relay"] = relay.wire()
        if self.in_hole:
            hello["hole"] = 1
        self.post(hello)
        gen = self.gen
        self.offer_timer = asyncio.get_running_loop().call_later(OFFER_WAIT, self._no_offer, gen)

    def _no_offer(self, gen: int) -> None:
        if gen == self.gen and self.link is None and not self.closed:
            self.history.append("no-offer")
            self._retry()

    def _retry(self, delay: float | None = None) -> None:
        if self.closed or self.attempts >= self.retry_max or self.retry_timer is not None:
            return
        if delay is None:
            delay = min(max(self.retry_every, RETRY_SLOWEST), self.retry_every * 2 ** min(16, max(0, self.short_lived - 1)))
        self.retry_timer = asyncio.get_running_loop().call_later(delay, self.start)

    def on_message(self, message: dict) -> None:
        kind = message.get("t")
        if message.get("gen") != self.gen or self.closed:
            return
        if kind == "lane-offer" and self.link is None and self.private is not None:
            if self.offer_timer is not None:
                self.offer_timer.cancel()
            peer = _unb64(message.get("pub"))
            sid_text = message.get("sid")
            try:
                sid = int(sid_text, 16) if isinstance(sid_text, str) and len(sid_text) == 16 else None
            except ValueError:
                sid = None
            remote = [] if self.in_hole else lp.parse_candidates(message.get("cands"), self.mode)
            bridge, shared = self._bridge()
            if bridge is not None:
                # The peer tunnel's datagram bridge works without a punch of its own. In a shared hole the
                # video is under one sliding window and one pacer with QUIC. With an older peer it only carries
                # the video until a direct pair answers: each packet is a reliable stream (at most 64 at a
                # time), so loss becomes delay the parities cannot see, and a key frame overruns it.
                remote = sorted([bridge, *remote[:lp.MAX_CANDIDATES - 1]], key=lambda c: -c.priority)
            keys = lw.derive(self.private, peer, self.digest) if peer is not None and len(peer) == 32 else None
            if sid is None or keys is None or not remote:
                self.history.append("bad-offer")
                self.post({"t": "lane-close", "gen": self.gen, "why": "bad-offer"})
                self._retry()
                return
            # an older host ignores the relay: it never binds there, so neither does this end
            relay = self.relay if message.get("relay") == 1 else None
            self.link = LaneLink(self.endpoint, lw.VIEWER, sid, *keys, self.gen, remote, on_change=self._changed,
                                 on_use=self._use, on_frames=self._frames, on_sound=self.on_sound,
                                 check_window=self.check_window,
                                 relay=relay, tunnel=bridge.addr if bridge is not None and not shared else None)
            self.link.start()
        elif kind == "lane-close":
            self.history.append("host:" + str(message.get("why") or "")[:32])
            if self.offer_timer is not None:
                self.offer_timer.cancel()
            if self.link is not None:
                self.link.close("host", bye=False)
            else:
                self._retry()

    def _use(self, pair: int) -> None:
        self.post({"t": "lane-use", "gen": self.gen, "pair": pair})

    def _frames(self, link: LaneLink) -> None:
        if link is self.link:
            for frame in link.receiver.pop_frames():
                self.queue.put_nowait(frame)

    def _changed(self, link: LaneLink) -> None:
        if link is not self.link:
            return
        if link.state == "ready":
            self.hole_failed = False
            self.attempts = 0  # RETRY_MAX counts failures in a row: a lane that worked earns its retries back
            if self.ready_at is None:
                self.ready_at = time.monotonic()
        if link.state == "closed":
            if self.ready_at is not None:
                self.short_lived = self.short_lived + 1 if time.monotonic() - self.ready_at < WORKED_AFTER else 0
            self.ready_at = None
            self.history.append(link.why)
            if link.why not in ("host", "closed"):
                self.post({"t": "lane-close", "gen": link.gen, "why": link.why})
            self.link = None
            if self.in_hole and link.why == "no-pair" and not self.hole_failed:
                self.hole_failed = True  # nothing came through the hole: ask again, now with every address
                self._retry(1.1)  # (the host refuses a second hello within a second as busy)
            else:
                self._retry()
        if self.on_change is not None:
            self.on_change()

    def recheck(self) -> None:
        """Something may have opened a better path (the direct tunnel to the host got through): check the
        better candidates densely again, so a lane on the relay moves into the tunnel's hole at once."""
        bridge, shared = self._bridge()
        if self.link is not None:
            if shared:
                self.link.add(bridge)
            self.link.recheck()
        elif shared and self.retry_timer is not None and not self.closed:
            # the tunnel the video was in broke and is back: not RETRY_EVERY without a lane for that
            self.retry_timer.cancel()
            self.retry_timer = None
            self.hole_failed = False
            self.start()

    def request_key(self) -> None:
        link = self.link
        if link is not None and link.receiver is not None:
            link.receiver.request_key()
            if link.wake is not None:
                link.wake.set()

    async def frames(self):
        while True:
            yield await self.queue.get()

    def close(self) -> None:
        self.closed = True
        if self.offer_timer is not None:
            self.offer_timer.cancel()
        if self.retry_timer is not None:
            self.retry_timer.cancel()
        if self.link is not None:
            self.link.close("closed")
        for task in list(self.tasks):
            task.cancel()
