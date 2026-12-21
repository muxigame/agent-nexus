import asyncio
import json
import logging
import os
import sys
import unittest
from unittest.mock import patch

from agent_nexus import p2p


class HostCadenceLogTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, enabled):
        valid = dict(v=1, role=1, stream_serial=4, age_ms=301,
                     local_span=[41001,41002,999,1300], rx=5, tx=4,
                     kernel_delta=[5,4,None,0,3], rx_tail=[[0,5,300,280]], tx_tail=[[0,4,301,12]],
                     rx_slow=[[0,5,300,280]], tx_slow=[])
        prefix = "tcp-data-cadence "
        secret = "DO_NOT_LOG_THIS_TEST_SECRET"
        messages = ["ordinary debug line", prefix+json.dumps(valid),
                    prefix+json.dumps(dict(valid, secret=secret)),
                    prefix+json.dumps(dict(valid, local_span=[41001,41002,secret,1300])),
                    prefix+json.dumps(dict(valid, role=0)),
                    prefix+'{"v":1,"v":1,"secret":"'+secret+'"}',
                    " "+prefix+"{"+secret,
                    prefix+json.dumps(dict(valid, rx_tail=[[0,5,300,True]]))]
        code="import sys; sys.stderr.write("+repr("\n".join(messages)+"\n")+")"
        actual = asyncio.create_subprocess_exec

        async def spawn(_exe, *_args, **kwargs):
            if sys.platform != "win32":
                kwargs.pop("creationflags")
            return await actual(sys.executable, "-c", code, **kwargs)

        sidecar=p2p.AgentSidecar(sys.executable)
        sidecar.config={"control_plane":"http://127.0.0.1:9","server_id":"fixture","token":"fixture-only"}
        sidecar.target_port=0
        val="1" if enabled else ""
        with patch.dict(os.environ, {"MUXI_TCP_DATA_CADENCE":val,"ANX_SECURE_TCP_CADENCE":val}), \
             patch.object(asyncio,"create_subprocess_exec",spawn), \
             self.assertLogs(p2p.log,logging.INFO) as captured:
            task=asyncio.create_task(sidecar._run())
            try:
                for _ in range(400):
                    if sidecar.status["state"]=="exited": break
                    await asyncio.sleep(.02)
                else: self.fail("fixture process did not exit")
                self.assertEqual(sidecar.status["last"],"ordinary debug line")
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        captured_rows=[x.split("p2p agent tcp-data-cadence: ",1)[1] for x in captured.output
                       if "p2p agent tcp-data-cadence: " in x]
        self.assertNotIn(secret,"\n".join(captured.output))
        self.assertNotIn("tcp-data-cadence {",captured.output[-1])
        self.assertEqual([json.loads(row) for row in captured_rows],[valid] if enabled else [])

    async def test_default_host_probe_is_not_logged(self):
        await self.exercise(False)

    async def test_enabled_host_probe_only_logs_exact_numeric_schema(self):
        await self.exercise(True)


if __name__ == "__main__":
    unittest.main()
