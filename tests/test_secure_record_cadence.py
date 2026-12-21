import asyncio
import secrets
import unittest

from agent_nexus import e2e, remote_hub
from agent_nexus.secure_record_cadence import SecureRecordCadence


class E2ERecordTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_duplex_split_and_origins(self):
        ticket = secrets.token_urlsafe(32)
        up0 = remote_hub.hello2('desktop', ticket)
        down0 = b'test reverse prelude of different length\n'
        u, d, replacement = object(), object(), object()
        sx, rr = SecureRecordCadence(u, len(up0)), SecureRecordCadence(u, len(up0))
        rx, sr = SecureRecordCadence(d, len(down0)), SecureRecordCadence(d, len(down0))
        up = remote_hub.frame(remote_hub.DATA, b'x' * (e2e.MAX_RECORD + 23))
        down = remote_hub.frame(remote_hub.DATA, b'rrrr')
        done = asyncio.get_running_loop().create_future()

        async def target(r, w):
            try:
                self.assertEqual(await r.readexactly(len(up0)), up0)
                w.write(down0)
                await w.drain()
                rd, wr = e2e.wrap(r, w, ticket, e2e.TARGET, rx_cadence=rr, tx_cadence=sr)
                try:
                    wr.write(down)
                    await wr.drain()
                    self.assertEqual(await rd.readexactly(len(up)), up)
                finally:
                    rd.cancel()
                    await asyncio.gather(rd._pump, return_exceptions=True)
                done.set_result(None)
            except BaseException as exc:
                done.set_exception(exc)
            finally:
                w.close()
                await w.wait_closed()

        server = await asyncio.start_server(target, '127.0.0.1', 0)
        async with server:
            r, w = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
            try:
                w.write(up0)
                await w.drain()
                self.assertEqual(await r.readexactly(len(down0)), down0)
                rd, wr = e2e.wrap(r, w, ticket, e2e.CALLER, rx_cadence=rx, tx_cadence=sx)
                try:
                    wr.write(up)
                    await wr.drain()
                    self.assertEqual(await rd.readexactly(len(down)), down)
                    await asyncio.wait_for(done, 3)
                finally:
                    rd.cancel()
                    await asyncio.gather(rd._pump, return_exceptions=True)
            finally:
                w.close()
                await w.wait_closed()
        span = lambda ledger, scope, hi: [r[:2] for r in ledger.cover(scope, 0, hi)]
        a, b = span(sx, u, len(up)), span(rr, u, len(up))
        self.assertEqual(a, b)
        self.assertEqual(len(a), 2)
        self.assertEqual(a[0][0], len(up0))
        self.assertEqual(span(rx, d, len(down)), span(sr, d, len(down)))
        self.assertEqual(span(rx, d, len(down))[0][0], len(down0))
        self.assertIsNone(sx.cover(replacement, 0, len(up)))
        self.assertIsNone(sx.cover(d, 0, len(up)))
        self.assertIsNone(sx.cover(u, 0, len(up)+1))
        self.assertIsNone(SecureRecordCadence(u, None).cover(u, 0, 1))
        default_r, default_w = e2e.wrap(asyncio.StreamReader(), w, ticket, e2e.CALLER)
        self.assertIsNone(default_r._cadence)
        self.assertIsNone(default_w._cadence)
        default_r.cancel()
        await asyncio.gather(default_r._pump, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
