"""The vocabulary every part of the engineering workflow shares. Standard library only, no I/O.

Nothing here knows about git, SQLite, GitHub or Claude Code: modules exchange these plain values so that each can be
built and tested on its own (docs/ENGINEERING.md, "Module map").
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

SCHEMA_VERSION = 1  # of docs/handoff/state.json and of the local ledger

# ---- states ---------------------------------------------------------------------------------------------------------
WORK_STATES = ("active", "paused", "locally_checked", "cancelled")
OPEN_STATES = (
    "active",
    "paused",
)  # a parent cannot finish or be cancelled while a child is in one of these
# Delivery is tracked apart from local completion: a candidate commit, CI, merge, release and deployment are five facts.
DELIVERY_STAGES = ("candidate", "ci", "merge", "release", "deploy")
# What a check is for. `acceptance` is a check a person named against a criterion; the others come from the project's
# trusted recipe (.claude/hr-verify.toml, `kind = ...`).
CHECK_KINDS = ("lint", "test", "build", "package", "smoke", "acceptance")
# Kinds a "the build works" claim needs: the build, the package and a check of what they produced.
BUILD_KINDS = ("build", "package", "smoke")
OUTCOMES = ("passed", "failed", "could_not_run", "interrupted", "tree_changed", "timeout")
# A requirement in a plan. `deferred` needs an owner authorization in the revision log, `superseded` names its successor.
DISPOSITIONS = ("open", "in-progress", "done", "deferred", "superseded", "dropped")
PLAN_STATUSES = ("draft", "approved", "in-progress", "done", "abandoned")

# The objective of an item the prompt hook opened for a typed priority switch: a fixed label, never prompt text (an
# objective is exported to the tracked state.json, CURRENT.md and the GitHub issue). It also marks the item as auto-opened.
AUTO_OBJECTIVE = "auto-opened: priority switch"
WORK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# Requirement and deliverable IDs: one to three capitals and a number (D1, R12, S3). Stable for the life of a plan.
REQ_ID = re.compile(r"[A-Z]{1,3}[0-9]{1,4}\Z")
# C0 controls, DEL and C1 controls: what short() turns into blanks (tabs and line breaks fold like spaces anyway).
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Invisible format characters a hostile repository can hide text or reorder it with: zero-width characters (U+200B,
# U+200C, U+200E, U+200F, U+2060-U+2064, U+FEFF), the bidi marks, embeddings, overrides and isolates (U+061C,
# U+202A-U+202E, U+2066-U+2069), the soft hyphen, the deprecated format characters (U+180E, U+206A-U+206F), the
# interlinear annotation marks (U+FFF9-U+FFFB), the Hangul fillers (U+115F, U+1160, U+3164, U+FFA0), the variation
# selectors but U+FE0F (U+FE00-U+FE0E, U+E0100-U+E01EF: a run of them can carry bytes) and the tag characters
# (U+E0000-U+E007F, which also drops the tags of a subdivision flag emoji). A single U+FE0F (emoji presentation) stays;
# a run of them is dropped.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200c\u200e\u200f\u202a-\u202e"
    "\u2060-\u2064\u2065\u2066-\u2069\u206a-\u206f\u3164\ufe00-\ufe0e\ufeff\uffa0\ufff9-\ufffb"
    "\U0001d173-\U0001d17a\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
# runs of U+FE0F are removed last: taking out a zero-width character or a lone joiner can bring two of them together
_SELECTOR_RUN = re.compile("\ufe0f{2,}")
# U+200D (zero-width joiner) is kept only where it joins two emoji (a family, a profession with a skin tone); anywhere
# else it is invisible text and is dropped.
_EMOJI = "\U0001f000-\U0001faff☀-➿⬀-⯿"
_LONE_ZWJ = re.compile(f"(?<![{_EMOJI}️])‍|‍(?![{_EMOJI}])")


def strip_invisible(text: str) -> str:
    """`text` without the invisible format characters of _INVISIBLE, and without a zero-width joiner that does not join
    two emoji. Ordinary text, line breaks and emoji are kept."""
    return _SELECTOR_RUN.sub("", _LONE_ZWJ.sub("", _INVISIBLE.sub("", str(text))))


# ---- blockers --------------------------------------------------------------------------------------------------------
# A blocker is a specific, actionable reason something may not be called finished. The set below is the shared one; a
# module may add codes of its own (documented in its docstring), but these names are what tests and the hooks match on.
BLOCKER_CODES = frozenset(
    {
        # the plan against the original request
        "PLAN_MISSING",  # no plan is linked to the work
        "PLAN_UNPARSEABLE",  # the plan file cannot be read as a plan
        "PLAN_DELIVERABLE_MISSING",  # a captured deliverable has no requirement in the current plan
        "PLAN_ID_DROPPED",  # an ID of an earlier revision is gone without supersession or an authorized deferral
        "PLAN_REF_BROKEN",  # the plan names a file or link that does not exist
        "PLAN_UNMAPPED",  # a requirement has no acceptance check
        "PLAN_DISPOSITION_INVALID",  # a disposition outside DISPOSITIONS, or a deferral without its authorization
        "PLAN_AMBIGUITY_OPEN",  # a material open question is still unresolved
        "PLAN_REVISION_UNLOGGED",  # the plan changed without a revision-log entry
        "PLAN_CAPTURE_TAMPERED",  # the captured original deliverables no longer match their recorded checksum
        # the work item
        "WORK_NO_CRITERIA",
        "WORK_OPEN_CHILD",
        "WORK_NOT_ACTIVE",
        # checks
        "CRITERION_NO_CHECK",  # no executed check for a criterion
        "CRITERION_FAILED",
        "CRITERION_STALE",  # passed once, but the source, the criterion text or the recipe changed, or it was invalidated
        "RECIPE_UNTRUSTED",  # the project has a verify recipe nobody trusted, so its commands were not run
        "RECIPE_CHECK_NOT_RUN",
        "RECIPE_CHECK_FAILED",
        "RECIPE_CHECK_STALE",
        "RECIPE_CHECK_SKIPPED",
        "ARTIFACT_MISSING",  # a check names an artifact it should have produced and it is not there
        "ARTIFACT_CHANGED",  # the artifact a smoke check ran against is not the one the package check produced
        "CHECK_DEFINITION_CHANGED",  # a required check was edited and nobody independent has reviewed the change
        "REVIEW_REQUIRED",  # a trigger fired (milestone, conflicting evidence, scope change, repeated failures)
        # sessions
        "BINDING_MISMATCH",  # the session does not match the repository, worktree, provider or GitHub destination bound
    }
)


@dataclass
class Blocker:
    code: str
    subject: str  # what it is about: a requirement ID, a criterion key, a check name, a path
    detail: str  # one sentence of fact: what was found
    next_action: str  # one sentence: the specific thing to do next (a command where there is one)

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    def line(self) -> str:
        return f"{self.code} {self.subject}: {self.detail} -> {self.next_action}"


@dataclass(frozen=True)
class Criterion:
    key: str  # C1, C2 ... within a work item
    text: str
    req: str = ""  # the plan requirement ID it proves, when the work item belongs to a plan
    kind: str = "acceptance"

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class CheckRecord:
    """One executed (or imported) check, as the ledger keeps it and state.json shares it (no output text)."""

    work: str
    criterion: str  # a criterion key, or "" for a recipe check
    name: str  # the recipe check name, or "" for a criterion check
    kind: str
    argv: list[str]
    outcome: str
    exit_code: int | None
    started: int
    finished: int
    fingerprint: str  # source fingerprint the check ran against (docs/ENGINEERING.md, "Evidence")
    plan_revision: (
        int  # the plan revision it was produced under: information only, not a validity condition
    )
    criterion_sha: str = (
        ""  # sha256 of the criterion text, so an edited criterion makes its evidence stale
    )
    recipe_sha256: str = ""  # sha256 of .claude/hr-verify.toml when it was a recipe check
    # What the check produced or ran against: a repo-relative path, or "{out}/name" for a file in the run's output folder
    # (the placeholder form, never an absolute path, so it can be shared). The sha256 is of that file's bytes.
    artifact_path: str = ""
    artifact_sha256: str = ""
    run_id: str = ""  # the `eng check run` invocation (its output folder), so a dependent check finds its artifact
    invalidated: str = (
        ""  # the reason, when someone declared this evidence invalid (a parent assumption changed)
    )
    source: str = "executed"  # "executed" here, or "imported" from a shared handoff

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def short(text: str, limit: int) -> str:
    """One line, at most `limit` characters, for notes and briefs (never raw output). Control characters (C0, DEL, C1:
    ESC and CSI start terminal escapes) are dropped, so a name or title read from GitHub cannot drive the terminal, and so
    are the invisible format characters of strip_invisible (zero-width, bidi controls, tag characters), so a plan or a
    state.json cannot hide text from the person who reads what the model is given."""
    flat = " ".join(_CONTROL_CHARS.sub(" ", strip_invisible(text)).split())
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)] + "…"
