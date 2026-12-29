"""Owner approval, atomic registration, durable evidence and immutable releases."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from threading import Lock
from time import sleep
from typing import Callable
from uuid import uuid4

from core.permissions import Permissions
from core.storage import json_value, session_reason, session_row
from evolution import generator
from evolution.packages import check_package, package_files, read_package
from evolution.validator import event_allowed, transform, validate
from evolution.workflow import clone, encode, execute, identifier, inspect_workflow, require, text


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS evolution_follows (
        task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        session_id TEXT UNIQUE NOT NULL REFERENCES sessions(session_id),
        stream_id TEXT NOT NULL REFERENCES sessions(session_id)
    )""",
    """CREATE TABLE IF NOT EXISTS evolution_candidates (
        id TEXT PRIMARY KEY, owner_text TEXT NOT NULL, model TEXT NOT NULL,
        scope TEXT NOT NULL, baseline TEXT NOT NULL, inventory TEXT NOT NULL,
        created REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL,
        name TEXT, level INTEGER, version TEXT, digest TEXT, bundle TEXT,
        capabilities TEXT, evidence TEXT, approval_at REAL, approval_event TEXT, approval_payload TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS evolution_choices (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id TEXT NOT NULL UNIQUE REFERENCES evolution_candidates(id),
        payload TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS evolution_versions (
        name TEXT NOT NULL, version TEXT NOT NULL, candidate_id TEXT NOT NULL
            REFERENCES evolution_candidates(id),
        previous TEXT, published REAL NOT NULL, PRIMARY KEY (name, version)
    )""",
    """CREATE TABLE IF NOT EXISTS evolution_changes (
        sequence INTEGER PRIMARY KEY, name TEXT NOT NULL, prior TEXT, selected TEXT,
        kind TEXT NOT NULL, at REAL NOT NULL, event TEXT
    )""",
)
_CANDIDATE_ID = re.compile(r"[0-9a-f]{32}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_PLATFORM_PATHS = {"core", "docs", "evolution", "native", "skills", "tests", "tools", "ui"}


@dataclass(frozen=True, slots=True)
class Candidate:
    candidate_id: str
    status: str
    model: str
    owner_text: str
    baseline: str
    expires_at: float
    name: str | None
    level: int | None
    version: str | None
    digest: str | None
    capabilities: frozenset[str]
    evidence: tuple
    bundle: dict | None
    granted_scope: frozenset[str]
    inventory: dict

    @property
    def approval_text(self):
        if self.status not in ("validated", "approved"):
            return None
        return f"批准 {self.name}@{self.version} {self.candidate_id} {self.digest} {self.baseline}"

    @property
    def approval_command(self):
        """Bind the mobile confirmation to the exact same immutable approval payload."""
        if self.approval_text is None:
            return None
        if self.level == 2 and "tests" in self.bundle:
            return None
        return f"批准上线 {self.name}@{self.version} {_digest(self.approval_text)[:24]}"


@dataclass(frozen=True, slots=True)
class Acceptance:
    name: str
    digest: str
    owner_text: str
    run_workflow: Callable
    run_transform: Callable


@dataclass(frozen=True, slots=True)
class Release:
    name: str
    version: str
    digest: str
    capabilities: frozenset[str]
    bundle: dict


def _candidate(row):
    return Candidate(
        row["id"], row["status"], row["model"], row["owner_text"], row["baseline"], row["expires"],
        row["name"], row["level"], row["version"], row["digest"],
        frozenset(json.loads(row["capabilities"] or "[]")), tuple(json.loads(row["evidence"] or "[]")),
        json.loads(row["bundle"]) if row["bundle"] is not None else None,
        frozenset(json.loads(row["scope"])), json.loads(row["inventory"]),
    )


def _lookup(db, candidate_id):
    if not isinstance(candidate_id, str) or not _CANDIDATE_ID.fullmatch(candidate_id):
        raise ValueError("invalid candidate ID")
    row = db.execute("SELECT * FROM evolution_candidates WHERE id = ?", (candidate_id,)).fetchone()
    if row is None:
        raise KeyError(candidate_id)
    return row


def _decision(db, candidate, command):
    """Only a previously offered L2 package can be selected by its chat number."""
    legacy = candidate.approval_command
    if not legacy:
        return None
    if command == legacy:
        return "上线"
    if command == legacy.replace("批准上线 ", "放弃 ", 1):
        return "删除"
    choice = re.fullmatch(r"(上线|删除)[ \t　]*([1-9][0-9]{0,18})", command)
    if not choice:
        return None
    row = db.execute("SELECT number FROM evolution_choices WHERE candidate_id=? AND payload=?",
                     (candidate.candidate_id, candidate.approval_text)).fetchone()
    return choice[1] if row and choice[2] == str(row[0]) else None


def _digest(encoded):
    return sha256(encoded.encode("utf-8")).hexdigest()


def _roots(runtime, quarantine):
    project = Path(__file__).resolve().parents[1]
    roots = tuple(Path(item).resolve() for item in (runtime, quarantine))
    for root in roots:
        require(root != project and not project.is_relative_to(root), "unsafe evolution root")
        require(
            not any(root.is_relative_to(project / folder) for folder in _PLATFORM_PATHS),
            "evolution roots must be separate from code and factory skills",
        )
    require(
        not any(a.is_relative_to(b) for a, b in (roots, roots[::-1])),
        "runtime and quarantine roots must be separate",
    )
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
    return roots


def _safe_child(root, name):
    path = root / name
    require(path.resolve() == path and not path.is_symlink(), "unsafe artifact path")
    return path


def _verify(folder, files):
    require({item.name for item in folder.iterdir()} == set(files), "artifact integrity check failed")
    for name, content in files.items():
        path = _safe_child(folder, name)
        expected = content.encode("utf-8")
        info = path.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_size == len(expected),
                "artifact integrity check failed")
        with path.open("rb") as stream:
            require(stream.read(len(expected) + 1) == expected, "artifact integrity check failed")


def _place(parent, name, files):
    folder = _safe_child(parent, name)
    if folder.exists():
        _verify(folder, files)
        return
    with TemporaryDirectory(prefix=".staging-", dir=parent) as scratch:
        staging = Path(scratch) / "artifact"
        staging.mkdir()
        for filename, value in files.items():
            (staging / filename).write_bytes(value.encode("utf-8"))
        # Windows may still hold a handle to a file just closed in the staging directory.
        for attempt in range(4):
            try:
                staging.rename(folder)
                break
            except OSError as error:
                if folder.exists():
                    break
                if getattr(error, "winerror", None) not in (5, 32) or attempt == 3:
                    raise
                sleep(0.03)
    _verify(folder, files)


def _artifacts(candidate):
    bundle = candidate.bundle
    if candidate.level == 2 and "tests" not in bundle:
        return package_files(bundle)
    capabilities = ", ".join(sorted(candidate.capabilities)) or "无"
    files = {
        "bundle.json": encode(bundle),
        "workflow.json": encode(bundle["workflow"]),
        "SKILL.md": (
            f"# {candidate.name}\n\n{bundle['description']}\n\n"
            f"- 层级 L{candidate.level}\n- 版本 {candidate.version}\n"
            f"- 权限 {capabilities}\n- 摘要 {candidate.digest}\n"
        ),
    }
    if candidate.level == 3:
        files["transform.py"] = bundle["source"]
        files["transform-tests.json"] = encode(bundle["transform_tests"])
    return files


class Evolution:
    def __init__(
        self, store, permissions, catalog, client, *, model, runtime_root, quarantine_root,
        approval_ttl=3600, independent_check=None,
    ):
        if not isinstance(permissions, Permissions) or permissions.store is not store:
            raise ValueError("evolution must use the same paired Permissions and Store")
        if client is not None and not callable(getattr(client, "complete_json", None)):
            raise TypeError("client must provide MAP-compatible complete_json")
        if type(approval_ttl) is not int or not 1 <= approval_ttl <= 86400:
            raise ValueError("invalid approval lifetime")
        self.store = store
        self.permissions = permissions
        self.catalog = catalog
        self.client = client
        self.model = text(model, 200, "model name")
        if independent_check is not None and not callable(independent_check):
            raise TypeError("independent acceptance must be callable")
        self.approval_ttl = approval_ttl
        self.independent_check = independent_check
        self.runtime_root, self.quarantine_root = _roots(runtime_root, quarantine_root)
        with store.transaction() as db:
            if not hasattr(store, "_evolution_generation"):
                store._evolution_generation = Lock()
                store._evolution_runtime = Lock()
            self._generation = store._evolution_generation
            self._runtime = store._evolution_runtime
            for statement in _SCHEMA:
                db.execute(statement)

    def _inventory(self, db):
        rows = db.execute(
            """SELECT k.*, c.bundle, c.digest FROM skills k
               LEFT JOIN evolution_versions v ON (k.name, k.version) = (v.name, v.version)
               LEFT JOIN evolution_candidates c ON v.candidate_id = c.id ORDER BY k.name"""
        )
        installed = []
        for row in rows:
            item = {"name": row["name"], "version": row["version"],
                    "capabilities": json.loads(row["capabilities"])}
            if row["bundle"] is not None:
                bundle = json.loads(row["bundle"])
                item.update(description=bundle["description"], level=bundle["level"],
                            provides=bundle.get("gap", {}).get("capability"), digest=row["digest"])
            installed.append(item)
        changes = db.execute("SELECT max(sequence) FROM evolution_changes").fetchone()[0]
        snapshot = {"language": 1, "skills": installed, "catalog": self.catalog.inventory(),
                    "revision": changes or 0}
        return snapshot, _digest(encode(snapshot))

    def get(self, candidate_id):
        with self.store.transaction() as db:
            return _candidate(_lookup(db, candidate_id))

    def generate(self, message, *, capabilities):
        """Claim a paired request and persist each effective proposal and verification result."""
        return self._propose(message, capabilities, None)

    def stage_skill(self, message, directory, *, capabilities, replaces=None):
        """Stage an L2 folder without model-authored tests. Never execute files on import."""
        if not self.permissions.accepts(message):
            raise PermissionError("paired owner required")
        return self._propose(message, capabilities, read_package(directory), replaces=replaces)

    def stage_l3(self, message, bundle, *, capabilities, replaces=None):
        """Stage an L3 candidate with restricted transform source and tests."""
        if not self.permissions.accepts(message):
            raise PermissionError("paired owner required")
        require(type(bundle) is dict and bundle.get("level") == 3, "expected a level 3 candidate")
        return self._propose(message, capabilities, bundle, replaces=replaces)

    def _propose(self, message, capabilities, package, *, replaces=None):
        if not self.permissions.accepts(message):
            raise PermissionError("paired owner required")
        if package is None and self.client is None:
            raise ValueError("model client unavailable")
        task = text(message.text, 2000, "owner request")
        scope = frozenset(identifier(item) for item in capabilities)
        is_l3 = package is not None and package.get("level") == 3
        if package is not None and not is_l3:
            used = check_package(package, self.catalog, scope)
        elif is_l3:
            require(identifier(package.get("name")) != "delivery", "factory skill cannot be replaced")
        if replaces is not None:
            require(replaces.approval_command and package["name"] == replaces.name,
                    "revision must target the pending skill")
        if not self._generation.acquire(blocking=False):
            raise RuntimeError("generation is busy")
        try:
            candidate_id = uuid4().hex
            with self.store.transaction() as db:
                inventory, baseline = self._inventory(db)
                installed = inventory["skills"]
                if package is not None and not is_l3:
                    require(all(item["name"] != package["name"] or item.get("level") == 2
                                for item in installed), "cannot replace non-L2 skills via a package")
                elif is_l3:
                    require(all(item["name"] != package["name"] or item.get("level") in (2, 3)
                                for item in installed), "cannot replace factory skills")
                known = self.catalog.capabilities | {cap for skill in installed for cap in skill["capabilities"]}
                require(scope <= known, "owner scope includes an unknown capability")
                now = self.store.clock()
                if not self.permissions._claim(db, message, now):
                    raise PermissionError("owner message has already been used")
                db.execute(
                    """INSERT INTO evolution_candidates
                       (id, owner_text, model, scope, baseline, inventory, created, expires, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'generating')""",
                    (candidate_id, task, self.model, encode(sorted(scope)), baseline,
                     encode(inventory), now, now + self.approval_ttl),
                )
            if package is None:
                status, result, used, evidence = generator.generate(
                    self.client, self.model, task, self.catalog, scope, installed,
                )
            elif is_l3:
                try:
                    _, used, checked = validate(package, self.catalog, scope, installed)
                    status, result = "validated", package
                    evidence = [{"source": "l3_author", "checked": checked}]
                except Exception as error:
                    status, result, used = "failed", None, None
                    evidence = [{"source": "l3_author", "error": str(error)[:240]}]
            else:
                status, result = "validated", package
                evidence = [{"source": "skill_package", "validation": "structure_and_scope", "self_tests": 0}]
            bundle = result if status == "validated" else None
            name = bundle["name"] if bundle is not None else result
            existing = next((item for item in installed if item["name"] == name), {})
            version = existing.get("version")
            encoded = encode(bundle) if bundle is not None else None
            digest = _digest(encoded) if encoded is not None else existing.get("digest")
            if bundle is not None:
                try:
                    files = package_files(package) if (package is not None and not is_l3) else {"bundle.json": encoded}
                    _place(self.quarantine_root, candidate_id, files)
                except (OSError, ValueError) as error:
                    status = "failed"
                    evidence.append({"quarantine_error": type(error).__name__})
            level = bundle["level"] if bundle is not None else existing.get("level", 1) if existing else None
            used = used if used is not None else existing.get("capabilities", ())
            with self.store.transaction() as db:
                if replaces is not None and status == "validated":
                    # The owner can discard or publish the original while the model is working.
                    parent = _candidate(_lookup(db, replaces.candidate_id))
                    _, current = self._inventory(db)
                    if (parent.approval_text != replaces.approval_text or parent.baseline != current
                            or self.store.clock() >= parent.expires_at):
                        status = "stale"
                    else:
                        db.execute("UPDATE evolution_candidates SET status='superseded' WHERE id=?",
                                   (parent.candidate_id,))
                        evidence.append({"replaces": parent.candidate_id})
                if bundle is not None:
                    previous = db.execute(
                        "SELECT max(CAST(version AS INTEGER)) FROM evolution_versions WHERE name = ?",
                        (name,),
                    ).fetchone()[0]
                    version = str((previous or 0) + 1)
                db.execute(
                    """UPDATE evolution_candidates
                       SET status = ?, name = ?, level = ?, version = ?, digest = ?, bundle = ?,
                           capabilities = ?, evidence = ? WHERE id = ?""",
                    (status, name, level, version, digest, encoded,
                     encode(sorted(used or ())), json_value(evidence), candidate_id),
                )
                return _candidate(_lookup(db, candidate_id))
        finally:
            self._generation.release()

    def _check_pending(self, db, candidate, status):
        _, baseline = self._inventory(db)
        require(candidate.status == status, f"candidate must be {status}")
        require(self.store.clock() < candidate.expires_at, "candidate expired")
        require(candidate.baseline == baseline, "candidate approval baseline changed")

    def choice_number(self, candidate, *, issue=False):
        """Only issue a number when showing the draft. Never reuse a discarded number."""
        require(candidate.approval_command is not None, "not a pending package")
        with self.store.transaction() as db:
            row = db.execute("SELECT number, payload FROM evolution_choices WHERE candidate_id=?",
                             (candidate.candidate_id,)).fetchone()
            if row:
                require(row["payload"] == candidate.approval_text, "approval binding changed")
                return row["number"]
            if not issue:
                return None
            return db.execute("INSERT INTO evolution_choices(candidate_id,payload) VALUES (?,?)",
                              (candidate.candidate_id, candidate.approval_text)).lastrowid

    def decision(self, candidate, message):
        with self.store.transaction() as db:
            return _decision(db, candidate, message.text.strip())

    def approve(self, message, candidate_id):
        if not self.permissions.accepts(message):
            raise PermissionError("paired owner required")
        with self.store.transaction() as db:
            candidate = _candidate(_lookup(db, candidate_id))
            self._check_pending(db, candidate, "validated")
            command = message.text.strip()
            if command != candidate.approval_text and _decision(db, candidate, command) != "上线":
                raise PermissionError("approval must name the candidate, version, digest and baseline")
        self._acceptance(candidate, "approve")
        with self.store.transaction() as db:
            current = _candidate(_lookup(db, candidate_id))
            self._check_pending(db, current, "validated")
            require(current.approval_text == candidate.approval_text, "candidate changed during approval")
            if not self.permissions._claim(db, message, self.store.clock()):
                raise PermissionError("owner message has already been used")
            db.execute(
                """UPDATE evolution_candidates SET status = 'approved', approval_at = ?,
                   approval_event = ?, approval_payload = ? WHERE id = ?""",
                (self.store.clock(), message.message_id, candidate.approval_text, candidate_id),
            )
            return _candidate(_lookup(db, candidate_id))

    def reject(self, message, candidate_id):
        """Discard a pending version without changing any installed release."""
        if not self.permissions.accepts(message):
            raise PermissionError("paired owner required")
        with self.store.transaction() as db:
            candidate = _candidate(_lookup(db, candidate_id))
            require(candidate.status in ("validated", "approved"), "not a pending package")
            self._check_pending(db, candidate, candidate.status)
            if (_decision(db, candidate, message.text.strip()) != "删除"
                    or not self.permissions._claim(db, message, self.store.clock())):
                raise PermissionError("rejection must reference the pending version")
            db.execute("UPDATE evolution_candidates SET status = 'rejected' WHERE id = ?", (candidate_id,))

    def _acceptance(self, candidate, phase):
        if candidate.level != 3:
            return
        require(candidate.digest == _digest(encode(candidate.bundle)), "candidate digest changed")
        workflow = candidate.bundle["workflow"]
        pure_source = candidate.bundle["source"]
        known_workflow = {encode(case["input"]) for case in candidate.bundle["tests"]}
        known_transform = {encode(case["input"]) for case in candidate.bundle["transform_tests"]}
        attempts = 0
        hidden = 0

        def count():
            nonlocal attempts
            attempts += 1
            require(attempts <= 8, "independent acceptance probe budget exceeded")

        def run_workflow(data, state, fake_tool):
            nonlocal hidden
            count()
            require(type(state) is dict and callable(fake_tool), "invalid independent replay")
            require(event_allowed(workflow, data), "independent event is not subscribed")
            computed = False

            def compute(value):
                nonlocal computed
                result = transform(pure_source, value)
                computed = True
                return result

            result = execute(workflow, data, state, fake_tool, compute)
            hidden += computed and encode(data) not in known_workflow
            return result

        def run_transform(data):
            nonlocal hidden
            count()
            result = transform(pure_source, data)
            hidden += encode(data) not in known_transform
            return result

        passed = False
        if self.independent_check is not None:
            try:
                probe = Acceptance(candidate.name, candidate.digest, candidate.owner_text,
                                   run_workflow, run_transform)
                passed = self.independent_check(probe) is True and hidden > 0 and attempts <= 8
            except Exception:
                passed = False
        record = {
            "digest": candidate.digest, "phase": phase, "passed": passed, "hidden_probes": hidden,
        }
        with self.store.transaction() as db:
            current = _candidate(_lookup(db, candidate.candidate_id))
            if current.digest == candidate.digest and current.status == candidate.status:
                attempts_log = tuple(entry for entry in current.evidence if "independent" not in entry)
                history = tuple(entry for entry in current.evidence if "independent" in entry)
                evidence = (*attempts_log, *history[-5:], {"independent": record})
                db.execute(
                    "UPDATE evolution_candidates SET evidence = ? WHERE id = ?",
                    (json_value(evidence), candidate.candidate_id),
                )
        require(self.independent_check is not None, "L3 requires independent platform acceptance")
        require(passed, "L3 failed independent platform acceptance")

    def _check_contracts(self, candidate):
        workflow = candidate.bundle["workflow"]
        approved = candidate.inventory["catalog"]
        current = self.catalog.inventory()
        by_name = [{tool["name"]: tool for tool in catalog["tools"]} for catalog in (approved, current)]
        steps = list(workflow["steps"])
        while steps:
            step = steps.pop()
            if step["op"] == "if":
                steps.extend(step["then"])
                steps.extend(step.get("else", ()))
            elif step["op"] == "tool":
                name = step["name"]
                before, now = (definitions.get(name) for definitions in by_name)
                require(before is not None and before == now, "approved tool contract changed")
                require(now["capability"] == "notify" or name in self.catalog.handlers,
                        "approved tool has no runtime handler")
        for name in workflow["events"]:
            require(name in current["events"] and approved["events"][name] == current["events"][name],
                    "approved event contract changed")

    def _health(self, candidate, *, staged):
        encoded = encode(candidate.bundle)
        require(candidate.digest == _digest(encoded), "candidate digest changed")
        package = candidate.level == 2 and "tests" not in candidate.bundle
        if staged:
            files = _artifacts(candidate) if package else {"bundle.json": encoded}
            _verify(_safe_child(self.quarantine_root, candidate.candidate_id), files)
        self._check_contracts(candidate)
        if package:
            used = check_package(candidate.bundle, self.catalog, candidate.granted_scope)
            require(used == candidate.capabilities, "candidate capabilities changed")
            return {"validation": "structure_and_scope", "self_tests": 0}
        with self.store.transaction() as db:
            inventory, _ = self._inventory(db)
        _, used, report = validate(candidate.bundle, self.catalog, candidate.capabilities, inventory["skills"])
        require(used == candidate.capabilities, "candidate capabilities changed")
        return report

    @contextmanager
    def _boundary(self):
        require(self._runtime.acquire(blocking=False), "workflow busy; retry between events")
        try:
            yield
        finally:
            self._runtime.release()

    def publish(self, candidate_id):
        with self.store.transaction() as db:
            row = _lookup(db, candidate_id)
            candidate = _candidate(row)
            if candidate.status != "published":
                self._check_pending(db, candidate, "approved")
                require(row["approval_payload"] == candidate.approval_text, "approval binding changed")
        if candidate.status == "published":
            active = self.load(candidate.name)
            require(active.version == candidate.version, "published candidate is no longer active")
            return active

        try:
            report = self._health(candidate, staged=True)
            self._acceptance(candidate, "publish")
            files = _artifacts(candidate)
            with self._boundary(), self.store.transaction() as db:
                row = _lookup(db, candidate_id)
                current = _candidate(row)
                self._check_pending(db, current, "approved")
                require(row["approval_payload"] == current.approval_text == candidate.approval_text,
                        "approved candidate changed during health check")
                prior = self._active(db, candidate.name)
                self._retire(db, candidate.name, candidate)
                skill_dir = _safe_child(self.runtime_root, candidate.name)
                skill_dir.mkdir(exist_ok=True)
                version_dir = _safe_child(skill_dir, candidate.version)
                version_dir.mkdir(exist_ok=True)
                _place(version_dir, candidate.digest, files)
                db.execute(
                    "INSERT INTO evolution_versions VALUES (?, ?, ?, ?, ?)",
                    (candidate.name, candidate.version, candidate_id, prior, self.store.clock()),
                )
                self._activate(db, candidate.name, candidate.version, candidate.capabilities)
                evidence = (*current.evidence, {"health": report})
                db.execute(
                    "UPDATE evolution_candidates SET status = 'published', evidence = ? WHERE id = ?",
                    (json_value(evidence), candidate_id),
                )
                self._record(db, candidate.name, prior, candidate.version, "publish", None)
        except (OSError, ValueError) as error:
            with self.store.transaction() as db:
                current = _candidate(_lookup(db, candidate_id))
                if current.status == "approved":
                    evidence = [entry for entry in current.evidence if "publish_error" not in entry]
                    evidence.append({"publish_error": type(error).__name__})
                    db.execute("UPDATE evolution_candidates SET evidence = ? WHERE id = ?",
                               (json_value(evidence), candidate_id))
            raise
        return Release(candidate.name, candidate.version, candidate.digest,
                       candidate.capabilities, candidate.bundle)

    @staticmethod
    def _active(db, name):
        row = db.execute("SELECT version FROM skills WHERE name = ?", (name,)).fetchone()
        return row["version"] if row else None

    @staticmethod
    def _activate(db, name, version, capabilities):
        if version is None:
            db.execute("DELETE FROM skills WHERE name = ?", (name,))
        else:
            db.execute(
                """INSERT INTO skills VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE
                   SET version = excluded.version, capabilities = excluded.capabilities""",
                (name, version, json_value(sorted(capabilities))),
            )

    def _record(self, db, name, prior, selected, kind, event):
        db.execute(
            "INSERT INTO evolution_changes (name, prior, selected, kind, at, event) VALUES (?, ?, ?, ?, ?, ?)",
            (name, prior, selected, kind, self.store.clock(), event),
        )

    def _retire(self, db, name, replacement, *, rollback=False):
        sessions = """SELECT s.session_id FROM sessions s JOIN task_revisions r
                      ON (s.task_id, s.task_version) = (r.task_id, r.version) WHERE r.skill = ?"""
        active = db.execute(
            f"""SELECT 1 FROM actions WHERE status = 'in_progress' AND session_id IN ({sessions})
                UNION ALL SELECT 1 FROM outbox WHERE status = 'sending' AND session_id IN ({sessions})""",
            (name, name),
        ).fetchone()
        require(active is None, "skill has in-flight effects; retry at a session boundary")
        # Capture only explicitly followed, currently authorized subscriptions.
        followers = db.execute(
            f"SELECT * FROM evolution_follows WHERE session_id IN ({sessions})", (name,)
        ).fetchall()
        renew = []
        now = self.store.clock()
        for link in followers:
            row = session_row(db, link["session_id"])
            if replacement is None or session_reason(row, now) is not None:
                continue
            if not replacement.capabilities <= set(json.loads(row["capabilities"])):
                if rollback:
                    continue
                raise PermissionError("active task lacks replacement capabilities")
            renew.append((link, row["task_version"]))
        db.execute(f"DELETE FROM evolution_follows WHERE session_id IN ({sessions})", (name,))
        db.execute(f"UPDATE sessions SET closed = 1 WHERE session_id IN ({sessions})", (name,))
        db.execute(f"DELETE FROM foreground WHERE session_id IN ({sessions})", (name,))
        db.execute(
            f"""UPDATE outbox SET status = 'cancelled', retry_at = NULL, reason = 'superseded_skill'
                WHERE status IN ('pending', 'retry', 'held') AND session_id IN ({sessions})""",
            (name,),
        )
        for link, version in renew:
            sid = uuid4().hex
            db.execute(
                """INSERT INTO sessions (session_id, task_id, task_version, skill_version, events)
                   VALUES (?, ?, ?, ?, ?)""",
                (sid, link["task_id"], version, replacement.version,
                 encode(replacement.bundle["workflow"]["events"])),
            )
            db.execute("INSERT INTO evolution_follows VALUES (?, ?, ?)",
                       (link["task_id"], sid, link["stream_id"]))

    def _published(self, db, name, version):
        row = db.execute(
            """SELECT c.*, v.previous FROM evolution_versions v
               JOIN evolution_candidates c ON c.id = v.candidate_id
               WHERE v.name = ? AND v.version = ? AND c.status = 'published'""",
            (name, version),
        ).fetchone()
        if row is None:
            raise KeyError(name)
        return _candidate(row), row["previous"]

    def _verify_release(self, candidate):
        require(_DIGEST.fullmatch(candidate.digest or "") and candidate.version.isdecimal(),
                "invalid installed release identity")
        skill = _safe_child(self.runtime_root, identifier(candidate.name))
        version_dir = _safe_child(skill, candidate.version)
        folder = _safe_child(version_dir, candidate.digest)
        require(candidate.digest == _digest(encode(candidate.bundle)), "installed bundle digest changed")
        _verify(folder, _artifacts(candidate))
        used = inspect_workflow(candidate.bundle["workflow"], self.catalog, candidate.level)
        require(used == candidate.capabilities, "installed permissions changed")
        self._check_contracts(candidate)
        return Release(candidate.name, candidate.version, candidate.digest, used, clone(candidate.bundle))

    def load(self, name):
        identifier(name)
        with self.store.transaction() as db:
            version = self._active(db, name)
            candidate, _ = self._published(db, name, version)
            registered = db.execute("SELECT capabilities FROM skills WHERE name = ?", (name,)).fetchone()
            require(frozenset(json.loads(registered["capabilities"])) == candidate.capabilities,
                    "active registration capabilities changed")
        return self._verify_release(candidate)

    def rollback(self, message, name):
        """Restore the directly preceding approved release, or deactivate the first one."""
        if not self.permissions.accepts(message) or message.text.strip() != f"回滚 {name}":
            raise PermissionError("paired owner must request this rollback")
        identifier(name)
        with self.store.transaction() as db:
            version = self._active(db, name)
            _, previous = self._published(db, name, version)
            target = self._published(db, name, previous)[0] if previous else None
        if target is not None:
            self._health(target, staged=False)
            self._verify_release(target)
            self._acceptance(target, "rollback")
        with self._boundary(), self.store.transaction() as db:
            require(self._active(db, name) == version, "active version changed during rollback")
            if not self.permissions._claim(db, message, self.store.clock()):
                raise PermissionError("owner message has already been used")
            self._retire(db, name, target, rollback=True)
            self._activate(db, name, previous, target.capabilities if target else frozenset())
            self._record(db, name, version, previous, "rollback", message.message_id)
        return self.load(name) if previous else None
