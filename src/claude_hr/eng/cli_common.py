"""The shared frame of `claude-hr-ctl eng ...`: the context a command runs in, output, exit codes and refusals.

Both command modules (`cli.py`, the core workflow, and `cli_ext.py`, the other groups) build on this file, so every
verb opens the repository, the project and the ledger the same way and reports the same way (docs/ENGINEERING.md
section 9): exit 0 done, 1 blocked (the blockers are printed), 2 refused (`eng: <reason>` on stderr).

Limits: nothing here writes a file except `open_ledger(create=True)`; read-only verbs call it with create=False, so they
never create a ledger. `fixture_remote_from_env` is a TEST SEAM only (CLAUDE_HR_ENG_FIXTURE_REMOTE names a JSON file
of a `FixtureRemote`); a real worker never sets it.

Entry points: `Ctx`, `open_ctx`, `require_enrolled`, `open_ledger`, `emit`, `refuse`, `blocked`, `guarded`,
`lessons_dir`, `fixture_remote_from_env`, `EXIT_OK`, `EXIT_BLOCKED`, `EXIT_REFUSED`.
"""

from __future__ import annotations

import functools
import json
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import EngError

if TYPE_CHECKING:
    import argparse

    from .ledger import Ledger
    from .project import ProjectConfig
    from .remote import FixtureRemote

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_REFUSED = 2

FIXTURE_ENV = "CLAUDE_HR_ENG_FIXTURE_REMOTE"  # test-only: never set on a worker
CTL = "claude-hr-ctl"


@dataclass
class Ctx:
    """Where a command runs: the work tree root, the project config (None when not enrolled), --json, the start folder."""

    top: Path
    cfg: ProjectConfig | None
    json: bool
    cwd: Path


def open_ctx(args: Any) -> Ctx:
    """The context of a command. EngError "not-a-repo" outside a git work tree, "bad-config" for a broken hr-eng.toml."""
    from . import gitx, project

    cwd = Path(getattr(args, "cwd", None) or os.getcwd())
    top = gitx.toplevel(cwd)
    cfg = project.load_project(top)
    return Ctx(top=top, cfg=cfg, json=bool(getattr(args, "json", False)), cwd=cwd)


def json_parent() -> argparse.ArgumentParser:
    """A parent parser that adds `--json` (use `parents=[common.json_parent()]` in add_parser)."""
    import argparse

    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--json", action="store_true", help="machine-readable output")
    return parent


def require_enrolled(ctx: Ctx) -> ProjectConfig:
    """The project config, or EngError "not-enrolled" naming the command that enrolls the project."""
    if ctx.cfg is None:
        raise EngError(
            "this repository is not enrolled in the engineering workflow",
            code="not-enrolled",
            hint=(
                f"the first session in a git repository enrols it privately by itself; or run `{CTL} eng enroll --private --apply` "
                f"(private, nothing to commit) or `{CTL} eng enroll --apply` (tracked, for a repository you own)"
            ),
        )
    return ctx.cfg


def open_ledger(ctx: Ctx, *, create: bool = False, busy_ms: int = 5000) -> Ledger:
    """The clone's ledger. With create=False a clone without one is EngError "no-ledger" (read-only verbs use this)."""
    from .ledger import Ledger

    return Ledger.open(ctx.top, create=create, busy_ms=busy_ms)


def ledger_exists(ctx: Ctx) -> bool:
    """True when this clone has a ledger file (checked without opening or creating anything)."""
    try:
        from . import gitx
        from .ledger import LEDGER_DIR, LEDGER_FILE

        return (gitx.common_dir(ctx.top) / LEDGER_DIR / LEDGER_FILE).is_file()
    except (EngError, OSError, ImportError):
        return False


def dumps(obj: Any) -> str:
    """Stable JSON: sorted keys, indent 2, non-ASCII kept (stdout is UTF-8)."""
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False, default=_default)


def _default(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return str(value)


def emit(ctx: Ctx | bool | None, obj: Any, text: str | Iterable[str]) -> None:
    """Print `obj` as JSON when --json is set, else the text (a string or lines)."""
    as_json = ctx if isinstance(ctx, bool) else bool(ctx and ctx.json)
    if as_json:
        print(dumps(obj), flush=True)
        return
    if not isinstance(text, str):
        text = "\n".join(str(line) for line in text)
    if text:
        print(text, flush=True)


def refuse(msg: str) -> int:
    """`eng: <msg>` on stderr; exit code 2."""
    print(f"eng: {msg}", file=sys.stderr, flush=True)
    return EXIT_REFUSED


def blocked(blockers: Iterable[Any], json: bool = False) -> int:  # noqa: A002 - the flag's name
    """Print each blocker (its `line()`, or the JSON list) and return 1."""
    items = list(blockers)
    if json:
        print(dumps([_blocker_dict(b) for b in items]), flush=True)
    else:
        for item in items:
            print(item.line() if hasattr(item, "line") else str(item), flush=True)
    return EXIT_BLOCKED


def _blocker_dict(item: Any) -> Any:
    return item.to_dict() if hasattr(item, "to_dict") else item


def guarded(fn: Callable[..., int | None]) -> Callable[..., int]:
    """Run a command function; an EngError (an expected refusal) becomes `eng: <message> (<hint>)` and exit 2 without a
    traceback. OSError is a refusal too (a file that cannot be read or written). Anything else is a bug and propagates,
    so claude-hr-ctl logs it like any other crash."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> int:
        try:
            result = fn(*args, **kwargs)
        except EngError as exc:
            return refuse(str(exc))
        except OSError as exc:
            return refuse(f"{exc.strerror or exc}" + (f": {exc.filename}" if exc.filename else ""))
        return EXIT_OK if result is None else int(result)

    return wrapper


def lessons_dir(ctx: Ctx | None, client: str, scope: str) -> Path:
    """The user-level lesson folder outside the repository: <state>/eng-lessons/<client> for scope "client", .../shared
    for "shared", and the root holding both for anything else (docs/ENGINEERING.md section 7)."""
    from .. import paths

    root = paths.state_dir() / "eng-lessons"
    if scope == "shared":
        return root / "shared"
    if scope == "client":
        if not client or client in (".", "..") or "/" in client or "\\" in client:
            raise EngError(f"not a client name: {client!r}", code="bad-client")
        return root / client
    return root


def fixture_remote_from_env() -> FixtureRemote | None:
    """TEST SEAM: a FixtureRemote backed by the JSON file CLAUDE_HR_ENG_FIXTURE_REMOTE names, so `eng sync` in a test
    talks to a fake instead of `gh`. None when the variable is unset (always, on a real worker)."""
    raw = os.environ.get(FIXTURE_ENV, "").strip()
    if not raw:
        return None
    import tempfile

    from .remote import FixtureRemote

    # A repository or an agent can set an environment variable; it must not be able to point this seam at a file anywhere
    # (it creates and rewrites that file) or make a "sync" report success without a word to GitHub: only a file in the
    # system temp folder is accepted, and every use says so on stderr.
    path = Path(os.path.realpath(raw))
    base = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
    try:
        inside = os.path.commonpath([os.path.normcase(str(path)), base]) == base
    except ValueError:  # another drive
        inside = False
    if not inside or path.is_symlink():
        raise EngError(
            f"{FIXTURE_ENV} names a file outside the temporary folder: it is a test seam and is refused there",
            code="fixture-refused",
            hint=f"unset {FIXTURE_ENV}; a real run talks to GitHub through gh",
        )
    print(
        f"[claude-hr] {FIXTURE_ENV} is set: NOTHING is sent to GitHub (a test double is used)",
        file=sys.stderr,
    )
    repo = "fixture/project"
    if path.is_file():
        try:
            with open(path, encoding="utf-8") as handle:
                repo = str(json.load(handle).get("repo") or repo)
        except (OSError, ValueError, AttributeError):
            pass
    return FixtureRemote(repo, path=path)
