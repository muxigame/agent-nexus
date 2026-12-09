"""Projects' tables in ``gateway.sqlite3`` (docs/projects.md §2): plain SQL, no devices, no delivery logic.

The tables use unnumbered ``CREATE TABLE IF NOT EXISTS`` (like ``settings`` and ``thread_marks`` in store.py):
a gateway rolled back to a version without projects simply ignores them, and ``schema_version`` never changes.
Foreign keys are never relied on (``GatewayStore._connect`` does not enable them): deleting a project, a
directory, a member or a document removes its child rows explicitly in one transaction, FTS rows included.

Full-text search uses an FTS5 table with the trigram tokenizer (it cuts Chinese); where FTS5 or trigram is
unavailable :attr:`ProjectStore.fts` is False and :meth:`ProjectStore.search` falls back to ``LIKE`` over the
latest 5000 messages and every document section.
"""
from __future__ import annotations

import contextlib
import json
import logging
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from ..mailbox import seed_ulid, ulid
from . import sanitize

if TYPE_CHECKING:
    from ..store import GatewayStore

log = logging.getLogger(__name__)

#: §2.4 limits (the ones the store enforces itself; the service checks the rest).
MAX_PROJECTS = 200
MAX_TOTAL_BYTES = 4 * 1024 ** 3
MAX_PROJECT_BYTES = 256 * 1024 ** 2
MAX_MEMBERS = 24
MAX_DIRS = 64
MAX_MESSAGES = 50_000
MAX_DOCS = 200
MAX_DOC_REVS = 200
MAX_DOC_REV_BYTES = 32 * 1024 ** 2
MAX_PENDING = 50
DELIVERY_TTL_S = 24 * 3600
DELIVERY_KEEP_S = 30 * 86400
LIKE_SCAN_MESSAGES = 5000
PENDING_STATES = ("queued", "held", "notified", "leased")

TABLES = """
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '',
  settings_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'active', paused_reason TEXT,
  rev INTEGER NOT NULL DEFAULT 1, bytes INTEGER NOT NULL DEFAULT 0, owner_seen TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_dirs(
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, device_id TEXT NOT NULL, path TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0, added_at REAL NOT NULL,
  UNIQUE(project_id, device_id, path));
CREATE TABLE IF NOT EXISTS project_members(
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL, prompt TEXT NOT NULL DEFAULT '',
  device_id TEXT NOT NULL, kind TEXT NOT NULL, session_id TEXT, rid TEXT, handle TEXT,
  workdir TEXT, context_json TEXT, dir_id TEXT,
  access TEXT NOT NULL DEFAULT 'pending', access_reason TEXT,
  brief_rev INTEGER NOT NULL DEFAULT 0, brief_turns INTEGER NOT NULL DEFAULT 0,
  turn_lease TEXT, turn_hop INTEGER, last_seen_msg TEXT, skipped_since INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'active', added_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS project_members_session
  ON project_members(device_id, kind, session_id) WHERE session_id IS NOT NULL AND state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS project_members_handle
  ON project_members(handle) WHERE handle IS NOT NULL AND state = 'active';
CREATE INDEX IF NOT EXISTS project_members_by_project ON project_members(project_id, state);
CREATE TABLE IF NOT EXISTS project_messages(
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, sender TEXT NOT NULL, to_json TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'message', body TEXT NOT NULL, reply_to TEXT, hop INTEGER NOT NULL DEFAULT 0,
  meta_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS project_messages_by_project ON project_messages(project_id, id);
CREATE INDEX IF NOT EXISTS project_messages_by_sender ON project_messages(project_id, sender, created_at);
CREATE TABLE IF NOT EXISTS project_deliveries(
  message_id TEXT NOT NULL, member_id TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, job_id TEXT,
  lease_id TEXT, lease_until REAL, notified_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY(message_id, member_id));
CREATE INDEX IF NOT EXISTS project_deliveries_pending ON project_deliveries(member_id, state);
CREATE TABLE IF NOT EXISTS project_device_todo(
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL, op TEXT NOT NULL, args_json TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_docs(
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, slug TEXT NOT NULL, title TEXT NOT NULL, format TEXT NOT NULL,
  rev INTEGER NOT NULL, size INTEGER NOT NULL, rev_bytes INTEGER NOT NULL DEFAULT 0, updated_by TEXT NOT NULL,
  memory_upto TEXT, updated_at REAL NOT NULL, created_at REAL NOT NULL, deleted_at REAL,
  UNIQUE(project_id, slug));
CREATE TABLE IF NOT EXISTS project_doc_revs(
  doc_id TEXT NOT NULL, rev INTEGER NOT NULL, content TEXT NOT NULL, sections_json TEXT NOT NULL,
  author TEXT NOT NULL, note TEXT, created_at REAL NOT NULL,
  PRIMARY KEY(doc_id, rev))
"""
#: Columns added after the first release of these tables (``PRAGMA table_info`` + ``ALTER TABLE ADD COLUMN``).
LATE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "projects": [("owner_seen", "TEXT")],
}
FTS_TABLE = ("CREATE VIRTUAL TABLE IF NOT EXISTS project_fts USING fts5("
             "project_id UNINDEXED, ref UNINDEXED, title, text, tokenize = \"trigram\")")

PROJECT_FIELDS = ("name", "description", "prompt", "settings_json", "state", "paused_reason", "rev", "bytes",
                  "owner_seen", "updated_at")
MEMBER_FIELDS = ("name", "prompt", "device_id", "kind", "session_id", "rid", "handle", "workdir", "context_json",
                 "dir_id", "access", "access_reason", "brief_rev", "brief_turns", "turn_lease", "turn_hop",
                 "last_seen_msg", "skipped_since", "state", "updated_at")
DIR_FIELDS = ("path", "description", "position")
DELIVERY_FIELDS = ("state", "reason", "job_id", "lease_id", "lease_until", "notified_at", "attempts", "updated_at")


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class ProjectStore:
    """The projects' rows on a :class:`~agent_nexus.store.GatewayStore` (same connection and lock)."""

    def __init__(self, store: GatewayStore):
        self.store = store
        self._fts = False
        self._ready = False
        self._ready_lock = threading.Lock()

    @property
    def clock(self):
        return self.store.clock

    @property
    def fts(self) -> bool:
        """Whether FTS5 with the trigram tokenizer is there (False: search falls back to LIKE)."""
        self.ensure()
        return self._fts

    @property
    def persistent(self) -> bool:
        return bool(self.store.persistent)

    # -- schema --------------------------------------------------------------------------------------------------
    def ensure(self) -> ProjectStore:
        """Create the tables once (idempotent; safe on databases from before projects existed). Called lazily by the
        first query, so constructing a store never opens the database (``anx-gateway --check-config``)."""
        if self._ready:
            return self
        with self._ready_lock, self.store._lock:
            if self._ready:
                return self
            db = self.store._connect()
            for statement in TABLES.split(";"):
                if statement.strip():
                    db.execute(statement)
            for table, columns in LATE_COLUMNS.items():
                have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns:
                    if name not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            self._fts = self._probe_fts(db)
            newest = db.execute("SELECT MAX(id) FROM project_messages").fetchone()[0]
            if newest:
                seed_ulid("x_" + newest)
            self._ready = True
        return self

    @staticmethod
    def _probe_fts(db: sqlite3.Connection) -> bool:
        try:
            db.execute(FTS_TABLE)
            return True
        except sqlite3.Error as exc:
            log.info("projects: FTS5 trigram search unavailable (%s); search falls back to LIKE", exc)
            return False

    def _db(self) -> sqlite3.Connection:
        self.ensure()
        return self.store._connect()

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction under the store lock (re-entrant: an inner ``tx`` joins the outer one)."""
        with self.store._lock:
            db = self._db()
            if db.in_transaction:
                yield db
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _read(self, query: str, args: tuple | list = ()) -> list[sqlite3.Row]:
        with self.store._lock:
            return self._db().execute(query, args).fetchall()

    def _one(self, query: str, args: tuple | list = ()) -> sqlite3.Row | None:
        with self.store._lock:
            return self._db().execute(query, args).fetchone()

    @staticmethod
    def _update(db: sqlite3.Connection, table: str, key: str, value: Any, fields: dict, allowed: tuple) -> int:
        unknown = set(fields) - set(allowed)
        if unknown:
            raise ValueError(f"unknown {table} fields: {sorted(unknown)}")
        if not fields:
            return 0
        sets = ", ".join(f"{name} = ?" for name in fields)
        return db.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", [*fields.values(), value]).rowcount

    # -- projects --------------------------------------------------------------------------------------------------
    @staticmethod
    def _project(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        item["settings"] = _loads(item.pop("settings_json"), {})
        return item

    def project_count(self) -> int:
        return self._one("SELECT COUNT(*) FROM projects")[0]

    def projects(self) -> list[dict]:
        return [self._project(row) for row in self._read("SELECT * FROM projects ORDER BY updated_at DESC")]

    def project(self, project_id: Any) -> dict | None:
        if not isinstance(project_id, str):
            return None
        return self._project(self._one("SELECT * FROM projects WHERE id = ?", (project_id,)))

    def project_by_name(self, name: str) -> dict | None:
        return self._project(self._one("SELECT * FROM projects WHERE lower(name) = lower(?)", (name,)))

    def insert_project(self, *, name: str, description: str, prompt: str, settings: dict) -> dict:
        now = self.clock()
        project_id = "p_" + secrets.token_hex(6)
        with self.tx() as db:
            db.execute("INSERT INTO projects(id, name, description, prompt, settings_json, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (project_id, name, description, prompt, json.dumps(settings, ensure_ascii=False), now, now))
        return self.project(project_id)

    def update_project(self, project_id: str, **fields: Any) -> dict | None:
        if "settings" in fields:
            fields["settings_json"] = json.dumps(fields.pop("settings"), ensure_ascii=False)
        fields.setdefault("updated_at", self.clock())
        with self.tx() as db:
            self._update(db, "projects", "id", project_id, fields, PROJECT_FIELDS)
        return self.project(project_id)

    def bump_rev(self, project_id: str) -> int:
        with self.tx() as db:
            db.execute("UPDATE projects SET rev = rev + 1, updated_at = ? WHERE id = ?", (self.clock(), project_id))
            row = db.execute("SELECT rev FROM projects WHERE id = ?", (project_id,)).fetchone()
        return row[0] if row else 0

    def touch_project(self, project_id: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (self.clock(), project_id))

    def delete_project(self, project_id: str) -> bool:
        """Every row of the project, explicitly (no cascades); ``project_device_todo`` is not the project's."""
        with self.tx() as db:
            doc_ids = [row[0] for row in db.execute("SELECT id FROM project_docs WHERE project_id = ?", (project_id,))]
            for doc_id in doc_ids:
                db.execute("DELETE FROM project_doc_revs WHERE doc_id = ?", (doc_id,))
            db.execute("DELETE FROM project_docs WHERE project_id = ?", (project_id,))
            db.execute("DELETE FROM project_deliveries WHERE message_id IN "
                       "(SELECT id FROM project_messages WHERE project_id = ?)", (project_id,))
            db.execute("DELETE FROM project_deliveries WHERE member_id IN "
                       "(SELECT id FROM project_members WHERE project_id = ?)", (project_id,))
            db.execute("DELETE FROM project_messages WHERE project_id = ?", (project_id,))
            db.execute("DELETE FROM project_members WHERE project_id = ?", (project_id,))
            db.execute("DELETE FROM project_dirs WHERE project_id = ?", (project_id,))
            if self.fts:
                db.execute("DELETE FROM project_fts WHERE project_id = ?", (project_id,))
            return db.execute("DELETE FROM projects WHERE id = ?", (project_id,)).rowcount > 0

    def total_bytes(self) -> int:
        return self._one("SELECT COALESCE(SUM(bytes), 0) FROM projects")[0]

    def add_bytes(self, db: sqlite3.Connection, project_id: str, delta: int) -> None:
        if delta:
            db.execute("UPDATE projects SET bytes = MAX(0, bytes + ?) WHERE id = ?", (delta, project_id))

    def recount_bytes(self, project_id: str) -> int:
        """Recompute ``projects.bytes`` from the rows (messages + document revisions)."""
        with self.tx() as db:
            messages = db.execute("SELECT COALESCE(SUM(length(CAST(body AS BLOB))), 0) FROM project_messages "
                                  "WHERE project_id = ?", (project_id,)).fetchone()[0]
            revs = db.execute("SELECT COALESCE(SUM(rev_bytes), 0) FROM project_docs WHERE project_id = ?",
                              (project_id,)).fetchone()[0]
            db.execute("UPDATE projects SET bytes = ? WHERE id = ?", (messages + revs, project_id))
        return messages + revs

    # -- directories --------------------------------------------------------------------------------------------------
    def dirs(self, project_id: str) -> list[dict]:
        return [dict(row) for row in self._read(
            "SELECT * FROM project_dirs WHERE project_id = ? ORDER BY position, added_at", (project_id,))]

    def dir(self, project_id: str, dir_id: Any) -> dict | None:
        row = self._one("SELECT * FROM project_dirs WHERE project_id = ? AND id = ?", (project_id, dir_id))
        return dict(row) if row else None

    def insert_dir(self, project_id: str, device_id: str, path: str, description: str) -> dict:
        dir_id = new_id("d")
        with self.tx() as db:
            position = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM project_dirs WHERE project_id = ?",
                                  (project_id,)).fetchone()[0]
            db.execute("INSERT INTO project_dirs(id, project_id, device_id, path, description, position, added_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (dir_id, project_id, device_id, path, description, position,
                                                        self.clock()))
        return self.dir(project_id, dir_id)

    def update_dir(self, project_id: str, dir_id: str, **fields: Any) -> dict | None:
        with self.tx() as db:
            self._update(db, "project_dirs", "id", dir_id, fields, DIR_FIELDS)
        return self.dir(project_id, dir_id)

    def delete_dir(self, project_id: str, dir_id: str) -> bool:
        with self.tx() as db:
            db.execute("UPDATE project_members SET dir_id = NULL WHERE project_id = ? AND dir_id = ?",
                       (project_id, dir_id))
            return db.execute("DELETE FROM project_dirs WHERE project_id = ? AND id = ?",
                              (project_id, dir_id)).rowcount > 0

    # -- members -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _member(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        item["context"] = _loads(item.pop("context_json"), None)
        return item

    def members(self, project_id: str, states: tuple[str, ...] | None = ("active", "missing")) -> list[dict]:
        query, args = "SELECT * FROM project_members WHERE project_id = ?", [project_id]
        if states:
            query += f" AND state IN ({','.join('?' * len(states))})"
            args += list(states)
        return [self._member(row) for row in self._read(query + " ORDER BY added_at", args)]

    def member(self, member_id: Any) -> dict | None:
        if not isinstance(member_id, str):
            return None
        return self._member(self._one("SELECT * FROM project_members WHERE id = ?", (member_id,)))

    def member_by_session(self, device_id: str, kind: str, session_id: str) -> dict | None:
        return self._member(self._one(
            "SELECT * FROM project_members WHERE device_id = ? AND kind = ? AND session_id = ? AND state = 'active'",
            (device_id, kind, session_id)))

    def member_by_handle(self, handle: Any) -> dict | None:
        if not isinstance(handle, str) or not handle:
            return None
        return self._member(self._one("SELECT * FROM project_members WHERE handle = ? AND state = 'active'", (handle,)))

    def members_on_device(self, device_id: str, states: tuple[str, ...] = ("active",)) -> list[dict]:
        return [self._member(row) for row in self._read(
            f"SELECT * FROM project_members WHERE device_id = ? AND state IN ({','.join('?' * len(states))})",
            [device_id, *states])]

    def insert_member(self, project_id: str, *, name: str, prompt: str, device_id: str, kind: str,
                      session_id: str | None = None, workdir: str | None = None, context: Any = None,
                      dir_id: str | None = None) -> dict:
        """Raises :class:`sqlite3.IntegrityError` when the session is already an active member somewhere."""
        member_id = new_id("m")
        now = self.clock()
        with self.tx() as db:
            db.execute("INSERT INTO project_members(id, project_id, name, prompt, device_id, kind, session_id, workdir,"
                       " context_json, dir_id, added_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (member_id, project_id, name, prompt, device_id, kind, session_id, workdir,
                        None if context is None else json.dumps(context, ensure_ascii=False), dir_id, now, now))
        return self.member(member_id)

    def update_member(self, member_id: str, **fields: Any) -> dict | None:
        """Raises :class:`sqlite3.IntegrityError` when a new session id or handle belongs to another active member."""
        if "context" in fields:
            context = fields.pop("context")
            fields["context_json"] = None if context is None else json.dumps(context, ensure_ascii=False)
        fields.setdefault("updated_at", self.clock())
        with self.tx() as db:
            self._update(db, "project_members", "id", member_id, fields, MEMBER_FIELDS)
        return self.member(member_id)

    def delete_member_row(self, member_id: str) -> None:
        """Forget a member that never really joined (its join was refused): the row and its deliveries."""
        with self.tx() as db:
            db.execute("DELETE FROM project_deliveries WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM project_members WHERE id = ?", (member_id,))

    def device_turns(self, device_id: str) -> int:
        """Project turns in progress on a device (members with a turn lease), §7.3."""
        return self._one("SELECT COUNT(*) FROM project_members WHERE device_id = ? AND turn_lease IS NOT NULL "
                         "AND state = 'active'", (device_id,))[0]

    # -- messages -------------------------------------------------------------------------------------------------
    @staticmethod
    def _message(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        item["to"] = _loads(item.pop("to_json"), [])
        item["meta"] = _loads(item.pop("meta_json"), {})
        return item

    def insert_message(self, project_id: str, *, sender: str, to: list[str], body: str, kind: str = "message",
                       reply_to: str | None = None, hop: int = 0, meta: dict | None = None,
                       deliveries: list[tuple[str, str, str | None]] = ()) -> dict:
        """The message, its FTS row, its byte count and its deliveries ``(member_id, state, reason)``, atomically."""
        now = self.clock()
        message_id = ulid(now)
        with self.tx() as db:
            db.execute("INSERT INTO project_messages(id, project_id, sender, to_json, kind, body, reply_to, hop,"
                       " meta_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (message_id, project_id, sender, json.dumps(to, ensure_ascii=False), kind, body, reply_to,
                        hop, json.dumps(meta or {}, ensure_ascii=False), now))
            if self.fts and kind not in ("doc_change",):
                db.execute("INSERT INTO project_fts(project_id, ref, title, text) VALUES (?, ?, '', ?)",
                           (project_id, "msg:" + message_id, body))
            for member_id, state, reason in deliveries:
                db.execute("INSERT OR IGNORE INTO project_deliveries(message_id, member_id, state, reason, created_at,"
                           " updated_at) VALUES (?, ?, ?, ?, ?, ?)", (message_id, member_id, state, reason, now, now))
            self.add_bytes(db, project_id, utf8_len(body))
            db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        return self.message(message_id)

    def message(self, message_id: Any) -> dict | None:
        if not isinstance(message_id, str):
            return None
        return self._message(self._one("SELECT * FROM project_messages WHERE id = ?", (message_id,)))

    def update_message_meta(self, message_id: str, meta: dict) -> None:
        with self.tx() as db:
            db.execute("UPDATE project_messages SET meta_json = ? WHERE id = ?",
                       (json.dumps(meta, ensure_ascii=False), message_id))

    def messages(self, project_id: str, *, before: str | None = None, after: str | None = None,
                 limit: int = 50, kinds: tuple[str, ...] | None = None) -> list[dict]:
        """Oldest first. ``before``: the page that ends right before that id; ``after``: everything newer."""
        query, args = "SELECT * FROM project_messages WHERE project_id = ?", [project_id]
        if kinds:
            query += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        if after:
            query += " AND id > ?"
            args.append(after)
            rows = self._read(query + " ORDER BY id LIMIT ?", [*args, limit])
            return [self._message(row) for row in rows]
        if before:
            query += " AND id < ?"
            args.append(before)
        rows = self._read(query + " ORDER BY id DESC LIMIT ?", [*args, limit])
        return [self._message(row) for row in reversed(rows)]

    def newest_message_id(self, project_id: str) -> str | None:
        row = self._one("SELECT MAX(id) FROM project_messages WHERE project_id = ?", (project_id,))
        return row[0] if row else None

    def message_count(self, project_id: str) -> int:
        return self._one("SELECT COUNT(*) FROM project_messages WHERE project_id = ?", (project_id,))[0]

    def messages_since(self, project_id: str, after: str | None, kinds: tuple[str, ...]) -> tuple[int, int]:
        """(count, characters) of messages of ``kinds`` newer than ``after``."""
        row = self._one(f"SELECT COUNT(*), COALESCE(SUM(length(body)), 0) FROM project_messages WHERE project_id = ? "
                        f"AND id > ? AND kind IN ({','.join('?' * len(kinds))})", [project_id, after or "", *kinds])
        return row[0], row[1]

    def sent_since(self, project_id: str, sender: str, since: float, *, to_all: bool = False) -> list[float]:
        """Creation times of ``sender``'s messages since ``since`` (oldest first); ``to_all``: only @all ones."""
        query = ("SELECT created_at FROM project_messages WHERE project_id = ? AND sender = ? AND created_at >= ? "
                 "AND kind = 'message'")
        if to_all:
            query += " AND to_json LIKE '%\"all\"%'"
        return [row[0] for row in self._read(query + " ORDER BY created_at", (project_id, sender, since))]

    def received_since(self, member_id: str, since: float) -> int:
        """Agent messages delivered (or about to be) to ``member_id`` since ``since``: the receive limit (§7.3)."""
        return self._one(
            "SELECT COUNT(*) FROM project_deliveries d JOIN project_messages m ON m.id = d.message_id "
            "WHERE d.member_id = ? AND d.created_at >= ? AND m.sender LIKE 'm:%' AND m.kind = 'message' "
            "AND d.state != 'skipped'", (member_id, since))[0]

    def unread(self, project_id: str, seen: str | None) -> tuple[int, int, dict | None]:
        """(unread, unread mentions of the owner, newest such mention) after the owner's ``seen`` id. A mention is an
        agent's own ``project_send`` to the owner; a turn's answer (``reply``, always to the owner, §6.4) is unread
        but not a mention (no badge, no toast, §12.5 / §13)."""
        rows = self._read("SELECT * FROM project_messages WHERE project_id = ? AND id > ? AND sender != 'owner' "
                          "AND kind IN ('message', 'reply') ORDER BY id DESC", (project_id, seen or ""))
        mentions = [row for row in rows if row["sender"].startswith("m:") and row["kind"] == "message"
                    and '"owner"' in row["to_json"]]
        return len(rows), len(mentions), self._message(mentions[0]) if mentions else None

    # -- deliveries ---------------------------------------------------------------------------------------------------
    def deliveries(self, message_ids: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {message_id: [] for message_id in message_ids}
        for start in range(0, len(message_ids), 500):
            chunk = message_ids[start:start + 500]
            for row in self._read(f"SELECT * FROM project_deliveries WHERE message_id IN ({','.join('?' * len(chunk))})"
                                  " ORDER BY created_at", chunk):
                out[row["message_id"]].append(dict(row))
        return out

    def delivery(self, message_id: str, member_id: str) -> dict | None:
        row = self._one("SELECT * FROM project_deliveries WHERE message_id = ? AND member_id = ?",
                        (message_id, member_id))
        return dict(row) if row else None

    def member_deliveries(self, member_id: str, states: tuple[str, ...] = PENDING_STATES) -> list[dict]:
        """A member's deliveries in ``states`` with their messages, oldest message first."""
        rows = self._read(
            f"SELECT d.*, m.project_id, m.sender, m.kind, m.hop, m.body, m.meta_json, m.to_json, m.reply_to, "
            f"m.created_at AS message_at FROM project_deliveries d JOIN project_messages m ON m.id = d.message_id "
            f"WHERE d.member_id = ? AND d.state IN ({','.join('?' * len(states))}) ORDER BY d.message_id",
            [member_id, *states])
        out = []
        for row in rows:
            item = dict(row)
            item["meta"] = _loads(item.pop("meta_json"), {})
            item["to"] = _loads(item.pop("to_json"), [])
            out.append(item)
        return out

    def set_delivery(self, message_id: str, member_id: str, **fields: Any) -> int:
        fields.setdefault("updated_at", self.clock())
        unknown = set(fields) - set(DELIVERY_FIELDS)
        if unknown:
            raise ValueError(f"unknown delivery fields: {sorted(unknown)}")
        with self.tx() as db:
            sets = ", ".join(f"{name} = ?" for name in fields)
            return db.execute(f"UPDATE project_deliveries SET {sets} WHERE message_id = ? AND member_id = ?",
                              [*fields.values(), message_id, member_id]).rowcount

    def move_deliveries(self, *, member_id: str | None = None, project_id: str | None = None,
                        states: tuple[str, ...], to_state: str, reason: str | None) -> int:
        """Move every delivery of a member (or of a project) in ``states`` to ``to_state``/``reason``."""
        query = (f"UPDATE project_deliveries SET state = ?, reason = ?, updated_at = ?, lease_id = NULL, "
                 f"lease_until = NULL WHERE state IN ({','.join('?' * len(states))})")
        args: list[Any] = [to_state, reason, self.clock(), *states]
        if member_id is not None:
            query += " AND member_id = ?"
            args.append(member_id)
        if project_id is not None:
            query += " AND message_id IN (SELECT id FROM project_messages WHERE project_id = ?)"
            args.append(project_id)
        with self.tx() as db:
            return db.execute(query, args).rowcount

    def count_deliveries(self, project_id: str, state: str) -> int:
        return self._one("SELECT COUNT(*) FROM project_deliveries d JOIN project_messages m ON m.id = d.message_id "
                         "WHERE m.project_id = ? AND d.state = ?", (project_id, state))[0]

    def pending_count(self, member_id: str) -> int:
        return self._one(f"SELECT COUNT(*) FROM project_deliveries WHERE member_id = ? AND state IN "
                         f"({','.join('?' * len(PENDING_STATES))})", [member_id, *PENDING_STATES])[0]

    def trim_backlog(self, member_id: str, keep: int = MAX_PENDING) -> int:
        """Beyond ``keep`` queued/held deliveries the oldest become ``skipped/backlog`` (§2.4)."""
        with self.tx() as db:
            rows = db.execute("SELECT message_id FROM project_deliveries WHERE member_id = ? AND state IN "
                              "('queued', 'held', 'notified') ORDER BY message_id DESC", (member_id,)).fetchall()
            extra = [row[0] for row in rows[keep:]]
            for message_id in extra:
                db.execute("UPDATE project_deliveries SET state = 'skipped', reason = 'backlog', updated_at = ? "
                           "WHERE message_id = ? AND member_id = ?", (self.clock(), message_id, member_id))
        return len(extra)

    def agent_turns_since(self, project_id: str, since: float) -> int:
        """Project turns opened by agent messages since ``since`` (§7.3 storm): distinct (member, lease) pairs of
        taken deliveries whose message came from a member."""
        return self._one(
            "SELECT COUNT(DISTINCT d.member_id || '/' || COALESCE(d.lease_id, d.message_id)) FROM project_deliveries d "
            "JOIN project_messages m ON m.id = d.message_id WHERE m.project_id = ? AND m.sender LIKE 'm:%' "
            "AND d.state = 'taken' AND d.updated_at >= ?", (project_id, since))[0]

    # -- the device to-do list (leave / refresh / join that could not be sent) -------------------------------------
    def add_todo(self, device_id: str, op: str, args: dict) -> str:
        todo_id = new_id("t")
        with self.tx() as db:
            db.execute("INSERT INTO project_device_todo(id, device_id, op, args_json, created_at) VALUES (?, ?, ?, ?, ?)",
                       (todo_id, device_id, op, json.dumps(args, ensure_ascii=False), self.clock()))
        return todo_id

    def todos(self, device_id: str) -> list[dict]:
        return [{"id": row["id"], "device_id": row["device_id"], "op": row["op"], "args": _loads(row["args_json"], {}),
                 "created_at": row["created_at"]}
                for row in self._read("SELECT * FROM project_device_todo WHERE device_id = ? ORDER BY created_at",
                                      (device_id,))]

    def drop_todo(self, todo_id: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM project_device_todo WHERE id = ?", (todo_id,))

    # -- documents ---------------------------------------------------------------------------------------------------
    def docs(self, project_id: str) -> list[dict]:
        return [dict(row) for row in self._read(
            "SELECT * FROM project_docs WHERE project_id = ? AND deleted_at IS NULL "
            "ORDER BY slug = 'memory' DESC, updated_at DESC", (project_id,))]

    def doc(self, project_id: str, slug: Any) -> dict | None:
        if not isinstance(slug, str):
            return None
        row = self._one("SELECT * FROM project_docs WHERE project_id = ? AND (slug = ? OR id = ?) AND deleted_at IS NULL",
                        (project_id, slug, slug))
        return dict(row) if row else None

    def doc_count(self, project_id: str) -> int:
        return self._one("SELECT COUNT(*) FROM project_docs WHERE project_id = ? AND deleted_at IS NULL",
                         (project_id,))[0]

    def doc_rev(self, doc_id: str, rev: int | None = None) -> dict | None:
        if rev is None:
            row = self._one("SELECT * FROM project_doc_revs WHERE doc_id = ? ORDER BY rev DESC LIMIT 1", (doc_id,))
        else:
            row = self._one("SELECT * FROM project_doc_revs WHERE doc_id = ? AND rev = ?", (doc_id, rev))
        if row is None:
            return None
        item = dict(row)
        item["sections"] = _loads(item.pop("sections_json"), [])
        return item

    def doc_revs(self, doc_id: str) -> list[dict]:
        return [{"rev": row["rev"], "author": row["author"], "note": row["note"], "created_at": row["created_at"],
                 "size": row["size"]}
                for row in self._read("SELECT rev, author, note, created_at, length(CAST(content AS BLOB)) AS size "
                                      "FROM project_doc_revs WHERE doc_id = ? ORDER BY rev DESC", (doc_id,))]

    def write_doc(self, project_id: str, *, doc: dict | None, slug: str, title: str, fmt: str, content: str,
                  author: str, note: str | None, memory_upto: str | None = None,
                  doc_id: str | None = None) -> dict:
        """A new revision (or a new document when ``doc`` is None): the revision row, the document row, the FTS rows
        of the sections that changed, the byte counts, and the revision limits (§2.4), in one transaction."""
        now = self.clock()
        sections = sanitize.sections_of(content, fmt)
        infos = [section.info() for section in sections]
        size = utf8_len(content)
        with self.tx() as db:
            if doc is None:
                doc_id = doc_id or new_id("doc")
                rev = 1
                old_sections: list[dict] = []
                db.execute("INSERT INTO project_docs(id, project_id, slug, title, format, rev, size, rev_bytes, updated_by,"
                           " memory_upto, updated_at, created_at) VALUES (?, ?, ?, ?, ?, 1, ?, 0, ?, ?, ?, ?)",
                           (doc_id, project_id, slug, title, fmt, size, author, memory_upto, now, now))
            else:
                doc_id = doc["id"]
                rev = doc["rev"] + 1
                current = db.execute("SELECT sections_json FROM project_doc_revs WHERE doc_id = ? AND rev = ?",
                                     (doc_id, doc["rev"])).fetchone()
                old_sections = _loads(current[0], []) if current else []
                db.execute("UPDATE project_docs SET rev = ?, size = ?, title = ?, updated_by = ?, updated_at = ?,"
                           " memory_upto = COALESCE(?, memory_upto) WHERE id = ?",
                           (rev, size, title, author, now, memory_upto, doc_id))
            db.execute("INSERT INTO project_doc_revs(doc_id, rev, content, sections_json, author, note, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (doc_id, rev, content, json.dumps(infos, ensure_ascii=False), author, note, now))
            db.execute("UPDATE project_docs SET rev_bytes = rev_bytes + ? WHERE id = ?", (size, doc_id))
            self.add_bytes(db, project_id, size)
            if self.fts:
                self._index_doc(db, project_id, doc_id, title, fmt, content, sections, old_sections,
                                retitled=doc is not None and doc["title"] != title)
            self._trim_revs(db, project_id, doc_id)
            db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        return self.doc(project_id, doc_id)

    def _index_doc(self, db: sqlite3.Connection, project_id: str, doc_id: str, title: str, fmt: str, content: str,
                   sections: list, old_sections: list[dict], *, retitled: bool) -> None:
        """Only the sections whose hash changed are re-indexed (all of them when the title changed). A document
        without sections is indexed as one row (``doc:<id>#``)."""
        old = {item["id"]: item["hash"] for item in old_sections}
        new = {section.id: section for section in sections}
        prefix = f"doc:{doc_id}#"
        if not sections or not old_sections or retitled:
            db.execute("DELETE FROM project_fts WHERE ref >= ? AND ref < ?", (prefix, prefix + "￿"))
            changed = list(new)
        else:
            gone = [section_id for section_id in old if section_id not in new or old[section_id] != new[section_id].hash]
            for section_id in gone:
                db.execute("DELETE FROM project_fts WHERE ref = ?", (prefix + section_id,))
            changed = [section_id for section_id in new if old.get(section_id) != new[section_id].hash]
        for section_id in changed:
            section = new[section_id]
            db.execute("INSERT INTO project_fts(project_id, ref, title, text) VALUES (?, ?, ?, ?)",
                       (project_id, prefix + section_id, f"{title} › {section.title}",
                        sanitize.plain_text(section.text, fmt)))
        if not sections:
            db.execute("INSERT INTO project_fts(project_id, ref, title, text) VALUES (?, ?, ?, ?)",
                       (project_id, prefix, title, sanitize.plain_text(content, fmt)))

    def _trim_revs(self, db: sqlite3.Connection, project_id: str, doc_id: str) -> None:
        """At most 200 revisions and 32 MiB per document; the oldest go first, revision 1 always stays."""
        rows = db.execute("SELECT rev, length(CAST(content AS BLOB)) FROM project_doc_revs WHERE doc_id = ? "
                          "ORDER BY rev", (doc_id,)).fetchall()
        count, total = len(rows), sum(row[1] for row in rows)
        freed = 0
        for rev, size in rows[1:-1]:
            if count <= MAX_DOC_REVS and total <= MAX_DOC_REV_BYTES:
                break
            db.execute("DELETE FROM project_doc_revs WHERE doc_id = ? AND rev = ?", (doc_id, rev))
            count, total, freed = count - 1, total - size, freed + size
        if freed:
            db.execute("UPDATE project_docs SET rev_bytes = MAX(0, rev_bytes - ?) WHERE id = ?", (freed, doc_id))
            self.add_bytes(db, project_id, -freed)

    def doc_writes_since(self, project_id: str, author: str, since: float) -> int:
        return self._one("SELECT COUNT(*) FROM project_doc_revs r JOIN project_docs d ON d.id = r.doc_id "
                         "WHERE d.project_id = ? AND r.author = ? AND r.created_at >= ?",
                         (project_id, author, since))[0]

    def rename_doc(self, doc_id: str, title: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE project_docs SET title = ?, updated_at = ? WHERE id = ?", (title, self.clock(), doc_id))

    def delete_doc(self, project_id: str, doc_id: str) -> bool:
        with self.tx() as db:
            row = db.execute("SELECT rev_bytes FROM project_docs WHERE id = ? AND project_id = ?",
                             (doc_id, project_id)).fetchone()
            if row is None:
                return False
            db.execute("DELETE FROM project_doc_revs WHERE doc_id = ?", (doc_id,))
            db.execute("DELETE FROM project_docs WHERE id = ?", (doc_id,))
            if self.fts:
                prefix = f"doc:{doc_id}#"
                db.execute("DELETE FROM project_fts WHERE ref >= ? AND ref < ?", (prefix, prefix + "￿"))
            self.add_bytes(db, project_id, -row[0])
            return True

    def set_memory_upto(self, doc_id: str, upto: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE project_docs SET memory_upto = ? WHERE id = ?", (upto, doc_id))

    # -- search (§9.1) -------------------------------------------------------------------------------------------------
    def search(self, project_id: str, query: str, limit: int = 20) -> dict:
        """``{hits:[{ref,title,snippet,at}], search:"fts"|"like"}``; queries shorter than 3 characters (the trigram
        minimum) use LIKE even when FTS5 is there."""
        query = " ".join(query.split())
        limit = max(1, min(int(limit), 50))
        if not query:
            return {"hits": [], "search": "fts" if self.fts else "like"}
        if self.fts and len(query) >= 3:
            try:
                return {"hits": self._fts_search(project_id, query, limit), "search": "fts"}
            except sqlite3.Error as exc:   # a query FTS5 cannot parse: fall back rather than fail
                log.debug("projects: fts query failed (%s); using LIKE", exc)
        return {"hits": self._like_search(project_id, query, limit), "search": "like"}

    def _fts_search(self, project_id: str, query: str, limit: int) -> list[dict]:
        terms = [term for term in query.split() if term]
        match = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
        rows = self._read("SELECT ref, title, snippet(project_fts, 3, '[', ']', '…', 16) AS snippet "
                          "FROM project_fts WHERE project_fts MATCH ? AND project_id = ? "
                          "ORDER BY bm25(project_fts) LIMIT ?", (match, project_id, limit))
        return [self._hit(project_id, row["ref"], row["title"], row["snippet"]) for row in rows]

    def _like_search(self, project_id: str, query: str, limit: int) -> list[dict]:
        needle = query.lower()
        hits: list[dict] = []
        rows = self._read("SELECT id, body, created_at FROM project_messages WHERE project_id = ? "
                          "AND kind != 'doc_change' ORDER BY id DESC LIMIT ?", (project_id, LIKE_SCAN_MESSAGES))
        for row in rows:
            if needle in row["body"].lower():
                hits.append({"ref": "msg:" + row["id"], "title": "", "snippet": _snippet(row["body"], query),
                             "at": row["created_at"]})
                if len(hits) >= limit:
                    return hits
        for doc in self.docs(project_id):
            rev = self.doc_rev(doc["id"])
            if rev is None:
                continue
            sections = sanitize.sections_of(rev["content"], doc["format"]) or [
                sanitize.Section("", doc["title"], rev["content"])]
            for section in sections:
                text = sanitize.plain_text(section.text, doc["format"])
                title = f"{doc['title']} › {section.title}" if section.id else doc["title"]
                if needle in text.lower() or needle in title.lower():
                    hits.append({"ref": f"doc:{doc['id']}#{section.id}", "title": title,
                                 "snippet": _snippet(text, query), "at": doc["updated_at"],
                                 "doc": doc["slug"], "section": section.id or None})
                    if len(hits) >= limit:
                        return hits
        return hits

    def _hit(self, project_id: str, ref: str, title: str, snippet: str) -> dict:
        hit: dict[str, Any] = {"ref": ref, "title": title, "snippet": snippet, "at": None}
        if ref.startswith("msg:"):
            row = self._one("SELECT created_at FROM project_messages WHERE id = ?", (ref[4:],))
            hit["at"] = row[0] if row else None
        elif ref.startswith("doc:"):
            doc_id, _, section = ref[4:].partition("#")
            row = self._one("SELECT slug, updated_at FROM project_docs WHERE id = ?", (doc_id,))
            if row:
                hit.update(at=row["updated_at"], doc=row["slug"], section=section or None)
        return hit

    # -- retention (§2.4; the gateway's retention loop calls ProjectService.retention) ----------------------------------
    def expire_deliveries(self, now: float) -> list[tuple[str, str]]:
        """queued / notified / held deliveries older than 24 hours become ``skipped/expired``; returns their
        ``(message_id, member_id)``."""
        cutoff = now - DELIVERY_TTL_S
        with self.tx() as db:
            rows = db.execute("SELECT message_id, member_id FROM project_deliveries WHERE state IN "
                              "('queued', 'notified', 'held') AND created_at < ?", (cutoff,)).fetchall()
            db.execute("UPDATE project_deliveries SET state = 'skipped', reason = 'expired', updated_at = ?, "
                       "job_id = NULL WHERE state IN ('queued', 'notified', 'held') AND created_at < ?", (now, cutoff))
        return [(row[0], row[1]) for row in rows]

    def drop_old_deliveries(self, now: float) -> int:
        with self.tx() as db:
            return db.execute("DELETE FROM project_deliveries WHERE state IN ('taken', 'skipped') AND updated_at < ?",
                              (now - DELIVERY_KEEP_S,)).rowcount

    def trim_messages(self, project_id: str, *, max_messages: int | None = None,
                      max_bytes: int | None = None, memory_upto: str | None = None) -> tuple[int, int]:
        """Delete the oldest messages beyond ``max_messages``, then while the project is over ``max_bytes``
        (defaults: §2.4's 50 000 messages and 256 MiB). Returns ``(deleted, deleted that the project memory did not
        cover yet)``."""
        max_messages = MAX_MESSAGES if max_messages is None else max_messages
        max_bytes = MAX_PROJECT_BYTES if max_bytes is None else max_bytes
        deleted = uncovered = 0
        with self.tx() as db:
            count = db.execute("SELECT COUNT(*) FROM project_messages WHERE project_id = ?", (project_id,)).fetchone()[0]
            size = db.execute("SELECT bytes FROM projects WHERE id = ?", (project_id,)).fetchone()
            size = size[0] if size else 0
            excess = max(0, count - max_messages)
            victims: list[tuple[str, int]] = []
            if excess:
                victims = [(row[0], row[1]) for row in db.execute(
                    "SELECT id, length(CAST(body AS BLOB)) FROM project_messages WHERE project_id = ? ORDER BY id "
                    "LIMIT ?", (project_id, excess))]
            freed = sum(item[1] for item in victims)
            if size - freed > max_bytes:
                for row in db.execute("SELECT id, length(CAST(body AS BLOB)) FROM project_messages WHERE project_id = ? "
                                      "ORDER BY id LIMIT -1 OFFSET ?", (project_id, len(victims))):
                    if size - freed <= max_bytes:
                        break
                    victims.append((row[0], row[1]))
                    freed += row[1]
            ids = [message_id for message_id, _size in victims]
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM project_deliveries WHERE message_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM project_messages WHERE id IN ({marks})", chunk)
                if self.fts:
                    db.execute(f"DELETE FROM project_fts WHERE project_id = ? AND ref IN ({marks})",
                               [project_id, *("msg:" + message_id for message_id in chunk)])
            deleted = len(ids)
            uncovered = sum(1 for message_id in ids if memory_upto is None or message_id > memory_upto)
            self.add_bytes(db, project_id, -freed)
        return deleted, uncovered


def _snippet(text: str, query: str, width: int = 60) -> str:
    lowered, needle = text.lower(), query.lower()
    index = lowered.find(needle)
    if index < 0:
        return sanitize.one_line(text, width * 2)
    start, end = max(0, index - width // 2), min(len(text), index + len(query) + width // 2)
    snippet = text[start:index] + "[" + text[index:index + len(query)] + "]" + text[index + len(query):end]
    snippet = " ".join(snippet.split())
    return ("…" if start else "") + snippet + ("…" if end < len(text) else "")
