"""Optional adapter between Tray's worker and an already-running owner loop."""
from __future__ import annotations

import asyncio
import concurrent.futures


class TrayOwnerError(RuntimeError):
    """The operation was rejected or its result cannot be confirmed."""


class TrayOwnerControl:
    def __init__(self, control, loop: asyncio.AbstractEventLoop, *, timeout: float = 12.0):
        self._control = control
        self._loop = loop
        self._timeout = timeout

    def cached(self) -> list[dict] | None:
        try:
            rows = self._control.cached()
            return [dict(row) for row in rows] if isinstance(rows, list) else None
        except Exception:
            return None

    def action(self, verb: str, name: str) -> str:
        if verb not in {"start", "stop", "restart"} or not self._loop.is_running() or self.cached() is None:
            raise TrayOwnerError("服务守护进程暂不可用")
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is self._loop:
            raise TrayOwnerError("服务守护调用必须由托盘后台线程执行")
        kwargs = {} if verb == "start" else {"takeover": False}
        task = self._control.act(verb, name, kwargs)
        try:
            result = asyncio.run_coroutine_threadsafe(task, self._loop)
        except RuntimeError as exc:
            task.close()
            raise TrayOwnerError("服务守护进程暂不可用") from exc
        try:
            response = result.result(self._timeout)
        except concurrent.futures.TimeoutError as exc:
            # A remote state transition may have started. Never retry or cancel.
            raise TrayOwnerError("操作结果暂未确认") from exc
        except Exception as exc:
            raise TrayOwnerError(str(exc)) from exc
        if not isinstance(response, dict) or not isinstance(response.get("message"), str):
            raise TrayOwnerError("操作结果暂未确认")
        return response["message"]
