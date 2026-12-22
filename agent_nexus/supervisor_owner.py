"""Windows Supervisor owner for a private Manager-spawned child.

 Kept out of production entry points until Manager consumers are migrated.
 """
from __future__ import annotations

from contextlib import contextmanager
import os
from threading import RLock
from pathlib import Path

from .supervisor import Supervisor
from .supervisor_root import RootOwnerUnavailable, exclusive_root
from .supervisor_pipe import WorkerUnavailable, serve_pipe


@contextmanager
def owner_lease(root: Path):
    if os.name != "nt":
        raise WorkerUnavailable("Windows Supervisor owner required")
    lease = exclusive_root(root)
    try:
        lease.__enter__()
    except RootOwnerUnavailable as exc:
        raise WorkerUnavailable(str(exc)) from exc
    try:
        yield
    finally:
        lease.__exit__(None, None, None)


def own(root: Path, reader, writer, *, controller=None):
    """Use trusted startup arguments; root/identity are not IPC request options."""
    lease = None

    def open_owner():
        nonlocal lease
        admission = owner_lease(root.resolve())
        admission.__enter__()
        lease = admission
        from .service_config import configure_service
        from .supervisor_recovery import RecoverySession, verified_controller
        from .supervisor_accounts import AccountOwner
        from .plugins import install_interlock, installer, manage
        from .supervisor import SupervisorError

        gate = RLock()
        fence = install_interlock.TransactionFence(root)
        if controller is not None and verified_controller(controller) is None:
            raise WorkerUnavailable("unverified private Supervisor controller")
        recovering = RecoverySession(root,controller)
        sup = Supervisor(root)
        account_owner = AccountOwner(sup,recovering)
        original_tick = sup.tick
        original_rescan = sup.rescan

        def retain_adopted():
            # An adopted listener may continue running, but a bare pidfile
            # does not by itself grant an automatic restart after its loss.
            for rt in sup.rt.values():
                if rt.proc is None and rt.pid is not None:
                    rt.want_running = False
                    rt.restart_at = None

        def rescan():
            original_rescan()
            retain_adopted()
        sup.rescan = rescan
        retain_adopted()

        def gated(operation):
            def execute(*args, **kwargs):
                if not gate.acquire(blocking=False):
                    raise WorkerUnavailable("Supervisor is busy applying a transaction")
                try:
                    fence.assert_available()
                    return operation(*args, **kwargs)
                finally:
                    gate.release()
            return execute

        def tick():
            with gate:
                try:
                    fence.assert_available()
                except install_interlock.InstallRecoveryRequired:
                    return
                account_owner.suppress_unproved_autostart()
                return original_tick()
        sup.tick = tick
        # No broad autostart. Each recovery start must come from a committed
        # prior-generation intent and consume its one attempt before spawn.
        with gate:
            recovering.recover(sup)
        sup.run_background()

        def action(op):
            def apply(name, **kwargs):
                message = recovering.act(sup, op, name, kwargs)
                return {"message": message, "service": sup.snapshot(name)}
            return apply
        def plugin(operation, **kwargs):
            try:
                if operation == "plugin_activate":
                    if type(kwargs.get("enabled")) is not bool:
                        return {"status": 400, "body": {"error": "enabled must be boolean"}}
                    body = manage.set_enabled(sup, **kwargs)
                elif operation == "plugins_enable_many":
                    names=kwargs.get("names")
                    if not isinstance(names,list) or not all(isinstance(n,str) for n in names):
                        return {"status":400,"body":{"error":'body must be {"names": [...]}' }}
                    done,errors=[],[]
                    for name in names:
                        item=plugin("plugin_activate",name=name,enabled=True)
                        if item["status"]==200:
                            done.append(item["body"]["plugin"])
                        else:
                            errors.append({"name":name,"error":item["body"]["error"]})
                    body={"plugins":done,"errors":errors}
                elif operation == "plugin_view":
                    body = {"plugin": manage.plugin_view(sup, **kwargs)}
                else:
                    body = {"plugins": manage.plugin_views(sup)}
            except manage.PluginError as exc:
                return {"status": exc.status, "body": {"error": str(exc), **exc.extra}}
            except SupervisorError as exc:
                return {"status": 404 if str(exc).startswith("unknown ") else 409,
                        "body": {"error": str(exc)}}
            return {"status": 200, "body": body}

        jobs=manage.Jobs(sup,drive_install_health=True,install_fence=fence)
        jobs.install_lock=gate
        active_uploads={}

        def try_snapshot():
            if not gate.acquire(blocking=False):
                return None
            try:
                fence.assert_available()
                return sup.snapshots()
            finally:
                gate.release()

        def archive_job(body):
            if body.get("source") not in {"archive","zip"} or not body.get("upload_id") or body.get("path") or body.get("url"):
                return {"status":503,"body":{"error":"Only local uploaded archive installation is migrated"}}
            try:
                source=installer.source_from_body(body,jobs.uploads_dir())
                if Path(source.path).resolve().parent != jobs.uploads_dir().resolve() / body["upload_id"]:
                    raise installer.InstallError("上传的文件已失效，请重新选择","invalid_source")
                value=body.get("port")
                port=int(value) if value not in (None,"") else None
            except installer.InstallError as exc:
                return {"status":400,"body":{"error":str(exc),"code":exc.code}}
            except (TypeError,ValueError):
                return {"status":400,"body":{"error":"端口必须是数字"}}
            upload=body["upload_id"]
            if upload in active_uploads:
                return {"status":409,"body":{"error":"Upload already submitted"}}
            if not gate.acquire(blocking=False):
                return {"status":503,"body":{"error":"Supervisor is busy applying a transaction"}}
            try:
                fence.assert_available()
                active_uploads_copy={key:value for key,value in active_uploads.items()
                                     if jobs.get(value) is not None}
                active_uploads.clear()
                active_uploads.update(active_uploads_copy)
                job_id=jobs.start(source,enable=body.get("enable",True) is not False,port=port)
                active_uploads[upload]=job_id
                return {"status":202,"body":{"job_id":job_id}}
            finally:
                gate.release()

        def job_status(job_id,since):
            job=jobs.get(job_id,since)
            if job is None:
                return {"status":404,"body":{"error":"没有这个安装任务"}}
            return {"status":200,"body":job}

        def drain_jobs():
            import time
            while any(job["state"] == "running" for job in list(jobs.jobs.values())):
                time.sleep(.05)

        def explicit_close():
            drain_jobs()
            with gate:
                fence.assert_available()
                recovering.seal_clean()
            sup.shutdown()

        def close_owner():
            # EOF and malformed/lost IPC are crash-equivalent. Preserve
            # committed intent and adopted processes, but stop ticking and
            # keep ownership until jobs/monitor finish (or the parent reaps
            # this worker; the handle and its owned Job then close in-kernel).
            sup._stop.set()
            drain_jobs()
            if sup._thread is not None:
                sup._thread.join()

        def service_asset(name, kind, source="stdout"):
            from .registry import ICON_MAX_BYTES
            from .supervisor import SupervisorError
            from base64 import b64encode
            try:
                if kind == "log":
                    return {"status": 200, "path": str(sup.log_path(name, source))}
                if kind != "icon":
                    return {"status": 400, "error": "Unknown service asset"}
                path, problem = sup.spec(name).icon_file()
                if path is not None:
                    with path.open("rb") as stream:
                        data = stream.read(ICON_MAX_BYTES + 1)
                    if len(data) <= ICON_MAX_BYTES:
                        return {"status": 200, "suffix": path.suffix.lower(),
                                "content": b64encode(data).decode("ascii")}
                return {"status": 404, "error": problem or "no icon"}
            except SupervisorError as exc:
                return {"status": 404, "error": str(exc)}
            except OSError:
                return {"status": 404, "error": "Service asset unavailable"}

        def owner_epoch():
            import psutil
            process = psutil.Process()
            return {"pid": process.pid, "born": process.create_time()}

        def rescan_snapshot():
            sup.rescan()
            return {"status":200,"body":{"services":sup.snapshots()}}

        return ({
            "snapshot": try_snapshot, "archive_job": archive_job, "job_status": job_status,
            "service_asset": gated(service_asset), "owner_epoch": owner_epoch,
            "accounts_state": gated(account_owner.accounts_state),
            "accounts_apply": gated(account_owner.accounts_apply),
            "active_session_changed": gated(account_owner.active_session_changed),
            "start": gated(action("start")),
            "stop": gated(action("stop")), "restart": gated(action("restart")), "close": explicit_close,
            "rescan": gated(sup.rescan), "rescan_snapshot": gated(rescan_snapshot),
            "plugin_activate": gated(lambda **kw:plugin("plugin_activate",**kw)),
            "plugins_enable_many": gated(lambda **kw:plugin("plugins_enable_many",**kw)),
            "plugin_view": gated(lambda **kw:plugin("plugin_view",**kw)),
            "plugins_list": gated(lambda:plugin("plugins_list")),
            "configure": gated(lambda name, body: configure_service(sup,name,body))
        }, close_owner)

    try:
        serve_pipe(reader, writer, open_owner=open_owner)
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)
