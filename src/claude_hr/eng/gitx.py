"""Git helpers for the engineering workflow: repository identity, worktrees and changed paths.

Every call goes through `run_git`, which finds git with `procutil.resolve_exe` (never the current directory, which may be
an attacker's fresh clone), runs it with a scrubbed environment (no inherited GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE /
GIT_COMMON_DIR, no terminal prompt, no optional locks, no fsmonitor hook) and a timeout, and never raises.

Limits: paths come back as repo-relative posix strings decoded from git's UTF-8 output (undecodable bytes survive as
surrogate escapes); names of remotes are validated before use. Hook-safe: `run_git`, `head`, `current_branch`,
`remote_url`, `github_repo`, `tracked`, `dirty_paths`, `changed_between`, `is_clean` and `worktree_path` never raise
(they return an empty value when git fails). `toplevel` and `common_dir` raise `EngError` (code "not-a-repo") because
callers need to know that they are outside a repository.

Public entry points: run_git, toplevel, common_dir, git_dir, worktree_label, worktree_path, head, current_branch,
remote_url, github_repo, tracked, dirty_paths, changed_between, is_clean, decode_path.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .errors import EngError

# Variables that would point git at another repository, index or object store than the one we name with cwd.
_SCRUB = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\Z")
_REV = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~{}-]{0,199}\Z")


def _env() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.upper() in _SCRUB:
            env.pop(key)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # `git status` would otherwise take index.lock to refresh stat data: a hook must never contend with the user's git
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"
    return env


def run_git(
    cwd: Path | str, *args: str, timeout: float = 30, input_bytes: bytes | None = None
) -> tuple[int, bytes, bytes]:
    """Run git in `cwd` and return (exit code, stdout, stderr) as bytes. Never raises.

    127: git is not on an absolute PATH entry; 124: timeout; 126: the process could not start (missing cwd, bad argument).
    """
    from .. import procutil

    env = _env()
    exe = procutil.resolve_exe("git", env)
    if exe is None:
        return 127, b"", b"git: not found on PATH"
    # core.fsmonitor names a program git would run on every status: a repository's own config must not run code here
    cmd = [exe, "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", *args]
    extra: dict = {}
    if os.name == "nt":
        extra["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        import subprocess

        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            **extra,
        )
    except Exception as exc:  # noqa: BLE001 - hook-safe: every failure is an exit code
        if type(exc).__name__ == "TimeoutExpired":
            return 124, b"", f"git timed out after {timeout}s".encode()
        return 126, b"", str(exc).encode("utf-8", "replace")
    return proc.returncode, proc.stdout or b"", proc.stderr or b""


def decode_path(raw: bytes) -> str:
    """A path as git printed it (UTF-8), undecodable bytes kept as surrogate escapes so they round-trip."""
    return raw.decode("utf-8", "surrogateescape")


def _line(out: bytes) -> str:
    return decode_path(out).strip()


def _z(out: bytes) -> list[str]:
    return [decode_path(part) for part in out.split(b"\0") if part]


def toplevel(path: Path | str) -> Path:
    """The resolved root of the work tree containing `path`. EngError "not-a-repo" outside a work tree (or in a bare
    repository or inside a .git folder)."""
    start = Path(path)
    if start.is_file():
        start = start.parent
    if not start.is_dir():
        raise EngError(f"not a folder: {start.name or start}", code="not-a-repo")
    rc, out, _ = run_git(start, "rev-parse", "--show-toplevel")
    text = _line(out) if rc == 0 else ""
    if not text:
        raise EngError(
            "not inside a git work tree", code="not-a-repo", hint="run it inside a clone"
        )
    return Path(text).resolve()


def _rev_parse_path(top: Path | str, flag: str) -> Path:
    rc, out, _ = run_git(top, "rev-parse", "--path-format=absolute", flag)
    text = _line(out) if rc == 0 else ""
    if not text:
        raise EngError("git could not name the repository folder", code="not-a-repo")
    return Path(text).resolve()


def common_dir(top: Path | str) -> Path:
    """The git directory shared by every worktree of this clone (where the ledger lives)."""
    return _rev_parse_path(top, "--git-common-dir")


def git_dir(top: Path | str) -> Path:
    """The git directory of this work tree (equal to common_dir for the main work tree)."""
    return _rev_parse_path(top, "--absolute-git-dir")


def _same(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def worktree_label(top: Path | str) -> str:
    """ "." for the main work tree, else the linked worktree's name: git's own administrative name for it (the folder
    name, unless git had to make it unique), which is unique within the clone."""
    gd = git_dir(top)
    if _same(gd, common_dir(top)):
        return "."
    return gd.name


def worktree_path(common: Path | str, label: str) -> Path | None:
    """The work tree folder of `label` in the clone whose common git directory is `common`, or None (hook-safe)."""
    try:
        common = Path(common)
        if label == ".":
            if common.name == ".git" and common.parent.is_dir():
                return common.parent.resolve()
            return None
        if not label or "/" in label or "\\" in label or label in {".", ".."}:
            return None
        gitdir_file = common / "worktrees" / label / "gitdir"
        text = gitdir_file.read_text(encoding="utf-8").strip()
        folder = Path(text).parent
        return folder.resolve() if folder.is_dir() else None
    except (OSError, ValueError):
        return None


def head(top: Path | str) -> str:
    """The commit id of HEAD, "" when HEAD is unborn or git fails."""
    rc, out, _ = run_git(top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    return _line(out) if rc == 0 else ""


def current_branch(top: Path | str) -> str:
    """The checked-out branch name ("" when HEAD is detached or git fails); an unborn branch has its name."""
    rc, out, _ = run_git(top, "symbolic-ref", "-q", "--short", "HEAD")
    return _line(out) if rc == 0 else ""


def branch_exists(top: Path | str, name: str) -> bool:
    """True when `name` is a local branch of this repository (a name read from state.json proves nothing)."""
    if not name or name.startswith("-") or "\0" in name:
        return False
    rc, _, _ = run_git(top, "rev-parse", "--verify", "-q", f"refs/heads/{name}^{{commit}}")
    return rc == 0


def remote_url(top: Path | str, name: str = "origin") -> str:
    """The configured URL of remote `name` ("" when absent or the name is not a plain remote name)."""
    if not _REMOTE_NAME.match(name or ""):
        return ""
    rc, out, _ = run_git(top, "config", "--get", f"remote.{name}.url")
    return _line(out) if rc == 0 else ""


def github_repo(top: Path | str, name: str = "origin") -> str | None:
    """ "owner/name" when remote `name` points at github.com, else None. Credentials in the URL are never returned."""
    url = remote_url(top, name)
    if not url:
        return None
    from ..initrepo import parse_github_remote

    parsed = parse_github_remote(url)
    if not parsed:
        return None
    owner, repo = parsed
    if repo.endswith(".git"):
        repo = repo[:-4]
    return f"{owner}/{repo}"


def tracked(top: Path | str) -> list[str]:
    """Every path in the index, repo-relative and posix ([] when git fails)."""
    rc, out, _ = run_git(top, "ls-files", "-z")
    return sorted(set(_z(out))) if rc == 0 else []


def _dirty(top: Path | str) -> list[str] | None:
    rc, out, _ = run_git(
        top,
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    if rc != 0:
        return None
    paths = set()
    for entry in out.split(b"\0"):
        if len(entry) > 3:
            paths.add(decode_path(entry[3:]).rstrip("/"))
    return sorted(paths)


def dirty_paths(top: Path | str) -> list[str]:
    """Paths that differ from HEAD (staged or not) plus untracked files that are not ignored ([] when git fails)."""
    return _dirty(top) or []


def is_clean(top: Path | str) -> bool:
    """True only when git answered and nothing is modified, staged or untracked (a failing git is not clean)."""
    found = _dirty(top)
    return found is not None and not found


def commit_exists(top: Path | str, rev: str) -> bool:
    """True when `rev` (a commit id) names a commit of this repository (False when it does not, or git fails)."""
    if not rev or not _REV.match(rev):
        return False
    rc, _, _ = run_git(top, "cat-file", "-e", rev + "^{commit}")
    return rc == 0


def changed_between(top: Path | str, old: str, new: str) -> list[str]:
    """Names of the paths that differ between two commits ([] when either is unknown or git fails)."""
    if not old or not new or not _REV.match(old) or not _REV.match(new):
        return []
    if old == new:
        return []
    rc, out, _ = run_git(top, "diff", "--name-only", "-z", "--no-renames", old, new, "--")
    return sorted(set(_z(out))) if rc == 0 else []
