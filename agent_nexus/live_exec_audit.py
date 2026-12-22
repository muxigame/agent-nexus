"""In-memory foundation for opt-in Workspace execution summaries.

This module is not a route. Callers must obtain identities from gateway
authentication and the registered device link, not tool arguments.
"""
from collections import deque
from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import RLock
from time import monotonic

TASK_LABELS = {"diagnostics": "诊断", "device-check": "设备检查", "latency": "延迟验收", "maintenance": "维护"}
_PUBLIC_COMMANDS = {
    "git status", "git status --short", "git diff --check", "git --version",
    "node --version", "python --version", "python3 --version",
}


@dataclass
class _Run:
    ident: str
    actor: str
    device: str
    workspace: str
    label: str
    expires: float
    link: object | None = None
    share_with_owner: bool = False
    grant_ref: str | None = None
    commands: deque = field(default_factory=lambda: deque(maxlen=32))


class LiveExecAudit:
    def __init__(self, *, clock=monotonic):
        self._clock = clock
        self._lock = RLock()
        self._runs: dict[str, _Run] = {}

    def _sweep(self, now):
        for ident, run in tuple(self._runs.items()):
            if run.expires <= now:
                del self._runs[ident]

    def open(self, *, actor: str, device: str, workspace: str, label: str, ttl: int = 300, link: object | None = None,
             share_with_owner: bool = False, grant_ref: str | None = None) -> str:
        if not actor or not device or not workspace or label not in TASK_LABELS or type(ttl) is not int or not 1 <= ttl <= 480:
            raise ValueError("invalid audit session")
        if type(share_with_owner) is not bool:
            raise ValueError("invalid audit sharing choice")
        with self._lock:
            now = self._clock()
            self._sweep(now)
            if len(self._runs) >= 128 or sum(run.actor == actor for run in self._runs.values()) >= 8:
                raise ValueError("audit session limit reached")
            ident = token_urlsafe(24)
            self._runs[ident] = _Run(ident, actor, device, workspace, TASK_LABELS[label], now + ttl, link, share_with_owner, grant_ref)
            return ident

    def shared_bindings(self, device: str) -> list[tuple[str, str, str]]:
        # Internal list: identity never appears in the owner response.
        with self._lock:
            self._sweep(self._clock())
            return [(run.ident, run.actor, run.workspace) for run in self._runs.values()
                    if run.share_with_owner and run.device == device]

    def grant_binding(self, session: str):
        with self._lock:
            self._sweep(self._clock())
            run = self._runs.get(session)
            return (run.actor, run.share_with_owner, run.grant_ref) if run else None

    def link_matches(self, session: str, link: object) -> bool:
        with self._lock:
            self._sweep(self._clock())
            run = self._runs.get(session)
            return run is not None and run.link is link

    def close(self, *, actor: str, device: str, workspace: str, session: str) -> bool:
        with self._lock:
            self._sweep(self._clock())
            run = self._runs.get(session)
            if run is None or (run.actor, run.device, run.workspace) != (actor, device, workspace):
                return False
            del self._runs[session]
            return True

    def discard_scope(self, *, actor: str, device: str, workspace: str) -> None:
        """Invalidate every audit window in this scope, not its commands."""
        with self._lock:
            self._sweep(self._clock())
            for ident, run in tuple(self._runs.items()):
                if (run.actor, run.device, run.workspace) == (actor, device, workspace):
                    del self._runs[ident]

    def live(self, *, actor: str, device: str, workspace: str) -> list[dict]:
        with self._lock:
            now = self._clock()
            self._sweep(now)
            return [{"id": run.ident, "task_label": run.label, "device_id": run.device, "state": "active",
                     "commands": [dict(cmd) for cmd in run.commands]}
                    for run in self._runs.values() if (run.actor, run.device, run.workspace) == (actor, device, workspace)]

    def started(self, *, actor: str, device: str, workspace: str, session: str, command: str) -> str | None:
        """Called only after successful device spawn, once for that spawn."""
        with self._lock:
            now = self._clock()
            self._sweep(now)
            run = self._runs.get(session)
            if run is None or (run.actor, run.device, run.workspace) != (actor, device, workspace):
                return None
            ident = token_urlsafe(16)
            summary = command if command in _PUBLIC_COMMANDS else "Workspace 命令（详情未记录）"
            run.commands.append({"id": ident, "summary": summary, "state": "running"})
            return ident

    def finished(self, *, device: str, session: str, execution: str, exit_code: int, duration_ms: int) -> bool:
        """Completion from the same authenticated device link; never starts any work."""
        if type(exit_code) is not int or type(duration_ms) is not int or duration_ms < 0:
            return False
        with self._lock:
            now = self._clock()
            self._sweep(now)
            run = self._runs.get(session)
            if run is None or run.device != device:
                return False
            item = next((item for item in run.commands if item["id"] == execution), None)
            if item is None or item["state"] != "running":
                return False
            item.update(state="finished", exit_code=exit_code,
                        duration_ms=duration_ms)
            return True


    def requested(self, *, actor: str, device: str, workspace: str, session: str, command: str) -> str | None:
        """Record a gateway request, not an OS execution."""
        with self._lock:
            ident = self.started(actor=actor, device=device, workspace=workspace, session=session, command=command)
            if ident is not None:
                self._runs[session].commands[-1]["state"] = "request_pending"
            return ident

    def request_status(self, *, actor: str, device: str, workspace: str, session: str,
                       request: str, state: str, exit_code: int | None = None) -> None:
        if state not in {"gateway_sent", "device_running", "device_exit", "unconfirmed"}:
            return
        if state == "device_exit" and type(exit_code) is not int:
            return
        with self._lock:
            self._sweep(self._clock())
            run = self._runs.get(session)
            if run is None or (run.actor, run.device, run.workspace) != (actor, device, workspace):
                return
            item = next((item for item in run.commands if item["id"] == request), None)
            if item is None or item["state"] not in {"request_pending", "gateway_sent"}:
                return
            item["state"] = state
            if state == "device_exit":
                item["exit_code"] = exit_code
