"""The master plan of an initiative: parse, render, check and revise the format of docs/ENGINEERING.md section 3.

A plan is markdown that people edit. The tool reads exactly the front matter, the `# Plan:` title and the sections
Objective, Scope, Original deliverables (with its capture block), Requirements, Work items, Blockers, Decisions, Next
action, Open questions and Revision log, and leaves everything else alone: `render_plan` writes back the original lines
of every part whose value did not change (an unmodified plan renders byte-identical) and a canonical form of the parts
that did, so prose, comments and other sections survive every edit the tool makes.

Rules this module enforces (the blocker codes are model.BLOCKER_CODES):

* the capture checksum (`capture_checksum`) is sha256 over `ID<TAB>text` lines of the capture table joined by LF, text
  with whitespace runs collapsed; the Source cell is not hashed;
* the scope signature (`scope_signature`) covers the requirement text, deliverable mapping and acceptance; Evidence,
  Disposition, Owner, Work items, Blockers, Latest evidence and Next action are state and never need a revision;
* a revision (`revise_plan`) adds a log row, never removes an ID, names the successor of a superseded ID and the person
  who authorized a deferral;
* a plan whose front matter status is done (or complete) with a requirement still open or in-progress is
  PLAN_DONE_WITH_OPEN_REQUIREMENTS (a code of this module, not in model.BLOCKER_CODES);
* `refresh_plan` rewrites the Work items table and a managed block of Latest evidence from rows the caller built from the
  ledger (`eng plan refresh`); the rest of the plan is kept as written.

Limits: references are checked against the files on disk (no network); whether the natural-language request means what
the capture says needs a person or the plan reviewer. Standard library only, no I/O except `load_plan`, `check_plan`
(existence of referenced files) and `authoritative_plan`.

Public entry points: `Requirement`, `Plan`, `parse_plan`, `load_plan`, `render_plan`, `capture_checksum`,
`scope_signature`, `new_plan`, `check_plan`, `revise_plan`, `set_requirement`, `refresh_plan`, `add_requirement`, `brief_reference`,
`read_brief`, `plan_files`, `authoritative_plan`.
"""

from __future__ import annotations

import copy
import os
import re
import stat
import textwrap
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .errors import EngError
from .model import DISPOSITIONS, REQ_ID, Blocker

MAX_PLAN_BYTES = 1_000_000
CAPTURE_OPEN = re.compile(r"^\s*<!--\s*eng:capture\s+sha256=(?P<sha>\S*)\s*-->\s*$")
CAPTURE_CLOSE = re.compile(r"^\s*<!--\s*/eng:capture\s*-->\s*$")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_FRONT_LINE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:\s?(?P<value>.*)$")
_ID_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Z]{1,3}[0-9]{1,4}(?![A-Za-z0-9_-])")
_PAIR = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<old>[A-Z]{1,3}[0-9]{1,4})\s*(?:->|→|=>|:|>|\bby\b)\s*"
    r"(?P<new>[A-Z]{1,3}[0-9]{1,4})(?![A-Za-z0-9_-])"
)
_BULLET = re.compile(r"^\s{0,3}[-*+]\s+(?P<text>.*)$")
_SCOPE_ITEM = re.compile(r"^\s{0,3}(?:[-*+]\s+)?(?P<kind>In|Out)\b[^:\n]{0,60}:\s*(?P<text>.*)$")
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?(?P<target>[^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_BACKTICK = re.compile(r"`(?P<text>[^`\s]+)`")
_FILE_EXTS = frozenset(
    "md py toml json yml yaml txt sh ps1 psm1 js mjs cjs ts tsx jsx cfg ini lock gz zip tar tgz sql html css csv "
    "rs go java kt c h cpp hpp rb php xml svg png jpg jpeg gif pdf sha256 bat cmd mdx rst".split()
)
# Rows that may name what they have yet to create: references in them are not checked (section 3)
_UNCHECKED_DISPOSITIONS = ("open", "in-progress", "deferred")
# A deliverable referenced only by these requirements is not delivered by anything
_NOT_DELIVERING = ("superseded", "dropped")
# Front matter statuses that claim the whole plan is delivered (model.PLAN_STATUSES has "done"; "complete" is a common spelling)
_DONE_STATUSES = ("done", "complete")

CAPTURE_HEADERS = ("ID", "Original deliverable", "Source")
REQUIREMENT_HEADERS = (
    "ID",
    "Requirement",
    "Deliverable",
    "Owner",
    "Acceptance",
    "Disposition",
    "Evidence",
)
WORK_HEADERS = ("Work ID", "Objective", "State", "Parent", "Next action")
WORK_KEYS = ("id", "objective", "state", "parent", "next_action")
REVISION_HEADERS = ("Rev", "Date", "Change", "Reason", "Added", "Superseded", "Deferred")
REVISION_KEYS = ("rev", "date", "change", "reason", "added", "superseded", "deferred")

# (key, heading) in the canonical order of section 3. `latest_evidence` is prose: kept, never parsed.
SECTIONS = (
    ("objective", "Objective"),
    ("scope", "Scope"),
    ("capture", "Original deliverables"),
    ("requirements", "Requirements"),
    ("work_items", "Work items"),
    ("blockers", "Blockers"),
    ("decisions", "Decisions"),
    ("latest_evidence", "Latest evidence"),
    ("next_action", "Next action"),
    ("open_questions", "Open questions"),
    ("revisions", "Revision log"),
)
_BY_HEADING = {heading.lower(): key for key, heading in SECTIONS}
_UNTRACKED = ("latest_evidence",)


def _sha256(data: bytes):
    import hashlib  # lazy: a hook that only lists plans never needs it

    return hashlib.sha256(data)


def _norm(text: str) -> str:
    return " ".join(str(text).split())


@dataclass
class Requirement:
    id: str
    text: str
    deliverables: list[str]
    owner: str = ""
    acceptance: str = ""
    disposition: str = "open"
    evidence: str = ""


@dataclass
class _Section:
    key: str | None  # a SECTIONS key, or None for a section the tool does not read
    heading: str
    prefix: list[str]
    block: list[str]
    suffix: list[str]
    snap: Any = None


@dataclass
class _Doc:
    front_lines: list[str]
    front_snap: dict[str, str]
    pre_title: list[str]
    title_line: str
    title_snap: str
    preamble: list[str]
    sections: list[_Section]


@dataclass
class Plan:
    path: str
    front: dict[str, str]
    title: str
    objective: str = ""
    scope_in: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    deliverables: list[tuple[str, str, str]] = field(default_factory=list)
    capture_sha256: str | None = None
    requirements: list[Requirement] = field(default_factory=list)
    work_items: list[dict[str, str]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    open_questions: list[tuple[bool, str]] = field(default_factory=list)
    next_action: str = ""
    revisions: list[dict[str, str]] = field(default_factory=list)
    revision: int = 0
    withheld: int = field(
        default=0, compare=False
    )  # refresh_plan: generated texts replaced by WITHHELD
    raw: str = ""
    _doc: _Doc | None = field(default=None, repr=False, compare=False)

    def requirement(self, rid: str) -> Requirement | None:
        return next((r for r in self.requirements if r.id == rid), None)

    def ids(self) -> set[str]:
        """Every ID the plan holds now: captured deliverables and requirements."""
        return {d[0] for d in self.deliverables} | {r.id for r in self.requirements}


# ---- checksums -------------------------------------------------------------------------------------------------------


def capture_checksum(deliverables: Iterable[Any]) -> str:
    """sha256 hex over `ID<TAB>text` lines (text whitespace-collapsed, Source not hashed) joined by LF."""
    lines = [f"{row[0]}\t{_norm(row[1])}" for row in deliverables]
    return _sha256("\n".join(lines).encode("utf-8")).hexdigest()


def scope_signature(plan: Plan) -> str:
    """sha256 hex over `ID<TAB>text<TAB>deliverables<TAB>acceptance` of the requirements, sorted by ID, joined by LF."""
    lines = [
        "\t".join((r.id, _norm(r.text), " ".join(r.deliverables), _norm(r.acceptance)))
        for r in sorted(plan.requirements, key=lambda r: r.id)
    ]
    return _sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---- parsing ---------------------------------------------------------------------------------------------------------


def _unparseable(lineno: int, expected: str, path: str = "") -> EngError:
    where = f"{path}:{lineno}" if path else f"line {lineno}"
    return EngError(
        f"{where}: expected {expected}",
        code="PLAN_UNPARSEABLE",
        hint="the format is in docs/ENGINEERING.md section 3 and docs/plans/_template-initiative.md",
    )


def _cells(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", body)]


_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$")


def _split_table(lines: list[str]) -> tuple[list[str], list[str], list[str], int]:
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith("|")), None)
    if start is None:
        prefix, block, suffix = _split_empty(lines)
        return prefix, block, suffix, 0
    end = start
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    return lines[:start], lines[start:end], lines[end:], start


def _split_empty(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    """No structured block: prose up to the last non-blank line, then the trailing blank lines."""
    last = max((i for i, line in enumerate(lines) if line.strip()), default=-1)
    return lines[: last + 1], [], lines[last + 1 :]


def _split_trailing(lines: list[str]) -> tuple[list[str], list[str]]:
    last = max((i for i, line in enumerate(lines) if line.strip()), default=-1)
    return lines[: last + 1], lines[last + 1 :]


def _parse_table(
    block: list[str], headers: tuple[str, ...], first_line: int, path: str
) -> list[list[str]]:
    want = [h.lower() for h in headers]
    got = [_norm(c).lower() for c in _cells(block[0])]
    if got != want:
        raise _unparseable(first_line, f"the table header | {' | '.join(headers)} |", path)
    if len(block) < 2 or not _SEPARATOR.match(block[1]):
        raise _unparseable(first_line + 1, "the table separator line |---|", path)
    rows = []
    for offset, line in enumerate(block[2:], start=2):
        cells = _cells(line)
        if len(cells) != len(headers):
            raise _unparseable(
                first_line + offset,
                f"{len(headers)} cells ({', '.join(headers)}), found {len(cells)}",
                path,
            )
        rows.append(cells)
    return rows


def _check_id(rid: str, lineno: int, path: str, what: str) -> str:
    if not REQ_ID.match(rid):
        raise _unparseable(
            lineno, f"{what} ID of one to three capitals and a number, got {rid!r}", path
        )
    return rid


def _split_ids(cell: str) -> list[str]:
    return [t for t in re.split(r"[,\s]+", cell.strip()) if t]


def _bullets(lines: list[str]) -> tuple[list[str], list[str], list[str], list[str]]:
    start = next((i for i, line in enumerate(lines) if _BULLET.match(line)), None)
    if start is None:
        prefix, block, suffix = _split_empty(lines)
        return prefix, block, suffix, []
    body, suffix = _split_trailing(lines[start:])
    items: list[list[str]] = []
    for line in body:
        match = _BULLET.match(line)
        if match:
            items.append([match["text"]])
        elif line.strip():
            items[-1].append(line.strip())
    return lines[:start], body, suffix, [_norm(" ".join(parts)) for parts in items]


def _paragraph(lines: list[str]) -> tuple[list[str], list[str], list[str], str]:
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None:
        return [], [], lines, ""
    body, suffix = _split_trailing(lines[first:])
    return lines[:first], body, suffix, _norm(" ".join(body))


def _scope(lines: list[str]) -> tuple[list[str], list[str], list[str], tuple[list[str], list[str]]]:
    start = next((i for i, line in enumerate(lines) if _SCOPE_ITEM.match(line)), None)
    if start is None:
        prefix, block, suffix = _split_empty(lines)
        return prefix, block, suffix, ([], [])
    body, suffix = _split_trailing(lines[start:])
    items: list[tuple[str, list[str]]] = []
    for line in body:
        match = _SCOPE_ITEM.match(line)
        if match:
            items.append((match["kind"], [match["text"]]))
        elif line.strip():
            items[-1][1].append(line.strip())
    scope_in = [_norm(" ".join(t)) for k, t in items if k == "In"]
    out = [_norm(" ".join(t)) for k, t in items if k == "Out"]
    return lines[:start], body, suffix, (scope_in, out)


def _parse_front(lines: list[str], path: str) -> tuple[dict[str, str], int]:
    if not lines or lines[0].strip() != "---":
        raise _unparseable(1, "front matter starting with a '---' line", path)
    front: dict[str, str] = {}
    for index in range(1, len(lines)):
        line = lines[index]
        if line.strip() == "---":
            return front, index + 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _FRONT_LINE.match(line)
        if not match:
            raise _unparseable(index + 1, "a 'key: value' line in the front matter", path)
        front[match["key"]] = match["value"].strip()
    raise _unparseable(len(lines), "the closing '---' of the front matter", path)


def parse_plan(text: str, path: str = "") -> Plan:
    """Read a plan. Raises EngError(code "PLAN_UNPARSEABLE") naming the line and what was expected there."""
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    front, body_start = _parse_front(lines, path)
    plan = Plan(path=path, front=front, title="", raw=text)
    # split the body into the part before the first "## " heading and the sections (outside fenced code)
    chunks: list[tuple[int, str, list[str]]] = []  # (line number of heading, heading, lines)
    head: list[str] = []
    fenced = False
    for index in range(body_start, len(lines)):
        line = lines[index]
        if _FENCE.match(line):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            chunks.append((index + 1, line, []))
        elif chunks:
            chunks[-1][2].append(line)
        else:
            head.append(line)
    title_at = next((i for i, line in enumerate(head) if line.startswith("# ")), None)
    if title_at is None:
        raise _unparseable(
            body_start + 1, "a '# Plan: title' heading before the first section", path
        )
    title_line = head[title_at]
    plan.title = re.sub(r"^#\s+(?:Plan:\s*)?", "", title_line).strip()
    doc = _Doc(
        front_lines=lines[:body_start],
        front_snap=dict(front),
        pre_title=head[:title_at],
        title_line=title_line,
        title_snap=plan.title,
        preamble=head[title_at + 1 :],
        sections=[],
    )
    seen: set[str] = set()
    for lineno, heading, body in chunks:
        key = _BY_HEADING.get(_norm(heading[3:]).lower())
        if key is not None:
            if key in seen:
                raise _unparseable(lineno, f"one '{heading.strip()}' section, found a second", path)
            seen.add(key)
        doc.sections.append(_parse_section(plan, key, heading, body, lineno + 1, path))
    raw_rev = front.get("plan_revision", "0") or "0"
    if not raw_rev.isdigit():
        line = next(
            (i + 1 for i, x in enumerate(lines[:body_start]) if x.startswith("plan_revision")), 1
        )
        raise _unparseable(line, f"plan_revision to be a whole number, got {raw_rev!r}", path)
    plan.revision = int(raw_rev)
    plan._doc = doc
    return plan


def _parse_section(
    plan: Plan, key: str | None, heading: str, body: list[str], first: int, path: str
) -> _Section:
    if key is None or key in _UNTRACKED:
        return _Section(key, heading, body, [], [])
    if key in ("objective", "next_action"):
        prefix, block, suffix, value = _paragraph(body)
        setattr(plan, key, value)
    elif key == "scope":
        prefix, block, suffix, (plan.scope_in, plan.exclusions) = _scope(body)
    elif key in ("blockers", "decisions"):
        prefix, block, suffix, items = _bullets(body)
        setattr(plan, key, items)
    elif key == "open_questions":
        prefix, block, suffix, items = _bullets(body)
        for item in items:
            material = "[material]" in item.lower()
            text = _norm(re.sub(r"\[material\]", " ", item, flags=re.IGNORECASE))
            plan.open_questions.append((material, text))
    elif key == "capture":
        prefix, block, suffix = _parse_capture(plan, body, first, path)
    else:
        prefix, block, suffix, at = _split_table(body)
        rows = []
        if block:
            headers = {
                "requirements": REQUIREMENT_HEADERS,
                "work_items": WORK_HEADERS,
                "revisions": REVISION_HEADERS,
            }[key]
            rows = _parse_table(block, headers, first + at, path)
        _store_rows(plan, key, rows, first + at + 2, path)
    section = _Section(key, heading, prefix, block, suffix)
    section.snap = copy.deepcopy(_value(plan, key))
    return section


def _parse_capture(
    plan: Plan, body: list[str], first: int, path: str
) -> tuple[list[str], list[str], list[str]]:
    open_at = next((i for i, line in enumerate(body) if CAPTURE_OPEN.match(line)), None)
    if open_at is None:
        prefix, block, suffix, at = _split_table(body)
        if block:
            rows = _parse_table(block, CAPTURE_HEADERS, first + at, path)
            plan.deliverables = _deliverables(rows, first + at + 2, path)
        return prefix, block, suffix
    sha = CAPTURE_OPEN.match(body[open_at])["sha"]
    if not _SHA.match(sha):
        raise _unparseable(first + open_at, "sha256=<64 lowercase hex> in the capture marker", path)
    close_at = next(
        (i for i in range(open_at + 1, len(body)) if CAPTURE_CLOSE.match(body[i])), None
    )
    if close_at is None:
        raise _unparseable(first + open_at, "the closing <!-- /eng:capture --> marker", path)
    inner = body[open_at + 1 : close_at]
    _, table, rest, at = _split_table(inner)
    if not table or any(line.strip() for line in rest):
        raise _unparseable(first + open_at + 1, "one table between the capture markers", path)
    rows = _parse_table(table, CAPTURE_HEADERS, first + open_at + 1 + at, path)
    plan.deliverables = _deliverables(rows, first + open_at + 3 + at, path)
    plan.capture_sha256 = sha
    return body[:open_at], body[open_at : close_at + 1], body[close_at + 1 :]


def _deliverables(rows: list[list[str]], first: int, path: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for offset, cells in enumerate(rows):
        rid = _check_id(cells[0], first + offset, path, "a deliverable")
        if rid in seen:
            raise _unparseable(
                first + offset, f"a unique deliverable ID, {rid} appears twice", path
            )
        seen.add(rid)
        out.append((rid, cells[1], cells[2]))
    return out


def _store_rows(plan: Plan, key: str, rows: list[list[str]], first: int, path: str) -> None:
    if key == "requirements":
        seen: set[str] = set()
        for offset, c in enumerate(rows):
            rid = _check_id(c[0], first + offset, path, "a requirement")
            if rid in seen:
                raise _unparseable(
                    first + offset, f"a unique requirement ID, {rid} appears twice", path
                )
            seen.add(rid)
            plan.requirements.append(
                Requirement(rid, c[1], _split_ids(c[2]), c[3], c[4], c[5], c[6])
            )
    elif key == "work_items":
        plan.work_items = [dict(zip(WORK_KEYS, c, strict=True)) for c in rows]
    else:
        plan.revisions = [dict(zip(REVISION_KEYS, c, strict=True)) for c in rows]


def load_plan(top: str | os.PathLike[str], rel: str) -> Plan:
    """Read and parse the plan at `rel` (repository-relative). EngError PLAN_MISSING or PLAN_UNPARSEABLE."""
    rel = str(rel).replace("\\", "/")
    from .project import rel_path_ok

    # the path can come from a committed state.json: an absolute, drive or UNC path (//host/share: an NTLM hash leak on
    # Windows) or one that climbs out of the repository is never opened
    if not rel_path_ok(rel):
        raise EngError(
            f"{rel[:120]!r} is not a relative path inside the repository",
            code="PLAN_MISSING",
            hint="claude-hr-ctl eng plan authoritative",
        )
    full = Path(top) / rel
    try:
        base = os.path.normcase(os.path.realpath(top))
        real = os.path.normcase(os.path.realpath(full))
        inside = os.path.commonpath([base, real]) == base
    except (OSError, ValueError):
        inside = False
    if not inside:
        raise EngError(f"{rel} resolves outside the repository", code="PLAN_MISSING")
    try:
        st = os.lstat(full)
        if not stat.S_ISREG(st.st_mode):
            raise EngError(f"{rel} is not a regular file", code="PLAN_MISSING")
        with open(full, "rb") as handle:
            data = handle.read(MAX_PLAN_BYTES + 1)
    except FileNotFoundError as exc:
        raise EngError(
            f"no plan at {rel}", code="PLAN_MISSING", hint="claude-hr-ctl eng plan authoritative"
        ) from exc
    except OSError as exc:
        raise EngError(
            f"{rel} cannot be read ({exc.__class__.__name__})", code="PLAN_MISSING"
        ) from exc
    if len(data) > MAX_PLAN_BYTES:
        raise EngError(f"{rel} is larger than 1 MB", code="PLAN_UNPARSEABLE")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EngError(f"{rel} is not UTF-8", code="PLAN_UNPARSEABLE") from exc
    return parse_plan(text, rel)


# ---- rendering -------------------------------------------------------------------------------------------------------


def _value(plan: Plan, key: str) -> Any:
    if key in ("objective", "next_action"):
        return getattr(plan, key)
    if key == "scope":
        return (list(plan.scope_in), list(plan.exclusions))
    if key == "capture":
        return ([tuple(d) for d in plan.deliverables], plan.capture_sha256)
    if key == "requirements":
        return [asdict(r) for r in plan.requirements]
    if key == "open_questions":
        return [tuple(q) for q in plan.open_questions]
    if key in ("blockers", "decisions"):
        return list(getattr(plan, key))
    if key == "work_items":
        return [dict(w) for w in plan.work_items]
    if key == "revisions":
        return [dict(r) for r in plan.revisions]
    return None


def _cell(text: Any) -> str:
    return _norm(str(text)).replace("|", "\\|")


def _table(headers: tuple[str, ...], rows: Iterable[Iterable[Any]]) -> list[str]:
    def line(cells: Iterable[Any]) -> str:
        return "|" + "|".join(f" {_cell(c)} " if _cell(c) else " " for c in cells) + "|"

    return [line(headers), "|" + "---|" * len(headers), *(line(r) for r in rows)]


def _render_block(plan: Plan, key: str) -> list[str]:
    if key in ("objective", "next_action"):
        text = getattr(plan, key)
        return (
            textwrap.wrap(text, 120, break_long_words=False, break_on_hyphens=False) if text else []
        )
    if key == "scope":
        return [f"- In: {_norm(t)}" for t in plan.scope_in] + [
            f"- Out: {_norm(t)}" for t in plan.exclusions
        ]
    if key in ("blockers", "decisions"):
        return [f"- {_norm(t)}" for t in getattr(plan, key)]
    if key == "open_questions":
        return [f"- {'[material] ' if m else ''}{_norm(t)}" for m, t in plan.open_questions]
    if key == "capture":
        table = _table(CAPTURE_HEADERS, plan.deliverables)
        if plan.capture_sha256 is None:
            return table
        return [
            f"<!-- eng:capture sha256={plan.capture_sha256} -->",
            *table,
            "<!-- /eng:capture -->",
        ]
    if key == "requirements":
        rows = [
            (
                r.id,
                r.text,
                " ".join(r.deliverables),
                r.owner,
                r.acceptance,
                r.disposition,
                r.evidence,
            )
            for r in plan.requirements
        ]
        return _table(REQUIREMENT_HEADERS, rows)
    if key == "work_items":
        return _table(WORK_HEADERS, [[w.get(k, "") for k in WORK_KEYS] for w in plan.work_items])
    if key == "revisions":
        return _table(
            REVISION_HEADERS, [[r.get(k, "") for k in REVISION_KEYS] for r in plan.revisions]
        )
    return []


def _render_front(plan: Plan, doc: _Doc | None) -> list[str]:
    for key, value in plan.front.items():
        if "\n" in str(value) or "\r" in str(value):
            raise EngError(f"front matter value of {key} spans lines", code="PLAN_UNPARSEABLE")
    if doc is None:
        return ["---", *(f"{k}: {v}" for k, v in plan.front.items()), "---"]
    if plan.front == doc.front_snap:
        return list(doc.front_lines)
    # edit in place: keep order, comments and untouched lines; append new keys before the closing line
    lines = list(doc.front_lines)
    written: set[str] = set()
    out: list[str] = []
    for line in lines[1:-1]:
        match = _FRONT_LINE.match(line)
        key = match["key"] if match and not line.lstrip().startswith("#") else None
        if key is None:
            out.append(line)
        elif key in plan.front:
            if key not in written:
                old = doc.front_snap.get(key)
                out.append(line if old == plan.front[key] else f"{key}: {plan.front[key]}")
                written.add(key)
    out += [f"{k}: {v}" for k, v in plan.front.items() if k not in written]
    return [lines[0], *out, lines[-1]]


def render_plan(plan: Plan) -> str:
    """The plan as markdown (LF, final newline): unchanged parts byte-for-byte, changed parts in canonical form."""
    doc = plan._doc
    out = _render_front(plan, doc)
    if doc is None:
        out += [f"# Plan: {plan.title}", ""]
        sections: list[_Section] = []
    else:
        out += doc.pre_title
        out.append(doc.title_line if plan.title == doc.title_snap else f"# Plan: {plan.title}")
        out += doc.preamble
        sections = doc.sections
    present = set()
    for section in sections:
        present.add(section.key)
        out.append(section.heading)
        out += section.prefix
        if section.key is None or section.key in _UNTRACKED:
            continue
        if _value(plan, section.key) == section.snap:
            out += section.block
        else:
            block = _render_block(plan, section.key)
            if block and section.prefix and section.prefix[-1].strip():
                out.append("")
            out += block
        suffix = section.suffix
        if not suffix and section is not sections[-1]:
            suffix = [""]
        out += suffix
    for key, heading in SECTIONS:
        if key in present or key in _UNTRACKED:
            continue
        block = _render_block(plan, key)
        if doc is not None and not block:
            continue
        if out and out[-1].strip():
            out.append("")
        out += [f"## {heading}", *block, ""]
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


# ---- building and revising -------------------------------------------------------------------------------------------


def _one_line(value: Any, what: str) -> str:
    text = str(value)
    if "\n" in text or "\r" in text:
        raise EngError(f"{what} must be one line", code="bad-plan-edit")
    return text.strip()


def new_plan(
    *,
    title: str,
    initiative: str,
    owner: str,
    objective: str,
    brief_path: str,
    brief_sha256: str,
    deliverables: Iterable[Any],
    date: str,
) -> Plan:
    """A draft plan at revision 1: the capture block of `deliverables` ((ID, text) or (ID, text, source)), an empty
    requirements table, a scope_sha256 and the first revision-log row. Its path is empty until the caller saves it."""
    if not _SHA.match(str(brief_sha256)):
        raise EngError("brief_sha256 must be 64 lowercase hex characters", code="bad-plan-edit")
    if not re.match(r"[a-z0-9][a-z0-9._-]{0,79}\Z", str(initiative)):
        raise EngError(
            f"initiative {initiative!r} must be a lowercase slug (letters, digits, '.', '_', '-')",
            code="bad-plan-edit",
        )
    rows: list[tuple[str, str, str]] = []
    for item in deliverables:
        rid, text = str(item[0]).strip(), _norm(item[1])
        source = _norm(item[2]) if len(item) > 2 else "request"
        if not REQ_ID.match(rid):
            raise EngError(
                f"deliverable ID {rid!r} must be one to three capitals and a number",
                code="bad-plan-edit",
            )
        if any(r[0] == rid for r in rows):
            raise EngError(f"deliverable ID {rid} appears twice", code="bad-plan-edit")
        if not text:
            raise EngError(f"deliverable {rid} has no text", code="bad-plan-edit")
        rows.append((rid, text, source or "request"))
    if not rows:
        raise EngError("a plan captures at least one deliverable", code="bad-plan-edit")
    plan = Plan(
        path="",
        front={
            "status": "draft",
            "date": _one_line(date, "date"),
            "owner": _one_line(owner, "owner"),
            "initiative": str(initiative),
            "objective": _one_line(objective, "objective"),
            "brief": f"{_one_line(brief_path, 'brief_path')}@sha256:{brief_sha256}",
            "plan_revision": "1",
            "scope_sha256": "",
        },
        title=_one_line(title, "title"),
        objective=_norm(objective),
        deliverables=rows,
        capture_sha256=capture_checksum(rows),
        next_action=(
            "Write one requirement per deliverable with its acceptance check in the Requirements table, record them with "
            "claude-hr-ctl eng plan revise PATH --reason T --change T --add R1,R2 (a row added by hand is otherwise "
            "PLAN_REVISION_UNLOGGED), then run claude-hr-ctl eng plan check."
        ),
        revisions=[
            {
                "rev": "1",
                "date": str(date),
                "change": "initial capture of the request",
                "reason": "start of the initiative",
                "added": " ".join(r[0] for r in rows),
                "superseded": "",
                "deferred": "",
            }
        ],
        revision=1,
    )
    plan.front["scope_sha256"] = scope_signature(plan)
    # parse the canonical text, so a new plan carries the same document structure as a loaded one
    return parse_plan(_render_new(plan))


def _render_new(plan: Plan) -> str:
    out = ["---", *(f"{k}: {v}" for k, v in plan.front.items()), "---", f"# Plan: {plan.title}", ""]
    for key, heading in SECTIONS:
        out += [f"## {heading}", *_render_block(plan, key), ""]
    return "\n".join(out).rstrip("\n") + "\n"


_STATE_FIELDS = ("owner", "disposition", "evidence")
_SCOPE_FIELDS = ("text", "deliverables", "acceptance")


def set_requirement(plan: Plan, rid: str, **fields: Any) -> Plan:
    """A copy of `plan` with the state cells (owner, disposition, evidence) of requirement `rid` changed.

    A change to text, deliverables or acceptance is a scope change and is refused: use revise_plan."""
    scope = sorted(set(fields) & set(_SCOPE_FIELDS))
    if scope:
        raise EngError(
            f"{', '.join(scope)} of {rid} is scope, not state",
            code="scope-change",
            hint="use revise_plan (claude-hr-ctl eng plan revise) so the change gets a revision-log row",
        )
    unknown = sorted(set(fields) - set(_STATE_FIELDS))
    if unknown:
        raise EngError(f"unknown requirement field(s): {', '.join(unknown)}", code="bad-plan-edit")
    out = copy.deepcopy(plan)
    req = out.requirement(rid)
    if req is None:
        raise EngError(f"no requirement {rid} in the plan", code="bad-plan-edit")
    for name, value in fields.items():
        text = _one_line(value, name)
        if name == "disposition" and text not in DISPOSITIONS:
            raise EngError(
                f"disposition {text!r} is not one of {', '.join(DISPOSITIONS)}",
                code="bad-plan-edit",
            )
        setattr(req, name, text)
    return out


EVIDENCE_OPEN = "<!-- eng:evidence generated by claude-hr-ctl eng plan refresh from the ledger; edit outside it -->"
EVIDENCE_CLOSE = "<!-- /eng:evidence -->"


WITHHELD = "[withheld]"
_FREE_TEXT_KEYS = ("objective", "next_action")


def generated_text(text: Any, *, ids: Iterable[str] = ()) -> tuple[str, bool]:
    """(`text` made safe to write into a tracked plan, whether it was withheld). The ledger's words are data: one line, no
    pipe that splits a table cell (the table renderer escapes it), no backtick, `[`/`]` or `<` that makes a link, a path
    reference or markup, and no token that equals one of `ids` (the requirement IDs of this plan: R1 becomes R-1; other
    words such as EC2, UTF8 or W12 stay as they are). A secret shape or a machine path (the same scans as state.json and
    CURRENT.md) replaces the whole text by WITHHELD."""
    from .state import has_absolute_path, scan_secrets

    raw = _norm(text)
    if scan_secrets(raw) or has_absolute_path(raw):
        return WITHHELD, True
    out = raw.replace("`", "'").replace("[", "(").replace("]", ")").replace("<", "&lt;")
    known = set(ids)
    if known:  # R1 -> R-1: check_plan reads IDs from the plan, a ledger sentence must not name one
        out = _ID_TOKEN.sub(
            lambda m: re.sub(r"([A-Z]+)(\d+)", r"\1-\2", m[0]) if m[0] in known else m[0], out
        )
    return out, False


def refresh_plan(
    plan: Plan, work_rows: Iterable[Mapping[str, Any]], evidence_lines: Iterable[str]
) -> Plan:
    """A copy of `plan` whose Work items table holds `work_rows` (dicts with WORK_KEYS; a row with a known Work ID
    replaces the old one, rows the ledger does not know stay) and whose Latest evidence section carries `evidence_lines`
    between the EVIDENCE_OPEN and EVIDENCE_CLOSE markers (prose around the markers is kept; a section that only says
    "None yet" is replaced). Evidence is never a requirement state: no revision is needed. Every generated text goes
    through `generated_text` (the objective and next action of a row, and each evidence line); the count of withheld
    texts is `.withheld` of the result. The rest of the file is rendered byte for byte as it was."""
    out = copy.deepcopy(plan)
    out.withheld = 0
    by_id = {w.get("id"): i for i, w in enumerate(out.work_items)}
    named = (
        {r.id for r in plan.requirements}
        | {d for r in plan.requirements for d in r.deliverables}
        | _added_ids(plan)
        | _deferred_ids(plan)
    )
    for row in work_rows:
        clean = {k: _norm(row.get(k, "")) for k in WORK_KEYS}
        for key in _FREE_TEXT_KEYS:
            clean[key], hit = generated_text(clean[key], ids=named)
            out.withheld += hit
        if clean["id"] in by_id:
            out.work_items[by_id[clean["id"]]] = clean
        else:
            by_id[clean["id"]] = len(out.work_items)
            out.work_items.append(clean)
    doc = out._doc
    if doc is None:
        return out
    lines = []
    for text in evidence_lines:
        if _norm(text):
            line, hit = generated_text(text)  # `covers R1` names requirements on purpose
            out.withheld += hit
            lines.append(line)
    block = [EVIDENCE_OPEN, *lines, EVIDENCE_CLOSE]
    section = next((s for s in doc.sections if s.key == "latest_evidence"), None)
    if section is None:
        later = {"next_action", "open_questions", "revisions"}
        at = next((i for i, s in enumerate(doc.sections) if s.key in later), len(doc.sections))
        if at and at == len(doc.sections):
            last = doc.sections[-1]
            tail = last.prefix if last.key is None or last.key in _UNTRACKED else last.suffix
            if not tail or tail[-1].strip():
                tail.append("")
        doc.sections.insert(
            at, _Section("latest_evidence", "## Latest evidence", [*block, ""], [], [])
        )
        return out
    body = section.prefix
    start = next((i for i, line in enumerate(body) if line.strip() == EVIDENCE_OPEN), None)
    stop = next((i for i, line in enumerate(body) if line.strip() == EVIDENCE_CLOSE), None)
    if start is not None and stop is not None and start < stop:
        section.prefix = body[:start] + block + body[stop + 1 :]
        return out
    keep = list(body)
    while keep and not keep[-1].strip():
        keep.pop()
    blanks = body[len(keep) :] or [""]
    if all(not line.strip() or _norm(line) in ("- None yet.", "- None yet") for line in keep):
        keep = []
    elif keep[-1].strip():
        keep.append("")
    section.prefix = [*keep, *block, *blanks]
    return out


def _validate_requirement(req: Requirement) -> Requirement:
    if not REQ_ID.match(req.id):
        raise EngError(
            f"requirement ID {req.id!r} must be one to three capitals and a number",
            code="bad-plan-edit",
        )
    if req.disposition not in DISPOSITIONS:
        raise EngError(
            f"disposition {req.disposition!r} of {req.id} is invalid", code="bad-plan-edit"
        )
    for name in ("text", "owner", "acceptance", "disposition", "evidence"):
        _one_line(getattr(req, name), f"{req.id} {name}")
    if not _norm(req.text):
        raise EngError(f"requirement {req.id} has no text", code="bad-plan-edit")
    bad = [d for d in req.deliverables if not REQ_ID.match(d)]
    if bad:
        raise EngError(
            f"{req.id} names invalid deliverable IDs: {' '.join(bad)}", code="bad-plan-edit"
        )
    return Requirement(
        req.id,
        _norm(req.text),
        list(req.deliverables),
        _norm(req.owner),
        _norm(req.acceptance),
        req.disposition,
        _norm(req.evidence),
    )


def add_requirement(plan: Plan, req: Requirement) -> Plan:
    """A copy of `plan` with `req` appended. In a draft the scope_sha256 follows (drafting is revision 1); in any other
    status the change is unlogged until revise_plan(added=[req.id]) records it."""
    clean = _validate_requirement(req)
    if clean.id in plan.ids():
        raise EngError(f"ID {clean.id} is already used in the plan", code="bad-plan-edit")
    out = copy.deepcopy(plan)
    out.requirements.append(clean)
    if out.front.get("status") == "draft" and "scope_sha256" in out.front:
        out.front["scope_sha256"] = scope_signature(out)
    return out


def revise_plan(
    plan: Plan,
    *,
    reason: str,
    change: str,
    added: Iterable[str | Requirement] = (),
    superseded: Iterable[tuple[str, str]] = (),
    deferred: Iterable[str] = (),
    authorized_by: str | None = None,
    date: str,
) -> Plan:
    """A copy of `plan` at the next revision: a log row, scope_sha256 recomputed, every earlier ID kept.

    `added`: Requirement objects to append, or IDs already present (added with add_requirement); `superseded`: (old,
    new) pairs, the old requirement becomes `superseded` and the row names the successor; `deferred`: requirement IDs
    that become `deferred`, which needs `authorized_by` (recorded in the row)."""
    reason, change = _one_line(reason, "reason"), _one_line(change, "change")
    if not reason or not change:
        raise EngError("a revision needs a reason and a change", code="bad-plan-edit")
    out = copy.deepcopy(plan)
    added_ids: list[str] = []
    for item in added:
        if isinstance(item, Requirement):
            clean = _validate_requirement(item)
            if clean.id in out.ids():
                raise EngError(f"ID {clean.id} is already used in the plan", code="bad-plan-edit")
            out.requirements.append(clean)
            added_ids.append(clean.id)
        else:
            rid = str(item).strip()
            if rid not in out.ids():
                raise EngError(f"added ID {rid} is not in the plan", code="bad-plan-edit")
            added_ids.append(rid)
    pairs: list[str] = []
    for old, new in superseded:
        old, new = str(old).strip(), str(new).strip()
        if old == new:
            raise EngError(f"{old} cannot supersede itself", code="bad-plan-edit")
        old_req, new_req = out.requirement(old), out.requirement(new)
        if old_req is None or new_req is None:
            raise EngError(
                f"supersede {old}->{new}: both must be requirements of the plan",
                code="bad-plan-edit",
            )
        old_req.disposition = "superseded"
        pairs.append(f"{old}->{new}")
    deferred_ids = [str(d).strip() for d in deferred]
    if deferred_ids and not (authorized_by and authorized_by.strip()):
        raise EngError(
            "a deferral needs the person who authorized it",
            code="bad-plan-edit",
            hint="pass authorized_by",
        )
    for rid in deferred_ids:
        req = out.requirement(rid)
        if req is None:
            raise EngError(
                f"deferred ID {rid} is not a requirement of the plan", code="bad-plan-edit"
            )
        req.disposition = "deferred"
    new_rev = out.revision + 1
    out.revisions.append(
        {
            "rev": str(new_rev),
            "date": _one_line(date, "date"),
            "change": change,
            "reason": reason,
            "added": " ".join(added_ids),
            "superseded": " ".join(pairs),
            "deferred": (
                f"{' '.join(deferred_ids)} (authorized by {_one_line(authorized_by, 'authorized_by')})"
                if deferred_ids
                else ""
            ),
        }
    )
    out.revision = new_rev
    out.front["plan_revision"] = str(new_rev)
    out.front["scope_sha256"] = scope_signature(out)
    return out


# ---- checking --------------------------------------------------------------------------------------------------------


def brief_reference(plan: Plan) -> tuple[str, str | None]:
    """(path or URL, sha256 or None) of the front matter `brief:` value."""
    raw = plan.front.get("brief", "").strip()
    if "@sha256:" in raw:
        ref, sha = raw.rsplit("@sha256:", 1)
        return ref.strip(), sha.strip().lower()
    return raw, None


def brief_digest(data: bytes) -> str:
    """sha256 of a brief with its line endings normalised to LF: the same request checked out with CRLF (Git for Windows'
    autocrlf) and with LF (a Linux worker) is the same brief, and must not read as a tampered one."""
    return _sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def read_brief(top: str | os.PathLike[str], plan: Plan) -> bytes | None:
    """The bytes of the brief when it is a repository file (at most 4 MB), else None. For check_plan(brief_bytes=...)."""
    ref, _ = brief_reference(plan)
    if not ref or "://" in ref:
        return None
    full = _resolve(Path(top), Path(top), ref)
    if full is None:
        return None
    try:
        if not stat.S_ISREG(os.lstat(full).st_mode):
            return None
        with open(full, "rb") as handle:
            data = handle.read(4_000_001)
    except OSError:
        return None
    return data if len(data) <= 4_000_000 else None


def _resolve(top: Path, base: Path, target: str) -> Path | None:
    """The path `target` names (relative to `base`, or to `top` when it starts with '/'), None when outside `top`."""
    target = unquote(target)
    top = Path(os.path.abspath(top))
    joined = (
        (top / target.lstrip("/"))
        if target.startswith("/")
        else (Path(os.path.abspath(base)) / target)
    )
    full = Path(os.path.normpath(joined))
    root = os.path.normcase(os.path.normpath(top))
    try:
        if os.path.commonpath([root, os.path.normcase(str(full))]) != root:
            return None
    except ValueError:
        return None
    return full


def _looks_like_path(text: str) -> bool:
    if "://" in text or any(c in text for c in "*?{}<>$[]()'\"=,;") or text.startswith(("-", "@")):
        return False
    name = text.rstrip("/").rsplit("/", 1)[-1]
    if "." not in name.strip("."):
        return False
    return name.rsplit(".", 1)[-1].lower() in _FILE_EXTS


def _rev_tokens(cell: str) -> set[str]:
    return set(_ID_TOKEN.findall(cell))


def _added_ids(plan: Plan) -> set[str]:
    out: set[str] = set()
    for row in plan.revisions:
        out |= {t for t in re.split(r"[\s,;]+", row.get("added", "")) if REQ_ID.match(t)}
    return out


def _deferred_ids(plan: Plan) -> set[str]:
    out: set[str] = set()
    for row in plan.revisions:
        out |= {
            t.strip("(),;:")
            for t in row.get("deferred", "").split()
            if REQ_ID.match(t.strip("(),;:"))
        }
    return out


def _successors(plan: Plan) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in plan.revisions:
        for match in _PAIR.finditer(row.get("superseded", "")):
            out[match["old"]] = match["new"]
    for req in plan.requirements:
        match = re.search(r"superseded by\s+([A-Z]{1,3}[0-9]{1,4})\b", req.evidence, re.IGNORECASE)
        if match and req.id not in out:
            out[req.id] = match.group(1)
    return out


def check_plan(
    top: str | os.PathLike[str],
    plan: Plan,
    *,
    known_ids: Iterable[str] | None = None,
    brief_bytes: bytes | None = None,
) -> list[Blocker]:
    """Every blocker of section 3, each naming the ID (or path) and a specific next action. Empty: the plan is sound.

    `known_ids` are IDs recorded earlier (the ledger's ids_seen, or the IDs of the previous version); the IDs the
    revision log lists as Added are always known. `brief_bytes`, when given, must hash to the front matter reference.
    """
    top_path = Path(top)
    shown = plan.path or "the plan"
    blockers: list[Blocker] = []

    def add(code: str, subject: str, detail: str, action: str) -> None:
        blockers.append(Blocker(code, subject, detail, action))

    # the capture and the brief
    if plan.capture_sha256 is not None:
        actual = capture_checksum(plan.deliverables)
        if actual != plan.capture_sha256:
            add(
                "PLAN_CAPTURE_TAMPERED",
                "capture",
                f"the captured deliverables hash to {actual[:12]}, the marker records {plan.capture_sha256[:12]}",
                "restore the original deliverable rows from the brief (git log -p on the plan); change scope through "
                "Requirements and claude-hr-ctl eng plan revise, never by editing the capture",
            )
    ref, ref_sha = brief_reference(plan)
    if brief_bytes is not None:
        got = brief_digest(brief_bytes)
        if ref_sha is not None and ref_sha == _sha256(brief_bytes).hexdigest():
            got = ref_sha  # a digest recorded over the raw bytes (an older plan) still matches the same file
        if ref_sha is None:
            add(
                "PLAN_CAPTURE_TAMPERED",
                "brief",
                "the front matter brief has no @sha256: reference to compare the brief with",
                f"write brief: {ref or 'PATH'}@sha256:{got} after checking the brief is the original request",
            )
        elif got != ref_sha:
            add(
                "PLAN_CAPTURE_TAMPERED",
                "brief",
                f"{ref} hashes to {got[:12]}, the front matter records {ref_sha[:12]}",
                f"restore {ref} to the revision the plan captured (git log -- {ref}); the brief is never edited",
            )

    present = plan.ids()
    successors = _successors(plan)
    deferred_logged = _deferred_ids(plan)

    # captured deliverables against requirements
    delivering: set[str] = set()
    for req in plan.requirements:
        if req.disposition not in _NOT_DELIVERING:
            delivering.update(req.deliverables)
    for rid, _text, _source in plan.deliverables:
        if rid not in delivering:
            add(
                "PLAN_DELIVERABLE_MISSING",
                rid,
                f"captured deliverable {rid} is not referenced by any current requirement",
                f"add a requirement whose Deliverable cell lists {rid} (claude-hr-ctl eng plan revise {shown} "
                f"--add ID), or record an authorized deferral of the requirement that covers it",
            )

    # IDs that disappeared
    known = set(known_ids or ()) | _added_ids(plan)
    for rid in sorted(known - present):
        if rid in successors or rid in deferred_logged:
            continue
        add(
            "PLAN_ID_DROPPED",
            rid,
            f"{rid} was recorded in an earlier revision and is no longer in the plan",
            f"restore the row for {rid} and give it a Disposition (superseded with its successor, deferred with "
            "the authorization in the revision log, or dropped with a reason): IDs are never deleted",
        )

    # requirement rows
    for req in plan.requirements:
        if not req.acceptance.strip():
            add(
                "PLAN_UNMAPPED",
                req.id,
                f"requirement {req.id} has no acceptance check",
                f"write the check that proves {req.id} in its Acceptance cell, then log it with claude-hr-ctl eng "
                f"plan revise {shown}",
            )
        missing = [d for d in req.deliverables if d not in {x[0] for x in plan.deliverables}]
        if plan.deliverables and missing:
            add(
                "PLAN_DELIVERABLE_MISSING",
                req.id,
                f"requirement {req.id} names {' '.join(missing)}, which the capture does not hold",
                f"point the Deliverable cell of {req.id} at captured IDs "
                f"({' '.join(d[0] for d in plan.deliverables[:6])}...)",
            )
        _check_disposition(plan, req, successors, deferred_logged, present, add)

    # a plan that says it is done cannot hide a requirement that is not
    if plan.front.get("status", "").strip().lower() in _DONE_STATUSES:
        unfinished = [r.id for r in plan.requirements if r.disposition in ("open", "in-progress")]
        if unfinished:
            add(
                "PLAN_DONE_WITH_OPEN_REQUIREMENTS",
                " ".join(unfinished[:6]) + (" ..." if len(unfinished) > 6 else ""),
                f"the plan status is {plan.front['status'].strip()} but {len(unfinished)} requirement(s) are still "
                "open or in-progress",
                f"finish them and set their Disposition (claude-hr-ctl eng plan set {shown} ID --disposition done "
                "--evidence TEXT), or set the front matter status back to in-progress",
            )

    # material questions
    for number, (material, text) in enumerate(plan.open_questions, start=1):
        if material:
            ids = sorted(set(_ID_TOKEN.findall(text)))
            add(
                "PLAN_AMBIGUITY_OPEN",
                " ".join(ids) or f"Q{number}",
                f"material open question: {_norm(text)[:200]}",
                "ask the owner, record the answer under Decisions (or as a revision), and remove the question",
            )

    # revision bookkeeping
    if plan.revision != len(plan.revisions):
        add(
            "PLAN_REVISION_UNLOGGED",
            "plan_revision",
            f"plan_revision is {plan.revision} but the revision log has {len(plan.revisions)} row(s)",
            f"add the missing revision-log row(s) or correct plan_revision (claude-hr-ctl eng plan revise {shown})",
        )
    recorded = plan.front.get("scope_sha256", "").strip()
    if recorded and recorded != scope_signature(plan):
        add(
            "PLAN_REVISION_UNLOGGED",
            "scope",
            "a requirement's text, deliverable mapping or acceptance changed since the last revision",
            f"log the change: claude-hr-ctl eng plan revise {shown} --reason TEXT --change TEXT",
        )

    # references
    blockers.extend(_reference_blockers(top_path, plan, ref))
    return blockers


def _check_disposition(plan, req, successors, deferred_logged, present, add) -> None:
    disposition = req.disposition
    if disposition not in DISPOSITIONS:
        add(
            "PLAN_DISPOSITION_INVALID",
            req.id,
            f"disposition {disposition!r} of {req.id} is not one of {', '.join(DISPOSITIONS)}",
            f"set it: claude-hr-ctl eng plan set {plan.path or 'PLAN'} {req.id} --disposition open",
        )
    elif disposition == "deferred" and req.id not in deferred_logged:
        add(
            "PLAN_DISPOSITION_INVALID",
            req.id,
            f"{req.id} is deferred but no revision-log row records who authorized it",
            f"claude-hr-ctl eng plan revise {plan.path or 'PLAN'} --defer {req.id}:WHO with the owner's "
            "authorization, or set the disposition back",
        )
    elif disposition == "superseded" and successors.get(req.id) not in present:
        add(
            "PLAN_DISPOSITION_INVALID",
            req.id,
            f"{req.id} is superseded but no successor in the plan is named",
            f"claude-hr-ctl eng plan revise {plan.path or 'PLAN'} --supersede {req.id}:NEW naming the requirement "
            "that replaces it",
        )
    elif disposition == "dropped" and not req.evidence.strip():
        mentioned = any(
            req.id in _rev_tokens(row.get("reason", "") + " " + row.get("change", ""))
            for row in plan.revisions
        )
        if not mentioned:
            add(
                "PLAN_DISPOSITION_INVALID",
                req.id,
                f"{req.id} is dropped without a reason",
                f"write why {req.id} was dropped in its Evidence cell, or name it in the reason of a revision",
            )


def _reference_blockers(top: Path, plan: Plan, brief_ref: str) -> list[Blocker]:
    base = (top / plan.path).parent if plan.path else top
    out: list[Blocker] = []
    seen: set[tuple[str, int]] = set()

    def report(target: str, full: Path | None, lineno: int, where: str) -> None:
        if full is not None and os.path.exists(full):
            return
        if (target, lineno) in seen:
            return
        seen.add((target, lineno))
        detail = (
            f"{where} on line {lineno} points outside the repository: {target}"
            if full is None
            else f"{where} on line {lineno} names {target}, which does not exist"
        )
        out.append(
            Blocker(
                "PLAN_REF_BROKEN",
                target,
                detail,
                f"create {target} or correct the reference on line {lineno} of {plan.path or 'the plan'}",
            )
        )

    if brief_ref and "://" not in brief_ref:
        report(brief_ref, _resolve(top, top, brief_ref), 1, "the front matter brief")

    exempt = {r.id for r in plan.requirements if r.disposition in _UNCHECKED_DISPOSITIONS}
    lines = render_plan(plan).split("\n")
    in_front, fenced, section = False, False, ""
    for lineno, line in enumerate(lines, start=1):
        if lineno == 1 and line.strip() == "---":
            in_front = True
            continue
        if in_front:
            in_front = line.strip() != "---"
            continue
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced or line.lstrip().startswith("<!--"):
            continue
        if line.startswith("## "):
            section = _BY_HEADING.get(_norm(line[3:]).lower(), "")
            continue
        if section == "requirements" and line.lstrip().startswith("|"):
            first = _cells(line)[0] if _cells(line) else ""
            if first in exempt:
                continue
        for match in _LINK.finditer(line):
            target = match["target"]
            if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            target = target.split("#", 1)[0].split("?", 1)[0]
            if target:
                report(target, _resolve(top, base, target), lineno, "a link")
        for match in _BACKTICK.finditer(line):
            text = match["text"]
            if _looks_like_path(text):
                report(text, _resolve(top, top, text), lineno, "a backticked path")
    return out


# ---- choosing the active plan ----------------------------------------------------------------------------------------


def _layout_value(layout: Any, key: str, default: str) -> str:
    if layout is None:
        return default
    if isinstance(layout, Mapping):
        value = layout.get(key)
    else:
        value = getattr(layout, key, None)
    return str(value) if value else default


def _light_front(path: Path) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            head = handle.read(65536)
    except OSError:
        return {}
    lines = head.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    front: dict[str, str] = {}
    for line in lines[1:200]:
        if line.strip() == "---":
            break
        match = _FRONT_LINE.match(line)
        if match:
            front[match["key"]] = match["value"].strip()
    return front


def _link_targets(top: Path, rel: str) -> set[str]:
    full = top / rel
    try:
        if not stat.S_ISREG(os.lstat(full).st_mode):
            return set()
        with open(full, encoding="utf-8", errors="replace") as handle:
            text = handle.read(MAX_PLAN_BYTES)
    except OSError:
        return set()
    out = set()
    for match in _LINK.finditer(text):
        target = match["target"].split("#", 1)[0]
        if not target or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target):
            continue
        resolved = _resolve(top, full.parent, target)
        if resolved is not None:
            out.add(Path(os.path.relpath(resolved, top)).as_posix())
    return out


def plan_files(top: str | os.PathLike[str], layout: Any = None) -> list[str]:
    """Repository-relative paths of the plans under the plans folder (not briefs/, archive/, `_*`, README)."""
    root = Path(top)
    plans_rel = _layout_value(layout, "plans", "docs/plans").strip("/")
    base = root / plans_rel
    out: list[str] = []
    budget = 5000
    pending = [base]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            budget -= 1
            if budget < 0:
                return sorted(out)
            name = entry.name
            if name.startswith(("_", ".")):
                continue
            if entry.is_dir(follow_symlinks=False):
                if current == base and name.lower() in ("briefs", "archive"):
                    continue
                pending.append(Path(entry.path))
            elif name.lower().endswith(".md") and name.lower() not in ("readme.md", "index.md"):
                if entry.is_file(follow_symlinks=False):
                    out.append(Path(os.path.relpath(entry.path, root)).as_posix())
    return sorted(out)


_STATUS_RANK = {"in-progress": 2, "approved": 2, "draft": 1}


def authoritative_plan(top: str | os.PathLike[str], layout: Any = None) -> str | None:
    """The active plan, repository-relative: one linked from the entry file first (a person's choice), then status
    in-progress or approved, then the newest date (front matter, else the file name); None when there is none. The
    generated handoff is not consulted: it only repeats the last answer of this function, so counting its link would keep a
    plan that a newer one replaced authoritative for ever."""
    root = Path(top)
    candidates = plan_files(root, layout)
    if not candidates:
        return None
    entries = [_layout_value(layout, "entry", "CLAUDE.md"), "CLAUDE.md", "AGENTS.md"]
    linked: set[str] = set()
    for rel in dict.fromkeys(entries):
        linked |= _link_targets(root, rel)

    def rank(rel: str) -> tuple[int, int, str, str]:
        front = _light_front(root / rel)
        date = front.get("date", "")
        if not re.match(r"\d{4}-\d{2}-\d{2}", date):
            match = re.match(r"(\d{4}-\d{2}-\d{2})", rel.rsplit("/", 1)[-1])
            date = match.group(1) if match else ""
        status = _STATUS_RANK.get(front.get("status", "").strip().lower(), 0)
        return (1 if rel in linked else 0, status, date[:10], rel)

    return max(candidates, key=rank)
