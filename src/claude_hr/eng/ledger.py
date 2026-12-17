"""The local ledger of the engineering workflow: one SQLite file per clone, shared by every worktree of the clone.

It lives at <git-common-dir>/claude-hr-eng/ledger.sqlite3 (folder 0o700, file 0o600 where the OS has modes; a symlinked
folder or file is refused) and holds work items with their criteria and revision history, events, durable checkpoints
(head, compact manifest, fingerprint, next step), check records, file claims, failed hypotheses, delivery facts, observed
models, the synchronization queue and session attachments. Writes run in BEGIN IMMEDIATE transactions with foreign keys
on, so a refused call leaves no partial row. The schema version is in the `meta` table and only migrates forward: a newer
ledger is refused. A ledger is never shared (docs/ENGINEERING.md section 4: state.json is the shared form); it keeps at most
a 600-character output tail per check, and that tail is never exported.

Evidence currency (section 2) is implemented once, in the pure function `current_state`, which the checks module reuses: a
check is current iff it passed, on the fingerprint of the work tree now, against the current criterion text, the current
recipe file (recipe checks), the same artifact bytes (when it names one), and nobody invalidated it. Plan and work-item
revisions do not matter by themselves.

A work item belongs to one work tree of the clone, named by its label ("." for the main one, else the linked worktree's
name, see gitx.worktree_label); an item whose tree is not this one is not "here". Imported items of another tree have the
tree "".

Errors are EngError with codes: not-a-repo, no-ledger, ledger-symlink, ledger-too-new, ledger-corrupt, ledger-busy,
bad-id, duplicate-id, unknown-work, bad-state, open-child, other-clone, no-criteria, bad-criterion, unknown-criterion,
empty, CLAIM_CONFLICT, unknown-sync. Hooks open the ledger with busy_ms=800 and treat any EngError as "skip the write".

Public entry points: Ledger, current_state, criterion_sha, normalize_criteria, globs_overlap, LEDGER_DIR, TAIL_LIMIT.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import fingerprint as fp
from . import gitx
from .errors import EngError
from .model import (
    AUTO_OBJECTIVE,
    CHECK_KINDS,
    DELIVERY_STAGES,
    OPEN_STATES,
    OUTCOMES,
    REQ_ID,
    SCHEMA_VERSION,
    WORK_ID,
    WORK_STATES,
    CheckRecord,
    Criterion,
    short,
)
from .pending import pending_path

LEDGER_DIR = "claude-hr-eng"
LEDGER_FILE = "ledger.sqlite3"
LEDGER_SCHEMA = SCHEMA_VERSION
NOTE_LIMIT = 400
TAIL_LIMIT = 600
DATA_LIMIT = 16 * 1024
PAYLOAD_LIMIT = 64 * 1024
CHANGED_LIMIT = 200
DECISIONS_KEPT = 20  # plan decisions kept in a checkpoint event, and listed by a reconcile
PENDING_TTL = (
    1800  # seconds a pending session attachment (set_pending_attach) waits for the next hook
)
CLAIM_STALE = 60  # seconds after which the claimed note of a hook that did not finish is put back
USED_CLAIMS_KEY = (
    "pending.used"  # meta: the nonces of the last USED_CLAIMS_KEPT claims whose attach committed
)
USED_CLAIMS_KEPT = 20
_KIND = re.compile(r"[a-z][a-z0-9_.-]{0,39}\Z")
_CRIT_KEY = re.compile(r"C[1-9][0-9]{0,3}\Z")
_RUN_ID = re.compile(r"[0-9]{14}-[0-9a-f]{6}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}\Z")
_WILD = re.compile(r"[*?\[]")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work(
    id TEXT PRIMARY KEY, parent TEXT REFERENCES work(id), objective TEXT NOT NULL, tree TEXT NOT NULL,
    state TEXT NOT NULL, revision INTEGER NOT NULL, criteria TEXT NOT NULL, next_step TEXT NOT NULL,
    plan TEXT NOT NULL DEFAULT '', issue TEXT NOT NULL DEFAULT '', pr TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, updated INTEGER NOT NULL,
    start_head TEXT NOT NULL DEFAULT '', start_files TEXT NOT NULL DEFAULT '{}',
    start_truncated INTEGER NOT NULL DEFAULT 0, start_fingerprint TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'local'
);
CREATE INDEX IF NOT EXISTS work_parent ON work(parent);
CREATE TABLE IF NOT EXISTS revisions(
    work TEXT NOT NULL REFERENCES work(id), revision INTEGER NOT NULL, at INTEGER NOT NULL,
    reason TEXT NOT NULL, criteria TEXT NOT NULL, PRIMARY KEY(work, revision)
);
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), at INTEGER NOT NULL,
    kind TEXT NOT NULL, note TEXT NOT NULL, data TEXT
);
CREATE INDEX IF NOT EXISTS events_work ON events(work, kind, seq);
CREATE TABLE IF NOT EXISTS checkpoints(
    id INTEGER PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), at INTEGER NOT NULL,
    head TEXT NOT NULL, fingerprint TEXT NOT NULL, files TEXT NOT NULL, truncated INTEGER NOT NULL,
    next_step TEXT NOT NULL, note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports(
    id INTEGER PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), at INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checks(
    seq INTEGER PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), criterion TEXT NOT NULL,
    name TEXT NOT NULL, kind TEXT NOT NULL, argv TEXT NOT NULL, outcome TEXT NOT NULL, exit_code INTEGER,
    started INTEGER NOT NULL, finished INTEGER NOT NULL, fingerprint TEXT NOT NULL,
    plan_revision INTEGER NOT NULL, criterion_sha TEXT NOT NULL, recipe_sha256 TEXT NOT NULL,
    artifact_path TEXT NOT NULL, artifact_sha256 TEXT NOT NULL, run_id TEXT NOT NULL,
    invalidated TEXT NOT NULL, source TEXT NOT NULL, tail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS checks_work ON checks(work, criterion, name, seq);
CREATE TABLE IF NOT EXISTS claims(
    id INTEGER PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), owner TEXT NOT NULL,
    glob TEXT NOT NULL, at INTEGER NOT NULL, released INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS delivery(
    work TEXT NOT NULL REFERENCES work(id), stage TEXT NOT NULL, state TEXT NOT NULL, ref TEXT NOT NULL,
    source TEXT NOT NULL, detail TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(work, stage)
);
CREATE TABLE IF NOT EXISTS models(
    seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, role TEXT NOT NULL, requested TEXT NOT NULL,
    resolved TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_queue(
    key TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES work(id), op TEXT NOT NULL, payload TEXT NOT NULL,
    base_revision INTEGER NOT NULL, state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
    remote_ref TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_links(work TEXT PRIMARY KEY REFERENCES work(id), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
    session_id TEXT NOT NULL, work TEXT NOT NULL REFERENCES work(id), source TEXT NOT NULL,
    at INTEGER NOT NULL, PRIMARY KEY(session_id, work)
);
"""
# version -> statements that bring a ledger of version-1 up to it (forward only)
_MIGRATIONS: dict[int, list[str]] = {}
SYNC_STATES = ("pending", "done", "failed", "conflict")


# ---- pure helpers -----------------------------------------------------------------------------------------------------
def _now() -> int:
    return int(time.time())


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def criterion_sha(text: str) -> str:
    """sha256 of a criterion's text with whitespace runs collapsed: what a check records and currency compares."""
    return _sha256(" ".join(str(text).split()).encode("utf-8"))


def _checked_id(value: Any) -> str:
    if not isinstance(value, str) or not WORK_ID.match(value):
        raise EngError(
            f"work ID must be 1-64 letters, digits, dots, dashes or underscores: {str(value)[:70]!r}",
            code="bad-id",
        )
    return value


_CTL = "claude-hr-ctl"
# device names Windows reserves in every folder, with or without an extension (nul, nul.txt, COM1.log), any case
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.IGNORECASE)


def _reserved_name(work_id: str) -> bool:
    """True for a work ID that Windows cannot use as a folder name (each run's out/<work id>/ folder): a reserved
    device name, or a name ending in a dot (Windows drops it, so `a.` would be the folder `a`)."""
    return bool(_RESERVED.match(work_id)) or work_id.endswith(".")


def _usable_id(value: Any) -> str:
    """_checked_id plus the names Windows refuses as a folder: a new work ID must work on every clone of the repository."""
    work_id = _checked_id(value)
    if _reserved_name(work_id):
        raise EngError(
            f"work ID {work_id!r} cannot be used: Windows reserves it as a device name or drops its trailing dot",
            code="bad-id",
            hint="pick another ID (not CON, PRN, AUX, NUL, COM1-9 or LPT1-9, and not ending in a dot)",
        )
    return work_id


def _nonempty(text: Any, what: str) -> str:
    value = " ".join(str(text or "").split())
    if not value:
        raise EngError(f"supply a non-empty {what}", code="empty")
    return value


def normalize_criteria(criteria) -> list[dict[str, str]]:
    """Criterion dicts (key, text, req, kind) from Criterion objects, dicts or plain strings. Keys default to C1..Cn in
    order; given keys must be C<n> and unique. Raises EngError no-criteria / bad-criterion."""
    items = list(criteria or [])
    if not items:
        raise EngError(
            "at least one observable acceptance criterion is required", code="no-criteria"
        )
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(items, 1):
        if isinstance(item, Criterion):
            raw = item.to_dict()
        elif isinstance(item, dict):
            raw = dict(item)
        elif isinstance(item, str):
            raw = {"text": item}
        else:
            raise EngError(f"criterion {index} is not text", code="bad-criterion")
        key = str(raw.get("key") or f"C{index}")
        text = " ".join(str(raw.get("text") or "").split())
        req = str(raw.get("req") or "")
        kind = str(raw.get("kind") or "acceptance")
        if not _CRIT_KEY.match(key) or key in seen:
            raise EngError(f"criterion key {key[:20]!r} is not a unique C<n>", code="bad-criterion")
        if not text:
            raise EngError(f"criterion {key} has no text", code="bad-criterion")
        if req and not REQ_ID.match(req):
            raise EngError(f"criterion {key}: {req[:20]!r} is not a plan ID", code="bad-criterion")
        if kind not in CHECK_KINDS:
            raise EngError(f"criterion {key}: unknown kind {kind[:20]!r}", code="bad-criterion")
        seen.add(key)
        out.append({"key": key, "text": text, "req": req, "kind": kind})
    return out


def _prefix(glob: str) -> list[str]:
    parts: list[str] = []
    for part in glob.replace("\\", "/").strip("/").split("/"):
        if _WILD.search(part):
            break
        if part and part != ".":
            parts.append(part)
    return parts


def globs_overlap(a: str, b: str) -> bool:
    """Two claim globs overlap when the literal prefix of one (the components before its first wildcard) is a prefix of
    the other's."""
    pa, pb = _prefix(a), _prefix(b)
    n = min(len(pa), len(pb))
    return pa[:n] == pb[:n]


def current_state(
    check_row: dict,
    *,
    fingerprint_now: str | None,
    criterion_sha_now: str | None,
    recipe_sha_now: str | None,
    artifact_sha_now: str | None,
) -> tuple[bool, str]:
    """(current, why_stale) for one check record (docs/ENGINEERING.md section 2). Pure: the caller supplies what is true
    now. None means "not known here" and makes the check stale with that reason; plan and work revisions are ignored."""
    row = check_row
    if row.get("source", "executed") != "executed":
        return False, "imported from another clone: run it here"
    if row.get("invalidated"):
        return False, "invalidated: " + short(row["invalidated"], 200)
    if row.get("outcome") != "passed":
        return False, f"outcome {row.get('outcome') or 'unknown'}"
    if fingerprint_now is None:
        return False, "the work tree is not available here to compare"
    if row.get("fingerprint") != fingerprint_now:
        return False, "the work tree changed since it ran"
    if row.get("criterion"):
        if criterion_sha_now is None:
            return False, "the criterion no longer exists"
        if row.get("criterion_sha") != criterion_sha_now:
            return False, "the criterion text changed"
    if row.get("name") and not row.get("criterion"):
        if recipe_sha_now is None:
            return False, "the recipe file is not available"
        if (row.get("recipe_sha256") or "") != recipe_sha_now:
            return False, "the recipe changed since it ran"
    if row.get("artifact_path"):
        if not artifact_sha_now:
            return False, "the artifact is missing"
        if artifact_sha_now != row.get("artifact_sha256"):
            return False, "the artifact changed since it ran"
    return True, ""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _bounded(data: Any, limit: int = DATA_LIMIT) -> str | None:
    if data is None:
        return None
    text = _dumps(data)
    size = len(text.encode("utf-8"))
    if size > limit:
        return _dumps({"truncated": True, "bytes": size})
    return text


def _short_str(value: Any, limit: int = 128) -> str:
    return short(str(value or ""), limit)


# ---- reading an imported state.json (committed, so possibly hostile) -----------------------------------------------------
_COMMIT_ID = re.compile(r"[0-9a-f]{7,64}\Z")
_INT_TEXT = re.compile(r"-?[0-9]{1,18}\Z")
_INT_LIMIT = 1 << 62


def _bad_import(what: str) -> EngError:
    return EngError(f"{what} has the wrong type", code="state-invalid")


def _imp_int(value: Any, what: str, default: int = 0) -> int:
    """A whole number from imported JSON: an int, an integral finite float or a decimal string; None/""/0 mean
    `default`. Anything else (Infinity, "x", a list, a bool) is EngError "state-invalid", never a ValueError."""
    if (
        value is None
        or value == ""
        or (isinstance(value, int) and not isinstance(value, bool) and value == 0)
    ):
        return default
    if isinstance(value, bool):
        raise _bad_import(what)
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")) or not value.is_integer():
            raise _bad_import(what)
        number = int(value)
    elif isinstance(value, str) and _INT_TEXT.match(value.strip()):
        number = int(value.strip())
    else:
        raise _bad_import(what)
    if not -_INT_LIMIT < number < _INT_LIMIT:
        raise _bad_import(what)
    return number or default


def _imp_dict(value: Any, what: str) -> dict:
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise _bad_import(what)
    return value


def _imp_list(value: Any, what: str, *, of_dicts: bool = True) -> list:
    if value is None or value == "":
        return []
    if not isinstance(value, list) or (of_dicts and not all(isinstance(v, dict) for v in value)):
        raise _bad_import(what)
    return value


def _imp_head(value: Any) -> str:
    """A checkpoint head only when it is a commit id: it later reaches `git ls-tree` and `git diff`."""
    text = str(value or "").strip().lower()
    return text if _COMMIT_ID.match(text) else ""


# ---- the ledger -------------------------------------------------------------------------------------------------------
class Ledger:
    """The ledger of the clone containing `cwd`. Open with `Ledger.open`; use as a context manager or call close()."""

    def __init__(self, conn, *, top: Path, common: Path, path: Path, tree_label: str) -> None:
        self._conn = conn
        self.top = top
        self.common = common
        self.path = path
        self.tree_label = tree_label
        self._depth = 0
        self._snap_cache: dict[str, Any] = {}

    # -- opening ------------------------------------------------------------------------------------------------------
    @classmethod
    def open(cls, cwd: Path | str, *, create: bool = False, busy_ms: int = 5000) -> Ledger:
        """Open (or with create=True make) the ledger of the clone containing `cwd`. EngError "no-ledger" when the clone
        has none and create is False."""
        import sqlite3

        top = gitx.toplevel(cwd)
        common = gitx.common_dir(top)
        label = gitx.worktree_label(top)
        folder = common / LEDGER_DIR
        path = folder / LEDGER_FILE
        if _is_link(folder) or _is_link(path):
            raise EngError("the ledger folder or file is a symbolic link", code="ledger-symlink")
        if not path.is_file():
            if not create:
                raise EngError(
                    "no engineering ledger in this clone",
                    code="no-ledger",
                    hint="start with `claude-hr-ctl eng work new` or `eng recover`",
                )
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if _is_link(folder):
                raise EngError("the ledger folder is a symbolic link", code="ledger-symlink")
            if os.name != "nt":
                os.chmod(folder, 0o700)
        try:
            conn = sqlite3.connect(
                str(path), timeout=max(busy_ms, 0) / 1000.0, isolation_level=None
            )
        except sqlite3.Error as exc:
            raise EngError(f"cannot open the ledger: {exc}", code="ledger-corrupt") from None
        try:
            if os.name != "nt":
                os.chmod(path, 0o600)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(max(busy_ms, 0))}")
            conn.execute("PRAGMA foreign_keys = ON")
            ledger = cls(conn, top=top, common=common, path=path, tree_label=label)
            ledger._ensure_schema()
        except BaseException as exc:
            conn.close()
            if isinstance(exc, sqlite3.DatabaseError):
                raise ledger_error(exc) from None
            raise
        return ledger

    def _ensure_schema(self) -> None:
        version = self._meta_version()
        if version is not None and version > LEDGER_SCHEMA:
            raise EngError(
                f"this ledger has schema {version}, newer than this claude-hr understands ({LEDGER_SCHEMA})",
                code="ledger-too-new",
                hint="upgrade claude-hr",
            )
        if version == LEDGER_SCHEMA:
            return
        with self.tx():
            version = self._meta_version()
            if version is None:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        self._conn.execute(statement)
                import uuid

                self._set_meta("schema_version", str(LEDGER_SCHEMA))
                self._set_meta("clone_id", uuid.uuid4().hex)
                self._set_meta("created", str(_now()))
                return
            if version > LEDGER_SCHEMA:
                raise EngError("the ledger is newer than this claude-hr", code="ledger-too-new")
            while version < LEDGER_SCHEMA:
                version += 1
                for statement in _MIGRATIONS.get(version, []):
                    self._conn.execute(statement)
                self._set_meta("schema_version", str(version))

    def _meta_version(self) -> int | None:
        try:
            row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except Exception as exc:  # noqa: BLE001 - a missing meta table means a new ledger
            if "no such table" in str(exc):
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                return None
            raise
        if row is None:
            return None
        try:
            return int(row[0])
        except ValueError:
            raise EngError(
                "the ledger's schema version is unreadable", code="ledger-corrupt"
            ) from None

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001 - closing twice is fine
            pass

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def tx(self):
        """A write transaction (BEGIN IMMEDIATE). Nested calls join the outer one; any exception rolls everything back."""
        if self._depth:
            self._depth += 1
            try:
                yield self
            finally:
                self._depth -= 1
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except Exception as exc:  # noqa: BLE001
            raise ledger_error(exc) from None
        self._depth = 1
        try:
            yield self
        except BaseException:
            self._depth = 0
            self._conn.rollback()
            raise
        self._depth = 0
        try:
            self._conn.commit()
        except Exception as exc:  # noqa: BLE001
            self._conn.rollback()
            raise ledger_error(exc) from None

    def _x(self, sql: str, params=()):
        try:
            return self._conn.execute(sql, params)
        except EngError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ledger_error(exc) from None

    # -- meta ---------------------------------------------------------------------------------------------------------
    def _set_meta(self, key: str, value: str) -> None:
        self._x("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._x("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        if key in ("schema_version", "clone_id", "created"):
            raise EngError(f"{key} is managed by the ledger", code="bad-state")
        with self.tx():
            self._set_meta(key, str(value))

    def ensure_meta(self, key: str, value: str) -> str:
        """Create `key` with `value` unless it exists, and return what is stored: INSERT OR IGNORE inside one transaction,
        so two hooks that both found no value agree on the first one written."""
        if key in ("schema_version", "clone_id", "created"):
            raise EngError(f"{key} is managed by the ledger", code="bad-state")
        with self.tx():
            self._x("INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)", (key, str(value)))
            return self.get_meta(key)

    @property
    def clone_id(self) -> str:
        return self.get_meta("clone_id")

    # -- trees and snapshots ------------------------------------------------------------------------------------------
    def tree_path(self, label: str) -> Path | None:
        """The folder of work tree `label` of this clone, or None when it is not on this machine."""
        if label == self.tree_label:
            return self.top
        if not label:
            return None
        return gitx.worktree_path(self.common, label)

    def _resolve_tree(self, where: Path | str) -> tuple[str, Path]:
        top = gitx.toplevel(where)
        if not _same_path(gitx.common_dir(top), self.common):
            raise EngError(
                "that work tree belongs to another clone",
                code="other-clone",
                hint="choose a worktree of the same clone, or open separate work there",
            )
        return gitx.worktree_label(top), top

    def snapshot_of(self, label: str) -> fp.Snapshot | None:
        """A snapshot of work tree `label` (cached for this Ledger object's life; None when unavailable)."""
        if label in self._snap_cache:
            return self._snap_cache[label]
        where = self.tree_path(label)
        snap = None
        if where is not None:
            try:
                snap = fp.snapshot(where)
            except EngError:
                snap = None
        self._snap_cache[label] = snap
        return snap

    def _fresh_snapshot(self, label: str) -> fp.Snapshot | None:
        self._snap_cache.pop(label, None)
        return self.snapshot_of(label)

    # -- work items ---------------------------------------------------------------------------------------------------
    def _row(self, work_id: str):
        row = self._x("SELECT * FROM work WHERE id=?", (_checked_id(work_id),)).fetchone()
        if row is None:
            raise EngError(f"unknown work ID: {work_id}", code="unknown-work")
        return row

    def _work_dict(self, row) -> dict:
        data = {
            key: row[key]
            for key in (
                "id",
                "parent",
                "objective",
                "tree",
                "state",
                "revision",
                "next_step",
                "plan",
                "issue",
                "pr",
                "branch",
                "created",
                "updated",
                "start_head",
                "origin",
            )
        }
        data["criteria"] = json.loads(row["criteria"])
        data["tree_label"] = row["tree"]
        data["here"] = row["tree"] == self.tree_label
        return data

    def get(self, work_id: str) -> dict:
        """The work item (criteria as Criterion dicts, `here` when it belongs to this work tree)."""
        return self._work_dict(self._row(work_id))

    def list_work(self, states=None, here_only: bool = True) -> list[dict]:
        rows = self._x("SELECT * FROM work ORDER BY id").fetchall()
        out = []
        for row in rows:
            if states and row["state"] not in states:
                continue
            if here_only and row["tree"] != self.tree_label:
                continue
            out.append(self._work_dict(row))
        return out

    def _open_children(self, work_id: str) -> list[str]:
        rows = self._x(
            "SELECT id FROM work WHERE parent=? AND state IN (?, ?) ORDER BY id",
            (work_id, *OPEN_STATES),
        ).fetchall()
        return [r["id"] for r in rows]

    def _require_state(self, row, *states: str) -> None:
        if row["state"] not in states:
            raise EngError(
                f"{row['id']} is {row['state']}; expected {' or '.join(states)}", code="bad-state"
            )

    def _require_no_open_child(self, work_id: str) -> None:
        pending = self._open_children(work_id)
        if pending:
            raise EngError(
                f"resolve the open child first: {', '.join(pending)}",
                code="open-child",
                hint="finish or cancel the child",
            )

    def _insert_work(
        self,
        work_id: str,
        objective: str,
        criteria: list[dict],
        *,
        parent: str | None,
        plan: str,
        next_step: str,
        tree: str,
        snap: fp.Snapshot | None,
        at: int,
    ) -> None:
        if self._x("SELECT 1 FROM work WHERE id=?", (work_id,)).fetchone():
            raise EngError(f"work ID {work_id} already exists in this ledger", code="duplicate-id")
        self._x(
            "INSERT INTO work(id, parent, objective, tree, state, revision, criteria, next_step, plan, created,"
            " updated, start_head, start_files, start_truncated, start_fingerprint)"
            " VALUES(?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                work_id,
                parent,
                objective,
                tree,
                _dumps(criteria),
                next_step,
                plan,
                at,
                at,
                snap.head if snap else "",
                _dumps(snap.files if snap else {}),
                int(bool(snap and snap.truncated)),
                snap.digest if snap else "",
            ),
        )
        self._x(
            "INSERT INTO revisions(work, revision, at, reason, criteria) VALUES(?, 1, ?, 'created', ?)",
            (work_id, at, _dumps(criteria)),
        )
        self._event(work_id, "opened", objective)

    def new_work(
        self,
        work_id: str,
        objective: str,
        criteria,
        *,
        parent: str | None = None,
        plan: str = "",
        next_step: str = "",
        tree: str | Path | None = None,
    ) -> dict:
        """Open a work item. `tree` is a worktree label (str) or a folder of the same clone (Path); default: this one.
        Stores the start head and the compact start manifest. A `parent` must be active or paused (bad-state otherwise);
        an ID Windows cannot use as a folder name (CON, NUL, COM1, `a.`) is bad-id."""
        _checked_id(work_id)
        objective = _nonempty(objective, "objective")
        crit = normalize_criteria(criteria)
        if isinstance(tree, Path):
            label, _ = self._resolve_tree(tree)
        else:
            label = self.tree_label if tree is None else str(tree)
        _usable_id(work_id)
        snap = self._fresh_snapshot(label)
        with self.tx():
            if parent is not None:
                prow = self._row(parent)
                if prow["state"] not in OPEN_STATES:
                    raise EngError(
                        f"{parent} is {prow['state']}: only an active or paused item can be a parent",
                        code="bad-state",
                        hint="open the new item without --parent (it is then judged as a root item), "
                        f"or interrupt an active item: {_CTL} eng work interrupt PARENT CHILD ...",
                    )
            self._insert_work(
                work_id,
                objective,
                crit,
                parent=parent,
                plan=str(plan or ""),
                next_step=_short_str(
                    next_step or "Inspect the entry point and the first criterion.", NOTE_LIMIT
                ),
                tree=label,
                snap=snap,
                at=_now(),
            )
        return self.get(work_id)

    def _touch(self, work_id: str) -> None:
        self._x("UPDATE work SET updated=? WHERE id=?", (_now(), work_id))

    def set_next(self, work_id: str, next_step: str, note: str = "") -> None:
        nxt = _short_str(_nonempty(next_step, "next step"), NOTE_LIMIT)
        with self.tx():
            row = self._row(work_id)
            self._require_state(row, "active", "paused", "locally_checked")
            self._x("UPDATE work SET next_step=?, updated=? WHERE id=?", (nxt, _now(), work_id))
            self._event(work_id, "next", note or nxt)

    def link(
        self,
        work_id: str,
        *,
        issue: str | None = None,
        pr: str | None = None,
        branch: str | None = None,
        plan: str | None = None,
    ) -> None:
        fields = {"issue": issue, "pr": pr, "branch": branch, "plan": plan}
        changes = {k: _short_str(v, 300) for k, v in fields.items() if v is not None}
        if not changes:
            return
        with self.tx():
            self._row(work_id)
            for key, value in changes.items():
                self._x(f"UPDATE work SET {key}=? WHERE id=?", (value, work_id))
            self._touch(work_id)
            self._event(work_id, "link", ", ".join(f"{k}={v}" for k, v in sorted(changes.items())))

    def revise(self, work_id: str, criteria, *, reason: str, next_step: str) -> dict:
        """A new revision: criteria replaced (kept when `criteria` is empty), revision+1, state back to active, a history
        row; earlier criteria stay in the revision history."""
        reason = _short_str(_nonempty(reason, "reason"), NOTE_LIMIT)
        nxt = _short_str(_nonempty(next_step, "next step"), NOTE_LIMIT)
        with self.tx():
            row = self._row(work_id)
            self._require_state(row, "active", "locally_checked")
            crit = normalize_criteria(criteria) if criteria else json.loads(row["criteria"])
            revision = row["revision"] + 1
            self._x(
                "UPDATE work SET criteria=?, revision=?, state='active', next_step=?, updated=? WHERE id=?",
                (_dumps(crit), revision, nxt, _now(), work_id),
            )
            self._x(
                "INSERT INTO revisions(work, revision, at, reason, criteria) VALUES(?, ?, ?, ?, ?)",
                (work_id, revision, _now(), reason, _dumps(crit)),
            )
            self._event(work_id, "revised", reason, {"revision": revision})
        return self.get(work_id)

    def revisions(self, work_id: str) -> list[dict]:
        rows = self._x(
            "SELECT revision, at, reason, criteria FROM revisions WHERE work=? ORDER BY revision",
            (_checked_id(work_id),),
        ).fetchall()
        return [
            {
                "revision": r["revision"],
                "at": r["at"],
                "reason": r["reason"],
                "criteria": json.loads(r["criteria"]),
            }
            for r in rows
        ]

    def cancel(self, work_id: str, *, note: str) -> None:
        note = _nonempty(note, "note")
        with self.tx():
            row = self._row(work_id)
            self._require_state(row, "active", "paused", "locally_checked")
            self._require_no_open_child(work_id)
            self._x("UPDATE work SET state='cancelled', updated=? WHERE id=?", (_now(), work_id))
            self._event(work_id, "cancelled", note)
            auto = self._sessions_to_parent(row)
        if auto:  # after the commit: the snapshot is taken outside the write lock and a failure leaves no half resume
            self._resume_after_auto_child(*auto)

    def mark_locally_checked(self, work_id: str, fingerprint: str) -> None:
        with self.tx():
            row = self._row(work_id)
            self._require_state(row, "active", "locally_checked")
            self._require_no_open_child(work_id)
            self._x(
                "UPDATE work SET state='locally_checked', updated=? WHERE id=?", (_now(), work_id)
            )
            self._event(work_id, "locally_checked", str(fingerprint)[:64])
            auto = self._sessions_to_parent(row)
        if auto:
            self._resume_after_auto_child(*auto)

    def parent_chain(self, work_id: str) -> list[dict]:
        """The ancestors of `work_id`, nearest first (not the item itself)."""
        chain: list[dict] = []
        seen = {work_id}
        row = self._row(work_id)
        while row["parent"] and row["parent"] not in seen and len(chain) < 64:
            seen.add(row["parent"])
            row = self._row(row["parent"])
            chain.append(self._work_dict(row))
        return chain

    def children(self, work_id: str) -> list[dict]:
        rows = self._x(
            "SELECT id, state, objective FROM work WHERE parent=? ORDER BY id", (work_id,)
        ).fetchall()
        return [{"id": r["id"], "state": r["state"], "objective": r["objective"]} for r in rows]

    def lookup_for_session(self, tree: str | None = None) -> dict:
        """The open leaves of work tree `tree` (default: this one): open items with no open child. "one" means
        reattach; "several" means show the choices and write nothing. Each leaf carries its `chain` of ancestors."""
        label = self.tree_label if tree is None else tree
        rows = self._x(
            "SELECT * FROM work WHERE tree=? AND state IN (?, ?) ORDER BY id", (label, *OPEN_STATES)
        ).fetchall()
        leaves = []
        for row in rows:
            if self._open_children(row["id"]):
                continue
            item = self._work_dict(row)
            item["chain"] = self.parent_chain(row["id"])
            leaves.append(item)
        state = "none" if not leaves else ("one" if len(leaves) == 1 else "several")
        return {"state": state, "leaves": leaves}

    # -- events and checkpoints ---------------------------------------------------------------------------------------
    def _event(self, work_id: str, kind: str, note: str = "", data: Any = None) -> int:
        if not _KIND.match(kind or ""):
            raise EngError(f"event kind {str(kind)[:40]!r} is not a short name", code="bad-state")
        cur = self._x(
            "INSERT INTO events(work, at, kind, note, data) VALUES(?, ?, ?, ?, ?)",
            (work_id, _now(), kind, short(note or "", NOTE_LIMIT), _bounded(data)),
        )
        return int(cur.lastrowid)

    def event(self, work_id: str, kind: str, note: str = "", data: Any = None) -> int:
        """Append an event (note cut to 400 characters; data JSON, replaced by a size marker above 16 KB)."""
        with self.tx():
            self._row(work_id)
            return self._event(work_id, kind, note, data)

    def events(self, work_id: str, limit: int = 20) -> list[dict]:
        """The last `limit` events in chronological order."""
        rows = self._x(
            "SELECT seq, at, kind, note, data FROM events WHERE work=? ORDER BY seq DESC LIMIT ?",
            (_checked_id(work_id), int(limit)),
        ).fetchall()
        return [
            {
                "seq": r["seq"],
                "at": r["at"],
                "kind": r["kind"],
                "note": r["note"],
                "data": json.loads(r["data"]) if r["data"] else None,
            }
            for r in reversed(rows)
        ]

    def count_events(self, work_id: str, kind: str) -> int:
        row = self._x(
            "SELECT count(*) FROM events WHERE work=? AND kind=?", (_checked_id(work_id), kind)
        ).fetchone()
        return int(row[0])

    def _store_checkpoint(
        self,
        work_id: str,
        snap: fp.Snapshot | None,
        next_step: str,
        note: str,
        kind: str,
        extra: dict | None = None,
    ) -> int:
        at = _now()
        files = snap.files if snap else {}
        cur = self._x(
            "INSERT INTO checkpoints(work, at, head, fingerprint, files, truncated, next_step, note)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                work_id,
                at,
                snap.head if snap else "",
                snap.digest if snap else "",
                _dumps(files),
                int(bool(snap and snap.truncated)),
                next_step,
                short(note, NOTE_LIMIT),
            ),
        )
        data = {
            "checkpoint": int(cur.lastrowid),
            "head": snap.head if snap else "",
            "fingerprint": snap.digest if snap else "",
            "files": len(files),
            "truncated": bool(snap and snap.truncated),
            "next_step": next_step,
            "available": snap is not None,
        }
        decisions = self._decisions_of(self._row(work_id))
        if decisions is not None:
            # what a later reconcile compares the plan's Decisions section with: short hashes, never the text (a decision
            # may name a path, and an event is exported into state.json, which refuses such text)
            data["decisions_sha"] = _sha256("\n".join(decisions).encode("utf-8"))
            data["decision_ids"] = [
                _sha256(d.encode("utf-8"))[:8] for d in decisions[:DECISIONS_KEPT]
            ]
        data.update(extra or {})
        return self._event(work_id, kind, note, data)

    def _decisions_of(self, row) -> list[str] | None:
        """The lines of the Decisions section of the item's plan; None when it has no plan or none can be read."""
        rel = str(row["plan"] or "")
        top = self.tree_path(row["tree"])
        if not rel or top is None:
            return None
        try:
            from . import plan as P

            loaded = P.load_plan(
                top, rel
            )  # refuses a path outside the repository, a link, a non-file
        except Exception:  # noqa: BLE001 - no readable plan: nothing to compare
            return None
        return [short(d, 160) for d in loaded.decisions if str(d).strip()]

    def _decisions_changed(self, row) -> list[dict]:
        """The decisions added to or removed from the plan since the last checkpoint that recorded them."""
        seen = None
        for ev in reversed(self.events(row["id"], limit=60)):
            data = ev.get("data")
            if ev["kind"] in ("checkpoint", "interrupted") and isinstance(data, dict):
                if "decisions_sha" in data:
                    seen = data
                    break
        now = self._decisions_of(row)
        if seen is None or now is None:
            return []
        if _sha256("\n".join(now).encode("utf-8")) == seen["decisions_sha"]:
            return []
        before = {str(i) for i in seen.get("decision_ids") or []}
        current = {_sha256(d.encode("utf-8"))[:8]: d for d in now[:DECISIONS_KEPT]}
        out = [{"change": "added", "text": d} for i, d in current.items() if i not in before]
        gone = len(before - set(current))
        if gone:
            out.append(
                {"change": "removed", "text": f"{gone} earlier decision(s) removed or reworded"}
            )
        return out or [{"change": "reordered", "text": "the Decisions section changed"}]

    def checkpoint(self, work_id: str, *, note: str, snapshot: fp.Snapshot | None = None) -> int:
        """A durable checkpoint (head, compact manifest, fingerprint, next step) of the item's work tree; returns the
        event seq. Raises EngError (busy, unknown work): hooks catch it and skip the write."""
        row = self._row(work_id)
        snap = snapshot if snapshot is not None else self._fresh_snapshot(row["tree"])
        with self.tx():
            row = self._row(work_id)
            return self._store_checkpoint(
                work_id, snap, row["next_step"], note or "checkpoint", "checkpoint"
            )

    def last_checkpoint(self, work_id: str) -> dict | None:
        """The latest checkpoint of the item, or None."""
        row = self._x(
            "SELECT * FROM checkpoints WHERE work=? ORDER BY id DESC LIMIT 1",
            (_checked_id(work_id),),
        ).fetchone()
        if row is None:
            return None
        return {
            "head": row["head"],
            "fingerprint": row["fingerprint"],
            "files": json.loads(row["files"]),
            "truncated": bool(row["truncated"]),
            "next_step": row["next_step"],
            "note": row["note"],
            "at": row["at"],
        }

    def start_snapshot(self, work_id: str) -> dict:
        row = self._row(work_id)
        return {
            "head": row["start_head"],
            "fingerprint": row["start_fingerprint"],
            "files": json.loads(row["start_files"]),
            "truncated": bool(row["start_truncated"]),
            "at": row["created"],
        }

    def changed_paths(self, work_id: str) -> list[str]:
        """Names (sorted, at most 200) of what differs between the item's start snapshot and its work tree now."""
        return self.changed_paths_info(work_id)[0]

    def changed_paths_info(self, work_id: str) -> tuple[list[str], bool]:
        """(changed_paths, truncated): `truncated` is True when the list is incomplete: more than 200 names changed, or
        the start or current manifest was cut at its 2000 entries. A caller that decides by path (a recipe check's
        `paths`) must then assume any path changed."""
        row = self._row(work_id)
        snap = self._fresh_snapshot(row["tree"])
        if snap is None:
            return [], True  # nothing could be read: assume any path changed
        top = self.tree_path(row["tree"])
        # the start commit is not in this clone (an item rebuilt from the handoff after a squash merge or in a shallow clone):
        # what was committed since cannot be listed, so assume any path changed
        unknown_start = (
            bool(row["start_head"])
            and top is not None
            and not gitx.commit_exists(top, row["start_head"])
        )
        names = fp.changed_paths(
            row["start_head"],
            json.loads(row["start_files"]),
            snap.head,
            snap.files,
            top=self.tree_path(row["tree"]),
            limit=None,
        )
        truncated = (
            len(names) > CHANGED_LIMIT
            or bool(row["start_truncated"])
            or bool(snap.truncated)
            or unknown_start
        )
        return names[:CHANGED_LIMIT], truncated

    # -- interruption -------------------------------------------------------------------------------------------------
    def interrupt(
        self,
        parent: str,
        child: str,
        objective: str,
        criteria,
        *,
        next_step: str,
        child_tree: Path | str | None = None,
        assumptions=(),
        session_id: str = "",
    ) -> dict:
        """Pause active `parent` with `next_step` and a durable checkpoint, and open `child` linked to it (optionally in
        another work tree of the same clone). Returns the child. All or nothing. `assumptions` (what the parent took
        for granted and the child may change) travel in the checkpoint event and come back in every reconcile report;
        `session_id` attaches that session to the child in the same transaction, so the session-scoped hooks act on it."""
        _checked_id(parent)
        notes = [short(a, NOTE_LIMIT) for a in assumptions or () if str(a).strip()][:10]
        if session_id and not _TOKEN.match(str(session_id)):
            raise EngError("a session id is 1-128 plain characters", code="bad-state")
        _usable_id(child)
        if parent == child:
            raise EngError("the child needs its own work ID", code="duplicate-id")
        objective = _nonempty(objective, "objective")
        nxt = _short_str(_nonempty(next_step, "next step"), NOTE_LIMIT)
        crit = normalize_criteria(criteria)
        prow = self._row(parent)
        self._require_state(prow, "active")
        if child_tree is not None:
            child_label, _ = self._resolve_tree(child_tree)
        else:
            child_label = prow["tree"]
        parent_snap = self._fresh_snapshot(prow["tree"])
        child_snap = (
            parent_snap if child_label == prow["tree"] else self._fresh_snapshot(child_label)
        )
        with self.tx():
            prow = self._row(parent)
            self._require_state(prow, "active")
            self._insert_work(
                child,
                objective,
                crit,
                parent=parent,
                plan=prow["plan"],
                next_step="Fix the interruption, then return to " + parent,
                tree=child_label,
                snap=child_snap,
                at=_now(),
            )
            self._x(
                "UPDATE work SET state='paused', next_step=?, updated=? WHERE id=?",
                (nxt, _now(), parent),
            )
            # the child's id and objective travel in the event: the handoff of a NEW session names the hotfix
            self._store_checkpoint(
                parent,
                parent_snap,
                nxt,
                f"interrupted by {child}",
                "interrupted",
                {
                    "child": child,
                    "child_objective": short(objective, 160),
                    **({"assumptions": notes} if notes else {}),
                },
            )
            if session_id:
                self._attach(session_id, child, "interrupt")
        return self.get(child)

    def resume(
        self,
        parent: str,
        *,
        note: str,
        next_step: str,
        assumptions=(),
        invalidate=(),
        because: str = "",
    ) -> dict:
        """Resume paused `parent` (no open child): revision+1, next step set, the named criteria's evidence invalidated
        with `because`; returns and stores the reconcile report."""
        note = _nonempty(note, "note")
        nxt = _short_str(_nonempty(next_step, "next step"), NOTE_LIMIT)
        keys = [str(k).strip() for k in invalidate or () if str(k).strip()]
        notes = [short(a, NOTE_LIMIT) for a in assumptions or () if str(a).strip()]
        if keys and not str(because or "").strip():
            raise EngError("say why the evidence is invalid (--because)", code="empty")
        because = short(because or "", NOTE_LIMIT)
        row = self._row(parent)
        snap = self._fresh_snapshot(row["tree"])
        with self.tx():
            row = self._row(parent)
            self._require_state(row, "paused")
            self._require_no_open_child(parent)
            known = {c["key"] for c in json.loads(row["criteria"])}
            unknown = [k for k in keys if k not in known]
            if unknown:
                raise EngError(
                    f"unknown criterion: {', '.join(unknown)[:80]}", code="unknown-criterion"
                )
            revision = row["revision"] + 1
            self._x(
                "UPDATE work SET state='active', revision=?, next_step=?, updated=? WHERE id=?",
                (revision, nxt, _now(), parent),
            )
            self._x(
                "INSERT INTO revisions(work, revision, at, reason, criteria) VALUES(?, ?, ?, ?, ?)",
                (parent, revision, _now(), short("resumed: " + note, NOTE_LIMIT), row["criteria"]),
            )
            if keys:
                self._invalidate(parent, keys, because)
            report = self._report(parent, snap, notes, {k: because for k in keys}, nxt)
            cur = self._x(
                "INSERT INTO reports(work, at, body) VALUES(?, ?, ?)",
                (parent, _now(), _dumps(report)),
            )
            self._event(
                parent,
                "resumed",
                note,
                {
                    "report": int(cur.lastrowid),
                    "revision": revision,
                    "assumptions": notes,
                    "invalidated": keys,
                    "because": because,
                    "changed": len(report["changed_paths"]),
                    # names, not content: the handoff brief of a NEW session says what the interruption changed
                    "changed_paths": [short(p, 200) for p in report["changed_paths"][:12]],
                    "children": [
                        {
                            "id": c["id"],
                            "state": c["state"],
                            "objective": short(c.get("objective", ""), 160),
                        }
                        for c in report.get("children", [])[:5]
                    ],
                },
            )
        return report

    def reconcile(self, work_id: str) -> dict:
        """The reconcile report of `work_id` now, without writing anything."""
        row = self._row(work_id)
        snap = self._fresh_snapshot(row["tree"])
        return self._report(work_id, snap, [], {}, row["next_step"])

    def last_report(self, work_id: str) -> dict | None:
        row = self._x(
            "SELECT body FROM reports WHERE work=? ORDER BY id DESC LIMIT 1",
            (_checked_id(work_id),),
        ).fetchone()
        return json.loads(row["body"]) if row else None

    def _report(
        self,
        work_id: str,
        snap: fp.Snapshot | None,
        assumptions: list[str],
        explicit: dict[str, str],
        next_step: str,
    ) -> dict:
        row = self._row(work_id)
        base = self.last_checkpoint(work_id) or self.start_snapshot(work_id)
        changed: list[str] = []
        if snap is not None:
            changed = fp.changed_paths(
                base["head"], base["files"], snap.head, snap.files, top=self.tree_path(row["tree"])
            )[:CHANGED_LIMIT]
        latest = self._latest(row, snap.digest if snap else None, None, None)
        invalid: list[dict] = []
        listed: set[str] = set()
        for check in latest:
            if check["current"]:
                continue
            ident = (
                {"criterion": check["criterion"]} if check["criterion"] else {"name": check["name"]}
            )
            invalid.append({**ident, "reason": check["why_stale"]})
            listed.add(check["criterion"] or check["name"])
        for key, why in sorted(explicit.items()):
            if key not in listed:
                invalid.append({"criterion": key, "reason": "invalidated: " + why})
        children = self.children(work_id)
        recorded: list[str] = []
        for ev in reversed(self.events(work_id, limit=60)):
            if ev["kind"] == "interrupted" and isinstance(ev.get("data"), dict):
                recorded = [str(a) for a in ev["data"].get("assumptions") or []]
                break
        return {
            "parent": work_id,
            "children": children,
            "changed_paths": changed,
            "invalidated_checks": invalid,
            # the assumptions named when the item was interrupted come first, then the ones given now
            "assumptions": [*recorded, *(a for a in assumptions if a not in recorded)],
            # no work item names its dependencies: the children it waits for are its dependencies
            "dependencies": [
                {"id": c["id"], "state": c["state"], "settled": c["state"] not in OPEN_STATES}
                for c in children
            ],
            "decisions": self._decisions_changed(row),
            "next_step": next_step,
            "next_check": _next_check(json.loads(row["criteria"]), latest),
        }

    # -- checks -------------------------------------------------------------------------------------------------------
    def recipe_sha_now(self, label: str | None = None) -> str:
        """sha256 of .claude/hr-verify.toml in work tree `label` now ("" when the tree has none)."""
        where = self.tree_path(self.tree_label if label is None else label)
        if where is None:
            return ""
        from .. import verify

        recipe = where / ".claude" / "hr-verify.toml"
        try:
            # verify's bounded reader: a committed link to a FIFO or a device is never opened for a blocking read
            data, _more = verify._read_file(recipe, verify.MAX_CONFIG_BYTES + 1)
        except OSError:
            return ""
        return _sha256(data)

    def artifact_sha(self, check_row: dict) -> str | None:
        """sha256 of the artifact a check names, as it is now (None when it is missing or outside its folder, and for a
        row imported from state.json: its path is repository-controlled and the row is stale anyway)."""
        if check_row.get("source", "executed") != "executed":
            return None
        path = str(check_row.get("artifact_path") or "")
        if not path:
            return None
        if path.startswith("{out}/"):
            run_id = str(check_row.get("run_id") or "")
            if not _RUN_ID.match(run_id):
                return None
            base = self.common / LEDGER_DIR / "out" / str(check_row.get("work")) / run_id
            rel = path[len("{out}/") :]
        else:
            row = self._x(
                "SELECT tree FROM work WHERE id=?", (str(check_row.get("work")),)
            ).fetchone()
            base = self.tree_path(row["tree"]) if row else None
            rel = path
            if base is None:
                return None
        if os.path.isabs(rel) or rel.startswith(("/", "\\")):
            return None
        target = base / rel
        try:
            real_base = os.path.realpath(base)
            real = os.path.realpath(target)
            if os.path.commonpath([real_base, real]) != real_base:
                return None
        except (OSError, ValueError):
            return None
        from .. import verify

        # streamed, regular files only (checked before and after the open, which is O_NONBLOCK): never a FIFO or device
        return verify.artifact_sha256(real)

    def _check_dict(self, row) -> dict:
        data = dict(row)
        data["argv"] = json.loads(data["argv"])
        return data

    def _latest(self, work_row, fingerprint_now, recipe_sha_now, artifact_hasher) -> list[dict]:
        work_id = work_row["id"]
        rows = self._x(
            "SELECT * FROM checks WHERE seq IN (SELECT max(seq) FROM checks WHERE work=?"
            " GROUP BY criterion, name) ORDER BY criterion, name",
            (work_id,),
        ).fetchall()
        crit = {c["key"]: criterion_sha(c["text"]) for c in json.loads(work_row["criteria"])}
        if recipe_sha_now is None:
            recipe_sha_now = self.recipe_sha_now(work_row["tree"])
        hasher = artifact_hasher or self.artifact_sha
        out = []
        for row in rows:
            data = self._check_dict(row)
            data.pop("tail", None)
            # an imported row is stale whatever its artifact is: its (repository-controlled) path is never opened
            executed = data.get("source", "executed") == "executed"
            art = hasher(data) if executed and data.get("artifact_path") else None
            ok, why = current_state(
                data,
                fingerprint_now=fingerprint_now,
                criterion_sha_now=crit.get(data["criterion"]),
                recipe_sha_now=recipe_sha_now,
                artifact_sha_now=art,
            )
            data["current"] = ok
            data["why_stale"] = why
            out.append(data)
        return out

    def latest_checks(
        self,
        work_id: str,
        fingerprint_now: str | None = None,
        recipe_sha_now: str | None = None,
        artifact_hasher=None,
    ) -> list[dict]:
        """The latest check per criterion and per recipe check name, each with `current` and `why_stale` (no tail).
        Computes the item's fingerprint now unless one is passed."""
        row = self._row(work_id)
        if fingerprint_now is None:
            snap = self._fresh_snapshot(row["tree"])
            fingerprint_now = snap.digest if snap else None
        return self._latest(row, fingerprint_now, recipe_sha_now, artifact_hasher)

    def begin_check(self, record: CheckRecord) -> int:
        """Record a check that is starting (outcome as given, normally "interrupted" until end_check). The criterion sha
        is filled in from the current text when the record has none."""
        if record.outcome not in OUTCOMES:
            raise EngError(f"unknown outcome {record.outcome[:20]!r}", code="bad-state")
        if record.kind not in CHECK_KINDS:
            raise EngError(f"unknown check kind {record.kind[:20]!r}", code="bad-state")
        if not record.criterion and not record.name:
            raise EngError("a check names a criterion or a recipe check", code="bad-criterion")
        if record.run_id and not _RUN_ID.match(record.run_id):
            raise EngError("bad run id", code="bad-state")
        with self.tx():
            row = self._row(record.work)
            self._require_state(row, "active", "locally_checked")
            crit_sha = record.criterion_sha
            if record.criterion:
                texts = {c["key"]: c["text"] for c in json.loads(row["criteria"])}
                if record.criterion not in texts:
                    raise EngError(
                        f"{record.work} has no criterion {record.criterion[:20]}",
                        code="unknown-criterion",
                    )
                crit_sha = crit_sha or criterion_sha(texts[record.criterion])
            cur = self._x(
                "INSERT INTO checks(work, criterion, name, kind, argv, outcome, exit_code, started, finished,"
                " fingerprint, plan_revision, criterion_sha, recipe_sha256, artifact_path, artifact_sha256,"
                " run_id, invalidated, source) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.work,
                    record.criterion,
                    record.name,
                    record.kind,
                    _dumps([str(a) for a in record.argv]),
                    record.outcome,
                    record.exit_code,
                    int(record.started),
                    int(record.finished),
                    record.fingerprint,
                    int(record.plan_revision),
                    crit_sha,
                    record.recipe_sha256,
                    record.artifact_path,
                    record.artifact_sha256,
                    record.run_id,
                    record.invalidated,
                    record.source,
                ),
            )
            return int(cur.lastrowid)

    def end_check(
        self,
        seq: int,
        *,
        outcome: str,
        exit_code: int | None,
        finished: int,
        tail: str = "",
        fingerprint: str | None = None,
        artifact_path: str | None = None,
        artifact_sha256: str | None = None,
    ) -> None:
        """Record how a check ended (tail: the last 600 characters, kept locally, never exported)."""
        if outcome not in OUTCOMES:
            raise EngError(f"unknown outcome {outcome[:20]!r}", code="bad-state")
        tail = str(tail or "")[-TAIL_LIMIT:]
        with self.tx():
            row = self._x("SELECT * FROM checks WHERE seq=?", (int(seq),)).fetchone()
            if row is None:
                raise EngError(f"no check {seq}", code="unknown-work")
            self._x(
                "UPDATE checks SET outcome=?, exit_code=?, finished=?, tail=?, fingerprint=?,"
                " artifact_path=?, artifact_sha256=? WHERE seq=?",
                (
                    outcome,
                    exit_code,
                    int(finished),
                    tail,
                    row["fingerprint"] if fingerprint is None else fingerprint,
                    row["artifact_path"] if artifact_path is None else artifact_path,
                    row["artifact_sha256"] if artifact_sha256 is None else artifact_sha256,
                    int(seq),
                ),
            )
            subject = row["criterion"] or row["name"]
            self._event(
                row["work"], outcome, f"{subject} at {(fingerprint or row['fingerprint'])[:12]}"
            )

    def checks(
        self, work_id: str, criterion: str | None = None, name: str | None = None
    ) -> list[dict]:
        """Every check row of the item (oldest first), optionally for one criterion or one recipe check."""
        sql = "SELECT * FROM checks WHERE work=?"
        params: list[Any] = [_checked_id(work_id)]
        if criterion is not None:
            sql += " AND criterion=?"
            params.append(criterion)
        if name is not None:
            sql += " AND name=?"
            params.append(name)
        return [self._check_dict(r) for r in self._x(sql + " ORDER BY seq", params).fetchall()]

    def top_check_seq(self) -> int:
        """The highest check number in the ledger (0 when there is none)."""
        return int(self._x("SELECT max(seq) FROM checks").fetchone()[0] or 0)

    def _invalidate(self, work_id: str, keys, reason: str) -> int:
        total = 0
        for key in keys:
            cur = self._x(
                "UPDATE checks SET invalidated=? WHERE work=? AND invalidated=''"
                " AND (criterion=? OR (criterion='' AND name=?))",
                (reason, work_id, key, key),
            )
            total += cur.rowcount
        self._event(work_id, "invalidated", f"{', '.join(keys)}: {reason}", {"keys": list(keys)})
        return total

    def invalidate_checks(self, work_id: str, criteria, reason: str) -> int:
        """Mark the checks of the named criteria (or recipe check names) invalid with `reason`; returns the rows marked."""
        reason = short(_nonempty(reason, "reason"), NOTE_LIMIT)
        keys = [str(k) for k in criteria or () if str(k)]
        if not keys:
            return 0
        with self.tx():
            self._row(work_id)
            return self._invalidate(work_id, keys, reason)

    # -- runs ---------------------------------------------------------------------------------------------------------
    def _out_root(self) -> Path:
        root = self.common / LEDGER_DIR / "out"
        for folder in (self.common / LEDGER_DIR, root):
            if _is_link(folder):
                raise EngError("the run output folder is a symbolic link", code="ledger-symlink")
        return root

    def run_dir(self, work_id: str, run_id: str) -> Path:
        _checked_id(work_id)
        if not _RUN_ID.match(run_id or ""):
            raise EngError("bad run id", code="bad-state")
        return self._out_root() / work_id / run_id

    def new_run(self, work_id: str) -> tuple[str, Path]:
        """A run id and a fresh empty output folder <common>/claude-hr-eng/out/<work>/<run id>/ (0o700)."""
        import secrets

        self._row(work_id)
        root = self._out_root()
        for folder in (root, root / work_id):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if _is_link(folder):
                raise EngError("the run output folder is a symbolic link", code="ledger-symlink")
        for _ in range(20):
            run_id = time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
            path = root / work_id / run_id
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                continue
            if os.name != "nt":
                os.chmod(path, 0o700)
            return run_id, path
        raise EngError("could not create a fresh run folder", code="bad-state")

    def prune_runs(self, keep: int = 5) -> int:
        """Delete all but the newest `keep` run folders of each work item; returns how many were removed."""
        import shutil

        root = self._out_root()
        if not root.is_dir():
            return 0
        real_root = os.path.normcase(os.path.realpath(root))

        def inside(path: Path) -> bool:
            # Path.is_symlink() is False for a Windows junction on Python 3.11: check the real path as well
            try:
                real = os.path.normcase(os.path.realpath(path))
                return real != real_root and os.path.commonpath([real_root, real]) == real_root
            except (OSError, ValueError):
                return False

        removed = 0
        for work_dir in sorted(root.iterdir()):
            if _is_link(work_dir) or not work_dir.is_dir() or not inside(work_dir):
                continue
            runs = sorted((p for p in work_dir.iterdir() if _RUN_ID.match(p.name)), reverse=True)
            for old in runs[max(keep, 0) :]:
                try:
                    if _is_link(old) or not old.is_dir():
                        _remove_link(
                            old
                        )  # the link itself (a junction too), never what it points at
                    elif inside(old):
                        shutil.rmtree(old)
                    else:
                        continue
                    removed += 1
                except OSError:
                    continue
        return removed

    # -- claims and hypotheses ------------------------------------------------------------------------------------------
    def claim(self, work_id: str, owner: str, globs) -> None:
        """Record that `owner` writes `globs` for this item. EngError CLAIM_CONFLICT when an open item's claim by another
        owner overlaps."""
        owner = _nonempty(owner, "owner")[:64]
        wanted = []
        for glob in globs or ():
            text = str(glob).replace("\\", "/").strip()
            if (
                not text
                or text.startswith("/")
                or re.match(r"[A-Za-z]:", text)
                or ".." in text.split("/")
            ):
                raise EngError(f"claim a repo-relative glob, not {text[:60]!r}", code="bad-state")
            wanted.append(text)
        if not wanted:
            raise EngError("claim at least one path glob", code="empty")
        with self.tx():
            row = self._row(work_id)
            self._require_state(row, *OPEN_STATES)
            held = self._x(
                "SELECT c.work, c.owner, c.glob FROM claims c JOIN work w ON w.id = c.work"
                " WHERE c.released=0 AND w.state IN (?, ?) AND c.owner<>?",
                (*OPEN_STATES, owner),
            ).fetchall()
            for glob in wanted:
                for other in held:
                    if globs_overlap(glob, other["glob"]):
                        raise EngError(
                            f"{glob} overlaps {other['glob']}, held by {other['owner']} for {other['work']}",
                            code="CLAIM_CONFLICT",
                            hint="one writer owns a file set at a time: release it first",
                        )
            for glob in sorted(set(wanted)):
                exists = self._x(
                    "SELECT 1 FROM claims WHERE work=? AND owner=? AND glob=? AND released=0",
                    (work_id, owner, glob),
                ).fetchone()
                if not exists:
                    self._x(
                        "INSERT INTO claims(work, owner, glob, at) VALUES(?, ?, ?, ?)",
                        (work_id, owner, glob, _now()),
                    )
            self._event(work_id, "claim", f"{owner}: {', '.join(sorted(set(wanted)))}")

    def release(self, work_id: str, owner: str | None = None) -> int:
        with self.tx():
            self._row(work_id)
            sql = "UPDATE claims SET released=? WHERE work=? AND released=0"
            params: list[Any] = [_now(), work_id]
            if owner is not None:
                sql += " AND owner=?"
                params.append(owner)
            count = self._x(sql, params).rowcount
            if count:
                self._event(work_id, "release", f"{owner or 'all owners'}: {count}")
            return count

    def claims(self, open_only: bool = True) -> list[dict]:
        sql = (
            "SELECT c.work, c.owner, c.glob, c.at, c.released, w.state FROM claims c"
            " JOIN work w ON w.id = c.work"
        )
        params: tuple = ()
        if open_only:
            sql += " WHERE c.released=0 AND w.state IN (?, ?)"
            params = OPEN_STATES
        rows = self._x(sql + " ORDER BY c.work, c.owner, c.glob", params).fetchall()
        return [dict(r) for r in rows]

    def hypothesis(self, work_id: str, text: str, evidence: str) -> int:
        """Record a failed hypothesis with its evidence (each cut to 400 characters); returns the event seq."""
        text = short(_nonempty(text, "hypothesis"), NOTE_LIMIT)
        evidence = short(_nonempty(evidence, "evidence"), NOTE_LIMIT)
        with self.tx():
            self._row(work_id)
            return self._event(work_id, "hypothesis", text, {"text": text, "evidence": evidence})

    def hypotheses(self, work_id: str) -> list[dict]:
        rows = self._x(
            "SELECT seq, at, data FROM events WHERE work=? AND kind='hypothesis' ORDER BY seq",
            (_checked_id(work_id),),
        ).fetchall()
        out = []
        for r in rows:
            data = json.loads(r["data"]) if r["data"] else {}
            out.append(
                {
                    "seq": r["seq"],
                    "at": r["at"],
                    "text": data.get("text", ""),
                    "evidence": data.get("evidence", ""),
                }
            )
        return out

    # -- delivery, models -----------------------------------------------------------------------------------------------
    def set_delivery(
        self,
        work_id: str,
        stage: str,
        state: str,
        *,
        ref: str = "",
        source: str = "manual",
        detail: str = "",
    ) -> None:
        if stage not in DELIVERY_STAGES:
            raise EngError(f"unknown delivery stage {str(stage)[:20]!r}", code="bad-state")
        if not _KIND.match(state or ""):
            raise EngError(
                f"delivery state {str(state)[:20]!r} is not a short name", code="bad-state"
            )
        with self.tx():
            self._row(work_id)
            self._x(
                "INSERT OR REPLACE INTO delivery(work, stage, state, ref, source, detail, at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    work_id,
                    stage,
                    state,
                    _short_str(ref, 300),
                    _short_str(source, 40),
                    short(detail or "", NOTE_LIMIT),
                    _now(),
                ),
            )
            self._event(work_id, "delivery", f"{stage}={state} {ref}".strip())

    def delivery(self, work_id: str) -> dict:
        rows = self._x(
            "SELECT * FROM delivery WHERE work=? ORDER BY stage", (_checked_id(work_id),)
        ).fetchall()
        return {
            r["stage"]: {
                "state": r["state"],
                "ref": r["ref"],
                "detail": r["detail"],
                "source": r["source"],
                "at": r["at"],
            }
            for r in rows
        }

    def record_model(
        self,
        role: str,
        requested: str,
        resolved: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        source: str = "hook",
    ) -> None:
        def count(value) -> int:
            try:
                return max(int(value), 0)
            except (TypeError, ValueError):
                return 0

        with self.tx():
            self._x(
                "INSERT INTO models(at, role, requested, resolved, input_tokens, output_tokens, cache_read,"
                " cache_write, source) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _now(),
                    _short_str(role, 64),
                    _short_str(requested, 128),
                    _short_str(resolved, 128),
                    count(input_tokens),
                    count(output_tokens),
                    count(cache_read),
                    count(cache_write),
                    _short_str(source, 40),
                ),
            )

    def models(self) -> list[dict]:
        rows = self._x("SELECT * FROM models ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    # -- synchronization queue ------------------------------------------------------------------------------------------
    def enqueue_sync(
        self, key: str, work_id: str, op: str, payload: Any, base_revision: int
    ) -> bool:
        """Queue an operation under its idempotency key; False when the key is already queued (or done)."""
        if not _TOKEN.match(str(key or "")):
            raise EngError("a sync key is 1-128 plain characters", code="bad-state")
        if not _KIND.match(op or ""):
            raise EngError(f"sync op {str(op)[:20]!r} is not a short name", code="bad-state")
        with self.tx():
            self._row(work_id)
            cur = self._x(
                "INSERT OR IGNORE INTO sync_queue(key, work, op, payload, base_revision, state, created, updated)"
                " VALUES(?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    key,
                    work_id,
                    op,
                    _bounded(payload if payload is not None else {}, PAYLOAD_LIMIT),
                    int(base_revision),
                    _now(),
                    _now(),
                ),
            )
            return cur.rowcount == 1

    def _sync_dict(self, row) -> dict:
        data = dict(row)
        data["payload"] = json.loads(data["payload"]) if data["payload"] else {}
        return data

    def pending_sync(self) -> list[dict]:
        """Every operation still to send, in the order it was queued (the key is a hash: ordering by it inside one
        second made the order, and with it the issue and pull request numbers, depend on where a second began)."""
        rows = self._x(
            "SELECT * FROM sync_queue WHERE state IN ('pending', 'failed') ORDER BY created, rowid"
        ).fetchall()
        return [self._sync_dict(r) for r in rows]

    def sync_rows(self, states=None) -> list[dict]:
        rows = self._x("SELECT * FROM sync_queue ORDER BY created, rowid").fetchall()
        return [self._sync_dict(r) for r in rows if not states or r["state"] in states]

    def mark_sync(self, key: str, state: str, *, error: str = "", remote_ref: str = "") -> None:
        if state not in SYNC_STATES:
            raise EngError(f"unknown sync state {str(state)[:20]!r}", code="bad-state")
        with self.tx():
            cur = self._x(
                "UPDATE sync_queue SET state=?, error=?, remote_ref=CASE WHEN ?='' THEN remote_ref ELSE ? END,"
                " attempts=attempts+1, updated=? WHERE key=?",
                (
                    state,
                    short(error or "", NOTE_LIMIT),
                    remote_ref,
                    _short_str(remote_ref, 300),
                    _now(),
                    key,
                ),
            )
            if cur.rowcount != 1:
                raise EngError(f"no queued sync {str(key)[:40]}", code="unknown-sync")

    def get_sync_link(self, work_id: str) -> dict:
        row = self._x(
            "SELECT data FROM sync_links WHERE work=?", (_checked_id(work_id),)
        ).fetchone()
        return json.loads(row["data"]) if row else {}

    def save_sync_link(self, work_id: str, **fields: Any) -> None:
        with self.tx():
            self._row(work_id)
            data = self.get_sync_link(work_id)
            data.update(fields)
            self._x(
                "INSERT OR REPLACE INTO sync_links(work, data) VALUES(?, ?)",
                (work_id, _bounded(data, PAYLOAD_LIMIT)),
            )

    # -- sessions -----------------------------------------------------------------------------------------------------
    def _attach(self, session_id: str, work_id: str, source: str) -> None:
        self._x(
            "INSERT OR REPLACE INTO sessions(session_id, work, source, at) VALUES(?, ?, ?, ?)",
            (session_id, work_id, _short_str(source, 40), _now()),
        )

    def attach_session(self, session_id: str, work_id: str, source: str) -> None:
        if not _TOKEN.match(str(session_id or "")):
            raise EngError("a session id is 1-128 plain characters", code="bad-state")
        with self.tx():
            self._row(work_id)
            self._attach(session_id, work_id, source)

    def sessions(self, work_id: str) -> list[dict]:
        """The sessions attached to `work_id`, oldest first; `seq` orders two attachments made in the same second (a
        re-attachment gets a higher one)."""
        rows = self._x(
            "SELECT session_id, work, source, at, rowid AS seq FROM sessions WHERE work=?"
            " ORDER BY at, rowid",
            (_checked_id(work_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    def session_works(self, session_id: str) -> list[str]:
        """The IDs of the items this session was ever attached to."""
        rows = self._x(
            "SELECT work FROM sessions WHERE session_id=?", (str(session_id),)
        ).fetchall()
        return [r["work"] for r in rows]

    def _sessions_to_parent(self, row) -> tuple[str, str] | None:
        """A child that is finished or cancelled hands the sessions attached to it back to its parent (when that is still
        open), so the next prompt, checkpoint and Stop of those sessions act on the parent again. Returns (parent, child)
        when the parent is paused and the child was auto-opened: the caller resumes it after its own commit."""
        parent = row["parent"]
        if not parent:
            return None
        prow = self._x("SELECT state FROM work WHERE id=?", (parent,)).fetchone()
        if prow is None or prow["state"] not in OPEN_STATES:
            return None
        for s in self._x("SELECT session_id FROM sessions WHERE work=?", (row["id"],)).fetchall():
            self._attach(s["session_id"], parent, "child-done")
        if prow["state"] == "paused" and row["objective"] == AUTO_OBJECTIVE:
            return parent, row["id"]
        return None

    def _resume_after_auto_child(self, parent: str, child: str) -> None:
        """The hand-back of an auto-opened child: when the parent was paused only by that child's automatic opening (its
        newest 'interrupted' event names the child) and has no other open child, it is resumed with its kept next action,
        so the session that was handed back is not left on a paused item. A parent that a person paused (an interrupt
        by name) stays paused: the caller prints the resume command. Never raises."""
        try:
            last = next(
                (e for e in reversed(self.events(parent, limit=200)) if e["kind"] == "interrupted"),
                None,
            )
            data = last["data"] if last else None
            if (
                not isinstance(data, dict)
                or data.get("child") != child
                or self._open_children(parent)
            ):
                return
            self.resume(
                parent,
                note=f"{child} (auto-opened) is settled",
                next_step=self._row(parent)["next_step"],
            )
        except Exception:  # noqa: BLE001 - the child is settled either way; resume has its own transaction (no half resume)
            pass

    def set_pending_attach(self, work_id: str) -> bool:
        """Remember that the session of the person who just picked `work_id` (or opened it as a hotfix) is not known here
        (the command line has no session id): the next hook of this work tree attaches its session to it
        (take_pending_attach). The note is a small file in claude-hr's state folder, not a ledger row: `eng resume ID`
        stays read-only towards the ledger. The pick is only advice: a state folder that cannot be written (a read-only
        CLAUDE_HR_HOME, a sandbox, a file another process holds) returns False instead of raising. An unknown ID is still
        an EngError."""
        self._row(work_id)
        path = pending_path(self.common, self.tree_label)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp.write_text(_dumps({"work": work_id, "at": _now()}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
        return True

    @staticmethod
    def _claim_nonce(claim: Path) -> str:
        """<stamp>-<random>, the part of a claim's name that no other claim shares (a reclaimed name may end in more)."""
        return claim.name.rsplit(".claimed.", 1)[-1].split(".", 1)[0]

    def _claim_used(self, claim: Path, stamp: int) -> bool:
        """Was the note in this claim already used: the ledger recorded the claim's nonce when its attach committed (the
        last USED_CLAIMS_KEPT, so a later attach of the same session to the same item cannot hide it), or has a 'picked'
        attach for its item at or after the claim stamp (the hook that claimed it died between the attach commit and the
        deletion)? A claim that cannot be read or asked about counts as used by nobody and is left alone by the caller
        (it raises)."""
        if self._claim_nonce(claim) in self._used_claims():
            return True
        with open(claim, encoding="utf-8") as handle:
            work_id = str(json.loads(handle.read(4096))["work"])
        row = self._x(
            "SELECT 1 FROM sessions WHERE work=? AND source='picked' AND at>=?", (work_id, stamp)
        ).fetchone()
        return row is not None

    def _used_claims(self) -> list[str]:
        try:
            used = json.loads(self.get_meta(USED_CLAIMS_KEY) or "[]")
        except ValueError:
            return []
        return [u for u in used if isinstance(u, str)] if isinstance(used, list) else []

    def _reclaim_stale_claims(self, path: Path) -> None:
        """Put back (or remove) the claims of hooks that died after claiming the note. A claim whose note the ledger shows
        as used (the hook died after its attach commit), or one that a newer pick has replaced, is removed; the others are
        put back without ever overwriting a note (link, then unlink). A claim stamped in the future (the clock went back)
        is fresh."""
        try:
            prefix = path.name + ".claimed."
            for name in os.listdir(
                path.parent
            ):  # cheaper than a glob: this runs in every hook that opens the ledger
                if not name.startswith(prefix):
                    continue
                claim = path.parent / name
                try:
                    stamp = int(name[len(prefix) :].split("-", 1)[0])
                    if _now() - stamp < CLAIM_STALE:
                        continue  # a taker is probably still at work (or the clock went back)
                    if _is_link(claim) or os.path.lexists(path):
                        os.unlink(claim)
                        continue
                    try:
                        used = self._claim_used(claim, stamp)
                    except (ValueError, KeyError, TypeError):  # not a note: nobody can use it
                        used = True
                    if used:
                        os.unlink(claim)
                        continue
                    try:
                        os.link(claim, path)  # never overwrites a note a newer pick wrote meanwhile
                    except FileExistsError:
                        pass
                    os.unlink(claim)
                except (ValueError, IndexError, OSError, EngError):
                    pass
        except OSError:
            pass

    def take_pending_attach(self, session_id: str, *, ttl: int = PENDING_TTL) -> str:
        """Attach `session_id` to the item set_pending_attach recorded for this work tree and delete the note; returns the
        item's ID, or "" when there is no note, it is older than `ttl` seconds, or the item is no longer open here. A note
        that is a link, is not plain JSON or names anything but an open item of this work tree attaches nothing. The note
        is claimed first (renamed to <note>.claimed.<time>-<random>, a name of its own, which only one hook can do),
        deleted once it cannot be used (stale, unusable, closed item) or after the attach was committed, and put back when
        the attach fails (a busy ledger raises EngError and loses nothing). A claim that a crashed hook left for more than
        CLAIM_STALE seconds is put back (or removed when a newer pick exists) by the next call. The first hook of the work
        tree takes it, whichever session."""
        path = pending_path(self.common, self.tree_label)
        if not _TOKEN.match(str(session_id or "")):
            return ""
        self._reclaim_stale_claims(path)
        if not os.path.lexists(path) or _is_link(path):
            return ""
        import secrets

        claim = path.with_name(f"{path.name}.claimed.{_now()}-{secrets.token_hex(4)}")
        try:
            os.replace(path, claim)  # atomic: a second hook finds no note and attaches nothing
        except OSError:
            return ""

        def drop() -> None:
            try:
                os.unlink(claim)
            except OSError:
                pass

        def restore() -> None:
            try:
                try:
                    os.link(claim, path)  # a newer pick written meanwhile wins: never overwritten
                except FileExistsError:
                    pass
                drop()
            except OSError:
                pass

        try:
            if _is_link(claim):
                drop()
                return ""
            with open(claim, encoding="utf-8") as handle:
                note = json.loads(handle.read(4096))
            work_id, at = str(note["work"]), int(note["at"])
        except (ValueError, KeyError, TypeError):
            drop()  # not a note: it would send every later prompt to the ledger for nothing
            return ""
        except OSError:
            restore()
            return ""
        if not 0 <= _now() - at <= ttl or not WORK_ID.match(work_id):
            drop()
            return ""
        try:
            with self.tx():
                row = self._x("SELECT state, tree FROM work WHERE id=?", (work_id,)).fetchone()
                if row is None or row["state"] not in OPEN_STATES or row["tree"] != self.tree_label:
                    drop()
                    return ""
                self._attach(session_id, work_id, "picked")
                self._set_meta(  # in the same commit: the proof that this claim was used
                    USED_CLAIMS_KEY,
                    json.dumps(
                        [*self._used_claims(), self._claim_nonce(claim)][-USED_CLAIMS_KEPT:]
                    ),
                )
        except BaseException:
            restore()  # a busy ledger or a failed commit: the next hook gets the note
            raise
        drop()
        return work_id

    # -- raw access for state.hydrate -----------------------------------------------------------------------------------
    def _import_work(self, item: dict, tree: str) -> None:
        """Insert one item exported by state.export_state (inside the caller's transaction).

        state.json is committed, so every value is type-checked here: a wrong type is EngError "state-invalid" (never a
        plain TypeError or ValueError), a plan that is not a plain repository-relative path is dropped, and a checkpoint
        head that is not a commit id is dropped."""
        from .project import rel_path_ok

        if not isinstance(item, dict):
            raise _bad_import("a work item")
        work_id = _checked_id(item.get("id"))
        if _reserved_name(work_id):
            raise EngError(
                f"state.json names a work item {work_id!r}, which Windows cannot use as a folder name",
                code="state-invalid",
            )
        crit = normalize_criteria(_imp_list(item.get("criteria"), "criteria", of_dicts=False))
        cp = _imp_dict(item.get("checkpoint"), "checkpoint")
        files = cp.get("files") if isinstance(cp.get("files"), dict) else {}
        head = _imp_head(cp.get("head"))
        parent = item.get("parent") or None
        if parent is not None and not isinstance(parent, str):
            raise _bad_import("parent")
        if parent and not self._x("SELECT 1 FROM work WHERE id=?", (parent,)).fetchone():
            parent = None
        state = item.get("state") if item.get("state") in WORK_STATES else "paused"
        created = _imp_int(item.get("created"), "created")
        revision = max(_imp_int(item.get("revision"), "revision", 1), 1)
        updated = _imp_int(item.get("updated"), "updated", created)
        plan_raw = item.get("plan")
        plan = (
            _short_str(plan_raw, 300) if isinstance(plan_raw, str) and rel_path_ok(plan_raw) else ""
        )
        revisions = _imp_list(item.get("revisions"), "revisions")
        events = _imp_list(item.get("events"), "events")
        delivery = _imp_dict(item.get("delivery"), "delivery")
        checks = _imp_list(item.get("checks"), "checks")
        rev_rows = [
            (
                normalize_criteria(
                    _imp_list(rev.get("criteria"), "revision criteria", of_dicts=False) or crit
                ),
                max(_imp_int(rev.get("revision"), "revision", 1), 1),
                _imp_int(rev.get("at"), "revision at"),
            )
            for rev in revisions
        ]
        check_rows = [
            (
                _imp_list(check.get("argv"), "argv", of_dicts=False),
                _imp_int(check.get("started"), "started"),
                _imp_int(check.get("finished"), "finished"),
                _imp_int(check.get("plan_revision"), "plan_revision"),
            )
            for check in checks
        ]
        event_at = [_imp_int(ev.get("at"), "event at") for ev in events]
        cp_at = _imp_int(cp.get("at"), "checkpoint at")
        self._x(
            "INSERT INTO work(id, parent, objective, tree, state, revision, criteria, next_step, plan, issue, pr,"
            " branch, created, updated, start_head, start_files, start_truncated, start_fingerprint, origin)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'imported')",
            (
                work_id,
                parent,
                _nonempty(item.get("objective"), "objective"),
                tree,
                state,
                revision,
                _dumps(crit),
                short(str(item.get("next_step") or ""), NOTE_LIMIT),
                plan,
                _short_str(item.get("issue"), 300),
                _short_str(item.get("pr"), 300),
                _short_str(item.get("branch"), 300),
                created,
                updated,
                head,
                _dumps({str(k): str(v) for k, v in files.items()}),
                str(cp.get("fingerprint") or ""),
            ),
        )
        for rev, (rcrit, rev_number, rev_at) in zip(revisions, rev_rows, strict=True):
            self._x(
                "INSERT OR IGNORE INTO revisions(work, revision, at, reason, criteria) VALUES(?, ?, ?, ?, ?)",
                (
                    work_id,
                    rev_number,
                    rev_at,
                    short(str(rev.get("reason") or ""), NOTE_LIMIT),
                    _dumps(rcrit),
                ),
            )
        for ev, ev_at in zip(events, event_at, strict=True):
            kind = str(ev.get("kind") or "")
            if not _KIND.match(kind):
                continue
            payload = _bounded(ev.get("data"))
            # imported reviews and dispatch/observe evidence are shown, never counted (checks._countable_reviews trusted=True,
            # checks._role_dispatches): a committed state.json is another machine's claim, not this one's observation
            if kind in ("review", "dispatch", "observe"):
                body = json.loads(payload) if payload else None
                payload = _dumps({**(body if isinstance(body, dict) else {}), "imported": True})
            self._x(
                "INSERT INTO events(work, at, kind, note, data) VALUES(?, ?, ?, ?, ?)",
                (
                    work_id,
                    ev_at,
                    kind,
                    short(str(ev.get("note") or ""), NOTE_LIMIT),
                    payload,
                ),
            )
        if cp:
            self._x(
                "INSERT INTO checkpoints(work, at, head, fingerprint, files, truncated, next_step, note)"
                " VALUES(?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    work_id,
                    cp_at,
                    head,
                    str(cp.get("fingerprint") or ""),
                    _dumps({str(k): str(v) for k, v in files.items()}),
                    short(str(item.get("next_step") or ""), NOTE_LIMIT),
                    short(str(cp.get("note") or ""), NOTE_LIMIT),
                ),
            )
        for stage, fact in sorted(delivery.items(), key=lambda kv: str(kv[0])):
            if stage not in DELIVERY_STAGES or not isinstance(fact, dict):
                continue
            state_name = str(fact.get("state") or "")
            if not _KIND.match(state_name):
                continue
            self._x(
                "INSERT OR REPLACE INTO delivery(work, stage, state, ref, source, detail, at)"
                " VALUES(?, ?, ?, ?, 'imported', ?, 0)",
                (
                    work_id,
                    stage,
                    state_name,
                    _short_str(fact.get("ref"), 300),
                    short(str(fact.get("detail") or ""), NOTE_LIMIT),
                ),
            )
        for check, (argv, started, finished, plan_revision) in zip(checks, check_rows, strict=True):
            kind = check.get("kind") if check.get("kind") in CHECK_KINDS else "acceptance"
            outcome = check.get("outcome") if check.get("outcome") in OUTCOMES else "interrupted"
            exit_code = check.get("exit_code")
            if not isinstance(exit_code, int) or not -_INT_LIMIT < exit_code < _INT_LIMIT:
                exit_code = None
            self._x(
                "INSERT INTO checks(work, criterion, name, kind, argv, outcome, exit_code, started, finished,"
                " fingerprint, plan_revision, criterion_sha, recipe_sha256, artifact_path, artifact_sha256,"
                " run_id, invalidated, source) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 'imported')",
                (
                    work_id,
                    _short_str(check.get("criterion"), 20),
                    _short_str(check.get("name"), 128),
                    kind,
                    _dumps([str(a) for a in argv]),
                    outcome,
                    int(exit_code) if exit_code is not None else None,
                    started,
                    finished,
                    str(check.get("fingerprint") or ""),
                    plan_revision,
                    str(check.get("criterion_sha") or ""),
                    str(check.get("recipe_sha256") or ""),
                    _short_str(check.get("artifact_path"), 300),
                    str(check.get("artifact_sha256") or ""),
                    short(check.get("invalidated") or "", NOTE_LIMIT),
                ),
            )


def _is_link(path: Path) -> bool:
    """A symbolic link or a Windows junction (any reparse point); False when nothing is there."""
    import stat

    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _remove_link(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        if not _is_link(path):
            raise
        os.rmdir(
            path
        )  # a directory junction on Windows: rmdir removes the junction, not its target


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _next_check(criteria: list[dict], latest: list[dict]) -> dict | None:
    by_crit = {c["criterion"]: c for c in latest if c["criterion"]}
    for crit in criteria:
        check = by_crit.get(crit["key"])
        if check is None or not check["current"]:
            return {"criterion": crit["key"], "text": crit["text"]}
    for check in sorted(
        (c for c in latest if not c["criterion"] and c["name"]), key=lambda c: c["name"]
    ):
        if not check["current"]:
            return {"name": check["name"]}
    return None


def ledger_error(exc: BaseException) -> EngError:
    """An EngError for a sqlite failure: "ledger-busy" when another process holds the lock."""
    text = str(exc)
    if "locked" in text or "busy" in text:
        return EngError(
            "the ledger is busy (another claude-hr process is writing)",
            code="ledger-busy",
            hint="try again in a moment",
        )
    return EngError(f"the ledger cannot be used: {text[:200]}", code="ledger-corrupt")
