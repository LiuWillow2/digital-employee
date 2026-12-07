"""SQLite event store, task store, timers, snapshots (DESIGN §4.5, §5.1, §5.4).

Storage classes (§2.2):
- events: authoritative streams (task streams and memory streams)
- tasks lifecycle columns, snapshots, outcomes, corpus_fts, memory_index, timers: projections
- tasks lease/heartbeat columns: scheduling metadata (the only mutable non-evented state)
- tool_cache: disposable cache
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .events import Event, EXECUTION, INPUT, INPUT_TYPES, ulid

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, role TEXT, parent_id TEXT, goal TEXT, principal TEXT,
  created_at REAL, updated_at REAL,
  attempt INTEGER DEFAULT 0, lease_owner TEXT, lease_expires_at REAL, priority INTEGER DEFAULT 0,
  budgets TEXT, status TEXT, phase TEXT, mode TEXT, wait_reason TEXT, resume_to TEXT,
  lifecycle TEXT, version INTEGER DEFAULT 0,
  control_requested TEXT, deadline REAL, role_version TEXT, role_blob TEXT,
  client_request_id TEXT UNIQUE, retry_of TEXT, forked_from TEXT,
  heartbeat_at REAL, heartbeat_seq INTEGER, heartbeat_op TEXT, heartbeat_op_since REAL,
  max_schema INTEGER DEFAULT 1, waiting_since REAL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS tasks_parent ON tasks(parent_id);
CREATE TABLE IF NOT EXISTS events(
  stream_id TEXT, seq INTEGER, id TEXT UNIQUE, kind TEXT, attempt INTEGER, ts REAL, type TEXT,
  actor TEXT, step INTEGER, caused_by TEXT, payload TEXT, PRIMARY KEY(stream_id, seq));
CREATE INDEX IF NOT EXISTS events_type ON events(stream_id, type);
CREATE TABLE IF NOT EXISTS timers(
  id TEXT PRIMARY KEY, task_id TEXT, due_at REAL, purpose TEXT, payload TEXT, fired_at REAL,
  cancelled INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS timers_due ON timers(fired_at, cancelled, due_at);
CREATE TABLE IF NOT EXISTS snapshots(
  task_id TEXT, seq INTEGER, state_schema_version INTEGER, state TEXT, PRIMARY KEY(task_id, seq));
CREATE VIRTUAL TABLE IF NOT EXISTS corpus_fts USING fts5(task_id UNINDEXED, source_id UNINDEXED,
  chunk_no UNINDEXED, text, tokenize='trigram');
CREATE TABLE IF NOT EXISTS memory_index(
  scope TEXT, entry_id TEXT, text TEXT, source_task_id TEXT, revoked INTEGER DEFAULT 0,
  PRIMARY KEY(scope, entry_id));
CREATE TABLE IF NOT EXISTS tool_cache(key TEXT PRIMARY KEY, tool TEXT, result TEXT, created_at REAL, ttl REAL);
CREATE TABLE IF NOT EXISTS usage(task_id TEXT, model TEXT, tier TEXT, input_tokens INTEGER,
  output_tokens INTEGER, cost REAL, ts REAL);
CREATE TABLE IF NOT EXISTS outcomes(task_id TEXT PRIMARY KEY, role TEXT, goal TEXT, final_status TEXT,
  reason TEXT, failure_tags TEXT, criteria_pass_rate REAL, issues_opened INTEGER, issues_verified INTEGER,
  human_verdict TEXT, human_rating INTEGER, cost REAL, duration_s REAL, ended_at REAL);
CREATE TABLE IF NOT EXISTS infra_breakers(dependency TEXT PRIMARY KEY, state TEXT, failures INTEGER,
  opened_at REAL, last_error TEXT, updated_at REAL);
"""


class Fenced(Exception):
    """This worker no longer holds the lease (zombie write rejected)."""


class Conflict(Exception):
    """CAS on tasks.version failed."""


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.RLock()
        with self._lock:
            self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ connection
    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")      # §5.12: acknowledged events survive power loss
            c.execute("PRAGMA busy_timeout=30000")
            self._local.conn = c
        return c

    @contextmanager
    def tx(self):
        with self._lock:
            conn = self.conn
            depth = getattr(self._local, "depth", 0)
            if depth:
                self._local.depth = depth + 1
                try:
                    yield Tx(self, conn)
                finally:
                    self._local.depth = depth
                return
            conn.execute("BEGIN IMMEDIATE")
            self._local.depth = 1
            try:
                yield Tx(self, conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._local.depth = 0

    def now(self) -> float:
        """Database clock (single machine: time.time() of the DB host)."""
        return time.time()

    # ------------------------------------------------------------------ reads
    def task(self, task_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(r) if r else None

    def find_task(self, prefix: str) -> dict | None:
        r = self.task(prefix)
        if r:
            return r
        rows = self.conn.execute("SELECT * FROM tasks WHERE id LIKE ? ORDER BY created_at", (prefix + "%",)).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def tasks(self, where: str = "1=1", args: Iterable = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM tasks WHERE {where} ORDER BY created_at", tuple(args))]

    def events(self, stream_id: str, after_seq: int = 0, until_seq: int | None = None) -> list[Event]:
        q = "SELECT * FROM events WHERE stream_id=? AND seq>?"
        args: list[Any] = [stream_id, after_seq]
        if until_seq is not None:
            q += " AND seq<=?"
            args.append(until_seq)
        q += " ORDER BY seq"
        return [Event.from_row(r) for r in self.conn.execute(q, args)]

    def last_seq(self, stream_id: str) -> int:
        r = self.conn.execute("SELECT MAX(seq) m FROM events WHERE stream_id=?", (stream_id,)).fetchone()
        return r["m"] or 0

    def event_by_id(self, event_id: str) -> Event | None:
        r = self.conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return Event.from_row(r) if r else None

    # ------------------------------------------------------------------ leases (scheduling metadata)
    def claim(self, worker_id: str, ttl: float, roles: set[str] | None = None,
              max_schema: int = 1, exclude: set[str] = frozenset()) -> tuple[str, int] | None:
        """Claim one claimable task. Returns (task_id, attempt)."""
        now = self.now()
        with self.tx() as tx:
            rows = tx.conn.execute(
                "SELECT id, role, max_schema FROM tasks WHERE status IN ('QUEUED','ACTIVE') "
                "AND (lease_owner IS NULL OR lease_expires_at < ?) AND (control_requested IS NULL) "
                "ORDER BY priority DESC, created_at LIMIT 50", (now,)).fetchall()
            for r in rows:
                if r["id"] in exclude:
                    continue
                if roles and r["role"] not in roles:
                    continue
                if (r["max_schema"] or 1) > max_schema:  # §5.11: leave for newer workers
                    continue
                cur = tx.conn.execute(
                    "UPDATE tasks SET lease_owner=?, lease_expires_at=?, attempt=attempt+1, heartbeat_at=?, "
                    "heartbeat_seq=NULL, heartbeat_op='claimed', heartbeat_op_since=? "
                    "WHERE id=? AND status IN ('QUEUED','ACTIVE') AND (lease_owner IS NULL OR lease_expires_at < ?)",
                    (worker_id, now + ttl, now, now, r["id"], now))
                if cur.rowcount == 1:
                    att = tx.conn.execute("SELECT attempt FROM tasks WHERE id=?", (r["id"],)).fetchone()["attempt"]
                    return r["id"], att
        return None

    def renew(self, task_id: str, worker_id: str, attempt: int, ttl: float,
              heartbeat_seq: int | None = None, op: str | None = None, op_since: float | None = None) -> bool:
        now = self.now()
        with self.tx() as tx:
            cur = tx.conn.execute(
                "UPDATE tasks SET lease_expires_at=?, heartbeat_at=?, heartbeat_seq=COALESCE(?, heartbeat_seq), "
                "heartbeat_op=COALESCE(?, heartbeat_op), heartbeat_op_since=COALESCE(?, heartbeat_op_since) "
                "WHERE id=? AND lease_owner=? AND attempt=?",
                (now + ttl, now, heartbeat_seq, op, op_since, task_id, worker_id, attempt))
            return cur.rowcount == 1

    # ------------------------------------------------------------------ cache / usage
    def cache_get(self, key: str):
        r = self.conn.execute("SELECT * FROM tool_cache WHERE key=?", (key,)).fetchone()
        if not r:
            return None
        if r["ttl"] and r["created_at"] + r["ttl"] < self.now():
            return None
        return json.loads(r["result"])

    def cache_put(self, key: str, tool: str, result, ttl: float):
        with self.tx() as tx:
            tx.conn.execute("INSERT OR REPLACE INTO tool_cache VALUES(?,?,?,?,?)",
                            (key, tool, json.dumps(result, ensure_ascii=False), self.now(), ttl))

    def record_usage(self, task_id, model, tier, inp, out, cost):
        with self.tx() as tx:
            tx.conn.execute("INSERT INTO usage VALUES(?,?,?,?,?,?,?)", (task_id, model, tier, inp, out, cost, self.now()))

    # ------------------------------------------------------------------ snapshots
    def save_snapshot(self, task_id: str, seq: int, schema_version: int, state_json: str):
        with self.tx() as tx:
            tx.conn.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?)", (task_id, seq, schema_version, state_json))
            tx.conn.execute("DELETE FROM snapshots WHERE task_id=? AND seq<?", (task_id, seq))

    def load_snapshot(self, task_id: str):
        r = self.conn.execute("SELECT * FROM snapshots WHERE task_id=? ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        return dict(r) if r else None


class Tx:
    """Operations inside one SQLite transaction (multi-stream atomic commits)."""

    def __init__(self, store: Store, conn: sqlite3.Connection):
        self.store = store
        self.conn = conn

    def task(self, task_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(r) if r else None

    def append(self, stream_id: str, events: list[Event], *, kind: str,
               fence: tuple[str, int] | None = None, attempt: int = 0) -> list[Event]:
        """Append events to a stream.

        execution events: fence=(worker_id, attempt) must match the tasks row (§5.4), else Fenced.
        input events: only whitelisted types (I8).
        """
        if not events:
            return []
        if kind == EXECUTION:
            if fence is None:
                raise ValueError("execution events need a fence")
            row = self.conn.execute("SELECT attempt, lease_owner FROM tasks WHERE id=?", (stream_id,)).fetchone()
            if row is None or row["attempt"] != fence[1] or row["lease_owner"] != fence[0]:
                raise Fenced(f"{stream_id}: attempt {fence[1]} by {fence[0]} is no longer the lease holder")
            attempt = fence[1]
        else:
            bad = [e.type for e in events if e.type not in INPUT_TYPES]
            if bad:
                raise ValueError(f"I8: input writers cannot append {bad}")
            if not stream_id.startswith("memory:"):
                row = self.conn.execute("SELECT attempt FROM tasks WHERE id=?", (stream_id,)).fetchone()
                attempt = row["attempt"] if row else attempt
        seq = (self.conn.execute("SELECT MAX(seq) m FROM events WHERE stream_id=?", (stream_id,)).fetchone()["m"] or 0)
        now = self.store.now()
        for e in events:
            seq += 1
            e.id = e.id or ulid()
            e.stream_id, e.seq, e.kind, e.attempt, e.ts = stream_id, seq, kind, attempt, now
            self.conn.execute(
                "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (stream_id, seq, e.id, kind, attempt, now, e.type, e.actor, e.step,
                 json.dumps(e.caused_by), json.dumps(e.payload, ensure_ascii=False, default=str)))
        if not stream_id.startswith("memory:"):
            self.conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, stream_id))
        return events

    def set_lifecycle(self, task_id: str, lc_dict: dict, *, expect_version: int | None = None,
                      clear_lease: bool = False) -> int:
        """Update the lifecycle projection with CAS on version (I3). Returns new version."""
        row = self.conn.execute("SELECT version FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise Conflict(f"no task {task_id}")
        if expect_version is not None and row["version"] != expect_version:
            raise Conflict(f"{task_id}: version {row['version']} != expected {expect_version}")
        new_v = row["version"] + 1
        sets = ("status=?, phase=?, mode=?, wait_reason=?, resume_to=?, lifecycle=?, version=?, updated_at=?, "
                "waiting_since=CASE WHEN ?='WAITING' THEN COALESCE(waiting_since, ?) ELSE NULL END")
        args = [lc_dict["status"], lc_dict.get("phase"), lc_dict.get("mode"), lc_dict.get("wait_reason"),
                lc_dict.get("resume_to"), json.dumps(lc_dict), new_v, self.store.now(),
                lc_dict["status"], self.store.now()]
        if clear_lease or lc_dict["status"] not in ("QUEUED", "ACTIVE"):  # I4
            sets += ", lease_owner=NULL, lease_expires_at=NULL, heartbeat_op=NULL"
        self.conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*args, task_id))
        return new_v

    def update_task(self, task_id: str, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))

    def release_lease(self, task_id: str, worker_id: str, attempt: int) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET lease_owner=NULL, lease_expires_at=NULL, heartbeat_op=NULL "
            "WHERE id=? AND lease_owner=? AND attempt=?", (task_id, worker_id, attempt))
        return cur.rowcount == 1

    # timers (projection of timer.* events)
    def schedule_timer(self, timer_id: str, task_id: str, due_at: float, purpose: str, payload: dict):
        self.conn.execute("INSERT OR IGNORE INTO timers(id, task_id, due_at, purpose, payload) VALUES(?,?,?,?,?)",
                          (timer_id, task_id, due_at, purpose, json.dumps(payload, ensure_ascii=False)))

    def cancel_timers(self, task_id: str, purposes: Iterable[str] | None = None):
        if purposes is None:
            self.conn.execute("UPDATE timers SET cancelled=1 WHERE task_id=? AND fired_at IS NULL", (task_id,))
        else:
            for p in purposes:
                self.conn.execute("UPDATE timers SET cancelled=1 WHERE task_id=? AND purpose=? AND fired_at IS NULL",
                                  (task_id, p))

    def fire_timer(self, timer_id: str) -> bool:
        cur = self.conn.execute("UPDATE timers SET fired_at=? WHERE id=? AND fired_at IS NULL AND cancelled=0",
                                (self.store.now(), timer_id))
        return cur.rowcount == 1

    def upsert_outcome(self, row: dict):
        cols = ",".join(row.keys())
        qs = ",".join("?" for _ in row)
        self.conn.execute(f"INSERT OR REPLACE INTO outcomes({cols}) VALUES({qs})", tuple(row.values()))

    def index_chunks(self, task_id: str, source_id: str, chunks: list[str]):
        for i, c in enumerate(chunks):
            self.conn.execute("INSERT INTO corpus_fts(task_id, source_id, chunk_no, text) VALUES(?,?,?,?)",
                              (task_id, source_id, i, c))
