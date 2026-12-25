"""Keeping this device inside the relay mesh (docs/relay-mesh.md); the client side of it.

A **relay** keeps a standing tunnel to every other online relay. A **member** measures the
round trip to the relays, keeps the two nearest as its *home relays* (standing tunnels, pinned
in the Connector so the idle reaper leaves them alone) and asks each to warm a tunnel back to
it, so that a stream relayed to it does not wait for a punch.

Relay tiers (``relay-tier/1``: the gateway's device list gives each relay a ``relay_tier``): the
home relays are the nearest **cloud** relays (configured relays, servers, public addresses); a
**home**-tier relay (a PC behind a cone NAT) takes a slot only while fewer than two cloud relays
answer, or when it is much nearer (``HOME_RATIO``) than the worst cloud relay kept. From an older
gateway (no tiers) every relay counts alike, as before.

Failures back off (1, 2, 4 ... 30 minutes per relay); the home relays are re-measured every
``REMEASURE_S`` and only replaced when another is clearly nearer (``SWITCH_RATIO``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

from .remote_hub import PING, PONG
HOME_RELAYS = 2
TICK_S = 60.0
FIRST_TICK_S = 20.0
REMEASURE_S = 600.0
WARM_EVERY_S = 300.0
SWITCH_RATIO = 0.7  # a candidate replaces a home relay only below 70% of its round trip
#: a home-tier relay takes a cloud relay's slot only below half its round trip, and keeps the slot
#: while below 70% of it (no flapping around the threshold)
HOME_RATIO, HOME_KEEP_RATIO = 0.5, 0.7
CLOUD = "cloud"
BACKOFF_MIN_S, BACKOFF_MAX_S = 60.0, 1800.0


#: how long a stream waits for a direct tunnel when the relay it would take is a cloud relay with a
#: live tunnel (``remote.fast_relay``; web.p2p_link): that relayed stream starts at once
FAST_GRACE_S = 0.3


def relay_order_key(preferred: list[str], linked: set[str], home=(), tiered: bool | None = None) \
        -> Callable[[dict], tuple]:
    """Sort key for relay rows of the device list (web.relay_candidates): the mesh's home relays first
    (``home``, in its order: what it pinned and keeps warm -- a home-tier relay it chose over a cloud one
    is tried before that cloud one), then cloud relays, then the mesh's order (``preferred``), then the
    ones with a live tunnel (``linked``), then the id. ``tiered``: whether the gateway gives tiers at all
    (as MeshManager._tiered) -- then a row without one ranks as a home-tier relay, as in the mesh; without
    tiers every row ranks alike. None (not known): a row without a tier ranks alike with cloud ones."""
    order = {r: i for i, r in enumerate(preferred)}
    homes = {r: i for i, r in enumerate(home)}

    def not_cloud(d: dict) -> bool:
        tier = d.get("relay_tier")
        if tiered is None:
            return tier not in (None, CLOUD)
        return bool(tiered) and tier != CLOUD
    return lambda d: (homes.get(d.get("device_id"), len(homes)), not_cloud(d),
                      order.get(d.get("device_id"), len(order)), d.get("device_id") not in linked,
                      str(d.get("device_id")))


def fast_grace(first: list[dict], linked: set[str], default: float, home=()) -> float:
    """FAST_GRACE_S when the first relay candidate is a cloud relay, or one of the mesh's home relays
    (``home``: a home-tier relay there was chosen over the cloud ones as much nearer), with a live tunnel,
    else ``default``. From a gateway without tiers: never."""
    tier = first[0].get("relay_tier") if first else None
    if first and (tier == CLOUD or (tier is not None and first[0].get("device_id") in home)) \
            and first[0].get("device_id") in linked:
        return FAST_GRACE_S
    return default


#: a ping queued behind a big transfer on a slow uplink takes seconds; that is a busy tunnel,
#: not a dead one
PING_TIMEOUT_S = 15.0


async def ping(port: int, count: int = 3, timeout: float = PING_TIMEOUT_S, *, still_current=None) -> float:
    """Median round trip in ms of ``ANX-PING`` lines through the tunnel at ``port``."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
    from .remote_hub import set_tcp_nodelay
    set_tcp_nodelay(writer)
    samples: list[float] = []
    try:
        for _ in range(count):
            if still_current is not None and not still_current():
                raise ConnectionError("diagnostic link changed")
            start = time.perf_counter()
            writer.write(PING)
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout)
            if line != PONG:
                raise ConnectionError("no pong (the other side is older than relay/1)")
            samples.append((time.perf_counter() - start) * 1000)
    finally:
        writer.close()
    return statistics.median(samples)


class MeshManager:
    def __init__(self, *, me: Callable[[], str], is_relay: bool,
                 list_devices: Callable[[], Awaitable[list[dict]]],
                 tunnel_port: Callable[[str], Awaitable[tuple[int, str]]],
                 warm: Callable[[str], Awaitable[None]],
                 connector: Any):
        self.me, self.is_relay = me, is_relay
        self.list_devices, self.tunnel_port, self.warm, self.connector = list_devices, tunnel_port, warm, connector
        self.home: list[str] = []
        self.rtt: dict[str, float] = {}          # relay -> last measured ms
        self.routes: dict[str, str] = {}         # relay -> tunnel route
        self.errors: dict[str, str] = {}
        self.backoff: dict[str, tuple[float, float]] = {}  # relay -> (retry at, current delay)
        self.measured_at = float("-inf")  # never: monotonic() starts near 0 on a freshly booted machine
        self.warmed: dict[str, float] = {}
        self.pinned: set[str] = set()
        #: relay -> its tier from the last device list ("cloud" / "home"; None from an older gateway)
        self.tiers: dict[str, str | None] = {}
        self.task: asyncio.Task | None = None
        self.last_tick = 0.0

    # -- lifecycle
    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._loop())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
        self._pin(set())

    def set_role(self, is_relay: bool) -> None:
        """The gateway made this device a relay, or a member again: start over in the new role."""
        if bool(is_relay) == self.is_relay:
            return
        log.info("mesh: this device is now a %s", "relay" if is_relay else "member")
        self.is_relay = bool(is_relay)
        self.home = []
        self.warmed.clear()
        self._pin(set())
        self.wake()

    def wake(self) -> None:
        """The network changed (or a link broke): retry everything now."""
        self.backoff.clear()
        self.measured_at = float("-inf")  # never: monotonic() starts near 0 on a freshly booted machine

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_TICK_S)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("mesh: tick failed: %s", exc)
            await asyncio.sleep(TICK_S)

    # -- one round
    def _ready(self, relay: str) -> bool:
        retry = self.backoff.get(relay)
        return retry is None or time.monotonic() >= retry[0]

    def _failed(self, relay: str, error: str) -> None:
        _, delay = self.backoff.get(relay, (0.0, BACKOFF_MIN_S / 2))
        delay = min(BACKOFF_MAX_S, max(BACKOFF_MIN_S, delay * 2))
        self.backoff[relay] = (time.monotonic() + delay, delay)
        self.errors[relay] = error[:160]
        self.rtt.pop(relay, None)
        # Never kill the tunnel from here: streams in flight ride on it (a relayed upload died
        # at 93% when a ping, stuck behind it, timed out and the tunnel was torn down). A dead
        # tunnel is noticed and rebuilt by the connector itself.

    async def _measure(self, relay: str) -> float | None:
        try:
            port, route = await self.tunnel_port(relay)
        except Exception as exc:
            self._failed(relay, str(getattr(exc, "message", None) or exc) or type(exc).__name__)
            return None
        try:
            rtt = await ping(port)
        except asyncio.TimeoutError:
            if relay in self.rtt:  # busy, not gone: keep what we knew
                self.routes[relay] = route
                return self.rtt[relay]
            self._failed(relay, "ping timed out")
            return None
        except Exception as exc:
            self._failed(relay, str(exc) or type(exc).__name__)
            return None
        self.backoff.pop(relay, None)
        self.errors.pop(relay, None)
        self.rtt[relay], self.routes[relay] = rtt, route
        return rtt

    async def tick(self) -> None:
        self.last_tick = time.time()
        me = self.me()
        devices = await self.list_devices()
        rows = [d for d in devices
                if d.get("relay") and d.get("online") and d.get("device_id") and d["device_id"] != me]
        relays = [d["device_id"] for d in rows]
        self.tiers = {d["device_id"]: d.get("relay_tier") if d.get("relay_tier") in (CLOUD, "home") else None
                      for d in rows}
        if self.is_relay:
            # relays keep standing tunnels to all the other relays
            for relay in relays:
                if self._ready(relay):
                    await self._measure(relay)
            self.home = [r for r in relays if r in self.rtt]
            self._pin(set(self.home))
            return
        # a relay that went offline is no relay of ours: forget what we measured of it
        for gone in [r for r in self.rtt if r not in relays]:
            self.rtt.pop(gone, None)
        now = time.monotonic()
        remeasure = now - self.measured_at > REMEASURE_S or not self.home \
            or any(h not in relays for h in self.home) \
            or (len(self.home) < HOME_RELAYS and any(r not in self.rtt and self._ready(r) for r in relays))
        if remeasure:
            for relay in relays:
                if self._ready(relay):
                    await self._measure(relay)
            self.measured_at = now
        else:
            for relay in list(self.home):  # keep the standing ones standing (rebuilt if lost)
                if await self._measure(relay) is None:
                    self.home.remove(relay)
        self.home = self._choose([r for r in relays if r in self.rtt])
        self._pin(set(self.home))
        for relay in self.home:
            if now - self.warmed.get(relay, -1e9) > WARM_EVERY_S:
                try:
                    await self.warm(relay)
                    self.warmed[relay] = now
                except Exception as exc:
                    log.info("mesh: warming %s failed: %s", relay, exc)
        log.info("mesh: home relays %s", ", ".join(f"{r} ({self.rtt[r]:.0f} ms)" for r in self.home) or "none")

    def _tiered(self) -> bool:
        return any(tier is not None for tier in self.tiers.values())

    def _cloud(self, relay: str) -> bool:
        """A cloud relay, or any relay at all from a gateway without tiers."""
        return not self._tiered() or self.tiers.get(relay) == CLOUD

    def _order(self, relays: list[str]) -> list[str]:
        """Cloud relays first, each tier nearest first."""
        return sorted(relays, key=lambda r: (not self._cloud(r), self.rtt.get(r, float("inf")), r))

    def _sticky(self, measured: list[str], keep: list[str], slots: int) -> list[str]:
        """Fill ``slots`` from ``measured``, nearest first, keeping a current one unless another
        is clearly nearer (``SWITCH_RATIO``)."""
        keep = [h for h in keep if h in measured][:slots]
        for candidate in sorted(measured, key=lambda r: self.rtt[r]):
            if candidate in keep:
                continue
            if len(keep) < slots:
                keep.append(candidate)
                continue
            if not keep:
                break
            worst = max(keep, key=lambda r: self.rtt[r])
            if self.rtt[candidate] < self.rtt[worst] * SWITCH_RATIO:
                keep[keep.index(worst)] = candidate
        return keep

    def _choose(self, measured: list[str]) -> list[str]:
        """The HOME_RELAYS to keep: the nearest cloud relays (tiers from the cached device list),
        home-tier relays only for slots no cloud relay fills or when much nearer than the worst
        cloud relay kept; a current one stays unless another is clearly nearer."""
        cloud = [r for r in measured if self._cloud(r)]
        home = [r for r in measured if not self._cloud(r)]
        keep = self._sticky(cloud, list(self.home), HOME_RELAYS)
        if home:
            keep = keep + self._sticky(home, list(self.home), HOME_RELAYS - len(keep))
            # a home-tier relay much nearer than the worst cloud relay kept takes its slot
            for candidate in sorted(home, key=lambda r: self.rtt[r]):
                if candidate in keep:
                    continue
                kept_cloud = [r for r in keep if self._cloud(r)]
                if not kept_cloud:
                    break
                worst = max(kept_cloud, key=lambda r: self.rtt[r])
                ratio = HOME_KEEP_RATIO if candidate in self.home else HOME_RATIO
                if self.rtt[candidate] < self.rtt[worst] * ratio:
                    keep[keep.index(worst)] = candidate
        return self._order(keep)[:HOME_RELAYS]

    def _pin(self, wanted: set[str]) -> None:
        pin = getattr(self.connector, "pin", None)
        unpin = getattr(self.connector, "unpin", None)
        for relay in self.pinned - wanted:
            if unpin:
                unpin(relay)
        for relay in wanted - self.pinned:
            if pin:
                pin(relay)
        self.pinned = set(wanted)

    # -- for routing and the console
    def preferred(self) -> list[str]:
        """Relays to try: the home ones, then the other measured ones; cloud relays first, each
        nearest first (from an older gateway: nearest first)."""
        return [*self._order(list(self.home)), *self._order([r for r in self.rtt if r not in self.home])]

    def preferred_cloud(self) -> str | None:
        """The relay a stream will most likely take: the first preferred cloud relay, else the
        first preferred one (remote_warm fetches its relay ticket ahead)."""
        order = self.preferred()
        return next((r for r in order if self._cloud(r)), order[0] if order else None)

    def status(self) -> dict:
        return {"role": "relay" if self.is_relay else "member",
                "home": [{"device_id": r, "rtt_ms": round(self.rtt.get(r, 0)), "route": self.routes.get(r),
                          "tier": self.tiers.get(r)} for r in self.home],
                "measured": {r: round(v) for r, v in self.rtt.items()},
                "errors": dict(self.errors),
                "backoff": {r: round(at - time.monotonic()) for r, (at, _) in self.backoff.items()},
                "last_tick": self.last_tick}
