"""Serialized owner-side account protocol; no REST authority lives here."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import uuid

from . import accounts, paths, winsession
from .supervisor_intent import JournalUnavailable
from .supervisor_recovery import RecoverySession

_KEYS = {"default", "mcp", "terminal"}


class WindowsAccountAuthority:
    """The real trial may save policy without moving MCP process identities.

    SYSTEM/Active Session movement is deliberately off pending exact-token
    launch, ACL ordering and validation under the real system service.
    The synthetic backend tests the complete owner transaction separately.
    """

    def __init__(self, root: Path):
        self.root = root

    def supported(self):
        return accounts.switching_supported()

    def policy(self):
        raw = paths.read_config(self.root).get("accounts", {})
        if not isinstance(raw, dict) or any(not isinstance(raw[key], str) for key in _KEYS & raw.keys()):
            raise ValueError("unreadable account policy")
        return {key: raw[key] for key in _KEYS & raw.keys()}

    def users(self):
        return accounts.local_users()

    def save(self, changes):
        accounts.save(self.root, changes)

    def target(self, label):
        if label.upper() in {"SYSTEM", "ROOT"}:
            scope = winsession.process_logon_scope()
            return scope if scope is not None and scope[0] == "S-1-5-18" else None
        return winsession.active_logon_scope()

    def may_move(self, target):
        return False  # no privileged account transition in the current candidate

    def proof(self, runtime):
        return RecoverySession._managed_epoch(runtime)

    def restart(self, sup, name, proof, target):
        raise RuntimeError("verified Windows account transition unavailable")


def _effective(raw):
    default = raw.get("default", accounts.ACTIVE)
    return {"default": default, "mcp": raw.get("mcp", default), "terminal": raw.get("terminal", default)}


class AccountOwner:
    """Every method is called under the owner gate, never from a Manager thread."""

    def __init__(self, sup, recovery, authority=None):
        self.sup = sup
        self.recovery = recovery
        self.authority = authority or WindowsAccountAuthority(sup.cfg.root)
        self.generation = uuid.uuid4().hex
        self.serial = 0
        raw = self._read()
        uses_active = raw is not None and _effective(raw)["mcp"].upper() not in {"SYSTEM", "ROOT"}
        self.last_active = self.authority.target(accounts.ACTIVE) if uses_active and self.authority.supported() else None

    def _revision(self, raw):
        data = json.dumps([self.generation, self.serial, raw], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def _reply(self, status, raw, outcome, results=(), error=None):
        revision = self._revision(raw)
        body = {"revision": revision, "outcome": outcome, "services": list(results)}
        if raw is not None:
            body["accounts"] = _effective(raw)
        if error:
            body["error"] = error
        return {"status": status, "body": body}

    def _read(self):
        try:
            return self.authority.policy()
        except (OSError, ValueError):
            return None

    def accounts_state(self):
        raw = self._read()
        if raw is None:
            return self._reply(503, None, "refused", error="Account policy is unavailable")
        return {"status": 200, "body": {"revision": self._revision(raw), "accounts": _effective(raw),
                 "users": self.authority.users(), "supported": self.authority.supported()}}

    def _running(self):
        rows = []
        for name, spec in sorted(self.sup.specs.items()):
            runtime = self.sup.rt.get(name)
            if runtime is not None and runtime.pid is not None and not spec.observed:
                rows.append((name, self.authority.proof(runtime)))
        return rows

    def _do_not_restart(self):
        for runtime in self.sup.rt.values():
            runtime.want_running = False
            runtime.restart_at = None

    def suppress_unproved_autostart(self):
        """Trial workers never auto-recreate a SYSTEM Active Session service with unverified identity."""
        if self.authority.supported():
            raw = self._read()
            if raw is None or _effective(raw)["mcp"].upper() not in {"SYSTEM", "ROOT"}:
                self._do_not_restart()

    def _dirty(self):
        try:
            self.recovery.invalidate_account()
        finally:
            # Even if the ledger write fails, this owner must never continue
            # automatic restart from an uncertain session transition.
            self._do_not_restart()

    def _fence_uncertain(self, old, actual):
        if actual is None or _effective(actual)["mcp"] != _effective(old)["mcp"]:
            # A write/read fault is not proof of the preimage, even when
            # this request intended to touch only the terminal setting.
            try:
                self._dirty()
            except JournalUnavailable:
                pass

    def _move(self, running, label, expected):
        outcomes = []
        for name, proof in running:
            rt = self.sup.rt.get(name)
            if proof is None or rt is None or self.authority.proof(rt) != proof:
                outcome = "unverified"
            elif expected is None or self.authority.target(label) != expected:
                outcome = "session_changed"
            else:
                try:
                    self.authority.restart(self.sup, name, proof, expected)
                    outcome = "restarted"
                except Exception:
                    outcome = "failed"
            outcomes.append({"name": name, "outcome": outcome})
        return outcomes

    def accounts_apply(self, expected_revision, changes):
        old = self._read()
        if old is None:
            return self._reply(503, None, "refused", error="Account policy is unavailable")
        if expected_revision != self._revision(old):
            return self._reply(409, old, "refused", error="Account policy changed; refresh before editing")
        if not self.authority.supported():
            return self._reply(409, old, "refused", error="Execution account switching is unavailable")
        if type(changes) is not dict or not changes or not set(changes) <= _KEYS:
            return self._reply(400, old, "refused", error="Invalid account changes")
        known = {user["name"] for user in self.authority.users()}
        if any(value is not None and (not isinstance(value, str) or value not in known) for value in changes.values()):
            return self._reply(400, old, "refused", error="Unrecognized execution account")
        new = dict(old)
        for key, value in changes.items():
            if value is None:
                new.pop(key, None)
            else:
                new[key] = value
        label = _effective(new)["mcp"]
        changing = _effective(old)["mcp"] != label
        target = self.authority.target(label) if changing else None
        if changing and (target is None or not self.authority.may_move(target)):
            return self._reply(409, old, "refused", error="The new MCP execution identity cannot be proved")
        running = self._running() if changing else []
        if changing:
            try:
                self._dirty()
            except JournalUnavailable:
                return self._reply(503, old, "refused", error="Account recovery state could not be invalidated")
        try:
            self.authority.save(changes)
        except (OSError, ValueError):
            actual = self._read()
            if actual == old:
                return self._reply(409, actual, "refused", error="Account policy was not committed")
            self.serial += 1
            self._fence_uncertain(old,actual)
            return self._reply(207, actual, "partial", error="Account commit could not be verified")
        actual = self._read()
        self.serial += 1
        if actual != new:
            self._fence_uncertain(old,actual)
            return self._reply(207, actual, "partial", error="Account commit could not be verified")
        results = self._move(running, label, target) if changing else []
        partial = any(row["outcome"] != "restarted" for row in results)
        return self._reply(207 if partial else 200, actual, "partial" if partial else "committed", results)

    def active_session_changed(self):
        raw = self._read()
        if raw is None or not self.authority.supported():
            return self._reply(503, raw, "refused", error="Active account policy unavailable")
        label = _effective(raw)["mcp"]
        if label.upper() in {"SYSTEM", "ROOT"}:
            return self._reply(200, raw, "committed")
        current = self.authority.target(accounts.ACTIVE)
        if current == self.last_active:
            return self._reply(200, raw, "committed")
        # Deduplicate before any mutation. An acknowledgement loss does not
        # qualify for a repeated restart, even for a partial transition.
        self.last_active = current
        self.serial += 1
        running = self._running()
        try:
            self._dirty()
        except JournalUnavailable:
            return self._reply(207, raw, "partial", error="Account recovery state could not be invalidated")
        target = self.authority.target(label)
        if target is None or not self.authority.may_move(target):
            return self._reply(207, raw, "partial", ({"name":name,"outcome":"unverified"} for name,_ in running),
                               error="The active execution identity cannot be proved")
        results = self._move(running, label, target)
        partial = any(row["outcome"] != "restarted" for row in results)
        return self._reply(207 if partial else 200, raw, "partial" if partial else "committed", results)
