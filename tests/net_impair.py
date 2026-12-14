"""Seeded network impairment for the lane tests: loss (random or bursty), delay, jitter, reordering,
duplication and a token-bucket bottleneck with a bounded queue.

``Impairment.schedule(size, now)`` is pure and deterministic for a seed: the delivery times of one
packet (none: lost, two: duplicated). Two drivers use it:

* ``SimNet``: virtual time (a heap of events), for the sender/receiver/rate-controller tests, which
  are then exactly reproducible and run in milliseconds;
* ``UdpImpairProxy``: a real asyncio UDP proxy on loopback (punching, fallback), with ``blackhole``.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import random


class Impairment:
    def __init__(self, seed: int = 1, *, loss: float = 0.0, burst: tuple[float, float] | None = None,
                 delay: float = 0.0, jitter: float = 0.0, reorder: float = 0.0, reorder_delay: float = 0.01,
                 duplicate: float = 0.0, rate_bps: float | None = None, queue_s: float = 0.25):
        self.random = random.Random(seed)
        self.loss = loss
        self.burst = burst  # Gilbert: (p good->bad, p bad->good); every packet in "bad" is lost
        self.bad = False
        self.delay = delay
        self.jitter = jitter
        self.reorder = reorder
        self.reorder_delay = reorder_delay
        self.duplicate = duplicate
        self.rate_bps = rate_bps
        self.queue_s = queue_s
        self.busy_until = 0.0
        self.last_delivery = 0.0
        self.blackhole = False
        self.sent = self.dropped = self.queue_drops = 0
        self.queue_delays: list[float] = []

    def schedule(self, size: int, now: float) -> list[float]:
        self.sent += 1
        r = self.random
        lost = False
        if self.burst is not None:
            enter, leave = self.burst
            self.bad = (r.random() >= leave) if self.bad else (r.random() < enter)
            lost = self.bad
        if self.loss and r.random() < self.loss:
            lost = True
        reorder = r.random() < self.reorder
        extra = r.random() * self.reorder_delay
        dup = r.random() < self.duplicate
        jitter = r.random() * self.jitter
        if self.blackhole or lost:
            self.dropped += 1
            return []
        at = now
        if self.rate_bps:
            start = max(now, self.busy_until)
            if start - now > self.queue_s:
                self.queue_drops += 1
                self.dropped += 1
                return []
            self.busy_until = start + size * 8 / self.rate_bps
            self.queue_delays.append(self.busy_until - now)
            at = self.busy_until
        at += self.delay
        # jitter keeps the order (a link's queue); reordering is the explicit extra delay
        at = max(at + jitter, self.last_delivery)
        self.last_delivery = at
        if reorder:
            at += extra
        times = [at]
        if dup:
            times.append(at + 0.001)
        return times


class SimNet:
    """Virtual time: ``at(t, fn)`` schedules, ``run_until(t)`` runs the events in order."""

    def __init__(self):
        self.now = 0.0
        self.events: list = []
        self.seq = itertools.count()

    def at(self, when: float, fn, *args) -> None:
        heapq.heappush(self.events, (when, next(self.seq), fn, args))

    def run_until(self, end: float) -> None:
        while self.events and self.events[0][0] <= end:
            when, _, fn, args = heapq.heappop(self.events)
            self.now = max(self.now, when)
            fn(*args)
        self.now = end


class UdpImpairProxy(asyncio.DatagramProtocol):
    """``listen`` <-> ``target`` over UDP with an Impairment each way. The first source that writes to
    ``listen`` is the client; packets from ``target`` go back to it."""

    def __init__(self, target, forward: Impairment | None = None, back: Impairment | None = None):
        self.target = target
        self.forward = forward or Impairment()
        self.back = back or Impairment(2)
        self.client = None
        self.transport = None
        self.upstream = None
        self.blackhole = False
        self.started = 0.0

    @classmethod
    async def start(cls, listen, target, **kwargs) -> "UdpImpairProxy":
        loop = asyncio.get_running_loop()
        proxy = cls(target, **kwargs)
        proxy.started = loop.time()
        proxy.transport, _ = await loop.create_datagram_endpoint(lambda: proxy, local_addr=listen)
        proxy.upstream, _ = await loop.create_datagram_endpoint(lambda: _Back(proxy), local_addr=(listen[0], 0))
        return proxy

    @property
    def addr(self):
        return self.transport.get_extra_info("sockname")[:2]

    def _send(self, impair: Impairment, transport, data, addr) -> None:
        if self.blackhole:
            return
        loop = asyncio.get_running_loop()
        now = loop.time() - self.started
        for when in impair.schedule(len(data), now):
            loop.call_later(max(0.0, when - now), self._out, transport, data, addr)

    def _out(self, transport, data, addr) -> None:
        if not self.blackhole and not transport.is_closing():
            transport.sendto(data, addr)

    def datagram_received(self, data, addr):
        self.client = addr
        self._send(self.forward, self.upstream, data, self.target)

    def back_received(self, data):
        if self.client is not None:
            self._send(self.back, self.transport, data, self.client)

    def close(self):
        for transport in (self.transport, self.upstream):
            if transport is not None:
                transport.close()


class _Back(asyncio.DatagramProtocol):
    def __init__(self, proxy: UdpImpairProxy):
        self.proxy = proxy

    def datagram_received(self, data, addr):
        self.proxy.back_received(data)
