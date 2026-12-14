"""GitHub reconciliation for a work item (docs/ENGINEERING.md section 5): one issue and at most one pull request per work
item, updated in place, with people's edits preserved and every write safe to replay.

How it stays correct:

* **Binding.** Nothing is written unless the remote is the bound repository and `origin` agrees (`BINDING_MISMATCH`).
* **One record, found by marker.** Every record carries `MARKER` and one managed section between `BEGIN` and `END`. Before
  creating an issue the remote is searched for the marker, so a retry after a lost response finds what it already made.
  A pull request is found by its head branch. Text outside the managed section is never touched.
* **Human edits.** The section ends with a digest of the text this tool wrote, and the store keeps the hash of the
  section as last synchronized. A section whose hash differs from the stored one and whose digest no longer matches its
  text was edited by a person: that is a visible conflict, never an overwrite (`resolve_conflict` settles it either way).
  A section that changed but still carries a valid digest was written by this tool elsewhere (another clone, or a write
  whose response was lost), so it is updated unless it is at a newer revision. An edit between the read and the write
  is caught by the etag and is a conflict as well.
* **Offline and replay.** Every write is first put in the store's queue under an idempotency key (sha256 of the work
  ID, the operation, the payload hash and the base revision). An operation whose key is already done is not repeated;
  offline, it stays queued and `replay` retries the queue in order, stopping at the first `Offline`. A later operation
  for the same work item and record supersedes an earlier queued one, so a backlog writes once.
* **Delivery facts.** The candidate commit, CI, merge, release and deployment stay five separate facts; CI and merge are
  read from the remote (the checks of the candidate commit, the pull request), release and deploy only come from the
  caller. Nothing is invented: no checks means `unknown`.

* **Only a maintainer's record is adopted.** A record found by marker or head branch is used only when the remote says
  a maintainer (or the account `gh` is logged in as) opened it; anyone can file an issue that carries a guessable
  marker. A foreign match is reported in `SyncResult.conflicts` (with "untrusted": True) and a new record is made.

`render_record` refuses to produce text with a secret shape or an absolute path on this machine. The persistence is the `SyncStore` protocol; the ledger
implements it, `MemoryStore` is the in-memory one for tests. None of this is hook-safe: it is called from
`claude-hr-ctl eng sync` and may raise `EngError`.

Public entry points: `MARKER`, `BEGIN`, `END`, `split_managed`, `replace_managed`, `render_record`, `SyncStore`,
`MemoryStore`, `SyncResult`, `check_binding`, `idempotency_key`, `delivery_facts`, `sync_work`, `discover`, `replay`,
`resolve_conflict`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .errors import EngError
from .model import DELIVERY_STAGES, WORK_ID, short
from .remote import Conflict, Offline, Remote, RemoteError, RemoteIssue, RemotePR
from .state import has_absolute_path, scan_secrets

MARKER = "<!-- claude-hr-eng work={id} -->"
BEGIN = "<!-- claude-hr-eng:begin work={id} -->"
END = "<!-- claude-hr-eng:end -->"
DIGEST = "<!-- claude-hr-eng:digest={digest} -->"
DISCOVER_MARKER = "<!-- claude-hr-eng:discover sha={sha} -->"
LABEL_OUT_OF_SCOPE = "out-of-scope"
RECORD_LIMIT = 6000
ABSENT = "absent"  # the stored "hash" of a managed section a person removed and we agreed to keep removed

_DIGEST_RE = re.compile(r"<!-- claude-hr-eng:digest=([0-9a-f]{16}) -->")
_REVISION_RE = re.compile(r"^Last synchronized revision: (\d+)\s*$", re.M)
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}\Z")


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _secret_kind(text: str) -> str:
    # The one shared list of secret shapes (state.SECRET_PATTERNS), so state.json, the handoff and GitHub agree.
    kinds = scan_secrets(text)
    return kinds[0] if kinds else ""


def _refuse_secrets(*texts: str) -> None:
    for text in texts:
        kind = _secret_kind(text or "")
        if kind:
            raise EngError(
                f"refused: the text for GitHub contains something shaped like a {kind}",
                code="SECRET_IN_RECORD",
                hint="remove it from the work item, plan or note and run the command again",
            )


def _refuse_machine_paths(*texts: str) -> None:
    """A path on this machine (C:\\Users\\<name>\\..., /home/<name>/...) names a person and a layout: it never goes to
    GitHub, where the record may be public. state.json refuses the same paths."""
    for text in texts:
        # Markdown code spans and table cells must not hide a path: "`/home/alice/x`" is still a machine path.
        if has_absolute_path((text or "").replace("`", " ").replace("|", " ")):
            raise EngError(
                "refused: the text for GitHub contains an absolute path on this machine",
                code="PATH_IN_RECORD",
                hint="use a repository-relative path in the work item, plan or note and run the command again",
            )


def _norm(text: str) -> str:
    """Line endings and trailing blanks do not count: GitHub's web editor rewrites a body with CRLF."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def _need_work_id(work_id: str) -> str:
    if not isinstance(work_id, str) or not WORK_ID.match(work_id):
        raise EngError(f"not a work ID: {work_id!r}", code="BAD_WORK_ID")
    return work_id


# ---- the managed section ---------------------------------------------------------------------------------------------


def split_managed(body: str, work_id: str) -> tuple[str, str | None, str]:
    """(text before, managed inner text or None, text after). Without a complete section: (body, None, "")."""
    begin = BEGIN.format(id=work_id)
    start = body.find(begin)
    if start < 0:
        return body, None, ""
    stop = body.find(END, start + len(begin))
    if stop < 0:
        return body, None, ""
    return body[:start], body[start + len(begin) : stop], body[stop + len(END) :]


def _damaged(body: str, work_id: str) -> bool:
    """A begin marker without its end: someone cut the section apart."""
    return BEGIN.format(id=work_id) in body and split_managed(body, work_id)[1] is None


def replace_managed(body: str, work_id: str, text: str) -> str:
    """The body with the managed section's content replaced by `text` (a section is appended when there is none).

    Text outside the section is returned byte-for-byte, and applying the same text twice changes nothing.
    """
    _need_work_id(work_id)
    if END in text or ":begin work=" in text:
        raise EngError("the record text contains a section marker", code="SYNC_BAD_TEXT")
    inner = "\n" + text.strip("\n") + "\n"
    before, managed, after = split_managed(body, work_id)
    if managed is not None:
        return before + BEGIN.format(id=work_id) + inner + END + after
    if _damaged(body, work_id):
        raise EngError(
            "the managed section of this record is damaged (its end marker is gone)",
            code="SYNC_SECTION_DAMAGED",
            hint="restore or remove the claude-hr-eng markers on GitHub, then sync again",
        )
    if not body:
        sep = ""
    elif body.endswith("\n\n"):
        sep = ""
    elif body.endswith("\n"):
        sep = "\n"
    else:
        sep = "\n\n"
    return body + sep + BEGIN.format(id=work_id) + inner + END + "\n"


def _section(work_id: str, record: str) -> str:
    """The managed text: the search marker, the record and a digest of it (so a person's edit is detectable anywhere)."""
    record = record.strip("\n")
    return f"{MARKER.format(id=work_id)}\n{record}\n{DIGEST.format(digest=_digest(record))}"


def _digest(record: str) -> str:
    return _sha(_norm(record))[:16]


def _section_hash(inner: str | None) -> str:
    return ABSENT if inner is None else _sha(_norm(inner))


def _digest_valid(inner: str, work_id: str) -> bool:
    found = _DIGEST_RE.findall(inner)
    if len(found) != 1:
        return False
    marker = MARKER.format(id=work_id)
    text = _norm(inner)
    if not text.startswith(marker):
        return False
    record = text[len(marker) :]
    record = _DIGEST_RE.sub("", record)
    return _digest(record) == found[0]


def _section_revision(inner: str) -> int | None:
    match = _REVISION_RE.search(inner.replace("\r\n", "\n"))
    return int(match.group(1)) if match else None


# ---- the record --------------------------------------------------------------------------------------------------------


def _cell(value: Any, limit: int = 120) -> str:
    text = short(str(value if value is not None else ""), limit)
    # A cell may never close the table or forge a marker of ours.
    return text.replace("|", "\\|").replace("<!--", "&lt;!--").replace("-->", "--&gt;") or "-"


def _requirements(plan: dict | None) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for item in (plan or {}).get("requirements") or ():
        if not isinstance(item, dict):
            continue
        rid = item.get("id") or item.get("ID") or ""
        disp = item.get("disposition") or item.get("Disposition") or ""
        if rid:
            rows.append((str(rid), str(disp)))
    return rows


def _latest_checks(checks: Iterable[dict]) -> list[tuple[str, str, str]]:
    latest: dict[str, dict] = {}
    for check in checks or ():
        if not isinstance(check, dict):
            continue
        subject = check.get("criterion") or ("recipe:" + str(check.get("name") or ""))
        prior = latest.get(subject)
        if prior is None or (check.get("finished") or 0) >= (prior.get("finished") or 0):
            latest[subject] = check
    rows = []
    for subject in sorted(latest):
        check = latest[subject]
        argv = check.get("argv") or []
        # The command's name only: arguments can carry paths or values that do not belong on GitHub.
        program = str(argv[0]).replace("\\", "/").rsplit("/", 1)[-1] if argv else ""
        name = str(check.get("name") or program or check.get("kind") or "")
        outcome = str(check.get("outcome") or "")
        if check.get("invalidated"):
            outcome += " (invalidated)"
        elif check.get("current") is False:
            outcome += " (stale)"
        criterion = str(check.get("criterion") or "recipe")
        rows.append((criterion, name, outcome))
    return rows


def _render(work, plan, req_rows, check_rows, delivery, revision, cap_req, cap_chk) -> str:
    work_id = str(work.get("id"))
    lines = [
        f"**claude-hr engineering record** for work item `{_cell(work_id, 64)}` "
        "(generated: edit outside this section)",
        "",
        f"Last synchronized revision: {int(revision)}",
        "",
        f"- State: {_cell(work.get('state'), 40)}",
        f"- Objective: {_cell(work.get('objective'), 300)}",
        f"- Next action: {_cell(work.get('next_step') or work.get('next_action'), 300)}",
    ]
    if plan and plan.get("path"):
        rev = plan.get("revision") or plan.get("plan_revision")
        lines.append(
            f"- Plan: `{_cell(plan.get('path'), 160)}`" + (f" (revision {int(rev)})" if rev else "")
        )
    if req_rows:
        lines += ["", "| Requirement | Disposition |", "|---|---|"]
        lines += [f"| {_cell(r, 16)} | {_cell(d, 24)} |" for r, d in req_rows[:cap_req]]
        if len(req_rows) > cap_req:
            lines.append(f"| ... | {len(req_rows) - cap_req} more in the plan |")
    if check_rows:
        lines += ["", "| Criterion | Check | Outcome |", "|---|---|---|"]
        lines += [
            f"| {_cell(c, 24)} | {_cell(n, 60)} | {_cell(o, 40)} |"
            for c, n, o in check_rows[:cap_chk]
        ]
        if len(check_rows) > cap_chk:
            lines.append(f"| ... | {len(check_rows) - cap_chk} more | |")
    stages = [s for s in DELIVERY_STAGES if isinstance((delivery or {}).get(s), dict)]
    if stages:
        lines += ["", "| Delivery | State | Ref |", "|---|---|---|"]
        for stage in stages:
            fact = delivery[stage]
            lines.append(
                f"| {stage} | {_cell(fact.get('state'), 24)} | {_cell(fact.get('ref'), 80)} |"
            )
    return "\n".join(lines) + "\n"


def render_record(
    work: dict, plan: dict | None, checks: list[dict], delivery: dict, revision: int
) -> str:
    """The managed-section text for a work item: at most RECORD_LIMIT characters, deterministic, no command output.

    It names the last synchronized revision, the requirement IDs with their dispositions, the latest check per criterion
    (its name and outcome) and the delivery stages. Raises EngError `SECRET_IN_RECORD` when a value has a secret shape
    (state.SECRET_PATTERNS) and `PATH_IN_RECORD` when one holds an absolute path on this machine.
    """
    _need_work_id(str(work.get("id") or ""))
    # the whole objective is scanned BEFORE any cell cuts it: a token that straddles the cut would no longer match a pattern
    _refuse_secrets(str(work.get("objective") or ""))
    _refuse_machine_paths(str(work.get("objective") or ""))
    req_rows = _requirements(plan)
    check_rows = _latest_checks(checks)
    text = ""
    for cap_req, cap_chk in ((80, 60), (40, 30), (15, 10), (5, 3), (0, 0)):
        text = _render(work, plan, req_rows, check_rows, delivery, revision, cap_req, cap_chk)
        if len(text) <= RECORD_LIMIT:
            break
    if (
        len(text) > RECORD_LIMIT
    ):  # only a pathological plan path or objective gets here; _cell bounds them anyway
        text = text[: RECORD_LIMIT - 20].rsplit("\n", 1)[0] + "\n(truncated)\n"
    _refuse_secrets(text)
    _refuse_machine_paths(text)
    return text


# ---- persistence -------------------------------------------------------------------------------------------------------


class SyncStore(Protocol):
    """What sync needs to remember between runs. The ledger implements it; MemoryStore is for tests.

    `get_link` returns every field ever saved for the work item (at least issue, pr, issue_hash, pr_hash,
    last_revision). `enqueue` returns False when the key is already known, in any state. `pending` returns the
    entries in state "pending" in the order they were enqueued, each {key, work, op, payload, base_revision, state,
    error, remote_ref}. `mark` sets the state: done, conflict, failed or superseded.
    """

    def get_link(self, work_id: str) -> dict | None: ...

    def save_link(self, work_id: str, **fields: Any) -> None: ...

    def enqueue(
        self, key: str, work_id: str, op: str, payload: dict, base_revision: int
    ) -> bool: ...

    def pending(self) -> list[dict]: ...

    def mark(self, key: str, state: str, *, error: str = "", remote_ref: str = "") -> None: ...


class MemoryStore:
    """An in-memory SyncStore (tests, and the shape the ledger follows)."""

    def __init__(self) -> None:
        self.links: dict[str, dict] = {}
        self.queue: dict[str, dict] = {}

    def get_link(self, work_id: str) -> dict | None:
        link = self.links.get(work_id)
        return dict(link) if link is not None else None

    def save_link(self, work_id: str, **fields: Any) -> None:
        link = self.links.setdefault(
            work_id,
            {"issue": None, "pr": None, "issue_hash": "", "pr_hash": "", "last_revision": 0},
        )
        link.update(fields)

    def enqueue(self, key: str, work_id: str, op: str, payload: dict, base_revision: int) -> bool:
        if key in self.queue:
            return False
        self.queue[key] = {
            "key": key,
            "work": work_id,
            "op": op,
            "payload": json.loads(json.dumps(payload)),
            "base_revision": int(base_revision),
            "state": "pending",
            "error": "",
            "remote_ref": "",
        }
        return True

    def pending(self) -> list[dict]:
        return [dict(entry) for entry in self.queue.values() if entry["state"] == "pending"]

    def mark(self, key: str, state: str, *, error: str = "", remote_ref: str = "") -> None:
        entry = self.queue[key]
        entry["state"] = state
        entry["error"] = error
        if remote_ref:
            entry["remote_ref"] = remote_ref

    def state_of(self, key: str) -> str:
        return self.queue[key]["state"] if key in self.queue else ""


# ---- results ------------------------------------------------------------------------------------------------------------


@dataclass
class SyncResult:
    issue: RemoteIssue | None = None
    pr: RemotePR | None = None
    actions: list[str] = field(
        default_factory=list
    )  # "issue:create #1", "pr:update #2", "issue:queued" ...
    conflicts: list[dict] = field(default_factory=list)  # {work, target, ref, detail}
    queued: list[str] = field(default_factory=list)  # idempotency keys still pending
    delivery: dict = field(default_factory=dict)  # {stage: {state, ref, detail}}
    errors: list[str] = field(default_factory=list)  # RemoteError messages (short and fixed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue.to_dict() if self.issue else None,
            "pr": self.pr.to_dict() if self.pr else None,
            "actions": list(self.actions),
            "conflicts": [dict(c) for c in self.conflicts],
            "queued": list(self.queued),
            "delivery": json.loads(json.dumps(self.delivery)),
            "errors": list(self.errors),
        }


def check_binding(
    remote: Remote,
    binding_repo: str | None,
    origin_repo: str | None,
    *,
    require_origin: bool | None = None,
) -> None:
    """Refuse (BINDING_MISMATCH) unless the remote is the bound repository and origin agrees. `origin_repo` None means
    origin is missing or not a GitHub URL: refused when `require_origin` (default: the remote's own `requires_origin`,
    True for the real GitHub transport, so `eng sync` writes only where `eng bind check` agrees; the in-memory fixture
    accepts an unknown origin)."""
    bound = (binding_repo or "").strip()
    if not bound:
        raise EngError(
            "GitHub synchronization is not enabled for this project",
            code="BINDING_MISMATCH",
            hint="set [github] repo in .claude/hr-eng.toml (reviewed like code) or enroll with --github OWNER/REPO",
        )
    if (remote.repo or "").lower() != bound.lower():
        raise EngError(
            f"the remote is {remote.repo}, but this project is bound to {bound}",
            code="BINDING_MISMATCH",
            hint="run `claude-hr-ctl eng bind check`",
        )
    if require_origin is None:
        require_origin = bool(getattr(remote, "requires_origin", False))
    if origin_repo is None and require_origin:
        raise EngError(
            f"origin is missing or not a GitHub URL, so it cannot confirm that this clone belongs to {bound}",
            code="BINDING_MISMATCH",
            hint=f"point origin at github.com/{bound}, then run `claude-hr-ctl eng bind check`",
        )
    if origin_repo is not None and origin_repo.lower() != bound.lower():
        raise EngError(
            f"origin points at {origin_repo or 'nothing'}, but this project is bound to {bound}",
            code="BINDING_MISMATCH",
            hint="run `claude-hr-ctl eng bind check`",
        )


def idempotency_key(work_id: str, op: str, payload_hash: str, base_revision: int) -> str:
    return _sha("\0".join((work_id, op, payload_hash, str(int(base_revision)))))


def _payload_hash(payload: dict) -> str:
    return _sha(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _need_branch(name: str, what: str) -> str:
    if not _BRANCH.match(name or "") or ".." in name:
        raise EngError(
            f"not a branch name: {name!r}", code="BAD_BRANCH", hint=f"pass a valid {what}"
        )
    return name


# ---- executing one queued operation ------------------------------------------------------------------------------------


def _assess(inner: str | None, link: dict, target: str, number: int, work_id: str, revision: int):
    """("write" | "keep" | "conflict", detail) for the managed section currently on the remote."""
    linked = link.get(target) == number
    stored = str(link.get(f"{target}_hash") or "") if linked else ""
    kept = int(link.get(f"{target}_kept_rev", -1)) if linked else -1
    current = _section_hash(inner)
    if stored and current == stored:
        return ("keep", "") if revision <= kept else ("write", "")
    if inner is None:
        if stored:
            return (
                "conflict",
                "the managed section was removed on GitHub since the last synchronization",
            )
        return "write", ""
    if not _digest_valid(inner, work_id):
        return "conflict", "the managed section was edited on GitHub since the last synchronization"
    remote_rev = _section_revision(inner)
    if remote_rev is not None and remote_rev > revision:
        return (
            "conflict",
            f"GitHub holds revision {remote_rev}, newer than this revision {revision}",
        )
    return "write", ""


class _Ops:
    """Uniform access to the issue or the pull request of a remote."""

    def __init__(self, remote: Remote, target: str) -> None:
        self.remote = remote
        self.target = target

    def get(self, number: int):
        return (
            self.remote.get_issue(number) if self.target == "issue" else self.remote.get_pr(number)
        )

    def update(self, number: int, body: str, etag: str):
        if self.target == "issue":
            return self.remote.update_issue(number, body, expect_etag=etag)
        return self.remote.update_pr(number, body, expect_etag=etag)


def _get_linked(ops: _Ops, number: Any):
    if not number:
        return None
    try:
        return ops.get(int(number))
    except RemoteError as exc:
        if exc.status == 404:
            return None
        raise


def _record_conflict(store, result, entry, target, record, detail) -> None:
    work_id = entry["work"]
    store.save_link(
        work_id,
        **{
            target: record.number,
            f"{target}_conflict": detail,
            f"{target}_conflict_rev": int(entry["base_revision"]),
        },
    )
    store.mark(entry["key"], "conflict", error=detail, remote_ref=f"#{record.number}")
    result.conflicts.append(
        {"work": work_id, "target": target, "ref": f"#{record.number}", "detail": detail}
    )
    result.actions.append(f"{target}:conflict #{record.number}")


def _report_untrusted(
    remote: Remote, result: SyncResult, work_id: str, target: str, how: str
) -> None:
    """Records the last find_* passed over because a stranger opened them: shown, never adopted (G1)."""
    numbers = getattr(remote, "untrusted", None) or ()
    for number in numbers:
        what = "issue" if target in ("issue", "discover") else "pull request"
        result.conflicts.append(
            {
                "work": work_id,
                "target": target,
                "ref": f"#{int(number)}",
                "detail": f"{what} #{int(number)} {how} but was not opened by a maintainer: not adopted",
                "untrusted": True,
            }
        )
        result.actions.append(f"{target}:ignored #{int(number)}")


def _upsert(remote: Remote, store: SyncStore, entry: dict, result: SyncResult):
    target = entry["op"]
    work_id = entry["work"]
    payload = entry["payload"]
    revision = int(entry["base_revision"])
    section = payload["section"]
    ops = _Ops(remote, target)
    link = store.get_link(work_id) or {}
    record = _get_linked(ops, link.get(target))
    if record is None:
        if target == "issue":
            record = remote.find_issue(MARKER.format(id=work_id))
            _report_untrusted(remote, result, work_id, target, "carries our marker")
        elif payload.get("head"):
            record = remote.find_pr(payload["head"])
            _report_untrusted(remote, result, work_id, target, "is on our head branch")
    if record is None:
        body = replace_managed("", work_id, section)
        if target == "issue":
            record = remote.create_issue(payload["title"], body)
        elif payload.get("create_pr") and payload.get("head"):
            record = remote.create_pr(
                payload["title"], body, payload["head"], payload.get("base") or "main", True
            )
        else:
            store.mark(entry["key"], "done")
            result.actions.append("pr:none")
            return None
        store.save_link(
            work_id,
            **{
                target: record.number,
                f"{target}_hash": _section_hash(split_managed(body, work_id)[1]),
                f"{target}_conflict": "",
                "last_revision": max(revision, int(link.get("last_revision") or 0)),
            },
        )
        store.mark(entry["key"], "done", remote_ref=f"#{record.number}")
        result.actions.append(f"{target}:create #{record.number}")
        return record

    if _damaged(record.body, work_id):
        _record_conflict(
            store, result, entry, target, record, "the managed section's end marker was removed"
        )
        return record
    inner = split_managed(record.body, work_id)[1]
    verdict, detail = _assess(inner, link, target, record.number, work_id, revision)
    if verdict == "conflict":
        _record_conflict(store, result, entry, target, record, detail)
        return record
    if verdict == "keep":
        store.mark(entry["key"], "done", remote_ref=f"#{record.number}")
        result.actions.append(f"{target}:kept #{record.number}")
        return record
    new_body = replace_managed(record.body, work_id, section)
    if new_body != record.body:
        try:
            record = ops.update(record.number, new_body, record.etag)
        except Conflict:
            _record_conflict(
                store,
                result,
                entry,
                target,
                record,
                "the record changed on GitHub between the read and the write",
            )
            return record
        result.actions.append(f"{target}:update #{record.number}")
    else:
        result.actions.append(f"{target}:unchanged #{record.number}")
    store.save_link(
        work_id,
        **{
            target: record.number,
            f"{target}_hash": _section_hash(split_managed(new_body, work_id)[1]),
            f"{target}_conflict": "",
            "last_revision": max(revision, int(link.get("last_revision") or 0)),
        },
    )
    store.mark(entry["key"], "done", remote_ref=f"#{record.number}")
    return record


def _discover_exec(remote: Remote, store: SyncStore, entry: dict, result: SyncResult):
    payload = entry["payload"]
    issue = remote.find_issue(payload["marker"])
    _report_untrusted(remote, result, entry["work"], "discover", "carries our discovery marker")
    if issue is None:
        issue = remote.create_issue(payload["title"], payload["body"], payload["labels"])
        result.actions.append(f"discover:create #{issue.number}")
    else:
        result.actions.append(f"discover:exists #{issue.number}")
    store.mark(entry["key"], "done", remote_ref=f"#{issue.number}")
    return issue


def _drain(remote: Remote, store: SyncStore, result: SyncResult, work_id: str | None = None):
    """Run the pending queue in order (only `work_id`'s entries when given); stop at the first Offline."""
    entries = [e for e in store.pending() if work_id is None or e["work"] == work_id]
    touched: dict[tuple[str, str], Any] = {}
    for index, entry in enumerate(entries):
        op = entry["op"]
        if op in ("issue", "pr") and any(
            later["work"] == entry["work"] and later["op"] == op for later in entries[index + 1 :]
        ):
            store.mark(entry["key"], "superseded")
            continue
        if (entry["payload"].get("repo") or "").lower() != remote.repo.lower():
            store.mark(entry["key"], "failed", error="queued for another repository")
            result.errors.append(f"{op}: queued for another repository")
            continue
        try:
            if op in ("issue", "pr"):
                touched[(entry["work"], op)] = _upsert(remote, store, entry, result)
            elif op == "discover":
                touched[(entry["work"], op)] = _discover_exec(remote, store, entry, result)
            else:
                store.mark(entry["key"], "failed", error="unknown operation")
                continue
        except Offline:
            result.actions.append(f"{op}:queued")
            break
        except RemoteError as exc:
            store.mark(entry["key"], "failed", error=str(exc))
            result.errors.append(f"{op}: {exc}")
    result.queued = [e["key"] for e in store.pending() if work_id is None or e["work"] == work_id]
    return touched


# ---- delivery -------------------------------------------------------------------------------------------------------------

_DONE_OK = ("success", "skipped", "neutral")
_BAD = ("failure", "cancelled")


def _fact(state: str, ref: str = "", detail: str = "") -> dict[str, str]:
    return {"state": state, "ref": ref, "detail": short(detail, 200) if detail else ""}


def delivery_facts(
    remote: Remote,
    pr: RemotePR | None,
    given: dict | None = None,
    required_checks: Sequence[str] = (),
) -> dict[str, dict[str, str]]:
    """The delivery stages, read from the remote where they live there. Offline reads give `unknown`, never a guess.

    candidate: `recorded` with the commit (the caller's, else the PR head). ci: from the checks of that commit;
    `failure` if a required check failed, `pending` while a required one is missing, queued or in progress, `success`
    when all required ones passed (without required checks: all checks), `unknown` with no checks. merge: from the PR
    (`none`, `open`, `closed`, `merged`). release and deploy: only when the caller passes them.
    """
    given = dict(given or {})
    out: dict[str, dict[str, str]] = {}
    cand = given.get("candidate") if isinstance(given.get("candidate"), dict) else None
    sha = str((cand or {}).get("ref") or "") or (pr.head_sha if pr else "")
    if sha:
        detail = str((cand or {}).get("detail") or (pr.head if pr else ""))
        if pr and pr.head_sha and pr.head_sha != sha:
            detail = f"{detail}; the pull request head is {pr.head_sha[:12]}".strip("; ")
        out["candidate"] = _fact("recorded", sha, detail)
    else:
        out["candidate"] = _fact("none", "", "no candidate commit yet")

    if not sha:
        out["ci"] = _fact("unknown", "", "no candidate commit to read checks for")
    else:
        try:
            checks = remote.checks(sha)
        except Offline:
            checks = None
        except (RemoteError, ValueError):
            checks = []
        if checks is None:
            out["ci"] = _fact("unknown", sha, "GitHub could not be reached")
        else:
            out["ci"] = _ci_fact(sha, checks, required_checks)

    if pr is None:
        out["merge"] = _fact("none", "", "no pull request")
    else:
        detail = f"into {pr.base}" + (" (draft)" if pr.draft and pr.state == "open" else "")
        out["merge"] = _fact(pr.state, f"#{pr.number}", detail)

    for stage in ("release", "deploy"):
        fact = given.get(stage)
        if isinstance(fact, dict):
            out[stage] = _fact(
                str(fact.get("state") or "unknown"),
                str(fact.get("ref") or ""),
                str(fact.get("detail") or ""),
            )
    return out


def _ci_fact(sha: str, checks: list, required_checks: Sequence[str]) -> dict[str, str]:
    by_name = {c.name: c for c in checks}
    names = sorted({c.name for c in checks if c.required} | set(required_checks))
    if names:
        failed = [n for n in names if n in by_name and by_name[n].state in _BAD]
        waiting = [n for n in names if n not in by_name or by_name[n].state not in _DONE_OK + _BAD]
        passed = len(names) - len(failed) - len(waiting)
        if failed:
            return _fact("failure", sha, "required check failed: " + ", ".join(failed))
        if waiting:
            missing = [n for n in waiting if n not in by_name]
            detail = f"{passed}/{len(names)} required checks passed; waiting: " + ", ".join(waiting)
            if missing:
                detail += " (not reported yet: " + ", ".join(missing) + ")"
            return _fact("pending", sha, detail)
        return _fact("success", sha, f"{len(names)}/{len(names)} required checks passed")
    if not checks:
        return _fact("unknown", sha, "no checks reported for this commit")
    if any(c.state in _BAD for c in checks):
        bad = sorted(c.name for c in checks if c.state in _BAD)
        return _fact("failure", sha, "check failed: " + ", ".join(bad))
    if any(c.state not in _DONE_OK for c in checks):
        return _fact("pending", sha, "checks still running")
    return _fact("success", sha, f"{len(checks)} checks passed (none marked required)")


# ---- entry points --------------------------------------------------------------------------------------------------------


def _title(work: dict) -> str:
    objective = short(str(work.get("objective") or ""), 90)
    return f"[{work['id']}] {objective}".strip()


def sync_work(
    remote: Remote,
    store: SyncStore,
    work: dict,
    *,
    plan: dict | None,
    checks: list[dict],
    delivery: dict,
    revision: int,
    binding_repo: str | None,
    origin_repo: str | None,
    create_pr: bool = False,
    head: str = "",
    base: str = "main",
    now: int = 0,
    required_checks: Sequence[str] = (),
) -> SyncResult:
    """Bring the work item's issue (and pull request, when there is or should be one) up to this revision.

    Safe to repeat: the same checkpoint writes nothing the second time; offline, the writes stay queued (result.queued).
    Raises EngError BINDING_MISMATCH, SECRET_IN_RECORD, PATH_IN_RECORD, BAD_WORK_ID or BAD_BRANCH before any remote
    call.
    """
    check_binding(remote, binding_repo, origin_repo)
    work_id = _need_work_id(str(work.get("id") or ""))
    if head:
        _need_branch(head, "head branch")
        _need_branch(base, "base branch")
    record = render_record(work, plan, checks, delivery, revision)
    title = _title(work)
    _refuse_secrets(title, str(work.get("objective") or ""))
    _refuse_machine_paths(title, str(work.get("objective") or ""))
    section = _section(work_id, record)
    result = SyncResult()
    link = store.get_link(work_id) or {}

    ops = [("issue", {"repo": remote.repo, "title": title, "section": section})]
    if head or link.get("pr"):
        ops.append(
            (
                "pr",
                {
                    "repo": remote.repo,
                    "title": title,
                    "section": section,
                    "head": head,
                    "base": base,
                    "create_pr": bool(create_pr),
                },
            )
        )
    for op, payload in ops:
        key = idempotency_key(work_id, op, _payload_hash(payload), revision)
        if not store.enqueue(key, work_id, op, payload, revision):
            if key not in {e["key"] for e in store.pending()}:
                result.actions.append(f"{op}:already-handled")
    touched = _drain(remote, store, result, work_id)
    result.issue = touched.get((work_id, "issue"))
    result.pr = touched.get((work_id, "pr"))
    link = store.get_link(work_id) or {}
    for name in ("issue", "pr"):
        # An unresolved conflict stays visible on every run until resolve_conflict settles it.
        detail = link.get(f"{name}_conflict")
        if detail and not any(
            c["target"] == name and not c.get("untrusted") for c in result.conflicts
        ):
            ref = f"#{link.get(name)}" if link.get(name) else ""
            result.conflicts.append({"work": work_id, "target": name, "ref": ref, "detail": detail})
    if not result.queued:
        try:
            if result.issue is None and link.get("issue"):
                result.issue = _get_linked(_Ops(remote, "issue"), link["issue"])
            if result.pr is None and link.get("pr"):
                result.pr = _get_linked(_Ops(remote, "pr"), link["pr"])
        except (Offline, RemoteError):
            pass
        if now:
            store.save_link(work_id, synced_at=int(now))
    result.delivery = delivery_facts(remote, result.pr, delivery, required_checks)
    return result


def discover(
    remote: Remote,
    store: SyncStore,
    work_id: str,
    title: str,
    body: str,
    *,
    binding_repo: str | None,
    origin_repo: str | None,
    now: int = 0,
) -> RemoteIssue | None:
    """File out-of-scope work found during `work_id` as a SEPARATE issue labelled `out-of-scope` that links back.

    The same title and body give the same issue (a content-hash marker), even after a lost response. Offline: the
    operation is queued for `replay` and None is returned.
    """
    check_binding(remote, binding_repo, origin_repo)
    _need_work_id(work_id)
    title = short(title, 200)
    if not title:
        raise EngError("a discovery needs a title", code="SYNC_BAD_TEXT")
    _refuse_secrets(title, body)
    _refuse_machine_paths(title, body)
    digest = _sha(_norm(title) + "\n" + _norm(body))[:16]
    marker = DISCOVER_MARKER.format(sha=digest)
    link = store.get_link(work_id) or {}
    back = f"Found while working on `{work_id}`"
    if link.get("issue"):
        back += f" (#{int(link['issue'])})"
    back += "; out of scope for that work item."
    safe_body = (body or "").replace("<!--", "&lt;!--").rstrip()
    full = (safe_body + "\n\n" if safe_body else "") + back + "\n\n" + marker + "\n"
    payload = {
        "repo": remote.repo,
        "title": title.replace("<!--", "&lt;!--"),
        "body": full,
        "marker": marker,
        "labels": [LABEL_OUT_OF_SCOPE],
    }
    key = idempotency_key(work_id, "discover", digest, 0)
    result = SyncResult()
    if not store.enqueue(key, work_id, "discover", payload, 0) and key not in {
        e["key"] for e in store.pending()
    }:
        try:
            return remote.find_issue(marker)
        except Offline:
            return None
    pending = [e for e in store.pending() if e["key"] == key]
    try:
        issue = _discover_exec(remote, store, pending[0], result)
    except Offline:
        return None
    found = list((store.get_link(work_id) or {}).get("discovered") or [])
    if issue.number not in found:
        store.save_link(work_id, discovered=found + [issue.number])
    return issue


def replay(
    remote: Remote,
    store: SyncStore,
    *,
    binding_repo: str | None,
    origin_repo: str | None,
    now: int = 0,
) -> SyncResult:
    """Retry every queued operation in order: each key once, superseded ones skipped, stop at the first Offline."""
    check_binding(remote, binding_repo, origin_repo)
    result = SyncResult()
    touched = _drain(remote, store, result)
    for (_work, op), record in touched.items():
        if op == "issue" and record is not None:
            result.issue = record
        elif op == "pr" and record is not None:
            result.pr = record
    return result


def resolve_conflict(
    remote: Remote,
    store: SyncStore,
    work_id: str,
    *,
    take: str,
    binding_repo: str | None,
    origin_repo: str | None,
    record: str | None = None,
    revision: int | None = None,
    target: str | None = None,
    now: int = 0,
) -> SyncResult:
    """Settle a recorded conflict on the issue and/or the pull request (`target` None: each that has one).

    take="remote": the person's section becomes the agreed base and stays as it is until a later revision is synced.
    take="local": the section is overwritten with `record` (a render_record text) at `revision`; text outside it is
    kept, and an edit between the read and the write is again a conflict.
    """
    check_binding(remote, binding_repo, origin_repo)
    _need_work_id(work_id)
    if take not in ("remote", "local"):
        raise EngError("take must be 'remote' or 'local'", code="SYNC_BAD_TAKE")
    if take == "local" and (record is None or revision is None):
        raise EngError("take=local needs the current record and its revision", code="SYNC_BAD_TAKE")
    link = store.get_link(work_id) or {}
    targets = [target] if target else [t for t in ("issue", "pr") if link.get(f"{t}_conflict")]
    if not targets:
        raise EngError(f"no conflict is recorded for {work_id}", code="SYNC_NO_CONFLICT")
    result = SyncResult()
    for name in targets:
        if name not in ("issue", "pr"):
            raise EngError("target must be 'issue' or 'pr'", code="SYNC_BAD_TAKE")
        ops = _Ops(remote, name)
        current = _get_linked(ops, link.get(name))
        if current is None:
            raise EngError(f"the linked {name} was not found on GitHub", code="SYNC_NOT_FOUND")
        if take == "remote":
            inner = split_managed(current.body, work_id)[1]
            kept = int(link.get(f"{name}_conflict_rev") or link.get("last_revision") or 0)
            store.save_link(
                work_id,
                **{
                    f"{name}_hash": _section_hash(inner),
                    f"{name}_kept_rev": kept,
                    f"{name}_conflict": "",
                },
            )
            result.actions.append(f"{name}:kept-remote #{current.number}")
        else:
            _refuse_secrets(record or "")
            new_body = replace_managed(current.body, work_id, _section(work_id, record or ""))
            try:
                updated = ops.update(current.number, new_body, current.etag)
            except Conflict:
                detail = "the record changed on GitHub between the read and the write"
                store.save_link(work_id, **{f"{name}_conflict": detail})
                result.conflicts.append(
                    {"work": work_id, "target": name, "ref": f"#{current.number}", "detail": detail}
                )
                result.actions.append(f"{name}:conflict #{current.number}")
                continue
            store.save_link(
                work_id,
                **{
                    f"{name}_hash": _section_hash(split_managed(new_body, work_id)[1]),
                    f"{name}_kept_rev": -1,
                    f"{name}_conflict": "",
                    "last_revision": max(int(revision or 0), int(link.get("last_revision") or 0)),
                },
            )
            current = updated
            result.actions.append(f"{name}:overwrite #{current.number}")
        if name == "issue":
            result.issue = current
        else:
            result.pr = current
    return result
