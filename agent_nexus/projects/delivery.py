"""``ProjectRouter``: getting project messages into member sessions (docs/projects.md §6.2, §5, §7.3).

The service (``service.py``) decides *whether* a delivery may go (queued / held / skipped). The router moves the
queued ones into turns:

* **Jobs.** At most one notice job per member at a time (``pj_<20 hex>``); messages that arrive while it waits are
  merged into it (marked ``notified`` with the same job id), never a second notice.
* **Notice.** ``agent_project_notice {type: deliver}`` to the member's running device (30 s; the device answers at
  once and starts the turn in the background). ``no_session`` -> the member is missing; ``gone`` -> it left; other
  failures back off 30 s, 2 min, 10 min, then every 30 min.
* **Retell.** A job notified more than 120 s ago and not taken is told again (not a failure: the run may still be
  busy, or the device lost its queue -- a closed run, a restarted manager). The device keeps one copy per job id.
* **Take and lease.** ``project_take`` re-checks everything now (pause, member state, hop, per-device turns),
  marks what may go ``leased`` for 5 minutes and returns the turn's prompt (``brief.py``). ``project_ack started``
  makes them ``taken``; ``failed`` or a lease that ran out puts them back to ``queued`` and they are told again.
* **Per device** at most 3 project turns at once (waiting for approvals included); the rest stay queued and go out
  when a turn ends.
* **Offline devices** keep their deliveries queued; :meth:`ProjectRouter.device_online` replays the device's to-do
  list (join / open / leave / refresh that could not be sent) and tells it its jobs right away.
* **The turn's answer** (``project_ack ended {final_text}``) becomes a ``reply`` to the owner on the timeline unless
  the member already wrote to the owner in that turn or it is only an intro answer (§6.4).

Every time is the gateway store's clock, so tests can move it. Times and the job / backoff bookkeeping that is not
in ``project_deliveries`` live in memory; a gateway restart loses nothing that matters (a notified job is retold,
a lease runs out).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import sqlite3
from typing import TYPE_CHECKING, Any

from ..federation import RoutingError
from . import brief as briefing
from .sanitize import ascii_slug, one_line
from .service import DEVICE_TURNS, HOP_LIMIT, MAX_BODY_BYTES, MEMORY_SLUG, ProjectError
from .store import PENDING_STATES, utf8_len

if TYPE_CHECKING:
    from .service import ProjectService

log = logging.getLogger(__name__)

#: The device feature of members' devices (agents/hub.py ``PROJECT_FEATURE``).
DEVICE_FEATURE = "agent_project/1"
#: schemas/project-wire.v1.json ``x-anx-constants``.
LEASE_S = 300.0
NOTICE_TIMEOUT_S = 30.0
JOIN_TIMEOUT_S = 30.0
OPEN_TIMEOUT_S = 60.0
RETELL_AFTER_S = 120.0
NOTICE_RETRY_S = (30.0, 120.0, 600.0, 1800.0)
WAITING_MIN_INTERVAL_S = 5.0
#: The dispatcher wakes at least this often (retells, lease expiry).
SCAN_S = 5.0
#: Housekeeping (expired deliveries, stale turns, memory requests) at most this often.
SWEEP_S = 60.0
#: A turn whose ``ended`` never came (the device died mid-turn) stops counting after this long.
TURN_STALE_S = 12 * 3600.0
#: Short codes a device may report with ``project_ack failed``; they become the deliveries' reason (the page says
#: 「设备上的对话已满」 for too_many_runs).
#: ``project_take``'s ``message_ids`` hold at most this many (the member backlog is 50 too).
MAX_TURN_MESSAGES = 50
FAILED_REASONS = frozenset({"too_many_runs", "no_session", "open_failed", "send_failed", "busy", "restart_needed"})


def new_job_id() -> str:
    return "pj_" + secrets.token_hex(10)


def new_lease_id() -> str:
    return "pl_" + secrets.token_hex(10)


def address_name(name: str, member_id: str) -> str:
    """The run's mailbox address name for a member (``_SESSION_NAME`` is ASCII only; never shown in the UI)."""
    slug = ascii_slug(name, 40)
    return slug if slug and slug[0].isalnum() else "member-" + member_id.split("_")[-1][:6]


def _loads(raw: Any) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _drop_none(params: dict) -> dict:
    return {key: value for key, value in params.items() if value is not None}


class ProjectRouter:
    """Deliveries, notices, leases and device to-dos for :class:`~agent_nexus.projects.service.ProjectService`."""

    def __init__(self, gateway: Any, service: ProjectService | None = None):
        self.gateway = gateway
        self.hub = gateway.hub
        self.service: ProjectService | None = service
        self._kick: asyncio.Event | None = None
        self._due: set[str] = set()
        self._retell_now: set[str] = set()
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._backoff: dict[str, tuple[int, float]] = {}
        #: lease_id -> what to write on the member when the turn starts (brief bookkeeping, hop).
        self._leases: dict[str, dict] = {}
        #: member_id -> {"what", "at", "lease"}: the turn waits for an approval or an answer (§12.3).
        self._waiting: dict[str, dict] = {}
        self._waiting_sent: dict[str, float] = {}
        self._refresh_pending: dict[str, bool] = {}
        self._last_sweep = 0.0

    # -- plumbing --------------------------------------------------------------------------------------------------
    @property
    def db(self):
        return self.service.db

    def clock(self) -> float:
        return self.service.clock()

    def _spawn(self, coro) -> asyncio.Task | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return None
        task = loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("projects: background task failed: %r", task.exception())

    async def settle(self) -> None:
        """Wait until every background notice, refresh and replay finished (tests; shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def kick(self) -> None:
        if self._kick is not None:
            self._kick.set()

    def _peer(self, device_id: str):
        return self.hub.peers.get(device_id)

    def online(self, device_id: str) -> bool:
        return device_id in self.hub.peers

    def _project_peer(self, device_id: str) -> tuple[Any, dict | None]:
        """``(peer, None)`` when the device can host members now, else ``(None, {"code": …})``."""
        peer = self._peer(device_id)
        if peer is None:
            return None, {"code": "device_offline"}
        if DEVICE_FEATURE not in (getattr(peer, "features", None) or ()):
            return None, {"code": "agents_remote_off",
                          "error": "这台设备没有开启远程使用 Agent（agents.remote），或客户端版本太旧，不能当项目成员"}
        return peer, None

    async def _call(self, peer, method: str, params: dict, timeout: float) -> dict:
        """A reverse RPC that never raises: a dropped link or a timeout is ``device_offline`` (the caller keeps a
        to-do or retries), a malformed answer ``device_error``."""
        try:
            result = await asyncio.wait_for(peer.call(method, params), timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the link went away or the device did not answer in time
            log.info("projects: %s to %s failed (%s: %s)", method, getattr(peer, "agent_id", "?"),
                     type(exc).__name__, exc)
            return {"code": "device_offline", "error": f"{type(exc).__name__}"}
        if not isinstance(result, dict):
            return {"code": "device_error", "error": f"invalid {method} reply"}
        return result

    # -- the service's calls (Router protocol) --------------------------------------------------------------------
    async def join(self, member: dict, snapshot: dict) -> dict:
        """``agent_project_join`` (§5.1): the device marks the session and answers the access it computes."""
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            return refused
        params = _drop_none({"kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                             "project": snapshot})
        result = await self._call(peer, "agent_project_join", params, JOIN_TIMEOUT_S)
        if result.get("code") == "in_other_project":
            result.setdefault("project", {"id": result.get("project_id"), "name": result.get("project_name")})
        if not result.get("code"):
            self._due.add(member["id"])
            self.kick()
        return result

    async def open(self, member: dict, snapshot: dict, params: dict) -> dict:
        """``agent_run_open`` with the project (§5.2): a new session opened with a real first turn, the intro."""
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            return refused
        project = self.db.project(member["project_id"])
        if project is None:
            return {"code": "gone", "error": "项目已删除"}
        if params.get("preset"):
            from ..features import PROMPT_LIBRARY
            if PROMPT_LIBRARY not in getattr(peer, "features", ()):
                return {"code": "prompt_library_unsupported", "error": "该成员设备未升级到网关提示词库版本"}
        names = self.service._names(project["id"])
        recent = self._recent(project, member, exclude=())
        prompt = briefing.intro_prompt(project_name=project["name"], member_name=member["name"],
                                       info=self._brief_info(project, member, snapshot), names=names, recent=recent,
                                       now=self.clock(), device_name=self.service.device_name)
        directory = params.get("context") or {}
        context = {"mode": "gateway", "device": directory.get("device_id") or directory.get("device"),
                   "workdir": directory.get("path") or directory.get("workdir")} if directory else None
        call = _drop_none({
            "kind": member["kind"], "workdir": params.get("workdir") or None,
            "context": context, "model": params.get("model"), "preset": params.get("preset"),
            "name": address_name(member["name"], member["id"]),
            "prompt": prompt, "project": snapshot, "origin": "project",
            "origin_meta": {"intro": True, "project_id": project["id"], "member_id": member["id"]}})
        result = await self._call(peer, "agent_run_open", call, OPEN_TIMEOUT_S)
        if result.get("code") or result.get("error"):
            if "code" not in result:
                result["code"] = "device_error"
            return result
        newest = self.db.newest_message_id(project["id"])
        self.db.update_member(member["id"], brief_rev=project["rev"], brief_turns=0,
                              **({"last_seen_msg": newest} if newest else {}))
        return {key: result[key] for key in ("access", "reason", "rid", "session_id", "handle") if key in result}

    async def leave(self, member: dict) -> dict:
        """``agent_project_leave`` (§5.5); idempotent on the device."""
        self._forget_member(member["id"])
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            # a device that turned agents.remote off keeps its pointer until it is back: remember to tell it
            return {"code": "device_offline"}
        params = _drop_none({"kind": member["kind"], "session_id": member.get("session_id"),
                             "rid": member.get("rid"), "project_id": member["project_id"]})
        if "session_id" not in params and "rid" not in params:
            return {"left": False}
        result = await self._call(peer, "agent_project_leave", params, JOIN_TIMEOUT_S)
        if result.get("code") == "internal":
            return {"code": "device_offline", "error": result.get("error")}
        return result

    async def refresh(self, project_id: str) -> None:
        """A refresh notice with the new snapshot to every member's device (§5.4), in the background: the console's
        request does not wait for devices. Several changes in a row coalesce into one more round."""
        if project_id in self._refresh_pending:
            self._refresh_pending[project_id] = True
            return
        self._refresh_pending[project_id] = False
        if self._spawn(self._refresh_loop(project_id)) is None:
            self._refresh_pending.pop(project_id, None)

    async def _refresh_loop(self, project_id: str) -> None:
        try:
            while True:
                self._refresh_pending[project_id] = False
                await self._refresh_once(project_id)
                if not self._refresh_pending.get(project_id):
                    return
        finally:
            self._refresh_pending.pop(project_id, None)

    async def _refresh_once(self, project_id: str) -> None:
        if self.db.project(project_id) is None:
            return
        members = [member for member in self.db.members(project_id, states=("active",))
                   if member["session_id"] or member["rid"] or member["handle"]]
        await asyncio.gather(*(self._refresh_member(member) for member in members), return_exceptions=True)

    async def _refresh_member(self, member: dict) -> None:
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            if refused["code"] == "device_offline":
                self._todo_once(member["device_id"], "refresh", {"project_id": member["project_id"],
                                                                 "member_id": member["id"]})
            return
        try:
            snapshot = self.service.snapshot(member["project_id"], member["id"])
        except ProjectError:
            return
        params = _drop_none({"type": "refresh", "project_id": member["project_id"], "member_id": member["id"],
                             "kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                             "handle": member["handle"], "snapshot": snapshot})
        result = await self._call(peer, "agent_project_notice", params, NOTICE_TIMEOUT_S)
        code = result.get("code")
        if code == "device_offline":
            self._todo_once(member["device_id"], "refresh", {"project_id": member["project_id"],
                                                             "member_id": member["id"]})
        elif code in ("no_session", "gone"):
            self._device_lost(member, code)

    def _todo_once(self, device_id: str, op: str, args: dict) -> None:
        for todo in self.db.todos(device_id):
            if todo["op"] == op and todo["args"].get("member_id") == args.get("member_id") \
                    and todo["args"].get("project_id") == args.get("project_id"):
                return
        self.db.add_todo(device_id, op, args)

    def wake(self, member_ids: list[str]) -> None:
        """Deliveries were queued for these members: dispatch soon."""
        self._due.update(member_ids)
        self.kick()

    def member_status(self, member: dict) -> dict:
        """Extra status for the member card (§12.3): waiting for an approval / an answer, a notice out, the
        device's project turns full."""
        status: dict[str, Any] = {}
        waiting = self._waiting.get(member["id"])
        if waiting and member.get("turn_lease") == waiting.get("lease"):
            status["waiting"] = waiting["what"]
        rows = self.db.member_deliveries(member["id"], ("queued", "notified", "leased"))
        if any(row["state"] == "notified" for row in rows):
            status["notified"] = True
        if any(row["state"] == "queued" for row in rows) and not member.get("turn_lease") \
                and self._device_load(member["device_id"], exclude=member["id"]) >= DEVICE_TURNS:
            status["device_busy"] = True
        return status

    # -- the dispatcher ---------------------------------------------------------------------------------------------
    async def run(self) -> None:
        """The dispatcher loop (started in the cloud app's lifespan)."""
        self._kick = asyncio.Event()
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                log.warning("projects: dispatcher failed (%s: %s)", type(exc).__name__, exc)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._kick.wait(), SCAN_S)
            self._kick.clear()

    async def tick(self) -> list[asyncio.Task]:
        """One round: expire leases, sweep now and then, and start notices for members with queued deliveries and
        jobs due for a retell. Returns the started notice tasks (tests await :meth:`settle`)."""
        now = self.clock()
        self._expire_leases(now)
        if now - self._last_sweep >= SWEEP_S:
            self._last_sweep = now
            self.sweep(now)
        due = set(self._due)
        self._due.clear()
        due.update(self._queued_members())
        retell = self._retell_members(now) | {member_id for member_id in self._retell_now}
        self._retell_now.clear()
        started = []
        for member_id in sorted(due | retell):
            if member_id in self._inflight:
                continue
            task = self._spawn(self._dispatch(member_id, retell=member_id in retell))
            if task is not None:
                started.append(task)
        return started

    def _queued_members(self) -> set[str]:
        return {row[0] for row in self.db._read("SELECT DISTINCT member_id FROM project_deliveries WHERE state = 'queued'")}

    def _retell_members(self, now: float) -> set[str]:
        return {row[0] for row in self.db._read(
            "SELECT DISTINCT member_id FROM project_deliveries WHERE state = 'notified' AND notified_at < ?",
            (now - RETELL_AFTER_S,))}

    def _expire_leases(self, now: float) -> None:
        """A lease without ``started`` within 5 minutes: back to queued, told again (§6.2). Not while the member's
        device is offline: its ``started`` may be on the way (the device sends it again once it reaches the
        gateway), and :meth:`device_online` gives it another lease time."""
        rows = self.db._read("SELECT DISTINCT d.member_id, d.lease_id, p.device_id FROM project_deliveries d "
                             "JOIN project_members p ON p.id = d.member_id WHERE d.state = 'leased' "
                             "AND d.lease_until < ?", (now,))
        for member_id, lease_id, device_id in rows:
            if not self.online(device_id):
                continue
            moved = self._requeue_lease(lease_id)
            self._leases.pop(lease_id, None)
            if moved:
                log.info("projects: lease %s of %s ran out; %d deliveries queued again", lease_id, member_id, moved)
                self._due.add(member_id)

    def _requeue_lease(self, lease_id: str, *, reason: str | None = None, attempt: bool = False) -> int:
        """A lease that did not turn into a turn (failed, ran out): its deliveries go back to queued -- or to held
        while the project is paused (「恢复，不送达」 then skips them, as pause() does with the queued ones) and to
        skipped/archived when it was archived meanwhile. A take-time ``turn_lease`` of it is cleared."""
        with self.db.tx() as conn:
            rows = conn.execute("SELECT DISTINCT d.member_id, m.project_id, p.state FROM project_deliveries d JOIN "
                                "project_messages m ON m.id = d.message_id JOIN projects p ON p.id = m.project_id "
                                "WHERE d.lease_id = ? AND d.state = 'leased'", (lease_id,)).fetchall()
            state = rows[0][2] if rows else "active"
            to_state, why = {"paused": ("held", None), "archived": ("skipped", "archived")}.get(state, ("queued", reason))
            moved = conn.execute(
                "UPDATE project_deliveries SET state = ?, reason = ?, job_id = NULL, lease_id = NULL, "
                "lease_until = NULL, notified_at = NULL, attempts = attempts + ?, updated_at = ? "
                "WHERE lease_id = ? AND state = 'leased'",
                (to_state, why, 1 if attempt else 0, self.clock(), lease_id)).rowcount
            conn.execute("UPDATE project_members SET turn_lease = NULL, turn_hop = NULL WHERE turn_lease = ?",
                         (lease_id,))
        for _member_id, project_id, _state in rows:
            self.service.changed(project_id)
        return moved if to_state == "queued" else 0

    def sweep(self, now: float | None = None) -> None:
        """Housekeeping: expire deliveries older than 24 h, forget turns whose end never came, and ask the secretary
        to consolidate the memory where the timeline grew past the thresholds (§9.2)."""
        now = self.clock() if now is None else now
        expired = self.db.expire_deliveries(now)
        projects = set()
        for message_id, _member_id in expired:
            message = self.db.message(message_id)
            if message:
                projects.add(message["project_id"])
        for project_id in projects:
            self.service.changed(project_id)
        for row in self.db._read("SELECT id, turn_lease FROM project_members WHERE turn_lease IS NOT NULL"):
            last = self.db._one("SELECT MAX(updated_at) FROM project_deliveries WHERE lease_id = ?", (row[1],))
            if last is None or last[0] is None or last[0] < now - TURN_STALE_S:
                self.db.update_member(row[0], turn_lease=None, turn_hop=None)
                self._waiting.pop(row[0], None)
        for project in self.db.projects():
            if project["state"] == "active":
                try:
                    self.service.maybe_request_memory(project["id"])
                except ProjectError as exc:   # storage full: the request waits
                    log.info("projects: memory request for %s not sent (%s)", project["id"], exc.code)

    def _device_load(self, device_id: str, *, exclude: str | None = None) -> int:
        """Project turns on a device now (§7.3): members in a turn plus members holding a lease not started yet."""
        row = self.db._one(
            "SELECT COUNT(*) FROM project_members p WHERE p.device_id = ? AND p.state = 'active' AND p.id != ? AND "
            "(p.turn_lease IS NOT NULL OR EXISTS (SELECT 1 FROM project_deliveries d WHERE d.member_id = p.id "
            "AND d.state = 'leased'))", (device_id, exclude or ""))
        return row[0] if row else 0

    async def _dispatch(self, member_id: str, *, retell: bool = False) -> None:
        self._inflight.add(member_id)
        try:
            await self._notify(member_id, retell=retell)
        finally:
            self._inflight.discard(member_id)

    async def _notify(self, member_id: str, *, retell: bool) -> None:
        member = self.db.member(member_id)
        if member is None or member["state"] != "active":
            return
        project = self.db.project(member["project_id"])
        if project is None or project["state"] != "active":
            return
        rows = self.db.member_deliveries(member_id, ("queued", "notified"))
        if not rows:
            return
        if not (member["session_id"] or member["rid"] or member["handle"]):
            return   # a new session not opened yet: project_bind (or the open to-do) brings it
        now = self.clock()
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            reason = "device_offline" if refused["code"] == "device_offline" else "agents_remote_off"
            self._mark_queued_reason(member_id, reason)
            return
        if not member["turn_lease"] and self._device_load(member["device_id"], exclude=member_id) >= DEVICE_TURNS:
            return   # the device's project turns are full: a turn's end kicks the dispatcher
        attempts, next_at = self._backoff.get(member_id, (0, 0.0))
        if now < next_at and not retell:
            return
        queued = [row for row in rows if row["state"] == "queued"]
        notified = [row for row in rows if row["state"] == "notified"]
        if not queued and not retell:
            return   # the job is out and not due for a retell
        job_id = next((row["job_id"] for row in notified if row["job_id"]), None) or new_job_id()
        if notified and not retell:
            # the job is out and not taken yet: new messages join it (the take collects them), no second notice
            told = min(row["notified_at"] or now for row in notified)
            for row in queued:
                self.db.set_delivery(row["message_id"], member_id, state="notified", job_id=job_id, notified_at=told,
                                     reason=None)
            self.service.changed(project["id"])
            return
        for row in rows:
            self.db.set_delivery(row["message_id"], member_id, state="notified", job_id=job_id, notified_at=now,
                                 reason=None)
        self.service.changed(project["id"])
        params = _drop_none({"type": "deliver", "job_id": job_id, "project_id": project["id"], "member_id": member_id,
                             "kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                             "handle": member["handle"]})
        result = await self._call(peer, "agent_project_notice", params, NOTICE_TIMEOUT_S)
        if result.get("accepted"):
            self._backoff.pop(member_id, None)
            fields = {}
            if isinstance(result.get("rid"), str) and result["rid"] != member["rid"]:
                fields["rid"] = result["rid"]
            if fields:
                with contextlib.suppress(sqlite3.IntegrityError):
                    self.db.update_member(member_id, **fields)
            return
        code = result.get("code")
        if code in ("no_session", "gone"):
            self._device_lost(self.db.member(member_id) or member, code)
            return
        # refused or unreachable: back to queued, with a backoff (30 s, 2 min, 10 min, then every 30 min)
        with self.db.tx() as conn:
            conn.execute("UPDATE project_deliveries SET state = 'queued', job_id = NULL, notified_at = NULL, "
                         "attempts = attempts + 1, reason = ?, updated_at = ? WHERE member_id = ? AND job_id = ? "
                         "AND state = 'notified'",
                         ("device_offline" if code == "device_offline" else None, self.clock(), member_id, job_id))
        attempts += 1
        delay = NOTICE_RETRY_S[min(attempts, len(NOTICE_RETRY_S)) - 1]
        self._backoff[member_id] = (attempts, self.clock() + delay)
        log.info("projects: notice to %s refused (%s); retry in %d s", member_id, code or result.get("error"), delay)
        self.service.changed(project["id"])

    def _mark_queued_reason(self, member_id: str, reason: str) -> None:
        """Queued deliveries say why they wait (the receipt: 设备离线)."""
        with self.db.tx() as conn:
            changed = conn.execute("UPDATE project_deliveries SET reason = ?, updated_at = ? WHERE member_id = ? AND "
                                   "state = 'queued' AND (reason IS NULL OR reason != ?)",
                                   (reason, self.clock(), member_id, reason)).rowcount
        if changed:
            member = self.db.member(member_id)
            if member:
                self.service.changed(member["project_id"])

    def _device_lost(self, member: dict, code: str) -> None:
        """The device says the session is not there (``no_session``: deleted -> missing) or not in this project any
        more (``gone`` -> left), §5.5 / §6.2."""
        member = self.db.member(member["id"]) or member
        if member["state"] != "active":
            return
        self._forget_member(member["id"])
        if code == "no_session":
            self.service.bind(member["device_id"], {"project_id": member["project_id"], "member_id": member["id"],
                                                    "state": "gone"})
            return
        self.db.update_member(member["id"], state="left", handle=None, turn_lease=None, turn_hop=None)
        self.db.move_deliveries(member_id=member["id"], states=PENDING_STATES, to_state="skipped", reason="gone")
        self.service._forget_secretary(member)
        self.service.post_system(member["project_id"], f"@{member['name']} 的会话已不在这个项目里，已移出",
                                 meta={"event": "left", "member_id": member["id"], "reason": "gone"})
        self.db.bump_rev(member["project_id"])
        self._spawn(self.refresh(member["project_id"]))
        self.service.changed(member["project_id"])

    def _forget_member(self, member_id: str) -> None:
        self._backoff.pop(member_id, None)
        self._waiting.pop(member_id, None)
        self._due.discard(member_id)

    # -- devices coming back -----------------------------------------------------------------------------------------
    def device_online(self, device_id: str) -> None:
        """The device connected (cloud.py, next to ``wake.device_online``): replay its to-dos, then tell it its
        jobs right away (a restarted manager lost its queue)."""
        self._spawn(self._device_online(device_id))

    async def _device_online(self, device_id: str) -> None:
        if self.service is None:
            return
        with self.db.tx() as conn:   # its acks for leases taken before it went away get another lease time
            conn.execute("UPDATE project_deliveries SET lease_until = MAX(lease_until, ?) WHERE state = 'leased' AND "
                         "member_id IN (SELECT id FROM project_members WHERE device_id = ?)",
                         (self.clock() + LEASE_S, device_id))
        for todo in self.db.todos(device_id):
            try:
                await self._replay(device_id, todo)
            except Exception as exc:  # noqa: BLE001 - one bad to-do does not block the others
                log.warning("projects: replaying %s to %s failed (%s: %s)", todo["op"], device_id,
                            type(exc).__name__, exc)
        await asyncio.gather(*(self._check_turn(member) for member in self.db.members_on_device(device_id)
                               if member["turn_lease"]), return_exceptions=True)
        for member in self.db.members_on_device(device_id):
            rows = self.db.member_deliveries(member["id"], ("queued", "notified"))
            if any(row["state"] == "notified" for row in rows):
                self._retell_now.add(member["id"])
            elif rows:
                self._due.add(member["id"])
            self._backoff.pop(member["id"], None)
        self.kick()

    async def _check_turn(self, member: dict) -> None:
        """A member "in a turn" on a device that just came back: a refresh asks which project turn the session runs
        now (``turn``); a different one means the turn's ``ended`` got lost (a restarted device manager) -- the member
        is not in a turn any more and the device's project turns are free (§7.3)."""
        lease = member["turn_lease"]
        peer, refused = self._project_peer(member["device_id"])
        if refused:
            return
        try:
            snapshot = self.service.snapshot(member["project_id"], member["id"])
        except ProjectError:
            return
        params = _drop_none({"type": "refresh", "project_id": member["project_id"], "member_id": member["id"],
                             "kind": member["kind"], "session_id": member["session_id"], "rid": member["rid"],
                             "handle": member["handle"], "snapshot": snapshot})
        result = await self._call(peer, "agent_project_notice", params, NOTICE_TIMEOUT_S)
        if result.get("code") in ("no_session", "gone"):
            self._device_lost(member, result["code"])
            return
        if not result.get("accepted") or "turn" not in result or result["turn"] == lease:
            return   # an older device does not say; the 12 h sweep forgets the turn
        current = self.db.member(member["id"])
        if current is None or current["turn_lease"] != lease \
                or self.db._one("SELECT 1 FROM project_deliveries WHERE lease_id = ? AND state = 'leased'", (lease,)):
            return   # a new turn meanwhile, or one not started yet (its lease runs out on its own)
        log.info("projects: %s is not in turn %s on its device any more; forgetting it", member["id"], lease)
        self.db.update_member(member["id"], turn_lease=None, turn_hop=None)
        self._waiting.pop(member["id"], None)
        self.service.changed(member["project_id"])
        self.kick()

    async def _replay(self, device_id: str, todo: dict) -> None:
        op, args = todo["op"], todo["args"]
        if not self.online(device_id):
            return
        if op == "leave":
            member = {"id": args.get("member_id") or "", "device_id": device_id, "kind": args.get("kind"),
                      "session_id": args.get("session_id"), "rid": args.get("rid"),
                      "project_id": args.get("project_id")}
            self.db.drop_todo(todo["id"])
            result = await self.leave(member)
            if result.get("code") == "device_offline":
                self.db.add_todo(device_id, "leave", args)
            return
        member = self.db.member(args.get("member_id"))
        if member is None or member["state"] != "active" or member["device_id"] != device_id \
                or member["project_id"] != args.get("project_id"):
            self.db.drop_todo(todo["id"])
            return
        if op == "refresh":
            self.db.drop_todo(todo["id"])
            await self._refresh_member(member)
            return
        if op in ("join", "open"):
            self.db.drop_todo(todo["id"])
            if op == "open" and (member["session_id"] or member["rid"]):
                return   # opened meanwhile
            try:
                # the service writes the answer back and keeps a new to-do when the device is still unreachable
                await self.service._connect_member(member, fresh=False)
            except ProjectError as exc:
                log.info("projects: %s of %s on %s refused (%s)", op, member["id"], device_id, exc.code)
            return
        self.db.drop_todo(todo["id"])

    # -- hub_call from member devices -------------------------------------------------------------------------------------
    def _lease_rows(self, lease_id: str) -> list[dict]:
        rows = []
        for row in self.db._read(
                "SELECT d.*, m.project_id, m.sender, m.kind, m.hop, m.meta_json FROM project_deliveries d "
                "JOIN project_messages m ON m.id = d.message_id WHERE d.lease_id = ? ORDER BY d.message_id",
                (lease_id,)):
            item = dict(row)
            item["meta"] = _loads(item.pop("meta_json"))
            rows.append(item)
        return rows

    @staticmethod
    def _message_of(row: dict) -> dict:
        return {"id": row["message_id"], "project_id": row["project_id"], "sender": row["sender"], "kind": row["kind"],
                "hop": row["hop"], "body": row["body"], "meta": row["meta"], "to": row["to"],
                "reply_to": row["reply_to"], "created_at": row["message_at"]}

    def take(self, device_id: str, args: dict) -> dict:
        """``project_take`` (§6.2): re-check now, lease what may still go, and return the turn's prompt."""
        member = self.db.member(args.get("member_id"))
        project = self.db.project(args.get("project_id"))
        if member is None or project is None or member["project_id"] != project["id"]:
            return {"error": "这个会话已经不在项目里", "code": "gone"}
        if member["device_id"] != device_id:
            return {"error": "只有成员的运行设备能取它的消息", "code": "forbidden"}
        if member["state"] != "active":
            return {"error": "这个会话已经不在项目里", "code": "gone"}
        if (member.get("context") or {}).get("preset"):
            from ..features import PROMPT_LIBRARY
            if PROMPT_LIBRARY not in getattr(self.hub.peers.get(device_id), "features", ()):
                return {"error": "该成员设备未升级到网关提示词库版本", "code": "prompt_library_unsupported"}
        if project["state"] == "archived":
            return {"prompt": None}
        pending = self.db.member_deliveries(member["id"], ("queued", "notified", "leased"))
        if project["state"] == "paused":
            self._hold(member["id"], pending, project["id"])
            return {"error": "项目已暂停", "code": "paused"}
        if member["turn_lease"]:
            # the device takes a new turn: the previous one is over even if its ``ended`` got lost
            self.db.update_member(member["id"], turn_lease=None, turn_hop=None)
            self._waiting.pop(member["id"], None)
            member = self.db.member(member["id"])
        if self._device_load(device_id, exclude=member["id"]) >= DEVICE_TURNS:
            self._requeue(member["id"], pending)
            self.service.changed(project["id"])
            return {"prompt": None}
        go: list[dict] = []
        now = self.clock()
        for row in pending:
            message = self._message_of(row)
            state, reason = self.service.verdict(project, member, message, at_take=True, now=now)
            if state == "queued":
                go.append(message)
            else:
                self.db.set_delivery(row["message_id"], member["id"], state=state, reason=reason, job_id=None,
                                     lease_id=None, lease_until=None)
        if go and any(item["sender"].startswith("m:") for item in go) and self.service.storm_check(project["id"]):
            self._hold(member["id"], self.db.member_deliveries(member["id"], ("queued", "notified", "leased")),
                       project["id"])
            return {"error": "项目已暂停", "code": "paused"}
        if len(go) > MAX_TURN_MESSAGES:   # the oldest go now, the rest in the next turn
            later = {message["id"] for message in go[MAX_TURN_MESSAGES:]}
            self._requeue(member["id"], [row for row in pending if row["message_id"] in later])
            go = go[:MAX_TURN_MESSAGES]
        for old in [key for key, value in self._leases.items() if value.get("member_id") == member["id"]]:
            self._leases.pop(old, None)
        if not go:
            self.service.changed(project["id"])
            return {"prompt": None}
        lease_id = new_lease_id()
        for message in go:
            self.db.set_delivery(message["id"], member["id"], state="leased", lease_id=lease_id,
                                 lease_until=now + LEASE_S)
        hop = min(HOP_LIMIT, max(self.service.effective_hop(message, member["id"]) if message["kind"] == "message"
                                 else 0 for message in go))
        # the member is in this turn from the take on (§7.2): its project_send before the started ack lands counts
        # the hop and carries the lease; a failed ack or a lease that runs out clears it again
        self.db.update_member(member["id"], turn_lease=lease_id, turn_hop=hop)
        fresh = args.get("fresh") is True
        with_brief = briefing.needs_brief(project_rev=project["rev"], brief_rev=member["brief_rev"],
                                          brief_turns=member["brief_turns"], fresh=fresh)
        snapshot = self.service.snapshot(project["id"], member["id"])
        names = self.service._names(project["id"])
        handle = member["handle"] if args.get("rid") and member["handle"] else None
        prompt = briefing.turn_prompt(
            project_name=project["name"], member_name=member["name"], messages=go, names=names, now=now,
            handle=handle, info=self._brief_info(project, member, snapshot) if with_brief else None,
            recent=self._recent(project, member, exclude={message["id"] for message in go}),
            skipped=member["skipped_since"], device_name=self.service.device_name)
        self._leases[lease_id] = {
            "member_id": member["id"], "hop": hop, "skipped": member["skipped_since"],
            "brief_rev": project["rev"] if with_brief else member["brief_rev"],
            "brief_turns": 0 if with_brief else member["brief_turns"] + 1,
            "last_seen_msg": max(message["id"] for message in go)}
        result: dict[str, Any] = {"prompt": prompt, "lease_id": lease_id, "hop": hop,
                                  "message_ids": [message["id"] for message in go]}
        settings = self.service._settings(project)
        if settings["full_access"]:
            result.update(permission="full", auto_approve=True)
        else:
            result.update(permission=settings["fallback_permission"], auto_approve=False)
        snapshot_rev = args.get("snapshot_rev")
        if not isinstance(snapshot_rev, int) or isinstance(snapshot_rev, bool) or snapshot_rev < project["rev"]:
            result["snapshot"] = snapshot
        self.service.changed(project["id"])
        return result

    def _hold(self, member_id: str, rows: list[dict], project_id: str) -> None:
        for row in rows:
            self.db.set_delivery(row["message_id"], member_id, state="held", reason=None, job_id=None, lease_id=None,
                                 lease_until=None, notified_at=None)
        self.service.changed(project_id)

    def _requeue(self, member_id: str, rows: list[dict]) -> None:
        for row in rows:
            self.db.set_delivery(row["message_id"], member_id, state="queued", job_id=None, lease_id=None,
                                 lease_until=None, notified_at=None)

    def ack(self, device_id: str, args: dict) -> dict:
        """``project_ack`` (§6.2): started / failed / waiting / ended."""
        lease_id = args.get("lease_id")
        state = args.get("state")
        rows = self._lease_rows(lease_id) if isinstance(lease_id, str) else []
        member = self.db.member(rows[0]["member_id"]) if rows else None
        if member is None and isinstance(lease_id, str):
            found = self.db._one("SELECT id FROM project_members WHERE turn_lease = ?", (lease_id,))
            member = self.db.member(found[0]) if found else None
        if member is None:
            return {"error": "租约已过期或不存在", "code": "unknown_lease"}
        if member["device_id"] != device_id:
            return {"error": "只有成员的运行设备能报告它的轮次", "code": "forbidden"}
        leased = [row for row in rows if row["state"] == "leased"]
        if state == "started":
            if not leased and member["turn_lease"] != lease_id:
                return {"error": "租约已过期", "code": "unknown_lease"}
            self._started(member, lease_id, leased)
            access = args.get("access")
            if access in ("full", "ask", "edits"):
                # what the device computed for this turn (its gate now, §8.4): the member card follows it
                reason = args.get("reason") if isinstance(args.get("reason"), str) else None
                current = self.db.member(member["id"]) or member
                if (current["access"], current["access_reason"]) != (access, reason):
                    with contextlib.suppress(sqlite3.IntegrityError):
                        self.db.update_member(member["id"], access=access, access_reason=reason)
                    self.service.changed(member["project_id"])
            return {"ok": True}
        if state == "failed":
            pending = self._leases.pop(lease_id, None)
            # the receipt says why it waits: a known code as is; a CLI the device cannot start (unknown_kind, a
            # RunError code of the open) is open_failed, anything else send_failed
            error = args.get("error")
            reason = error if error in FAILED_REASONS else "open_failed" if error == "unknown_kind" else "send_failed"
            moved = self._requeue_lease(lease_id, reason=reason, attempt=True)
            if member["turn_lease"] == lease_id:
                self.db.update_member(member["id"], turn_lease=None, turn_hop=None)
            if reason == "restart_needed":
                # a live run that cannot switch to the lower permission the turn needs (§8.4): the card says so
                with contextlib.suppress(sqlite3.IntegrityError):
                    self.db.update_member(member["id"], access="pending", access_reason="restart_needed")
                self.service.changed(member["project_id"])
            if moved or pending:
                attempts, _ = self._backoff.get(member["id"], (0, 0.0))
                attempts += 1
                delay = NOTICE_RETRY_S[min(attempts, len(NOTICE_RETRY_S)) - 1]
                self._backoff[member["id"]] = (attempts, self.clock() + delay)
                self._due.add(member["id"])
                self.kick()
            log.info("projects: turn of %s failed on the device (%s)", member["id"], one_line(args.get("error"), 80))
            return {"ok": True}
        if state == "waiting":
            now = self.clock()
            if now - self._waiting_sent.get(lease_id, 0.0) >= WAITING_MIN_INTERVAL_S:
                self._waiting_sent[lease_id] = now
                what = args.get("what") if args.get("what") in ("approval", "question") else "approval"
                self._waiting[member["id"]] = {"what": what, "at": now, "lease": lease_id}
                self.service.changed(member["project_id"])
            return {"ok": True}
        if state == "ended":
            if leased:
                self._started(member, lease_id, leased)   # ended without started: the turn did run
                member = self.db.member(member["id"]) or member
            posted = self._ended(member, lease_id, rows, args.get("final_text"))
            return {"ok": True, "posted": posted}
        raise RoutingError(f"project_ack: unknown state {state!r}")

    def _started(self, member: dict, lease_id: str, leased: list[dict]) -> None:
        now = self.clock()
        for row in leased:
            self.db.set_delivery(row["message_id"], member["id"], state="taken", lease_until=None, reason=None)
        pending = self._leases.pop(lease_id, None)
        if pending is None:   # the gateway restarted between take and started
            hop = max((self.service.effective_hop({"hop": row["hop"], "meta": row["meta"]}, member["id"])
                       if row["kind"] == "message" else 0 for row in leased), default=0)
            pending = {"hop": min(hop, HOP_LIMIT), "skipped": 0, "brief_rev": member["brief_rev"],
                       "brief_turns": member["brief_turns"] + 1,
                       "last_seen_msg": max((row["message_id"] for row in leased), default=None)}
        fields: dict[str, Any] = {"turn_lease": lease_id, "turn_hop": pending["hop"],
                                  "brief_rev": pending["brief_rev"], "brief_turns": pending["brief_turns"],
                                  "skipped_since": max(0, member["skipped_since"] - pending["skipped"])}
        last = pending.get("last_seen_msg")
        if last and (member["last_seen_msg"] or "") < last:
            fields["last_seen_msg"] = last
        if member["access_reason"] in ("too_many_runs", "device_offline"):
            fields["access_reason"] = None
        self.db.update_member(member["id"], **fields)
        self._backoff.pop(member["id"], None)
        self._waiting.pop(member["id"], None)
        project_id = member["project_id"]
        if any(row["sender"].startswith("m:") for row in leased):
            self.service.storm_check(project_id)
        self.service.changed(project_id)
        log.debug("projects: turn %s of %s started at %.0f", lease_id, member["id"], now)

    def _ended(self, member: dict, lease_id: str, rows: list[dict], final_text: Any) -> bool:
        if member["turn_lease"] == lease_id:
            self.db.update_member(member["id"], turn_lease=None, turn_hop=None)
        self._waiting.pop(member["id"], None)
        self._waiting_sent.pop(lease_id, None)
        self._due.add(member["id"])
        self.kick()   # a device slot is free, and messages may have queued up during the turn
        posted = self._post_answer(member, lease_id, rows, final_text)
        self.service.changed(member["project_id"])
        with contextlib.suppress(ProjectError):
            self.service.maybe_request_memory(member["project_id"])
        return posted

    def _post_answer(self, member: dict, lease_id: str, rows: list[dict], final_text: Any) -> bool:
        """§6.4: the turn's last text becomes a reply to the owner -- not when empty, an intro answer, or when the
        member already wrote to the owner with project_send during this turn. Delivered to no agent."""
        if not isinstance(final_text, str) or briefing.is_intro_answer(final_text) or member["state"] != "active":
            return False
        project = self.db.project(member["project_id"])
        if project is None or project["state"] == "archived":
            return False
        first = min((row["message_id"] for row in rows), default="")
        for row in self.db._read("SELECT to_json, meta_json FROM project_messages WHERE project_id = ? AND sender = ? "
                                 "AND kind = 'message' AND id > ?", (project["id"], "m:" + member["id"], first)):
            try:
                to = json.loads(row[0] or "[]")
            except ValueError:
                to = []
            if "owner" in to and _loads(row[1]).get("lease") == lease_id:
                return False
        text = final_text.strip()
        if utf8_len(text) > MAX_BODY_BYTES:
            text = text.encode("utf-8")[:MAX_BODY_BYTES - 16].decode("utf-8", "ignore").rstrip() + "\n…（已截断）"
        reply_to = max((row["message_id"] for row in rows), default=None)
        if reply_to and self.db.message(reply_to) is None:
            reply_to = None
        try:
            self.service.write_message(project, sender="m:" + member["id"], to=["owner"], body=text, kind="reply",
                                       reply_to=reply_to, hop=0, meta={"lease": lease_id})
        except ProjectError as exc:
            log.info("projects: the answer of %s was not posted (%s)", member["id"], exc.code)
            return False
        return True

    def bind(self, device_id: str, args: dict) -> dict:
        """``project_bind`` (§5.2, §5.5): the service updates the member; a session that is live again gets its
        waiting deliveries."""
        result = self.service.bind(device_id, args)
        if result.get("ok") and args.get("state") in ("live", "forked"):
            self._due.add(args.get("member_id"))
            self.kick()
        return result

    # -- brief material ---------------------------------------------------------------------------------------------
    def _brief_info(self, project: dict, member: dict, snapshot: dict) -> briefing.Brief:
        memory = self.db.doc(project["id"], MEMORY_SLUG)
        memory_text = ""
        if memory is not None:
            row = self.db.doc_rev(memory["id"])
            memory_text = row["content"] if row else ""
        return briefing.Brief(
            description=project["description"], prompt=project["prompt"], member_prompt=member["prompt"],
            members=[(item["name"], item["kind"], item["device"]) for item in snapshot.get("members") or []],
            dirs=[(item["device"], item["path"], item.get("description") or "") for item in snapshot.get("dirs") or []],
            docs=[(doc["slug"], doc["title"], doc["rev"]) for doc in self.db.docs(project["id"])],
            memory=memory_text)

    def _recent(self, project: dict, member: dict, *, exclude) -> list[dict]:
        """Messages to the member or to all since it last took messages (and not older than the memory's coverage),
        not this turn's, not its own: the brief's 最近与你有关的消息 (§6.3), oldest first."""
        memory = self.db.doc(project["id"], MEMORY_SLUG)
        lower = max(member["last_seen_msg"] or "", (memory or {}).get("memory_upto") or "") or None
        messages = self.db.messages(project["id"], limit=200, kinds=("message",))
        mine = "m:" + member["id"]
        out = [message for message in messages
               if (lower is None or message["id"] > lower) and message["id"] not in exclude and message["sender"] != mine
               and (mine in message["to"] or "all" in message["to"])]
        return out[-briefing.RECENT_COUNT:]
