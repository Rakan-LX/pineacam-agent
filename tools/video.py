"""Private, authorized retention of independently owned video and image files."""

from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

from native.video import Clip
from tools.feishu import MediaAttachment


_MAX_VIDEO = 28 * 1024 * 1024
_MAX_IMAGE = 8 * 1024 * 1024
_MAX_RECORDS = 2048
_ASSET_NAME = re.compile(r"[a-f0-9]{32}(?:-cover)?\.(?:mp4|jpg|png)")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    ref TEXT PRIMARY KEY,
    authorization_id TEXT NOT NULL,
    visit_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    part INTEGER NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    size INTEGER NOT NULL,
    incomplete INTEGER NOT NULL,
    file TEXT NOT NULL,
    cover TEXT,
    UNIQUE (authorization_id, visit_id, kind, part)
)
"""


class MediaCapacityError(ValueError):
    """Retention byte or record limit would be exceeded."""


@dataclass(frozen=True, slots=True)
class MediaRecord:
    ref: str
    visit_id: str
    kind: str
    part: int
    started_at: float
    ended_at: float
    expires_at: float
    size: int
    incomplete: bool


def _record(row):
    return MediaRecord(
        row["ref"], row["visit_id"], row["kind"], row["part"], row["started_at"],
        row["ended_at"], row["expires_at"], row["size"], bool(row["incomplete"]),
    )


def _finite(number):
    if type(number) not in (int, float) or not math.isfinite(number):
        raise ValueError("expected a finite time in seconds")
    return number


def _regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode) or (os.name == "posix" and mode & 0o077):
        raise ValueError("media directory must be private")


def _sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _suffix(header, kind):
    if kind == "video" and len(header) >= 8 and header[4:8] == b"ftyp":
        return ".mp4"
    if kind == "image" and header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if kind == "image" and header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    raise ValueError("unsupported media format")


def _copy(source, target, name, kind, remaining):
    source = Path(source)
    if not _regular(source):
        raise ValueError("expected a regular media file")
    if os.name == "posix":
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        reader = os.fdopen(fd, "rb")
    else:
        reader = source.open("rb")
    with reader:
        info = os.fstat(reader.fileno())
        limit = _MAX_VIDEO if kind == "video" else _MAX_IMAGE
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError("invalid media size")
        if info.st_size > remaining:
            raise MediaCapacityError("media storage full")
        header = reader.read(12)
        path = target / (name + _suffix(header, kind))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        size = len(header)
        try:
            with os.fdopen(fd, "wb") as writer:
                writer.write(header)
                while chunk := reader.read(128 * 1024):
                    size += len(chunk)
                    if size > info.st_size:
                        raise ValueError("source grew during copy")
                    writer.write(chunk)
                if size != info.st_size or os.fstat(reader.fileno()).st_mtime_ns != info.st_mtime_ns:
                    raise ValueError("source changed during copy")
                writer.flush()
                os.fsync(writer.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path, size


class MediaStore:
    """Store retention is bounded and every lookup checks a live platform grant.

    The authorization adapter receives (authorization_id, visit_id, operation).
    Its answer must be the boolean True to permit a read or write.
    """

    def __init__(
        self, root, *, authorize, max_bytes, retention_seconds,
        clock=time.time, monotonic=time.monotonic,
    ):
        if type(max_bytes) is not int or max_bytes <= 0 or _finite(retention_seconds) <= 0:
            raise ValueError("expected positive byte and retention limits")
        if not all(callable(value) for value in (authorize, clock, monotonic)):
            raise ValueError("expected platform authorization and clocks")
        root = Path(root).absolute()
        _private_directory(root)
        self._assets = root / "assets"
        _private_directory(self._assets)
        self._db = root / "media.sqlite3"
        if self._db.is_symlink() or (self._db.exists() and not _regular(self._db)):
            raise ValueError("expected a regular media index")
        self._authorize = authorize
        self._clock = clock
        self._monotonic = monotonic
        self._limit = max_bytes
        self._retention = retention_seconds
        with self._transaction() as db:
            db.execute(_SCHEMA)
        self.cleanup()

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self._db, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _allowed(self, authorization_id, visit_id, operation):
        return (
            all(isinstance(value, str) and 0 < len(value) <= 256 and "\x00" not in value
                for value in (authorization_id, visit_id))
            and self._authorize(authorization_id, visit_id, operation) is True
        )

    def cleanup(self):
        """Remove expired records and collect files left by interrupted writes."""
        with self._transaction() as db:
            removed = db.execute("DELETE FROM media WHERE expires_at <= ?", (_finite(self._clock()),))
            count = removed.rowcount
        with self._transaction() as db:
            live = set()
            for file, cover in db.execute("SELECT file, cover FROM media"):
                live.add(file)
                if cover:
                    live.add(cover)
            for path in self._assets.iterdir():
                if _ASSET_NAME.fullmatch(path.name) and path.name not in live:
                    path.unlink(missing_ok=True)
        return count

    def put_clip(self, authorization_id, clip, video, cover, *, expires_at=None):
        if not isinstance(clip, Clip) or not clip.video or cover is None:
            raise ValueError("expected a playable clip and its image cover")
        now = _finite(self._clock())
        offset = now - _finite(self._monotonic())
        return self._put(
            authorization_id, clip.visit_id, "video", clip.part,
            (offset + _finite(clip.start), offset + _finite(clip.end)), clip.incomplete,
            video, cover, expires_at,
        )

    def put_image(self, authorization_id, visit_id, path, *, part=1, captured_at=None, expires_at=None):
        at = _finite(self._clock() if captured_at is None else captured_at)
        return self._put(authorization_id, visit_id, "image", part, (at, at), False, path, None, expires_at)

    def _put(self, authorization_id, visit_id, kind, part, times, incomplete, path, cover, expires_at):
        if not self._allowed(authorization_id, visit_id, "write"):
            raise PermissionError("media write not authorized")
        if type(part) is not int or not 1 <= part <= 2**31 - 1 or times[1] < times[0]:
            raise ValueError("invalid media metadata")
        if expires_at is not None:
            expires_at = _finite(expires_at)
        self.cleanup()
        new_files = []
        try:
            with self._transaction() as db:
                now = _finite(self._clock())
                expiry = now + self._retention
                if expires_at is not None:
                    expiry = min(expiry, expires_at)
                if expiry <= now:
                    raise ValueError("media retention has expired")
                if not self._allowed(authorization_id, visit_id, "write"):
                    raise PermissionError("media write not authorized")
                prior = db.execute(
                    """SELECT * FROM media WHERE authorization_id = ? AND visit_id = ?
                       AND kind = ? AND part = ?""",
                    (authorization_id, visit_id, kind, part),
                ).fetchone()
                if prior is not None:
                    if prior["expires_at"] <= now or not self._available(prior):
                        raise ValueError("stored media unavailable")
                    if expiry < prior["expires_at"]:
                        db.execute("UPDATE media SET expires_at = ? WHERE ref = ?", (expiry, prior["ref"]))
                        prior = db.execute("SELECT * FROM media WHERE ref = ?", (prior["ref"],)).fetchone()
                    return _record(prior)
                rows, used = db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM media").fetchone()
                if rows >= _MAX_RECORDS:
                    raise MediaCapacityError("media record limit reached")
                ref = uuid4().hex
                file, size = _copy(path, self._assets, ref, kind, self._limit - used)
                new_files.append(file)
                cover_name = None
                if cover is not None:
                    image, cover_bytes = _copy(cover, self._assets, ref + "-cover", "image", self._limit - used - size)
                    new_files.append(image)
                    cover_name = image.name
                    size += cover_bytes
                _sync_directory(self._assets)
                if expiry <= _finite(self._clock()) or not self._allowed(authorization_id, visit_id, "write"):
                    raise PermissionError("media write authorization expired")
                db.execute(
                    "INSERT INTO media VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ref, authorization_id, visit_id, kind, part, *times, expiry, size,
                        int(bool(incomplete)), file.name, cover_name,
                    ),
                )
                return _record(db.execute("SELECT * FROM media WHERE ref = ?", (ref,)).fetchone())
        except BaseException:
            for item in new_files:
                item.unlink(missing_ok=True)
            raise

    def _available(self, row):
        names = (row["file"], row["cover"]) if row["kind"] == "video" else (row["file"],)
        return all(
            isinstance(name, str) and _ASSET_NAME.fullmatch(name) and _regular(self._assets / name)
            for name in names
        )

    def list(self, authorization_id, visit_id):
        with self._transaction() as db:
            if not self._allowed(authorization_id, visit_id, "read"):
                return ()
            rows = db.execute(
                """SELECT * FROM media WHERE authorization_id = ? AND visit_id = ? AND expires_at > ?
                   ORDER BY started_at, part, ref""",
                (authorization_id, visit_id, _finite(self._clock())),
            )
            return tuple(_record(row) for row in rows if self._available(row))

    def attachment(self, authorization_id, visit_id, ref):
        """Resolve a reference for a trusted platform consumer at the time of use."""
        if not isinstance(ref, str) or re.fullmatch(r"[a-f0-9]{32}", ref) is None:
            return None
        with self._transaction() as db:
            if not self._allowed(authorization_id, visit_id, "read"):
                return None
            row = db.execute(
                """SELECT * FROM media WHERE authorization_id = ? AND visit_id = ? AND ref = ?
                   AND expires_at > ?""",
                (authorization_id, visit_id, ref, _finite(self._clock())),
            ).fetchone()
            if row is None or not self._available(row):
                return None
            cover = self._assets / row["cover"] if row["cover"] else None
            return MediaAttachment(self._assets / row["file"], row["kind"], cover)
