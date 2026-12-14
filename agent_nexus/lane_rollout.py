"""The gateway's side of the lane's rollout (``lane-metrics/1``): what devices measure, what stage they run.

Viewer cores report their desktop sessions in ``links_report`` (lane_metrics.py): ``lanes`` (one entry per
host, now) and ``lane_totals`` (counters since the process started, with a ``boot`` id). The gateway keeps
the latest ``lanes`` per device for the console's 拓扑 (:func:`clean_lanes`) and adds the totals' differences
into daily buckets (:class:`LaneRollout`, persisted in the store, BUCKET_DAYS kept).

Stages (the owner's ``lane_rollout`` setting; device_admin ``lane_rollout`` / ``set_lane_rollout``): ``off``,
``lan``, ``on`` -- the default for every device, with per-device overrides (step 1 of the rollout: ``lan`` for
the test devices only). A device whose ``remote.udp_lane`` is ``auto`` runs the stage the ``links_report``
reply names (``lane_rollout.mode``); one set to off / lan / on keeps its own; an older device never asks.

:meth:`LaneRollout.evaluate` says whether the next step is due, from the last WEEK_DAYS of buckets: the lane ran
on at least MIN_DAYS distinct days for MIN_LANE_MIN minutes in all; its stall rate is not above the inline
video's (the same rule, lane_metrics.StallMeter; compared once there are MIN_INLINE_MIN inline minutes, else
against STALL_CEILING a minute); its freezes are at most FREEZE_CEILING a minute; and its fallbacks at most
FALLBACK_CEILING per lane session. It only advises: the owner moves the stage.
"""
from __future__ import annotations

import time
from typing import Any

STAGES = ("off", "lan", "on")
#: the device feature of a core that runs the lane: only its links_report reply names the stage
LANE = "lane/1"
SETTING = "lane_rollout"
METRICS = "lane_metrics"
BUCKET_DAYS = 14
WEEK_DAYS = 7
MIN_DAYS = 5
MIN_LANE_MIN = 60.0
MIN_INLINE_MIN = 30.0
STALL_CEILING = 0.2
FREEZE_CEILING = 0.1
FALLBACK_CEILING = 0.25
#: the store is written at most this often (reports come every 30 s from every device)
PERSIST_S = 60.0
_COUNTERS = ("sessions", "lane_sessions", "lane_used", "freezes", "frozen_ms", "lane_s", "inline_s",
             "lane_stalls", "inline_stalls")
_LANE_STATES = ("off", "inline", "lane", "fallback")
MAX_LANES = 64


def _number(value: Any, top: float = 1e12) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < top:
        return float(value)
    return None


def _reasons(value: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(value, dict):
        for key, count in list(value.items())[:32]:
            n = _number(count, 1e9)
            if isinstance(key, str) and key and n is not None:
                out[key[:40]] = int(n)
    return out


def clean_lanes(value: Any, reporter: str) -> list[dict]:
    """``links_report``'s ``lanes``: what one viewer core says about its desktop sessions, bounded."""
    out = []
    for item in value[:MAX_LANES] if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        peer = item.get("peer")
        if not isinstance(peer, str) or not peer or peer == reporter or item.get("state") not in _LANE_STATES:
            continue
        lane: dict = {"peer": peer[:200], "state": item["state"], "ended": bool(item.get("ended"))}
        if item.get("mode") in STAGES:
            lane["mode"] = item["mode"]
        if isinstance(item.get("candidate"), str):
            lane["candidate"] = item["candidate"][:16]
        for key, top in (("rtt_ms", 600000), ("loss", 1.0001), ("freezes", 1e9), ("frozen_ms", 1e12),
                         ("age_p95_ms", 600000), ("duration_s", 1e9)):
            n = _number(item.get(key), top)
            if n is not None:
                lane[key] = n
        if item.get("age_src") in ("core", "browser"):
            lane["age_src"] = item["age_src"]
        for key in ("stalls", "video_s"):
            if isinstance(item.get(key), dict):
                lane[key] = {src: _number(item[key].get(src), 1e9) or 0.0 for src in ("lane", "inline")}
        lane["fallbacks"] = _reasons(item.get("fallbacks"))
        if item.get("relay") is True:
            lane["relay"] = True
        if item.get("breaker") is True:
            lane["breaker"] = True
        out.append(lane)
    return out


def clean_totals(value: Any) -> dict | None:
    """``links_report``'s ``lane_totals``: counters since that process started, and its boot id."""
    if not isinstance(value, dict) or not isinstance(value.get("boot"), str) or not 0 < len(value["boot"]) <= 64:
        return None
    totals: dict = {"boot": value["boot"]}
    for key in _COUNTERS:
        totals[key] = _number(value.get(key)) or 0.0
    totals["fallbacks"] = _reasons(value.get("fallbacks"))
    return totals


def _diff(now: dict, before: dict | None) -> dict:
    """What happened between two totals of one process (all of ``now`` for a new process)."""
    if before is None or before.get("boot") != now.get("boot"):
        before = {}
    out: dict = {}
    for key in _COUNTERS:
        out[key] = max(0.0, now.get(key, 0.0) - (before.get(key) or 0.0))
    reasons = {}
    for reason, count in (now.get("fallbacks") or {}).items():
        delta = count - ((before.get("fallbacks") or {}).get(reason) or 0)
        if delta > 0:
            reasons[reason] = delta
    out["fallbacks"] = reasons
    return out


class LaneRollout:
    """The owner's stages and the reported metrics, in ``store`` (settings ``lane_rollout``, ``lane_metrics``)."""

    def __init__(self, store: Any, clock=time.time):
        self.store = store
        self.clock = clock
        self.metrics: dict | None = None  # {"days": {day: counters}, "seen": {agent_id: totals}}
        self.dirty_at: float | None = None
        self.saved_at = -1e18

    # -- the stages
    def settings(self) -> dict:
        stored = None
        if self.store is not None:
            try:
                stored = self.store.setting(SETTING)[0]
            except Exception:  # noqa: BLE001 -- a broken row means the default
                stored = None
        stored = stored if isinstance(stored, dict) else {}
        devices = stored.get("devices") if isinstance(stored.get("devices"), dict) else {}
        return {"stage": stored.get("stage") if stored.get("stage") in STAGES else "off",
                "devices": {str(k)[:200]: v for k, v in devices.items() if v in STAGES}}

    def stage(self, agent_id: str, settings: dict | None = None) -> str:
        settings = settings if settings is not None else self.settings()
        return settings["devices"].get(agent_id) or settings["stage"]

    def set(self, changes: Any) -> dict:
        """``{"stage": off|lan|on}`` and/or ``{"device": id, "device_stage": off|lan|on|null}``."""
        if not isinstance(changes, dict):
            raise ValueError("lane_rollout must be an object with stage, or device and device_stage")  # noqa: TRY004
        settings = self.settings()
        if "stage" in changes:
            if changes["stage"] not in STAGES:
                raise ValueError("lane_rollout.stage must be off, lan or on")
            settings["stage"] = changes["stage"]
        if "device" in changes:
            device = changes.get("device")
            if not isinstance(device, str) or not device:
                raise ValueError("lane_rollout.device must be a device id")
            value = changes.get("device_stage")
            if value is None:
                settings["devices"].pop(device, None)
            elif value in STAGES:
                settings["devices"][device[:200]] = value
            else:
                raise ValueError("lane_rollout.device_stage must be off, lan, on or null")
        self.store.set_setting(SETTING, settings)
        return settings

    # -- the metrics
    def _load(self) -> dict:
        if self.metrics is None:
            stored = None
            if self.store is not None:
                try:
                    stored = self.store.setting(METRICS)[0]
                except Exception:  # noqa: BLE001
                    stored = None
            stored = stored if isinstance(stored, dict) else {}
            self.metrics = {"days": stored.get("days") if isinstance(stored.get("days"), dict) else {},
                            "seen": stored.get("seen") if isinstance(stored.get("seen"), dict) else {}}
        return self.metrics

    def _day(self, at: float | None = None) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock() if at is None else at))

    def report(self, agent_id: str, totals: dict | None) -> None:
        """A device's ``lane_totals`` (cleaned): its difference since the last one into today's bucket."""
        if totals is None:
            return
        metrics = self._load()
        delta = _diff(totals, metrics["seen"].get(agent_id))
        metrics["seen"][agent_id] = totals
        if any(delta[k] for k in _COUNTERS) or delta["fallbacks"]:
            bucket = metrics["days"].setdefault(self._day(), {k: 0.0 for k in _COUNTERS} | {"fallbacks": {}})
            for key in _COUNTERS:
                bucket[key] = round(bucket.get(key, 0.0) + delta[key], 1)
            for reason, count in delta["fallbacks"].items():
                bucket["fallbacks"][reason] = bucket["fallbacks"].get(reason, 0) + count
            for day in sorted(metrics["days"])[:-BUCKET_DAYS]:
                metrics["days"].pop(day, None)
        self.dirty_at = self.dirty_at or self.clock()
        self.persist()

    def forget(self, agent_id: str) -> None:
        metrics = self._load()
        if metrics["seen"].pop(agent_id, None) is not None:
            self.dirty_at = self.dirty_at or self.clock()
            self.persist(force=True)

    def persist(self, force: bool = False) -> None:
        if self.store is None or self.metrics is None or self.dirty_at is None:
            return
        now = self.clock()
        if not force and now - self.saved_at < PERSIST_S:
            return
        try:
            self.store.set_setting(METRICS, self.metrics)
        except Exception:  # noqa: BLE001 -- the next report tries again
            return
        self.saved_at, self.dirty_at = now, None

    def evaluate(self) -> dict:
        """The last WEEK_DAYS summed, and whether the next stage is due (``ready``, ``why`` when not)."""
        metrics = self._load()
        today = self.clock()
        days = {self._day(today - 86400 * i) for i in range(WEEK_DAYS)}
        week = {k: 0.0 for k in _COUNTERS}
        reasons: dict[str, int] = {}
        lane_days = 0
        for day, bucket in metrics["days"].items():
            if day not in days or not isinstance(bucket, dict):
                continue
            for key in _COUNTERS:
                week[key] += _number(bucket.get(key)) or 0.0
            for reason, count in _reasons(bucket.get("fallbacks")).items():
                reasons[reason] = reasons.get(reason, 0) + count
            if (_number(bucket.get("lane_s")) or 0) > 0:
                lane_days += 1
        lane_min, inline_min = week["lane_s"] / 60, week["inline_s"] / 60
        fallbacks = sum(reasons.values())
        rates = {
            "lane_min": round(lane_min, 1), "inline_min": round(inline_min, 1), "lane_days": lane_days,
            "lane_stalls_per_min": round(week["lane_stalls"] / lane_min, 3) if lane_min else None,
            "inline_stalls_per_min": round(week["inline_stalls"] / inline_min, 3) if inline_min else None,
            "freezes_per_min": round(week["freezes"] / lane_min, 3) if lane_min else None,
            "fallbacks_per_session": round(fallbacks / week["lane_sessions"], 3) if week["lane_sessions"] else None,
            "sessions": int(week["sessions"]), "lane_sessions": int(week["lane_sessions"]),
            "lane_used": int(week["lane_used"]), "fallbacks": reasons,
        }
        why = []
        if lane_days < MIN_DAYS:
            why.append(f"lane ran on {lane_days} of the last {WEEK_DAYS} days (needs {MIN_DAYS})")
        if lane_min < MIN_LANE_MIN:
            why.append(f"{lane_min:.0f} lane minutes (needs {MIN_LANE_MIN:.0f})")
        if rates["lane_stalls_per_min"] is not None:
            if inline_min >= MIN_INLINE_MIN:
                if rates["lane_stalls_per_min"] > (rates["inline_stalls_per_min"] or 0.0):
                    why.append("the lane stalls more often than the inline video")
            elif rates["lane_stalls_per_min"] > STALL_CEILING:
                why.append(f"the lane stalls {rates['lane_stalls_per_min']} times a minute (at most {STALL_CEILING})")
        if rates["freezes_per_min"] is not None and rates["freezes_per_min"] > FREEZE_CEILING:
            why.append(f"{rates['freezes_per_min']} lane freezes a minute (at most {FREEZE_CEILING})")
        if rates["fallbacks_per_session"] is not None and rates["fallbacks_per_session"] > FALLBACK_CEILING:
            why.append(f"{rates['fallbacks_per_session']} fallbacks per lane session (at most {FALLBACK_CEILING})")
        settings = self.settings()
        stage = settings["stage"]
        following = STAGES[min(len(STAGES) - 1, STAGES.index(stage) + 1)]
        return {"stage": stage, "devices": settings["devices"], "next": following if following != stage else None,
                "ready": not why and following != stage, "why": why, "week": rates}
