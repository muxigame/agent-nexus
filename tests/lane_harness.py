"""A host lane and a viewer lane on real loopback UDP, signaling through each other directly (the
E2E stream's part), with the candidates each side announces fixed by the test."""
from __future__ import annotations

import asyncio
import contextlib
import socket

from agent_nexus import lane
from agent_nexus import lane_punch as lp
from agent_nexus import lane_wire as lw


def loopback_aliases() -> bool:
    """127.0.0.2 / .3 answer (Linux: the whole 127/8 is loopback; macOS: only 127.0.0.1)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("127.0.0.3", 0))
        finally:
            sock.close()
        return True
    except OSError:
        return False


class Pair:
    def __init__(self):
        self.host_ep = self.viewer_ep = None
        self.host = self.viewer = None
        self.host_cands = []
        self.viewer_cands = []
        self.messages: list[tuple[str, dict]] = []
        self.received: list[lw.Frame] = []
        self.keys = 0
        self.tasks: set[asyncio.Task] = set()

    async def open(self):
        """The two endpoints (before ``start``, when a test needs the host's port first)."""
        if self.host_ep is None:
            self.host_ep = await lane.LaneEndpoint.create("0.0.0.0", 0, v6=False)
            self.viewer_ep = await lane.LaneEndpoint.create("0.0.0.0", 0, v6=False)

    async def start(self, host_cands, viewer_cands=None, *, check_window: float = lane.CHECK_WINDOW,
                    retry_every: float = lane.RETRY_EVERY, retry_max: int = lane.RETRY_MAX, mode: str = "on",
                    relay_fn=None, to_host_filter=None):
        """``host_cands(port)`` -> the host's candidates for its endpoint's port (likewise the viewer's;
        default: 127.0.0.1). ``relay_fn``: the viewer's relay allocation (lane.ViewerLane); ``to_host_filter(message)``
        rewrites what the viewer sends the host (an older host, say)."""
        await self.open()
        self.host_cands = host_cands(self.host_ep.port)
        self.viewer_cands = (viewer_cands or (lambda port: [lp.Candidate("host", "127.0.0.1", port, 4100)]))(
            self.viewer_ep.port)
        digest = lw.ticket_digest("the desktop ticket")

        async def host_gather(endpoint, mode, reflectors):
            return list(self.host_cands)

        async def viewer_gather(endpoint, mode, reflectors):
            return list(self.viewer_cands)

        loop = asyncio.get_running_loop()

        def to_viewer(message):
            self.messages.append(("host", message))
            loop.call_soon(self.viewer.on_message, message)

        def to_host(message):
            self.messages.append(("viewer", message))
            if to_host_filter is not None:
                message = to_host_filter(dict(message))
            task = loop.create_task(self.host.on_message(message))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

        def key():
            self.keys += 1
            self.want_key = True

        self.want_key = True
        self.host = lane.HostLane({"digest": digest.hex(), "mode": mode}, to_viewer, endpoint=self.host_ep,
                                  gather_fn=host_gather, on_key=key, check_window=check_window)
        self.viewer = lane.ViewerLane(mode, digest, to_host, endpoint=self.viewer_ep, gather_fn=viewer_gather,
                                      retry_every=retry_every, retry_max=retry_max, check_window=check_window,
                                      relay_fn=relay_fn)
        self.viewer.start()
        self.tasks.add(loop.create_task(self._collect()))
        self.tasks.add(loop.create_task(self._video()))

    async def _collect(self):
        async for frame in self.viewer.frames():
            self.received.append(frame)

    async def _video(self):
        """A 60 fps "encoder" on the host: a key frame when asked, small deltas otherwise."""
        while True:
            await asyncio.sleep(1 / 60)
            if self.host.usable:
                key, self.want_key = self.want_key, False
                frame = self.host.sender.frame if self.host.sender else 0
                self.host.submit(frame.to_bytes(4, "big") + bytes(4000 if key else 600), key)
            else:
                self.want_key = True

    async def until(self, predicate, timeout: float) -> float:
        """Seconds until ``predicate()`` held (AssertionError after ``timeout``)."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while not predicate():
            if loop.time() - start > timeout:
                raise AssertionError(f"not within {timeout} s")
            await asyncio.sleep(0.01)
        return loop.time() - start

    def uses(self) -> list[int]:
        return [m["pair"] for side, m in self.messages if side == "viewer" and m.get("t") == "lane-use"]

    def check_frames(self) -> None:
        """Whole, in order, from a key frame; a delta only right after the frame before it."""
        previous = None
        for frame in self.received:
            number = int.from_bytes(frame.data[:4], "big")
            assert number == frame.frame
            if previous is not None and frame.gen == previous.gen:
                assert frame.key or frame.frame == previous.frame + 1, (previous.frame, frame.frame)
            else:
                assert frame.key
            previous = frame

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with contextlib.suppress(BaseException):
                await task
        for side in (self.host, self.viewer):
            if side is not None:
                side.close()
        await asyncio.sleep(0.01)
        for endpoint in (self.host_ep, self.viewer_ep):
            if endpoint is not None:
                endpoint.close()
