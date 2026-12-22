"""Bounded private Manager-to-worker request/response transport."""
from __future__ import annotations

import asyncio
import json
from typing import Any

MAX_LINE = 2 * 1024 * 1024
_ALLOWED = frozenset({"hello", "snapshot", "start", "stop", "restart", "rescan", "rescan_snapshot", "configure", "plugin_activate", "plugins_enable_many", "plugin_view", "plugins_list", "archive_job", "job_status", "service_asset", "owner_epoch", "accounts_state", "accounts_apply", "active_session_changed", "close"})


class WorkerUnavailable(RuntimeError):
    """No trustworthy result; a side-effecting request must not be replayed."""


class WorkerRejected(WorkerUnavailable):
    """The owner explicitly answered without granting the requested operation."""


def encode(message: dict[str, Any]) -> bytes:
    wire = json.dumps(message, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    if len(wire) + 1 > MAX_LINE:
        raise WorkerUnavailable("Supervisor message exceeds limit")
    return wire + b"\n"


def decode(wire: bytes) -> dict[str, Any]:
    if not wire.endswith(b"\n") or len(wire) > MAX_LINE:
        raise WorkerUnavailable("Supervisor message was interrupted or too large")
    try:
        data = json.loads(wire)
    except (ValueError, UnicodeError) as exc:
        raise WorkerUnavailable("Supervisor returned invalid data") from exc
    if type(data) is not dict:
        raise WorkerUnavailable("Supervisor message is not an object")
    return data


class PipeClient:
    """One in-flight request. A lost reply poisons the generation, not the Manager loop."""
    def __init__(self, process: asyncio.subprocess.Process):
        self._process = process
        self._next = 0
        self._busy = False
        self.failed = False

    @property
    def available(self) -> bool:
        return not self.failed and self._process.returncode is None

    async def call(self, op: str, args: dict[str, Any], timeout: float = 3.0) -> Any:
        if op not in _ALLOWED:
            raise ValueError("unknown Supervisor operation")
        if self.failed or self._busy or self._process.returncode is not None:
            raise WorkerUnavailable("Supervisor unavailable or busy")
        self._next += 1
        req = encode({"id": self._next, "op": op, "args": args})
        self._busy = True
        try:
            async with asyncio.timeout(timeout):
                assert self._process.stdin is not None and self._process.stdout is not None
                self._process.stdin.write(req)
                await self._process.stdin.drain()
                response = decode(await self._process.stdout.readline())
                if (type(response.get("id")) is not int or response["id"] != self._next
                        or type(response.get("ok")) is not bool):
                    raise WorkerUnavailable("Supervisor response does not match the request")
        except asyncio.CancelledError:
            self.failed = True
            raise
        except (OSError, ValueError, WorkerUnavailable) as exc:
            self.failed = True
            raise WorkerUnavailable("Supervisor reply unavailable; operation outcome may be unknown") from exc
        finally:
            self._busy = False
        if not response["ok"]:
            raise WorkerRejected("Supervisor rejected the operation")
        return response.get("result")


def serve_pipe(reader, writer, *, open_owner):
    """Blocking worker entry, instantiated only after a valid parent hello.

    Owner provides bound operation handlers and a close callback. stdin/stdout
    must be anonymous inherited streams, never a listener or a named pipe.
    """
    handlers = close = None
    last_id = 0
    try:
        while wire := reader.readline(MAX_LINE + 1):
            message = decode(wire)
            req_id, op, args = message.get("id"), message.get("op"), message.get("args")
            if (type(req_id) is not int or req_id != last_id + 1
                    or type(op) is not str or op not in _ALLOWED or type(args) is not dict):
                raise WorkerUnavailable("invalid Supervisor request")
            last_id = req_id
            if handlers is None:
                if op != "hello" or args != {"protocol": 1}:
                    raise WorkerUnavailable("Supervisor protocol handshake required")
                handlers, close = open_owner()
                result = {"protocol": 1}
            elif op == "close" and not args:
                explicit = handlers.get("close")
                try:
                    if explicit is not None:
                        explicit()
                except Exception:
                    writer.write(encode({"id": req_id, "ok": False}))
                    writer.flush()
                    continue
                writer.write(encode({"id": req_id, "ok": True}))
                writer.flush()
                break
            elif op not in handlers or op in {"hello", "close"}:
                raise WorkerUnavailable("unsupported Supervisor request")
            else:
                try:
                    result = handlers[op](**args)
                except Exception:
                    # Do not expose internal exception content on a control pipe.
                    writer.write(encode({"id": req_id, "ok": False}))
                    writer.flush()
                    continue
            writer.write(encode({"id": req_id, "ok": True, "result": result}))
            writer.flush()
    finally:
        if close is not None:
            close()
