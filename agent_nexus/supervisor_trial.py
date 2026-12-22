"""Narrow, local-only entry to validate ownership before product API migration."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import math
import os
from pathlib import Path
import sys
import tempfile

from .supervisor_pipe import MAX_LINE, PipeClient, WorkerUnavailable


def allowed_root(root: Path) -> bool:
    return (os.name == "nt" and root == root.resolve()
            and root.parent == Path(tempfile.gettempdir()).resolve()
            and root.name.startswith("anx-owner-trial-") and root.is_dir())


def child_main(args):
    from .supervisor_intent import ProcessEpoch
    from .supervisor_owner import own
    if len(args) != 3 or sys.stdin.isatty() or sys.stdout.isatty():
        return 2
    try:
        root = Path(args[0]).resolve()
        controller = ProcessEpoch(int(args[1]), float(args[2]))
    except (OSError, ValueError, OverflowError):
        return 2
    if not allowed_root(root) or controller.pid <= 0 or not math.isfinite(controller.born) or controller.born <= 0:
        return 2
    own(root, sys.stdin.buffer, sys.stdout.buffer, controller=controller)
    return 0


class _OwnerWatch:
    """Wait on the real worker (not a Windows Python redirector) for this pipe."""
    def __init__(self, child_pid, epoch):
        import ctypes
        from ctypes import wintypes
        import psutil

        self.handle = None
        if (type(epoch) is not dict or type(epoch.get("pid")) is not int
                or type(epoch.get("born")) not in (int, float)):
            raise WorkerUnavailable("Missing Supervisor process identity")
        pid = epoch["pid"]
        try:
            process = psutil.Process(pid)
            if (process.create_time() != epoch["born"]
                    or (pid != child_pid and process.ppid() != child_pid)):
                raise WorkerUnavailable("Supervisor process does not match private launch")
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.restype = wintypes.BOOL
            self._kernel = k32
            k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
            k32.TerminateProcess.restype = wintypes.BOOL
            self.handle = k32.OpenProcess(0x100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
            if (not self.live() or psutil.Process(pid).create_time() != epoch["born"]):
                raise WorkerUnavailable("Supervisor process identity unavailable")
        except (OSError, ValueError, psutil.Error, WorkerUnavailable) as exc:
            self.close()
            raise WorkerUnavailable("Supervisor process identity unavailable") from exc

    def live(self):
        return bool(self.handle) and self._kernel.WaitForSingleObject(self.handle, 0) == 258  # WAIT_TIMEOUT

    def end_own_worker(self):
        if self.handle:
            state = self._kernel.WaitForSingleObject(self.handle, 0)
            if state == 258:  # WAIT_TIMEOUT: the exact worker is still alive
                self._kernel.TerminateProcess(self.handle, 1)
                state = self._kernel.WaitForSingleObject(self.handle, 3000)
            if state != 0:
                raise WorkerUnavailable("Supervisor cleanup not confirmed")

    def close(self):
        if self.handle:
            self._kernel.CloseHandle(self.handle)
            self.handle = None


async def exercise(cfg, seconds, *, product=False, account_probe=False, spawn=asyncio.create_subprocess_exec,
                   lifecycle=None, tray_bridge=None, stop_requested=None, http_ready=None):
    import psutil
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    command=[sys.executable]
    if not getattr(sys,"frozen",False):
        command+=["-B","-m","agent_nexus.cli"]
    issuer = psutil.Process()
    controller = (str(issuer.pid), repr(issuer.create_time()))
    state={"ready":False,"service_count":None}
    live=None
    cached=None
    gate=asyncio.Lock()
    formal = lifecycle is not None
    first_ready = asyncio.Event()
    stopping = False
    own_child = None
    watch = None

    def owner_live(lease):
        return (not stopping and lease is not None and live is lease and lease.available
                and (not formal or (watch is not None and watch.live())))

    class Control:
        accounts_revision = bool(account_probe)

        def cached(self):
            return cached if owner_live(live) else None

        async def act(self, op, name, kwargs):
            nonlocal cached
            if self.cached() is None:
                raise WorkerUnavailable("Supervisor unavailable")
            lease=live
            async with gate:
                if live is not lease or self.cached() is None:
                    raise WorkerUnavailable("Supervisor unavailable")
                result=await lease.call(op,{"name":name,**kwargs},8)
                cached=[result["service"] if row["name"]==name else row for row in cached]
                return result

        async def asset(self, name, kind, source="stdout"):
            lease = live
            def current():
                return owner_live(lease) and cached is not None
            async with gate:
                if not current():
                    raise WorkerUnavailable("Supervisor unavailable")
                result = await lease.call("service_asset", {"name": name, "kind": kind, "source": source}, 3)
                if not current():
                    raise WorkerUnavailable("Supervisor unavailable")
                return result, current

        async def configure(self, name, body):
            nonlocal cached
            lease=live
            if lease is None:
                raise WorkerUnavailable("Supervisor unavailable")
            async with gate:
                if live is not lease or self.cached() is None:
                    raise WorkerUnavailable("Supervisor unavailable")
                result=await lease.call("configure",{"name":name,"body":body},12)
                if result["status"]==200:
                    row=result["body"]["service"]
                    cached=[row if item["name"]==name else item for item in cached]
                return result

        async def plugins(self, op, **args):
            nonlocal cached
            lease=live
            if lease is None:
                raise WorkerUnavailable("Supervisor unavailable")
            async with gate:
                if live is not lease or self.cached() is None:
                    raise WorkerUnavailable("Supervisor unavailable")
                result=await lease.call(op,args,12)
                if 200 <= result["status"] < 300 and op in {"accounts_apply","active_session_changed","rescan_snapshot"}:
                    if op=="rescan_snapshot":
                        cached=result["body"]["services"]
                    else:
                        try:
                            refreshed=await lease.call("snapshot",{},3)
                            cached=refreshed if isinstance(refreshed,list) else None
                        except WorkerUnavailable:
                            cached=None  # mutation reply is known; refresh is not a retry
                if result["status"]==200 and op in {"plugin_activate","plugins_enable_many"}:
                    changed=([result["body"]["plugin"]] if op=="plugin_activate"
                             else result["body"]["plugins"])
                    updates={row["name"]:row for row in changed}
                    cached=[{key:updates[item["name"]].get(key,value) for key,value in item.items()}
                            if item["name"] in updates else item for item in cached]
                return result

    control = Control()

    async def owner_loop():
        nonlocal live, cached, own_child, watch
        for delay in ((0,) if formal else (0,.5,1.0)):
            if delay:
                await asyncio.sleep(delay)
            child=client=None
            deliberate_close = False
            try:
                child=await spawn(
                    *command,"__qa-supervisor-owner",str(cfg.root),*controller,
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,limit=MAX_LINE)
                own_child = child
                client=PipeClient(child)
                await client.call("hello",{"protocol":1},8)
                if formal:
                    watch = _OwnerWatch(child.pid, await client.call("owner_epoch", {}, 3))
                live=client
                while child.returncode is None and not stopping:
                    async with gate:
                        records=await client.call("snapshot",{},3)
                        if records is None:
                            await asyncio.sleep(.1)
                            continue
                        if (type(records) is not list or any(type(row) is not dict
                                or not isinstance(row.get("name"), str) for row in records)):
                            raise WorkerUnavailable("bad Supervisor snapshot")
                        cached=records
                        if not first_ready.is_set():
                            if formal:
                                # Child already holds the only root lease. Write the real
                                # Manager lifecycle record only after the child proves READY.
                                lifecycle.install()
                            if tray_bridge is not None:
                                tray_bridge.publish_ready(control, lease=client,
                                    is_current=lambda lease=client: owner_live(lease))
                            first_ready.set()
                        state.update(ready=True,service_count=len(records))
                    await asyncio.sleep(.25)
            except asyncio.CancelledError:
                deliberate_close = True
                raise
            except (OSError,WorkerUnavailable):
                pass
            finally:
                live=cached=None
                if tray_bridge is not None:
                    tray_bridge.invalidate(client)
                state.update(ready=False,service_count=None)
                if child is not None:
                    if (deliberate_close or stopping) and client is not None and client.available:
                        with suppress(WorkerUnavailable):
                            await client.call("close",{},8)
                    if child.stdin:
                        child.stdin.close()
                    try:
                        await asyncio.wait_for(child.wait(),10)
                    except TimeoutError:
                        if child.returncode is None:
                            child.terminate()
                        await child.wait()
                if watch is not None:
                    try:
                        await asyncio.to_thread(watch.end_own_worker)
                    finally:
                        watch.close()
                    watch = None

    async def ping(_):
        return JSONResponse({"scope":"isolated_supervisor_trial","ready":state["ready"]})

    async def services(_):
        return JSONResponse(dict(state),status_code=200 if state["ready"] else 503)

    app=Starlette(routes=[Route("/api/ping",ping),Route("/api/services",services)])
    if product:
        from types import SimpleNamespace
        from .web import build_app
        import re
        facade=SimpleNamespace(cfg=cfg)
        exposed=build_app(facade, lifecycle=lifecycle, supervisor_control=control, supervisor_preview=formal)
        async def guarded(scope,receive,send):
            path=scope.get("path","")
            method=scope.get("method","")
            base="/api/services"
            valid=(method in {"GET","HEAD"} and (path in {"/api/ping",base}
                   or re.fullmatch(base+r"/[^/]+(?:/(?:icon|logs(?:/stream)?))?",path)
                   or re.fullmatch(r"/api/plugins/[^/]+/logs(?:/stream)?",path)))
            valid=valid or (method=="POST" and not scope.get("query_string")
                            and (path=="/api/rescan" or re.fullmatch(base+r"/[^/]+/(start|stop|restart)",path)))
            valid=valid or (method=="PUT" and not scope.get("query_string") and re.fullmatch(base+r"/[^/]+/config",path))
            valid=valid or (method in {"GET","HEAD"} and not scope.get("query_string")
                            and (path=="/api/plugins" or re.fullmatch(r"/api/plugins/[^/]+",path)))
            valid=valid or (method=="POST" and not scope.get("query_string")
                            and (path=="/api/plugins/enable" or re.fullmatch(r"/api/plugins/[^/]+/(enable|disable)",path)))
            valid=valid or (method=="POST" and path in {"/api/plugins/uploads","/api/plugins/install"})
            valid=valid or (method=="GET" and re.fullmatch(r"/api/plugins/jobs/j_[0-9a-f]{12}",path))
            valid=valid or (account_probe and method in {"GET","HEAD","PUT"} and path=="/api/accounts")
            if scope["type"] == "lifespan" and formal:
                await exposed(scope,receive,send)
            elif scope["type"]=="http" and valid:
                await exposed(scope,receive,send)
            elif scope["type"]=="websocket":
                await send({"type":"websocket.close","code":1008})
            else:
                await JSONResponse({"error":"not part of the isolated Supervisor product trial"},
                                   status_code=503)(scope,receive,send)
        app=guarded
    if formal:
        from .cli import server_config
        config = server_config(app, cfg.host, cfg.port)
        config.lifespan = "on"
        config.timeout_graceful_shutdown = 4
    else:
        config = uvicorn.Config(app, host="127.0.0.1", port=cfg.port,
            lifespan="off", access_log=False, log_level="warning")
    server = uvicorn.Server(config)

    async def expire():
        nonlocal stopping
        deadline = asyncio.get_running_loop().time() + seconds
        while not server.should_exit:
            if stop_requested is not None and stop_requested.is_set():
                break
            if asyncio.get_running_loop().time() >= deadline:
                break
            if http_ready is not None and server.started and control.cached() is not None:
                http_ready.set()
            await asyncio.sleep(.05)
        stopping = True
        server.should_exit = True

    sampler = asyncio.create_task(owner_loop())
    handshake = asyncio.create_task(first_ready.wait())
    timer = asyncio.create_task(expire())
    try:
        if formal:
            await asyncio.wait((sampler, handshake, timer), return_when=asyncio.FIRST_COMPLETED)
            if not first_ready.is_set() or control.cached() is None:
                return 1
        await server.serve()
        return 0 if server.started else 1
    finally:
        stopping = True
        if tray_bridge is not None:
            tray_bridge.close()
        for task in (timer, handshake):
            task.cancel()
        try:
            if formal:
                # Give a bounded in-flight snapshot time to finish before CLOSE.
                # Never send CLOSE on a failed pipe or retry an uncertain action.
                await asyncio.wait((sampler,), timeout=12)
            if not sampler.done():
                sampler.cancel()
            results = await asyncio.gather(timer, handshake, sampler, return_exceptions=True)
            if own_child is not None and own_child.returncode is None:
                # A cancellation during the worker's own drain cannot bypass
                # reaping. This is the exact inherited subprocess handle.
                with suppress(ProcessLookupError):
                    own_child.kill()
                await asyncio.wait_for(own_child.wait(), 3)
            if formal and isinstance(results[-1], Exception):
                raise results[-1]
        finally:
            if watch is not None:
                try:
                    await asyncio.to_thread(watch.end_own_worker)
                finally:
                    watch.close()
            if formal and first_ready.is_set():
                lifecycle.finish()


def main(cfg,args):
    if (not allowed_root(cfg.root) or cfg.host!="127.0.0.1" or cfg.port==8399
            or not args.no_autostart or args.tray or args.open):
        raise SystemExit("Supervisor trial requires dedicated temp root and isolated serve options")
    asyncio.run(exercise(cfg,20,product=bool(getattr(args,"qa_supervisor_product",False))))
    return 0


def preview_main(cfg, args):
    """Run the real serve lifecycle in a restricted per-user QA root only."""
    from . import accounts, winsession
    from .lifecycle import Lifecycle
    import threading

    scope = winsession.process_logon_scope() if os.name == "nt" else None
    if (not allowed_root(cfg.root) or scope is None or scope[0] == "S-1-5-18" or scope[1] == 0
            or cfg.host != "127.0.0.1" or cfg.port == 8399 or not 1024 <= cfg.port <= 65535
            or not args.no_autostart or args.open or args.qa_supervisor_owner or args.qa_supervisor_product
            or cfg.builtins or cfg.desktop or cfg.terminal or cfg.files or cfg.agents or cfg.relay != "off"
            or accounts.configured(cfg.root)["mcp"] != accounts.ACTIVE
            or os.environ.get("ANX_DESKTOP_APP") or os.environ.get("MCPM_DESKTOP_APP")):
        raise SystemExit("Owner preview requires its own per-user temp root, disabled remote roles and isolated serve options")
    life = Lifecycle(cfg.root, strict_owner=True)
    if not args.tray:
        return asyncio.run(exercise(cfg, 30, product=True, lifecycle=life))

    from types import SimpleNamespace
    from .owner_cli_lifecycle import OwnerModePrerequisites, OwnerTrayLifecycle
    from .tray import Tray

    # Capabilities are complete only for the explicit restricted route set:
    # no account writes, normal tray system actions, remote roles or fallback.
    bridge = OwnerTrayLifecycle(OwnerModePrerequisites(True, True, True, True))
    stop = threading.Event()
    http_ready = threading.Event()
    tray_done = threading.Event()
    result = []

    def request_exit():
        life.request_exit("preview tray menu")
        stop.set()

    tray = Tray(SimpleNamespace(cfg=cfg), cfg.base_url, request_exit, owner=bridge, owner_preview=True)

    def serve():
        try:
            result.append(asyncio.run(exercise(cfg, 30, product=True, lifecycle=life,
                tray_bridge=bridge, stop_requested=stop, http_ready=http_ready)))
        finally:
            bridge.close()
            if http_ready.is_set():
                def reap_own_tray():
                    # All HTTP and owner child cleanup happened before this
                    # watchdog. A broken GUI backend cannot keep the preview alive.
                    if not tray_done.wait(8):
                        os._exit(1)
                threading.Thread(target=reap_own_tray, daemon=True).start()
                tray.stop()

    thread = threading.Thread(target=serve, name="anx-owner-preview-http", daemon=False)
    thread.start()
    try:
        # The main thread remains the tray event loop, never a Supervisor.
        if http_ready.wait(10) and thread.is_alive():
            tray.run()
    finally:
        tray_done.set()
        stop.set()
        thread.join()
    return result[0] if result else 1
