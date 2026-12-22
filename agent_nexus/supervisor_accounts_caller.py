"""Private, capability-off caller facade for the supervisor account contract."""
from __future__ import annotations

from .supervisor_pipe import WorkerRejected, WorkerUnavailable

_KEYS = {"default", "mcp", "terminal"}
_OUTCOMES = {"committed", "partial", "refused"}


def _reply(status, **body):
    return {"status": status, "body": body}


def _revision(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256


class OwnerAccountCaller:
    """Use only from a trusted owner-aware web caller or system listener.

    Not a route and not an authorization check. A mounting caller must retain
    its existing REST permissions and keep active_session_changed private.
    The owner validates account labels, expected revision and actual processes.
    """
    def __init__(self, control, *, capable: bool = False):
        self._control = control if capable is True else None
        self._epoch = 0

    def close(self) -> None:
        self._epoch += 1
        self._control = None

    async def _invoke(self, op, *, mutates=False, **args):
        owner, epoch = self._control, self._epoch
        if owner is None:
            return _reply(503, error="Owner account controls unavailable")
        try:
            result = await owner.plugins(op, **args)
        except WorkerRejected:
            return _reply(409, error="Owner account controls rejected the operation")
        except (TimeoutError, OSError, WorkerUnavailable, ValueError):
            result = None
        # An operation may have been accepted before timeout or before the
        # caller window closed. Never retry, cancel or claim rollback.
        if epoch != self._epoch or not isinstance(result, dict):
            return (_reply(503, error="Operation result unconfirmed", outcome="unconfirmed") if mutates
                    else _reply(503, error="Owner account controls unavailable"))
        status, body = result.get("status"), result.get("body")
        if type(status) is not int or not 200 <= status <= 599 or not isinstance(body, dict):
            return (_reply(503, error="Operation result unconfirmed", outcome="unconfirmed") if mutates
                    else _reply(503, error="Owner account controls unavailable"))
        return {"status": status, "body": body}

    async def accounts_state(self):
        result = await self._invoke("accounts_state")
        if result["status"] < 300 and not _revision(result["body"].get("revision")):
            return _reply(503, error="Owner account controls unavailable")
        return result

    async def accounts_apply(self, expected_revision, changes):
        if not _revision(expected_revision) or type(changes) is not dict or not changes or not set(changes) <= _KEYS:
            return _reply(400, error="A revision and supported account changes are required", outcome="refused")
        if any(value is not None and not isinstance(value, str) for value in changes.values()):
            return _reply(400, error="Account choices must be labels or null", outcome="refused")
        result = await self._invoke("accounts_apply", mutates=True, expected_revision=expected_revision,
                                    changes=dict(changes))
        body = result["body"]
        if result["status"] < 300 or body.get("outcome") in _OUTCOMES:
            if (body.get("outcome") not in _OUTCOMES or not _revision(body.get("revision"))
                    or not isinstance(body.get("services"), list)
                    or (result["status"] < 300) != (body.get("outcome") in {"committed", "partial"})):
                return _reply(503, error="Operation result unconfirmed", outcome="unconfirmed")
        return result

    async def active_session_changed(self):
        """Trusted listener only. The caller cannot supply a user or session ID."""
        return await self._invoke("active_session_changed", mutates=True)
