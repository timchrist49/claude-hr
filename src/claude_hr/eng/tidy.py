"""Folder audit and reviewable move map for an enrolled project (work item V9-TIDY, requirement R4; docs/ENGINEERING.md
sections 1 and 3).

`audit` reads the project's actual files and reports what is untidy: two plans for one initiative, documents nothing links
to, build outputs and logs inside the work tree, plans outside the plans folder, relative links whose target is missing (or
exists only with another case), an entry file that is too long, a handoff or active plan more than `entry_hops` documents
away from the entry file, and paths that differ only by case. It is hook-safe: it never raises and returns what it found.
Findings carry a fixed label and repository paths, never the repository's own prose (that is data, not instructions).

`propose` turns findings into a `MoveMap`: duplicate plans move to `<plans>/archive/` (a move, never a delete), plans outside
the plans folder move into it, build outputs get a suggested ignore line, orphans are only listed. It changes no file. The map's
`sha256` covers every move and every reference; that hash is what a person approves. `apply_map` performs all approved moves
with `git mv`, rewrites the markdown links and images that point at (or out of) a moved file, runs the caller's build once and
rolls everything back from a journal under `<git-common-dir>/claude-hr-eng/tidy/<id>.json` when the build fails. `undo`
reverses an applied map from that journal.

Limits: only regular files up to 1 MB are read, never through a symlink that leaves the repository, and at most 20000 files
are looked at. A line longer than 4 KB is not parsed (the file is reported as `line-too-long`). No move, folder creation or
write goes through a symbolic link or junction, and no move touches `.claude/`, `.github/`, the entry file, the handoff
folder or a CODEOWNERS file. The approval hash covers the whole map (id, moves, notes and findings). `undo` takes nothing
from the journal on trust: it restores only markdown files whose recorded bytes, rewritten again, give the current file.
Only markdown links, images and reference definitions are rewritten automatically; `@imports`, HTML
`src`/`href` attributes and plain mentions of a moved path are listed as references to check by hand. Directory moves and move
chains (a destination that is another move's source) are refused. A destination that differs from an existing path only by case
is refused on every file system, because the repository is shared with case-insensitive ones.

Public entry points: `audit`, `nominate_authoritative`, `propose`, `map_for`, `render_map`, `save_map`, `load_map`,
`map_sha256`, `apply_map`, `undo`, and the values `Finding`, `Reference`, `Move`, `MoveMap`, `ApplyReport`.
`apply_map` and `undo` raise `EngError` with one of the `TIDY_*` codes listed in `REFUSAL_CODES`.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .. import procutil
from .errors import EngError
from .model import PLAN_STATUSES
from .project import is_name_alias

FINDING_KINDS = (
    "duplicate-plan",
    "orphan-doc",
    "misplaced-output",
    "broken-link",
    "root-instructions-long",
    "entry-unreachable",
    "case-collision",
    "linked-folder",
    "line-too-long",
)
DEFAULT_LAYOUT = {
    "plans": "docs/plans",
    "decisions": "docs/decisions",
    "handoff": "docs/handoff",
    "lessons": "docs/lessons",
    "entry": "CLAUDE.md",
}
COLLISIONS = ("", "exists", "case", "outside-repo")
REFUSAL_CODES = (
    "TIDY_SHA_MISMATCH",  # the approved hash is not the map's, or the map was edited after hashing
    "TIDY_NOT_GIT",  # the folder is not the top level of a git work tree
    "TIDY_ALREADY_APPLIED",  # a journal says this map was applied (or is being applied) already
    "TIDY_EMPTY",  # the map has no move
    "TIDY_UNSAFE_PATH",  # a path is absolute, climbs out, names .git or is otherwise not a plain relative path
    "TIDY_SOURCE_MISSING",
    "TIDY_SOURCE_UNTRACKED",
    "TIDY_SOURCE_DIRTY",  # the work tree differs from the index for a file that would move
    "TIDY_DEST_EXISTS",
    "TIDY_DEST_CASE",
    "TIDY_DEST_OUTSIDE",
    "TIDY_MAP_STALE",  # the references found now are not the ones that were approved
    "TIDY_APPLY_FAILED",  # a step failed; everything was rolled back
    "TIDY_ROLLBACK_FAILED",
    "TIDY_MAP_INVALID",
    "TIDY_NO_JOURNAL",
    "TIDY_NOT_APPLIED",
    "TIDY_ALREADY_UNDONE",
    "TIDY_CHANGED_SINCE",
    "TIDY_UNDO_FAILED",
    "TIDY_PROTECTED_PATH",  # a move touches .claude/, .github/, the entry file, the handoff folder or CODEOWNERS
    "TIDY_JOURNAL_INVALID",  # the journal is malformed or its recorded bytes are not the pre-image of the current file
)

MAX_FILE_BYTES = 1024 * 1024
MAX_LINE_CHARS = 4096  # a longer line is not parsed: the link patterns cost more than linear time on hostile lines
MAX_FILES = 20_000
MAX_FINDINGS_PER_KIND = 500
ENTRY_MAX_LINES = 200
ENTRY_MAX_BYTES = 12 * 1024

_OUTPUT_DIRS = frozenset({"dist", "build", "out"})
_OUTPUT_SUFFIXES = (".pyz", ".zip", ".log", ".tmp")
_MD_SUFFIXES = (".md", ".markdown")
# in-progress and approved plans are live; a draft is not yet, done and abandoned are history
_STATUS_RANK = {"in-progress": 0, "approved": 0, "draft": 1, "done": 2, "abandoned": 2}
_ACTIVE_STATUSES = ("in-progress", "approved")
_GIT_ENV_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)

# fixed labels: a finding never quotes the repository's own text
D_DUP_INITIATIVE = "describes the same initiative as another plan (same initiative front matter)"
D_DUP_SLUG = "describes the same initiative as another plan (same name after the date prefix)"
D_DUP_HEADING = "describes the same initiative as another plan (same first heading)"
D_ORPHAN = "no markdown file links to this document"
D_OUTPUT_DIR = "build output inside the work tree"
D_OUTPUT_FILE = "archive, log or temporary file inside the work tree"
D_PLAN_ELSEWHERE = "plan outside the plans folder"
D_LINK_MISSING = "relative link target does not exist"
D_LINK_CASE = "relative link target exists only with a different case"
D_IMPORT_MISSING = "@import target does not exist"
D_IMPORT_CASE = "@import target exists only with a different case"
D_ENTRY_LONG = "entry file is longer than 200 lines or 12 KB"
D_ENTRY_MISSING = "entry file is missing, so the handoff and the active plan cannot be reached"
D_UNREACHABLE = "not reachable by following links and @imports from the entry file"
D_TOO_FAR = "more document reads away from the entry file than allowed"
D_CASE = "paths differ only by case"
D_LINKED_FOLDER = "layout folder is a symbolic link or junction; tidy never moves files through it"
D_LONG_LINE = "a line is longer than 4 KB, too long to audit; its links were not read"

# never a move's source or destination (casefolded; the path itself or anything under it); the layout's entry file and
# handoff folder are added per project
_PROTECTED = (
    ".claude",
    ".github",
    ".gitlab/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    "CLAUDE.md",
    "AGENTS.md",
)
_REPARSE_LINKS = (
    0xA000000C,
    0xA0000003,
)  # IO_REPARSE_TAG_SYMLINK, IO_REPARSE_TAG_MOUNT_POINT (a junction)

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"[A-Za-z]:")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_TICKS = re.compile(r"`+")
_TEXT = r"(?:[^\[\]\\\n]|\\.|\[(?:[^\[\]\\\n]|\\.)*\])*"
_INLINE = re.compile(
    r"(!?)\[(" + _TEXT + r")\]\(\s*(<[^<>\n]*>|(?:[^\s()<>]|\([^\s()<>]*\))+)"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"
)
_REFDEF = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*(<[^<>\n]*>|\S+)")
_IMPORT = re.compile(r"(?:(?<=\s)|^)@([^\s`'\"<>()\[\]]+)")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DATE_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}[-_ ]?")
_FM_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)")
_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_MAP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_PATH_CHAR = re.compile(r"[A-Za-z0-9_./-]")


# ---- values ----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    kind: str  # one of FINDING_KINDS
    path: str  # repo-relative, forward slashes
    detail: str  # a fixed label (the D_* constants), sometimes with a line number
    suggestion: str  # what to do, with paths only
    related: tuple[
        str, ...
    ] = ()  # other paths involved (the authoritative plan, a link target, the other spelling)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["related"] = list(self.related)
        return d


@dataclass
class Reference:
    file: str  # the referring file, at its path before the moves
    line: int  # 1-based
    old: str  # the text as it is now (a link target, an @import, or the mentioned path)
    new: str  # what it becomes (or should become, for a reference checked by hand)
    auto: (
        bool  # True: a markdown link or image apply_map rewrites exactly; False: a person checks it
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Move:
    source: str
    destination: str
    reason: str
    references: list[Reference] = field(default_factory=list)
    collision: str = ""  # one of COLLISIONS

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "destination": self.destination,
            "reason": self.reason,
            "references": [r.to_dict() for r in self.references],
            "collision": self.collision,
        }


@dataclass
class MoveMap:
    id: str
    created: str
    moves: list[Move]
    findings: list[Finding]
    notes: list[str]
    sha256: (
        str  # map_sha256(the map): id, created, moves, findings and notes, what a reviewer approves
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created": self.created,
            "moves": [m.to_dict() for m in self.moves],
            "findings": [f.to_dict() for f in self.findings],
            "notes": list(self.notes),
            "sha256": self.sha256,
        }


@dataclass
class ApplyReport:
    moved: list[tuple[str, str]]  # (from, to) in the order performed
    rewritten: list[str]  # files whose links were rewritten, at their final path
    journal: str  # absolute path of the journal file
    verify_ok: bool | None  # None when no verify function was given (or for undo)
    verify_note: str
    manual: list[Reference] = field(default_factory=list)  # references a person must check
    rolled_back: bool = False


# ---- small helpers ---------------------------------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _label(path: str) -> str:
    """A repository path as it may appear in a finding: one line, bounded."""
    flat = _CTRL.sub("?", str(path))
    return flat if len(flat) <= 240 else flat[:239] + "…"


def _safe_rel(p: object) -> bool:
    """A plain repo-relative path with forward slashes: no absolute, drive, '..', '.git', colon or control character."""
    if not isinstance(p, str) or not p or len(p) > 1024 or "\\" in p or ":" in p:
        return False
    if _CTRL.search(p) or p.startswith("/") or _DRIVE.match(p):
        return False
    for part in p.split("/"):
        if part in ("", ".", "..") or part.casefold() == ".git" or is_name_alias(part):
            return False
    return True


def _in_dir(rel: str, folder: str) -> bool:
    return bool(folder) and (rel == folder or rel.startswith(folder + "/"))


def _is_md(rel: str) -> bool:
    return rel.lower().endswith(_MD_SUFFIXES)


def _within(path: str, root: str) -> bool:
    a, b = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives
        return False


def _st_is_link(st: os.stat_result) -> bool:
    """A symbolic link, or on Windows a junction (a reparse point that redirects a folder)."""
    if stat.S_ISLNK(st.st_mode):
        return True
    return getattr(st, "st_reparse_tag", 0) in _REPARSE_LINKS


def _link_free(top: Path, rel: str) -> bool:
    """No existing component of `rel` below `top` is a symbolic link or junction, and the path resolves inside `top`."""
    if not rel:
        return True
    cur = top
    for part in rel.split("/"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:  # missing (or a file in the way): nothing below it exists to redirect
            break
        if _st_is_link(st):
            return False
    try:
        return _within(os.path.realpath(top / rel), os.path.realpath(top))
    except (OSError, ValueError):
        return False


def _protected_roots(lay: dict[str, str] | None) -> frozenset[str]:
    roots = {*_PROTECTED, DEFAULT_LAYOUT["entry"], DEFAULT_LAYOUT["handoff"]}
    if lay:
        roots |= {lay.get("entry", ""), lay.get("handoff", "")}
    return frozenset(r.casefold() for r in roots if r)


def _protected(rel: str, roots: frozenset[str]) -> bool:
    low = rel.casefold()
    return any(low == r or low.startswith(r + "/") for r in roots)


def _relpath(target: str, start: str) -> str:
    """posixpath.relpath without the current directory: both are repo-relative (target may start with '..')."""
    t = [p for p in target.split("/") if p not in ("", ".")]
    s = [p for p in start.split("/") if p not in ("", ".")]
    i = 0
    while i < min(len(t), len(s)) and t[i] == s[i]:
        i += 1
    return "/".join([".."] * (len(s) - i) + t[i:]) or "."


def _layout(top: Path, layout: dict | None) -> dict[str, str]:
    lay = dict(DEFAULT_LAYOUT)
    given = dict(layout or {})
    for key in DEFAULT_LAYOUT:
        value = given.get(key)
        if isinstance(value, str):
            value = value.strip().replace("\\", "/").strip("/")
            if _safe_rel(value):
                lay[key] = value
    # existing layouts win: a project with AGENTS.md and no CLAUDE.md uses AGENTS.md unless told otherwise
    if (
        "entry" not in given
        and not os.path.lexists(top / "CLAUDE.md")
        and os.path.lexists(top / "AGENTS.md")
    ):
        lay["entry"] = "AGENTS.md"
    return lay


# ---- git -------------------------------------------------------------------------------------------------------------


def _git(top: Path, *args: str, timeout: float = 60):
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = (
        "0"  # a read must not refresh (rewrite) the index: propose is a pure read
    )
    return procutil.run(
        ["git", "-C", str(top), "--literal-pathspecs", *args], timeout=timeout, env=env
    )


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _require_top(top: Path) -> None:
    r = _git(top, "rev-parse", "--show-toplevel")
    if r.returncode != 0 or not r.stdout.strip() or not _same_path(r.stdout.strip(), top):
        raise EngError(
            "the folder is not the top level of a git work tree",
            code="TIDY_NOT_GIT",
            hint="run it from the repository's top level; moves are made with git mv",
        )


def _journal_dir(top: Path) -> Path:
    r = _git(top, "rev-parse", "--git-common-dir")
    if r.returncode != 0 or not r.stdout.strip():
        raise EngError("cannot find the git directory", code="TIDY_NOT_GIT")
    common = Path(r.stdout.strip())
    if not common.is_absolute():
        common = top / common
    return common / "claude-hr-eng" / "tidy"


def _list_files(top: Path) -> tuple[list[str], list[str], set[str], bool]:
    """(files on disk, every listed path, tracked paths, listed by git). Git lists tracked plus untracked and not ignored."""
    r = _git(top, "rev-parse", "--is-inside-work-tree")
    if r.returncode == 0 and r.stdout.strip() == "true":
        ls = _git(top, "ls-files", "-z", "-t", "--cached", "--others", "--exclude-standard")
        if ls.returncode == 0:
            listed: dict[str, bool] = {}
            for entry in ls.stdout.split("\0"):
                if len(entry) < 3 or entry[1] != " ":
                    continue
                tag, rel = entry[0], entry[2:]
                listed[rel] = listed.get(rel, False) or tag != "?"
            raw = sorted(listed)[:MAX_FILES]
            files = [p for p in raw if os.path.lexists(top / p) and not os.path.isdir(top / p)]
            return files, raw, {p for p in raw if listed[p]}, True
    files = _walk(top)
    return files, files, set(), False


def _walk(top: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(top):  # never follows a directory symlink
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        rel_dir = os.path.relpath(dirpath, top).replace(os.sep, "/")
        for name in sorted(filenames):
            if name == ".git":
                continue
            out.append(name if rel_dir == "." else f"{rel_dir}/{name}")
            if len(out) >= MAX_FILES:
                return out
    return out


def _read_bytes(top: Path, rel: str) -> bytes | None:
    """A regular file of at most 1 MB inside the repository (a symlink only when it stays inside), else None."""
    path = top / rel
    try:
        real = os.path.realpath(path)
        if not _within(real, os.path.realpath(top)):
            return None
        st = os.stat(real)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return None
        with open(real, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    return None if len(data) > MAX_FILE_BYTES else data


def _decode(data: bytes | None) -> str | None:
    if data is None or b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# ---- markdown --------------------------------------------------------------------------------------------------------


@dataclass
class _Link:
    line: int
    start: int  # column span of the target text in the line (raw, including angle brackets)
    end: int
    raw: str
    kind: str  # link, image, ref or import
    target: (
        str | None
    )  # repo-relative resolved path ('..'-prefixed when it leaves the repository), None if not relative
    suffix: str  # '#anchor' or '?query' kept verbatim
    angle: bool
    pct: bool  # the path was percent-encoded

    @property
    def outside(self) -> bool:
        return self.target is not None and (self.target == ".." or self.target.startswith("../"))


def _unquote(text: str) -> str:
    if "%" not in text:
        return text
    from urllib.parse import unquote

    return unquote(text)


def _make_link(rel: str, line: int, start: int, raw: str, kind: str) -> _Link:
    angle = kind != "import" and len(raw) >= 2 and raw.startswith("<") and raw.endswith(">")
    body = raw[1:-1] if angle else raw
    cut = min([i for i in (body.find("#"), body.find("?")) if i >= 0], default=len(body))
    path_raw, suffix = body[:cut], body[cut:]
    target: str | None = None
    if path_raw and not _SCHEME.match(path_raw) and not path_raw.startswith(("/", "~", "\\")):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), _unquote(path_raw)))
        if target == ".":
            target = ""
    return _Link(line, start, start + len(raw), raw, kind, target, suffix, angle, "%" in path_raw)


def _scan_inline(
    rel: str, line_no: int, text: str, base: int, out: list[_Link], depth: int
) -> None:
    for m in _INLINE.finditer(text):
        kind = "image" if m.group(1) else "link"
        out.append(_make_link(rel, line_no, base + m.start(3), m.group(3), kind))
        if depth < 2:  # an image inside a link's text: [![alt](a.png)](b.md)
            _scan_inline(rel, line_no, m.group(2), base + m.start(2), out, depth + 1)


def _mask_code_spans(line: str) -> str:
    """Blank out inline code spans (a run of N backticks up to the next run of exactly N), keeping columns. Linear time."""
    if "`" not in line:
        return line
    runs = [(m.start(), m.end()) for m in _TICKS.finditer(line)]
    by_len: dict[int, list[int]] = {}
    for k, (a, b) in enumerate(runs):
        by_len.setdefault(b - a, []).append(k)
    ptr = dict.fromkeys(by_len, 0)
    parts: list[str] = []
    pos = k = 0
    while k < len(runs):
        a, b = runs[k]
        same, p = by_len[b - a], ptr[b - a]
        while p < len(same) and same[p] <= k:
            p += 1
        ptr[b - a] = p
        if p == len(same):  # no closing run of this length: the backticks are literal
            k += 1
            continue
        close = same[p]
        end = runs[close][1]
        parts += [line[pos:a], " " * (end - a)]
        pos, k = end, close + 1
    parts.append(line[pos:])
    return "".join(parts)


def _parse_doc(rel: str, text: str, long_lines: list[int] | None = None) -> list[_Link]:
    """The links of a markdown text. A line longer than MAX_LINE_CHARS is skipped (its number goes to `long_lines`)."""
    links: list[_Link] = []
    fence = ""
    for no, line in enumerate(text.split("\n"), 1):
        if len(line) > MAX_LINE_CHARS:
            if long_lines is not None:
                long_lines.append(no)
            continue
        m = _FENCE.match(line)
        if fence:
            stripped = line.strip()
            if stripped and set(stripped) == {fence[0]} and len(stripped) >= len(fence):
                fence = ""
            continue
        if m:
            fence = m.group(1)
            continue
        masked = _mask_code_spans(line)
        _scan_inline(rel, no, masked, 0, links, 0)
        ref = _REFDEF.match(masked)
        if ref:
            links.append(_make_link(rel, no, ref.start(1), ref.group(1), "ref"))
        for im in _IMPORT.finditer(masked):
            token = im.group(1).rstrip(".,;:!?")
            if token and ("/" in token or "." in token) and not token.startswith(("~", "/")):
                links.append(_make_link(rel, no, im.start(1), token, "import"))
    return links


def _encode(path: str, link: _Link) -> str:
    if link.angle:
        return "<" + path + link.suffix + ">"
    if link.pct or any(c in path for c in " ()<>%"):
        from urllib.parse import quote

        path = quote(path, safe="/-._~!$&'*+,;=:@")
    return path + link.suffix


class _Disk:
    """Exact-case existence checks with a directory listing cache (a case-insensitive OS would say yes to any case)."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self._ls: dict[str, list[str] | None] = {}

    def entries(self, rel_dir: str) -> list[str] | None:
        if rel_dir not in self._ls:
            try:
                self._ls[rel_dir] = (
                    os.listdir(self.top / rel_dir) if rel_dir else os.listdir(self.top)
                )
            except OSError:
                self._ls[rel_dir] = None
        return self._ls[rel_dir]

    def state(self, rel: str) -> str:
        """'exact', 'case' (exists only with another case) or 'missing'."""
        if not rel:
            return "exact"
        result, cur = "exact", ""
        for comp in rel.split("/"):
            entries = self.entries(cur)
            if entries is None:
                return "missing"
            if comp not in entries:
                match = next((e for e in entries if e.casefold() == comp.casefold()), None)
                if match is None:
                    return "missing"
                result, comp = "case", match
            cur = f"{cur}/{comp}" if cur else comp
        return result


# ---- plans -----------------------------------------------------------------------------------------------------------


@dataclass
class _Plan:
    path: str
    initiative: str
    status: str
    date: str
    slug: str
    heading: str
    in_folder: bool


def _front_matter(text: str) -> dict[str, str]:
    lines = text.lstrip("﻿").split("\n", 81)
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    for line in lines[1:81]:
        s = line.strip()
        if s == "---":
            return out
        m = _FM_LINE.match(s)
        if m:
            words = m.group(2).split()
            out[m.group(1).lower()] = words[0].strip("'\"") if words else ""
    return {}


def _heading(text: str) -> str:
    lines = text.lstrip("﻿").split("\n", 300)
    start = 0
    if lines and lines[0].strip() == "---":
        start = next((i + 1 for i in range(1, min(len(lines), 81)) if lines[i].strip() == "---"), 0)
    for line in lines[start:300]:
        if len(line) > MAX_LINE_CHARS:  # the heading pattern backtracks on long runs of spaces
            continue
        m = _HEADING.match(line)
        if m:
            words = [w for w in re.findall(r"[^\W_]+", m.group(1).casefold()) if w != "plan"]
            return " ".join(words)
    return ""


def _slug(name: str) -> str:
    stem = name.rsplit(".", 1)[0] if "." in name else name
    stem = _DATE_PREFIX.sub("", stem, count=1) if _DATE_PREFIX.match(stem) else stem
    low = stem.lower()
    if low.startswith("plan") and len(low) > 4 and low[4] in "-_ ":
        low = low[5:]
    for tail in ("-plan", ".plan", "_plan"):
        if low.endswith(tail):
            low = low[: -len(tail)]
    return low.strip("-_ .")


_PRODUCT_FOLDERS = frozenset(
    {
        "agents",
        "skills",
        "commands",
        "plugins",
        "src",
        "tests",
        "test",
        "node_modules",
        "vendor",
        "data",
        "lib",
    }
)


def _plan_like_name(name: str) -> bool:
    low = name.lower()
    if not low.endswith(".md"):
        return False
    stem = name[:-3]
    if stem.upper().startswith("PLAN") and (len(stem) == 4 or not stem[4].isalpha()):
        return True
    return low.endswith("-plan.md") or low.endswith(".plan.md")


def _plan_place(rel: str, lay: dict[str, str]) -> str:
    """'folder' (a plan in the plans folder), 'elsewhere' (a plan-like file outside it) or '' (not a plan)."""
    name = rel.rsplit("/", 1)[-1]
    if not _is_md(rel) or name.startswith("_"):
        return ""
    plans = lay["plans"]
    if _in_dir(rel, plans):
        sub = rel[len(plans) + 1 :]
        if "/" in sub and sub.split("/", 1)[0].lower() in ("briefs", "archive"):
            return ""
        low = name.lower()
        if low.split(".")[0] in ("readme", "index") or "template" in low:
            return ""
        return "folder"
    folders = [part.lower() for part in rel.split("/")[:-1]]
    if any(part == "archive" for part in folders):
        return ""
    # a file of a tool or a program (an agent called plan-reviewer, a template of a plan) is not somebody's stray plan
    if any(part in _PRODUCT_FOLDERS for part in folders) or "template" in name.lower():
        return ""
    return "elsewhere" if _plan_like_name(name) else ""


def _plan_info(ctx: _Ctx, rel: str, place: str) -> _Plan:
    text = ctx.text(rel) or ""
    fm = _front_matter(text)
    name = rel.rsplit("/", 1)[-1]
    date = fm.get("date", "")
    if not _DATE.fullmatch(date):
        m = _DATE.match(name)
        date = m.group(0) if m else ""
    status = fm.get("status", "").lower()
    return _Plan(
        path=rel,
        initiative=fm.get("initiative", "").lower(),
        status=status if status in PLAN_STATUSES else "",
        date=date,
        slug=_slug(name),
        heading=_heading(text),
        in_folder=place == "folder",
    )


def _why_same(a: _Plan, b: _Plan) -> str:
    """The fixed label when two plans describe one initiative, else ''."""
    if a.initiative and b.initiative:
        return D_DUP_INITIATIVE if a.initiative == b.initiative else ""
    ka, kb = a.initiative or a.slug, b.initiative or b.slug
    if ka and kb and ka == kb:
        return D_DUP_SLUG
    if a.heading and b.heading and a.heading == b.heading:
        return D_DUP_HEADING
    return ""


def _plan_groups(plans: list[_Plan]) -> list[list[_Plan]]:
    parent = list(range(len(plans)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(plans)):
        for j in range(i + 1, len(plans)):
            if _why_same(plans[i], plans[j]):
                parent[find(i)] = find(j)
    groups: dict[int, list[_Plan]] = {}
    for i, plan in enumerate(plans):
        groups.setdefault(find(i), []).append(plan)
    return sorted(
        (sorted(g, key=lambda p: p.path) for g in groups.values()), key=lambda g: g[0].path
    )


def _rank_key(plan: _Plan, anchored: set[str]) -> tuple:
    if plan.date:
        y, m, d = (int(x) for x in plan.date.split("-"))
        newest: tuple = (-y, -m, -d)
    else:
        newest = (1,)
    return (
        plan.path not in anchored,
        _STATUS_RANK.get(plan.status, 1),
        not plan.in_folder,
        newest,
        plan.path,
    )


def _nominate(group: list[_Plan], anchored: set[str]) -> tuple[_Plan, list[_Plan], str]:
    ranked = sorted(group, key=lambda p: _rank_key(p, anchored))
    best = ranked[0]
    if len(ranked) == 1:
        return best, [], "the only plan"
    second = ranked[1]
    kb, ks = _rank_key(best, anchored), _rank_key(second, anchored)
    if kb[0] != ks[0]:
        reason = "linked from the entry file"
    elif kb[1] != ks[1]:
        reason = f"status {best.status or 'unset'} ranks above {second.status or 'unset'}"
    elif kb[2] != ks[2]:
        reason = "in the plans folder"
    elif kb[3] != ks[3]:
        reason = f"newest date {best.date}"
    else:
        reason = "first by path (nothing else tells them apart)"
    return best, ranked[1:], reason


# ---- the project as read once ----------------------------------------------------------------------------------------


class _Ctx:
    def __init__(self, top: Path, lay: dict[str, str]) -> None:
        self.top = top
        self.lay = lay
        self.files, self.listed, self.tracked, self.git = _list_files(top)
        self.fileset = set(self.files)
        self.disk = _Disk(top)
        self._texts: dict[str, str | None] = {}
        self.docs: dict[str, list[_Link]] = {}
        self.long: set[str] = set()  # markdown files with a line too long to parse
        for rel in self.files:
            if _is_md(rel):
                text = self.text(rel)
                if text is not None:
                    skipped: list[int] = []
                    self.docs[rel] = _parse_doc(rel, text, skipped)
                    if skipped:
                        self.long.add(rel)
        self._plans: list[_Plan] | None = None

    def text(self, rel: str) -> str | None:
        if rel not in self._texts:
            self._texts[rel] = _decode(_read_bytes(self.top, rel))
        return self._texts[rel]

    def plans(self) -> list[_Plan]:
        if self._plans is None:
            self._plans = []
            for rel in self.docs:
                place = _plan_place(rel, self.lay)
                if place:
                    self._plans.append(_plan_info(self, rel, place))
        return self._plans

    def handoff(self) -> str:
        return f"{self.lay['handoff']}/CURRENT.md"

    def anchored(self) -> set[str]:
        """Paths linked (or @imported) directly from the entry file. The generated handoff does not count: it repeats the
        previous answer, so a plan that a newer one replaced would stay authoritative for ever (plan.authoritative_plan)."""
        out: set[str] = set()
        for link in self.docs.get(self.lay["entry"], ()):
            if link.target:
                out.add(link.target)
        return out


# ---- audit -----------------------------------------------------------------------------------------------------------


def audit(
    top: str | Path,
    layout: dict | None = None,
    *,
    changed_only: bool = False,
    entry_hops: int = 2,
) -> list[Finding]:
    """Everything untidy in the project at `top`, sorted by kind and path. Hook-safe: never raises.

    `changed_only` keeps the findings about files changed against HEAD or untracked (and links into deleted paths), for
    review time; outside git there is no such set and every finding is kept.
    """
    found: list[Finding] = []
    try:
        root = Path(top)
        if not root.is_dir():
            return []
        ctx = _Ctx(root, _layout(root, layout))
        _audit_into(ctx, found, max(0, int(entry_hops)))
        result = _sorted(found)
        if changed_only:
            changed = _changed(ctx)
            if changed is not None:
                result = [
                    f for f in result if f.path in changed or any(r in changed for r in f.related)
                ]
        return result
    except Exception:  # noqa: BLE001 - a hook calls this: report what was found, never fail
        return [] if changed_only else _sorted(found)


def _sorted(found: list[Finding]) -> list[Finding]:
    order = {k: i for i, k in enumerate(FINDING_KINDS)}
    out, per_kind = [], {}
    for f in sorted(set(found), key=lambda f: (order.get(f.kind, 99), f.path, f.related, f.detail)):
        per_kind[f.kind] = per_kind.get(f.kind, 0) + 1
        if per_kind[f.kind] <= MAX_FINDINGS_PER_KIND:
            out.append(f)
    return out


def _changed(ctx: _Ctx) -> set[str] | None:
    if not ctx.git:
        return None
    diff = _git(ctx.top, "diff", "--name-only", "-z", "--no-renames", "HEAD")
    if diff.returncode != 0:  # no HEAD yet: everything is new
        return None
    other = _git(ctx.top, "ls-files", "-z", "--others", "--exclude-standard")
    paths = {p for p in diff.stdout.split("\0") if p}
    if other.returncode == 0:
        paths |= {p for p in other.stdout.split("\0") if p}
    return paths


def _audit_into(ctx: _Ctx, out: list[Finding], hops: int) -> None:
    lay = ctx.lay
    anchored = ctx.anchored()
    groups = _plan_groups(ctx.plans())
    for group in groups:
        if len(group) < 2:
            continue
        best, dups, _reason = _nominate(group, anchored)
        for dup in dups:
            others = tuple(_label(p.path) for p in group if p.path not in (best.path, dup.path))
            out.append(
                Finding(
                    "duplicate-plan",
                    _label(dup.path),
                    _why_same(dup, best) or D_DUP_HEADING,
                    f"keep {_label(best.path)}; move this one to {lay['plans']}/archive/ (eng tidy plan)",
                    (_label(best.path), *others),
                )
            )
    _audit_outputs(ctx, out)
    _audit_links(ctx, out)
    _audit_orphans(ctx, out)
    _audit_entry(ctx, out, groups, anchored, hops)
    _audit_case(ctx, out)
    _audit_linked_folders(ctx, out)
    for rel in ctx.long:
        out.append(
            Finding(
                "line-too-long",
                _label(rel),
                D_LONG_LINE,
                "wrap the long line; links on it are not checked or rewritten",
            )
        )


def _audit_linked_folders(ctx: _Ctx, out: list[Finding]) -> None:
    lay = ctx.lay
    for folder in (
        *(lay[k] for k in ("plans", "decisions", "handoff", "lessons")),
        f"{lay['plans']}/archive",
    ):
        cur, parts = ctx.top, []
        for part in folder.split("/"):
            cur = cur / part
            parts.append(part)
            try:
                st = os.lstat(cur)
            except OSError:
                break
            if _st_is_link(st):
                out.append(
                    Finding(
                        "linked-folder",
                        _label("/".join(parts)),
                        D_LINKED_FOLDER,
                        "replace the link with a real folder; files are never moved through it",
                    )
                )
                break


def _audit_outputs(ctx: _Ctx, out: list[Finding]) -> None:
    for rel in ctx.files:
        parts = rel.split("/")
        hit = next((i for i, p in enumerate(parts[:-1]) if p.lower() in _OUTPUT_DIRS), None)
        tracked = rel in ctx.tracked
        if hit is not None:
            prefix = "/".join(parts[: hit + 1])
            untrack = f" and run: git rm -r --cached -- {_label(prefix)}" if tracked else ""
            out.append(
                Finding(
                    "misplaced-output",
                    _label(rel),
                    D_OUTPUT_DIR,
                    f"add '/{_label(prefix)}/' to .gitignore{untrack}",
                    (_label(prefix) + "/",),
                )
            )
        elif rel.lower().endswith(_OUTPUT_SUFFIXES):
            ext = "." + rel.rsplit(".", 1)[-1].lower()
            untrack = f" and run: git rm --cached -- {_label(rel)}" if tracked else ""
            out.append(
                Finding(
                    "misplaced-output",
                    _label(rel),
                    D_OUTPUT_FILE,
                    f"add '*{ext}' to .gitignore or move it out of the repository{untrack}",
                )
            )
        elif _plan_place(rel, ctx.lay) == "elsewhere":
            out.append(
                Finding(
                    "misplaced-output",
                    _label(rel),
                    D_PLAN_ELSEWHERE,
                    f"move it to {ctx.lay['plans']}/ or archive it (eng tidy plan)",
                )
            )


def _audit_links(ctx: _Ctx, out: list[Finding]) -> None:
    for rel, links in ctx.docs.items():
        for link in links:
            if link.target is None or link.outside:
                continue
            state = ctx.disk.state(link.target)
            if state == "exact":
                continue
            if link.kind == "import":
                detail = D_IMPORT_CASE if state == "case" else D_IMPORT_MISSING
            else:
                detail = D_LINK_CASE if state == "case" else D_LINK_MISSING
            out.append(
                Finding(
                    "broken-link",
                    _label(rel),
                    f"{detail} (line {link.line})",
                    "fix the link to the file's exact path, or restore the file",
                    (_label(link.target),),
                )
            )


def _audit_orphans(ctx: _Ctx, out: list[Finding]) -> None:
    inbound: dict[str, int] = {}
    for rel, links in ctx.docs.items():
        for link in links:
            if link.target and link.target != rel:
                inbound[link.target] = inbound.get(link.target, 0) + 1
    homes = [ctx.lay[k] for k in ("plans", "decisions", "handoff", "lessons")]
    for rel in ctx.docs:
        if not rel.startswith("docs/") or inbound.get(rel):
            continue
        name = rel.rsplit("/", 1)[-1].lower()
        if name.startswith("_") or "template" in name or name.split(".")[0] in ("readme", "index"):
            continue
        if any(_in_dir(rel, h) for h in homes) or _plan_place(rel, ctx.lay):
            continue
        out.append(
            Finding(
                "orphan-doc",
                _label(rel),
                D_ORPHAN,
                "link it from an index or the entry file, or archive it (never moved automatically)",
            )
        )


def _audit_entry(
    ctx: _Ctx, out: list[Finding], groups: list[list[_Plan]], anchored: set[str], hops: int
) -> None:
    entry = ctx.lay["entry"]
    data = _read_bytes(ctx.top, entry) if entry in ctx.fileset else None
    if data is not None:
        lines = data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)
        if lines > ENTRY_MAX_LINES or len(data) > ENTRY_MAX_BYTES:
            out.append(
                Finding(
                    "root-instructions-long",
                    _label(entry),
                    D_ENTRY_LONG,
                    "move detail into linked documents and keep the entry file a short index",
                )
            )
    targets: list[str] = []
    if ctx.handoff() in ctx.docs:
        targets.append(ctx.handoff())
    for group in groups:
        best = _nominate(group, anchored)[0]
        if best.in_folder and best.status in _ACTIVE_STATUSES:
            targets.append(best.path)
    if not targets:
        return
    if entry not in ctx.docs:
        out.append(
            Finding(
                "entry-unreachable",
                _label(entry),
                D_ENTRY_MISSING,
                "create the entry file with a link to the handoff (eng enroll)",
                tuple(_label(t) for t in targets),
            )
        )
        return
    dist = {entry: 0}
    queue = [entry]
    while queue:
        node = queue.pop(0)
        for link in ctx.docs.get(node, ()):
            nxt = link.target
            if link.kind != "image" and nxt in ctx.docs and nxt not in dist:
                dist[nxt] = dist[node] + 1
                queue.append(nxt)
    for target in targets:
        d = dist.get(target)
        if d is not None and d <= hops:
            continue
        detail = D_UNREACHABLE if d is None else f"{D_TOO_FAR} ({d} > {hops})"
        out.append(
            Finding(
                "entry-unreachable",
                _label(target),
                detail,
                f"link it from {_label(entry)} or from the handoff",
                (_label(entry),),
            )
        )


def _audit_case(ctx: _Ctx, out: list[Finding]) -> None:
    seen: dict[str, set[str]] = {}
    for rel in ctx.listed:
        parts = rel.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            seen.setdefault(p.casefold(), set()).add(p)
    for spellings in seen.values():
        if len(spellings) > 1:
            first, *rest = sorted(spellings)
            out.append(
                Finding(
                    "case-collision",
                    _label(first),
                    D_CASE,
                    "rename one; a case-insensitive file system (Windows, macOS) keeps only one of them",
                    tuple(_label(r) for r in rest),
                )
            )


# ---- authoritative plan ----------------------------------------------------------------------------------------------


def nominate_authoritative(top: str | Path, layout: dict | None = None) -> dict:
    """{"authoritative": relpath or None, "duplicates": [...], "reason": str, "groups": [...]} for the project's plans.

    Among duplicates: linked from the entry file first, then status in-progress or approved over draft over
    done or abandoned, then inside the plans folder, then the newest date. With several duplicate groups the answer is the
    group whose winner is linked from the entry file (else the first by path); every group is in "groups".
    With no duplicates the best-ranked plan is returned with no duplicates. Never raises.
    """
    empty: dict[str, Any] = {"authoritative": None, "duplicates": [], "reason": "", "groups": []}
    try:
        root = Path(top)
        if not root.is_dir():
            return {**empty, "reason": "no such folder"}
        ctx = _Ctx(root, _layout(root, layout))
        plans = ctx.plans()
        if not plans:
            return {**empty, "reason": "no plan found"}
        anchored = ctx.anchored()
        groups = []
        for group in _plan_groups(plans):
            if len(group) > 1:
                best, dups, reason = _nominate(group, anchored)
                groups.append(
                    {
                        "authoritative": best.path,
                        "duplicates": [d.path for d in dups],
                        "reason": reason,
                        "linked": best.path in anchored,
                    }
                )
        if groups:
            pick = next((g for g in groups if g["linked"]), groups[0])
            return {
                "authoritative": pick["authoritative"],
                "duplicates": pick["duplicates"],
                "reason": pick["reason"],
                "groups": [{k: v for k, v in g.items() if k != "linked"} for g in groups],
            }
        best, _rest, reason = _nominate(plans, anchored)
        why = "the only plan" if len(plans) == 1 else f"no duplicate plans; {reason}"
        return {"authoritative": best.path, "duplicates": [], "reason": why, "groups": []}
    except Exception:  # noqa: BLE001 - read-only verb that skills may call: never fail
        return {**empty, "reason": "could not read the project"}


# ---- the move map ----------------------------------------------------------------------------------------------------


@dataclass
class _Edit:
    file: str
    line: int
    start: int
    end: int
    old: str
    new: str


def _boundary_ok(line: str, idx: int, length: int) -> bool:
    before = line[idx - 1] if idx > 0 else ""
    after = line[idx + length] if idx + length < len(line) else ""
    return not (before and _PATH_CHAR.match(before)) and not (after and _PATH_CHAR.match(after))


def _rewrite_of(rel: str, new_rel: str, link: _Link, moves: dict[str, str]) -> str | None:
    """What the link's raw text becomes after the moves (an @import: its new path), or None when it stays."""
    if link.target is None:
        return None
    t_new = moves.get(link.target, link.target)
    if t_new == link.target and new_rel == rel:
        return None
    path = _relpath(t_new, posixpath.dirname(new_rel))
    if path == "." and t_new and t_new == new_rel:
        path = new_rel.rsplit("/", 1)[-1]
    if link.kind == "import":
        return None if path == link.raw else path
    new_raw = _encode(path, link)
    return None if new_raw == link.raw else new_raw


def _apply_edits(text: str, edits: Iterable[_Edit]) -> str:
    lines = text.split("\n")
    for e in sorted(edits, key=lambda e: (e.line, e.start), reverse=True):
        line = lines[e.line - 1]
        if line[e.start : e.end] != e.old:
            raise _StepError("a link moved inside its line")
        lines[e.line - 1] = line[: e.start] + e.new + line[e.end :]
    return "\n".join(lines)


def _forward_text(rel: str, text: str, moves: dict[str, str]) -> str:
    """The text apply_map writes for the markdown file `rel` (its path before the moves) given these moves."""
    new_rel = moves.get(rel, rel)
    edits = []
    for link in _parse_doc(rel, text):
        if link.kind == "import":
            continue
        new_raw = _rewrite_of(rel, new_rel, link, moves)
        if new_raw is not None:
            edits.append(_Edit(rel, link.line, link.start, link.end, link.raw, new_raw))
    return _apply_edits(text, edits)


def _references(ctx: _Ctx, moves: dict[str, str]) -> tuple[dict[str, list[Reference]], list[_Edit]]:
    """References per move source, and the exact edits for the automatic ones (computed from the current files)."""
    per: dict[str, list[Reference]] = {s: [] for s in moves}
    edits: list[_Edit] = []
    spans: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for rel, links in ctx.docs.items():
        new_rel = moves.get(rel, rel)
        by_line = spans.setdefault(rel, {})
        writable: bool | None = None
        for link in links:
            by_line.setdefault(link.line, []).append((link.start, link.end))
            new_raw = _rewrite_of(rel, new_rel, link, moves)
            if new_raw is None:
                continue
            owner = link.target if link.target in moves else rel
            if link.kind == "import":
                per[owner].append(Reference(rel, link.line, "@" + link.raw, "@" + new_raw, False))
                continue
            if writable is None:
                writable = _link_free(ctx.top, rel)
            if not writable:
                # never written through a link: the link's target file is edited on its own path, or by a person
                per[owner].append(Reference(rel, link.line, link.raw, new_raw, False))
                continue
            per[owner].append(Reference(rel, link.line, link.raw, new_raw, True))
            edits.append(_Edit(rel, link.line, link.start, link.end, link.raw, new_raw))
    for rel in ctx.files:
        text = ctx.text(rel)
        if text is None:
            continue
        hits = [s for s in moves if s in text]
        if not hits:
            continue
        taken = spans.get(rel, {})
        for no, line in enumerate(text.split("\n"), 1):
            if (
                len(line) > MAX_LINE_CHARS
            ):  # not scanned word by word: one plain substring test per move
                for src in hits:
                    if src in line:
                        per[src].append(Reference(rel, no, src, moves[src], False))
                continue
            for src in hits:
                idx = line.find(src)
                while idx >= 0:
                    inside = any(a < idx + len(src) and idx < b for a, b in taken.get(no, ()))
                    if not inside and _boundary_ok(line, idx, len(src)):
                        per[src].append(Reference(rel, no, src, moves[src], False))
                        break
                    idx = line.find(src, idx + 1)
    for refs in per.values():
        refs.sort(key=lambda r: (r.file, r.line, r.old, r.new, r.auto))
    return per, edits


def _collision(top: Path, src: str, dst: str, moves: dict[str, str]) -> str:
    if not _safe_rel(dst):
        return "outside-repo"
    if dst == src:
        return "exists"
    if any(d.casefold() == dst.casefold() for s, d in moves.items() if s != src):
        return "exists"
    if any(s.casefold() == dst.casefold() for s in moves if s != src):
        return "exists"  # a chain: this destination is another move's source
    if not _link_free(top, dst):
        return "outside-repo"  # through a symbolic link or junction: it may land outside, and is never followed
    cur, prefix = top, []
    parts = dst.split("/")
    for i, comp in enumerate(parts):
        if not cur.is_dir():
            return "exists" if os.path.lexists(cur) else ""
        try:
            entries = os.listdir(cur)
        except OSError:
            return ""
        if comp in entries:
            prefix.append(comp)
            cur = cur / comp
            continue
        match = next((e for e in entries if e.casefold() == comp.casefold()), None)
        if match is None:
            return ""
        if i == len(parts) - 1 and "/".join([*prefix, match]) == src:
            return ""  # a case-only rename of the file itself
        return "case"
    return "exists"


def map_sha256(moves: Iterable[Move] | MoveMap) -> str:
    """The canonical hash a reviewer approves. Given a MoveMap: everything in it but the hash itself (id, created, moves
    with their references, findings and notes), so no part of the map can change after approval. Given moves only: the
    hash of the moves and their references (the map id is built from it)."""
    if isinstance(moves, MoveMap):
        body: Any = moves.to_dict()
        body.pop("sha256", None)
    else:
        body = [m.to_dict() for m in moves]
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha(canon.encode("utf-8"))


def _build_map(
    ctx: _Ctx,
    triples: list[tuple[str, str, str]],
    findings: list[Finding],
    notes: list[str],
) -> MoveMap:
    moves_d = {s: d for s, d, _ in triples}
    per, _edits = _references(ctx, moves_d)
    moves = [
        Move(s, d, why, per.get(s, []), _collision(ctx.top, s, d, moves_d))
        for s, d, why in sorted(triples)
    ]
    now = time.gmtime()
    mm = MoveMap(
        id=time.strftime("%Y%m%d-%H%M%S", now) + "-" + map_sha256(moves)[:8],
        created=time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
        moves=moves,
        findings=list(findings),
        notes=notes,
        sha256="",
    )
    mm.sha256 = map_sha256(mm)
    return mm


def propose(top: str | Path, findings: Iterable[Finding], layout: dict | None = None) -> MoveMap:
    """A move map for `findings` (normally `audit(top)`). A pure read: no file, index or journal changes."""
    root = Path(top)
    lay = _layout(root, layout)
    ctx = _Ctx(root, lay)
    findings = list(findings)
    plans = lay["plans"]
    triples: list[tuple[str, str, str]] = []
    taken: set[str] = set()
    notes: list[str] = []
    for f in findings:
        if f.kind == "duplicate-plan" and f.path not in taken and f.path in ctx.fileset:
            auth = f.related[0] if f.related else ""
            name = f.path.rsplit("/", 1)[-1]
            triples.append(
                (f.path, f"{plans}/archive/{name}", f"duplicate plan, superseded by {auth}")
            )
            taken.add(f.path)
            notes.append(f"superseded: {f.path} by {auth} (archived, not deleted)")
    ignore: dict[str, list[str]] = {}
    for f in findings:
        if f.kind == "misplaced-output" and f.detail == D_PLAN_ELSEWHERE:
            if f.path not in taken and f.path in ctx.fileset:
                name = f.path.rsplit("/", 1)[-1]
                triples.append((f.path, f"{plans}/{name}", "plan outside the plans folder"))
                taken.add(f.path)
        elif f.kind == "misplaced-output":
            line = f.suggestion.split("'")[1] if f.suggestion.count("'") >= 2 else f.path
            ignore.setdefault(line, []).append(f.path)
    for line, paths in sorted(ignore.items()):
        tracked = [p for p in paths if p in ctx.tracked]
        untrack = (
            f"; untrack {len(tracked)} committed file(s) with git rm --cached" if tracked else ""
        )
        notes.append(f"ignore: add '{line}' to .gitignore ({len(paths)} file(s)){untrack}")
    for f in findings:
        if f.kind == "orphan-doc":
            notes.append(f"orphan (listed, never moved automatically): {f.path}")
        elif f.kind == "broken-link":
            target = f.related[0] if f.related else ""
            notes.append(f"check by hand: {f.path} links to {target}, {f.detail}")
        elif f.kind == "root-instructions-long":
            notes.append(f"shorten {f.path}: {f.detail}")
        elif f.kind == "entry-unreachable":
            notes.append(f"reachability: {f.path}: {f.detail}")
        elif f.kind == "case-collision":
            notes.append(f"case collision: {f.path} and {', '.join(f.related)}")
    roots = _protected_roots(lay)
    kept: list[tuple[str, str, str]] = []
    for src, dst, why in triples:
        if _protected(src, roots) or _protected(dst, roots):
            notes.append(f"not moved (protected path): {src} -> {dst}")
        elif not (_link_free(root, src) and _link_free(root, dst)):
            notes.append(
                f"not moved (the path goes through a symbolic link or junction): {src} -> {dst}"
            )
        else:
            kept.append((src, dst, why))
    return _build_map(ctx, kept, findings, notes)


def map_for(
    top: str | Path,
    pairs: Iterable[tuple[str, str]],
    *,
    reason: str = "requested move",
    layout: dict | None = None,
) -> MoveMap:
    """A move map for moves a person asked for (source, destination), with their references and collisions.
    Raises EngError(TIDY_PROTECTED_PATH) when a source or destination is a protected path."""
    root = Path(top)
    lay = _layout(root, layout)
    pairs = list(pairs)
    roots = _protected_roots(lay)
    for s, d in pairs:
        for p in (s, d):
            if isinstance(p, str) and _protected(p, roots):
                raise _protected_error(p)
    ctx = _Ctx(root, lay)
    return _build_map(ctx, [(s, d, reason) for s, d in pairs], [], [])


def _protected_error(rel: str) -> EngError:
    return EngError(
        f"{_label(rel)} is a protected path: tidy never moves .claude/, .github/, the entry file, the handoff or CODEOWNERS",
        code="TIDY_PROTECTED_PATH",
        hint="move it by hand, in a change a person reviews",
    )


def _cell(text: str) -> str:
    return _CTRL.sub(" ", str(text)).replace("|", "\\|")


def render_map(mm: MoveMap) -> str:
    """The map as a table a person can review before approving its sha256."""
    lines = [
        f"Move map {mm.id} (created {mm.created})",
        "",
        "| # | Source | Destination | Why | Links updated | Check by hand | Collision |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, m in enumerate(mm.moves, 1):
        auto = sum(1 for r in m.references if r.auto)
        manual = len(m.references) - auto
        lines.append(
            f"| {i} | {_cell(m.source)} | {_cell(m.destination)} | {_cell(m.reason)} | {auto} | {manual} | "
            f"{_cell(m.collision) or 'none'} |"
        )
    if not mm.moves:
        lines.append("| - | (no move) | | | 0 | 0 | none |")
    manual = [(m, r) for m in mm.moves for r in m.references if not r.auto]
    if manual:
        lines += ["", "References to check by hand:"]
        lines += [
            f"- {_cell(r.file)}:{r.line}: {_cell(r.old)} -> {_cell(r.new)}" for _m, r in manual
        ]
    if mm.notes:
        lines += ["", "Notes:"] + [f"- {_cell(n)}" for n in mm.notes]
    if mm.findings:  # covered by the hash too, so they are shown
        lines += ["", "Findings:"]
        lines += [
            f"- {_cell(f.kind)} {_cell(f.path)}: {_cell(f.detail)}"
            + (f" ({_cell(', '.join(f.related))})" if f.related else "")
            for f in mm.findings
        ]
    blocked = [m for m in mm.moves if m.collision]
    lines += ["", f"sha256: {mm.sha256}"]
    if blocked:
        lines.append(f"{len(blocked)} move(s) collide: resolve them before applying.")
    elif mm.moves:
        lines.append(f"Approve with: claude-hr-ctl eng tidy apply FILE --approve {mm.sha256}")
    return "\n".join(lines) + "\n"


def save_map(mm: MoveMap, path: str | Path) -> None:
    """JSON with sorted keys, LF line endings and a final newline."""
    text = json.dumps(mm.to_dict(), sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # "x": an existing file, a dangling link included, is never opened (a map is never overwritten)
    with open(target, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _invalid(why: str) -> EngError:
    return EngError(f"the move map is not valid: {why}", code="TIDY_MAP_INVALID")


def _str(d: dict, key: str) -> str:
    value = d.get(key)
    if not isinstance(value, str):
        raise _invalid(f"{key} must be a string")
    return value


def load_map(path: str | Path) -> MoveMap:
    """Read a map written by save_map. Raises EngError(TIDY_MAP_INVALID) on anything malformed."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _invalid(type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise _invalid("not an object")
    moves, findings = [], []
    for m in data.get("moves") or []:
        if not isinstance(m, dict) or not isinstance(m.get("references", []), list):
            raise _invalid("a move is malformed")
        refs = []
        for r in m.get("references", []):
            if not isinstance(r, dict) or not isinstance(r.get("line"), int):
                raise _invalid("a reference is malformed")
            refs.append(
                Reference(
                    _str(r, "file"), r["line"], _str(r, "old"), _str(r, "new"), bool(r.get("auto"))
                )
            )
        collision = m.get("collision", "")
        if collision not in COLLISIONS:
            raise _invalid("unknown collision")
        moves.append(
            Move(_str(m, "source"), _str(m, "destination"), _str(m, "reason"), refs, collision)
        )
    for f in data.get("findings") or []:
        if not isinstance(f, dict) or not isinstance(f.get("related", []), list):
            raise _invalid("a finding is malformed")
        related = tuple(str(x) for x in f.get("related", []))
        findings.append(
            Finding(
                _str(f, "kind"), _str(f, "path"), _str(f, "detail"), _str(f, "suggestion"), related
            )
        )
    notes = data.get("notes") or []
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise _invalid("notes must be strings")
    return MoveMap(
        _str(data, "id"), _str(data, "created"), moves, findings, notes, _str(data, "sha256")
    )


# ---- apply and undo --------------------------------------------------------------------------------------------------


def _check_id(map_id: object) -> str:
    if not isinstance(map_id, str) or not _MAP_ID.match(map_id) or ".." in map_id:
        raise EngError(
            "not a move map id",
            code="TIDY_MAP_INVALID",
            hint="ids look like 20261213-101500-1a2b3c4d",
        )
    return map_id


def _write_journal(path: Path, journal: dict) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(journal, sort_keys=True, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _read_journal(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise EngError(
            "no journal for this move map",
            code="TIDY_NO_JOURNAL",
            hint="was it applied in this clone?",
        ) from None
    except (OSError, ValueError) as exc:
        raise EngError("the journal cannot be read", code="TIDY_NO_JOURNAL") from exc
    if not isinstance(data, dict):
        raise EngError("the journal cannot be read", code="TIDY_NO_JOURNAL")
    return data


class _StepError(Exception):
    pass


def _guard(top: Path, rel: str) -> None:
    """Right before a step: no component of the path is a symbolic link or junction and it resolves inside the repo."""
    if not rel:
        return
    if not _safe_rel(rel) or not _link_free(top, rel):
        raise _StepError("a path goes through a symbolic link or junction")


def _write_in_repo(top: Path, rel: str, data: bytes) -> None:
    """Overwrite an existing regular file inside the repository, never through a symbolic link or junction (never creates)."""
    _guard(top, rel)
    path = top / rel
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise _StepError("not a regular file")
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "wb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _StepError("not a regular file")
        handle.write(data)


def _tracked(top: Path, rel: str) -> bool:
    return _git(top, "ls-files", "--error-unmatch", "--", rel).returncode == 0


def _git_mv(top: Path, src: str, dst: str) -> None:
    r = _git(top, "mv", "--", src, dst)
    if r.returncode != 0:
        raise _StepError("git mv failed")


def _mv(top: Path, src: str, dst: str) -> None:
    _guard(top, src)
    _guard(top, dst)
    if src != dst and src.casefold() == dst.casefold():
        # a case-only rename: a case-insensitive file system sees one name, so go through a temporary one
        tmp = src + ".claude-hr-tidy"
        if os.path.lexists(top / tmp):
            raise _StepError("temporary name in use")
        _git_mv(top, src, tmp)
        try:
            _git_mv(top, tmp, dst)
        except _StepError:
            _git_mv(top, tmp, src)
            raise
    else:
        _git_mv(top, src, dst)


def _exact_exists(top: Path, rel: str) -> bool:
    """The path exists with exactly this case (os.path.exists ignores case on Windows and macOS)."""
    return _Disk(top).state(rel) == "exact"


def _file_sha(top: Path, rel: str) -> str:
    try:
        with open(top / rel, "rb") as handle:
            return _sha(handle.read())
    except OSError:
        return ""


def _reverse(top: Path, journal: dict) -> list[str]:
    """Restore every written file's bytes, undo every move in reverse, drop the folders apply created. Returns problems."""
    import base64

    problems: list[str] = []
    for rel, info in sorted(journal.get("rewrites", {}).items()):
        if info.get("written"):
            try:
                _write_in_repo(top, rel, base64.b64decode(info["before"], validate=True))
            except (_StepError, OSError, ValueError, KeyError, TypeError):
                problems.append(f"restore {rel}")
    for step in reversed(journal.get("done", [])):
        try:
            src, dst = step["source"], step["destination"]
            if step.get("pending"):
                # it may or may not have happened: reverse only what is on disk
                tmp = src + ".claude-hr-tidy"
                if os.path.lexists(top / tmp):
                    _guard(top, tmp)
                    _git_mv(top, tmp, src)
                    continue
                if not _exact_exists(top, dst) or (
                    src.casefold() != dst.casefold() and os.path.lexists(top / src)
                ):
                    continue
            if not _tracked(top, dst):
                raise _StepError("the moved file is not tracked")
            if src.casefold() != dst.casefold() and os.path.lexists(top / src):
                raise _StepError("the source path is taken again")
            _mv(top, dst, src)
        except (_StepError, KeyError):
            problems.append(f"move back {step.get('destination')}")
    for folder in reversed(journal.get("created_dirs", [])):
        try:
            if _link_free(top, folder):
                os.rmdir(top / folder)
        except OSError:
            pass  # not empty (someone put a file there) or already gone
    return problems


def _preflight(
    top: Path, mm: MoveMap, lay: dict[str, str] | None = None
) -> tuple[dict[str, str], list[_Edit]]:
    moves: dict[str, str] = {}
    roots = _protected_roots(lay)
    for m in mm.moves:
        if not _safe_rel(m.source):
            raise EngError(f"unsafe source path {_label(m.source)}", code="TIDY_UNSAFE_PATH")
        if not _safe_rel(m.destination):
            raise EngError(
                f"destination {_label(m.destination)} is outside the repository",
                code="TIDY_DEST_OUTSIDE",
            )
        for p in (m.source, m.destination):
            if _protected(p, roots):
                raise _protected_error(p)
        if not _link_free(top, m.source):
            raise EngError(
                f"{_label(m.source)} is reached through a symbolic link or junction",
                code="TIDY_UNSAFE_PATH",
            )
        if not _link_free(top, m.destination):
            raise EngError(
                f"{_label(m.destination)} goes through a symbolic link or junction",
                code="TIDY_DEST_OUTSIDE",
            )
        if m.source in moves:
            raise EngError(f"{_label(m.source)} moves twice", code="TIDY_MAP_INVALID")
        moves[m.source] = m.destination
    for m in mm.moves:
        src, dst = m.source, m.destination
        try:
            regular = stat.S_ISREG(os.lstat(top / src).st_mode)
        except OSError:
            regular = False
        if not regular:
            raise EngError(f"{_label(src)} is not a regular file here", code="TIDY_SOURCE_MISSING")
        if _git(top, "ls-files", "--error-unmatch", "--", src).returncode != 0:
            raise EngError(
                f"{_label(src)} is not tracked by git",
                code="TIDY_SOURCE_UNTRACKED",
                hint="git add it first",
            )
        if _git(top, "diff", "--quiet", "--", src).returncode != 0:
            raise EngError(
                f"{_label(src)} has uncommitted changes",
                code="TIDY_SOURCE_DIRTY",
                hint="commit or stage them first",
            )
        collision = _collision(top, src, dst, moves) or m.collision
        if collision == "outside-repo":
            raise EngError(f"{_label(dst)} is outside the repository", code="TIDY_DEST_OUTSIDE")
        if collision == "case":
            raise EngError(
                f"{_label(dst)} differs only by case from an existing path",
                code="TIDY_DEST_CASE",
                hint="choose another destination",
            )
        if collision:
            raise EngError(
                f"{_label(dst)} already exists",
                code="TIDY_DEST_EXISTS",
                hint="choose another destination",
            )
    ctx = _Ctx(top, dict(DEFAULT_LAYOUT))
    _per, edits = _references(ctx, moves)
    fresh = sorted((e.file, e.line, e.old, e.new) for e in edits)
    approved = sorted(
        (r.file, r.line, r.old, r.new) for m in mm.moves for r in m.references if r.auto
    )
    if fresh != approved:
        raise EngError(
            "the files changed since the map was made: its links are not the ones found now",
            code="TIDY_MAP_STALE",
            hint="make the map again (eng tidy plan) and review it",
        )
    return moves, edits


def apply_map(
    top: str | Path,
    mm: MoveMap,
    *,
    approved_sha256: str,
    verify: Callable[[], tuple[bool, str]] | None = None,
    layout: dict | None = None,
) -> ApplyReport:
    """Apply an approved move map: every move with git mv, then every automatic link rewrite, then `verify()` once.

    Refuses (EngError) before changing anything when the approved hash is wrong, the folder is not a git work tree's top
    level, a source is missing, untracked or modified in the work tree, a destination exists or collides (also only by case),
    or the links found now differ from the approved ones. When a step fails, verify returns (False, note) or verify raises,
    every move and rewrite is rolled back from the journal: a step failure raises TIDY_APPLY_FAILED, a failed verify returns
    a report with verify_ok False and rolled_back True. `approved_sha256` must be `map_sha256(mm)`: any edit to the map's
    id, moves, notes or findings after approval is refused. A move touching a protected path (`.claude/`, `.github/`, the
    entry file or the handoff folder of `layout`, CODEOWNERS) or going through a symbolic link or junction is refused.
    """
    root = Path(top)
    given = (approved_sha256 or "").strip().lower()
    if not _SHA.match(given) or given != mm.sha256 or map_sha256(mm) != mm.sha256:
        raise EngError(
            "the approved sha256 does not match this move map",
            code="TIDY_SHA_MISMATCH",
            hint="review the map (eng tidy plan) and approve the sha256 it prints",
        )
    map_id = _check_id(mm.id)
    _require_top(root)
    jpath = _journal_dir(root) / f"{map_id}.json"
    if jpath.exists():
        state = _read_journal(jpath).get("state")
        if state != "rolled_back":
            raise EngError(
                f"this move map was already applied (journal state {state})",
                code="TIDY_ALREADY_APPLIED",
                hint=f"undo it with eng tidy undo {map_id}, or make a new map",
            )
    if not mm.moves:
        raise EngError("the move map has no move", code="TIDY_EMPTY")
    moves, edits = _preflight(root, mm, _layout(root, layout))

    import base64

    by_file: dict[str, list[_Edit]] = {}
    for e in edits:
        by_file.setdefault(e.file, []).append(e)
    journal: dict[str, Any] = {
        "schema": 1,
        "id": map_id,
        "sha256": mm.sha256,
        "state": "applying",
        "started": int(time.time()),
        "moves": [{"source": s, "destination": d} for s, d in moves.items()],
        "done": [],
        "created_dirs": [],
        "rewrites": {},
    }
    originals: dict[str, bytes] = {}
    for rel in by_file:
        data = _read_bytes(root, rel)
        if data is None:
            raise EngError(f"{_label(rel)} cannot be read", code="TIDY_MAP_STALE")
        originals[rel] = data
        journal["rewrites"][moves.get(rel, rel)] = {
            "before": base64.b64encode(data).decode("ascii"),
            "written": False,
            "after_sha256": "",
        }
    _write_journal(jpath, journal)

    def roll_back() -> None:
        problems = _reverse(root, journal)
        journal["state"] = "rollback_failed" if problems else "rolled_back"
        journal["problems"] = problems
        _write_journal(jpath, journal)
        if problems:
            raise EngError(
                f"rollback incomplete ({len(problems)} step(s)); the journal lists them",
                code="TIDY_ROLLBACK_FAILED",
                hint=str(jpath),
            )

    try:
        for src, dst in moves.items():
            parent, missing = posixpath.dirname(dst), []
            while parent and not (root / parent).is_dir():
                missing.append(parent)
                parent = posixpath.dirname(parent)
            for folder in reversed(missing):
                _guard(root, posixpath.dirname(folder))
                _guard(root, folder)
                os.mkdir(root / folder)
                journal["created_dirs"].append(folder)
            # journaled before it runs: a crash between the rename and the next write is still reversible
            step = {"source": src, "destination": dst, "pending": True}
            journal["done"].append(step)
            _write_journal(jpath, journal)
            _mv(root, src, dst)
            step.pop("pending")
            _write_journal(jpath, journal)
        for rel, file_edits in by_file.items():
            post = moves.get(rel, rel)
            text = _apply_edits(originals[rel].decode("utf-8"), file_edits)
            _write_in_repo(root, post, text.encode("utf-8"))
            journal["rewrites"][post]["written"] = True
            _write_journal(jpath, journal)
    except Exception as exc:  # noqa: BLE001 - whatever failed, the tree goes back to how it was
        roll_back()
        raise EngError(
            "a move or a link rewrite failed; every change was rolled back",
            code="TIDY_APPLY_FAILED",
            hint=type(exc).__name__,
        ) from exc

    manual = [r for m in mm.moves for r in m.references if not r.auto]
    moved = list(moves.items())
    rewritten = sorted(journal["rewrites"])
    verify_ok: bool | None = None
    note = "no build check was given"
    if verify is not None:
        journal["state"] = "verifying"
        _write_journal(jpath, journal)
        try:
            ok, note = verify()
            verify_ok = bool(ok)
            note = str(note)
        except Exception as exc:  # noqa: BLE001 - the project's build may fail in any way; roll back either way
            verify_ok, note = False, f"the build check raised {type(exc).__name__}"
        if not verify_ok:
            roll_back()
            return ApplyReport(
                moved,
                rewritten,
                str(jpath),
                False,
                f"{note}; every move and link rewrite was rolled back",
                manual,
                rolled_back=True,
            )
    for step in journal["done"]:
        step["after_sha256"] = _file_sha(root, step["destination"])
    for rel, info in journal["rewrites"].items():
        info["after_sha256"] = _file_sha(root, rel)
    journal["state"] = "applied"
    journal["finished"] = int(time.time())
    _write_journal(jpath, journal)
    return ApplyReport(moved, rewritten, str(jpath), verify_ok, note, manual)


def _journal_invalid(why: str) -> EngError:
    return EngError(
        f"the journal cannot be trusted: {why}",
        code="TIDY_JOURNAL_INVALID",
        hint="nothing was changed; move the files back by hand",
    )


def _check_journal_paths(root: Path, journal: dict, layout: dict | None) -> None:
    """Refuse a journal whose shape or paths apply_map could not have written: undo trusts none of it."""
    done, dirs, rewrites = (
        journal.get("done", []),
        journal.get("created_dirs", []),
        journal.get("rewrites", {}),
    )
    if not (isinstance(done, list) and isinstance(dirs, list) and isinstance(rewrites, dict)):
        raise _journal_invalid("malformed")
    roots = _protected_roots(_layout(root, layout))
    for step in done:
        if not isinstance(step, dict):
            raise _journal_invalid("malformed step")
        src, dst = step.get("source"), step.get("destination")
        if not (_safe_rel(src) and _safe_rel(dst)):
            raise EngError("the journal names an unsafe path", code="TIDY_UNSAFE_PATH")
        for p in (src, dst):
            if _protected(p, roots):
                raise _protected_error(p)
            if not _link_free(root, p):
                raise EngError("the journal names a path through a link", code="TIDY_UNSAFE_PATH")
    for folder in dirs:
        if not _safe_rel(folder):
            raise EngError("the journal names an unsafe path", code="TIDY_UNSAFE_PATH")
    for rel, info in rewrites.items():
        if not _safe_rel(rel) or not _is_md(rel) or not _link_free(root, rel):
            raise EngError("the journal names an unsafe path", code="TIDY_UNSAFE_PATH")
        if not isinstance(info, dict):
            raise _journal_invalid("malformed rewrite")


def _check_journal_content(root: Path, journal: dict) -> None:
    """In every state: finished moves are where the journal says, and restored bytes are what the current file came from."""
    import base64

    done, rewrites = journal["done"], journal["rewrites"]
    # each finished move is a tracked file at its destination, and its source is free again
    for step in done:
        if step.get("pending"):
            continue  # _reverse reverses it only when it is on disk
        src, dst = step["source"], step["destination"]
        if not (_exact_exists(root, dst) and _tracked(root, dst)):
            raise EngError(
                f"{_label(dst)} is not a tracked file here",
                code="TIDY_CHANGED_SINCE",
                hint="move the file back by hand",
            )
        if src.casefold() != dst.casefold() and os.path.lexists(root / src):
            raise EngError(f"{_label(src)} exists again", code="TIDY_DEST_EXISTS")
    # restored bytes are never taken on trust: rewritten again with the same moves they must give the current file
    forward = {s["source"]: s["destination"] for s in done}
    back = {d: s for s, d in forward.items()}
    for rel, info in rewrites.items():
        if not info.get("written"):
            continue
        try:
            before = _decode(base64.b64decode(info.get("before"), validate=True))
        except (TypeError, ValueError):
            before = None
        current = _read_bytes(root, rel)
        if before is None or current is None:
            raise _journal_invalid(f"the recorded content of {_label(rel)} cannot be read")
        try:
            again = _forward_text(back.get(rel, rel), before, forward).encode("utf-8")
        except (_StepError, IndexError):
            again = None
        if again != current:
            raise _journal_invalid(
                f"the recorded content of {_label(rel)} is not what the current file was made from"
            )


def undo(top: str | Path, map_id: str, *, layout: dict | None = None) -> ApplyReport:
    """Reverse an applied map from its journal. Refuses when a moved or rewritten file changed since, or a source path is
    taken again. An interrupted apply (journal state applying or verifying) is rolled back without the hash check. In every
    state the journal is checked first (TIDY_UNSAFE_PATH, TIDY_PROTECTED_PATH, TIDY_JOURNAL_INVALID): paths are safe, unprotected and free of links, finished moves are
    tracked at their destination with the source free, and only markdown files are restored, and only with bytes that,
    rewritten again with the journal's moves, give the current file."""
    root = Path(top)
    _check_id(map_id)
    _require_top(root)
    jpath = _journal_dir(root) / f"{map_id}.json"
    journal = _read_journal(jpath)
    state = journal.get("state")
    if state == "undone":
        raise EngError("this move map was already undone", code="TIDY_ALREADY_UNDONE")
    if state not in ("applied", "applying", "verifying"):
        raise EngError(f"nothing to undo (journal state {state})", code="TIDY_NOT_APPLIED")
    _check_journal_paths(root, journal, layout)
    done = journal["done"] = journal.get("done", [])
    journal["rewrites"] = journal.get("rewrites", {})
    journal["created_dirs"] = journal.get("created_dirs", [])
    if state == "applied":
        for step in done:
            src, dst = step["source"], step["destination"]
            if _file_sha(root, dst) != step.get("after_sha256"):
                raise EngError(
                    f"{_label(dst)} changed since the map was applied",
                    code="TIDY_CHANGED_SINCE",
                    hint="revert that edit first, or move the file back by hand",
                )
            if src.casefold() != dst.casefold() and os.path.lexists(root / src):
                raise EngError(f"{_label(src)} exists again", code="TIDY_DEST_EXISTS")
        for rel, info in journal.get("rewrites", {}).items():
            if info.get("written") and _file_sha(root, rel) != info.get("after_sha256"):
                raise EngError(
                    f"{_label(rel)} changed since the map was applied",
                    code="TIDY_CHANGED_SINCE",
                    hint="revert that edit first",
                )
    _check_journal_content(root, journal)
    journal["state"] = "undoing"
    _write_journal(jpath, journal)
    problems = _reverse(root, journal)
    journal["state"] = "undo_failed" if problems else "undone"
    journal["problems"] = problems
    _write_journal(jpath, journal)
    if problems:
        raise EngError(
            f"undo incomplete ({len(problems)} step(s)); the journal lists them",
            code="TIDY_UNDO_FAILED",
            hint=str(jpath),
        )
    return ApplyReport(
        [(s["destination"], s["source"]) for s in reversed(done)],
        sorted(k for k, v in journal.get("rewrites", {}).items() if v.get("written")),
        str(jpath),
        None,
        "undone: every move and link rewrite was reversed",
    )
