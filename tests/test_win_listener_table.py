import ctypes
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from agent_nexus import supervisor as s, win_listener_table as w
from agent_nexus.registry import ServiceSpec


@unittest.skipUnless(sys.platform=="win32","Windows native layout")
class WindowsListenerTable(unittest.TestCase):
    @staticmethod
    def simulated(v4=(),v6=(),error6=0,truncated=False):
        tables={socket.AF_INET:(w._Row4,v4),socket.AF_INET6:(w._Row6,v6)}
        def query(buf,size,order,family,kind,res):
            assert kind==3
            if family==socket.AF_INET6 and error6:return error6
            typ,rows=tables[family]
            data=ctypes.cast(size,ctypes.POINTER(ctypes.c_uint32))
            need=4+ctypes.sizeof(typ)*len(rows)
            data[0]=need
            if buf is None:return 122
            ctypes.c_uint32.from_buffer(buf).value=len(rows)+(1 if truncated else 0)
            for i,(port,pid) in enumerate(rows):
                row=typ.from_buffer(buf,4+i*ctypes.sizeof(typ))
                row.state=2;row.port=socket.htons(port);row.pid=pid
            return 0
        return query

    def test_multiple_pid_and_failed_or_empty_table(self):
        with patch.object(w,"_native_query",return_value=self.simulated([(40000,123)],[(40000,321),(40001,321)])):
            result=w.listener_owners({40000,40001,40002})
            self.assertEqual(w.ownership(result,40001),(True,321))
            self.assertEqual(w.ownership(result,40002),(False,None))
            with self.assertRaises(w.TableUnavailable):w.ownership(result,40000)
        for func in (self.simulated([(40000,123)],error6=5),self.simulated(truncated=True)):
            with patch.object(w,"_native_query",return_value=func):
                with self.assertRaises(w.TableUnavailable):w.listener_owners({40000})
        with patch.object(w,"_native_query",return_value=self.simulated()):
            self.assertEqual(w.listener_owners(),{})

    def test_native_v4_v6_ownership_lifecycle(self):
        import os
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as a,socket.socket(socket.AF_INET6,socket.SOCK_STREAM) as b:
            a.bind(("127.0.0.1",0));b.bind(("::1",0))
            for q in (a,b):q.listen(1)
            ports={q.getsockname()[1] for q in (a,b)}
            self.assertEqual(w.listener_owners(ports),{p:{os.getpid()} for p in ports})
        self.assertEqual(w.listener_owners(ports),{})

    def test_tick_single_query_and_no_unsafe_start_or_takeover(self):
        with tempfile.TemporaryDirectory(prefix="anx-supervisor-control-") as t:
            sup=s.Supervisor(Path(t))
            sup.specs={n:ServiceSpec(n,Path(t),port=p,enabled=True,autostart=True)
                       for n,p in (("a",41001),("b",41002),("c",41003))}
            sup.rt={n:s.Runtime() for n in sup.specs}
            with patch.object(w,"listener_owners",return_value={41001:{123}}) as query:
                sup.tick()
                self.assertEqual(query.call_count,1)
                self.assertEqual(query.call_args.args[0],{41001,41002,41003})
                self.assertEqual(sup.rt["a"].status,"external")
            for query in (patch.object(w,"listener_owners",side_effect=w.TableUnavailable("test denied")),
                          patch.object(w,"listener_owners",return_value={41001:{123,234},41002:{55,66},41003:{44,77}})):
                with query,patch.object(s,"_spawn") as spawn,patch.object(s,"kill_tree") as kill:
                    with self.assertRaises(s.SupervisorError):sup.start("a")
                    with self.assertRaises(s.SupervisorError):sup.stop("a",takeover=True)
                    self.assertEqual(len(sup.autostart()),3)
                    spawn.assert_not_called();kill.assert_not_called()
