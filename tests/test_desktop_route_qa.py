"""Exercise the actual endpoint bodies with synthetic transports, no service or device I/O."""
import ast
import contextlib
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock
import asyncio

from agent_nexus import desktop_route_qa as qa


class RemoteError(Exception):
    def __init__(self,status,message,code):
        self.status,self.message,self.code=status,message,code
    def body(self):
        return {"error":self.message}


class Socket:
    def __init__(self, protocols):
        self.scope={"subprotocols":protocols}
        self.path_params={"device_id":"peer"}
        self.query_params={}
        self.client=NS(host="127.0.0.1")
        self.closed = None
    async def accept(self, **kw):
        self.accepted=kw
    async def close(self, **kw):
        self.closed=kw


class EndpointTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key="QaFixtureLocalOnly_123456789012345678901234567"
        self.clock=0
        self.gate=qa.OneRoute(self.key,lambda:self.clock)
        self.desktop_calls=[]
        self.paths=[]
        relay=(NS(relayed=True,resume=True,target="peer"),"relay","test-ticket")
        plain=(NS(relayed=False,resume=True,target="peer"),"automatic","test-ticket")
        class Session:
            def __init__(s,path,ticket,**kw):
                s.path,s.ticket,s.kw=path,ticket,kw
                self.desktop_calls.append(s)
            async def run(s,_):
                pass
        connector=NS(hold=lambda peer:contextlib.nullcontext(),links={})
        data=dict(asyncio=asyncio,contextlib=contextlib,desktop_route_qa=qa,desktop_qa=self.gate,
                  __package__="agent_nexus",
                  remote=NS(RemoteError=RemoteError,DesktopSession=Session,desktop_close_reason=lambda *x:str(x[0])),
                  Request=object, JSONResponse=lambda content,**kwargs:NS(content=content,extras=kwargs),
                  LockError=type("LockError",(Exception,),{}), lock=NS(require_unlocked=lambda:None),
                  p2p_state={"connector":connector},p2p_config=AsyncMock(return_value={}),
                  p2p_link=AsyncMock(side_effect=lambda *a,**k:relay if k.get("direct") is False else plain),
                  take_ticket=AsyncMock(return_value={"server_id":"peer","ticket":"test-ticket"}),
                  tunnel_port=AsyncMock(return_value=(54321,"direct")),
                  target_resume=AsyncMock(return_value=True),
                  HubPath=lambda port,resume:NS(port=port,resume=resume,relayed=False,target="peer"),
                  note_route=lambda *a:self.paths.append(a),lane_mode_now=lambda:"off",
                  sup=NS(cfg=NS(remote_udp_lane="off")),TELEMETRY=NS(),desktop_live={})
        src=ast.parse(Path("agent_nexus/web.py").read_text(encoding="utf-8"))
        names={"qa_desktop_selection","remote_desktop_prepare","remote_desktop_socket"}
        selected=[n for n in ast.walk(src) if isinstance(n,ast.AsyncFunctionDef) and n.name in names]
        assert len(selected)==3
        exec(compile(ast.Module(body=selected,type_ignores=[]),"<production endpoint bodies>","exec"),data)
        self.d=data

    async def prepare(self,value=None):
        return await self.d["remote_desktop_prepare"](NS(query_params={},path_params={"device_id":"peer"},
            client=NS(host="127.0.0.1"),headers={qa.HEADER:value} if value is not None else {}))

    async def check_pinned(self,mode,has_relay):
        r=await self.prepare(mode+"."+self.key)
        self.assertEqual(r.content["relayed"],has_relay)
        tag=r.content["qa_protocol"]
        selected=self.gate.pending[2][0]
        gate_reuse=await self.prepare(mode+"."+self.key)
        self.assertEqual(gate_reuse.extras["status_code"],409)
        links=self.d["p2p_link"].await_count
        socket=Socket(["binary",tag])
        await self.d["remote_desktop_socket"](socket)
        self.assertEqual(self.d["p2p_link"].await_count,links)
        self.assertEqual(socket.accepted,{"subprotocol":"binary"})
        self.assertIsNone(socket.closed)
        s=self.desktop_calls[-1]
        self.assertIs(s.path,selected)
        self.assertTrue(s.path.resume)  # existing secure framing still active
        self.assertTrue(s.qa_route_locked)
        self.assertIsNone(s.kw["redial"])
        self.assertIsNone(s.kw["fresh_ticket"])
        self.assertEqual(s.kw["lane_mode"],"off")
        await self.d["remote_desktop_socket"](socket)
        self.assertEqual(socket.closed["code"],4404)

    async def test_direct(self):
        await self.check_pinned("direct",False)
        self.d["p2p_link"].assert_not_awaited()
        self.d["tunnel_port"].assert_awaited_once_with("peer")

    async def test_relay(self):
        await self.check_pinned("relay",True)
        self.d["tunnel_port"].assert_not_awaited()
        self.d["p2p_link"].assert_awaited_once_with("peer","desktop",direct=False)

    async def test_strict_unavailable_never_uses_opposite(self):
        self.d["tunnel_port"].side_effect=RemoteError(502,"not available","p2p_failed")
        r=await self.prepare("direct."+self.key)
        self.assertEqual(r.extras["status_code"],502)
        self.assertIsNone(self.gate.pending)
        self.d["p2p_link"].assert_not_awaited()

    async def test_normal_path_unchanged(self):
        self.d["stash_ticket"]=lambda *_:None
        r=await self.prepare()
        self.assertNotIn("qa_protocol",r.content)
        socket=Socket(["binary"])
        await self.d["remote_desktop_socket"](socket)
        s=self.desktop_calls[-1]
        self.assertFalse(hasattr(s,"qa_route_locked"))
        self.assertTrue(callable(s.kw["redial"]))
        self.assertTrue(callable(s.kw["fresh_ticket"]))

    def test_denied_expiry_wrong_peer_and_wrong_path(self):
        with self.assertRaises(qa.Denied): self.gate.begin("direct."+self.key,"192.0.2.1")
        m=self.gate.begin("direct."+self.key,"127.0.0.1")
        with self.assertRaises(qa.Denied): self.gate.issue("peer",m,(NS(relayed=True),"nomatch",""))
        tag=self.gate.issue("peer",m,(NS(relayed=False),"direct",""))
        with self.assertRaises(qa.Denied): self.gate.take([tag],"different","127.0.0.1")
        self.clock=46
        with self.assertRaises(qa.Denied): self.gate.take([tag],"peer","127.0.0.1")


if __name__=="__main__":
    unittest.main()
