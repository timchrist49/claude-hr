"""Running a project's trusted checks, recording the evidence, and computing what blocks "finished" (V9-CHECKS, R1).

This is the module that must never say "done" while the build is broken (docs/ENGINEERING.md section 2, "Finish"):

* `run_checks` runs the applicable checks of the trusted recipe (`.claude/hr-verify.toml`) through verify's own runner
  (no shell, scrubbed environment, timeout, output cap) with a fresh `{out}` folder per run, and records every check in
  the ledger BEFORE it starts (outcome `interrupted`), so a kill or Ctrl-C mid-run never leaves a "passed" behind. The
  fingerprint is taken before and after each check: a check that edits the tree it judges is `tree_changed`. A check with
  `needs` runs only when each needed check passed in this run and its artifact still has the recorded sha256; the needed
  artifacts are hashed again after it ran. An untrusted recipe runs nothing.
* `record_criterion` runs one ad hoc command for one criterion of a work item and records it the same way.
* `compute_blockers` applies EVERY rule of "Finish": the item's state and open children, each criterion, the recipe's
  trust, every applicable required recipe check (test, build, package and smoke for a root item; lint and test for a linked
  child of an OPEN parent in the same work tree, the hotfix rule; a child in another worktree passes the root kinds, and an
  item whose parent is no longer open is judged as a root), artifacts (a check with `needs` must have run against the
  latest row of what it needs), a changed or deleted check definition without a review, fired oversight triggers (only
  when the caller passes them) and, for a root item, every blocker of plan.check_plan for its linked plan or, in an
  enrolled project, the authoritative plan. A green unit test never hides a failed or missing build: build, package and
  smoke checks are required whether or not a criterion names them. When the list of changed paths was cut (too many
  changes), every check scoped by `paths` applies (fail closed).
* `finish` marks the item locally_checked only without blockers; `status` and `next_check` say what is current, what is
  stale and why, and the exact command a person types next.

Limits and readings (see the deviations in the V9-CHECKS report):
* model.OUTCOMES has no "skipped": a skipped check is recorded as `could_not_run` with the local tail
  "skipped: <reason>" and an event of kind `skipped`; it still blocks (RECIPE_CHECK_SKIPPED).
* A recipe check without `kind` gets one from its name (build, package, smoke, acceptance), else `test`, so an old recipe
  stays required instead of silently counting for nothing.
* Plan blockers gate a root item only: a hotfix child of an open parent inherits its parent's plan link, and closing an
  unrelated fix must not wait for the plan (the parent's finish still checks it).
* A check-definition review is a ledger event of kind `review` whose data has subject `check-definition`; `record_review`
  writes one with the recipe sha it reviewed. A rejecting verdict never clears anything.
* The fingerprint is the ledger's (fingerprint.ignore_for), so evidence recorded here and judged by the ledger agree.
* Codes of this module (not in model.BLOCKER_CODES): REQUIREMENT_WITHOUT_CRITERION (a root item that links a plan, while
  a requirement of it is open or in-progress and no criterion of an item of that same plan that is not cancelled names it),
  RECIPE_BUILD_NOT_CHECKED (a warning from `unchecked_builds`: a build or package check without `produces`, or that no
  check `needs`) and the plan module's PLAN_DONE_WITH_OPEN_REQUIREMENTS.
* A root item finished with no recipe file at all still finishes (a new private repository has none) but carries
  CRITERIA_ONLY_NOTICE: printed, stored as a `criteria_only` event and shown in the handoff; `recipe_notice(top)` gives the
  same words to a caller that only has the folder.
* REVIEW_EVIDENCE_NOT_DONE and REVIEW_NO_NEXT_ACTION block a root item that links a plan (`findings`) only when the plan
  was materially changed since the item's last recorded plan review, or since its first check (`review_findings`,
  `review_baseline`); otherwise they are advice. REVIEW_UNCLAIMED_FILES is advice only: no requirement has a Files list.
* Evidence records the revision of the linked plan, else of the authoritative plan of an enrolled project, else 0.

Errors are EngError: bad-state, no-recipe, unknown-check, unknown-criterion, empty, bad-argv, tree-unavailable and the
ledger's own codes. Hook-safe entry points (no subprocess beyond git, no network): load_recipe, compute_blockers,
status, next_check.

Public entry points: load_recipe, run_checks, record_criterion, compute_blockers, finish, status, next_check,
record_review, effective_kind, requirement_findings, unchecked_builds, review_findings, recipe_notice, RecipeState,
CheckOutcome, RunReport, FinishResult, StatusReport.
"""

from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import fingerprint as fp
from .errors import EngError
from .model import OPEN_STATES, Blocker, CheckRecord, short

CTL = "claude-hr-ctl"
RECIPE_REL = ".claude/hr-verify.toml"
ROOT_KINDS = (
    "test",
    "build",
    "package",
    "smoke",
)  # what a root item claims: the whole deliverable works
CHILD_KINDS = (
    "lint",
    "test",
)  # what a hotfix child claims: its own fix, without waiting for a broken build
TIERS = ("fast", "full")
SKIP_PREFIX = "skipped: "
NOT_RUN_PREFIX = "not run: "
MISSING_PREFIX = "ARTIFACT_MISSING: "
CHANGED_PREFIX = "ARTIFACT_CHANGED: "
WHY_PREFIX = "why: "
# Only these verdicts approve. Anything else (including a spelling nobody anticipated, such as "needs-work") does NOT clear a
# trigger or CHECK_DEFINITION_CHANGED, and the newest review of a subject decides: a later rejection cancels an earlier approval.
APPROVING = frozenset({"approved", "approve", "accepted", "pass", "passed", "ok", "lgtm"})
# oversight trigger name -> the `eng review record --subject` that answers it
TRIGGER_SUBJECTS = {
    "milestone": "milestone",
    # a milestone review does not answer these: it must name the subject (D13: one approval must not clear them all)
    "conflicting-evidence": "conflicting-evidence",
    "failed-hypotheses": "failed-hypotheses",
    "scope-change": "plan",
    "plan-review-due": "plan",
    "requirements-intake": "plan",
    "check-definition-changed": "check-definition",
}
_REVISION_EVENTS = ("opened", "revised", "resumed")
# a review that was claimed but not backed by a dispatch of one of these roles (or evidence the person gave) is stored under
# this verdict: it does not approve and does not cancel an earlier approval
SELF_APPROVED = "self_approved"
INDEPENDENT_ROLES = ("reviewer", "plan-reviewer", "architect")
_EVENT_SCAN = 5000


# ---- results ------------------------------------------------------------------------------------------------------------
@dataclass
class RecipeState:
    path: str  # repo-relative: .claude/hr-verify.toml
    exists: bool
    trusted: bool
    recipe: Any = None  # verify.Recipe when it parsed
    sha256: str = ""  # of the exact bytes that were parsed and judged
    error: str = ""  # why it is unusable (invalid file); empty otherwise
    trust: str = "no-config"  # verify.trust_state: no-config, invalid, untrusted, modified, trusted

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "exists": self.exists,
            "trusted": self.trusted,
            "sha256": self.sha256,
            "error": self.error,
            "trust": self.trust,
            "checks": [c.name for c in combined_checks(self.recipe, "full")] if self.recipe else [],
        }


@dataclass
class CheckOutcome:
    name: str  # the recipe check name ("" for a criterion check)
    criterion: str  # the criterion key ("" for a recipe check)
    kind: str
    outcome: str  # model.OUTCOMES
    exit_code: int | None
    seconds: float
    note: str  # why, in one line (skip reason, unmet need, mismatch); empty for a plain pass
    argv: list[str]
    fingerprint: str  # before the run
    artifact_path: str = ""
    artifact_sha256: str = ""
    run_id: str = ""
    seq: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RunReport:
    run_id: str
    outcomes: list[CheckOutcome] = field(default_factory=list)
    blockers: list[Blocker] = field(default_factory=list)
    not_run: list[dict] = field(
        default_factory=list
    )  # {name, reason}: not applicable to this change

    @property
    def ok(self) -> bool:
        return not self.blockers and all(o.outcome == "passed" for o in self.outcomes)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "ok": self.ok,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "blockers": [b.to_dict() for b in self.blockers],
            "not_run": list(self.not_run),
        }


@dataclass
class FinishResult:
    ok: bool
    blockers: list[Blocker]
    warnings: list[str]
    state: str  # locally_checked, not_verified (was locally_checked, evidence no longer holds) or the ledger state
    fingerprint: str
    notice: str = ""  # CRITERIA_ONLY_NOTICE when a root item was finished with no recipe (stored in the ledger too)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "blockers": [b.to_dict() for b in self.blockers],
            "warnings": list(self.warnings),
            "state": self.state,
            "fingerprint": self.fingerprint,
            "notice": self.notice,
        }


@dataclass
class StatusReport:
    work_id: str
    state: str
    root: bool
    fingerprint: str
    recipe: dict
    criteria: list[dict]
    checks: list[dict]
    blockers: list[Blocker]
    next: dict | None

    def to_dict(self) -> dict:
        return {
            "work_id": self.work_id,
            "state": self.state,
            "root": self.root,
            "fingerprint": self.fingerprint,
            "recipe": self.recipe,
            "criteria": self.criteria,
            "checks": self.checks,
            "blockers": [b.to_dict() for b in self.blockers],
            "next": self.next,
        }


# ---- small helpers ------------------------------------------------------------------------------------------------------
def _now() -> int:
    return int(time.time())


def _cmd(parts) -> str:
    """A command line a person can paste into bash or PowerShell (single quotes where needed)."""
    import shlex

    return shlex.join([str(p) for p in parts])


def effective_kind(check) -> str:
    """The check's `kind`, or one guessed from its name: build, package, smoke, acceptance, else test. A guess never says
    lint, so an old recipe without kinds keeps every check required (the stricter reading)."""
    kind = getattr(check, "kind", "") or ""
    if kind:
        return kind
    name = str(getattr(check, "name", "")).lower()
    for word, guess in (
        ("smoke", "smoke"),
        ("package", "package"),
        ("wheel", "package"),
        ("archive", "package"),
        ("build", "build"),
        ("compile", "build"),
        ("accept", "acceptance"),
    ):
        if word in name:
            return guess
    return "test"


def combined_checks(recipe, tier: str = "full") -> list:
    """The checks of a tier in order: "fast" is the fast tier, "full" the fast tier then the full tier (a name listed in
    both runs once, at its first place)."""
    if recipe is None:
        return []
    if tier not in TIERS:
        raise EngError(f"unknown tier {str(tier)[:20]!r}: use fast or full", code="bad-state")
    items = list(recipe.fast) + (list(recipe.full) if tier == "full" else [])
    seen: set[str] = set()
    out = []
    for check in items:
        if check.name in seen:
            continue
        seen.add(check.name)
        out.append(check)
    return out


def _open_parent(ledger, item: dict) -> dict | None:
    """The item's parent when it is still open (active or paused), else None. A parent that is cancelled, finished,
    unknown or unreadable gives no child gate: such an item is judged as a root (an imported or later-cancelled parent
    must not weaken its gate)."""
    parent = item.get("parent")
    if not parent or ledger is None:
        return None
    try:
        row = ledger.get(parent)
    except EngError:
        return None
    return row if row.get("state") in OPEN_STATES else None


def _gate(ledger, item: dict) -> tuple[bool, tuple[str, ...]]:
    """(judged as a root, the recipe kinds it must pass). A linked child of an open parent in the SAME work tree gets the
    hotfix gate (lint and test), because the parent's finish later gates that tree; a child in another worktree passes the
    root kinds itself, because the parent's finish cannot see its tree."""
    if (
        ledger is None
    ):  # no ledger to ask: the item's own link decides (the old reading, used by required_checks)
        return (not item.get("parent"), _required_kinds(item))
    parent = _open_parent(ledger, item)
    if parent is None:
        return True, ROOT_KINDS
    if parent.get("tree_label") != item.get("tree_label"):
        return False, ROOT_KINDS
    return False, CHILD_KINDS


def _required_kinds(item: dict) -> tuple[str, ...]:
    return CHILD_KINDS if item.get("parent") else ROOT_KINDS


def _applies(check, changed, truncated: bool) -> bool:
    """Whether `check` applies to this change. When the list of changed paths was cut (too many changes), a check
    scoped by `paths` cannot be ruled out, so it applies (fail closed)."""
    from .. import verify

    if truncated and getattr(check, "paths", None):
        return True
    return verify.applies(check, changed)


def _changed(ledger, work_id: str) -> tuple[list[str], bool]:
    """The changed paths of the item and whether that list is incomplete."""
    info = getattr(ledger, "changed_paths_info", None)
    if info is not None:
        return info(work_id)
    return ledger.changed_paths(work_id), False


def _item_top(ledger, item: dict, top) -> Path | None:
    if top is not None:
        return Path(top)
    return ledger.tree_path(item["tree_label"])


def _fingerprint(top: Path | None) -> str | None:
    if top is None:
        return None
    try:
        return fp.fingerprint(top)
    except EngError:
        return None


def _env_allow():
    """verify.env_allow from the claude-hr configuration (the same exemptions `verify run` and the gate honour)."""
    try:
        from .. import config as hrconfig

        value = hrconfig.load().get("verify.env_allow", []) or []
        return value if isinstance(value, (list, tuple, str)) else ()
    except Exception:  # noqa: BLE001 - a broken user config must not stop the checks; the deny-list still applies
        return ()


def _plan_revision(top: Path | None, item: dict) -> int:
    """The revision of the item's linked plan, else of the project's authoritative plan (an item without an explicit link
    still works under that plan), else 0."""
    if top is None:
        return 0
    rel = item.get("plan") or _authoritative_plan(top) or ""
    if not rel:
        return 0
    try:
        from . import plan as planmod

        return int(planmod.load_plan(top, rel).revision or 0)
    except Exception:  # noqa: BLE001 - information only, never a validity condition
        return 0


def _needs_closure(checks: list, name: str) -> list[str]:
    """`name` and every check it needs (transitively), in recipe order: what `--only` must name to run it."""
    by_name = {c.name: c for c in checks}
    wanted: set[str] = set()
    stack = [name]
    while stack:
        current = stack.pop()
        if current in wanted or current not in by_name:
            continue
        wanted.add(current)
        stack.extend(by_name[current].needs)
    return [c.name for c in checks if c.name in wanted]


def _run_command(work_id: str, names: list[str]) -> str:
    parts = [CTL, "eng", "check", "run", "--work", work_id]
    for name in names:
        parts += ["--only", name]
    return _cmd(parts)


def _record_command(work_id: str, key: str, argv: list[str] | None) -> str:
    tail = _cmd(argv) if argv else "ARGV..."
    return f"{_cmd([CTL, 'eng', 'check', 'record', work_id, key])} -- {tail}"


def _own_argv(row: dict | None) -> list[str] | None:
    """The argv of a check row to suggest running again: only one this clone executed itself. A row imported from a
    committed state.json carries whatever a pushed file said, so it is never turned into a command to run."""
    if not row or row.get("source") != "executed":
        return None
    return row.get("argv") or None


def _first_line(text: str, limit: int = 200) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return short(line, limit)
    return ""


def _marker(tail: str, limit: int = 300) -> str:
    """The last non-empty line of a stored tail: where the reason marker sits (the ledger keeps the END of a tail)."""
    for line in reversed(str(tail or "").splitlines()):
        if line.strip():
            return short(line, limit)
    return ""


def _tail_with(output: str, marker: str) -> str:
    """The output tail with `marker` as its last line, sized so the ledger's 600-character cut keeps the marker."""
    from .ledger import TAIL_LIMIT

    marker = short(marker, 300) if marker else ""
    if not marker:
        return output or ""
    room = TAIL_LIMIT - len(marker) - 1
    body = (output or "")[-room:] if room > 0 and output else ""
    return f"{body}\n{marker}" if body else marker


# ---- the recipe -----------------------------------------------------------------------------------------------------------
def load_recipe(top) -> RecipeState:
    """The recipe of the work tree at `top` and whether a person trusted exactly these bytes. Never runs anything and never
    raises for a bad file: an invalid or untrusted recipe is reported, not run."""
    from .. import paths, verify

    root = Path(top)
    try:
        loaded = verify.load_checked(root)
    except ValueError as exc:  # VerifyConfigError: invalid, unreadable, not a regular file
        sha = ""
        try:
            sha = _sha256_file(verify.config_path(root))
        except OSError:
            pass
        return RecipeState(RECIPE_REL, True, False, None, sha, short(str(exc), 400), "invalid")
    if loaded.data is None:
        return RecipeState(RECIPE_REL, False, False, None, "", "", "no-config")
    trust = verify.trust_state_of(root, paths.state_dir(), loaded.data)
    return RecipeState(
        RECIPE_REL, True, trust == "trusted", loaded.recipe, loaded.sha256 or "", "", trust
    )


def _sha256_file(path) -> str:
    """sha256 of the first MB of a REGULAR file. Raises OSError for anything else: the bytes go through verify's bounded
    reader, so a committed link to a FIFO or /dev/ptmx is never opened for a read that would block the Stop hook."""
    import hashlib

    from .. import verify

    data, _more = verify._read_file(path, 1 << 20)
    return hashlib.sha256(data).hexdigest()


def _untrusted_blocker(rs: RecipeState) -> Blocker:
    if rs.error:
        detail = f"{RECIPE_REL} is invalid, so none of its checks can run: {rs.error}"
        action = f"fix {RECIPE_REL}, then review and trust it: {CTL} verify trust (in a terminal)"
    elif rs.trust == "modified":
        detail = f"{RECIPE_REL} changed since a person trusted it, so its commands were not run"
        action = (
            f"review the change, then run {CTL} verify trust in a terminal (not inside Claude Code)"
        )
    else:
        detail = f"nobody trusted {RECIPE_REL}, so its commands were not run"
        action = f"review {RECIPE_REL}, then run {CTL} verify trust in a terminal (not inside Claude Code)"
    return Blocker("RECIPE_UNTRUSTED", RECIPE_REL, detail, action)


# ---- running --------------------------------------------------------------------------------------------------------------
def _require_runnable(item: dict) -> None:
    if item["state"] not in ("active", "locally_checked"):
        hint = (
            f"{CTL} eng resume {item['id']} --note T --next T"
            if item["state"] == "paused"
            else "open a new work item"
        )
        raise EngError(
            f"{item['id']} is {item['state']}; checks run only for an active item",
            code="bad-state",
            hint=hint,
        )


def _execute(
    ledger,
    top: Path,
    record: CheckRecord,
    check,
    *,
    out_dir,
    total_timeout_s: float,
    env_allow,
    needed: list[tuple[str, str, str]],
    produces: str,
) -> tuple[CheckOutcome, str | None]:
    """Record `record` as interrupted, run `check`, then record how it ended. `needed` is (name, produces, sha) of each
    artifact this check consumes; `produces` the artifact it makes (placeholder form). Returns the outcome and the
    fingerprint after the run (None when git could not answer)."""
    from .. import verify

    seq = ledger.begin_check(record)
    started = time.monotonic()
    try:
        result = verify.run(
            top,
            [check],
            total_timeout_s=max(float(total_timeout_s), 1.0),
            env_allow=env_allow,
            out_dir=out_dir,
        )
    except BaseException as exc:
        # Ctrl-C, a SIGTERM turned into SystemExit, or a crash: the row says interrupted, never passed
        try:
            ledger.end_check(
                seq,
                outcome="interrupted",
                exit_code=None,
                finished=_now(),
                tail=f"interrupted: {type(exc).__name__}",
            )
        except Exception:  # noqa: BLE001 - the row already says interrupted from begin_check
            pass
        raise
    seconds = time.monotonic() - started
    res = result.results[0] if result.results else None
    note, marker = "", ""
    exit_code: int | None
    output = ""
    if res is None:
        outcome, exit_code = "could_not_run", None
        note = "not started: the time budget ran out"
        marker = NOT_RUN_PREFIX + note
    else:
        exit_code = res.rc
        output = res.output or ""
        if res.launch_failed:
            outcome = "could_not_run"
            note = _first_line(res.output) or f"exit {res.rc}"
            marker = NOT_RUN_PREFIX + note
        elif res.timed_out:
            outcome = "timeout"
            note = f"timed out after {res.seconds:.0f}s"
            marker = WHY_PREFIX + note
        elif res.rc == 0:
            outcome = "passed"
        else:
            outcome = "failed"
            note = res.note or f"exit {res.rc}"
            marker = WHY_PREFIX + res.note if res.note else ""
    after = _fingerprint(top)
    if after is None:
        if outcome == "passed":
            outcome = "could_not_run"
            note = "the work tree could not be fingerprinted after the run"
            marker = NOT_RUN_PREFIX + note
    elif after != record.fingerprint and outcome != "could_not_run":
        outcome = "tree_changed"
        note = "the check changed the work tree it judges (a check must not edit what it checks)"
        marker = WHY_PREFIX + note
    art_path, art_sha = record.artifact_path, ""
    if produces:
        target = verify.artifact_path(top, produces, out_dir)
        art_sha = (verify.artifact_sha256(target) if target is not None else None) or ""
        if outcome == "passed" and not art_sha:
            outcome = "failed"
            note = f"exit 0 but {produces} was not produced"
            marker = MISSING_PREFIX + note
    elif needed:
        art_sha = needed[0][2]
    for need_name, need_produces, need_sha in needed:
        target = verify.artifact_path(top, need_produces, out_dir)
        now_sha = (verify.artifact_sha256(target) if target is not None else None) or ""
        if now_sha != need_sha:
            what = "is gone" if not now_sha else "has different bytes"
            note = f"the artifact of {need_name} ({need_produces}) {what} after this check ran"
            marker = CHANGED_PREFIX + note
            if outcome == "passed":
                outcome = "failed"
            if not produces and need_produces == art_path:
                art_sha = now_sha
    ledger.end_check(
        seq,
        outcome=outcome,
        exit_code=exit_code,
        finished=_now(),
        tail=_tail_with(output, marker),
        artifact_path=art_path,
        artifact_sha256=art_sha,
    )
    return CheckOutcome(
        name=record.name,
        criterion=record.criterion,
        kind=record.kind,
        outcome=outcome,
        exit_code=exit_code,
        seconds=round(seconds, 3),
        note=note,
        argv=list(record.argv),
        fingerprint=record.fingerprint,
        artifact_path=art_path,
        artifact_sha256=art_sha,
        run_id=record.run_id,
        seq=seq,
    ), after


def _not_executed(ledger, record: CheckRecord, tail: str, note: str) -> CheckOutcome:
    """Record a check that was not executed (skipped, or a need not met) as could_not_run with its reason."""
    record.outcome = "could_not_run"
    seq = ledger.begin_check(record)
    ledger.end_check(seq, outcome="could_not_run", exit_code=None, finished=_now(), tail=tail)
    return CheckOutcome(
        name=record.name,
        criterion=record.criterion,
        kind=record.kind,
        outcome="could_not_run",
        exit_code=None,
        seconds=0.0,
        note=note,
        argv=list(record.argv),
        fingerprint=record.fingerprint,
        artifact_path=record.artifact_path,
        run_id=record.run_id,
        seq=seq,
    )


def run_checks(
    ledger,
    work_id: str,
    *,
    tier: str = "full",
    only=(),
    skip: dict[str, str] | None = None,
    timeout_s: float | None = None,
    top=None,
    project=None,
) -> RunReport:
    """Run the applicable checks of the trusted recipe for `work_id` and record each one (see the module docstring).

    `only` narrows to the named checks (they run even when their `paths` do not match); `skip` maps a check name to the
    reason it is skipped (recorded, and it still blocks finish); `timeout_s` caps each check's own timeout. An untrusted
    or invalid recipe runs nothing and returns the RECIPE_UNTRUSTED blocker. EngError for a refusal."""
    del project  # accepted for the CLI's convenience; the fingerprint is the ledger's (see the module docstring)
    from .. import verify

    item = ledger.get(work_id)
    _require_runnable(item)
    root = _item_top(ledger, item, top)
    if root is None:
        raise EngError(
            f"the work tree of {work_id} is not on this machine",
            code="tree-unavailable",
            hint="run the checks in the worktree the item belongs to",
        )
    rs = load_recipe(root)
    if not rs.exists:
        raise EngError(
            f"no {RECIPE_REL} in this work tree",
            code="no-recipe",
            hint=f"{CTL} verify init --write, review it, then {CTL} verify trust",
        )
    if rs.error or not rs.trusted or rs.recipe is None:
        return RunReport("", [], [_untrusted_blocker(rs)], [])
    checks = combined_checks(rs.recipe, tier)
    names = {c.name for c in checks}
    only = [str(n) for n in (only or ()) if str(n)]
    skip = {str(k): str(v) for k, v in (skip or {}).items()}
    unknown = sorted((set(only) | set(skip)) - names)
    if unknown:
        raise EngError(
            f"no check named {', '.join(unknown)[:120]} in the {tier} tier",
            code="unknown-check",
            hint=f"{CTL} eng check status --work {work_id}",
        )
    for name, reason in skip.items():
        if not " ".join(reason.split()):
            raise EngError(f"say why {name} is skipped (--reason)", code="empty")
    changed, truncated = _changed(ledger, work_id)
    selected, not_run = [], []
    for check in checks:
        if only and check.name not in only:
            continue
        if not only and not _applies(check, changed, truncated):
            not_run.append(
                {"name": check.name, "reason": "its paths match no file this work item changed"}
            )
            continue
        selected.append(check)
    run_id, out_dir = ledger.new_run(work_id)
    before = _fingerprint(root)
    if before is None:
        raise EngError(
            "the work tree cannot be fingerprinted (git failed)", code="fingerprint-failed"
        )
    revision = _plan_revision(root, item)
    env_allow = _env_allow()
    passed: dict[
        str, tuple[str, str]
    ] = {}  # name -> (produces, sha) of each check that passed in THIS run
    outcomes: list[CheckOutcome] = []
    for check in selected:
        kind = effective_kind(check)
        needed: list[tuple[str, str, str]] = []
        unmet = ""
        for need in check.needs:
            if need not in passed:
                unmet = f"needs {need}, which did not pass in this run"
                break
            need_produces, need_sha = passed[need]
            if need_produces:
                target = verify.artifact_path(root, need_produces, out_dir)
                now_sha = (verify.artifact_sha256(target) if target is not None else None) or ""
                if not now_sha:
                    unmet = f"needs {need}, whose artifact {need_produces} is missing (ARTIFACT_MISSING)"
                    break
                if now_sha != need_sha:
                    unmet = (
                        f"needs {need}, whose artifact {need_produces} changed (ARTIFACT_CHANGED)"
                    )
                    break
                needed.append((need, need_produces, need_sha))
        art_path = check.produces or (needed[0][1] if needed else "")
        record = CheckRecord(
            work=work_id,
            criterion="",
            name=check.name,
            kind=kind,
            argv=list(check.argv),
            outcome="interrupted",
            exit_code=None,
            started=_now(),
            finished=_now(),
            fingerprint=before,
            plan_revision=revision,
            recipe_sha256=rs.sha256,
            artifact_path=art_path,
            run_id=run_id,
        )
        if check.name in skip:
            reason = " ".join(skip[check.name].split())
            outcome = _not_executed(ledger, record, SKIP_PREFIX + reason, SKIP_PREFIX + reason)
            ledger.event(work_id, "skipped", f"{check.name}: {reason}", {"name": check.name})
        elif unmet:
            outcome = _not_executed(ledger, record, NOT_RUN_PREFIX + unmet, unmet)
        else:
            limit = check.timeout_s if timeout_s is None else min(check.timeout_s, timeout_s)
            outcome, after = _execute(
                ledger,
                root,
                record,
                check,
                out_dir=out_dir,
                total_timeout_s=limit,
                env_allow=env_allow,
                needed=needed,
                produces=check.produces,
            )
            if after is not None:
                before = after  # the next check is judged against the tree as it is now
        if outcome.outcome == "passed":
            passed[check.name] = (check.produces, outcome.artifact_sha256 if check.produces else "")
        outcomes.append(outcome)
    blockers = []
    for outcome in outcomes:
        if outcome.outcome != "passed":
            blockers.append(_outcome_blocker(work_id, checks, outcome))
    return RunReport(run_id, outcomes, blockers, not_run)


def _outcome_blocker(work_id: str, checks: list, outcome: CheckOutcome) -> Blocker:
    command = _run_command(work_id, _needs_closure(checks, outcome.name))
    note = outcome.note
    if note.startswith(SKIP_PREFIX):
        return Blocker(
            "RECIPE_CHECK_SKIPPED",
            outcome.name,
            f"skipped with the reason: {note[len(SKIP_PREFIX) :]}",
            f"run it without --skip: {command}",
        )
    if outcome.outcome in ("could_not_run", "interrupted"):
        return Blocker(
            "RECIPE_CHECK_NOT_RUN",
            outcome.name,
            note or outcome.outcome,
            f"make it runnable, then {command}",
        )
    if note.endswith("was not produced"):
        return Blocker("ARTIFACT_MISSING", outcome.name, note, f"fix the check, then {command}")
    if note.endswith("after this check ran"):
        return Blocker("ARTIFACT_CHANGED", outcome.name, note, f"run them again: {command}")
    detail = f"{outcome.outcome}" + (f": {note}" if note else "")
    return Blocker("RECIPE_CHECK_FAILED", outcome.name, detail, f"fix it, then {command}")


def record_criterion(
    ledger, work_id: str, criterion_key: str, argv, *, timeout_s: float = 300, top=None
) -> CheckOutcome:
    """Run one ad hoc command (an argv list, cwd the repository top, scrubbed environment, timeout) for one criterion of
    `work_id` and record it with the criterion's sha. A missing program is could_not_run, a nonzero exit failed, a check
    that edits the tree tree_changed."""
    from .. import verify

    item = ledger.get(work_id)
    _require_runnable(item)
    crit = {c["key"]: c for c in item["criteria"]}
    if criterion_key not in crit:
        raise EngError(
            f"{work_id} has no criterion {str(criterion_key)[:20]}",
            code="unknown-criterion",
            hint=f"{CTL} eng work show {work_id}",
        )
    if (
        isinstance(argv, (str, bytes))
        or not argv
        or not all(isinstance(a, str) and a and "\0" not in a for a in argv)
    ):
        raise EngError(
            "give the command as a list of non-empty arguments (after --)", code="bad-argv"
        )
    root = _item_top(ledger, item, top)
    if root is None:
        raise EngError(
            f"the work tree of {work_id} is not on this machine", code="tree-unavailable"
        )
    before = _fingerprint(root)
    if before is None:
        raise EngError(
            "the work tree cannot be fingerprinted (git failed)", code="fingerprint-failed"
        )
    from .ledger import criterion_sha

    limit = max(1, min(int(timeout_s), verify.MAX_TIMEOUT_S))
    check = verify.Check(name=criterion_key, argv=list(argv), timeout_s=limit, cwd=".")
    record = CheckRecord(
        work=work_id,
        criterion=criterion_key,
        name="",
        kind=crit[criterion_key].get("kind") or "acceptance",
        argv=list(argv),
        outcome="interrupted",
        exit_code=None,
        started=_now(),
        finished=_now(),
        fingerprint=before,
        plan_revision=_plan_revision(root, item),
        criterion_sha=criterion_sha(crit[criterion_key]["text"]),
    )
    outcome, _after = _execute(
        ledger,
        root,
        record,
        check,
        out_dir=None,
        total_timeout_s=limit,
        env_allow=_env_allow(),
        needed=[],
        produces="",
    )
    return outcome


# ---- reviews --------------------------------------------------------------------------------------------------------------
def record_review(
    ledger,
    work_id: str,
    *,
    subject: str,
    reviewer: str,
    verdict: str,
    note: str = "",
    findings=(),
    top=None,
    extra=None,
) -> int:
    """Record an independent review as a ledger event of kind `review` (what `eng review record` writes). `extra`: more keys
    for the event data (independent_evidence, claimed_verdict). For subject
    check-definition the sha of the recipe as it is now is stored with it, so the review covers exactly that version."""
    subject = " ".join(str(subject or "").split())
    reviewer = " ".join(str(reviewer or "").split())
    verdict = " ".join(str(verdict or "").split())
    if not subject or not reviewer or not verdict:
        raise EngError("a review needs a subject, a reviewer and a verdict", code="empty")
    data: dict[str, Any] = {
        "subject": subject[:40],
        "reviewer": reviewer[:80],
        "verdict": verdict[:40],
        "findings": [short(f, 200) for f in findings or ()][:20],
        **{str(k): v for k, v in (extra or {}).items()},
    }
    item = ledger.get(work_id)
    root = _item_top(ledger, item, top)
    if subject == "check-definition":
        rs = load_recipe(root) if root is not None else None
        data["recipe_sha256"] = rs.sha256 if rs is not None else ""
    data.setdefault(
        "plan_revision", _plan_revision(root, item)
    )  # review_baseline: what this review looked at
    return ledger.event(work_id, "review", note or f"{subject}: {verdict}", data)


def independent_dispatch_seen(ledger, work_id: str) -> bool:
    """Was an independent reviewer (reviewer, plan-reviewer or architect) dispatched since the item's last material change?

    The PreToolUse dispatch hook records every Agent/Task call of those roles as a `dispatch` event of the session's item (or in
    the ledger's flight meta when the session had none). Only the item itself and its ancestors count (a sibling or child
    item, and the meta entries of a session attached to some other item, do not). Same item: the event follows the item's last
    opened/revised/resumed event; ancestors and the meta: the same second or later. A dispatch the hook asked about counts
    only when a NON-failed observe of the same call shows it ran (a failed or interrupted call produced nothing)."""
    return bool(_counted_dispatches(ledger, work_id, INDEPENDENT_ROLES))


def _counted_dispatches(ledger, work_id: str, roles) -> list[dict]:
    """The `_role_dispatches` of `roles` that follow the item's last opened/revised/resumed event."""
    since_seq, since_at = _last_change(ledger, work_id)
    return [
        d
        for d in _role_dispatches(ledger, work_id, roles)
        if ((d["seq"] > since_seq) if d["own"] else d["ts"] >= since_at)
    ]


def _norm_rel(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/")


def plan_read_revision(ledger, work_id: str, plan_rel: str, current: int) -> int:
    """The revision of the plan `plan_rel` that a plan reviewer READ: the plan_revision stored on the newest plan-reviewer
    dispatch to that plan made in THIS work tree (the dispatch hook stores the plan path with it), capped at `current`.
    The evidence is bound by plan, revision and work tree, not by session or item: a reviewer sent before the item exists, by
    another session, or while another item was open still read that plan. 0: no such dispatch. A hydrated (imported) event
    counts for nothing, a future-dated one neither, and an asked dispatch counts only once a non-failed observe shows it ran."""
    import json
    import time

    want = _norm_rel(plan_rel)
    if not want:
        return 0
    my_tree = ledger.tree_label
    horizon = int(time.time()) + 300
    sent: list[tuple[int, int, int, dict]] = []  # (ts, seq, plan_revision, data)
    observed: set[str] = set()
    for row in ledger.list_work(here_only=True):
        for ev in ledger.events(row["id"], _EVENT_SCAN):
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if data.get("imported") is True:
                continue
            if ev["kind"] == "observe" and data.get("id") and data.get("failed") is not True:
                observed.add(data["id"])
            elif ev["kind"] == "dispatch" and data.get("role") == "plan-reviewer":
                sent.append(
                    (
                        int(ev.get("at") or 0),
                        ev["seq"],
                        _int_or_zero(data.get("plan_revision")),
                        data,
                    )
                )
    try:
        kept = json.loads(ledger.get_meta("hooks.flight") or "[]")
    except ValueError:
        kept = []
    for e in kept if isinstance(kept, list) else ():
        if not isinstance(e, dict) or not isinstance(e.get("ts"), (int, float)):
            continue
        if e.get("kind") == "observe" and e.get("id") and e.get("failed") is not True:
            observed.add(e["id"])  # a call id is unique: an observe needs no work tree
        elif (
            e.get("kind") == "dispatch"
            and e.get("role") == "plan-reviewer"
            and e.get("tree")
            == my_tree  # another work tree's reviewer read that tree's copy of the plan
        ):
            sent.append((int(e["ts"]), 0, _int_or_zero(e.get("plan_revision")), e))
    found = [
        s
        for s in sent
        if _norm_rel(s[3].get("plan")) == want
        and s[0] <= horizon
        and (not s[3].get("asked") or s[3].get("id") in observed)
    ]
    if not found:
        return 0
    newest = max(found, key=lambda s: (s[0], s[1]))
    return max(min(newest[2], int(current)), 0)


def _last_change(ledger, work_id: str) -> tuple[int, int]:
    """(seq, at) of the item's last opened/revised/resumed event."""
    since_seq = since_at = 0
    for ev in ledger.events(work_id, _EVENT_SCAN):
        if ev["kind"] in _REVISION_EVENTS and ev["seq"] > since_seq:
            since_seq, since_at = ev["seq"], int(ev.get("at") or 0)
    return since_seq, since_at


def _role_dispatches(ledger, work_id: str, roles) -> list[dict]:
    """The dispatches of `roles` that count for `work_id` (see independent_dispatch_seen), each as {own, seq, ts,
    plan_revision}."""
    import json

    parent = {r["id"]: r.get("parent") for r in ledger.list_work(here_only=False)}
    lineage = [work_id]
    while parent.get(lineage[-1]) and parent[lineage[-1]] not in lineage:
        lineage.append(parent[lineage[-1]])
    mine = {s["session_id"] for i in lineage for s in ledger.sessions(i)}
    others = {s["session_id"] for i in parent if i not in lineage for s in ledger.sessions(i)}
    sent, observed = [], set()
    try:
        my_tree = str(ledger.get(work_id).get("tree_label") or "")
    except Exception:  # noqa: BLE001 - without a tree label every kept entry stays in play (the older behaviour)
        my_tree = ""
    for item_id in lineage:
        for ev in ledger.events(item_id, _EVENT_SCAN):
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if data.get("imported") is True:
                continue  # a hydrated state.json is another machine's claim: shown, never counted
            if ev["kind"] == "observe" and data.get("id"):
                if data.get("failed") is not True:
                    observed.add(data["id"])
            elif ev["kind"] == "dispatch" and data.get("role") in roles:
                sent.append((item_id == work_id, ev["seq"], int(ev.get("at") or 0), data))
    try:
        kept = json.loads(ledger.get_meta("hooks.flight") or "[]")
    except ValueError:
        kept = []
    for e in kept if isinstance(kept, list) else ():
        if not isinstance(e, dict) or not isinstance(e.get("ts"), (int, float)):
            continue
        session = str(e.get("session") or "")
        if session in others and session not in mine:
            continue  # another session's item: its reviewer is not this item's
        if my_tree and e.get("tree") and e["tree"] != my_tree:
            continue  # sent from another work tree of this clone: it read that tree's copy of the plan
        if e.get("kind") == "observe" and e.get("id"):
            if e.get("failed") is not True:
                observed.add(e["id"])
        elif e.get("kind") == "dispatch" and e.get("role") in roles:
            sent.append((False, 0, int(e["ts"]), e))
    return [
        {
            "own": own,
            "seq": seq,
            "ts": ts,
            "plan": _norm_rel(data.get("plan")),
            "plan_revision": _int_or_zero(data.get("plan_revision")),
        }
        for own, seq, ts, data in sent
        if not data.get("asked") or data.get("id") in observed
    ]


def _int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def plan_reviewed_revision(
    ledger, work_id: str, plan_rel: str = "", *, revision: int = 0, revisions=()
) -> int:
    """The newest revision of the plan `plan_rel` that an independent plan review of `work_id` covers (0: none).

    Only an approving, non-self_approved, non-imported `plan` review counts (also under plan-review-due, scope-change or
    requirements-intake; a plan-reviewer dispatch alone never does: it only makes a later approval independent). It may
    be recorded on any other item of this work tree that links the plan, and a newer rejection on any of them cancels it
    (_items_of_plan, _plan_reviews). A review made now stores the plan it is about and the revision the reviewer READ
    (review_record), capped here at `revision` (the plan's current one, when given); one about another plan covers nothing.
    A review recorded before that was stored (no plan path: 0.7.0 or an early 0.7.1) covers the revisions of the plan
    `revisions` (its revision log: {rev, date}) dated on or before the day of the review, never every revision."""
    want = _norm_rel(plan_rel)
    reviews = _plan_reviews(ledger, work_id, want)
    # the newest rejection of ANY item of the plan cancels the approvals before it (events.seq is one counter for the ledger)
    cancelled = max((r[0] for r in reviews if not r[1]), default=0)
    best = 0
    for seq, approving, ev, data, stored in reviews:
        if not approving or seq <= cancelled:
            continue
        covered = (
            _int_or_zero(data.get("plan_revision"))
            if stored
            else _legacy_covered(revisions, int(ev.get("at") or 0))
        )
        best = max(best, covered)
    return min(best, int(revision)) if revision else best


def _items_of_plan(ledger, work_id: str, plan_rel: str) -> list[str]:
    """`work_id` and every other work item OF THIS WORK TREE that links the same plan and was not imported: a plan review is
    about the plan, so one independent review of a revision covers the sibling items of that plan too (the review is read
    from the item that recorded it). An item of another work tree (the same path, another branch's text) and one hydrated
    from state.json (a committed file anybody can write) never lend their reviews."""
    ids = [work_id]
    if plan_rel:
        try:
            ids += [
                r["id"]
                for r in ledger.list_work(here_only=True)
                if r["id"] != work_id
                and r.get("origin") != "imported"
                and _norm_rel(r.get("plan")) == plan_rel
            ]
        except Exception:  # noqa: BLE001 - the item's own reviews still count
            pass
    return ids


def _plan_reviews(ledger, work_id: str, want: str) -> list[tuple]:
    """(seq, approving, event, data, stored plan path) of every counted review of the plan `want` (any subject that answers
    plan-review-due: plan, plan-review-due, scope-change, requirements-intake) over the items of that plan. A review of
    another plan, one without a stored plan of another item, a self_approved and an imported one are left out."""
    out = []
    for item_id in _items_of_plan(ledger, work_id, want):
        for ev, data, subject, verdict in _countable_reviews(ledger, item_id, trusted=True):
            stored = _norm_rel(data.get("plan"))
            if TRIGGER_SUBJECTS.get(subject, subject) != "plan" or (
                want and stored and stored != want
            ):
                continue
            if not stored and item_id != work_id:
                continue  # another item's review without a stored plan says nothing about this plan
            out.append((int(ev.get("seq") or 0), verdict in APPROVING, ev, data, stored))
    return out


def _legacy_covered(revisions, at: int) -> int:
    """The newest revision of a plan log dated on or before the day of `at` (a date that cannot be read counts as before)."""
    import datetime

    day = datetime.date.fromtimestamp(at)
    best = 0
    for row in revisions or ():
        text = str(row.get("rev", "")).strip() if isinstance(row, dict) else ""
        if not text.isdigit():
            continue
        try:
            when = datetime.date.fromisoformat(str(row.get("date", "")).strip()[:10])
        except ValueError:
            when = None
        if when is None or when <= day:
            best = max(best, int(text))
    return best


def plan_review_verdict_open(ledger, work_id: str, plan_rel: str = "") -> str:
    """The verdict of the item's newest plan review (rejected, changes-requested...) when it does not approve and no approving
    one is newer, else "". The items of the plan are the same set plan_reviewed_revision reads. A review of another plan (its
    stored path differs) is not this plan's. A self_approved, future-dated or imported record does not count."""
    newest: tuple[int, str] = (0, "")
    for seq, _ok, _ev, data, _stored in _plan_reviews(ledger, work_id, _norm_rel(plan_rel)):
        if seq > newest[0]:
            newest = (seq, str(data.get("verdict") or "").strip().lower())
    return "" if newest[1] in APPROVING else newest[1]


def _countable_reviews(ledger, work_id: str, *, trusted: bool = False) -> list[tuple]:
    """(event, data, subject, verdict) of the review events that can count: not dated after now (a forged or imported event)
    and not self_approved (claimed without an observed independent reviewer: it neither clears nor cancels anything).
    `trusted`: also not imported (a review of a hydrated state.json: shown, never counted for plan coverage or the baseline)."""
    out = []
    horizon = int(time.time()) + 300
    for ev in ledger.events(work_id, _EVENT_SCAN):
        if ev["kind"] != "review" or int(ev.get("at") or 0) > horizon:
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if trusted and data.get("imported") is True:
            continue
        verdict = str(data.get("verdict") or "").strip().lower()
        if verdict != SELF_APPROVED:
            out.append((ev, data, str(data.get("subject") or ""), verdict))
    return out


def _reviews(ledger, work_id: str) -> list[dict]:
    """The approving reviews of a work item whose subject has no NEWER review that does not approve. The names of the plan
    triggers (scope-change, plan-review-due, requirements-intake) are the subject `plan`: one rejection of the plan cancels
    the approvals recorded under any of them."""
    every = _countable_reviews(ledger, work_id)
    newest: dict[str, int] = {}
    for ev, _data, subject, verdict in every:
        if verdict not in APPROVING:
            key = TRIGGER_SUBJECTS.get(subject, subject)
            newest[key] = max(newest.get(key, 0), int(ev.get("seq") or 0))
    out = []
    for ev, data, subject, verdict in every:
        key = TRIGGER_SUBJECTS.get(subject, subject)
        if verdict in APPROVING and int(ev.get("seq") or 0) > newest.get(key, 0):
            out.append({**ev, "subject": subject, "data": data})
    return out


def _definition_blocker(ledger, work_id: str, rs: RecipeState, rows: list[dict]) -> Blocker | None:
    executed = [r for r in rows if r["name"] and not r["criterion"] and r["source"] == "executed"]
    if not executed or not rs.sha256:
        return None
    first = min(executed, key=lambda r: r["seq"])
    if (first.get("recipe_sha256") or "") == rs.sha256:
        return None
    for review in _reviews(ledger, work_id):
        if review["subject"] != "check-definition":
            continue
        # record_review always stores the sha of the recipe it covers: a review without one (an event written by hand or
        # imported from a handoff) covers no version, and an EMPTY sha is the approval of a recipe's removal
        # (_removed_recipe_blocker), which covers no recipe
        if review["data"].get("recipe_sha256") == rs.sha256:
            return None
    return Blocker(
        "CHECK_DEFINITION_CHANGED",
        RECIPE_REL,
        f"the recipe changed since this work item first ran it ({first['recipe_sha256'][:12]} -> {rs.sha256[:12]}) "
        "and no independent review of the change is recorded",
        f"have someone independent review the change, then {CTL} eng review record {work_id} "
        "--subject check-definition --verdict approved",
    )


def _removed_recipe_blocker(ledger, work_id: str, rows: list[dict]) -> Blocker | None:
    """The recipe is gone although this item ran it: the largest possible edit of the check definition. It blocks like
    any other edit (CHECK_DEFINITION_CHANGED) until the recipe is restored or an approving check-definition review is
    recorded while it is absent (such a review stores an empty recipe sha) and after the item last ran it."""
    executed = [
        r
        for r in rows
        if r["name"]
        and not r["criterion"]
        and r["source"] == "executed"
        and (r.get("recipe_sha256") or "")
    ]
    if not executed:
        return None
    last = max(executed, key=lambda r: r["seq"])
    last_used = max(int(r["finished"] or 0) for r in executed)
    for review in _reviews(ledger, work_id):
        if review["subject"] != "check-definition":
            continue
        if review["data"].get("recipe_sha256") == "" and int(review["at"]) >= last_used:
            return None
    return Blocker(
        "CHECK_DEFINITION_CHANGED",
        RECIPE_REL,
        f"the recipe was deleted after this work item ran it (last {last['recipe_sha256'][:12]}), so its required "
        "checks no longer gate finish, and no independent review of the removal is recorded",
        f"restore it (git checkout -- {RECIPE_REL}), or have someone independent review the removal, then "
        f"{CTL} eng review record {work_id} --subject check-definition --verdict approved",
    )


def _needs_blockers(
    work_id: str, checks: list, check, row: dict | None, named_rows
) -> list[Blocker]:
    """A check with `needs` proves only the artifact of the run it ran in: when a needed check ran again since (another
    run) and its latest row does not record the same artifact bytes, the evidence proves an artifact that is no longer
    the current one (ARTIFACT_CHANGED)."""
    if row is None or not row.get("current") or not getattr(check, "needs", None):
        return []
    out = []
    for need in check.needs:
        need_row = named_rows.get(need)
        if need_row is None or need_row.get("run_id") == row.get("run_id"):
            continue
        need_sha = need_row.get("artifact_sha256") or ""
        if (
            need_row.get("outcome") == "passed"
            and need_sha
            and need_sha == (row.get("artifact_sha256") or "")
        ):
            continue  # the same bytes: the earlier proof still holds for them
        command = _run_command(work_id, _needs_closure(checks, check.name))
        out.append(
            Blocker(
                "ARTIFACT_CHANGED",
                check.name,
                f"{check.name} ran against the artifact of {need} from an earlier run; {need} ran again since "
                f"(run {need_row.get('run_id') or '?'}), so this evidence proves an artifact that is not the current one",
                f"run them again together: {command}",
            )
        )
        break
    return out


def _answers_revision(review: dict, fired_at: int) -> bool:
    """A review answers a scope-change trigger that fired at plan revision `fired_at`, except one whose only independence is a
    plan reviewer that read an OLDER revision (review_record marks it read_only and stores the revision it read, possibly
    before the item existed): that approval says nothing about what the later revision changed. Every other review keeps
    answering as before (a reviewer dispatched after the last change, a person's independent evidence)."""
    if not review["data"].get("read_only"):
        return True  # a reviewer dispatched after the last change, or a person's evidence, answers it as it always did
    stored = _int_or_zero(review["data"].get("plan_revision"))
    return not (fired_at and stored and stored < fired_at)


def _trigger_blockers(ledger, work_id: str, triggers) -> list[Blocker]:
    if not triggers:
        return []
    events = ledger.events(work_id, _EVENT_SCAN)
    since = max((e["seq"] for e in events if e["kind"] in _REVISION_EVENTS), default=0)
    reviews = [r for r in _reviews(ledger, work_id) if r["seq"] > since]
    out = []
    for trig in triggers:
        get = trig.get if isinstance(trig, dict) else (lambda k, d=None, t=trig: getattr(t, k, d))
        name = str(get("name", "") or "")
        severity = str(get("severity", "review") or "review")
        if not name or severity == "info":
            continue
        subjects = {name, TRIGGER_SUBJECTS.get(name, name)}
        # plan-review-due is computed from the reviews that COVER the plan revision (plan_reviewed_revision): when it is due,
        # no review covers it, and an approval of an older revision (or of another plan) must not clear it
        if name != "plan-review-due" and any(
            r["subject"] in subjects and _answers_revision(r, int(get("plan_revision", 0) or 0))
            for r in reviews
        ):
            continue
        subject = TRIGGER_SUBJECTS.get(name, name)
        out.append(
            Blocker(
                "REVIEW_REQUIRED",
                name,
                short(str(get("reason", "") or f"the {name} trigger fired"), 300),
                f"{CTL} eng review record {work_id} --subject {subject} --verdict V",
            )
        )
    return out


# ---- blockers -------------------------------------------------------------------------------------------------------------
def _latest_by(rows: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    crit = {r["criterion"]: r for r in rows if r["criterion"]}
    named = {r["name"]: r for r in rows if r["name"] and not r["criterion"]}
    return crit, named


def _criterion_blocker(work_id: str, crit: dict, row: dict | None) -> Blocker | None:
    key = crit["key"]
    command = _record_command(work_id, key, _own_argv(row))
    if row is None:
        return Blocker(
            "CRITERION_NO_CHECK",
            key,
            f"no check ran for '{short(crit['text'], 120)}'",
            f"run the check that proves it: {command}",
        )
    if row["current"]:
        return None
    if row.get("source") != "executed" or row.get("invalidated") or row.get("outcome") == "passed":
        return Blocker(
            "CRITERION_STALE",
            key,
            f"its last check is stale: {row['why_stale']}",
            f"run it again: {command}",
        )
    code = row.get("exit_code")
    detail = f"its last check {row['outcome']}" + (f" (exit {code})" if code is not None else "")
    return Blocker("CRITERION_FAILED", key, detail, f"fix it, then run it again: {command}")


def _recipe_blocker(
    work_id: str, checks: list, check, row: dict | None, tail: str
) -> Blocker | None:
    name = check.name
    command = _run_command(work_id, _needs_closure(checks, name))
    if row is None:
        return Blocker(
            "RECIPE_CHECK_NOT_RUN",
            name,
            f"the required {effective_kind(check)} check never ran for this work item",
            command,
        )
    if row["current"]:
        return None
    why = row.get("why_stale") or ""
    last = _marker(tail)
    if row.get("source") != "executed" or row.get("invalidated"):
        return Blocker("RECIPE_CHECK_STALE", name, why, f"run it here: {command}")
    outcome = row.get("outcome")
    if outcome == "could_not_run" and last.startswith(SKIP_PREFIX):
        return Blocker(
            "RECIPE_CHECK_SKIPPED",
            name,
            f"skipped with the reason: {last[len(SKIP_PREFIX) :]}",
            f"run it without --skip: {command}",
        )
    if outcome == "passed":
        if why == "the artifact is missing":
            return Blocker(
                "ARTIFACT_MISSING",
                name,
                f"{row.get('artifact_path')} is no longer there",
                f"build it again: {command}",
            )
        if why == "the artifact changed since it ran":
            return Blocker(
                "ARTIFACT_CHANGED",
                name,
                f"{row.get('artifact_path')} is not the file this check recorded",
                f"build and check it again: {command}",
            )
        return Blocker("RECIPE_CHECK_STALE", name, why, f"run it again: {command}")
    if last.startswith(MISSING_PREFIX):
        return Blocker(
            "ARTIFACT_MISSING", name, last[len(MISSING_PREFIX) :], f"fix it, then {command}"
        )
    if last.startswith(CHANGED_PREFIX):
        return Blocker(
            "ARTIFACT_CHANGED", name, last[len(CHANGED_PREFIX) :], f"run them again: {command}"
        )
    if outcome in ("could_not_run", "interrupted"):
        reason = last[len(NOT_RUN_PREFIX) :] if last.startswith(NOT_RUN_PREFIX) else last
        return Blocker(
            "RECIPE_CHECK_NOT_RUN",
            name,
            f"{outcome}" + (f": {reason}" if reason else ""),
            f"make it runnable, then {command}",
        )
    code = row.get("exit_code")
    detail = f"the {effective_kind(check)} check {outcome}" + (
        f" (exit {code})" if code is not None else ""
    )
    if last:
        detail += ": " + (last[len(WHY_PREFIX) :] if last.startswith(WHY_PREFIX) else last)
    return Blocker("RECIPE_CHECK_FAILED", name, detail, f"fix it, then {command}")


def _plan_blockers(top: Path | None, item: dict, plan) -> list[Blocker]:
    from . import plan as planmod

    if plan is None:
        plan = item.get("plan") or None
    if plan is None and top is not None:
        plan = _authoritative_plan(top)
    if plan is None or top is None:
        return []
    try:
        loaded = planmod.load_plan(top, plan) if isinstance(plan, (str, os.PathLike)) else plan
    except EngError as exc:
        code = exc.code if exc.code in ("PLAN_MISSING", "PLAN_UNPARSEABLE") else "PLAN_MISSING"
        return [
            Blocker(
                code,
                str(plan),
                short(str(exc), 300),
                f"{CTL} eng plan check {plan} (or link the right plan: {CTL} eng plan authoritative)",
            )
        ]
    return list(planmod.check_plan(top, loaded, brief_bytes=planmod.read_brief(top, loaded)))


def _linked_plan(top: Path | None, item: dict, plan):
    """The plan object the root item owns by an explicit link (its `--plan`, or the `plan` the caller passed), else None.
    The authoritative-plan fallback is not ownership: an unlinked item is not judged by requirement coverage."""
    from . import plan as planmod

    src = plan if plan is not None else (item.get("plan") or None)
    if src is None or top is None:
        return None
    try:
        return planmod.load_plan(top, src) if isinstance(src, (str, os.PathLike)) else src
    except EngError:
        return None  # _plan_blockers already reports a missing or unparseable plan


def _same_plan(a: str, b: str) -> bool:
    norm = lambda s: str(s or "").replace("\\", "/").strip().removeprefix("./")  # noqa: E731
    return bool(norm(a)) and norm(a) == norm(b)


def requirement_findings(ledger, plan, top=None) -> list[Blocker]:
    """REQUIREMENT_WITHOUT_CRITERION for every requirement still open or in-progress that no criterion of a work item of
    THIS plan (by plan file and requirement ID: another plan's R2 is another requirement) that is not cancelled names (a
    criterion's `REQ` is how a requirement gets judged: through that criterion's check). An item counts when it links this
    plan; one that links no plan counts when this plan is the project's authoritative one (`top`), or when there is no
    authoritative plan to say otherwise. A deferred, superseded or dropped requirement is exempt: check_plan already
    demands its reason. A code of this module (not in model.BLOCKER_CODES)."""
    path = getattr(plan, "path", "") or ""
    auth = _authoritative_plan(top) if top is not None else None
    unlinked_here = not auth or _same_plan(auth, path)
    named = set()
    items = ledger.list_work(here_only=False)
    by_id = {it["id"]: it for it in items}

    def plan_of(
        it: dict,
    ) -> str:  # a child that links no plan belongs to the plan of its nearest linked ancestor
        seen: set[str] = set()
        while it and not it.get("plan") and it.get("parent") and it["id"] not in seen:
            seen.add(it["id"])
            it = by_id.get(it["parent"])
        return (it or {}).get("plan") or ""

    for it in items:
        if it["state"] == "cancelled":
            continue
        linked = plan_of(it)
        mine = (_same_plan(linked, path) if linked else unlinked_here) or not path
        if mine:
            named |= {c["req"] for c in it["criteria"] if c.get("req")}
    path = path or "PLAN"
    return [
        Blocker(
            "REQUIREMENT_WITHOUT_CRITERION",
            r.id,
            f"{r.id} is {r.disposition} and no work item of this plan has a criterion for it, so no check will ever judge it",
            f"give it a criterion: open its item with {CTL} eng work new ID --objective T --plan {path} --criterion "
            f"'TEXT::{r.id}::acceptance', or add it to the item that delivers it with {CTL} eng work revise WORK "
            f"--reason T --criterion 'TEXT::{r.id}::acceptance' --next T (a revision replaces the criteria: repeat each "
            f"one it keeps); or defer it with the owner's authorization: {CTL} eng plan revise "
            f"{path} --reason T --change T --defer {r.id}:WHO, then eng plan set {path} {r.id} --disposition deferred",
        )
        for r in plan.requirements
        if r.disposition in ("open", "in-progress") and r.id not in named
    ]


def _coverage_blockers(ledger, top, item: dict, plan) -> list[Blocker]:
    loaded = _linked_plan(top, item, plan)
    return requirement_findings(ledger, loaded, top) if loaded is not None else []


def _authoritative_plan(top: Path) -> str | None:
    """The project's authoritative plan when the repository is enrolled (its own layout), else None. Never raises: a
    broken configuration or plan folder means no fallback (the explicit plan link still counts)."""
    try:
        from . import plan as planmod
        from . import project as projmod

        cfg = projmod.load_project(top)
        if cfg is None:
            return None
        return planmod.authoritative_plan(top, cfg.layout) or None
    except Exception:  # noqa: BLE001 - the fallback is best effort; finish never crashes on it
        return None


def required_checks(
    item: dict, rs: RecipeState, changed, *, kinds=None, truncated: bool = False
) -> list:
    """The recipe checks that must pass for `item` to finish: applicable ones of the kinds its role claims (`kinds`, by
    default from the item's own parent link). `truncated`: the changed paths are incomplete, so a check scoped by
    `paths` applies."""
    if rs.recipe is None:
        return []
    kinds = _required_kinds(item) if kinds is None else tuple(kinds)
    return [
        c
        for c in combined_checks(rs.recipe, "full")
        if effective_kind(c) in kinds and _applies(c, changed, truncated)
    ]


def compute_blockers(
    ledger,
    work_id: str,
    *,
    plan=None,
    project=None,
    fingerprint_now: str | None = None,
    recipe_state: RecipeState | None = None,
    top=None,
    triggers=None,
    findings=None,
) -> list[Blocker]:
    """Every blocker of docs/ENGINEERING.md section 2 "Finish" for `work_id`, each with the exact next command. Empty: it
    may finish. Hook-safe (git only). `triggers`: oversight.Trigger objects (or dicts) the caller computed; each one of
    severity review or block without a later recorded review is REVIEW_REQUIRED. `findings`: Blocker objects the caller
    decided count here (see review_findings); they are added as they are."""
    del project
    item = ledger.get(work_id)
    blockers: list[Blocker] = []
    if item["state"] == "cancelled":
        return [
            Blocker(
                "WORK_NOT_ACTIVE",
                work_id,
                "the work item was cancelled",
                f"nothing to finish; open new work with {CTL} eng work new",
            )
        ]
    if item["state"] == "paused":
        blockers.append(
            Blocker(
                "WORK_NOT_ACTIVE",
                work_id,
                "the work item is paused",
                f"{CTL} eng resume {work_id} --note T --next T",
            )
        )
    root = _item_top(ledger, item, top)
    if root is None:
        blockers.append(
            Blocker(
                "WORK_NOT_ACTIVE",
                work_id,
                "the work tree of this item is not on this machine",
                f"open its worktree, or {CTL} eng recover there",
            )
        )
    if not item["criteria"]:
        blockers.append(
            Blocker(
                "WORK_NO_CRITERIA",
                work_id,
                "the work item has no acceptance criterion",
                f"{CTL} eng work revise {work_id} --reason T --criterion TEXT --next T",
            )
        )
    for child in ledger.children(work_id):
        if child["state"] in OPEN_STATES:
            blockers.append(
                Blocker(
                    "WORK_OPEN_CHILD",
                    child["id"],
                    f"the linked child is still {child['state']}: {short(child['objective'], 120)}",
                    f"finish or cancel it first: {CTL} eng work finish {child['id']}",
                )
            )
    if fingerprint_now is None:
        fingerprint_now = _fingerprint(root)
    rs = recipe_state
    if rs is None:
        rs = (
            load_recipe(root)
            if root is not None
            else RecipeState(RECIPE_REL, False, False, None, "", "", "no-config")
        )
    rows = ledger.latest_checks(
        work_id, fingerprint_now=fingerprint_now, recipe_sha_now=rs.sha256 if rs.exists else None
    )
    crit_rows, named_rows = _latest_by(rows)
    for crit in item["criteria"]:
        blocker = _criterion_blocker(work_id, crit, crit_rows.get(crit["key"]))
        if blocker is not None:
            blockers.append(blocker)
    as_root, kinds = _gate(ledger, item)
    if rs.exists:
        if rs.error or not rs.trusted:
            blockers.append(_untrusted_blocker(rs))
        else:
            checks = combined_checks(rs.recipe, "full")
            every = ledger.checks(work_id)
            tails = {r["seq"]: r.get("tail") or "" for r in every}
            changed, truncated = _changed(ledger, work_id) if root is not None else ([], False)
            for check in required_checks(item, rs, changed, kinds=kinds, truncated=truncated):
                row = named_rows.get(check.name)
                tail = tails.get(row["seq"], "") if row else ""
                blocker = _recipe_blocker(work_id, checks, check, row, tail)
                if blocker is not None:
                    blockers.append(blocker)
                else:
                    blockers.extend(_needs_blockers(work_id, checks, check, row, named_rows))
            definition = _definition_blocker(ledger, work_id, rs, every)
            if definition is not None:
                blockers.append(definition)
    elif root is not None:
        removed = _removed_recipe_blocker(ledger, work_id, ledger.checks(work_id))
        if removed is not None:
            blockers.append(removed)
    blockers.extend(_trigger_blockers(ledger, work_id, triggers))
    if as_root:
        blockers.extend(_plan_blockers(root, item, plan))
        blockers.extend(_coverage_blockers(ledger, root, item, plan))
        blockers.extend(findings or ())
    return blockers


# The words a root item finished with no recipe carries (visible at finish, stored in the ledger event and the handoff)
CRITERIA_ONLY_NOTICE = (
    "locally_checked on criteria only: no trusted verification recipe covers build, test or package, "
    "so a broken build is not detected"
)
CRITERIA_ONLY_EVENT = "criteria_only"
REVIEW_FINDINGS_THAT_BLOCK = ("REVIEW_EVIDENCE_NOT_DONE", "REVIEW_NO_NEXT_ACTION")
# REVIEW_UNCLAIMED_FILES needs a Files list per requirement, and the plan format has no such column: nothing on the finish
# path can feed it, so it would be a blocker that never fires. It stays advice (it shows when a caller does supply files).
REVIEW_FINDINGS_ADVICE_ONLY = ("REVIEW_UNCLAIMED_FILES",)
_PLAN_REVIEW_SUBJECTS = ("plan", "scope-change", "plan-review-due", "requirements-intake")


def recipe_notice(top) -> str:
    """CRITERIA_ONLY_NOTICE when the work tree has no verification recipe file, or only a trusted one without a test, build
    or package check (see `_verifies`), else "". Never raises (a hook
    may call it); it does not block anything: a new private repository has no recipe and must still be usable."""
    try:
        return "" if _verifies(load_recipe(Path(top))) else CRITERIA_ONLY_NOTICE
    except Exception:  # noqa: BLE001 - advice only
        return ""


def _verifies(rs: RecipeState) -> bool:
    """False when finishing would rest on the criteria alone: no recipe file, or a trusted recipe with no check of kind
    test, build or package (lint only). An untrusted or invalid recipe blocks finish by itself: no notice for it."""
    if not rs.exists:
        return False
    if rs.error or not rs.trusted or rs.recipe is None:
        return True
    return any(
        effective_kind(c) in ("test", "build", "package")
        for c in combined_checks(rs.recipe, "full")
    )


def unchecked_builds(recipe) -> list[Blocker]:
    """RECIPE_BUILD_NOT_CHECKED (a warning, never a blocker) for every build or package check of `recipe` that declares
    no `produces`, or whose artifact no other check consumes through `needs`: it would finish on the build's exit code
    alone. Each names the exact fix."""
    checks = combined_checks(recipe, "full")
    consumed = {need for c in checks for need in getattr(c, "needs", ())}
    out = []
    for check in checks:
        kind = effective_kind(check)
        if kind not in ("build", "package"):
            continue
        fixes = []
        if not getattr(check, "produces", ""):
            fixes.append('give it produces = "{out}/ARTIFACT" (the file it builds)')
        if check.name not in consumed:
            fixes.append(
                f'add a [[full]] check with kind = "smoke" and needs = ["{check.name}"] that runs the artifact'
            )
        if fixes:
            out.append(
                Blocker(
                    "RECIPE_BUILD_NOT_CHECKED",
                    check.name,
                    f"the {kind} check {check.name} has no checked artifact, so its exit code alone says the build works",
                    f"in {RECIPE_REL}: " + "; ".join(fixes),
                )
            )
    return out


def review_baseline(ledger, work_id: str, plan_rel: str = "", revisions=()) -> int:
    """The plan revision the last APPROVING plan review of the item (or of a sibling item of the same plan, the set
    plan_reviewed_revision reads) looked at (0: none recorded). A review that was only claimed (self_approved), one dated in
    the future, an imported one and an approval that a newer rejection of the plan cancelled feed nothing; with `plan_rel`, a
    review that names another plan is left out. A review recorded before 0.7.1 carries no revision: it covers the revisions
    of the plan log `revisions` dated on or before its day (as plan_reviewed_revision does), never a later one; without a
    readable log it counts as covering every revision so far (a huge number; plan_scope_facts counts nothing after it)."""
    reviews = _plan_reviews(ledger, work_id, _norm_rel(plan_rel))
    cancelled = max((r[0] for r in reviews if not r[1]), default=0)
    best = 0
    for seq, approving, ev, data, _stored in reviews:
        if not approving or seq <= cancelled:
            continue
        raw = data.get("plan_revision")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            best = max(best, raw)
        else:
            best = max(
                best, _legacy_covered(revisions, int(ev.get("at") or 0)) if revisions else 10**9
            )
    return best


def review_findings(findings, due, material=None) -> tuple[list[Blocker], list[str]]:
    """(blockers, advisory lines) from the deterministic review findings of a finish. REVIEW_EVIDENCE_NOT_DONE and
    REVIEW_NO_NEXT_ACTION block only when the plan was materially changed since the item's last recorded plan review (or,
    without one, since the item first ran a check): `material` says so (eng work finish computes it from the plan
    revisions after that point). Otherwise, and for an item that links no plan, they are advice, and so is
    REVIEW_UNCLAIMED_FILES always. `material=None`: the scope-change trigger in `due` decides. The other findings are not
    this function's business (conflicting evidence is a trigger already)."""
    if material is None:
        material = any(getattr(t, "name", None) == "scope-change" for t in due or ())
    blocking = [b for b in findings or () if b.code in REVIEW_FINDINGS_THAT_BLOCK]
    advice = [b for b in findings or () if b.code in REVIEW_FINDINGS_ADVICE_ONLY]
    if material:
        return blocking, [b.line() for b in advice]
    return [], [b.line() for b in blocking + advice]


# ---- finish and status ----------------------------------------------------------------------------------------------------
def _warnings(root: Path | None, project, rs: RecipeState | None) -> list[str]:
    out: list[str] = []
    if rs is not None and not rs.exists:
        out.append(
            f"no {RECIPE_REL}: nothing but the criteria was checked "
            f"({CTL} verify init --write proposes one)"
        )
    elif rs is not None and rs.trusted and rs.recipe is not None:
        out.extend(b.line() for b in unchecked_builds(rs.recipe))
    if root is None:
        return out
    try:
        from . import tidy

        layout = None
        if project is not None and getattr(project, "layout", None) is not None:
            lay = project.layout
            layout = lay.as_dict() if hasattr(lay, "as_dict") else dict(lay)
        for finding in tidy.audit(root, layout, changed_only=True):
            if finding.kind in ("misplaced-output", "broken-link"):
                out.append(f"{finding.kind} {finding.path}: {finding.detail}")
    except Exception:  # noqa: BLE001 - warnings never block and never break finish
        pass
    return out


def finish(
    ledger, work_id: str, *, plan=None, project=None, top=None, triggers=None, findings=None
) -> FinishResult:
    """Compute the blockers; only without any, mark the item locally_checked. Running it again on a locally_checked item
    recomputes: stale evidence makes it fail and the item reports not_verified (an event records that)."""
    item = ledger.get(work_id)
    root = _item_top(ledger, item, top)
    if project is None and root is not None:
        try:
            from . import project as projmod

            project = projmod.load_project(root)
        except Exception:  # noqa: BLE001 - only the layout of the warnings depends on it
            project = None
    now = _fingerprint(root)
    rs = (
        load_recipe(root)
        if root is not None
        else RecipeState(RECIPE_REL, False, False, None, "", "", "no-config")
    )
    blockers = compute_blockers(
        ledger,
        work_id,
        plan=plan,
        fingerprint_now=now,
        recipe_state=rs,
        top=root,
        triggers=triggers,
        findings=findings,
    )
    warnings = _warnings(root, project, rs)
    if blockers:
        state = item["state"]
        if state == "locally_checked":
            state = "not_verified"
            try:
                ledger.event(
                    work_id,
                    "not_verified",
                    "; ".join(f"{b.code} {b.subject}" for b in blockers[:6]),
                )
            except EngError:
                pass
        return FinishResult(False, blockers, warnings, state, now or "")
    notice = CRITERIA_ONLY_NOTICE if not _verifies(rs) and _gate(ledger, item)[0] else ""
    ledger.mark_locally_checked(work_id, now or "")
    if notice:
        try:
            ledger.event(work_id, CRITERIA_ONLY_EVENT, notice)
        except EngError:
            pass  # the notice is still printed; the ledger being busy must not undo a finish
    return FinishResult(True, [], warnings, "locally_checked", now or "", notice)


def status(ledger, work_id: str, *, top=None) -> StatusReport:
    """Per criterion and per recipe check: the latest outcome, current or stale and why, the artifact and its sha, and
    the command to run next. Hook-safe."""

    item = ledger.get(work_id)
    root = _item_top(ledger, item, top)
    now = _fingerprint(root)
    rs = (
        load_recipe(root)
        if root is not None
        else RecipeState(RECIPE_REL, False, False, None, "", "", "no-config")
    )
    rows = ledger.latest_checks(
        work_id, fingerprint_now=now, recipe_sha_now=rs.sha256 if rs.exists else None
    )
    crit_rows, named_rows = _latest_by(rows)
    criteria = []
    for crit in item["criteria"]:
        row = crit_rows.get(crit["key"])
        criteria.append(
            {
                "key": crit["key"],
                "text": crit["text"],
                "req": crit.get("req", ""),
                "outcome": row["outcome"] if row else "",
                "current": bool(row and row["current"]),
                "why": (row["why_stale"] if row else "no check ran"),
                "source": row["source"] if row else "",
                "argv": row["argv"] if row else [],
                "command": _record_command(work_id, crit["key"], _own_argv(row)),
            }
        )
    checks_out = []
    as_root, kinds = _gate(ledger, item)
    if rs.recipe is not None:
        changed, truncated = _changed(ledger, work_id) if root is not None else ([], False)
        checks = combined_checks(rs.recipe, "full")
        required = {
            c.name for c in required_checks(item, rs, changed, kinds=kinds, truncated=truncated)
        }
        for check in checks:
            row = named_rows.get(check.name)
            checks_out.append(
                {
                    "name": check.name,
                    "kind": effective_kind(check),
                    "required": check.name in required,
                    "applicable": _applies(check, changed, truncated),
                    "outcome": row["outcome"] if row else "",
                    "current": bool(row and row["current"]),
                    "why": (row["why_stale"] if row else "never ran"),
                    "source": row["source"] if row else "",
                    "artifact_path": row["artifact_path"] if row else check.produces,
                    "artifact_sha256": row["artifact_sha256"] if row else "",
                    "run_id": row["run_id"] if row else "",
                    "command": _run_command(work_id, _needs_closure(checks, check.name)),
                }
            )
    blockers = compute_blockers(ledger, work_id, fingerprint_now=now, recipe_state=rs, top=root)
    return StatusReport(
        work_id=work_id,
        state=item["state"],
        root=as_root,
        fingerprint=now or "",
        recipe=rs.to_dict(),
        criteria=criteria,
        checks=checks_out,
        blockers=blockers,
        next=_next_from(work_id, item, rs, criteria, checks_out),
    )


def _next_from(work_id: str, item: dict, rs: RecipeState, criteria, checks_out) -> dict | None:
    for crit in criteria:
        if not crit["current"]:
            return {
                "type": "criterion",
                "criterion": crit["key"],
                "text": crit["text"],
                "why": crit["why"],
                "command": crit["command"],
            }
    if rs.exists and (rs.error or not rs.trusted):
        blocker = _untrusted_blocker(rs)
        return {
            "type": "trust",
            "name": RECIPE_REL,
            "why": blocker.detail,
            "command": f"{CTL} verify trust",
        }
    for check in checks_out:
        if check["required"] and not check["current"]:
            return {
                "type": "recipe",
                "name": check["name"],
                "kind": check["kind"],
                "why": check["why"],
                "command": check["command"],
            }
    return None


def next_check(ledger, work_id: str, *, top=None) -> dict | None:
    """The first criterion, then the first required recipe check, without a current passing record, with the exact
    command line a person types; None when everything required is current. Hook-safe."""
    return status(ledger, work_id, top=top).next
