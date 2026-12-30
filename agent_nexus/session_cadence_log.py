"""Keep only the helper's fixed-size media diagnostics in one small log file: the service's when it runs as
LocalSystem, else its Windows user's."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .vnc_cadence import CADENCE_MESSAGE, COUNT_LIMIT, DURATION_LIMIT_MS, VIEWER_LIMITS, valid_commit_report

LOGGER = "agent_nexus.vnc"
FILENAME = "desktop-helper-cadence.log"
MAX_BYTES = 256 * 1024
MAX_SUMMARY = 1280  # additional fixed-size numeric commit record, <= 8 rows
STATES = frozenset(("observed_pending_change", "observed_still", "unknown"))
ROOT_KEYS = frozenset(("send_gaps", "open_send_gap", "boundaries", "viewer", "fence"))
KEYS = ROOT_KEYS | STATES | VIEWER_LIMITS.keys() | {
    "state", "at_least_ms", "age_ms", "acks", "max_rtt_ms", "ack_age_ms", "oldest_inflight_ms",
    "wait_ge_100ms", "wait_max_ms", "wait_open_ms", "byte_wait_ms", "frame_wait_ms",
}


def _viewer_fence(value):
    if not isinstance(value, dict) or value.keys() != {"seen", "unknown_tail", "max_local_example"}:
        return False
    seen, missing, example = (value[k] for k in ("seen", "unknown_tail", "max_local_example"))
    if type(seen) is not int or type(missing) is not int or not 1 <= seen <= COUNT_LIMIT or not 0 <= missing <= seen:
        return False
    if example is None:
        return missing == seen
    if not isinstance(example, list) or len(example) != 6:
        return False
    seq, parse, enqueue, gate_kind, overlap, host_rtt = example
    return (
        type(seq) is int and 0 <= seq <= 0xffffffff
        and type(parse) is int and 0 <= parse <= DURATION_LIMIT_MS
        and type(enqueue) is int and 0 <= enqueue <= DURATION_LIMIT_MS
        and type(gate_kind) is int and gate_kind in (0, 1, 2, 3)
        and type(overlap) is int and 0 <= overlap <= parse and bool(overlap) == bool(gate_kind)
        and (host_rtt is None or type(host_rtt) is int and 0 <= host_rtt <= DURATION_LIMIT_MS)
    )


def _viewer_fence_peak(value):
    if type(value) is not list or len(value) != 3:
        return False
    seq, rtt, local = value
    if type(seq) is not int or not 0 <= seq <= 0xffffffff or type(rtt) is not int or not 0 <= rtt <= DURATION_LIMIT_MS:
        return False
    if local is None:
        return True
    if type(local) is not list or len(local) != 4 or any(type(v) is not int for v in local):
        return False
    parse, submit, gate_kind, overlap = local
    return (0 <= parse <= DURATION_LIMIT_MS and 0 <= submit <= DURATION_LIMIT_MS
            and gate_kind in (0, 1, 2, 3) and 0 <= overlap <= parse and bool(overlap) == bool(gate_kind))


def _safe_values(value, depth=0, section=None):
    if value is None or (type(value) is int and 0 <= value <= COUNT_LIMIT):
        return True
    if isinstance(value, str):
        return value in STATES
    if depth >= 3:
        return False
    if isinstance(value, list):
        return len(value) == 2 and all(type(item) is int and 0 <= item <= COUNT_LIMIT for item in value)
    return isinstance(value, dict) and all(
        (section is None and key == "viewer_canvas" and valid_commit_report(item))
        or (section == "fence" and key == "viewer_fence" and _viewer_fence(item))
        or (section == "fence" and key == "viewer_outer_pair" and type(item) is list and len(item) == 6
            and all(type(v) is int for v in item) and all(0 <= v <= 0xffffffff for v in item[:2])
            and 0 <= item[2] <= 100 and 0 <= item[3] <= 10000 and all(abs(v) <= 20000 for v in item[4:]))
        or (section == "fence" and key == "viewer_fence_peak" and _viewer_fence_peak(item))
        or (key in KEYS and _safe_values(item, depth + 1, key))
        for key, item in value.items()
    )


def _allow(record):
    if (record.name != LOGGER or record.msg != CADENCE_MESSAGE or not isinstance(record.args, tuple)
            or len(record.args) != 1 or not isinstance(record.args[0], str) or len(record.args[0]) > MAX_SUMMARY):
        return False
    try:
        summary = json.loads(record.args[0])
    except (ValueError, RecursionError):
        return False
    return isinstance(summary, dict) and (summary.keys() == ROOT_KEYS or summary.keys() == ROOT_KEYS | {"viewer_canvas"}) and _safe_values(summary)


def _log_file(home: Path, configured: str) -> Path | None:
    """Use the running user's local profile, never the system root or an external redirect."""
    if not configured or not Path(configured).is_absolute():
        return None
    try:
        profile = home.resolve(strict=True)
        private = profile / "AppData" / "Local"
        if not private.is_dir() or Path(configured).resolve(strict=True) != private or private.resolve() != private:
            return None
        return _checked(private / "AgentNexus")
    except (OSError, RuntimeError, ValueError):
        return None


def _checked(root: Path) -> Path | None:
    """The log under ``root``, its folder made; None when a link leads it (or its backup) elsewhere."""
    try:
        target = root / ".anx" / "logs" / FILENAME
        backup = target.with_name(target.name + ".1")
        for file in (target, backup):
            if file.resolve() != file or (file.exists() and (not file.is_file() or file.stat().st_nlink != 1)):
                return None
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != target or backup.resolve() != backup:
            return None
        return target
    except (OSError, RuntimeError, ValueError):
        return None


class _BriefFileHandler(RotatingFileHandler):
    def emit(self, record):
        try:
            super().emit(record)
        finally:
            # Do not hold a file handle between summaries. Another login session of the
            # same user may also rotate the same fixed log; it must not be held open.
            if self.stream is not None:
                with contextlib.suppress(OSError):
                    self.stream.close()
                self.stream = None


@contextlib.contextmanager
def helper_cadence_log(*, enabled: bool, service_root: Path | None = None):
    """The session helper can have no stderr; logging failure must not prevent it from serving.

    ``service_root``: the helper runs as LocalSystem and logs there. It has the environment of the person at the
    screen, and a folder that person can change is no place for writes of LocalSystem."""
    target = None
    if enabled:
        with contextlib.suppress(OSError, RuntimeError):
            target = (_checked(service_root.resolve(strict=True)) if service_root is not None
                      else _log_file(Path.home(), os.environ.get("LOCALAPPDATA", "")))
    if target is None:
        yield
        return
    logger = logging.getLogger(LOGGER)
    try:
        handler = _BriefFileHandler(target, maxBytes=MAX_BYTES, backupCount=1, encoding="utf-8", delay=True)
        formatter = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        handler.addFilter(_allow)
        handler.setLevel(logging.INFO)
    except OSError:
        yield
        return
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
