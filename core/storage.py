"""Persistent platform state. Keep one Store per application runtime."""

from contextlib import contextmanager
import json
import math
import sqlite3
import threading
import time


_SCHEMA = """
CREATE TABLE IF NOT EXISTS binding (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    sender_id TEXT NOT NULL,
    chat_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS owner_events (
    message_id TEXT PRIMARY KEY,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS skills (
    name TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    capabilities TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_revisions (
    task_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    skill TEXT NOT NULL,
    text TEXT NOT NULL,
    capabilities TEXT NOT NULL,
    expires_at REAL NOT NULL,
    recipient TEXT NOT NULL,
    message_id TEXT NOT NULL REFERENCES owner_events(message_id),
    PRIMARY KEY (task_id, version)
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (task_id, version) REFERENCES task_revisions(task_id, version)
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    skill_version TEXT NOT NULL,
    events TEXT NOT NULL,
    state TEXT,
    closed INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (task_id, task_version) REFERENCES task_revisions(task_id, version)
);
CREATE TABLE IF NOT EXISTS foreground (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    session_id TEXT NOT NULL REFERENCES sessions(session_id)
);
CREATE TABLE IF NOT EXISTS actions (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    action_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (session_id, action_id)
);
CREATE TABLE IF NOT EXISTS quiet_windows (
    start REAL NOT NULL,
    end REAL NOT NULL,
    PRIMARY KEY (start, end)
);
CREATE TABLE IF NOT EXISTS outbox (
    sequence INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    action_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    payload TEXT NOT NULL,
    deadline REAL NOT NULL,
    status TEXT NOT NULL,
    receipt TEXT,
    retry_at REAL,
    reason TEXT,
    held_at REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    started_at REAL,
    UNIQUE (session_id, action_id)
);
CREATE TABLE IF NOT EXISTS outbox_sources (
    replacement INTEGER NOT NULL REFERENCES outbox(sequence),
    source INTEGER NOT NULL REFERENCES outbox(sequence),
    PRIMARY KEY (replacement, source)
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status, retry_at, sequence);
"""

_SESSION = """
SELECT s.*, r.skill, r.capabilities, r.expires_at, r.recipient,
       t.version AS current_version, t.revoked,
       k.version AS current_skill_version, k.capabilities AS skill_capabilities
FROM sessions s
JOIN task_revisions r ON (s.task_id, s.task_version) = (r.task_id, r.version)
JOIN tasks t ON s.task_id = t.task_id
LEFT JOIN skills k ON r.skill = k.name
"""


def json_value(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def timestamp(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("expected a finite Unix timestamp")
    return value


def session_row(db, session_id):
    return db.execute(f"{_SESSION} WHERE s.session_id = ?", (session_id,)).fetchone()


def session_reason(row, now, *, allow_closed=False, capability=None):
    if row is None:
        return "unknown_session"
    if row["revoked"]:
        return "revoked_task"
    if row["task_version"] != row["current_version"]:
        return "superseded_task"
    if row["skill_version"] != row["current_skill_version"]:
        return "superseded_skill"
    if now >= row["expires_at"]:
        return "expired_task"
    if row["closed"] and not allow_closed:
        return "closed_session"
    if capability is not None and (
        capability not in json.loads(row["capabilities"])
        or capability not in json.loads(row["skill_capabilities"])
    ):
        return "capability_denied"
    return None


class Store:
    def __init__(self, path, *, clock=time.time):
        self.clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            path, timeout=0, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA locking_mode = EXCLUSIVE")
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(_SCHEMA)
            with self.transaction() as db:
                db.execute("DELETE FROM foreground")
                db.execute("UPDATE actions SET status = 'unknown' WHERE status = 'in_progress'")
                db.execute(
                    """UPDATE outbox SET status = 'unknown', reason = 'interrupted_send'
                       WHERE status = 'sending'"""
                )
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
