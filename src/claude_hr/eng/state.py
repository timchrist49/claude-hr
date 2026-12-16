"""The shared, sanitized form of the ledger: docs/handoff/state.json, schema 1 (docs/ENGINEERING.md section 4).

`export_state` turns the local ledger into exactly the documented shape: work items with criteria, revision history, the
last 20 events, the latest check per criterion or recipe check (with "current" and "why_stale", never output text or a run
id), delivery facts, the last checkpoint's compact manifest, the synchronization summary, observed models per role and the
plan IDs seen. It is deterministic (sorted keys and lists, no generation time) and passes through `sanitize`, which refuses
any string with a secret shape (the message names the field and the kind of secret, never the value), cuts notes to 400
characters, rewrites absolute paths under the work tree as repo-relative ones and refuses any other absolute path, and drops
None values (so an item without a parent has no "parent" key: readers use .get). `hydrate` rebuilds a fresh clone's ledger
from it: imported checks have source "imported" and are never current, an item that already exists keeps the local
version, and a second call creates nothing.

SECRET_PATTERNS is the one list of secret shapes: sync.render_record and the handoff files use scan_secrets too. A state
whose values have the wrong type or range (a revision "x", Infinity, a checkpoint that is a list) is refused by hydrate
as "state-invalid", naming the work item and the field, never the value.

Limits: secret detection is pattern based (see SECRET_PATTERNS); a command argument that is an absolute path outside the
work tree is exported as its file name, and one that embeds such a path as "<absolute path>"; pending synchronizations are
summarized but not imported (their payloads are not shared, the sync module re-derives them).

Public entry points: scan_secrets, has_absolute_path, sanitize, export_state, hydrate, HydrateReport, SECRET_PATTERNS.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .errors import EngError
from .model import SCHEMA_VERSION, WORK_ID, short

MAX_WORK_ITEMS = 2000  # state.json is read on every session start: a file of a million tiny items is refused, not imported

NOTE_KEYS = frozenset({"note", "detail", "reason", "because", "evidence", "error", "why_stale"})
NOTE_LIMIT = 400
EVENT_LIMIT = 20
HYPOTHESIS_LIMIT = 20  # failed hypotheses kept per work item (the events keep only the last EVENT_LIMIT of all kinds)
LOCAL_ONLY_DELIVERY = ("ci",)  # delivery stages never written to state.json (see export_state)

# The one list of secret shapes for everything the engineering workflow shares: state.json (export_state), the GitHub
# record (sync.render_record) and the handoff files (handoff imports scan_secrets). Shapes only, no entropy guessing.
_SECRET_KEYWORD = (
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)"
)
# A value that is a reference, not a secret: ${VAR}, $VAR, <placeholder>, {template}, %VAR%, a *** mask.
_NOT_A_VALUE = r"(?![$<{%*(])"
SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), "GitHub fine-grained token"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}"), "Anthropic key"),
    (re.compile(r"\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{20,}"), "OpenAI-style key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key id"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"), "private key"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), "Google API key"),
    (re.compile(r"\b[sr]k_live_[0-9A-Za-z]{16,}"), "Stripe live key"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}"), "npm token"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), "GitLab token"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), "JWT"),
    # a digit, or one run without hyphens: "bearer authentication-and-authorization" in an objective is prose
    (
        re.compile(
            r"(?i)\bbearer\s+(?:(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{20,}|[A-Za-z0-9._~+/=]{20,})"
        ),
        "bearer token",
    ),
    (
        re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:" + _NOT_A_VALUE + r"[^/\s@]+@"),
        "credentials in a URL",
    ),
    # KEY=value (DB_PASSWORD=..., AWS_SECRET_ACCESS_KEY=..., MYSQL_PWD=...): six characters or more. "key: value" is how
    # prose is written too ("Secret: rotate weekly"), so after a colon the value needs a digit and eight characters, or
    # twenty characters.
    (
        re.compile(
            r"(?i)(?<!\w)(?:\w*_)?" + _SECRET_KEYWORD + r"(?:_\w*)?[\"']?\s*"
            r"(?:=\s*[\"']?" + _NOT_A_VALUE + r"[^\s\"'&,;]{6,}"
            r"|:\s*[\"']?"
            + _NOT_A_VALUE
            + r"(?:(?=[^\s\"'&,;]*\d)[^\s\"'&,;]{8,}|[^\s\"'&,;]{20,}))"
        ),
        "password or token assignment",
    ),
]

# An absolute path that is not under the work tree: a drive letter, a UNC share, or a posix path under a filesystem root
# (only real roots: "GET /api/v1/users" in a criterion is a URL path, not a machine path, and must not block the handoff)
_POSIX_ROOTS = (
    "home|Users|root|tmp|var|etc|opt|usr|mnt|srv|private|Volumes|proc|run|media|snap|nix|"
    "bin|sbin|lib|lib64|dev|sys|boot|workspace|workspaces|builds|data"
)
_ABS_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"(?:^|[\s\"'=(\[,])\\\\[^\\\s]+\\"),
    re.compile(
        r"(?<![A-Za-z0-9._~-])/(?:(?:" + _POSIX_ROOTS + r")(?:/|$|[\s\"'),\]>*])|[A-Za-z]/)"
    ),
)


def scan_secrets(text: str) -> list[str]:
    """The labels (sorted, unique) of the secret shapes found in `text` (the shared list: SECRET_PATTERNS)."""
    found = {label for pattern, label in SECRET_PATTERNS if pattern.search(text or "")}
    return sorted(found)


def _has_abs(text: str) -> bool:
    return any(p.search(text) for p in _ABS_PATTERNS)


def has_absolute_path(text: str) -> bool:
    """True when `text` holds a machine path (a drive letter, a UNC share or a path under a filesystem root)."""
    return _has_abs(text or "")


def _root_regex(root: Path | str | None) -> re.Pattern[str] | None:
    if root is None:
        return None
    base = os.path.abspath(str(root)).rstrip("\\/")
    forms = sorted({base, base.replace("\\", "/")}, key=len, reverse=True)
    alternatives = "|".join(re.escape(f) for f in forms)
    flags = re.IGNORECASE if os.name == "nt" else 0
    tail = r"(?:[\\/]([^\s\"'<>|]*))?(?![^\s\\/\"'<>|])"
    return re.compile("(?:" + alternatives + ")" + tail, flags)


def _relative(text: str, regex: re.Pattern[str] | None) -> str:
    if regex is None:
        return text

    def repl(m: re.Match[str]) -> str:
        rest = (m.group(1) or "").replace("\\", "/").strip("/")
        return rest or "."

    return regex.sub(repl, text)


def sanitize(obj: Any, *, root: Path | str | None = None, _where: str = "") -> Any:
    """A copy of `obj` safe to share: secrets refused (EngError "secret-in-state"), notes cut to 400 characters, absolute
    paths under `root` made repo-relative, other absolute paths refused (EngError "absolute-path-in-state"), None values
    dropped from objects, keys sorted."""
    return _clean(obj, _root_regex(root), _where or "state", "")


def _clean(obj: Any, regex, where: str, key: str) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k in sorted(obj, key=str):
            value = obj[k]
            if value is None:
                continue
            out[str(k)] = _clean(value, regex, f"{where}.{k}", str(k))
        return out
    if isinstance(obj, (list, tuple)):
        return [_clean(v, regex, f"{where}[{i}]", key) for i, v in enumerate(obj)]
    if isinstance(obj, bool) or isinstance(obj, (int, float)):
        return obj
    text = str(obj)
    labels = scan_secrets(text)
    if labels:
        raise EngError(
            f"refusing to share {where}: it looks like a {labels[0]}",
            code="secret-in-state",
            hint=(
                "ledger notes cannot be edited: cancel the work item that holds it "
                "(claude-hr-ctl eng work cancel ID --note T) and open it again without the secret "
                "(claude-hr-ctl eng work new); rotate the secret itself, it was written down"
            ),
        )
    text = _relative(text, regex)
    if _has_abs(text):
        raise EngError(
            f"refusing to share {where}: it contains an absolute path outside the work tree",
            code="absolute-path-in-state",
        )
    if key in NOTE_KEYS:
        text = short(text, NOTE_LIMIT)
    return text


# ---- export -----------------------------------------------------------------------------------------------------------
def _portable_path(value: str, item_root: Path | None, out_root: Path | None) -> str:
    """A path in its {out} or repo-relative form; "" when it is absolute somewhere else."""
    text = str(value or "")
    if not text:
        return ""
    if text.startswith("{out}"):
        return text.replace("\\", "/")
    if not (os.path.isabs(text) or _has_abs(text)):
        return text.replace("\\", "/")
    for base, prefix in ((out_root, "{out}/"), (item_root, "")):
        if base is None:
            continue
        try:
            rel = os.path.relpath(os.path.abspath(text), str(base))
        except ValueError:
            continue
        if not rel.startswith("..") and not os.path.isabs(rel):
            rel = rel.replace("\\", "/")
            return prefix + rel if rel != "." else (prefix.rstrip("/") or ".")
    return ""


def _portable_arg(value: str, item_root: Path | None, out_root: Path | None) -> str:
    text = str(value)
    if os.path.isabs(text):
        kept = _portable_path(text, item_root, out_root)
        return kept or os.path.basename(text.rstrip("\\/")) or "<absolute path>"
    regex = _root_regex(item_root) if item_root is not None else None
    text = _relative(text, regex)
    return "<absolute path>" if _has_abs(text) else text


_CHECK_KEYS = (
    "criterion",
    "name",
    "kind",
    "outcome",
    "exit_code",
    "started",
    "finished",
    "fingerprint",
    "plan_revision",
    "criterion_sha",
    "recipe_sha256",
    "artifact_sha256",
    "source",
    "invalidated",
    "current",
    "why_stale",
)


def _ci_event(event: dict) -> bool:
    """The `delivery` event `set_delivery` writes for a CI fact ("ci=success <sha>"): as stale as the fact itself."""
    return event["kind"] == "delivery" and str(event["note"]).startswith(
        tuple(f"{s}=" for s in LOCAL_ONLY_DELIVERY)
    )


def export_state(ledger, *, now: int | None = None, ids_seen=()) -> dict:
    """The sanitized state.json object of `ledger` (docs/ENGINEERING.md section 4). `now` is accepted for callers that
    pass a clock; the shape has no generation time, so it is not written (the file stays byte-stable)."""
    del now
    fingerprints: dict[str, str | None] = {}
    work = []
    for item in ledger.list_work(here_only=False):
        label = item["tree"]
        if label not in fingerprints:
            snap = ledger.snapshot_of(label)
            fingerprints[label] = snap.digest if snap else None
        item_root = ledger.tree_path(label)
        row = ledger._row(item["id"])
        checks = []
        for check in ledger._latest(row, fingerprints[label], None, None):
            out_root = None
            if check.get("run_id"):
                try:
                    out_root = ledger.run_dir(item["id"], check["run_id"])
                except EngError:
                    out_root = None
            entry = {k: check.get(k) for k in _CHECK_KEYS}
            entry["argv"] = [_portable_arg(a, item_root, out_root) for a in check.get("argv") or []]
            entry["artifact_path"] = _portable_path(
                check.get("artifact_path") or "", item_root, out_root
            )
            checks.append(entry)
        checks.sort(key=lambda c: (c["criterion"], c["name"]))
        cp = ledger.last_checkpoint(item["id"])
        if cp is None:
            start = ledger.start_snapshot(item["id"])
            cp = {**start, "note": "start of the work item"}
        # CI is a fact about one commit: it stays in the local ledger and is read again from GitHub (`eng ci`), because a
        # tracked state.json would show a stale "success" at the next commit
        delivery = {
            stage: {"state": fact["state"], "ref": fact["ref"], "detail": fact["detail"]}
            for stage, fact in ledger.delivery(item["id"]).items()
            if stage not in LOCAL_ONLY_DELIVERY
        }
        hypotheses = [
            {"text": h["text"], "evidence": h["evidence"], "at": h["at"]}
            for h in ledger.hypotheses(item["id"])[-HYPOTHESIS_LIMIT:]
        ]
        work.append(
            {
                "id": item["id"],
                "parent": item["parent"],
                "objective": item["objective"],
                "state": item["state"],
                "revision": item["revision"],
                "next_step": item["next_step"],
                "tree_label": label,
                "plan": item["plan"] or "",
                "issue": item["issue"] or "",
                "pr": item["pr"] or "",
                "branch": item["branch"] or "",
                "created": item["created"],
                "updated": item["updated"],
                "criteria": item["criteria"],
                "revisions": ledger.revisions(item["id"]),
                "events": [
                    {k: ev[k] for k in ("seq", "kind", "note", "at", "data")}
                    for ev in ledger.events(item["id"], EVENT_LIMIT)
                    if not _ci_event(ev)
                ],
                "checks": checks,
                "delivery": delivery,
                "hypotheses": hypotheses,
                "checkpoint": {
                    "head": cp.get("head", ""),
                    "fingerprint": cp.get("fingerprint", ""),
                    "files": dict(sorted((cp.get("files") or {}).items())),
                    "note": cp.get("note", ""),
                    "at": cp.get("at", 0),
                },
            }
        )
    rows = ledger.sync_rows()
    try:
        last_synced = int(ledger.get_meta("last_synced_revision", "0") or 0)
    except ValueError:
        last_synced = 0
    sync = {
        "last_synced_revision": last_synced,
        "pending": [
            {"key": r["key"], "work": r["work"], "op": r["op"], "state": r["state"]}
            for r in rows
            if r["state"] in ("pending", "failed")
        ],
        "conflicts": [
            {"work": r["work"], "detail": r["error"] or r["op"]}
            for r in rows
            if r["state"] == "conflict"
        ],
    }
    totals: dict[tuple, dict] = {}
    for m in ledger.models():
        key = (m["role"], m["requested"], m["resolved"], m["source"])
        agg = totals.setdefault(
            key,
            {
                "role": m["role"],
                "requested": m["requested"],
                "resolved": m["resolved"],
                "source": m["source"],
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_write": 0,
            },
        )
        for k in ("input_tokens", "output_tokens", "cache_read", "cache_write"):
            agg[k] += int(m[k])
    state = {
        "schema": SCHEMA_VERSION,
        "generated_by": "claude-hr",
        "work": work,
        "sync": sync,
        "models": [totals[k] for k in sorted(totals)],
        "ids_seen": sorted({str(i) for i in ids_seen or ()}),
    }
    return sanitize(state, root=ledger.top)


def dumps_state(state: dict) -> str:
    """The canonical text of state.json: sorted keys, two-space indent, LF, final newline."""
    return json.dumps(state, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ---- hydrate ----------------------------------------------------------------------------------------------------------
@dataclass
class HydrateReport:
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _invalid(msg: str) -> EngError:
    return EngError(f"state.json is not usable: {msg}", code="state-invalid")


def hydrate(ledger, state: dict, *, tree: str | None = None) -> HydrateReport:
    """Rebuild work items from a shared state into `ledger` (one transaction). Items already present keep the local
    version (a conflict when the revisions differ); items of another worktree label get tree "" (not here)."""
    if not isinstance(state, dict):
        raise _invalid("not an object")
    schema = state.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise _invalid("no schema number")
    if schema > SCHEMA_VERSION:
        raise EngError(
            f"state.json has schema {schema}, newer than this claude-hr understands ({SCHEMA_VERSION})",
            code="state-too-new",
            hint="upgrade claude-hr on this machine",
        )
    items = state.get("work") or []
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise _invalid("work is not a list of objects")
    if len(items) > MAX_WORK_ITEMS:
        raise _invalid(f"{len(items)} work items (at most {MAX_WORK_ITEMS})")
    for item in items:
        if not isinstance(item.get("id"), str) or not WORK_ID.match(item["id"]):
            raise _invalid(f"bad work ID {str(item.get('id'))[:70]!r}")
        if item.get("parent") is not None and not isinstance(item["parent"], str):
            raise _invalid(f"work {item['id']}: parent is not a work ID")
    label = ledger.tree_label if tree is None else tree
    report = HydrateReport()
    pending = sorted(items, key=lambda i: i["id"])
    ids_in_state = {i["id"] for i in pending}
    with ledger.tx():
        done: set[str] = set()
        while pending:
            progressed = False
            rest = []
            for item in pending:
                parent = item.get("parent")
                if parent and parent in ids_in_state and parent not in done:
                    rest.append(item)
                    continue
                _hydrate_one(ledger, item, label, report)
                done.add(item["id"])
                progressed = True
            if not progressed:  # a parent cycle: import the rest without waiting for parents
                for item in rest:
                    _hydrate_one(ledger, item, label, report)
                break
            pending = rest
        models = state.get("models") or []
        if isinstance(models, list) and models:
            import hashlib

            digest = hashlib.sha256(
                json.dumps(models, sort_keys=True, default=str).encode()
            ).hexdigest()
            if ledger.get_meta("imported_models") != digest:
                for i, m in enumerate(models):
                    if not isinstance(m, dict):
                        continue
                    try:
                        ledger.record_model(
                            str(m.get("role") or ""),
                            str(m.get("requested") or ""),
                            str(m.get("resolved") or ""),
                            input_tokens=m.get("input_tokens") or 0,
                            output_tokens=m.get("output_tokens") or 0,
                            cache_read=m.get("cache_read") or 0,
                            cache_write=m.get("cache_write") or 0,
                            source="imported",
                        )
                    except _HOSTILE as exc:
                        raise _invalid(
                            f"models[{i}] has the wrong type or range ({type(exc).__name__})"
                        ) from None
                ledger._set_meta("imported_models", digest)
    for name in ("created", "skipped", "conflicts"):
        getattr(report, name).sort()
    return report


# What a value of the wrong type or range raises on its way into the ledger (int("x"), int(inf), [].get, ...).
_HOSTILE = (TypeError, ValueError, AttributeError, OverflowError, KeyError)


def _int_ok(value: Any) -> bool:
    if value is None or value == "" or value is False:
        return True
    try:
        int(value)
    except _HOSTILE:
        return False
    return True


def _bad_field(item: dict) -> str:
    """The first field of an imported item whose type the ledger cannot take ("" when the shape is fine)."""
    for key in ("revision", "created", "updated"):
        if not _int_ok(item.get(key)):
            return key
    for key in ("checkpoint", "delivery"):
        if item.get(key) and not isinstance(item.get(key), dict):
            return key
    if not _int_ok((item.get("checkpoint") or {}).get("at")):
        return "checkpoint.at"
    for key in ("revisions", "events", "hypotheses"):
        value = item.get(key)
        if value and not isinstance(value, list):
            return key
    for i, entry in enumerate(item.get("hypotheses") or []):
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(k) or "", str) for k in ("text", "evidence")
        ):
            return f"hypotheses[{i}]"
    for key in ("revisions", "events"):
        for i, entry in enumerate(item.get(key) or []):
            if not isinstance(entry, dict):
                return f"{key}[{i}]"
            for sub in ("revision", "at"):
                if not _int_ok(entry.get(sub)):
                    return f"{key}[{i}].{sub}"
    return ""


def _hydrate_one(ledger, item: dict, label: str, report: HydrateReport) -> None:
    work_id = item["id"]
    try:
        local = ledger.get(work_id)
    except EngError as exc:
        if exc.code != "unknown-work":
            raise
        local = None
    if local is not None:
        try:
            theirs = int(item.get("revision") or 0)
        except _HOSTILE as exc:
            raise _invalid(
                f"work {work_id}: revision is not a number ({type(exc).__name__})"
            ) from None
        if int(local["revision"]) != theirs:
            report.conflicts.append(work_id)
        else:
            report.skipped.append(work_id)
        return
    tree = label if item.get("tree_label") == label else ""
    bad = _bad_field(item)
    if bad:
        raise _invalid(f"work {work_id}: {bad} has the wrong type or range")
    try:
        ledger._import_work(item, tree)
    except EngError as exc:
        if exc.code in ("ledger-busy",):
            raise
        raise _invalid(f"work {work_id}: {exc}") from None
    except _HOSTILE as exc:
        # The message names the work item and the kind of error, never the hostile value itself.
        raise _invalid(
            f"work {work_id}: a field has the wrong type or range ({type(exc).__name__})"
        ) from None
    have = {(h["text"], h["evidence"]) for h in ledger.hypotheses(work_id)}
    for entry in (
        item.get("hypotheses") or []
    ):  # failed approaches beyond the imported events: shown, never evidence
        # the ledger stores the words with their whitespace collapsed: compare and insert the same way, and skip an entry
        # with nothing left (state.json is untrusted: one empty entry must not undo the import of every work item)
        text = " ".join(str(entry.get("text") or "").split())
        why = " ".join(str(entry.get("evidence") or "").split())
        if text and why and (short(text, 400), short(why, 400)) not in have:
            ledger.hypothesis(work_id, text, why)
            have.add((short(text, 400), short(why, 400)))
    report.created.append(work_id)
