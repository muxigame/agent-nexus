"""User-mode, loopback, synthetic fixtures only. No service or gateway startup."""
import asyncio
import contextlib
import ctypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

from qa_keepalive_pulse import lib, run

LEGACY=("actual-own-listeners", "win32-gil-released", "win32-gil-held")
CASES=("baseline", *LEGACY, "patched-normal", "patched-slow")


@contextlib.contextmanager
def local_sockets(count, extra_pairs):
    with contextlib.ExitStack() as stack:
        listeners=[]
        for _ in range(count):
            srv=stack.enter_context(socket.socket(socket.AF_INET,socket.SOCK_STREAM))
            srv.bind(("127.0.0.1",0)); srv.listen(8)
            listeners.append(srv)
        for i in range(extra_pairs):
            srv=listeners[i%count]
            client=stack.enter_context(socket.create_connection(srv.getsockname(),timeout=1))
            stack.enter_context(srv.accept()[0])
            client.settimeout(1)
        yield listeners


async def isolated_manager(case):
    import qa_cached_runtime
    import psutil, uvicorn
    from agent_nexus import agent, auto_update, terminal, p2p, web
    from agent_nexus.agents import mcp_link
    from agent_nexus.cli import server_config
    from agent_nexus.registry import ServiceSpec
    from agent_nexus.supervisor import Supervisor
    root=Path(os.environ["ANX_SUPERVISOR_CONTROL_ROOT"])
    if not root.name.startswith("anx-supervisor-control-") or not root.is_dir() or any(root.iterdir()):
        raise RuntimeError("empty disposable fixture root required")

    ow=psutil.Process(os.getpid())
    sleepf=None
    if case.startswith("win32") or case=="patched-slow":
        native=(ctypes.PyDLL if case.endswith("held") else ctypes.WinDLL)("kernel32")
        sleepf=native.Sleep
        sleepf.argtypes=[ctypes.c_ulong];sleepf.restype=None
    readings=[]
    slept=set()
    start=lib["now"]
    async def no_background(*args,**kwargs):
        await asyncio.Event().wait()

    with local_sockets(3,96) as listeners:
        sup=Supervisor(root/"manager"); sup.specs.clear(); sup.rt.clear()
        ports={listener.getsockname()[1] for listener in listeners}
        for i,port in enumerate(sorted(ports)):
            spec=ServiceSpec(f"synthetic-port-{i}",root,port=port)
            sup.specs[spec.name]=spec
        def own_only(kind="tcp"):
            before=start()
            if (threading.current_thread().name=="mcpm-supervisor" and sleepf
                    and len(slept)<2 and (not slept or min(start()-t for t in slept)>1900)):
                slept.add(before);sleepf(1450)
            result=[SimpleNamespace(status=c.status,laddr=c.laddr,pid=ow.pid) for c in ow.net_connections(kind=kind)
                    if c.laddr and c.laddr.port in ports and c.status==psutil.CONN_LISTEN]
            readings.append((before,start()))
            return result

        async def serve_case():
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as http:
                http.bind(("127.0.0.1",0))
                port=http.getsockname()[1];sup.cfg.port=port
                # This fixture has no gateway, update checks, process launch or user settings writes.
                with patch.object(agent,"run_configured_agent",no_background), \
                     patch.object(auto_update,"loop",no_background), patch.object(p2p,"binary",lambda *_:None), \
                     patch.object(terminal,"available",lambda:False), patch.object(mcp_link.MCPLink,"start",lambda _:None), \
                     patch.object(psutil,"net_connections",own_only):
                    app=web.build_app(sup)
                    server=uvicorn.Server(server_config(app,"127.0.0.1",port))
                    begin=server.startup
                    async def startup(*args,**kwargs):
                        await begin(*args,**kwargs)
                        if case!="baseline":
                            await asyncio.to_thread(sup.run_background)
                        print(json.dumps({"port":port}),flush=True)
                    async def stop_after():
                        await asyncio.sleep(8.6)
                        server.should_exit=True
                    server.startup=startup
                    stopper=asyncio.create_task(stop_after())
                    try:
                        await server.serve(sockets=[http])
                    finally:
                        stopper.cancel()
                        sup._stop.set()
                        if sup._thread is not None:
                            await asyncio.to_thread(sup._thread.join,2)
                    print(json.dumps({"scan_count":len(readings),
                                      "scan_max_ms":max((b-a for a,b in readings),default=0),
                                      "simulated_slow_win32_calls":len(slept)}),flush=True)

        with contextlib.ExitStack() as native_patches:
            if case.startswith("patched"):
                from agent_nexus import win_listener_table
                real_snapshot=win_listener_table.listener_owners
                real_query=win_listener_table._native_query()
                def delayed_query(*args):
                    at=start()
                    if (threading.current_thread().name=="mcpm-supervisor" and sleepf
                            and len(slept)<2 and (not slept or min(at-t for t in slept)>1900)):
                        slept.add(at);sleepf(1450)
                    return real_query(*args)
                def snapshot(asked):
                    assert asked==ports
                    at=start()
                    try:return real_snapshot(asked)
                    finally:readings.append((at,start()))
                native_patches.enter_context(patch.object(win_listener_table,"_native_query",lambda:delayed_query))
                native_patches.enter_context(patch.object(win_listener_table,"listener_owners",snapshot))
            await serve_case()


def bench():
    control_file=Path(__file__).with_name("qa_manager_loop_pulse.py")
    legacy=os.environ.get("ANX_SUPERVISOR_CONTROL_LEGACY")
    for case in (CASES if legacy else ("baseline","patched-normal","patched-slow")):
        with tempfile.TemporaryDirectory(prefix="anx-supervisor-control-") as root, contextlib.ExitStack() as stack:
            control=subprocess.Popen([sys.executable,"-B",str(control_file),"control","14"],
                                     stdout=subprocess.PIPE,text=True)
            child=subprocess.Popen([sys.executable,"-B",__file__,case],stdout=subprocess.PIPE,text=True,
                env={**os.environ,"ANX_SUPERVISOR_CONTROL_ROOT":root,
                     **({"PYTHONPATH":legacy} if case in LEGACY else {})})
            def stop(p):
                if p.poll() is None:p.terminate()
                p.wait(timeout=4);p.stdout.close()
            stack.callback(stop,child);stack.callback(stop,control)
            c,m=(json.loads(p.stdout.readline())["port"] for p in (control,child))
            result=run(m,c,6)
            scans=json.loads(child.stdout.readline())
            obs=result["summary"]
            expected=case=="win32-gil-held"
            assert (obs["existing"]["first_after_write_ms"]>=800)==expected,(case,obs,scans)
            assert (obs["new"]["first_after_write_ms"]>=800)==expected,(case,obs,scans)
            assert obs["existing_opens"]==1 and obs["control"]["max_ms"]<100,(case,obs)
            assert (scans["scan_count"]>0)==(case!="baseline"),(case,scans)
            print(json.dumps({"case":case,"summary":obs,"scan":scans}),flush=True)


if __name__=="__main__":
    if len(sys.argv)==1:bench()
    elif sys.argv[1] in CASES:asyncio.run(isolated_manager(sys.argv[1]))
    else:raise ValueError("fixture cases only")
