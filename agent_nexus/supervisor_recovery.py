"""Crash-only restart policy for the expressly enabled Windows trial owner."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import uuid

import psutil
import sys

from . import accounts, paths, winjob, winsession
from .supervisor import SupervisorError, listener_of
from .supervisor_intent import Intent, Ledger, Ownership, ProcessEpoch, Recovery, Snapshot, decide

_UNKNOWN = "0" * 32


def verified_controller(declared: ProcessEpoch | None) -> ProcessEpoch | None:
    """Verify a live direct parent, or a single exact Windows venv redirector."""
    try:
        worker = psutil.Process()
        parent = psutil.Process(os.getppid())
        issuer = parent
        wrapper = None
        if declared is not None and parent.pid != declared.pid:
            if (getattr(sys, "frozen", False) or sys.platform != "win32"
                    or sys.prefix == sys.base_prefix or parent.ppid() != declared.pid):
                return None
            def executable(path):
                return os.path.normcase(os.path.realpath(path))
            if (executable(parent.exe()) != executable(sys.executable)
                    or executable(worker.exe()) != executable(sys._base_executable)):
                return None
            wrapper = ProcessEpoch(parent.pid, parent.create_time())
            issuer = psutil.Process(declared.pid)
            if executable(issuer.exe()) != executable(sys._base_executable):
                return None
        epoch = ProcessEpoch(issuer.pid, issuer.create_time())
        if (declared is not None and epoch != declared) or not issuer.is_running():
            return None
        own_scope = winsession.process_logon_scope()
        if own_scope is None or winsession.process_logon_scope(issuer.pid) != own_scope:
            return None
        if wrapper is not None:
            if (not epoch.born <= wrapper.born <= worker.create_time()
                    or winsession.process_logon_scope(wrapper.pid) != own_scope
                    or parent.ppid() != epoch.pid or psutil.Process(wrapper.pid).create_time() != wrapper.born):
                return None
        if not issuer.is_running() or psutil.Process(epoch.pid).create_time() != epoch.born:
            return None
        return epoch
    except (OSError, psutil.Error, ValueError, TypeError, AttributeError):
        return None


def trial_identity(root: Path, controller: ProcessEpoch | None = None) -> str | None:
    """Bind recovery to the exact surviving parent Manager and same logon/session.

    LocalSystem launching another user's session is deliberately unsupported.
    None never authorizes restart. No account name or token is persisted.
    """
    try:
        scope = winsession.process_logon_scope()
        parent = verified_controller(controller)
        config = json.loads(paths.config_path(root).read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            return None
        settings = config.get("accounts", {})
        if not isinstance(settings, dict):
            return None
        policy = settings.get("mcp", settings.get("default", accounts.ACTIVE))
        if scope is None or parent is None or not isinstance(policy, str):
            return None
        if scope[0] == "S-1-5-18" and policy.upper() not in {"SYSTEM", "ROOT"}:
            return None
        raw = repr((scope, parent.pid, parent.born, policy)).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:32]
    except (OSError, psutil.Error, ValueError, TypeError, KeyError):
        return None


class RecoverySession:
    """One owner lifetime. Caller holds both root lease and transaction mutex."""

    def __init__(self, root: Path, controller: ProcessEpoch | None = None):
        self.root = root.resolve()
        self.controller = controller
        self.ledger = Ledger(self.root)
        self.previous = self.ledger.read()
        self.scope = trial_identity(self.root,self.controller)
        previous = self.previous
        # If another session takes ownership, do not leave intentions dormant
        # for a later bounce back into the old account or parent generation.
        records = ({name: item for name, item in previous.services.items() if item.identity_generation == self.scope}
                   if previous is not None and not previous.clean and self.scope is not None else {})
        self.state = Snapshot(uuid.uuid4().hex, False, records)
        self.ledger.write(previous, self.state)

    def _current_scope(self):
        if self.scope is None:
            return None
        value = trial_identity(self.root,self.controller)
        return self.scope if value == self.scope else None

    def _replace(self, next_snapshot):
        self.ledger.write(self.state, next_snapshot)
        self.state = next_snapshot

    def _put(self, name, intent):
        self._replace(replace(self.state, services={**self.state.services, name: intent}))

    @staticmethod
    def _contract(sup, name):
        spec = sup.spec(name)
        data = json.dumps([spec.resolved_command(), str(spec.resolved_cwd()), spec.resolved_env(),
                           spec.host, spec.port], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    @staticmethod
    def _epoch(rt):
        if not rt.pid or not rt.create_time:
            return None
        return ProcessEpoch(rt.pid, rt.create_time)

    @classmethod
    def _managed_epoch(cls, rt):
        epoch = cls._epoch(rt)
        if epoch is None or rt.proc is None or rt.proc.poll() is not None:
            return None
        try:
            if rt.proc.pid == epoch.pid and winjob.contains(int(rt.proc._handle)):
                if psutil.Process(epoch.pid).create_time() == epoch.born:
                    return epoch
        except (OSError, ValueError, AttributeError, psutil.Error):
            pass
        return None

    @classmethod
    def _ownership(cls, sup, name, expected):
        spec, rt = sup.spec(name), sup.rt[name]
        current = cls._epoch(rt)
        try:
            candidate = psutil.Process(expected.pid)
            observed = ProcessEpoch(candidate.pid, candidate.create_time())
        except psutil.NoSuchProcess:
            if rt.pid is not None or spec.port is None:
                return Ownership.UNKNOWN, current
            try:
                in_use, _owner = listener_of(spec.host, spec.port)
                return (Ownership.FOREIGN if in_use else Ownership.EMPTY), current
            except (OSError, SupervisorError):
                return Ownership.UNKNOWN, current
        except (OSError, psutil.Error):
            return Ownership.UNKNOWN, current
        if current == observed == expected:
            return Ownership.OWNED, current
        return Ownership.FOREIGN, current

    def act(self, sup, op, name, kwargs, *, recovering=False):
        allowed = {} if op == "start" else {"takeover": bool}
        if (op not in {"start", "stop", "restart"} or any(key not in allowed or type(value) is not allowed[key]
                                                         for key, value in kwargs.items())):
            raise SupervisorError("invalid owner lifecycle arguments")
        spec = sup.spec(name)
        contract = self._contract(sup, name)
        scope = self._current_scope()
        previous = self.state.services.get(name)
        before = self._epoch(sup.rt[name])
        spent = recovering or bool(previous and previous.recovered and op == "start")
        # Pending is persisted before any side-effecting request, including a
        # refused transition. An interrupted write does not grant execution.
        intent = Intent("pending", contract, scope or _UNKNOWN, recovered=spent)
        self._put(name, intent)
        if recovering:
            def verify_account(account):
                if scope is None or self._current_scope() != scope or account is not None:
                    raise SupervisorError("recovery account scope changed or is unverified")
            verify_account(None)
            result = sup.start(name, recovery_guard=verify_account)
        else:
            result = getattr(sup, op)(name, **kwargs)
        rt = sup.rt[name]
        if op == "stop":
            self._put(name, replace(intent, state="stopped"))
        elif scope is not None and scope == self._current_scope() and spec.port is not None:
            current = self._managed_epoch(rt)
            if current is not None and (current != before or not recovering):
                self._put(name, replace(intent, state="running", process=current))
            elif (op == "start" and previous and previous.state == "running" and previous.process == before
                  and previous.contract == contract and previous.identity_generation == scope):
                # An idempotent start against a surviving, exact adopted epoch
                # retains the old commitment instead of inventing new custody.
                ownership, actual = self._ownership(sup, name, previous.process)
                if ownership is Ownership.OWNED and actual == before:
                    self._put(name, previous)
        return result

    def recover(self, sup):
        if self.previous is None or self.previous.clean or self._current_scope() is None:
            return
        for name, item in self.state.services.items():
            if name not in sup.specs or item.process is None or item.state != "running":
                continue
            # Cheap checks precede native ownership probes for stale records.
            spec = sup.spec(name)
            scope = self._current_scope()
            contract = self._contract(sup, name)
            if not spec.runnable or scope is None or contract != item.contract or scope != item.identity_generation:
                continue
            ownership, current = self._ownership(sup, name, item.process)
            if decide(self.previous, name, enabled=True, contract=contract, identity_generation=scope,
                      ownership=ownership, current=current) is Recovery.START:
                try:
                    self.act(sup, "start", name, {}, recovering=True)
                except (OSError, SupervisorError):
                    # A failed/blocked start leaves the previously persisted
                    # pending entry. No second recovery attempt for it.
                    continue

    def invalidate_account(self):
        stale = {name: replace(intent, state="pending", process=None)
                 for name,intent in self.state.services.items() if intent.state != "stopped"}
        try:
            self._replace(replace(self.state, services={**self.state.services, **stale}))
        finally:
            # No new recovery commitment can be minted on the old account scope.
            self.scope = None

    def seal_clean(self):
        self._replace(replace(self.state, clean=True, services={}))
