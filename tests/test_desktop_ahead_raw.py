"""Exercise capture selection with completed in-memory jobs; no screen, encoder, or stream."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch, sentinel

from agent_nexus import vnc


class AheadRawTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1.0
        self.loop = Mock()
        self.enterContext(patch.object(vnc, "time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch.object(vnc, "asyncio", SimpleNamespace(get_running_loop=lambda: self.loop)))

    @staticmethod
    def completed(result):
        future = asyncio.get_running_loop().create_future()
        future.set_result(result)
        return future

    @staticmethod
    async def bounded(job, operation):
        assert operation == "screen capture"
        return await job

    def session(self, ahead=None, interval=1 / 64):
        return SimpleNamespace(
            ahead=self.completed(ahead) if ahead is not None else None,
            _bounded=self.bounded,
            _interval=lambda: interval,
            capture_cost=0.015625,
            stats=SimpleNamespace(captures=[]),
            last_capture=0.0,
            last_raw=b"reference",
            capture=sentinel.capture_executor,
            _capture_job=sentinel.capture_callable,
        )

    def next_result(self, image, *, changed=False, started=1.0):
        self.loop.run_in_executor.return_value = self.completed((started, image, (2, 1), changed, 0.015625))

    def assertNewCapture(self, session, wait=0.0):
        self.loop.run_in_executor.assert_called_once_with(
            session.capture, session._capture_job, 0.0, 0.0, wait, session.last_raw,
        )

    async def test_fresh_ahead_is_consumed_once(self):
        first = b"current prefetched"
        session = self.session((1.0 - 1 / 32, first, (2, 1), True, 0.015625))
        self.assertEqual(await vnc.Session._grab_raw(session, 0.0), (first, (2, 1), True))
        self.assertEqual(session.last_capture, 1.0 - 1 / 32)
        self.assertIsNone(session.ahead)
        self.loop.run_in_executor.assert_not_called()

        later = b"subsequent grab"
        self.next_result(later)
        self.assertEqual(await vnc.Session._grab_raw(session, 0.0), (later, (2, 1), False))
        self.assertNewCapture(session)
        self.assertEqual(session.stats.captures, [0.015625, 0.015625])

    async def test_older_ahead_is_replaced_but_its_change_is_carried(self):
        # 62.5ms is stale at the 50ms floor (at this 64fps interval).
        session = self.session((1.0 - 1 / 16, b"old prefetched", (2, 1), True, 0.015625))
        newer = b"new pixels, no additional dirty rect"
        self.next_result(newer)
        self.assertEqual(await vnc.Session._grab_raw(session, 0.0), (newer, (2, 1), True))
        self.assertEqual(session.last_capture, 1.0)
        self.assertIsNone(session.ahead)
        self.assertNewCapture(session)

    async def test_age_at_two_slower_frame_intervals_is_usable(self):
        interval = 1 / 32
        first = b"old by exactly two intervals"
        session = self.session((1.0 - 1 / 16, first, (2, 1), False, 0.015625), interval=interval)
        self.assertEqual(await vnc.Session._grab_raw(session, 0.0), (first, (2, 1), False))
        self.loop.run_in_executor.assert_not_called()

    async def test_no_prefetch_and_wait_timeout_produce_no_raw_frame(self):
        session = self.session()
        self.next_result(None)
        self.assertEqual(await vnc.Session._grab_raw(session, 0.03125), (None, None, False))
        self.assertEqual(session.last_capture, 0.0)
        self.assertEqual(session.stats.captures, [])
        self.assertNewCapture(session, wait=0.03125)
