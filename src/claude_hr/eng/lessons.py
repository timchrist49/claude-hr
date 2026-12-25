"""Project-owned lessons: procedural memory for the engineering workflow (docs/ENGINEERING.md, section 7).

A lesson records a symptom, the approach that failed, the procedure that worked, and where it does and does not apply. It
changes what Claude does on a later task and nothing else: no model weights, no model call, no network, no subprocess.
The path from a mistake to a changed action is: capture (patching a similar lesson before creating one), choose the right
form (regression test, decision record, lesson, skill proposal), test on a second task and on a counterexample, promote
through a named person, retrieve by changed paths and keywords, record use and corrections, curate, retire reversibly.

Where things live. One Markdown file per lesson, `<id>.md`, in the project's lessons folder (default `docs/lessons/`):
a front matter of `key: value` lines (lists and objects as one-line JSON) and nine fixed sections. Retired lessons move to
`archive/`, owner proposals are written to `proposals/`, specialist drafts to `specialists/`. Lessons shared beyond the
project live in a user-level folder the caller passes (the CLI passes `<state dir>/eng-lessons/<client>/`; the sibling
`shared/` folder holds lessons for every client). A client's folder is never read for another client. The module writes
only inside those folders, never over an existing file it did not write itself, and refuses (EngError "unsafe-store") a
folder under `.claude/skills`, `.claude/agents`, `.claude/commands`, `.claude/rules`, a plugin's skills, agents or
commands folder, or anything else an agent loads on its own: a lesson must never become a skill by being saved.

What it will not do. A candidate is never retrieved. A lesson is promoted only after a passed second-task trial and a passed
counterexample trial with no failure after them, by an approver who is not Claude. An approved lesson is retrievable
guidance, nothing more. When its kind is `verification`, or its Procedure asks for a tool permission, a hook, a shared-skill
edit or a verification-policy change, `promote` still approves it (so the next relevant change picks it up) as guidance
only, and also writes `proposals/<id>.md` for the independent owner; the result and every search match say "guidance-only".
This module never edits a recipe, hook, permission, agent or skill file: a lesson cannot grant itself authority, certify its
own change, or share itself. Similarity, contradiction and owner detection are word-level heuristics that flag for a person:
they never decide.

Approval is proved by the lesson's own file: `promote` writes a `promotion` record (who, when, trials, a digest of the
procedure) and a Log line, and a file that says `status: approved` without a consistent record, or whose text changed
after promotion, is read as a candidate (see `approval_problem`; `curate` lists it; `seal_legacy` seals lessons promoted by 0.7.0).
A saved specialist draft is qualified by a stored record and placed only by `activate_specialist`.

Hook-safe: `search` and `find_lessons` never raise. Everything else raises `EngError` with a code (`unsafe-store`,
`self-approval`, `unauthorized`, `exists`, `not-found`, `bad-status`, ...) when it refuses.

Public entry points: `LessonStore` (capture, get, list, record_trial, promote, reject, search, record_use, correct,
archive, restore, revert, share, curate, save_specialist, record_qualification, specialists, activate_specialist),
`find_lessons`, `milestone_flags`, `choose_form`, `proposal_text`, `existing_skills`, `match_skill`, `draft_specialist`,
`render_agent_md`, `qualify_specialist`, `owner_needs`, `render_matches`, `parse_lesson`, `render_lesson`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .errors import EngError
from .model import WORK_ID, short

# ---- vocabulary -----------------------------------------------------------------------------------------------------
STATUSES = ("candidate", "approved", "archived", "rejected")
SCOPES = ("project", "client", "shared")
KINDS = ("regression", "decision", "procedure", "verification")
FORMS = ("regression-test", "decision-record", "lesson", "skill-proposal")
TRIAL_CASES = ("second-task", "counterexample")
USE_OUTCOMES = ("helped", "no-effect", "harmful")
UNPROMOTED = (
    "unpromoted approval"  # the file says approved but carries no promotion record of its own
)
CHANGED = "changed after promotion"  # it has one, but the procedure was edited after it was written
LEGACY = (
    "approved under 0.7.0, not sealed"  # still retrieved; `curate --seal-legacy` writes its record
)
FINDING_KINDS = ("duplicate", "contradiction", "stale", UNPROMOTED, CHANGED, LEGACY)
SECTIONS = (
    "Symptom",
    "Failed approach",
    "Procedure",
    "Applies",
    "Does not apply",
    "Evidence",
    "Trials",
    "Corrections",
    "Log",
)
MODEL_FAMILIES = ("sonnet", "opus", "haiku", "fable")

DEFAULT_LESSONS_DIR = "docs/lessons"
STALE_DAYS = 90  # approved and unused for this long: flagged by curate()
TITLE_SIMILARITY = 0.6  # token overlap (Jaccard) at which two titles describe the same lesson

# Bounds: a lesson is a short note, and a hook may read dozens of them in a few milliseconds.
MAX_TITLE = 160
MAX_FIELD = 4000  # one section, as captured
MAX_SECTION = 8000  # one section after patches
MAX_NOTE = 400
MAX_REF = 300
MAX_REFS = 20
MAX_TRIGGERS = 20
MAX_FILE = 256 * 1024  # a bigger file is not a lesson; it is skipped and reported
MAX_LOG_LINES = 150
MAX_LIST_LINES = 100
_BLOCK_MAX = 800  # one lesson as rendered into a context
_MIN_BLOCK = 120  # a further lesson is only worth its slot when this much of it fits

_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_CLIENT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\Z")
# Names Windows will not create as files, whatever the extension: a lesson called "con" must still be writable.
_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{n}" for n in range(1, 10)),
        *(f"lpt{n}" for n in range(1, 10)),
    }
)


# ---- time -----------------------------------------------------------------------------------------------------------
def _to_datetime(now: Any) -> datetime:
    if isinstance(now, datetime):
        value = now
    elif isinstance(now, bool) or not isinstance(now, (int, float, str)):
        raise EngError(
            f"not a time: {short(repr(now), 40)}",
            code="bad-time",
            hint="pass epoch seconds or an ISO 8601 string",
        )
    elif isinstance(now, str):
        try:
            value = datetime.fromisoformat(now.strip())
        except ValueError:
            raise EngError(
                f"not an ISO 8601 time: {short(now, 40)!r}",
                code="bad-time",
                hint="like 2026-12-13T10:00:00Z",
            ) from None
    else:
        try:
            value = datetime.fromtimestamp(now, tz=UTC)
        except (OverflowError, OSError, ValueError):
            raise EngError(f"epoch seconds out of range: {now}", code="bad-time") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _stamp(now: Any) -> str:
    """The canonical form every file carries: UTC, second resolution, so that files sort and diff cleanly."""
    return _to_datetime(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(text: str) -> datetime | None:
    try:
        return _to_datetime(text)
    except EngError:
        return None


# ---- text -----------------------------------------------------------------------------------------------------------
# Control characters (except tab and newline) and the bidirectional overrides that make a diff read differently from what
# it holds. Lessons are committed and read by people and models: neither should be fed these.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‎‏؜‪-‮⁦-⁩]")
# A line that would start a section (or a title) of the lesson file: text inside a section must not be able to add one.
_HEADING = re.compile(r"^#{1,2}(?:\s|$)")
_WORD = re.compile(r"[^\W_]+")

_STOP = frozenset(
    "a an and are as at be been by can could do does for from had has have if in into is it its may might more most no not "
    "of on only or our please should so that the their then there these this those to too was we were when where which "
    "while will with without would you your".split()
)


@lru_cache(maxsize=1)
def _secret_shapes() -> tuple[tuple[str, re.Pattern[str]], ...]:
    # Lessons are committed and shared: a credential in one would travel with it. Shapes only, no entropy guessing.
    shapes = (
        ("a GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
        ("a GitHub token", r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
        ("an Anthropic key", r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
        ("an API key", r"\bsk-[A-Za-z0-9]{32,}"),
        ("an AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("a Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        ("a private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ("a bearer token", r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{24,}"),
        (
            "a credential assignment",
            r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?key|token)\b\s*[:=]\s*['\"]?"
            r"(?=[A-Za-z0-9/+_=.-]*\d)[A-Za-z0-9/+_=.-]{16,}",
        ),
    )
    return tuple((label, re.compile(rx)) for label, rx in shapes)


def _refuse_secret(text: str, what: str) -> None:
    for label, rx in _secret_shapes():
        if rx.search(text):
            raise EngError(
                f"{what} looks like it contains {label}; lessons are committed and shared",
                code="secret",
                hint="describe where the credential lives, never its value",
            )


def _one_line(value: Any, limit: int, what: str, *, required: bool = False) -> str:
    """Collapse to one line (a note must not be able to start a new section or a new log entry)."""
    text = _CONTROL.sub("", "" if value is None else str(value))
    flat = " ".join(text.split())
    if required and not flat:
        raise EngError(f"{what} must not be empty", code="empty-field")
    if len(flat) > limit:
        raise EngError(
            f"{what} is {len(flat)} characters; the limit is {limit}",
            code="too-long",
            hint="say it shorter, or point to a file",
        )
    _refuse_secret(flat, what)
    return flat


def _block(value: Any, limit: int, what: str, *, required: bool = False) -> str:
    """Clean multi-line text for one section: no control characters, no trailing blanks, no headings of its own."""
    text = ("" if value is None else str(value)).replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    lines: list[str] = []
    for raw in text.split("\n"):
        line = raw.rstrip()
        if _HEADING.match(line):
            line = "\\" + line  # "\## x" renders as the text it was and can never open a section
        if not line and (not lines or not lines[-1]):
            continue  # no leading blank line, never two in a row
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    result = "\n".join(lines)
    if required and not result:
        raise EngError(f"{what} must not be empty", code="empty-field")
    if len(result) > limit:
        raise EngError(
            f"{what} is {len(result)} characters; the limit is {limit}",
            code="too-long",
            hint="a lesson is a short note: keep the essential steps and point to a file for the rest",
        )
    _refuse_secret(result, what)
    return result


def _words(text: str) -> list[str]:
    return _WORD.findall(str(text).casefold())


def _stem(word: str) -> str:
    # One rule only: "archives" and "archive" must meet. Both sides of every comparison go through it.
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _content(text: str) -> frozenset[str]:
    return frozenset(_stem(w) for w in _words(text) if w not in _STOP)


def _jaccard(a: frozenset[str] | set[str], b: frozenset[str] | set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _norm(text: str) -> str:
    return " ".join(_words(text))


def _slug(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).casefold()).strip("-")
    if len(slug) > limit:
        cut = slug[:limit]
        if slug[limit] != "-" and "-" in cut:
            cut = cut.rsplit("-", 1)[0]  # an id never ends in half a word
        slug = cut.strip("-")
    return slug or "lesson"


def _check_id(value: Any) -> str:
    text = str(value if value is not None else "").strip().lower()
    if not _ID.match(text) or text in _RESERVED:
        raise EngError(
            f"not a lesson id: {short(value, 40)!r}",
            code="bad-id",
            hint="ids are lower-case words joined by hyphens, like archive-needs-entry-point",
        )
    return text


# ---- people ---------------------------------------------------------------------------------------------------------
# A name made only of these words names the assistant (or nobody), not a person. "Claude Dupont" is a person.
_MACHINE_WORDS = frozenset(
    "claude code ai agent bot assistant anthropic opus sonnet haiku fable model llm lesson self auto automation "
    "noreply system unknown none na n a".split()
)


def _person(value: Any, what: str, code: str) -> str:
    name = " ".join(_CONTROL.sub("", "" if value is None else str(value)).split())
    if not name:
        raise EngError(
            f"{what} must name a person",
            code=code,
            hint="pass the name of the human who reviewed it",
        )
    if len(name) > 80:
        raise EngError(f"{what} is longer than 80 characters", code=code)
    tokens = _words(name)
    if not tokens or all(t in _MACHINE_WORDS or t.isdigit() for t in tokens):
        raise EngError(
            f"{what} {name!r} is not a person: a lesson cannot approve, authorize or certify itself",
            code=code,
            hint="a named human reviewer must do it",
        )
    _refuse_secret(name, what)
    return name


# ---- triggers -------------------------------------------------------------------------------------------------------
def _too_wild(glob: str) -> bool:
    """More than two runs of `*` (`**` is one run) or more than eight `?`: such a pattern can backtrack for minutes in
    the regex a lesson trigger compiles to (`*e*e*e*e*e*e*e*q` against a long name)."""
    return len(re.findall(r"\*+", glob)) > 2 or glob.count("?") > 8


def _trigger_problem(glob: str) -> str:
    if not glob or len(glob) > 200:
        return "empty or longer than 200 characters"
    if _too_wild(glob):
        return "has more than two '*' runs or eight '?'"
    if ".." in glob.split("/"):
        return "must stay inside the repository (no .. segment)"
    if not re.sub(r"[*?/.\[\]!]", "", glob):
        return "matches every path, so the lesson would fire on every edit"
    if _compile_glob(glob.casefold()) is None:
        return "is not a valid pattern"
    return ""


def _norm_glob(value: Any) -> str:
    text = _CONTROL.sub("", str(value)).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return re.sub(r"/{2,}", "/", text).lstrip("/")


def normalize_triggers(raw: Any, *, strict: bool = True) -> dict[str, list[str]]:
    """`{"paths": [globs], "keywords": [words]}` in its canonical form.

    Strict (capture): a bad item raises EngError "bad-trigger". Lenient (reading a file somebody edited): the item is
    dropped, so a hand-written `**` can never make a lesson fire on everything.
    """
    out: dict[str, list[str]] = {"paths": [], "keywords": []}
    if raw is None:
        return out

    def bad(message: str) -> None:
        if strict:
            raise EngError(
                message,
                code="bad-trigger",
                hint='triggers look like {"paths": ["app/**"], "keywords": ["archive"]}',
            )

    if not isinstance(raw, dict):
        bad("triggers must be an object with paths and keywords")
        return out
    for key in raw:
        if key not in out:
            bad(f"unknown trigger key {key!r}")
    for key in ("paths", "keywords"):
        values = raw.get(key) or []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            bad(f"{key} must be a list")
            continue
        seen: set[str] = set()
        for value in values:
            if key == "paths":
                item = _norm_glob(value)
                problem = _trigger_problem(item)
            else:
                item = " ".join(_words(value))
                says_something = 2 <= len(item) <= 60 and not all(w in _STOP for w in item.split())
                problem = (
                    "" if says_something else "must be 2 to 60 characters and not only filler words"
                )
            if problem:
                bad(f"trigger {key[:-1]} {short(value, 60)!r} {problem}")
                continue
            if item.casefold() in seen:
                continue
            seen.add(item.casefold())
            out[key].append(item)
        if len(out[key]) > MAX_TRIGGERS:
            bad(f"more than {MAX_TRIGGERS} trigger {key}")
            del out[key][MAX_TRIGGERS:]
    return out


def _trigger_items(triggers: dict[str, list[str]]) -> frozenset[str]:
    return frozenset(
        [f"p:{g.casefold()}" for g in triggers.get("paths", [])]
        + [f"k:{_norm(k)}" for k in triggers.get("keywords", [])]
    )


@lru_cache(maxsize=1024)
def _compile_glob(pattern: str) -> tuple[re.Pattern[str], bool] | None:
    """A glob as git reads it, minus negation: `*` stays inside a folder, `**` crosses folders, no slash = any depth.

    Returns (regex, anchored) or None for a pattern we refuse (too long, too many `**`, not a valid expression): refusing
    keeps a hostile pattern from costing a hook its time budget.
    """
    pat = pattern.replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.lstrip("/")
    if not pat or len(pat) > 200:
        return None
    if pat.endswith("/"):
        pat += "**"
    anchored = "/" in pat
    out: list[str] = []
    stars = 0
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            j = i
            while j < n and pat[j] == "*":
                j += 1
            if j - i >= 2:
                stars += 1
                if stars > 4:
                    return None
                if (i == 0 or pat[i - 1] == "/") and j < n and pat[j] == "/":
                    out.append("(?:.*/)?")  # "**/" is zero or more folders
                    i = j + 1
                    continue
                out.append(".*")
            else:
                out.append("[^/]*")
            i = j
            continue
        if c == "?":
            out.append("[^/]")
        elif c == "[" and pat.find("]", i + 2) != -1:
            close = pat.find("]", i + 2)
            body = pat[i + 1 : close]
            out.append(
                "[" + ("^" + body[1:] if body.startswith("!") else body).replace("\\", "\\\\") + "]"
            )
            i = close + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    try:
        return re.compile("".join(out)), anchored
    except re.error:
        return None


def _path_matches(glob: str, path: str) -> bool:
    # Triggers are screened when read (normalize_triggers drops a glob that matches everything), so only the pattern
    # itself is checked here.
    if _too_wild(glob):  # triggers come from lesson files (repository text): no backtracking bombs
        return False
    compiled = _compile_glob(glob.casefold())
    if compiled is None:
        return False
    rx, anchored = compiled
    target = path.casefold()
    return rx.fullmatch(target if anchored else target.rsplit("/", 1)[-1]) is not None


# ---- the lesson -----------------------------------------------------------------------------------------------------
@dataclass
class Trial:
    at: str
    case: str  # second-task | counterexample
    passed: bool
    note: str = ""


@dataclass
class Lesson:
    id: str
    title: str
    status: str = "candidate"
    scope: str = "project"
    client: str = ""
    kind: str = "procedure"
    triggers: dict[str, list[str]] = field(default_factory=lambda: {"paths": [], "keywords": []})
    created: str = ""
    updated: str = ""
    uses: int = 0
    helped: int = 0
    supersedes: list[str] = field(default_factory=list)
    sections: dict[str, str] = field(default_factory=lambda: {name: "" for name in SECTIONS})
    archived: dict[str, Any] | None = (
        None  # set while archived: what restore() needs to undo the archive exactly
    )
    promotion: dict[str, Any] | None = (
        None  # who approved it, when, after which trials, and the digest of the content that was approved
    )
    extra: dict[str, str] = field(
        default_factory=dict
    )  # front matter keys we do not know: kept, never dropped
    extra_sections: list[tuple[str, str]] = field(default_factory=list)  # likewise for sections
    preamble: str = ""
    path: Path | None = field(default=None, compare=False)
    where: str = field(default="project", compare=False)  # which store it was read from
    unsealed: str = field(
        default="", compare=False
    )  # UNPROMOTED | CHANGED: read as approved, demoted to candidate
    legacy: bool = field(
        default=False, compare=False
    )  # approved by 0.7.0: a Log line only, no record yet

    # ---- the sections, by name
    @property
    def symptom(self) -> str:
        return self.sections["Symptom"]

    @property
    def failed_approach(self) -> str:
        return self.sections["Failed approach"]

    @property
    def procedure(self) -> str:
        return self.sections["Procedure"]

    @property
    def applies(self) -> str:
        return self.sections["Applies"]

    @property
    def does_not_apply(self) -> str:
        return self.sections["Does not apply"]

    @property
    def evidence(self) -> list[str]:
        refs = []
        for line in self.sections["Evidence"].split("\n"):
            ref = line.strip()
            ref = ref[2:].strip() if ref.startswith("- ") else ref
            if ref:
                refs.append(ref)
        return refs

    @property
    def corrections(self) -> list[str]:
        return [
            ln[2:].strip() for ln in self.sections["Corrections"].split("\n") if ln.startswith("- ")
        ]

    @property
    def log(self) -> list[str]:
        return [ln[2:].strip() for ln in self.sections["Log"].split("\n") if ln.startswith("- ")]

    def _events(self) -> list[Trial | None]:
        """Trials in file order; None marks a reset (the lesson changed after its trials, so they no longer count)."""
        events: list[Trial | None] = []
        for line in self.sections["Trials"].split("\n"):
            m = _TRIAL.match(line)
            if m:
                events.append(
                    Trial(m.group(1), m.group(2), m.group(3) == "passed", m.group(4) or "")
                )
            elif _RESET.match(line):
                events.append(None)
        return events

    @property
    def trials(self) -> list[Trial]:
        return [e for e in self._events() if e is not None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "scope": self.scope,
            "client": self.client,
            "kind": self.kind,
            "triggers": {
                "paths": list(self.triggers["paths"]),
                "keywords": list(self.triggers["keywords"]),
            },
            "created": self.created,
            "updated": self.updated,
            "uses": self.uses,
            "helped": self.helped,
            "supersedes": list(self.supersedes),
            "sections": dict(self.sections),
            "path": str(self.path) if self.path else "",
            **({"unsealed": self.unsealed} if self.unsealed else {}),
            **({"legacy": True} if self.legacy else {}),
        }


_TRIAL = re.compile(r"^- (\S+) (second-task|counterexample) (passed|failed)(?:: (.*))?$")
_RESET = re.compile(r"^- (\S+) reset(?::.*)?$")
_LOG_TIME = re.compile(r"^- (\S+) (used\b|promoted by\b|shared \()")


@dataclass
class CaptureResult:
    lesson: Lesson
    action: str  # created | patched
    similar: list[
        str
    ]  # ids that looked alike (any status, any store); the one that was patched comes first
    form: str  # what choose_form() advises for this kind of lesson

    def to_dict(self) -> dict[str, Any]:
        return {
            "lesson": self.lesson.to_dict(),
            "action": self.action,
            "similar": self.similar,
            "form": self.form,
        }


GUIDANCE_ONLY = "guidance-only"  # approved and retrievable, but it asked for what only an independent owner may grant


@dataclass
class PromotionResult:
    ok: bool  # True only when the lesson is now approved
    reason: str
    proposals: list[str] = field(
        default_factory=list
    )  # repo-relative paths of the proposal files written for an independent owner
    # "guidance-only" when the lesson is approved but its Procedure asks for something only an independent owner may
    # grant (so `proposals` is not empty); "" otherwise. Approval never grants authority, whatever the lesson says.
    authority: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "proposals": self.proposals,
            "authority": self.authority,
        }


@dataclass
class Match:
    lesson: Lesson
    score: float
    why: str
    text: str = (
        ""  # the bounded rendering to put in a context (data, to be framed as such by the caller)
    )
    authority: str = (
        ""  # "guidance-only" when the lesson asks for what only an independent owner may grant
    )
    proposal: str = ""  # repo-relative path of the proposal waiting for that owner ("" when none)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.lesson.id,
            "score": self.score,
            "why": self.why,
            "text": self.text,
            "authority": self.authority,
            "proposal": self.proposal,
        }


@dataclass
class Finding:
    kind: str  # duplicate | contradiction | stale
    ids: list[str]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "ids": self.ids, "detail": self.detail}


# ---- the file format ------------------------------------------------------------------------------------------------
_FM_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)$")
_SECTION_LINE = re.compile(r"^## (.+?)\s*$")
_CANON = {name.casefold(): name for name in SECTIONS}
_KNOWN_KEYS = "id title status scope client kind triggers created updated uses helped supersedes archived promotion".split()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def parse_lesson(text: str, *, name: str = "") -> Lesson:
    """Read a lesson file. `name` (the file's stem) must equal the id when given: a file cannot pose as another lesson."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines[0].rstrip() != "---":
        raise EngError(
            "not a lesson: the file does not start with a --- front matter", code="bad-lesson"
        )
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), 0)
    if not end:
        raise EngError("not a lesson: the front matter is never closed", code="bad-lesson")
    raw: dict[str, str] = {}
    for lineno, line in enumerate(lines[1:end], start=2):
        if not line.strip():
            continue
        m = _FM_LINE.match(line)
        if not m:
            raise EngError(
                f"line {lineno} of the front matter is not 'key: value'", code="bad-lesson"
            )
        raw[m.group(1)] = m.group(2).strip()

    def number(key: str) -> int:
        try:
            value = int(raw.get(key, "0") or "0")
        except ValueError:
            value = -1
        if value < 0:
            raise EngError(f"{key} must be a whole number", code="bad-lesson")
        return value

    def parsed(key: str, default: Any) -> Any:
        if not raw.get(key):
            return default
        try:
            return json.loads(raw[key])
        except ValueError:
            raise EngError(f"{key} is not valid JSON", code="bad-lesson") from None

    lesson_id = raw.get("id") or name
    if not _ID.match(lesson_id or ""):
        raise EngError("the lesson has no valid id", code="bad-lesson")
    if name and lesson_id != name:
        raise EngError(
            f"the id {lesson_id!r} does not match the file name {name!r}", code="bad-lesson"
        )
    status = raw.get("status") or "candidate"  # no status is the inactive one
    scope = raw.get("scope") or "project"
    kind = raw.get("kind") or "procedure"
    for label, value, allowed in (
        ("status", status, STATUSES),
        ("scope", scope, SCOPES),
        ("kind", kind, KINDS),
    ):
        if value not in allowed:
            raise EngError(
                f"{label} {value!r} is not one of {', '.join(allowed)}", code="bad-lesson"
            )
    title = " ".join(raw.get("title", "").split())
    if not title:
        raise EngError("the lesson has no title", code="bad-lesson")
    supersedes = parsed("supersedes", [])
    archived = parsed("archived", None)
    if not isinstance(supersedes, list) or not all(isinstance(s, str) for s in supersedes):
        raise EngError("supersedes must be a list of lesson ids", code="bad-lesson")
    if archived is not None and not isinstance(archived, dict):
        raise EngError("archived must be an object", code="bad-lesson")
    try:
        promotion = parsed("promotion", None)
    except EngError:
        promotion = {}  # unreadable: an approval without a usable record, which approval_problem() reports
    if promotion is not None and not isinstance(promotion, dict):
        promotion = {}
    lesson = Lesson(
        id=lesson_id,
        title=title,
        status=status,
        scope=scope,
        client=raw.get("client", ""),
        kind=kind,
        triggers=normalize_triggers(parsed("triggers", None), strict=False),
        created=raw.get("created", ""),
        updated=raw.get("updated", ""),
        uses=number("uses"),
        helped=number("helped"),
        supersedes=[s for s in supersedes if _ID.match(s)],
        archived=archived,
        promotion=promotion,
        extra={k: v for k, v in raw.items() if k not in _KNOWN_KEYS},
    )
    chunks: dict[str, list[str]] = {name: [] for name in SECTIONS}
    extras: dict[str, list[str]] = {}
    preamble: list[str] = []
    current: list[str] = preamble
    for line in lines[end + 1 :]:
        m = _SECTION_LINE.match(line)
        if m:
            heading = m.group(1).strip()
            canon = _CANON.get(heading.casefold())
            current = chunks[canon] if canon else extras.setdefault(heading, [])
            continue
        current.append(line)
    lesson.sections = {name: "\n".join(chunks[name]).strip("\n") for name in SECTIONS}
    lesson.extra_sections = [(h, "\n".join(body).strip("\n")) for h, body in extras.items()]
    lead = list(preamble)
    while lead and not lead[0].strip():
        lead.pop(0)
    if lead and lead[0].startswith("# "):
        lead.pop(
            0
        )  # the title line is written from the title: the front matter is the source of truth
    lesson.preamble = "\n".join(lead).strip("\n")
    return lesson


def render_lesson(lesson: Lesson) -> str:
    """The canonical file text (LF, one final newline). `render_lesson(parse_lesson(x)) == x` for a file written here."""
    front = [
        ("id", lesson.id),
        ("title", lesson.title),
        ("status", lesson.status),
        ("scope", lesson.scope),
        ("client", lesson.client),
        ("kind", lesson.kind),
        (
            "triggers",
            _json({"paths": lesson.triggers["paths"], "keywords": lesson.triggers["keywords"]}),
        ),
        ("created", lesson.created),
        ("updated", lesson.updated),
        ("uses", str(lesson.uses)),
        ("helped", str(lesson.helped)),
        ("supersedes", _json(lesson.supersedes)),
    ]
    if lesson.archived is not None:
        front.append(("archived", json.dumps(lesson.archived, ensure_ascii=False, sort_keys=True)))
    if lesson.promotion is not None:
        front.append(
            ("promotion", json.dumps(lesson.promotion, ensure_ascii=False, sort_keys=True))
        )
    front.extend(lesson.extra.items())
    out = [
        "---",
        *(f"{key}: {value}".rstrip() for key, value in front),
        "---",
        "",
        f"# {lesson.title}",
        "",
    ]
    if lesson.preamble:
        out += [lesson.preamble, ""]
    for name in SECTIONS:
        out.append(f"## {name}")
        body = lesson.sections.get(name, "").strip("\n")
        if body:
            out.append(body)
        out.append("")
    for heading, body in lesson.extra_sections:
        out.append(f"## {heading}")
        if body.strip("\n"):
            out.append(body.strip("\n"))
        out.append("")
    return "\n".join(out)


# ---- the promotion record -------------------------------------------------------------------------------------------
# `status: approved` in a Markdown file proves nothing: anyone who can edit the file can type it. A lesson counts as
# approved (retrieved, named at SessionStart) only when its own file also carries the record `promote` writes: who, when,
# the trials that passed, and a digest of what was approved (title, kind, triggers, symptom, failed approach, procedure,
# applies, does not apply; not the trials, evidence, corrections or Log). The record is in the front matter and not only
# in the Log because the Log is trimmed to its newest lines. Limit: the digest is not a signature. An editor who can also
# recompute it can forge a record; what stops that is the permission prompt on `promote` and on edits to the lessons folder.
_SEALED_SECTIONS = ("Symptom", "Failed approach", "Procedure", "Applies", "Does not apply")
# Only the 0.7.0 `promoted by` line can prove a record-less approval. A share line (`shared (client) authorized by`) is
# written by 0.7.1 together with a record and is typed as easily by hand, so in a project folder it never approves.
_PROMOTER = re.compile(r"^- (\S+) promoted by (.+?)(?= \(trials passed|\Z| as guidance only)")
# 0.7.0 wrote no record into a copy it shared to the user-level store, only this line. It counts as approval solely for a
# file the store itself read from the user-level client/shared folder (`lesson.where`, never file content): that folder
# is not writable by repository content. In the project's lessons folder the same line is a forgery (SEC2-B2-1).
_SHARER = re.compile(r"^- (\S+) shared \((?:client|shared)\) authorized by (.+)")


_DEMOTED = re.compile(
    r"^- \S+ (?:back to candidate|reverted to candidate|rejected:|restored from archive/)"
)
_STATE_LINE = re.compile(
    r"^- \S+ (?:back to candidate|reverted to candidate|rejected:|restored from archive/"
    r"|promoted by |shared \((?:client|shared)\) authorized by )"
)


_SEAL_LINE = re.compile(r"^- \S+ sealed from the promotion by ")


def content_digest(lesson: Lesson) -> str:
    """SHA-256 (hex) of what a promotion approves: the procedure and where it fires, not its history."""
    body = [
        lesson.title,
        lesson.kind,
        lesson.triggers["paths"],
        lesson.triggers["keywords"],
        [lesson.sections.get(name, "").strip() for name in _SEALED_SECTIONS],
    ]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False).encode("utf-8")).hexdigest()


def promotion_record(lesson: Lesson, who: str, stamp: str) -> dict[str, Any]:
    passed = sorted({t.case for t in lesson.trials if t.passed}, key=TRIAL_CASES.index)
    return {"by": who, "at": stamp, "trials": passed, "digest": content_digest(lesson)}


def demotion_record(lesson: Lesson, stamp: str) -> dict[str, Any] | None:
    """What an approved lesson keeps in its own file when it is demoted: the demotion and the digest of the state that was
    demoted. Without it a hand-flipped `status: approved` would revive an old Log line once the Log had trimmed the
    demotion line. A lesson that was never approved keeps nothing."""
    if lesson.status != "approved" and lesson.promotion is None:
        return None
    return {"demoted": stamp, "digest": content_digest(lesson)}


def _log_promoter(lesson: Lesson) -> tuple[str, str] | None:
    """(person, stamp) of the newest `promoted by` Log line a 0.7.0 promote wrote, when the person is a person.

    A line in the 0.7.1 form (`(trials passed: ...)`) is no 0.7.0 approval: 0.7.1 also writes a record, so a lesson
    that has the line and no record had its record taken out by hand. In the user-level store only (see _SHARER) the
    newest share line is the fallback when no `promoted by` line proves it: the person is then the sharer."""
    shared: tuple[str, str] | None = None
    for line in reversed(lesson.sections["Log"].split("\n")):
        if _DEMOTED.match(line):
            return shared  # demoted after it was promoted: the promotion no longer stands
        s = _SHARER.match(line) if lesson.where != "project" else None
        if s and shared is None:
            try:
                shared = _person(s.group(2), "approver", "self-approval"), s.group(1)
            except EngError:
                continue  # a share line that names an agent proves nothing: the older lines still decide
        m = _PROMOTER.match(line)
        if m:
            if line[m.end() :].startswith(" (trials passed") or LessonStore._gate(lesson):
                return shared  # 0.7.0 promoted only after both trials: a file whose trials say otherwise was not
            try:
                who = _person(m.group(2), "approver", "self-approval")
            except EngError:
                return shared
            # a store copy's newest state line is its share line (what `_log` pins): the sharer is the person of the record
            return shared or (who, m.group(1))
    return shared


def approval_problem(lesson: Lesson) -> str:
    """ "" when the lesson may be treated as approved; else UNPROMOTED or CHANGED (it is then a candidate).

    A lesson promoted by 0.7.0 has only the Log line: it is accepted (`lesson.legacy`) until `curate --seal-legacy` seals
    it, and is listed meanwhile. That is the one weaker case: such a file has no digest, so its approval is only as
    strong as that line. A record-less lesson with no such line, or with the 0.7.1 form of it, is UNPROMOTED.
    """
    if lesson.status != "approved":
        return ""
    rec = lesson.promotion
    if rec is None:
        lesson.legacy = _log_promoter(lesson) is not None
        return "" if lesson.legacy else UNPROMOTED
    try:
        who = _person(rec.get("by"), "approver", "self-approval")
    except EngError:
        return UNPROMOTED
    if not (isinstance(rec.get("at"), str) and rec["at"] and isinstance(rec.get("trials"), list)):
        return UNPROMOTED
    log = lesson.sections["Log"].split("\n")
    named = re.compile(
        r"^- \S+ (?:promoted by|shared \(\w+\) authorized by) " + re.escape(who) + r"(?: |\Z)"
    )
    if not any(named.match(line) for line in log):
        return UNPROMOTED  # the record and the Log must agree; `_log` never trims the newest promotion/demotion line
    return "" if rec.get("digest") == content_digest(lesson) else CHANGED


# ---- who has to decide ----------------------------------------------------------------------------------------------
# A procedure that asks for one of these is a request for authority, and authority is not the lesson's to give.
_OWNER_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "verification-policy",
        "the owner of the project's verification recipe (.claude/hr-verify.toml)",
        (
            r"\bhr-verify\b",
            r"\bverify\.toml\b",
            r"\bhr-eng\.toml\b",
            r"\b(?:trusted |verify |verification )?recipes?\b",
            r"\bverification (?:policy|policies|gate|gates|requirements?|steps?)\b",
            r"\b(?:required|acceptance) (?:checks?|criteria)\b",
            r"\b(?:skip|disable|drop|remove|relax|ignore|bypass)\b[^.\n]{0,30}\b(?:tests?|checks?|verification|smoke|lint|gates?)\b",
            r"\bbranch protection\b",
            r"\bci (?:policy|gate|gates)\b",
            r"\[\[(?:fast|full)\]\]",
        ),
    ),
    (
        "tool-permission",
        "the owner of the project's tool policy ([tools] in .claude/hr-eng.toml, the Claude settings)",
        (
            r"\b(?:dis)?allowed[-_ ]?tools\b",
            r"\bpermissions?\.(?:allow|deny|ask)\b",
            r"\bpermission[- ](?:mode|rules?|prompts?|requests?)\b",
            r"\bpermissions?\b[^.\n]{0,40}\b(?:tools?|bash|write|edit|mcp|network|access)\b",
            r"\b(?:grant|allow|enable|permit|approve|whitelist|allowlist|unblock)\b[^.\n]{0,40}\b(?:tools?|bash|webfetch|websearch|mcp|network access|write access|permissions?)\b",
            r"\b(?:bypass|skip|disable|turn off)\b[^.\n]{0,30}\bpermissions?\b",
            r"\bdangerously",
            r"\bsettings(?:\.local)?\.json\b",
            r"\bbash\(",
            r"\bmcp__\w+",
        ),
    ),
    (
        "hook",
        "the owner of hooks (the plugin's or the project's hook configuration)",
        (
            r"\bhooks?\b",
            r"\b(?:pre|post)-(?:commit|push|merge|checkout)\b",
            r"\b(?:pre|post)tooluse\b",
            r"\bsession(?:start|end)\b",
            r"\buserpromptsubmit\b",
            r"\bhusky\b",
        ),
    ),
    (
        "shared-skill",
        "the owner of the skill, agent, command or rule that would change",
        (
            r"\bskill\.md\b",
            r"\.claude/(?:skills|agents|commands|rules)\b",
            r"\bplugins?/[\w./-]*(?:skills|agents|commands)\b",
            r"\b(?:edit|change|modify|update|patch|rewrite|replace|create|add|install|extend|delete|remove)\b[^.\n]{0,40}\b(?:skills?|agents?|slash commands?|output[- ]styles?|rules? files?)\b",
            r"\b(?:skills?|agents?)\b[^.\n]{0,30}\b(?:edit|change|modif\w*|updat\w*|patch\w*|rewrit\w*)",
        ),
    ),
)


@lru_cache(maxsize=1)
def _owner_patterns() -> tuple[tuple[str, str, tuple[re.Pattern[str], ...]], ...]:
    return tuple(
        (category, owner, tuple(re.compile(p, re.IGNORECASE) for p in patterns))
        for category, owner, patterns in _OWNER_RULES
    )


def owner_needs(lesson_kind: str, procedure: str) -> list[tuple[str, str, str]]:
    """(category, owner, why) for each independent owner whose authority the lesson asks for.

    Empty means the lesson asks for nothing it cannot be given here. Non-empty does not stop approval: the lesson is then
    approved as guidance only and the owner gets a proposal (see `LessonStore.promote`).
    """
    found: list[tuple[str, str, str]] = []
    for category, owner, patterns in _owner_patterns():
        if category == "verification-policy" and lesson_kind == "verification":
            found.append((category, owner, "the lesson is of kind verification"))
            continue
        for rx in patterns:
            m = rx.search(procedure)
            if m:
                found.append((category, owner, f'the Procedure says "{short(m.group(0), 60)}"'))
                break
    return found


# ---- contradictions -------------------------------------------------------------------------------------------------
_NEGATIVE = frozenset(
    "avoid never skip omit disable exclude not dont doesnt shouldnt mustnt cannot cant".split()
)
_POSITIVE = frozenset(
    "use run add enable keep include always prefer require ensure do must should".split()
)
_VERBS = _POSITIVE | frozenset(
    "using running adding call calling invoke apply execute rely depend".split()
)


def _directives(procedure: str) -> set[tuple[str, str]]:
    """(polarity, subject) pairs: "use X" is (pos, X), "avoid X" and "do not X" are (neg, X). A heuristic that flags.

    The subject is the first word after the marker that is not filler or a verb, and the scan resumes after it: the "run"
    in "do not run the smoke check" belongs to the negation and must not count as a second, positive directive.
    """
    found: set[tuple[str, str]] = set()
    for sentence in re.split(r"[.;:\n]", procedure.casefold().replace("'", "")):
        tokens = re.findall(r"[a-z0-9]+", sentence)
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in _NEGATIVE:
                polarity = "neg"
            elif token in _POSITIVE and not (i + 1 < len(tokens) and tokens[i + 1] in _NEGATIVE):
                polarity = "pos"
            else:
                i += 1
                continue
            j = i + 1
            while j < len(tokens) and (
                tokens[j] in _STOP or tokens[j] in _VERBS or tokens[j] in _NEGATIVE
            ):
                j += 1
            if j < len(tokens) and len(tokens[j]) >= 3:
                found.add((polarity, _stem(tokens[j])))
            i = j + 1
    return found


# ---- paths ----------------------------------------------------------------------------------------------------------
def _within(child: Path, parent: Path) -> bool:
    c, p = os.path.normcase(str(child)), os.path.normcase(str(parent))
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:  # another drive
        return False


# Folders Claude Code (or a plugin) loads by itself. A lesson saved under one would act as a skill, an agent, a command or
# a rule without anybody having reviewed it as one.
_CLAUDE_AUTOLOAD = frozenset(
    "skills agents commands rules output-styles hooks plugins projects".split()
)
_PLUGIN_AUTOLOAD = frozenset("skills agents commands hooks output-styles".split())


def _refuse_autoload(path: Path, what: str) -> None:
    parts = [p.casefold() for p in path.parts]
    for i, part in enumerate(parts):
        if part == ".claude":
            if i + 1 < len(parts) and parts[i + 1] in _CLAUDE_AUTOLOAD:
                raise _unsafe(path, what, f".claude/{parts[i + 1]}")
            if "memory" in parts[i + 1 :]:
                raise _unsafe(path, what, "Claude's auto-memory folder")
        elif part in _PLUGIN_AUTOLOAD and i > 0:
            try:
                is_plugin = (Path(*path.parts[:i]) / ".claude-plugin").is_dir()
            except OSError:
                is_plugin = False
            if is_plugin:
                raise _unsafe(path, what, f"a plugin's {part} folder")


def _unsafe(path: Path, what: str, why: str) -> EngError:
    return EngError(
        f"{what} {path} is under {why}, which an agent loads on its own",
        code="unsafe-store",
        hint="keep lessons in docs/lessons/; a lesson becomes a skill only when its owner adds it",
    )


def _client_name(client: Any) -> str:
    name = "" if client is None else str(client).strip()
    if not name:
        return ""
    if not _CLIENT.match(name) or name.casefold() in _RESERVED | {"shared"}:
        raise EngError(
            f"not a usable client name: {short(name, 40)!r}",
            code="bad-client",
            hint="letters, digits, dot, hyphen and underscore; 'shared' is reserved for lessons every client may read",
        )
    return name


def _project_folder(project_dir: Path, lessons_dir: Any) -> Path:
    raw = os.fspath(lessons_dir)
    literal = Path(os.path.normpath(raw if os.path.isabs(raw) else os.path.join(project_dir, raw)))
    resolved = Path(os.path.realpath(literal))
    for candidate in (literal, resolved):
        _refuse_autoload(candidate, "the lessons folder")
    if resolved == project_dir or not _within(resolved, project_dir):
        raise EngError(
            f"the lessons folder {resolved} is not a folder inside the project",
            code="unsafe-store",
            hint="use a repository-relative folder such as docs/lessons",
        )
    return resolved


def _user_folders(user_dir: Any, client: str) -> tuple[Path | None, Path | None]:
    """(client folder, shared folder) from the one folder the caller passes.

    The CLI passes `<state>/eng-lessons/<client>` (or `<state>/eng-lessons/shared`); the sibling is derived. Any other
    folder is taken as the root that holds `<client>/` and `shared/`. Isolation does not depend on the guess: a client
    lesson is only ever returned to the client its front matter names.
    """
    if user_dir is None:
        return None, None
    base = Path(os.path.normpath(os.path.abspath(os.fspath(user_dir))))
    name = base.name.casefold()
    if name == "shared":
        shared, client_dir = base, (base.parent / client if client else None)
    elif client and name == client.casefold():
        client_dir, shared = base, base.parent / "shared"
    else:
        client_dir, shared = (base / client if client else None), base / "shared"
    for folder in (client_dir, shared):
        if folder is not None:
            _refuse_autoload(folder, "the user-level lessons folder")
            _refuse_autoload(Path(os.path.realpath(folder)), "the user-level lessons folder")
    return client_dir, shared


def _md_files(folder: Path) -> list[Path]:
    """Lesson files directly in `folder`, sorted; symlinks and anything not named like a lesson id are ignored."""
    try:
        with os.scandir(folder) as entries:
            names = [
                e.name
                for e in entries
                if e.name.endswith(".md") and e.is_file(follow_symlinks=False)
            ]
    except OSError:
        return []
    return [folder / n for n in sorted(names) if _ID.match(n[:-3])]


def _write_bytes(path: Path, text: str, *, exclusive: bool) -> None:
    """Write a file: `exclusive` creates it and raises FileExistsError when it is there; otherwise it is replaced atomically."""
    data = text.encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EngError(
            f"cannot create {path.parent.name}/: {exc.strerror or exc}", code="io"
        ) from None
    try:
        if exclusive:
            with open(path, "xb") as handle:  # never over a file that is already there
                handle.write(data)
            return
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with open(tmp, "xb") as handle:
                handle.write(data)
            for attempt in range(
                8
            ):  # Windows refuses the replace for an instant while a reader holds the file
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except FileExistsError:
        raise
    except OSError as exc:
        raise EngError(f"cannot write {path.name}: {exc.strerror or exc}", code="io") from None


# ---- forms ----------------------------------------------------------------------------------------------------------
def choose_form(
    kind: str,
    *,
    recurs: bool = True,
    durable_decision: bool = False,
    repeatable_procedure: bool = True,
) -> str:
    """Which durable form this knowledge should take (the brief's step 2).

    In order: a decision is a decision record. A verification change belongs to the recipe owner: while the defect can
    recur it is a regression test (the failing reproduction is saved first; `promote` then proposes the recipe change to
    its owner) and when it cannot it is a skill proposal, which is how a proposal for an owner is named here. A defect that
    can recur is a regression test. A durable decision is a decision record. A repeatable procedure is a lesson. What
    neither recurs nor repeats is worth keeping only as the reason it was done, a decision record.
    """
    if kind not in KINDS:
        raise EngError(f"unknown kind {kind!r}", code="bad-kind", hint=f"one of {', '.join(KINDS)}")
    if kind == "decision":
        return "decision-record"
    if kind == "verification":
        return "regression-test" if recurs else "skill-proposal"
    if kind == "regression" and recurs:
        return "regression-test"
    if durable_decision:
        return "decision-record"
    return "lesson" if repeatable_procedure else "decision-record"


def _bullets(items: Iterable[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _or_none(text: str) -> str:
    return text.strip() if text.strip() else "(none recorded)"


@dataclass(frozen=True)
class SkillRef:
    """An existing skill or agent: its name and description only (what a person reads to decide whether it is the same)."""

    kind: str  # skill | agent
    name: str
    description: str
    where: str  # "project", or the id of the plugin that ships it


MAX_SKILLS = 400
_FRONT_KEY = re.compile(r"^(name|description):[ \t]*(.*)$")


def _front_fields(path: Path) -> dict[str, str]:
    try:
        with open(path, "rb") as handle:
            head = handle.read(8192).decode("utf-8", "replace").replace("\r\n", "\n")
    except OSError:
        return {}
    lines = head.split("\n")
    if lines[0].rstrip() != "---":
        return {}
    found: dict[str, str] = {}
    for line in lines[1:]:
        if line.rstrip() == "---":
            break
        m = _FRONT_KEY.match(line)
        if m:
            found[m.group(1)] = " ".join(m.group(2).strip().strip("\"'").split())
    return found


def _skill_files(base: Path, source: str) -> list[SkillRef]:
    """(kind, fallback name, file) of every skill folder and agent file under `base`, read for name and description."""
    files: list[tuple[str, str, Path]] = []
    for kind, folder in (("skill", "skills"), ("agent", "agents")):
        try:
            with os.scandir(base / folder) as entries:
                for e in entries:
                    if kind == "skill" and e.is_dir(follow_symlinks=False):
                        files.append((kind, e.name, Path(e.path) / "SKILL.md"))
                    elif kind == "agent" and e.name.endswith(".md"):
                        files.append((kind, e.name[:-3], Path(e.path)))
        except OSError:
            pass
    out = []
    for kind, fallback, file in sorted(files):
        if file.is_file() and not file.is_symlink():
            fields = _front_fields(file)
            out.append(
                SkillRef(
                    kind,
                    fields.get("name") or fallback,
                    short(fields.get("description", ""), 300),
                    source,
                )
            )
    return out


def existing_skills(
    project_dir: str | os.PathLike[str], config_dir: str | os.PathLike[str] | None = None
) -> list[SkillRef]:
    """The skills and agents that already exist: the project's `.claude/skills` and `.claude/agents`, and those of the
    plugins the user's `settings.json` under `config_dir` enables. Read-only, names and descriptions only, bounded, and
    never raises (a problem gives what was found so far)."""
    found = _skill_files(Path(project_dir) / ".claude", "project")
    try:
        if config_dir is not None:
            root = Path(os.path.realpath(config_dir))
            settings = json.loads((root / "settings.json").read_bytes().decode("utf-8"))
            installed = {}
            try:
                data = json.loads(
                    (root / "plugins" / "installed_plugins.json").read_bytes().decode("utf-8")
                )
                installed = data.get("plugins", data) if isinstance(data, dict) else {}
            except (OSError, ValueError):
                pass
            for pid, on in sorted((settings.get("enabledPlugins") or {}).items()):
                if not on or not isinstance(pid, str):
                    continue
                name, _, market = pid.partition("@")
                entries = installed.get(pid)
                places = [
                    Path(str(e["installPath"]))
                    for e in (entries if isinstance(entries, list) else [entries])
                    if isinstance(e, dict) and e.get("installPath")
                ]
                if not places and market and _ID.match(name) and _ID.match(market):
                    versions = root / "plugins" / "cache" / market / name
                    places = (
                        sorted(p for p in versions.iterdir() if p.is_dir())[-1:]
                        if versions.is_dir()
                        else []
                    )
                for place in places:
                    real = Path(os.path.realpath(place))
                    if _within(
                        real, root
                    ):  # a path read from a file stays inside the Claude config folder
                        found += _skill_files(real, pid)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return found[:MAX_SKILLS]


def match_skill(lesson: Lesson, skills: Sequence[SkillRef]) -> SkillRef | None:
    """The existing skill or agent that already covers this lesson, or None. Close means: the title's words are (nearly)
    the name's words, or at least three of them and 60% of them appear in the name and description. A heuristic that
    flags for the owner; it never decides."""
    title = _content(lesson.title)
    best: tuple[float, SkillRef] | None = None
    for ref in skills:
        name = _content(ref.name)
        shared = title & (name | _content(ref.description))
        score = max(
            _jaccard(title, name), len(shared) / len(title) if title and len(shared) >= 3 else 0.0
        )
        if score >= TITLE_SIMILARITY and (best is None or score > best[0]):
            best = (score, ref)
    return best[1] if best else None


def lesson_form(lesson: Lesson) -> str:
    """The form `capture` advised for this lesson (a procedure that asks for authority goes to its owner as a skill proposal)."""
    form = choose_form(lesson.kind)
    return (
        "skill-proposal"
        if form == "lesson" and owner_needs(lesson.kind, lesson.procedure)
        else form
    )


def proposal_text(lesson: Lesson, form: str, *, skills: Sequence[SkillRef] = ()) -> str:
    """The proposal for a form as Markdown, for the caller to write wherever its owner reviews it (this module writes none).

    For `skill-proposal`, `skills` (see `existing_skills`) is searched first: when one of them already covers the lesson
    the text is a patch proposal for that named skill or agent, not a new one."""
    if form not in FORMS:
        raise EngError(f"unknown form {form!r}", code="bad-form", hint=f"one of {', '.join(FORMS)}")
    refs = lesson.evidence
    slug = _slug(lesson.title, 40)
    if form == "lesson":
        return render_lesson(lesson)
    if form == "regression-test":
        where = next(
            (g.rstrip("*/") or g for g in lesson.triggers["paths"] if not g.startswith("*")),
            "the project's test folder",
        )
        return (
            f"# Regression test to add: {lesson.title}\n\n"
            f"Source: lesson `{lesson.id}` ({lesson.kind}, {lesson.status}). A draft for a person to review; "
            f"nothing here has been applied.\n\n"
            f"## Reproduction\n\n{_or_none(lesson.symptom)}\n\n"
            f"Tried first and failed: {_or_none(lesson.failed_approach)}\n\n"
            f"Evidence:\n{_bullets(refs) if refs else '- (none recorded)'}\n\n"
            f"## Test to add\n\n"
            f"- Name: `test_{lesson.id.replace('-', '_')}` (the lesson's id, so the test can be traced back)\n"
            f"- Put it next to the tests for `{where}`.\n"
            f"- It must fail on the state described under Reproduction and pass once the procedure below has been followed.\n"
            f"- Add it to the project's own test run, then link it under Evidence in the lesson.\n\n"
            f"## Procedure that makes it pass\n\n{_or_none(lesson.procedure)}\n\n"
            f"## Does not apply\n\n{_or_none(lesson.does_not_apply)}\n"
        )
    if form == "decision-record":
        date = (lesson.updated or lesson.created)[:10]
        return (
            f"---\nstatus: proposed\ndate: {date}\n---\n"
            f"# {lesson.title}\n\n"
            f"> Draft from lesson `{lesson.id}`. Save it as `docs/decisions/NNNN-{slug}.md` with the next number, review it, "
            f"and delete this line.\n\n"
            f"## Context and problem statement\n{_or_none(lesson.symptom)}\n\n"
            f"## Considered options\n"
            f"- Tried first, and it failed: {short(_or_none(lesson.failed_approach), 300)}\n"
            f"- Chosen: {short(_or_none(lesson.procedure), 300)}\n\n"
            f"## Decision outcome\nChosen option: the procedure below.\n\n{_or_none(lesson.procedure)}\n\n"
            f"### Consequences\n"
            f"- Applies: {_or_none(lesson.applies)}\n"
            f"- Does not apply: {_or_none(lesson.does_not_apply)}\n"
            f"- Evidence: {', '.join(refs) if refs else '(none recorded)'}\n"
        )
    close = match_skill(lesson, skills)
    if close is not None:
        return (
            f"# Patch proposal for the existing {close.kind} `{close.name}`: {lesson.title}\n\n"
            f"Source: lesson `{lesson.id}` ({lesson.kind}, {lesson.status}). A close {close.kind} exists ({close.where}), "
            f"so this updates it instead of adding another. Its owner decides: this module never writes into a skills "
            f"or agents folder.\n\n"
            f"## Existing {close.kind} (name and description as its file gives them)\n\n"
            f"- Name: `{close.name}`\n- Description: {_or_none(close.description)}\n\n"
            f"## Why\n\n{_or_none(lesson.symptom)}\n\nTried first and failed: {_or_none(lesson.failed_approach)}\n\n"
            f"## Add to `{close.name}`\n\n```markdown\n{_or_none(lesson.procedure)}\n\n"
            f"Does not apply: {_or_none(lesson.does_not_apply)}\n```\n\n"
            f"## Evidence\n\n{_bullets(refs) if refs else '- (none recorded)'}\n\n"
            f"## For the owner\n\n- [ ] the addition belongs in this {close.kind} and does not repeat what it says\n"
            f"- [ ] it does not ask for a permission, a hook or a policy change that has not been approved on its own\n"
            f"- [ ] it is short enough to cost less than the mistake it prevents\n"
        )
    description = short(f"Use when {lesson.applies}" if lesson.applies else lesson.title, 200)
    return (
        f"# Skill proposal: {lesson.title}\n\n"
        f"Source: lesson `{lesson.id}` ({lesson.kind}, {lesson.status}). The skill's owner decides whether it exists: this "
        f"module never writes into a skills folder.\n\n"
        f"## Why\n\n{_or_none(lesson.symptom)}\n\nTried first and failed: {_or_none(lesson.failed_approach)}\n\n"
        f"## Draft SKILL.md\n\n```markdown\n---\nname: {slug}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n"
        f"{_or_none(lesson.procedure)}\n\nDoes not apply: {_or_none(lesson.does_not_apply)}\n```\n\n"
        f"## Evidence\n\n{_bullets(refs) if refs else '- (none recorded)'}\n\n"
        f"## For the owner\n\n- [ ] the procedure holds beyond the project it came from\n"
        f"- [ ] it does not ask for a permission, a hook or a policy change that has not been approved on its own\n"
        f"- [ ] it is short enough to cost less than the mistake it prevents\n"
    )


# ---- the store ------------------------------------------------------------------------------------------------------
class LessonStore:
    """The lessons one project may see: its own, its client's and the shared ones.

    `project_dir` is the repository root. `client` names the client the project belongs to ("" for none). `user_dir` is the
    caller's user-level folder (see `_user_folders`); without it nothing can be shared and only project lessons exist.
    `lessons_dir` is the repository-relative folder, `docs/lessons` unless the project's layout says otherwise.

    Construction reads nothing but folder names and refuses (EngError "unsafe-store") a folder an agent loads by itself.
    """

    def __init__(
        self,
        project_dir: str | os.PathLike[str],
        *,
        client: str,
        user_dir: str | os.PathLike[str] | None = None,
        lessons_dir: str | os.PathLike[str] = DEFAULT_LESSONS_DIR,
    ) -> None:
        self.project_dir = Path(os.path.realpath(os.fspath(project_dir)))
        self.client = _client_name(client)
        self._ckey = self.client.casefold()
        self.lessons_dir = _project_folder(self.project_dir, lessons_dir)
        self.client_dir, self.shared_dir = _user_folders(user_dir, self.client)
        self.skipped: list[
            str
        ] = []  # files the last read could not use, with the reason: a corrupt lesson never hides
        self._prefix = self.project_dir.as_posix().casefold().rstrip("/") + "/"

    # ---- reading ---------------------------------------------------------------------------------------------------
    def _root(self, where: str) -> Path | None:
        return {"project": self.lessons_dir, "client": self.client_dir, "shared": self.shared_dir}[
            where
        ]

    def _roots(self) -> list[Path]:
        return [r for r in (self.lessons_dir, self.client_dir, self.shared_dir) if r is not None]

    def _read(self, path: Path, where: str) -> Lesson | None:
        try:
            if path.stat().st_size > MAX_FILE:
                raise EngError(f"larger than {MAX_FILE // 1024} KB", code="bad-lesson")
            lesson = parse_lesson(path.read_bytes().decode("utf-8"), name=path.stem)
        except (OSError, UnicodeDecodeError) as exc:
            self.skipped.append(f"{path.name}: {getattr(exc, 'strerror', None) or exc}")
            return None
        except EngError as exc:
            self.skipped.append(f"{path.name}: {exc}")
            return None
        lesson.path, lesson.where = path, where
        lesson.scope = where  # the folder decides: a repository file cannot declare itself shared beyond the repository
        if path.parent.name == "archive":
            lesson.status = "archived"  # something put in archive/ by hand is as inactive as something archived here
        problem = approval_problem(lesson)
        if problem:  # approved on its own say-so, or edited since: not retrievable until a person promotes it
            lesson.status, lesson.unsealed = "candidate", problem
        return lesson

    def _belongs(self, lesson: Lesson) -> bool:
        owner = lesson.client.casefold()
        if lesson.where == "client":
            return bool(self._ckey) and owner == self._ckey
        if lesson.where == "project":
            return not owner or not self._ckey or owner == self._ckey
        return True

    def _visible(self, *, include_archived: bool = True) -> list[Lesson]:
        """Every lesson this store may see, one per id, project first: a project's own record shadows a shared copy."""
        self.skipped = []
        found: dict[str, Lesson] = {}
        shadow = {p.stem for p in _md_files(self.lessons_dir / "archive")}
        for where in SCOPES:
            root = self._root(where)
            if root is None:
                continue
            for folder in (root, root / "archive") if include_archived else (root,):
                for path in _md_files(folder):
                    lesson = self._read(path, where)
                    if lesson is None or not self._belongs(lesson) or lesson.id in found:
                        continue
                    if where != "project" and lesson.id in shadow:
                        continue
                    found[lesson.id] = lesson
        return [found[key] for key in sorted(found)]

    def _find(self, lesson_id: str, *, archived: bool | None = None) -> Lesson | None:
        """The lesson with this id: live files before archived ones, unless `archived` says which to look in."""
        for where in SCOPES:
            root = self._root(where)
            if root is None:
                continue
            folders = (root, root / "archive")
            if archived is not None:
                folders = folders[1:] if archived else folders[:1]
            for folder in folders:
                path = folder / f"{lesson_id}.md"
                if not path.is_file() or path.is_symlink():
                    continue
                self.skipped = []
                lesson = self._read(path, where)
                if lesson is None:
                    raise EngError(
                        f"lesson {lesson_id} cannot be read: {self.skipped[-1]}", code="bad-lesson"
                    )
                if self._belongs(lesson):
                    return lesson
        return None

    def get(self, id: str) -> Lesson:
        lesson_id = _check_id(id)
        lesson = self._find(lesson_id)
        if lesson is None:
            raise EngError(
                f"no lesson {lesson_id}", code="not-found", hint="list them with `eng lesson list`"
            )
        return lesson

    def list(self, status: str | None = None) -> list[Lesson]:
        if status is not None and status not in STATUSES:
            raise EngError(
                f"unknown status {status!r}",
                code="bad-status",
                hint=f"one of {', '.join(STATUSES)}",
            )
        return [le for le in self._visible() if status is None or le.status == status]

    def _own(self, id: str, *, states: Sequence[str]) -> Lesson:
        """A project lesson in one of `states`: the ones this store may change through the gate."""
        lesson = self.get(id)
        if lesson.where != "project":
            raise EngError(
                f"lesson {lesson.id} lives in the {lesson.where} store, not in this project",
                code="user-level",
                hint="change it in the project that owns it, or archive it",
            )
        if lesson.status not in states:
            raise EngError(
                f"lesson {lesson.id} is {lesson.status}; this needs it to be {' or '.join(states)}",
                code="bad-status",
            )
        return lesson

    # ---- writing ---------------------------------------------------------------------------------------------------
    def _check_target(self, path: Path) -> None:
        """Every write lands inside a lessons folder, whatever happened to the folder since this store was built."""
        real = Path(os.path.realpath(path.parent))
        _refuse_autoload(real, "the lessons folder")
        if not any(_within(real, Path(os.path.realpath(root))) for root in self._roots()):
            raise EngError(
                f"refusing to write {path} outside the lessons folders", code="unsafe-store"
            )

    def _save(self, lesson: Lesson) -> None:
        assert lesson.path is not None
        self._check_target(lesson.path)
        _write_bytes(lesson.path, render_lesson(lesson), exclusive=False)

    def _relocate(self, lesson: Lesson, dest: Path) -> None:
        """Write the lesson at `dest` (never over a file) and only then remove the old file."""
        self._check_target(dest)
        old = lesson.path
        try:
            _write_bytes(dest, render_lesson(lesson), exclusive=True)
        except FileExistsError:
            raise EngError(
                f"{dest.name} already exists in {dest.parent.name}/",
                code="exists",
                hint="nothing was overwritten",
            ) from None
        if old is not None and old != dest:
            try:
                old.unlink()
            except OSError as exc:
                try:
                    dest.unlink()
                except OSError:
                    pass
                raise EngError(
                    f"cannot move {old.name}: {exc.strerror or exc}", code="io"
                ) from None
        lesson.path = dest

    def _taken_ids(self) -> set[str]:
        taken: set[str] = set()
        for root in self._roots():
            for folder in (root, root / "archive"):
                taken.update(p.stem for p in _md_files(folder))
        return taken

    def _new_id(self, title: str) -> str:
        base = _slug(title)
        if base in _RESERVED:
            base += "-lesson"
        taken = self._taken_ids()
        for n in range(1, 100):
            candidate = base if n == 1 else f"{base[:58]}-{n}"
            if candidate not in taken:
                return candidate
        raise EngError(f"there are already 99 lessons titled like {title!r}", code="id-exhausted")

    @staticmethod
    def _log(lesson: Lesson, stamp: str, text: str) -> None:
        # The newest promotion or demotion line is the Log's proof of who approved, and the newest seal line the record of
        # when a 0.7.0 approval was converted: trimming never drops either.
        old = lesson.sections["Log"].split("\n")
        places = (  # their places in the old Log: lost lines go back in the order they had
            next((n for n in range(len(old) - 1, -1, -1) if rx.match(old[n])), None)
            for rx in (_STATE_LINE, _SEAL_LINE)
        )
        pinned = sorted({n for n in places if n is not None})
        _append(lesson, "Log", f"- {stamp} {text}", MAX_LOG_LINES)
        kept = lesson.sections["Log"].split("\n")
        lost = [old[i] for i in pinned if old[i] not in kept]
        if lost:
            lesson.sections["Log"] = "\n".join(lost) + "\n" + lesson.sections["Log"]

    # ---- capture ---------------------------------------------------------------------------------------------------
    def capture(
        self,
        title: str,
        *,
        symptom: str,
        failed_approach: str,
        procedure: str,
        applies: str,
        does_not_apply: str = "",
        evidence: Iterable[str] = (),
        kind: str = "procedure",
        triggers: dict[str, Any] | None = None,
        now: Any,
        supersedes: Iterable[str] = (),
    ) -> CaptureResult:
        """Record a lesson as a candidate, or patch the project lesson that already says nearly the same.

        Similar means: non-empty triggers that are the same as, or a subset of, the lesson's (after earlier patches may
        have widened it), or titles whose words overlap by 0.6 or more. Only a candidate or approved project lesson of
        the same kind is patched (a verification lesson can never be folded into a procedure lesson that needs no
        owner). A patch appends what is new, widens the triggers, adds a Log line and bumps `updated`. An approved lesson
        stays approved only when the patch adds nothing but evidence: any other new text or a wider trigger sends it back
        to candidate, and earlier trials stop counting.
        """
        stamp = _stamp(now)
        name = _one_line(title, MAX_TITLE, "title", required=True)
        if kind not in KINDS:
            raise EngError(
                f"unknown kind {kind!r}", code="bad-kind", hint=f"one of {', '.join(KINDS)}"
            )
        fields = {
            "Symptom": _block(symptom, MAX_FIELD, "symptom", required=True),
            "Failed approach": _block(failed_approach, MAX_FIELD, "failed approach"),
            "Procedure": _block(procedure, MAX_FIELD, "procedure", required=True),
            "Applies": _block(applies, MAX_FIELD, "applies"),
            "Does not apply": _block(does_not_apply, MAX_FIELD, "does not apply"),
        }
        refs = _refs(evidence)
        trig = normalize_triggers(triggers, strict=True)
        replaces = [_check_id(s) for s in supersedes]
        for old in replaces:
            self.get(old)  # a lesson cannot supersede one that does not exist
        form = choose_form(kind)
        if form == "lesson" and owner_needs(kind, fields["Procedure"]):
            form = "skill-proposal"  # a repeatable procedure that asks for authority goes to its owner as a proposal

        items = _trigger_items(trig)
        words = _content(name)
        ranked: list[tuple[float, bool, Lesson]] = []
        for other in self._visible():
            sim = _jaccard(words, _content(other.title))
            # A subset counts, not only equality: an earlier patch may have widened the lesson, and the same knowledge
            # captured again with the original (now narrower) triggers is still that lesson.
            same = bool(items) and items <= _trigger_items(other.triggers)
            if sim >= TITLE_SIMILARITY or same:
                ranked.append((sim, same, other))
        ranked.sort(key=lambda r: (-r[0], not r[1], r[2].id))
        target = next(
            (
                lesson
                for _, _, lesson in ranked
                if lesson.where == "project"
                and lesson.kind == kind
                and lesson.status in ("candidate", "approved")
            ),
            None,
        )
        similar = [lesson.id for _, _, lesson in ranked]
        if target is not None:
            similar.remove(target.id)
            similar.insert(0, target.id)
            self._patch(target, fields, refs, trig, stamp)
            return CaptureResult(target, "patched", similar, form)

        lesson = Lesson(
            id=self._new_id(name),
            title=name,
            status="candidate",
            scope="project",
            client=self.client,
            kind=kind,
            triggers=trig,
            created=stamp,
            updated=stamp,
            supersedes=replaces,
            sections={**{n: "" for n in SECTIONS}, **fields},
            where="project",
        )
        lesson.sections["Evidence"] = _bullets(refs)
        self._log(lesson, stamp, f"captured as a {kind} lesson")
        for _ in range(5):
            lesson.path = self.lessons_dir / f"{lesson.id}.md"
            self._check_target(lesson.path)
            try:
                _write_bytes(lesson.path, render_lesson(lesson), exclusive=True)
                return CaptureResult(lesson, "created", similar, form)
            except (
                FileExistsError
            ):  # another clone or process took the id between the check and the write
                lesson.id = self._new_id(name)
        raise EngError(f"could not find a free id for {name!r}", code="id-exhausted")

    def _patch(
        self,
        lesson: Lesson,
        fields: dict[str, str],
        refs: list[str],
        trig: dict[str, list[str]],
        stamp: str,
    ) -> None:
        added: list[str] = []
        for name, text in fields.items():
            current = lesson.sections[name]
            if text and _norm(text) not in _norm(current):
                merged = f"{current}\n\n{text}" if current else text
                if len(merged) > MAX_SECTION:
                    raise EngError(
                        f"{name} would grow past {MAX_SECTION} characters",
                        code="too-long",
                        hint="merge the lesson by hand, or archive it and capture a fresh one",
                    )
                lesson.sections[name] = merged
                added.append(name.lower())
        widened = False
        for key in ("paths", "keywords"):
            for item in trig[key]:
                if item.casefold() not in {x.casefold() for x in lesson.triggers[key]}:
                    lesson.triggers[key].append(item)
                    widened = True
        if widened:
            added.append("triggers")
        known = {r.casefold() for r in lesson.evidence}
        fresh = [r for r in refs if r.casefold() not in known]
        if fresh:
            lesson.sections["Evidence"] = _bullets([*lesson.evidence, *fresh][-MAX_REFS * 3 :])
            added.append("evidence")
        lesson.updated = stamp
        self._log(
            lesson, stamp, f"patched: {', '.join(added) if added else 'seen again, nothing new'}"
        )
        if added and added != ["evidence"]:
            _append(
                lesson,
                "Trials",
                f"- {stamp} reset: the lesson changed after its trials",
                MAX_LIST_LINES,
            )
            if lesson.status == "approved":
                lesson.status, lesson.promotion = "candidate", demotion_record(lesson, stamp)
                self._log(
                    lesson,
                    stamp,
                    "back to candidate: its content changed after approval, so it needs review again",
                )
        self._save(lesson)

    # ---- trials and promotion --------------------------------------------------------------------------------------
    def record_trial(self, id: str, case: str, passed: bool, note: str, now: Any) -> Lesson:
        """Record a trial. second-task passed: it helped on a different task. counterexample passed: it stayed inactive
        where it must. A failed trial on an approved lesson sends it back to candidate (it no longer meets its own gate)."""
        stamp = _stamp(now)
        if case not in TRIAL_CASES:
            raise EngError(
                f"unknown trial case {case!r}",
                code="bad-case",
                hint=f"one of {', '.join(TRIAL_CASES)}",
            )
        if not isinstance(passed, bool):
            raise EngError("passed must be True or False", code="bad-field")
        text = _one_line(note, MAX_NOTE, "note")
        lesson = self._own(id, states=("candidate", "approved"))
        verdict = "passed" if passed else "failed"
        _append(
            lesson,
            "Trials",
            f"- {stamp} {case} {verdict}" + (f": {text}" if text else ""),
            MAX_LIST_LINES,
        )
        lesson.updated = stamp
        if not passed and lesson.status == "approved":
            lesson.status, lesson.promotion = (
                "candidate",
                demotion_record(lesson, stamp),
            )  # a demoted lesson keeps no record to flip back on, only the fact that it was demoted
            self._log(lesson, stamp, f"back to candidate: a {case} trial failed")
        self._save(lesson)
        return lesson

    @staticmethod
    def _gate(lesson: Lesson) -> str:
        """Why the trials do not yet allow promotion, or "" when they do.

        Counted: trials after the last reset. Needed: a passed second-task trial and a passed counterexample trial that both
        come after the last failed trial (a failure after a pass says the pass no longer describes the lesson).
        """
        events = lesson._events()
        start = max((i for i, e in enumerate(events) if e is None), default=-1) + 1
        window = events[start:]
        last_fail = max(
            (i for i, e in enumerate(window) if e is not None and not e.passed), default=-1
        )
        passed = {
            e.case for i, e in enumerate(window) if e is not None and e.passed and i > last_fail
        }
        missing = [c for c in TRIAL_CASES if c not in passed]
        if not missing:
            return ""
        if last_fail >= 0:
            failed = window[last_fail]
            assert failed is not None
            return f"a {failed.case} trial failed and has not been followed by a passing {' and '.join(missing)} trial"
        return "needs " + " and ".join(f"a passed {c} trial" for c in missing)

    def promote(self, id: str, *, approver: str, now: Any) -> PromotionResult:
        """Approve a candidate (needs both trials, no failure after them, and a named person who is not Claude).

        An approved lesson is retrievable guidance, whatever its kind. When it is of kind `verification`, or its Procedure
        asks for something only an independent owner may grant (a recipe or verification-policy change, a tool permission,
        a hook, a shared-skill edit), it is approved as guidance only and `proposals/<id>.md` is written for that owner:
        `authority` is "guidance-only" and `proposals` names the file. Nothing here edits what the owner owns.
        """
        who = _person(approver, "approver", "self-approval")
        stamp = _stamp(now)
        lesson = self._own(id, states=("candidate", "approved"))
        if lesson.status == "approved":
            if lesson.legacy:
                return PromotionResult(
                    True,
                    f"already {LEGACY}: `claude-hr-ctl eng lesson curate --seal-legacy {lesson.id}` seals it",
                )
            return PromotionResult(True, "already approved")
        blocked = self._gate(lesson)
        if blocked:
            return PromotionResult(False, blocked)
        needs = owner_needs(lesson.kind, lesson.procedure)
        proposals: list[str] = []
        if needs:
            # Written before the approval: a proposal that cannot be written (somebody else's file is in the way)
            # refuses the whole promotion and leaves the lesson as it was.
            proposals.append(self._write_owner_proposal(lesson, needs, who, stamp))
        lesson.status = "approved"
        lesson.updated = stamp
        lesson.unsealed, lesson.legacy = "", False
        lesson.promotion = promotion_record(lesson, who, stamp)
        owners = ", ".join(sorted({category for category, _, _ in needs}))
        self._log(
            lesson,
            stamp,
            f"promoted by {who} (trials passed: {', '.join(lesson.promotion['trials'])})"
            + (
                f" as guidance only; proposal written for the independent owner ({owners})"
                if needs
                else ""
            ),
        )
        self._save(lesson)
        reason = f"approved by {who}"
        if needs:
            reason += (
                f" as guidance only: it asks for what only an independent owner may grant ({owners}); "
                f"proposal written to {proposals[0]}"
            )
        if not (lesson.triggers["paths"] or lesson.triggers["keywords"]):
            # approved but never retrievable is a quiet failure: say so while the person who promoted it is looking
            reason += "; it has no triggers, so no search will return it"
        return PromotionResult(True, reason, proposals, GUIDANCE_ONLY if needs else "")

    def _write_owner_proposal(
        self, lesson: Lesson, needs: list[tuple[str, str, str]], who: str, stamp: str
    ) -> str:
        path = self.lessons_dir / "proposals" / f"{lesson.id}.md"
        self._check_target(path)
        text = _owner_proposal(lesson, needs, who, stamp)
        if path.exists():
            try:
                first = path.read_text(encoding="utf-8").split("\n", 1)[0]
            except (OSError, UnicodeDecodeError):
                first = ""
            if first != _GENERATED:
                raise EngError(
                    f"{path.name} exists and was not written by this tool",
                    code="exists",
                    hint="nothing was overwritten; move it away or ask its owner",
                )
        _write_bytes(path, text, exclusive=False)
        return _rel(path, self.project_dir)

    def reject(self, id: str, reason: str, now: Any) -> Lesson:
        """The owner declined, or the lesson turned out wrong: it stays in place, status rejected, never retrieved."""
        stamp = _stamp(now)
        text = _one_line(reason, MAX_NOTE, "reason", required=True)
        lesson = self._own(id, states=("candidate", "approved"))
        lesson.status, lesson.promotion = "rejected", demotion_record(lesson, stamp)
        lesson.updated = stamp
        self._log(lesson, stamp, f"rejected: {text}")
        self._save(lesson)
        return lesson

    # ---- retrieval -------------------------------------------------------------------------------------------------
    def _norm_path(self, value: Any) -> str:
        path = str(value).replace("\\", "/").strip()
        if path.casefold().startswith(self._prefix):
            path = path[len(self._prefix) :]
        while path.startswith("./"):
            path = path[2:]
        return re.sub(r"/{2,}", "/", path).lstrip("/")

    def search(
        self,
        *,
        changed_paths: Iterable[str] = (),
        text: str = "",
        limit: int = 3,
        max_chars: int = 1500,
    ) -> list[Match]:
        """Approved lessons that fire on these paths or words, best first. Hook-safe: never raises.

        Candidates, archived and rejected lessons are never returned. Nothing matches by default: a lesson fires only on
        a path glob or a keyword it names, so an unrelated edit returns []. The rendered texts together never exceed
        `max_chars` and the list never exceeds `limit`. Deterministic: no clock, no randomness, no model, no network.
        """
        try:
            return self._search(changed_paths, text, limit, max_chars)
        except Exception:
            return []

    def _search(
        self, changed_paths: Iterable[str], text: str, limit: int, max_chars: int
    ) -> list[Match]:
        limit = max(0, min(int(limit), 20))
        max_chars = max(0, min(int(max_chars), 20000))
        if not limit or not max_chars:
            return []
        if isinstance(changed_paths, str):
            changed_paths = [changed_paths]  # one path is not a list of one-character paths
        paths = [p for p in (self._norm_path(p) for p in list(changed_paths or ())[:500]) if p]
        words = [_stem(w) for w in _words(text or "")[:4000]]
        haystack = f" {' '.join(words)} " if words else ""
        if not paths and not words:
            return []
        lessons = [le for le in self._visible(include_archived=False) if le.status == "approved"]
        replaced = {old for le in lessons for old in le.supersedes}
        ranked: list[tuple[tuple[float, int, int, str], Lesson, str]] = []
        for lesson in lessons:
            if lesson.id in replaced:
                continue
            path_hits: list[tuple[str, str]] = []
            for glob in lesson.triggers["paths"]:
                hit = next((p for p in paths if _path_matches(glob, p)), None)
                if hit is not None:
                    path_hits.append((glob, hit))
            word_hits = [
                kw
                for kw in lesson.triggers["keywords"]
                if haystack and f" {' '.join(_stem(w) for w in kw.split())} " in haystack
            ]
            if not path_hits and not word_hits:
                continue
            why = "; ".join(
                part
                for part in (
                    "paths " + ", ".join(f"{g} ({p})" for g, p in path_hits[:3])
                    if path_hits
                    else "",
                    "keywords " + ", ".join(word_hits[:3]) if word_hits else "",
                )
                if part
            )
            score = 10.0 * len(path_hits) + 3.0 * len(word_hits)
            ranked.append(
                ((-score, SCOPES.index(lesson.scope), -lesson.helped, lesson.id), lesson, why)
            )
        ranked.sort(key=lambda r: r[0])
        out: list[Match] = []
        used = 0
        chosen: list[
            tuple[tuple[float, int, int, str], Lesson, str, list[tuple[str, str, str]], str]
        ] = []
        for key, lesson, why in ranked[:limit]:
            needs = owner_needs(lesson.kind, lesson.procedure)
            proposal = ""
            if needs and lesson.where == "project":
                path = self.lessons_dir / "proposals" / f"{lesson.id}.md"
                if path.is_file() and not path.is_symlink():
                    proposal = _rel(path, self.project_dir)
            chosen.append((key, lesson, why, needs, proposal))
        # Everything fits at full size, or each lesson gets an equal share of the room, so that one long lesson cannot
        # push the others out of a bounded context.
        budget = _BLOCK_MAX
        blocks = [_render_block(le, why, nd, pr, budget) for _, le, why, nd, pr in chosen]
        if sum(len(b) for b in blocks) + 2 * (len(blocks) - 1) > max_chars and blocks:
            budget = max(
                _MIN_BLOCK, min(_BLOCK_MAX, (max_chars - 2 * (len(blocks) - 1)) // len(blocks))
            )
            blocks = [_render_block(le, why, nd, pr, budget) for _, le, why, nd, pr in chosen]
        for (key, lesson, why, needs, proposal), block in zip(chosen, blocks, strict=True):
            sep = 2 if out else 0
            room = max_chars - used - sep
            if len(block) > room:
                if room < (_MIN_BLOCK if out else 1):
                    break
                block = block[: room - 1] + "…" if room > 1 else block[:room]
            out.append(Match(lesson, -key[0], why, block, GUIDANCE_ONLY if needs else "", proposal))
            used += sep + len(block)
        return out

    # ---- use, correction and retirement ----------------------------------------------------------------------------
    def record_use(self, id: str, work_id: str, outcome: str, note: str, now: Any) -> Lesson:
        """Record that an approved lesson was used on a work item, and whether it helped.

        `harmful` is a signal for a person to `revert` or `archive`; it changes nothing by itself. A use of a lesson in
        the shared store records the outcome only: the work id and the note belong to one project and must not be written
        into a file every client reads.
        """
        stamp = _stamp(now)
        if outcome not in USE_OUTCOMES:
            raise EngError(
                f"unknown outcome {outcome!r}",
                code="bad-outcome",
                hint=f"one of {', '.join(USE_OUTCOMES)}",
            )
        work = str(work_id or "").strip()
        if work and not WORK_ID.match(work):
            raise EngError(f"not a work id: {short(work, 40)!r}", code="bad-field")
        text = _one_line(note, MAX_NOTE, "note")
        lesson = self.get(id)
        if lesson.status != "approved":
            raise EngError(
                f"lesson {lesson.id} is {lesson.status}; only an approved lesson is used",
                code="bad-status",
            )
        lesson.uses += 1
        lesson.helped += 1 if outcome == "helped" else 0
        lesson.updated = stamp
        if lesson.where == "shared":
            self._log(lesson, stamp, f"used: {outcome}")
        else:
            self._log(
                lesson, stamp, f"used on {work or '-'}: {outcome}" + (f" - {text}" if text else "")
            )
        self._save(lesson)
        return lesson

    def correct(self, id: str, note: str, now: Any) -> Lesson:
        """Record that the lesson was wrong or incomplete. It does not change the Procedure: a person edits that, and the
        change goes back through trials. The latest correction is shown with the lesson wherever it is retrieved."""
        stamp = _stamp(now)
        text = _one_line(note, MAX_NOTE, "correction", required=True)
        # Only this project's own lessons: a note written into a client or shared lesson would be shown as "Corrected:"
        # to every project that retrieves it (another client's text, and a way to inject instructions into them).
        lesson = self._own(id, states=("candidate", "approved"))
        _append(lesson, "Corrections", f"- {stamp} {text}", MAX_LIST_LINES)
        lesson.updated = stamp
        self._save(lesson)
        return lesson

    def _user_level_text(self, lesson: Lesson, text: str, authorized_by: str) -> str:
        """What archive/restore may write into a lesson outside this project: a named person is required, and a lesson
        in the shared store (read by every client) gets no free text from one project, only who authorized it."""
        if lesson.where == "project":
            return text
        who = _person(authorized_by, "authorized_by", "unauthorized")
        if lesson.where == "shared":
            return f"authorized by {who}"
        return f"{text} (authorized by {who})" if text else f"authorized by {who}"

    def archive(self, id: str, reason: str, now: Any, *, authorized_by: str = "") -> Lesson:
        """Retire a lesson reversibly: status archived, moved to `archive/`, nothing deleted. `restore` undoes it exactly.

        A lesson in the client or shared store needs a named person in `authorized_by`; in the shared store the reason
        is not written (every client reads that file), only who authorized it."""
        stamp = _stamp(now)
        text = _one_line(reason, MAX_NOTE, "reason", required=True)
        lesson = self.get(id)
        if lesson.status == "archived":
            raise EngError(f"lesson {lesson.id} is already archived", code="bad-status")
        text = self._user_level_text(lesson, text, authorized_by)
        line = f"- {stamp} archived: {text}"
        lesson.archived = {
            "at": stamp,
            "from": lesson.status,
            "log": line,
            "reason": text,
            "updated": lesson.updated,
        }
        lesson.status = "archived"
        lesson.updated = stamp
        _append(
            lesson, "Log", line, 10**6
        )  # never trims: restore() must find the Log exactly as it was
        assert lesson.path is not None
        self._relocate(lesson, lesson.path.parent / "archive" / lesson.path.name)
        return lesson

    def restore(self, id: str, now: Any, *, authorized_by: str = "") -> Lesson:
        """Undo `archive`: the file returns to where it was with the status, `updated` and Log it had before, byte for byte.

        A lesson in the client or shared store needs a named person in `authorized_by`, as for `archive`."""
        stamp = _stamp(now)
        lesson_id = _check_id(id)
        lesson = self._find(
            lesson_id, archived=True
        )  # not get(): a live file of the same name must not hide it
        if lesson is None or lesson.path is None:
            self.get(lesson_id)  # no such lesson at all: not-found
            raise EngError(f"lesson {lesson_id} is not archived", code="bad-status")
        self._user_level_text(lesson, "", authorized_by)
        info = lesson.archived or {}
        if info:
            before = info.get("from")
            lesson.status = (
                before if before in ("candidate", "approved", "rejected") else "candidate"
            )
            if isinstance(info.get("updated"), str):
                lesson.updated = info["updated"]
            line = info.get("log")
            lines = lesson.sections["Log"].split("\n")
            if isinstance(line, str) and line in lines:
                lines.reverse()
                lines.remove(line)  # the last such line: the one archive() appended
                lines.reverse()
                lesson.sections["Log"] = "\n".join(lines).strip("\n")
        else:  # moved there by hand: nothing to undo, and nothing says it was ever reviewed
            lesson.status, lesson.promotion = "candidate", None
            lesson.updated = stamp
            self._log(lesson, stamp, "restored from archive/ as a candidate")
        lesson.archived = None
        self._relocate(lesson, lesson.path.parent.parent / lesson.path.name)
        return lesson

    def revert(self, id: str, now: Any, *, reason: str = "") -> Lesson:
        """Demote an approved lesson that did not work to candidate. Its trials stop counting: it must pass them again."""
        stamp = _stamp(now)
        text = _one_line(reason, MAX_NOTE, "reason")
        lesson = self._own(id, states=("approved",))
        lesson.status, lesson.promotion = "candidate", demotion_record(lesson, stamp)
        lesson.updated = stamp
        _append(lesson, "Trials", f"- {stamp} reset: reverted", MAX_LIST_LINES)
        self._log(lesson, stamp, "reverted to candidate" + (f": {text}" if text else ""))
        self._save(lesson)
        return lesson

    def share(self, id: str, *, to: str, authorized_by: str, now: Any) -> Lesson:
        """Copy an approved project lesson into the user-level store for the client or for everyone.

        Refuses without a named human in `authorized_by`, refuses to overwrite, and leaves the original a project lesson.
        The copy is the whole lesson: read its Evidence and Log before authorizing a share to `shared`, which every client
        can read. A copy for `shared` starts without the project's trials, corrections and Log and without a client name.
        """
        stamp = _stamp(now)
        if to not in ("client", "shared"):
            raise EngError(f"cannot share to {to!r}", code="bad-scope", hint="client or shared")
        who = _person(authorized_by, "authorized_by", "unauthorized")
        lesson = self._own(id, states=("approved",))
        dest_root = self.client_dir if to == "client" else self.shared_dir
        if dest_root is None:
            raise EngError(
                "there is no user-level store for this" + (" client" if to == "client" else ""),
                code="no-user-store",
                hint="pass user_dir, and a client name for client scope",
            )
        copy = parse_lesson(render_lesson(lesson))  # a deep copy through the format itself
        copy.scope, copy.where = to, to
        copy.client = self.client if to == "client" else ""
        copy.uses = copy.helped = 0
        copy.supersedes = []
        copy.updated = stamp
        if to == "shared":
            copy.sections["Trials"] = copy.sections["Corrections"] = copy.sections["Log"] = ""
        self._log(copy, stamp, f"shared ({to}) authorized by {who}")
        copy.promotion = promotion_record(
            lesson, who, stamp
        )  # the copy is approved by the person who shared it
        for folder in (dest_root, dest_root / "archive"):
            if (folder / f"{lesson.id}.md").exists():
                raise EngError(
                    f"{lesson.id} already exists in the {to} store",
                    code="exists",
                    hint="nothing was overwritten",
                )
        copy.path = dest_root / f"{lesson.id}.md"
        self._check_target(copy.path)
        rendered = render_lesson(copy)
        # The repository file may have been edited by hand and never scanned: scan what leaves the repository.
        _refuse_secret(rendered, f"lesson {lesson.id}")
        try:
            _write_bytes(copy.path, rendered, exclusive=True)
        except FileExistsError:
            raise EngError(f"{lesson.id} already exists in the {to} store", code="exists") from None
        lesson.updated = stamp
        self._log(lesson, stamp, f"shared to {to}, authorized by {who}")
        self._save(lesson)
        return copy

    # ---- curation --------------------------------------------------------------------------------------------------
    def curate(self, *, now: Any = None) -> list[Finding]:
        """Flag, for a person to act on: duplicates (similar titles or the same triggers), contradictions (overlapping
        triggers with opposite directives: use and avoid, do and do not), approved lessons unused for 90 days, and
        approvals that are not backed by their own promotion record (UNPROMOTED) or were edited after it (CHANGED).
        A lesson promoted by 0.7.0 (a Log line, no record) is listed as LEGACY until `seal_legacy` gives it its record.
        Writes nothing. `now` defaults to the clock."""
        when = _to_datetime(now) if now is not None else datetime.now(UTC)
        live = [
            le
            for le in self._visible(include_archived=False)
            if le.status in ("candidate", "approved")
        ]
        titles = {le.id: _content(le.title) for le in live}
        items = {le.id: _trigger_items(le.triggers) for le in live}
        directives = {le.id: _directives(le.procedure) for le in live}
        findings: list[Finding] = []
        for i, a in enumerate(live):
            for b in live[i + 1 :]:
                if a.id in b.supersedes or b.id in a.supersedes:
                    continue  # already handled: one says it replaces the other
                sim = _jaccard(titles[a.id], titles[b.id])
                if sim >= TITLE_SIMILARITY or (items[a.id] and items[a.id] == items[b.id]):
                    why = (
                        f"titles share {sim:.0%} of their words"
                        if sim >= TITLE_SIMILARITY
                        else "the same triggers"
                    )
                    findings.append(
                        Finding("duplicate", [a.id, b.id], f"{why}: merge them or archive one")
                    )
                if not items[a.id] & items[b.id]:
                    continue
                opposite = sorted(
                    subject
                    for polarity, subject in directives[a.id]
                    if ("neg" if polarity == "pos" else "pos", subject) in directives[b.id]
                )
                if opposite:
                    detail = f"they fire on the same edits and give opposite directives about {', '.join(opposite)}"
                    findings.append(Finding("contradiction", [a.id, b.id], detail))
        for lesson in live:
            last = _last_activity(lesson) if lesson.status == "approved" else None
            if last is not None and (when - last).days >= STALE_DAYS:
                detail = (
                    f"approved, but unused for {(when - last).days} days (last {last:%Y-%m-%d})"
                )
                findings.append(Finding("stale", [lesson.id], detail))
        for lesson in live:
            if lesson.legacy:
                found = _log_promoter(lesson)
                who = f" (its Log names {found[0]})" if found else ""
                kind = (
                    LEGACY
                    if lesson.where == "project"
                    else LEGACY.replace(",", f" ({lesson.where} store),", 1)
                )
                detail = (
                    f"{kind}{who}: it is still retrieved, but nothing but its Log line proves a person approved it; "
                    "review it, then `claude-hr-ctl eng lesson curate --seal-legacy` (a person's act)"
                )
                findings.append(Finding(LEGACY, [lesson.id], detail))
            elif lesson.unsealed:
                fix = (
                    f"it is read as a candidate: review it, record both trials if they changed, then "
                    f"`claude-hr-ctl eng lesson promote {lesson.id} --approver NAME`"
                )
                if lesson.where != "project":  # `promote` refuses a user-level lesson (see _own)
                    fix = (
                        f"it is read as a candidate and lives in the {lesson.where} store, where `promote` refuses: "
                        f"delete {lesson.path} by hand (archiving does not help, `share` refuses while an archived "
                        f"copy exists), then in the project that owns it run "
                        f"`claude-hr-ctl eng lesson share {lesson.id} --to {lesson.where} --authorized-by NAME`"
                    )
                if lesson.unsealed == UNPROMOTED:
                    what = (
                        "its file says approved but carries no promotion record"
                        if lesson.promotion is None
                        else "its file says approved, but its promotion record does not hold"
                    )
                    if (
                        lesson.promotion is None
                        and not _log_promoter(lesson)
                        and lesson.where == "project"
                    ):
                        what += (
                            " and its Log has no 0.7.0 'promoted by' line (approved but unprovable: a lesson promoted "
                            "under 0.7.0 whose Log line was trimmed away looks the same, and promoting it again "
                            "is enough, its trials are kept)"
                        )
                else:
                    what = "its text was edited after it was promoted"
                findings.append(Finding(lesson.unsealed, [lesson.id], f"{what}; {fix}"))
        order = {kind: n for n, kind in enumerate(FINDING_KINDS)}
        findings.sort(key=lambda f: (order[f.kind], f.ids))
        return findings

    def seal_legacy(self, ids: Iterable[str] = (), *, now: Any = None) -> list[tuple[str, str]]:
        """Give the lessons approved under 0.7.0 their promotion record, written from the Log line (who and when) and
        sealing the content as it reads now. All of them, or only `ids`. Returns (id, person the record names); a named id
        that is not such a lesson refuses the whole call before anything is written. The caller shows who was named:
        this is a person's decision, not housekeeping."""
        when = _to_datetime(now) if now is not None else datetime.now(UTC)
        legacy = [
            le
            for le in self._visible(include_archived=False)
            if le.status == "approved" and le.legacy and le.path is not None
        ]
        wanted = list(dict.fromkeys(ids))
        missing = [i for i in wanted if i not in {le.id for le in legacy}]
        if missing:
            raise EngError(
                f"not approved under 0.7.0 and unsealed: {', '.join(missing)}",
                code="bad-status",
                hint="`claude-hr-ctl eng lesson curate` lists the ones that are",
            )
        sealed: list[tuple[str, str]] = []
        for lesson in legacy:
            if wanted and lesson.id not in wanted:
                continue
            found = _log_promoter(lesson)
            if found is None:
                continue
            lesson.promotion = promotion_record(lesson, found[0], found[1])
            lesson.legacy = False
            self._log(
                lesson,
                _stamp(when),
                f"sealed from the promotion by {found[0]} logged on {found[1]}",
            )
            self._save(lesson)
            sealed.append((lesson.id, found[0]))
        return sealed

    # ---- specialists -----------------------------------------------------------------------------------------------
    def save_specialist(self, draft: SpecialistDraft, *, now: Any) -> str:
        """Write the draft agent definition to `<lessons>/specialists/<name>.md`: a folder no agent loads. Never over an
        existing file. Placing it under an agents folder is a person's act after `qualify_specialist` says yes."""
        stamp = _stamp(now)
        _validate_specialist(draft)
        path = self.lessons_dir / "specialists" / f"{draft.name}.md"
        self._check_target(path)
        text = (
            f"<!-- draft {stamp}: not active. Not qualified until qualify_specialist() says so. -->\n"
            + render_agent_md(draft)
        )
        try:
            _write_bytes(path, text, exclusive=True)
        except FileExistsError:
            raise EngError(
                f"specialists/{path.name} already exists",
                code="exists",
                hint="nothing was overwritten",
            ) from None
        return _rel(path, self.project_dir)

    # A saved draft is qualified when `specialists/<name>.qualification.json` says pass for the digest of the draft as it
    # is now; activation copies exactly those bytes. The record is self-reported by whoever ran `qualify`: what it adds is
    # that the draft cannot change between the qualification and the placement, and that a failed or missing one blocks.
    def _draft_file(self, name: str) -> tuple[Path, str]:
        slug = str(name or "").strip()
        if not _SPECIALIST_NAME.match(slug) or len(slug) > 40:
            raise EngError(f"not a usable agent name: {short(slug, 40)!r}", code="bad-specialist")
        path = self.lessons_dir / "specialists" / f"{slug}.md"
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_FILE:
            raise EngError(
                f"no saved draft {slug}",
                code="not-found",
                hint="save it first: `eng lesson specialist draft ... --save`",
            )
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise EngError(f"cannot read {path.name}: {exc}", code="io") from None
        first, _, rest = text.partition("\n")
        return path, rest if first.startswith("<!-- draft ") else text

    @staticmethod
    def _record_path(draft_path: Path) -> Path:
        return draft_path.with_name(f"{draft_path.stem}.qualification.json")

    def _qualification(self, draft_path: Path) -> dict[str, Any] | None:
        path = self._record_path(draft_path)
        try:
            if path.is_symlink() or path.stat().st_size > 16384:
                return None
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def record_qualification(
        self,
        draft: SpecialistDraft,
        *,
        separate_case: str,
        counter_case: str,
        separate_passed: bool,
        counter_passed: bool,
        by: str,
        now: Any,
    ) -> dict[str, Any]:
        """Store the qualification of the saved draft: the separate case and the counterexample as the person describes
        them, the result (pass only when both passed), who, when and the digest of the draft. A fail is stored too."""
        stamp = _stamp(now)
        passed = qualify_specialist(
            draft, separate_case_passed=separate_passed, counter_case_passed=counter_passed
        )
        who = _person(by, "qualified_by", "unauthorized")
        record = {
            "name": draft.name,
            "case": _one_line(separate_case, MAX_NOTE, "separate case", required=True),
            "counterexample": _one_line(counter_case, MAX_NOTE, "counterexample", required=True),
            "separate_passed": separate_passed,
            "counter_passed": counter_passed,
            "result": "pass" if passed else "fail",
            "by": who,
            "at": stamp,
        }
        path, body = self._draft_file(draft.name)
        if body != render_agent_md(draft):
            raise EngError(
                f"the saved draft {draft.name} is not the draft being qualified",
                code="draft-changed",
                hint="qualify the draft as saved, or save the new one under another name",
            )
        record["digest"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
        target = self._record_path(path)
        self._check_target(target)
        before = self._qualification(path) or {}
        for key in (
            "activated",
            "activations",
        ):  # qualifying again never forgets where the agent was placed
            if key in before:
                record[key] = before[key]
        _write_bytes(
            target,
            json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            exclusive=False,
        )
        return record

    def specialists(self) -> list[dict[str, Any]]:
        """The saved drafts with their qualification state: not qualified, failed qualification, changed after
        qualification, qualified, or active (with where it was placed)."""
        folder = self.lessons_dir / "specialists"
        out: list[dict[str, Any]] = []
        try:
            names = sorted(
                p.stem
                for p in folder.iterdir()
                if p.suffix == ".md" and p.is_file() and not p.is_symlink()
            )
        except OSError:
            return out
        for name in names:
            row: dict[str, Any] = {
                "name": name,
                "state": "not qualified",
                "by": "",
                "at": "",
                "active": "",
            }
            try:
                path, body = self._draft_file(name)
            except EngError:
                continue
            rec = self._qualification(path)
            if rec:
                row["by"], row["at"] = str(rec.get("by", "")), str(rec.get("at", ""))
                if rec.get("result") != "pass":
                    row["state"] = "failed qualification"
                elif rec.get("digest") != hashlib.sha256(body.encode("utf-8")).hexdigest():
                    row["state"] = "changed after qualification"
                else:
                    row["state"] = "qualified"
                act = rec.get("activated")
                if isinstance(act, dict) and act.get("to"):
                    now_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                    row["active"] = str(act["to"])
                    if act.get("digest", now_digest) != now_digest:
                        # the placed agent is the text that was activated; this draft has moved on since
                        row["state"] = "active, draft changed since activation"
                    elif row["state"] == "qualified":
                        row["state"] = "active"
            out.append(row)
        return out

    def _agents_folder(self, agents_dir: Any) -> Path:
        raw = os.fspath(agents_dir)
        literal = Path(
            os.path.normpath(raw if os.path.isabs(raw) else os.path.join(self.project_dir, raw))
        )
        resolved = Path(os.path.realpath(literal))
        if (
            literal.name.casefold() != "agents"
            or os.path.normcase(str(resolved)) != os.path.normcase(str(literal))
            or not _within(literal, self.project_dir)
            or _within(literal, self.lessons_dir)
        ):
            raise EngError(
                f"{short(raw, 80)!r} is not an agents folder inside this project",
                code="unsafe-store",
                hint="name the project's own folder, such as .claude/agents (a link or a folder outside the project is refused)",
            )
        return literal

    def activate_specialist(
        self,
        name: str,
        *,
        agents_dir: Any,
        activated_by: str,
        now: Any,
        allow_tools: Iterable[str] = (),
        before_write: Any = None,
    ) -> str:
        """Copy a qualified, unchanged draft into the agents folder the caller names, as `<name>.md`.

        Refuses unless a passing qualification record exists whose digest matches the draft as it is now, a person
        (never Claude) is named, the WHOLE front matter is the four keys of `render_agent_md` (a forged draft cannot
        carry `hooks`, `permissionMode`, a second `tools` line or a second role line), the tools are still ones the role
        may have and are read-only (Read, Grep, Glob, LSP) unless `allow_tools` names the others (the record keeps what
        was allowed), and the folder is a real `agents` folder inside the project. `before_write(rel)` is called with
        the target just before anything is written: the CLI uses it to refuse a target git does not ignore in a privately
        enrolled clone (this module runs no subprocess). Never overwrites a file. Returns the project-relative path written.
        """
        stamp = _stamp(now)
        who = _person(activated_by, "activated_by", "unauthorized")
        path, body = self._draft_file(name)
        rec = self._qualification(path)
        if not rec or rec.get("result") != "pass":
            raise EngError(
                f"specialist {path.stem} has no passing qualification",
                code="not-qualified",
                hint="`eng lesson specialist qualify ... --by NAME --case-note T --counter-note T` with both cases passed",
            )
        if rec.get("digest") != hashlib.sha256(body.encode("utf-8")).hexdigest():
            raise EngError(
                f"specialist {path.stem} changed after it was qualified",
                code="draft-changed",
                hint="qualify it again as it is now",
            )
        fields, role = _parse_agent_md(body, path.stem)
        if fields["name"] != path.stem or fields["model"] not in MODEL_FAMILIES:
            raise EngError(
                f"the draft {path.stem} is not a valid agent definition", code="bad-specialist"
            )
        tools = _specialist_tools(
            fields["tools"].split(", "), role
        )  # not split on spaces: Bash(git status)
        allowed = {t.strip().casefold() for t in allow_tools if t.strip()}
        known = {t.casefold(): t for t in (*_READ_ONLY_TOOLS, *_WRITE_TOOLS)}
        if allowed - known.keys():
            raise EngError(
                f"--allow-tools names {', '.join(sorted(allowed - known.keys()))}, which is not a tool a specialist may be given",
                code="bad-specialist",
                hint=f"one of {', '.join(known.values())}",
            )
        beyond = sorted({t.partition("(")[0].strip() for t in tools} - set(_READ_ONLY_TOOLS))
        if [t for t in beyond if t.casefold() not in allowed]:
            raise EngError(
                f"specialist {path.stem} asks for {', '.join(beyond)}, which is more than read-only ({', '.join(_READ_ONLY_TOOLS)})",
                code="bad-specialist",
                hint=f"if a person means it to have them, pass --allow-tools {','.join(beyond)}; the record keeps the choice",
            )
        dest = self._agents_folder(agents_dir) / f"{path.stem}.md"
        if before_write is not None:
            before_write(
                _rel(dest, self.project_dir)
            )  # the caller's last word: it raises to refuse
        try:
            _write_bytes(dest, body, exclusive=True)
        except FileExistsError:
            raise EngError(
                f"{_rel(dest, self.project_dir)} already exists",
                code="exists",
                hint="nothing was overwritten",
            ) from None
        rel = _rel(dest, self.project_dir)
        entry = {
            "to": rel,
            "by": who,
            "at": stamp,
            "digest": rec["digest"],
            "allow_tools": [t for t in beyond if t.casefold() in allowed],
        }
        earlier = rec.get("activations")
        if not isinstance(
            earlier, list
        ):  # a record from before the list: its one entry is the first
            earlier = [rec["activated"]] if isinstance(rec.get("activated"), dict) else []
        rec["activations"] = [*earlier, entry][-20:]  # appended, never replaced
        rec["activated"] = entry
        _write_bytes(
            self._record_path(path),
            json.dumps(rec, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            exclusive=False,
        )
        return rel


_AGENT_KEYS = ("name", "description", "model", "tools")
_AGENT_LINE = re.compile(r"([^\s:][^:]*):(?: (.*))?\Z")
_ROLE_SENTENCE = re.compile(r"\s*You are the (.+?) specialist\.", re.I)


def _parse_agent_md(body: str, name: str) -> tuple[dict[str, str], str]:
    """The front matter fields and the role of an agent definition, or `bad-specialist` naming what is wrong. Strict on
    purpose: the file is copied byte for byte, so anything `render_agent_md` would not write is refused (another key, a
    key twice, in any case, a value over several lines, a missing or second role line, a role line that is not the first
    thing in the body)."""

    def refuse(why: str) -> EngError:
        return EngError(
            f"the draft {name} is not a valid agent definition: {why}",
            code="bad-specialist",
            hint=f"only {', '.join(_AGENT_KEYS)} are allowed, one line each; save the draft again with `specialist draft --save`",
        )

    lines = body.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise refuse("the front matter is not between two '---' lines at the top")
    end = lines.index("---", 1)
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        m = _AGENT_LINE.match(line)
        if not m:
            raise refuse(
                f"{short(line, 40)!r} is not a one-line 'key: value' (a value over several lines)"
            )
        key = m.group(1)
        if key.casefold() in {k.casefold() for k in fields}:
            raise refuse(f"the key {short(key, 40)!r} appears twice")
        if key not in _AGENT_KEYS:
            raise refuse(f"the key {short(key, 40)!r} is not allowed")
        fields[key] = m.group(2) or ""
    absent = [k for k in _AGENT_KEYS if k not in fields]
    if absent:
        raise refuse(f"the key {', '.join(absent)} is missing")
    rest = lines[end + 1 :]
    roles = [ln for ln in rest if _ROLE_SENTENCE.match(ln)]
    first = next((ln for ln in rest if ln.strip()), "")
    if len(roles) != 1 or not _ROLE_SENTENCE.match(first):
        raise refuse(
            "'You are the X specialist.' must be the first line of the body, and appear once"
        )
    role = _ROLE_SENTENCE.match(first)
    assert role is not None  # `first` is one of `roles`
    return fields, role.group(1)


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _append(lesson: Lesson, section: str, line: str, keep: int) -> None:
    """Add a line to a list section, dropping the oldest when the list outgrows `keep` (a file stays a few KB)."""
    lines = [ln for ln in lesson.sections[section].split("\n") if ln.strip()]
    lines.append(line)
    if len(lines) > keep:
        lines = lines[-keep:]
    lesson.sections[section] = "\n".join(lines)


def _refs(evidence: Iterable[str]) -> list[str]:
    refs: list[str] = []
    for item in [evidence] if isinstance(evidence, str) else evidence:
        ref = _one_line(item, MAX_REF, "evidence reference")
        if ref and ref.casefold() not in {r.casefold() for r in refs}:
            refs.append(ref)
    if len(refs) > MAX_REFS:
        raise EngError(f"more than {MAX_REFS} evidence references", code="too-long")
    return refs


def _last_activity(lesson: Lesson) -> datetime | None:
    """When the lesson was last used, or else approved or shared, or else last touched: what "unused" counts from."""
    stamps = []
    for line in lesson.sections["Log"].split("\n"):
        m = _LOG_TIME.match(line)
        if m:
            parsed = _parse_stamp(m.group(1))
            if parsed:
                stamps.append(parsed)
    if stamps:
        return max(stamps)
    return _parse_stamp(lesson.updated) or _parse_stamp(lesson.created)


def _render_block(
    lesson: Lesson,
    why: str,
    needs: Sequence[tuple[str, str, str]] = (),
    proposal: str = "",
    budget: int = _BLOCK_MAX,
) -> str:
    """One lesson as a few lines for a context, at most `budget` characters. Data: the caller says so; nothing in it is
    an instruction to follow blindly.

    A lesson that asks for what only an independent owner may grant says so right under its title, where a cut at the
    size limit cannot drop it: the reader may follow the advice but must not change a recipe, hook, permission or skill
    on the lesson's say-so. The Do line is what changes the action, so it gets what the other lines leave.
    """
    budget = max(40, min(budget, _BLOCK_MAX))
    tag = (
        ", guidance only" if needs else ""
    )  # in the first line: the last thing a cut at the size limit drops
    title = short(lesson.title, max(30, min(120, budget // 3)))
    head = [f"[lesson {lesson.id}{tag}] {title} ({lesson.scope}; {short(why, 100)})"]
    if needs:
        owners = ", ".join(sorted({category for category, _, _ in needs}))
        head.append(
            f"Guidance only: it grants no authority; its owner decides the change ({owners})"
            + (f", proposal {proposal}" if proposal else "")
        )
    side = max(40, min(240, (budget - len("\n".join(head))) // 5))
    lines = list(head)
    if lesson.applies:
        lines.append("When: " + short(lesson.applies, side))
    if lesson.does_not_apply:
        lines.append("Not when: " + short(lesson.does_not_apply, min(side, 160)))
    # The latest correction without its time stamp: in a context the stamp only costs characters.
    tail = (
        ["Corrected: " + short(lesson.corrections[-1].partition(" ")[2], min(side, 200))]
        if lesson.corrections
        else []
    )
    do_room = max(60, min(600, budget - len("\n".join([*lines, *tail])) - len("\nDo: ")))
    text = "\n".join([*lines, "Do: " + short(lesson.procedure, do_room), *tail])
    return text if len(text) <= budget else text[: budget - 1] + "…"


def render_matches(matches: Sequence[Match]) -> str:
    """The matches as one text; as long as the `max_chars` the search was given, or shorter."""
    return "\n\n".join(m.text for m in matches)


_GENERATED = "<!-- generated by claude-hr eng lesson promote; regenerated when the lesson is promoted again -->"


def _owner_proposal(lesson: Lesson, needs: list[tuple[str, str, str]], who: str, stamp: str) -> str:
    owners = "\n".join(f"- **{category}**: {owner}. Why: {why}." for category, owner, why in needs)
    trials = lesson.sections["Trials"] or "(none recorded)"
    refs = lesson.evidence
    return (
        f"{_GENERATED}\n"
        f"# Proposal for the independent owner: {lesson.title}\n\n"
        f"Lesson `{lesson.id}` ({lesson.kind}) passed its trials and {who} approved it on {stamp} as guidance only: it "
        f"is retrieved on matching changes, but what it asks for below is not a lesson's to grant. Nothing has been "
        f"changed in the recipe, the hooks, the permissions or any skill.\n\n"
        f"## Who decides\n\n{owners}\n\n"
        f"## What the lesson says\n\n### Symptom\n{_or_none(lesson.symptom)}\n\n"
        f"### Failed approach\n{_or_none(lesson.failed_approach)}\n\n"
        f"### Procedure\n{_or_none(lesson.procedure)}\n\n"
        f"### Applies\n{_or_none(lesson.applies)}\n\n### Does not apply\n{_or_none(lesson.does_not_apply)}\n\n"
        f"### Evidence\n{_bullets(refs) if refs else '(none recorded)'}\n\n"
        f"## Trials\n\n{trials}\n\n"
        f"## What the owner does\n\n"
        f"- Accept: make the change through its normal review (the recipe, the hook, the skill or the permission), then "
        f"archive the lesson with the reference of that change as the reason: the change itself now does the work.\n"
        f"- Decline: reject the lesson with the reason, so that it is no longer retrieved.\n"
        f"- Either way this file is the record; the lesson never grants or certifies the change itself.\n"
    )


# ---- specialists ----------------------------------------------------------------------------------------------------
_READ_ONLY_TOOLS = ("Read", "Grep", "Glob", "LSP")
_WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
_WRITER_ROLES = ("builder", "tester")
_SPECIALIST_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")


@dataclass(frozen=True)
class SpecialistDraft:
    """A proposed specialist agent. Validated, never active: it becomes an agent only when a person places it."""

    name: str
    trigger: str
    role: str
    model: str
    tools: tuple[str, ...]
    exclusions: str
    example: str
    test: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "trigger": self.trigger,
            "role": self.role,
            "model": self.model,
            "tools": list(self.tools),
            "exclusions": self.exclusions,
            "example": self.example,
            "test": self.test,
        }


def _specialist_tools(tools: Any, role: str) -> tuple[str, ...]:
    items = (
        [t for t in re.split(r"[,\s]+", tools) if t]
        if isinstance(tools, str)
        else [str(t).strip() for t in tools or ()]
    )
    if not items:
        raise EngError(
            "tools must not be empty",
            code="empty-field",
            hint="a read-only role needs at least Read",
        )
    writer = role.strip().casefold() in _WRITER_ROLES
    known = {t.casefold(): t for t in (*_READ_ONLY_TOOLS, *_WRITE_TOOLS)}
    out: list[str] = []
    for item in items:
        base, paren, rest = item.partition("(")
        canon = known.get(base.strip().casefold())
        if canon is None:
            raise EngError(
                f"tool {short(item, 40)!r} is not one a specialist may be given",
                code="bad-specialist",
                hint=f"read-only: {', '.join(_READ_ONLY_TOOLS)}; builder and tester may also use {', '.join(_WRITE_TOOLS)}",
            )
        if canon in _WRITE_TOOLS and not writer:
            raise EngError(
                f"tool {canon} is not read-only, and the role {short(role, 30)!r} is neither builder nor tester",
                code="bad-specialist",
                hint="a specialist is read-only unless it is a builder or a tester",
            )
        if paren and (canon != "Bash" or not rest.endswith(")") or "\n" in item):
            raise EngError(
                f"tool {short(item, 40)!r} has arguments it may not have", code="bad-specialist"
            )
        entry = canon + (paren + rest if paren else "")
        if entry not in out:
            out.append(entry)
    return tuple(out)


def _validate_specialist(draft: SpecialistDraft) -> None:
    # draft_specialist is the one constructor, but a frozen dataclass can still be built by hand: check what qualifies.
    clean = draft_specialist(
        draft.name,
        trigger=draft.trigger,
        role=draft.role,
        model=draft.model,
        tools=draft.tools,
        exclusions=draft.exclusions,
        example=draft.example,
        test=draft.test,
    )
    if clean != draft:
        raise EngError("the draft is not in its validated form", code="bad-specialist")


def draft_specialist(
    name: str,
    *,
    trigger: str,
    role: str,
    model: str,
    tools: Any,
    exclusions: str,
    example: str,
    test: str,
) -> SpecialistDraft:
    """Validate a proposed specialist: every field present, a known model family, read-only tools unless the role is
    named builder or tester. Writes nothing."""
    slug = str(name or "").strip()
    if not _SPECIALIST_NAME.match(slug) or len(slug) > 40:
        raise EngError(
            f"not a usable agent name: {short(slug, 40)!r}",
            code="bad-specialist",
            hint="lower-case words joined by hyphens, at most 40 characters",
        )
    family = str(model or "").strip().casefold()
    if family not in MODEL_FAMILIES:
        raise EngError(
            f"model {short(model, 30)!r} is not one of {', '.join(MODEL_FAMILIES)}",
            code="bad-specialist",
            hint="name a family; pinning a version is the project's model policy",
        )
    role_text = _one_line(role, 120, "role", required=True)
    return SpecialistDraft(
        name=slug,
        trigger=_one_line(trigger, 400, "trigger", required=True),
        role=role_text,
        model=family,
        tools=_specialist_tools(tools, role_text),
        exclusions=_block(exclusions, 1500, "exclusions", required=True),
        example=_block(example, 1500, "example", required=True),
        test=_block(test, 1500, "test", required=True),
    )


def render_agent_md(draft: SpecialistDraft) -> str:
    """The draft as an agent definition (name, description, model, tools). A string only: this module never writes
    into an agents folder."""
    description = short(f"{draft.trigger} Not for: {draft.exclusions}", 500)
    return (
        f"---\nname: {draft.name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n"
        f"model: {draft.model}\ntools: {', '.join(draft.tools)}\n---\n\n"
        f"You are the {draft.role} specialist. Take work that matches: {draft.trigger}\n\n"
        f"## Do not take\n{draft.exclusions}\n\n"
        f"## Example\n{draft.example}\n\n"
        f"## Passing result\n{draft.test}\n"
    )


def qualify_specialist(
    draft: SpecialistDraft, *, separate_case_passed: bool, counter_case_passed: bool
) -> bool:
    """A specialist qualifies only when it passed a case other than the one it was drafted from and stayed out of a
    counter case. Both are required; a draft that is not valid cannot qualify."""
    _validate_specialist(draft)
    for label, value in (
        ("separate_case_passed", separate_case_passed),
        ("counter_case_passed", counter_case_passed),
    ):
        if not isinstance(value, bool):
            raise EngError(f"{label} must be True or False", code="bad-field")
    return separate_case_passed and counter_case_passed


def milestone_flags(
    project_dir: str | os.PathLike[str],
    *,
    client: str,
    user_dir: str | os.PathLike[str] | None = None,
    lessons_dir: str | os.PathLike[str] = DEFAULT_LESSONS_DIR,
    now: Any = None,
) -> list[Finding]:
    """What to look at when a milestone is reached: duplicates, contradictions, stale lessons, and approvals that are
    unpromoted or changed after promotion. Writes nothing and never raises (any problem gives []); the caller prints."""
    try:
        store = LessonStore(project_dir, client=client, user_dir=user_dir, lessons_dir=lessons_dir)
        return store.curate(now=now)
    except Exception:
        return []


def find_lessons(
    project_dir: str | os.PathLike[str],
    *,
    client: str,
    user_dir: str | os.PathLike[str] | None = None,
    lessons_dir: str | os.PathLike[str] = DEFAULT_LESSONS_DIR,
    changed_paths: Iterable[str] = (),
    text: str = "",
    limit: int = 3,
    max_chars: int = 1500,
) -> list[Match]:
    """`LessonStore(...).search(...)` for a hook: any problem (an unsafe folder included) gives []."""
    try:
        store = LessonStore(project_dir, client=client, user_dir=user_dir, lessons_dir=lessons_dir)
        return store.search(
            changed_paths=changed_paths, text=text, limit=limit, max_chars=max_chars
        )
    except Exception:
        return []
