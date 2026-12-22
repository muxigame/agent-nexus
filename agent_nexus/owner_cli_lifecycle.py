"""Narrow readiness boundary for a future, explicitly enabled owner CLI."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from threading import RLock

from .tray_owner import TrayOwnerControl, TrayOwnerError


@dataclass(frozen=True)
class OwnerModePrerequisites:
    """Evidence supplied by the launcher, never API or CLI user arguments."""
    opt_in: bool = False
    single_owner_root: bool = False
    caller_coverage_complete: bool = False
    execution_account_coverage_complete: bool = False

    def permitted(self) -> bool:
        return all(value is True for value in (
            self.opt_in, self.single_owner_root, self.caller_coverage_complete,
            self.execution_account_coverage_complete,
        ))


@dataclass(eq=False)
class _Binding:
    control: object
    lease: object
    is_current: object
    bridge: TrayOwnerControl | None = None


class OwnerTrayLifecycle:
    """Stable unavailable-before-ready proxy; never receives a legacy Supervisor.

    Only the owner startup path can publish a binding, after authenticated
    hello and its first real snapshot. Invalidating an old lease cannot remove
    a new one. Closing is permanent and does not control a running operation.
    """
    def __init__(self, prerequisites: OwnerModePrerequisites, *, timeout: float = 12.0):
        self._prerequisites = prerequisites
        self._timeout = timeout
        self._lock = RLock()
        self._active: _Binding | None = None
        self._closed = False

    def _is_live(self, binding: _Binding) -> bool:
        with self._lock:
            if self._closed or self._active is not binding:
                return False
        try:
            return binding.is_current() is True
        except Exception:
            return False

    def publish_ready(self, control, *, lease, is_current) -> bool:
        if not self._prerequisites.permitted() or lease is None or not callable(is_current):
            return False
        loop = asyncio.get_running_loop()
        try:
            if is_current() is not True or not isinstance(control.cached(), list):
                return False
        except Exception:
            return False
        binding = _Binding(control, lease, is_current)
        lifecycle = self

        class Guarded:
            def cached(self):
                return control.cached() if lifecycle._is_live(binding) else None

            async def act(self, verb, name, kwargs):
                if not lifecycle._is_live(binding):
                    raise TrayOwnerError("服务守护进程暂不可用")
                result = await control.act(verb, name, kwargs)
                if not lifecycle._is_live(binding):
                    raise TrayOwnerError("操作结果暂未确认")
                return result

        binding.bridge = TrayOwnerControl(Guarded(), loop, timeout=self._timeout)
        with self._lock:
            if self._closed or self._active is not None:
                return False
            self._active = binding
        return True

    def invalidate(self, lease) -> None:
        with self._lock:
            if self._active is not None and self._active.lease is lease:
                self._active = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active = None

    def cached(self) -> list[dict] | None:
        with self._lock:
            binding = self._active
        return binding.bridge.cached() if binding and self._is_live(binding) else None

    def action(self, verb, name) -> str:
        with self._lock:
            binding = self._active
        if binding is None or not self._is_live(binding):
            raise TrayOwnerError("服务守护进程暂不可用")
        return binding.bridge.action(verb, name)
