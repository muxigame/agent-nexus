"""Conservative crash-intent format for a future Windows owner.

Not wired to serve or worker recovery. Callers must hold the canonical root
lease throughout read/modify/write and prove the current Windows identity
and socket/process ownership independently of this file.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import json
import math
import os
from pathlib import Path
import re
import tempfile

MAX_BYTES = 128 * 1024
MAX_SERVICES = 128
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_EPOCH = re.compile(r"[0-9a-f]{32}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class JournalUnavailable(RuntimeError):
    """The previous commitment is ambiguous; only a human may reconcile it."""


@dataclass(frozen=True)
class ProcessEpoch:
    pid: int
    born: float


@dataclass(frozen=True)
class Intent:
    state: str  # running | pending | stopped
    contract: str
    identity_generation: str
    process: ProcessEpoch | None = None
    recovered: bool = False


@dataclass(frozen=True)
class Snapshot:
    generation: str
    clean: bool
    services: dict[str, Intent]


class Ownership(Enum):
    UNKNOWN = "unknown"
    OWNED = "owned"
    FOREIGN = "foreign"
    EMPTY = "empty"  # Caller proves BOTH recorded PID epoch absent and listener absent.


class Recovery(Enum):
    HOLD = "hold"
    KEEP = "keep"
    START = "start"


def decide(previous: Snapshot, name: str, *, enabled: bool, contract: str,
           identity_generation: str, ownership: Ownership, current: ProcessEpoch | None = None) -> Recovery:
    """Classify one fact-proven old commitment. Never stop or take over another process."""
    intent = previous.services.get(name)
    if (previous.clean or enabled is not True or intent is None or intent.state != "running"
            or intent.contract != contract or intent.identity_generation != identity_generation
            or intent.process is None):
        return Recovery.HOLD
    if ownership is Ownership.OWNED and current == intent.process:
        return Recovery.KEEP
    if ownership is Ownership.EMPTY and current is None and not intent.recovered:
        return Recovery.START
    return Recovery.HOLD


def _require(value, pattern) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise JournalUnavailable("invalid journal identifier")
    return value


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate journal field")
        result[key] = value
    return result


def _decode(raw: bytes) -> Snapshot:
    try:
        wire = json.loads(raw, object_pairs_hook=_unique_json)
        if type(wire) is not dict or set(wire) != {"schema", "generation", "clean", "services"}:
            raise ValueError
        if type(wire["schema"]) is not int or wire["schema"] != 1 or type(wire["clean"]) is not bool:
            raise ValueError
        generation = _require(wire["generation"], _EPOCH)
        values = wire["services"]
        if type(values) is not dict or len(values) > MAX_SERVICES:
            raise ValueError
        services = {}
        for name, item in values.items():
            _require(name, _NAME)
            if (type(item) is not dict
                    or set(item) != {"state", "contract", "identity_generation", "process", "recovered"}
                    or type(item["recovered"]) is not bool):
                raise ValueError
            state = item["state"]
            if state not in ("running", "pending", "stopped"):
                raise ValueError
            process = item["process"]
            if state == "running":
                if type(process) is not dict or set(process) != {"pid", "born"}:
                    raise ValueError
                pid, born = process["pid"], process["born"]
                if type(pid) is not int or pid <= 0 or type(born) not in (int, float) or not math.isfinite(born) or born <= 0:
                    raise ValueError
                process = ProcessEpoch(pid, born)
            elif process is not None:
                raise ValueError
            services[name] = Intent(state, _require(item["contract"], _FINGERPRINT),
                                    _require(item["identity_generation"], _EPOCH), process, item["recovered"])
        return Snapshot(generation, wire["clean"], services)
    except (ValueError, TypeError, OverflowError) as exc:
        raise JournalUnavailable("invalid Supervisor intent journal") from exc


class Ledger:
    def __init__(self, root: Path):
        self.path = Path(root).resolve() / ".anx" / "supervisor-intent.json"

    def read(self) -> Snapshot | None:
        try:
            if self.path.is_symlink():
                raise JournalUnavailable("unexpected journal link")
            with self.path.open("rb") as handle:
                raw = handle.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise JournalUnavailable("could not access Supervisor intent journal") from exc
        if len(raw) > MAX_BYTES:
            raise JournalUnavailable("Supervisor intent journal exceeds limit")
        return _decode(raw)

    def write(self, expected: Snapshot | None, snapshot: Snapshot) -> None:
        # Reject bad or changed state instead of replacing it as a fresh start.
        if self.read() != expected:
            raise JournalUnavailable("Supervisor intent preimage changed")
        try:
            data = json.dumps({"schema": 1, **asdict(snapshot)}, allow_nan=False,
                              separators=(",", ":"), sort_keys=True).encode("utf-8")
        except (ValueError, TypeError) as exc:
            raise JournalUnavailable("unserializable Supervisor intent journal") from exc
        if len(data) > MAX_BYTES:
            raise JournalUnavailable("Supervisor intent journal exceeds limit")
        _decode(data)
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".supervisor-intent-",
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            raise JournalUnavailable("could not commit Supervisor intent journal") from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
