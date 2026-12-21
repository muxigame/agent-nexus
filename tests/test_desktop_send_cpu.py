"""Check the frame body copy reduction against the original bytes and writer behavior."""

import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_nexus import vnc


def legacy_body(rects):
    return struct.pack(">BxH", 0, len(rects)) + b"".join(rects)


class FramebufferBodyTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def rectangles():
        payload = bytes(range(256)) * 2048
        au = struct.pack(">HHHHiII", 0, 0, 2560, 1440, vnc.H264, len(payload), 1) + payload
        cursor = struct.pack(">HHHHi", 0, 0, 1, 1, vnc.CURSOR) + b"\x00\x00\x00\x00\x80"
        return au, cursor

    def test_assembly_matches_legacy_bytes(self):
        au, cursor = self.rectangles()
        for rects in ([], [au], [cursor], [au, cursor], [au, b"", cursor], [au, memoryview(cursor)]):
            with self.subTest(count=len(rects)):
                self.assertEqual(vnc._framebuffer_update_body(rects), legacy_body(rects))
        for encode in (legacy_body, vnc._framebuffer_update_body):
            with self.assertRaisesRegex(TypeError, "sequence item 1"):
                encode([b"valid", object()])

    @staticmethod
    def session(*, fence=True):
        host = object.__new__(vnc.Session)
        host.writer = SimpleNamespace(write=Mock())
        host.stats = SimpleNamespace(flow=Mock())
        host.flow = vnc.Flow()
        host.flow.enabled = fence
        host.last_sent = -1
        return host

    async def test_single_write_same_fence_and_original_drain_gate(self):
        rects = list(self.rectangles())
        expected_body = legacy_body(rects)
        for enable_fence in (False, True):
            with self.subTest(fence=enable_fence):
                host = self.session(fence=enable_fence)
                at_drain, release = asyncio.Event(), asyncio.Event()

                async def drain():
                    at_drain.set()
                    await release.wait()

                host._drain = drain
                task = asyncio.create_task(host._send(rects))
                try:
                    await asyncio.wait_for(at_drain.wait(), 1.0)
                    expected = expected_body
                    if enable_fence:
                        expected += struct.pack(">BxxxIB", 248, vnc.FENCE_REQUEST, 8) + b"00000001"
                    host.writer.write.assert_called_once_with(expected)
                    self.assertEqual(host.flow.bytes, len(expected_body) if enable_fence else 0)
                    self.assertEqual(host.flow.seq, int(enable_fence))
                    self.assertFalse(task.done())
                    self.assertEqual(host.last_sent, -1)
                finally:
                    release.set()
                    await task
                self.assertNotEqual(host.last_sent, -1)
                host.writer.write.assert_called_once()

    async def test_failure_order_matches_legacy(self):
        rects = list(self.rectangles())
        for fault in ("body", "fence", "writer", "drain"):
            async def run(assemble):
                host = self.session()
                calls = []

                def write(_data):
                    calls.append("writer")
                    if fault == "writer":
                        raise BrokenPipeError("write")

                def fence(m):
                    calls.append("fence")
                    if fault == "fence":
                        raise ValueError("fence failed")
                    return vnc.Flow.fence(host.flow, m)

                async def drain():
                    calls.append("drain")
                    if fault == "drain":
                        raise TimeoutError("drain")

                host.writer.write.side_effect, host.flow.fence, host._drain = write, fence, drain
                with patch.object(vnc, "_framebuffer_update_body", assemble):
                    with self.assertRaises(Exception) as failed:
                        await host._send([b"valid", object()] if fault == "body" else rects)
                return type(failed.exception), str(failed.exception), calls, host.flow.seq, host.flow.bytes, host.last_sent

            with self.subTest(fault=fault):
                self.assertEqual(await run(vnc._framebuffer_update_body), await run(legacy_body))
