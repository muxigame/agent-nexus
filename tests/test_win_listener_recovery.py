"""Windows checks of deferred restart and bounded listener table churn."""
import ctypes
from pathlib import Path
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_nexus import supervisor as s, win_listener_table as w
from agent_nexus.registry import ServiceSpec

@unittest.skipUnless(sys.platform=="win32","Windows only")
class Recovery(unittest.TestCase):
    def test_one_tick_does_not_reuse_partial_table_after_failure(self):
        with tempfile.TemporaryDirectory(prefix="anx-listener-recovery-") as temp:
            root=Path(temp)
            sup=s.Supervisor(root)
            sup.specs={"synthetic":ServiceSpec("synthetic",root,port=52967,
                       command=[sys.executable,"-B","-c","pass"],installed=True,enabled=True,autorestart=True)}
            rt=s.Runtime(restart_at=time.time()-1,want_running=True)
            sup.rt={"synthetic":rt}
            with patch.object(w,"listener_owners",side_effect=w.TableUnavailable("IPv6 temporarily failed")), \
                 patch.object(s,"_spawn") as spawn:
                sup.tick()
                spawn.assert_not_called()
            self.assertIsNotNone(rt.restart_at,"transient listener error lost pending recovery")
            self.assertGreater(rt.restart_at,time.time())
            rt.restart_at=time.time()-1
            with patch.object(w,"listener_owners",return_value={}) as query, \
                 patch.object(s,"_spawn",return_value=SimpleNamespace(pid=1234)) as spawn, \
                 patch("agent_nexus.accounts.effective",return_value=None):
                sup.tick()
                self.assertGreaterEqual(query.call_count,2) # fresh start preflight, not tick cache
                spawn.assert_called_once()
            self.assertEqual(rt.status,"starting")

    def test_native_table_churn_and_size_are_bounded(self):
        seq=[]
        def fluctuations(buf,size,*args):
            n=ctypes.cast(size,ctypes.POINTER(ctypes.c_uint32))
            seq.append(buf is None)
            n[0]=400 if buf is None else n[0]+400
            return 122
        with patch.object(w,"_native_query",return_value=fluctuations):
            with self.assertRaises(w.TableUnavailable): w.listener_owners({52967})
        self.assertEqual(seq,[True,False,False,False])
        seq.clear()
        def huge(buf,size,*args):
            seq.append(buf)
            ctypes.cast(size,ctypes.POINTER(ctypes.c_uint32))[0]=16*1024*1024+1
            return 122
        with patch.object(w,"_native_query",return_value=huge):
            with self.assertRaises(w.TableUnavailable): w.listener_owners({52967})
        self.assertEqual(seq,[None])
