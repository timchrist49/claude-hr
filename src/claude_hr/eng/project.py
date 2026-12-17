"""The project configuration of an enrolled repository: `.claude/hr-eng.toml` (docs/ENGINEERING.md sections 1 and 6).

The file is reviewed like code (CODEOWNERS) and is read from a repository that may be hostile, so loading is strict: at
most 64 KB, a regular file (a symlink is refused), only the documented tables and keys, layout paths relative and inside
the repository, and value shapes checked. A problem is an `EngError` with code "bad-config", never a silent default.

Writing is a small hand-written TOML writer (`render_project`), so `load_project(render_project(cfg))` gives `cfg` back
and no third-party TOML library is needed. `tomllib` is imported only when a file is actually parsed.

`[github] repo` stays empty unless the person passes one: with it empty nothing in the workflow talks to GitHub, and
enrollment never copies `origin` into it (`detected_origin_repo` is only a hint for the enrollment notes).

A project is "tracked" (`[project] mode` absent or "tracked": its plans, handoff and entry block are committed with the
repository) or "private" (`mode = "private"`: everything but this file lives in the one untracked folder `.claude/hr/`,
and both are listed in the clone's git `info/exclude`; nothing about it is ever committed or pushed). `PRIVATE_LAYOUT` is
the layout of a private project, `PRIVATE_DIR` its folder.

Public entry points: `CONFIG_REL`, `PRIVATE_DIR`, `PRIVATE_LAYOUT`, `ProjectConfig`, `Layout`, `find_enrollment`
(hook-safe), `load_project`, `render_project`, `default_project`, `detected_origin_repo`, `ProjectConfig.policy_dict`,
`rel_path_ok`, `write_path_problem` (call it before any write under a layout folder: a committed link on the way is
refused).
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .errors import EngError

CONFIG_REL = ".claude/hr-eng.toml"
PRIVATE_DIR = ".claude/hr"  # the one untracked folder of a private project (plans, decisions, handoff, lessons)
MODES = ("tracked", "private")
SCHEMA = 1
MAX_CONFIG_BYTES = 64 * 1024
FABLE_MODES = ("auto", "authorized", "unavailable")
# The model families of the roles (docs/ENGINEERING.md section 6); a fallback maps one of these to another.
FAMILIES = ("haiku", "sonnet", "opus", "fable")
DEFAULT_BUDGET = {"max_failed_hypotheses": 3, "max_escalations": 2, "max_parallel": 3}
_FIND_LEVELS = 8

_CLIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_GITHUB_REPO = re.compile(
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/(?P<name>[A-Za-z0-9._-]{1,100})\Z"
)
# A CI check name in this file: 0.7.0's rule (a letter, digit or _, then any text up to 200 characters, so "Lint & Test"
# and an en dash load) minus the C1 controls and the invisible bidi/format characters. The names are compared exactly
# and printed only through sync._safe_name.
_INVISIBLE = "".join(
    chr(c) for c in (*range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2070), 0xFEFF)
)  # zero-width, bidi marks and overrides, word joiner and the isolates, the byte order mark
CHECK_NAME = re.compile(r"[A-Za-z0-9_][^\x00-\x1f\x7f-\x9f" + _INVISIBLE + r"]{0,199}\Z")
_CHECK_NAME = CHECK_NAME
_PROVIDER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_TOOL = re.compile(r"[A-Za-z0-9_*][A-Za-z0-9_*.:()/-]{0,127}\Z")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_TABLES: dict[str, tuple[str, ...]] = {
    "project": ("client", "objective", "mode"),
    "layout": ("plans", "decisions", "handoff", "lessons", "entry"),
    "github": ("repo", "required_checks", "write"),
    "evidence": ("ignore",),
    "providers": ("allow",),
    "tools": ("deny",),
    "models": ("fable", "fallback", "pins"),
    "budget": tuple(DEFAULT_BUDGET),
}


@dataclass(frozen=True)
class Layout:
    """Where the project keeps each kind of record, relative to the repository top level, forward slashes."""

    plans: str = "docs/plans"
    decisions: str = "docs/decisions"
    handoff: str = "docs/handoff"
    lessons: str = "docs/lessons"
    entry: str = "CLAUDE.md"

    # Mapping-style access too, so callers holding a plain dict (detect_layout) and a Layout read the same way.
    def __getitem__(self, key: str) -> str:
        if key not in self.as_dict():
            raise KeyError(key)
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.as_dict().get(key, default)

    def as_dict(self) -> dict[str, str]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


# The layout of a private project: every folder below the one untracked folder `.claude/hr/`. `entry` keeps its name but is
# never written in private mode (no line is added to CLAUDE.md or AGENTS.md).
PRIVATE_LAYOUT = Layout(
    plans=f"{PRIVATE_DIR}/plans",
    decisions=f"{PRIVATE_DIR}/decisions",
    handoff=f"{PRIVATE_DIR}/handoff",
    lessons=f"{PRIVATE_DIR}/lessons",
)

# the layout folders whose workflow records (Markdown files and state.json) stay out of the fingerprint by default
_IGNORE_FOLDERS = ("handoff", "plans", "lessons", "decisions")


def _default_ignore(layout: Layout) -> tuple[str, ...]:
    # writing the handoff, editing a plan, a lesson or a decision record must not make the evidence it describes stale
    # (docs/ENGINEERING.md section 2); a folder entry means its Markdown files and state.json only (expand_ignore)
    return tuple(getattr(layout, key) for key in _IGNORE_FOLDERS)


# The one default [evidence] ignore: ProjectConfig's default, a loaded file without the key, and (expanded) the
# fingerprint's DEFAULT_IGNORE for a repository without hr-eng.toml or with a broken one.
DEFAULT_EVIDENCE_IGNORE = _default_ignore(Layout())


def expand_ignore(entries) -> tuple[str, ...]:
    """The fingerprint globs of `[evidence] ignore` entries: a glob, a Markdown file or a state.json stays as it is; a
    plain folder means its Markdown files (any depth) and its state.json (`docs/handoff` -> `docs/handoff/**/*.md`,
    `docs/handoff/state.json`), never code or data files."""
    globs: list[str] = []
    for item in entries:
        item = str(item).strip().rstrip("/")
        if not item:
            continue
        last = item.rsplit("/", 1)[-1]
        if any(c in item for c in "*?[") or last.lower().endswith(".md") or last == "state.json":
            globs.append(item)
        else:
            globs += [item + "/**/*.md", item + "/state.json"]
    return tuple(globs)


@dataclass(frozen=True)
class ProjectConfig:
    client: str
    objective: str = ""
    github_repo: str = ""  # "owner/name", or "" (nothing talks to GitHub)
    layout: Layout = field(default_factory=Layout)
    evidence_ignore: tuple[str, ...] = DEFAULT_EVIDENCE_IGNORE
    # claude-hr normally reaches the model through its own Headroom loopback proxy, so a default that left it out would
    # report BINDING_MISMATCH on every ordinary worker
    providers_allow: tuple[str, ...] = ("anthropic", "headroom")
    tools_deny: tuple[str, ...] = ()
    fable: str = "auto"
    fallback: dict[str, str] = field(default_factory=dict)  # family -> family
    pins: dict[str, str] = field(default_factory=dict)  # family -> full model id (evidence only)
    max_failed_hypotheses: int = DEFAULT_BUDGET["max_failed_hypotheses"]
    max_escalations: int = DEFAULT_BUDGET["max_escalations"]
    max_parallel: int = DEFAULT_BUDGET["max_parallel"]
    schema: int = SCHEMA
    mode: str = "tracked"  # "tracked" (committed with the repository) or "private" (untracked, see the module docstring)
    # [github] required_checks: the CI checks a commit needs before its CI state is "success" (empty: read the base branch's
    # protection from GitHub, else no list is known). [github] write = false: `eng sync` refuses every write to GitHub.
    github_required_checks: tuple[str, ...] = ()
    github_write: bool = True

    @property
    def private(self) -> bool:
        return self.mode == "private"

    def policy_dict(self) -> dict[str, Any]:
        """The tables the governance module's `Policy.from_dict` reads (plain values, fresh copies)."""
        return {
            "project": {"client": self.client, "objective": self.objective},
            "github": {"repo": self.github_repo},
            "providers": {"allow": list(self.providers_allow)},
            "tools": {"deny": list(self.tools_deny)},
            "models": {
                "fable": self.fable,
                "fallback": dict(self.fallback),
                "pins": dict(self.pins),
            },
            "budget": {
                "max_failed_hypotheses": self.max_failed_hypotheses,
                "max_escalations": self.max_escalations,
                "max_parallel": self.max_parallel,
            },
        }


# ---- finding and loading ---------------------------------------------------------------------------------------------


def find_enrollment(start: str | os.PathLike[str] | None) -> Path | None:
    """The folder at or above `start` that holds `.claude/hr-eng.toml`, or None. Hook-safe: never raises, runs no git.

    It looks at `start` and at most seven parents (eight folders), and never past the git top level: a folder that holds
    a `.git` entry is the last one examined, so a parent project's enrollment never captures a nested repository.
    """
    try:
        if not start:
            return None
        current = Path(os.path.abspath(os.fspath(start)))
        if current.is_file():
            current = current.parent
        for _ in range(_FIND_LEVELS):
            candidate = current / CONFIG_REL
            if os.path.isfile(candidate):
                return current
            if os.path.lexists(current / ".git") or current.parent == current:
                return None
            current = current.parent
    except (OSError, ValueError, TypeError):
        return None
    return None


def _bad(message: str, hint: str = "") -> EngError:
    return EngError(
        f"{CONFIG_REL}: {message}",
        code="bad-config",
        hint=hint or f"fix {CONFIG_REL} (it is reviewed like code)",
    )


def _read_limited(path: Path) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _bad(f"cannot be read ({exc.__class__.__name__})") from exc
    if not stat.S_ISREG(st.st_mode):
        raise _bad("is not a regular file (a symlink, folder or device is refused)")
    try:
        with open(path, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise _bad("is not a regular file")
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise _bad(f"cannot be read ({exc.__class__.__name__})") from exc
    if len(data) > MAX_CONFIG_BYTES:
        raise _bad(f"is larger than {MAX_CONFIG_BYTES // 1024} KB")
    return data


def load_project(top: str | os.PathLike[str]) -> ProjectConfig | None:
    """The configuration of the project at `top`, or None when it is not enrolled. Raises EngError("bad-config")."""
    path = Path(top) / CONFIG_REL
    try:
        data = _read_limited(path)
    except FileNotFoundError:
        return None
    import tomllib  # only when there is a file to parse

    try:
        # utf-8-sig: a byte-order mark (Notepad, PowerShell 5 Out-File -Encoding UTF8) is accepted, as for hr-verify.toml
        raw = tomllib.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise _bad("is not UTF-8") from exc
    except (tomllib.TOMLDecodeError, RecursionError) as exc:
        raise _bad(f"is not valid TOML ({exc})") from exc
    return project_from_dict(raw, default_client=_folder_client(Path(top)))


def _str(value: Any, where: str, *, limit: int = 400) -> str:
    if not isinstance(value, str):
        raise _bad(f"{where} must be a string")
    if _CONTROL.search(value):
        raise _bad(f"{where} contains a control character")
    if len(value) > limit:
        raise _bad(f"{where} is longer than {limit} characters")
    return value


def _str_list(value: Any, where: str, pattern: re.Pattern[str] | None = None) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 64:
        raise _bad(f"{where} must be a list of at most 64 strings")
    out = []
    for item in value:
        text = _str(item, where, limit=200)
        if pattern is not None and not pattern.match(text):
            raise _bad(f"{where} has an invalid entry {text!r}")
        out.append(text)
    return tuple(out)


def _check_provider_names(names: tuple[str, ...]) -> None:
    """Refuse a provider the governance policy does not know, at enrollment rather than at the first hook. OmniRoute is a
    Planned route (never enabled by this workflow), so naming it here is an error, not a quiet allowance."""
    from .policy import PLANNED_PROVIDERS, PROVIDER_KINDS

    for name in names:
        if name in PLANNED_PROVIDERS:
            raise _bad(
                f"providers.allow names {name!r}, a Planned route that this workflow never enables",
                "remove it; the routed worker keeps its own launcher",
            )
        if name not in PROVIDER_KINDS:
            raise _bad(
                f"providers.allow has an unknown provider {name!r} (known: {', '.join(PROVIDER_KINDS)})"
            )


_SHORT_NAME = re.compile(
    r"[^~.]{1,8}~[0-9]+(?:\.[^.]{0,3})?\Z"
)  # CLAUDE~1, GIT~1, PROGRA~1.TXT: a Windows 8.3 alias


def is_name_alias(part: str) -> bool:
    """True for a path component that Windows may resolve to another name: a trailing dot or space (`.git.`, `.claude `)
    or an 8.3 short name (`CLAUDE~1`, `GIT~1`). Such a component is refused wherever a path is checked against a name
    (`.git`, `.claude`, a protected file), because the check compares names and the file system does not."""
    return part != part.rstrip(". ") or bool(_SHORT_NAME.match(part))


def rel_path_ok(text: str) -> bool:
    """A repository-relative path: forward slashes, no drive, no leading slash, no `..`, no colon (a drive or a data
    stream), no name Windows may read as another (trailing dot or space, 8.3 short name), not inside `.git`."""
    if (
        not text
        or "\\" in text
        or ":" in text
        or "\0" in text
        or text.startswith("/")
        or re.match(r"[A-Za-z]:", text)
    ):
        return False
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or parts[0].lower() == ".git":
        return False
    return not any(is_name_alias(p) for p in parts)


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_link_or_junction(st: os.stat_result) -> bool:
    # Path.is_symlink() is False for a Windows junction on Python 3.11: read the reparse-point attribute as well
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def write_path_problem(top: str | os.PathLike[str], rel: str) -> str | None:
    """Why writing to `top/rel` (a repository-relative path under a layout folder, or the entry file) is refused, None
    when it is safe: `rel` must be a plain relative path, no component below `top` that exists may be a symbolic link or
    a junction (a committed link could point the write at ~/.claude), and the real path must stay inside `top`.
    Never raises."""
    try:
        text = str(rel).replace("\\", "/")
        if not rel_path_ok(text):
            return f"{rel!r} is not a relative path inside the repository"
        base = Path(os.path.abspath(os.fspath(top)))
        current = base
        for part in [p for p in text.split("/") if p not in ("", ".")]:
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                break  # nothing below a missing folder can be a link yet
            except OSError as exc:
                return f"{text}: {current.name} cannot be examined ({exc.__class__.__name__})"
            if _is_link_or_junction(st):
                return (
                    f"{text}: {current.relative_to(base).as_posix()} is a symbolic link or junction"
                )
        real_base = os.path.normcase(os.path.realpath(base))
        real = os.path.normcase(os.path.realpath(base / text))
        if os.path.commonpath([real_base, real]) != real_base:
            return f"{text} resolves outside the repository"
    except (OSError, ValueError) as exc:
        return f"{rel!r} cannot be checked ({exc.__class__.__name__})"
    return None


def _layout_path(value: Any, where: str) -> str:
    text = _str(value, where, limit=200).strip().rstrip("/")
    if not rel_path_ok(text):
        raise _bad(
            f"{where} must be a relative path inside the repository without '..', got {value!r}"
        )
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(c in text for c in "*?[]"):
        # a layout folder is also an evidence-ignore entry: `**` there would leave every file out of the fingerprint
        raise _bad(f"{where} must be a plain path without '*', '?' or '[', got {value!r}")
    if any(p.lower() == ".git" for p in parts):
        raise _bad(f"{where} must not name a .git folder, got {value!r}")
    if where != "layout.entry" and parts[0].lower() == ".claude":
        # the one exception: the private project's own folder `.claude/hr` and anything below it
        if [p.lower() for p in parts[:2]] != [".claude", "hr"]:
            raise _bad(
                f"{where} must not be inside .claude (the reviewed policy files), got {value!r}"
            )
    return "/".join(parts)


def _ignore_entry(item: str, layout: Layout) -> str:
    """One `[evidence] ignore` entry: a glob that lies INSIDE (or equals) the handoff, plans, lessons or decisions folder.

    The file is repository-controlled, so it must not be able to take source files out of the fingerprint (`src/**`
    would keep old evidence current across any edit): anything that is not under one of those folders is refused."""
    if not rel_path_ok(item):
        raise _bad(f"evidence.ignore entry {item!r} must be a relative path without '..'")
    from .fingerprint import glob_problem

    problem = glob_problem(item)
    if problem:
        raise _bad(f"evidence.ignore entry {problem}")
    text = item.strip().rstrip("/")
    while text.startswith("./"):
        text = text[2:]
    folders = [getattr(layout, key) for key in _IGNORE_FOLDERS]
    if not any(text == f or text.startswith(f + "/") for f in folders):
        raise _bad(
            f"evidence.ignore entry {item!r} must lie inside the layout's handoff, plans, lessons or decisions "
            f"folder ({', '.join(folders)})",
            "list only workflow records there; source, tests and .claude are always fingerprinted",
        )
    last = text.rsplit("/", 1)[-1]
    if not (text in folders or last.lower().endswith(".md") or last == "state.json"):
        # a layout folder is itself repository-controlled ([layout] plans = "src"): so a folder is ignored for its
        # Markdown files and state.json only, never for code or data files
        raise _bad(
            f"evidence.ignore entry {item!r} may name a whole workflow folder, Markdown files or state.json only",
            "e.g. 'docs/handoff', 'docs/plans/*.md'; every other file type is always fingerprinted",
        )
    return item


def _family_map(value: Any, where: str, *, target: re.Pattern[str] | None) -> dict[str, str]:
    if not isinstance(value, dict):
        raise _bad(f"{where} must be a table")
    out: dict[str, str] = {}
    for key, item in value.items():
        if key not in FAMILIES:
            raise _bad(f"{where} key {key!r} is not a model family ({', '.join(FAMILIES)})")
        text = _str(item, f"{where}.{key}", limit=128)
        if target is None:
            if text not in FAMILIES:
                raise _bad(f"{where}.{key} must name a model family ({', '.join(FAMILIES)})")
            if text == key:
                raise _bad(f"{where}.{key} falls back to itself")
        elif not target.match(text):
            raise _bad(f"{where}.{key} is not a model id")
        out[key] = text
    return out


def _int(value: Any, where: str, low: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= 100):
        raise _bad(f"{where} must be a whole number from {low} to 100")
    return value


def project_from_dict(raw: Mapping[str, Any], *, default_client: str = "project") -> ProjectConfig:
    """Validate a parsed `.claude/hr-eng.toml` (a dict as tomllib returns it)."""
    unknown = sorted(set(raw) - set(_TABLES) - {"schema"})
    if unknown:
        raise _bad(f"unknown key(s) {', '.join(unknown)}")
    schema = raw.get("schema", SCHEMA)
    if schema != SCHEMA or isinstance(schema, bool):
        raise _bad(f"schema must be {SCHEMA}, got {schema!r}")
    tables: dict[str, dict[str, Any]] = {}
    for name, keys in _TABLES.items():
        table = raw.get(name, {})
        if not isinstance(table, dict):
            raise _bad(f"[{name}] must be a table")
        extra = sorted(set(table) - set(keys))
        if extra:
            raise _bad(f"[{name}] has unknown key(s) {', '.join(extra)}")
        tables[name] = table

    project = tables["project"]
    client = _str(project.get("client", default_client), "project.client", limit=64)
    if not _CLIENT.match(client):
        raise _bad(
            f"project.client {client!r} must be letters, digits, '.', '_' or '-' (at most 64)"
        )
    objective = _str(project.get("objective", ""), "project.objective", limit=1000)
    mode = _str(project.get("mode", "tracked"), "project.mode", limit=16)
    if mode not in MODES:
        raise _bad(f"project.mode must be one of {', '.join(MODES)}, got {mode!r}")

    base = PRIVATE_LAYOUT if mode == "private" else Layout()
    layout = Layout(
        **{
            key: _layout_path(tables["layout"].get(key, getattr(base, key)), f"layout.{key}")
            for key in _TABLES["layout"]
        }
    )
    if not layout.entry.lower().endswith(".md"):
        raise _bad("layout.entry must be a markdown file (CLAUDE.md or AGENTS.md)")
    if mode == "private":
        # the exclude file covers `.claude/hr/` only: a private project whose plans, decisions, handoff or lessons sit in a
        # tracked folder (docs/handoff) would write into the client's repository while every message says "private"
        # (`entry` stays as it is: a private project never writes it)
        for key in ("plans", "decisions", "handoff", "lessons"):
            folder = getattr(layout, key)
            if folder != PRIVATE_DIR and not folder.startswith(PRIVATE_DIR + "/"):
                raise _bad(
                    f"layout.{key} = {folder!r} is not allowed in a private project: it must be {PRIVATE_DIR} or lie below it "
                    "(only that folder is kept out of git)"
                )

    repo = _str(tables["github"].get("repo", ""), "github.repo", limit=140).strip()
    if repo:
        match = _GITHUB_REPO.match(repo)
        if not match or match["name"] in {".", ".."}:
            raise _bad(f"github.repo must be OWNER/NAME, got {repo!r}")
    required = tuple(
        dict.fromkeys(
            _str_list(
                tables["github"].get("required_checks", []), "github.required_checks", _CHECK_NAME
            )
        )
    )
    github_write = tables["github"].get("write", True)
    if not isinstance(github_write, bool):
        raise _bad("github.write must be true or false")

    ignore_raw = tables["evidence"].get("ignore")
    if ignore_raw is None:
        ignore = _default_ignore(layout)
    else:
        ignore = tuple(
            _ignore_entry(item, layout) for item in _str_list(ignore_raw, "evidence.ignore")
        )

    providers = _str_list(
        tables["providers"].get("allow", ["anthropic", "headroom"]), "providers.allow", _PROVIDER
    )
    _check_provider_names(providers)
    deny = _str_list(tables["tools"].get("deny", []), "tools.deny", _TOOL)

    models = tables["models"]
    fable = _str(models.get("fable", "auto"), "models.fable", limit=32)
    if fable not in FABLE_MODES:
        raise _bad(f"models.fable must be one of {', '.join(FABLE_MODES)}, got {fable!r}")
    fallback = _family_map(models.get("fallback", {}), "models.fallback", target=None)
    pins = _family_map(models.get("pins", {}), "models.pins", target=_MODEL_ID)

    budget = tables["budget"]
    return ProjectConfig(
        client=client,
        objective=objective,
        github_repo=repo,
        layout=layout,
        evidence_ignore=ignore,
        providers_allow=providers,
        tools_deny=deny,
        fable=fable,
        fallback=fallback,
        pins=pins,
        max_failed_hypotheses=_int(
            budget.get("max_failed_hypotheses", DEFAULT_BUDGET["max_failed_hypotheses"]),
            "budget.max_failed_hypotheses",
            0,
        ),
        max_escalations=_int(
            budget.get("max_escalations", DEFAULT_BUDGET["max_escalations"]),
            "budget.max_escalations",
            0,
        ),
        max_parallel=_int(
            budget.get("max_parallel", DEFAULT_BUDGET["max_parallel"]), "budget.max_parallel", 1
        ),
        mode=mode,
        github_required_checks=required,
        github_write=github_write,
    )


# ---- writing ---------------------------------------------------------------------------------------------------------

_TOML_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _toml_str(text: str) -> str:
    out = []
    for ch in text:
        if ch in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_list(items: tuple[str, ...] | list[str]) -> str:
    return "[" + ", ".join(_toml_str(i) for i in items) + "]"


def render_project(cfg: ProjectConfig) -> str:
    """`.claude/hr-eng.toml` for `cfg`: LF, every table written, `load_project` of it returns an equal config."""
    if cfg.private:
        head = [
            "# claude-hr engineering workflow: PRIVATE project configuration (docs/ENGINEERING.md).",
            "# This file and the .claude/hr/ folder are listed in the clone's git info/exclude: nothing here is committed or pushed.",
            "# No secrets, tokens or model settings for Claude Code here.",
        ]
    else:
        head = [
            "# claude-hr engineering workflow: project configuration (docs/ENGINEERING.md).",
            "# Reviewed like code: keep it covered by CODEOWNERS. No secrets, tokens or model settings for Claude Code here.",
        ]
    lines = [
        *head,
        f"schema = {cfg.schema}",
        "",
        "[project]",
        f"client = {_toml_str(cfg.client)}",
        f"objective = {_toml_str(cfg.objective)}",
    ]
    if cfg.private:
        lines.append(
            f"mode = {_toml_str(cfg.mode)}"
        )  # absent means tracked: older files stay as they are
    lines += ["", "[layout]"]
    lines += [f"{key} = {_toml_str(value)}" for key, value in cfg.layout.as_dict().items()]
    lines += [
        "",
        "# Empty: nothing in the workflow talks to GitHub. Set OWNER/NAME to enable `eng sync`.",
        "[github]",
        f"repo = {_toml_str(cfg.github_repo)}",
        *(
            [f"required_checks = {_toml_list(cfg.github_required_checks)}"]
            if cfg.github_required_checks
            else []
        ),
        *(["write = false"] if not cfg.github_write else []),
        "",
        "[evidence]",
        f"ignore = {_toml_list(cfg.evidence_ignore)}",
        "",
        "[providers]",
        f"allow = {_toml_list(cfg.providers_allow)}",
        "",
        "[tools]",
        f"deny = {_toml_list(cfg.tools_deny)}",
        "",
        "[models]",
        f"fable = {_toml_str(cfg.fable)}",
        "",
        "[models.fallback]",
    ]
    lines += [f"{key} = {_toml_str(value)}" for key, value in sorted(cfg.fallback.items())]
    lines += [
        "",
        "# A pin is evidence to compare against, never written into a settings file.",
        "[models.pins]",
    ]
    lines += [f"{key} = {_toml_str(value)}" for key, value in sorted(cfg.pins.items())]
    lines += [
        "",
        "[budget]",
        f"max_failed_hypotheses = {cfg.max_failed_hypotheses}",
        f"max_escalations = {cfg.max_escalations}",
        f"max_parallel = {cfg.max_parallel}",
    ]
    return "\n".join(lines) + "\n"


def _folder_client(top: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(os.path.abspath(top)).name).strip("-._")
    return name[:64] or "project"


def default_project(
    top: str | os.PathLike[str],
    *,
    client: str | None = None,
    github_repo: str | None = None,
    layout: Layout | Mapping[str, str] | None = None,
    private: bool = False,
) -> ProjectConfig:
    """The configuration enrollment proposes: client from the folder name, GitHub destination empty unless given.
    `private` gives a private project (mode "private", the layout below `.claude/hr/`; a `layout` argument is ignored).

    Values go through the same validation as a loaded file (EngError "bad-config" for an invalid client or repo).
    """
    lay = (
        PRIVATE_LAYOUT.as_dict()
        if private
        else layout.as_dict()
        if isinstance(layout, Layout)
        else dict(layout or {})
    )
    raw: dict[str, Any] = {
        "project": {
            "client": client or _folder_client(Path(top)),
            "objective": "",
            **({"mode": "private"} if private else {}),
        },
        "layout": {k: v for k, v in lay.items() if k in _TABLES["layout"]},
        "github": {"repo": github_repo or ""},
    }
    return project_from_dict(raw)


def detected_origin_repo(top: str | os.PathLike[str]) -> str | None:
    """OWNER/NAME of a github.com `origin`, or None. A hint for the enrollment notes only: never written into the config."""
    from ..initrepo import parse_github_remote
    from . import gitx

    # through gitx.run_git: git is resolved on an absolute PATH entry, never from the (possibly hostile) clone's folder
    try:
        rc, out, _ = gitx.run_git(os.fspath(top), "remote", "get-url", "origin", timeout=15)
    except (OSError, ValueError, TypeError):
        return None
    if rc != 0:
        return None
    parsed = parse_github_remote(out.decode("utf-8", "replace"))
    return f"{parsed[0]}/{parsed[1]}" if parsed else None
