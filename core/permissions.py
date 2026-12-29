"""Accept task changes only through the authenticated owner ingress."""

from dataclasses import dataclass
import json

from core.loader import seed_factory
from core.storage import json_value, timestamp


@dataclass(frozen=True, slots=True)
class OwnerBinding:
    sender_id: str
    chat_id: str


@dataclass(frozen=True, slots=True)
class OwnerMessage:
    message_id: str
    sender_id: str
    chat_id: str
    chat_type: str
    text: str


@dataclass(frozen=True, slots=True)
class Task:
    task_id: str
    version: int
    skill: str
    text: str
    capabilities: frozenset[str]
    expires_at: float
    recipient: str


def _task(row):
    return Task(
        row["task_id"],
        row["version"],
        row["skill"],
        row["text"],
        frozenset(json.loads(row["capabilities"])),
        row["expires_at"],
        row["recipient"],
    )


class Permissions:
    def __init__(self, store, binding: OwnerBinding):
        if not binding.sender_id or not binding.chat_id:
            raise ValueError("owner binding requires both sender and private chat IDs")
        self.store = store
        self.binding = binding
        with store.transaction() as db:
            seed_factory(db)
            db.execute(
                "INSERT OR IGNORE INTO binding VALUES (1, ?, ?)",
                (binding.sender_id, binding.chat_id),
            )
            paired = db.execute("SELECT sender_id, chat_id FROM binding").fetchone()
            if tuple(paired) != (binding.sender_id, binding.chat_id):
                raise ValueError("owner binding differs from the existing pairing")

    def accepts(self, message):
        return (
            isinstance(message, OwnerMessage)
            and isinstance(message.message_id, str)
            and bool(message.message_id.strip())
            and message.chat_type == "p2p"
            and message.sender_id == self.binding.sender_id
            and message.chat_id == self.binding.chat_id
            and isinstance(message.text, str)
            and bool(message.text.strip())
        )

    def authorize(self, message, task_id, *, skill="delivery", capabilities, expires_at):
        if not self.accepts(message):
            return None
        expires_at = timestamp(expires_at)
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task ID cannot be empty")
        capabilities = frozenset(capabilities)
        with self.store.transaction() as db:
            now = self.store.clock()
            installed = db.execute(
                "SELECT capabilities FROM skills WHERE name = ?", (skill,)
            ).fetchone()
            if (
                expires_at <= now
                or installed is None
                or not capabilities.issubset(json.loads(installed["capabilities"]))
            ):
                return None
            if not self._claim(db, message, now):
                return None
            prior = db.execute("SELECT version FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            version = prior["version"] + 1 if prior else 1
            db.execute(
                "INSERT INTO task_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id, version, skill, message.text, json_value(sorted(capabilities)),
                    expires_at, self.binding.chat_id, message.message_id,
                ),
            )
            db.execute(
                """INSERT INTO tasks VALUES (?, ?, 0)
                   ON CONFLICT (task_id) DO UPDATE SET version = excluded.version, revoked = 0""",
                (task_id, version),
            )
            return Task(
                task_id, version, skill, message.text, capabilities, expires_at, self.binding.chat_id
            )

    def revoke(self, message, task_id):
        if not self.accepts(message):
            return False
        with self.store.transaction() as db:
            if not self._claim(db, message, self.store.clock()):
                return False
            return bool(
                db.execute(
                    "UPDATE tasks SET revoked = 1 WHERE task_id = ? AND revoked = 0", (task_id,)
                ).rowcount
            )

    def get(self, task_id, *, version=None):
        with self.store.transaction() as db:
            if version is not None:
                row = db.execute(
                    "SELECT * FROM task_revisions WHERE task_id = ? AND version = ?",
                    (task_id, version),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT r.* FROM tasks t JOIN task_revisions r USING (task_id, version)
                       WHERE task_id = ? AND t.revoked = 0 AND r.expires_at > ?""",
                    (task_id, self.store.clock()),
                ).fetchone()
            return _task(row) if row is not None else None

    @staticmethod
    def _claim(db, message, now):
        return bool(
            db.execute(
                "INSERT OR IGNORE INTO owner_events VALUES (?, ?)", (message.message_id, now)
            ).rowcount
        )
