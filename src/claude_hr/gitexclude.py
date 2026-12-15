"""Keep files out of git for one clone: the private engineering workspace (`.claude/hr/` and `.claude/hr-eng.toml`).

A private project must never put anything into a repository that could be committed or pushed (a client's repository), so
the whole feature stands on the clone's own exclude file (`<git-dir>/info/exclude`, local to the clone, shared by all its
linked worktrees) and it FAILS CLOSED: the exclude block is written first, `git check-ignore` has to confirm that both
paths are ignored, and only then may a file be created. If the exclude file cannot be located or written, a tracked file
already sits there, or a rule of the client's own `.gitignore` (a `!` line) wins over `info/exclude`, nothing is created.

The exclude file is found WITHOUT running git where possible: `.git` as a folder, or as a `gitdir: <path>` file of a linked
worktree (read with a 4 KB cap, its `commondir` and back-pointer verified, the common folder must hold HEAD and objects/).
A symbolic link or junction at `.git`, `info` or `info/exclude` is refused, and so is a `.git` folder with a `commondir`
file. Anything unusual (a submodule) goes through `git rev-parse --path-format=absolute --git-dir --git-common-dir
--git-path info/exclude` with a 5 s timeout, and git's answer is accepted only for a git directory that is `<top>/.git` or
names `top` as its work tree (core.worktree: a submodule), or for a verified linked worktree; a repository with a separate
git directory has no such back-pointer and is refused (fail closed). The block is added and removed atomically (a temp file in the same folder, then `os.replace`), keeps CRLF if the
file uses it, is idempotent, and a half-present block (one marker only, duplicated or reversed markers) is never touched.

Also here: the "no-auto" marker `<common-git-dir>/claude-hr-eng/no-auto`, an empty file that tells the SessionStart hook
not to enrol this clone on its own again (the hook's shell pre-check looks for it, so a declined clone costs no Python).

Stdlib only; every function that is called from a hook returns a value instead of raising.

Public entry points: BEGIN_MARK, END_MARK, PRIVATE_ENTRIES, KEPT_ENTRIES, GitLocation, ExcludeResult, Prepared, locate,
add_block, remove_block, block_state, check_ignored, tracked_conflicts, worktree_tops, other_worktrees_using_private, prepare_private, verify_private, no_auto_path,
has_no_auto, write_no_auto, remove_no_auto.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

BEGIN_MARK = "# claude-hr:begin private-engineering"
END_MARK = "# claude-hr:end private-engineering"
CONFIG_ENTRY = "/.claude/hr-eng.toml"
FOLDER_ENTRY = "/.claude/hr/"
PRIVATE_ENTRIES = (CONFIG_ENTRY, FOLDER_ENTRY)
KEPT_ENTRIES = (
    FOLDER_ENTRY,
)  # what stays listed while an unenrolled project keeps its .claude/hr/ folder
# the paths `git check-ignore` must confirm: one for the config file, one that lies in a folder that does not exist yet
CHECK_PATHS = (".claude/hr-eng.toml", ".claude/hr/handoff/CURRENT.md")
TRACKED_PATHS = (".claude/hr", ".claude/hr-eng.toml")
# the same paths as pathspecs git matches without regard to case: on a case-insensitive file system (Windows, macOS) a
# tracked `.claude/HR/...` is the very folder the private files would land in
_TRACKED_SPECS = tuple(f":(icase){p}" for p in TRACKED_PATHS)

MAX_EXCLUDE_BYTES = 1_000_000
MAX_DOTGIT_BYTES = 4096
GIT_TIMEOUT = 5
STATE_FOLDER = "claude-hr-eng"  # the ledger's folder inside the common git directory (eng/ledger.py LEDGER_DIR)
NO_AUTO_NAME = "no-auto"

_REPARSE = 0x400


# ---- small file helpers ---------------------------------------------------------------------------------------------


def _is_link(path: Path | str) -> bool:
    """A symbolic link or a Windows junction (or any reparse point) at `path`; False when nothing is there."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _same_place(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _read_small(path: Path, cap: int) -> str | None:
    """The text of a regular file of at most `cap` bytes, else None (missing, a link, too large, unreadable)."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or _is_link(path):
            return None
        with open(path, "rb") as handle:
            data = handle.read(cap + 1)
    except OSError:
        return None
    if len(data) > cap:
        return None
    return data.decode("utf-8", "replace")


def _is_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and not _is_link(path)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode) and not _is_link(path)
    except OSError:
        return False


# ---- finding the exclude file ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GitLocation:
    """Where git keeps the things this module touches for the work tree `top`."""

    top: Path
    git_dir: Path  # the git directory of this work tree
    common_dir: Path  # the one shared by every worktree of the clone (the ledger and the no-auto marker live in it)
    exclude: Path  # <common>/info/exclude
    via: str  # "files" (read from .git) or "git" (asked git)

    @property
    def no_auto(self) -> Path:
        return no_auto_path(self.common_dir)


def _exclude_problem(common: Path) -> str:
    """Why `<common>/info/exclude` cannot be used, "" when it can (the file may be missing: it is created)."""
    if not (_is_file(common / "HEAD") and _is_dir(common / "objects")):
        return f"{common} is not a git directory (no HEAD or objects)"
    info = common / "info"
    if os.path.lexists(info) and not _is_dir(info):
        return f"{info} is not a plain folder (a link or a file is refused)"
    exclude = info / "exclude"
    if os.path.lexists(exclude) and not _is_file(exclude):
        return f"{exclude} is not a plain file (a link or a folder is refused)"
    return ""


def _from_files(top: Path) -> GitLocation | str | None:
    """The location read from `.git` itself: a GitLocation, a refusal reason (str), or None when it is unusual and git
    should be asked (a submodule, a separate git directory, an unreadable pointer)."""
    dot = top / ".git"
    try:
        st = os.lstat(dot)
    except OSError:
        return None
    if _is_link(dot):
        return f"{dot} is a symbolic link or junction (refused)"
    if stat.S_ISDIR(st.st_mode):
        if os.path.lexists(dot / "commondir"):
            # a real clone never has a `commondir` in its own .git folder; git would honour it and name ANOTHER
            # repository's folder as the common directory, so this layout is refused outright
            return (
                f"{dot} holds a commondir file (refused: it can name another repository's folder)"
            )
        problem = _exclude_problem(dot)
        return problem or GitLocation(top, dot, dot, dot / "info" / "exclude", "files")
    if not stat.S_ISREG(st.st_mode):
        return None
    text = _read_small(dot, MAX_DOTGIT_BYTES)
    if text is None:
        return None
    lines = text.strip().splitlines()
    first = lines[0] if lines else ""
    if not first.startswith("gitdir:"):
        return None
    raw = first[len("gitdir:") :].strip()
    if not raw or "\0" in raw or raw.startswith(("\\\\", "//")):
        return None
    gitdir = Path(raw) if Path(raw).is_absolute() else top / raw
    if not _is_dir(gitdir):
        return None  # the other operating system's path, or gone: let git say
    common_file = gitdir / "commondir"
    if not os.path.lexists(common_file):
        return None  # a submodule or a separate git directory: git knows where its exclude file is (and _from_git checks)
    rel = (_read_small(common_file, MAX_DOTGIT_BYTES) or "").strip()
    if not rel or "\0" in rel or rel.startswith(("\\\\", "//")):
        return f"{common_file} is not a usable commondir file (refused)"
    common = Path(rel) if Path(rel).is_absolute() else gitdir / rel
    common = Path(os.path.normpath(common))
    # a commondir file is present: the layout must be a verified linked worktree, otherwise it is refused (never "ask git",
    # which would honour a planted commondir)
    if not _linked_worktree_ok(top, gitdir, common):
        return "the .git file names a repository folder that is not a linked worktree of this work tree (refused)"
    problem = _exclude_problem(common)
    return problem or GitLocation(top, gitdir, common, common / "info" / "exclude", "files")


def _linked_worktree_ok(top: Path, git_dir: Path, common: Path) -> bool:
    """Is `git_dir` the administrative folder of a REAL linked worktree at `top`: it sits in `<common>/worktrees/<name>`
    and its `gitdir` file points back at `<top>/.git`? A planted `.git` that names another repository's folder fails."""
    if git_dir.parent.name != "worktrees" or not _same_place(common, git_dir.parent.parent):
        return False
    if _same_place(git_dir, top / ".git"):
        return False
    back = (_read_small(git_dir / "gitdir", MAX_DOTGIT_BYTES) or "").strip()
    if not back or back.startswith(("\\\\", "//")):
        return False
    return _same_place(Path(back), top / ".git")


def _points_back(git_dir: Path, top: Path) -> bool:
    """Does `<git_dir>/config` name `top` as its work tree (`core.worktree`, which `git submodule` writes; a repository
    made with `git init --separate-git-dir` has none and is refused: it looks like a planted pointer)?"""
    text = _read_small(git_dir / "config", 64 * 1024)
    if text is None:
        return False
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "worktree":
            value = value.strip().strip('"')
            target = Path(value) if Path(value).is_absolute() else git_dir / value
            if _same_place(target, top):
                return True
    return False


def _from_git(top: Path) -> GitLocation | str:
    rc, out, err = _git(
        top,
        "rev-parse",
        "--path-format=absolute",
        "--absolute-git-dir",
        "--git-common-dir",
        "--git-path",
        "info/exclude",
    )
    names = [n.strip() for n in out.decode("utf-8", "replace").splitlines() if n.strip()]
    if rc != 0 or len(names) != 3:
        why = err.decode("utf-8", "replace").strip().splitlines()
        return "git could not name the repository folders" + (f" ({why[-1][:160]})" if why else "")
    git_dir, common, exclude = (Path(n) for n in names)
    if (
        exclude.name != "exclude"
        or exclude.parent.name != "info"
        or not _same_place(exclude.parent.parent, common)
    ):
        return "git named an unexpected exclude file"
    # the entry at <top>/.git is repository-controlled whatever its shape: accept only (a) git dir == common dir, and it is
    # <top>/.git itself or its config names `top` as the work tree (a submodule, a separate git dir), or (b) a verified
    # linked worktree. Anything else (a commondir naming another repository, a parent repository) is refused
    if _same_place(git_dir, common):
        if not (_same_place(git_dir, top / ".git") or _points_back(git_dir, top)):
            return "git names a repository folder that does not belong to this work tree (refused)"
    elif not _linked_worktree_ok(top, git_dir, common):
        return "git names a common directory that this work tree is not a verified linked worktree of (refused)"
    problem = _exclude_problem(common)
    return problem or GitLocation(top, git_dir, common, exclude, "git")


def locate(top: Path | str) -> tuple[GitLocation | None, str]:
    """(location, "") for the work tree `top`, or (None, why it was refused or could not be found). Never raises."""
    try:
        root = Path(os.path.abspath(os.fspath(top)))
        found = _from_files(root)
        if found is None:
            found = _from_git(root)
        if isinstance(found, str):
            return None, found
        return found, ""
    except (OSError, ValueError) as exc:
        return None, f"cannot find the git directory ({exc.__class__.__name__})"


# ---- running git ----------------------------------------------------------------------------------------------------


def _git(top: Path | str, *args: str, timeout: float = GIT_TIMEOUT) -> tuple[int, bytes, bytes]:
    """git in `top` through an absolute PATH entry and a scrubbed environment (eng/gitx.py): (code, stdout, stderr), never
    raises; 127 git not found, 124 timeout, 126 could not start. GIT_LITERAL_PATHSPECS is dropped: `check-ignore` refuses it."""
    import subprocess

    from . import procutil
    from .eng import gitx

    env = gitx._env()
    env.pop("GIT_LITERAL_PATHSPECS", None)
    exe = procutil.resolve_exe("git", env)
    if exe is None:
        return 127, b"", b"git: not found on PATH"
    cmd = [exe, "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", *args]
    extra: dict = {}
    if os.name == "nt":
        extra["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(top),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            **extra,
        )
    except subprocess.TimeoutExpired:
        return 124, b"", f"git timed out after {timeout}s".encode()
    except Exception as exc:  # noqa: BLE001 - a hook helper: every failure is a code
        return 126, b"", str(exc).encode("utf-8", "replace")
    return proc.returncode, proc.stdout or b"", proc.stderr or b""


def check_ignored(top: Path | str, rels=CHECK_PATHS) -> tuple[bool | None, str]:
    """Does git ignore every path of `rels` in the work tree `top`? (True, "") when all are ignored, (False, the paths that
    are not) when git answered and one is visible, (None, why) when git could not answer (missing, timeout, an error).
    One `git check-ignore` call; a path that does not exist yet works, a tracked path is never ignored."""
    rels = tuple(rels)
    rc, out, err = _git(top, "check-ignore", "--", *rels)
    if rc not in (0, 1):
        why = err.decode("utf-8", "replace").strip().splitlines()
        return None, f"git check-ignore failed ({rc})" + (f": {why[-1][:160]}" if why else "")
    seen = {line.strip().rstrip("\r") for line in out.decode("utf-8", "replace").splitlines()}
    missing = [r for r in rels if r not in seen]
    if missing:
        return False, ", ".join(missing)
    return True, ""


def tracked_conflicts(top: Path | str) -> tuple[list[str], str]:
    """(files already tracked at the private paths, "") or ([], why git could not say). A tracked file there means the
    repository itself carries it: the private workspace must not be built on top of it."""
    rc, out, err = _git(top, "ls-files", "-z", "--", *_TRACKED_SPECS)
    if rc != 0:
        why = err.decode("utf-8", "replace").strip().splitlines()
        return [], f"git ls-files failed ({rc})" + (f": {why[-1][:160]}" if why else "")
    return [p.decode("utf-8", "replace") for p in out.split(b"\0") if p], ""


def worktree_tops(top: Path | str) -> list[Path] | None:
    """The work trees of the clone that `top` belongs to (`git worktree list --porcelain`, `top` itself included), or None
    when git cannot say (missing, timeout, an error, a path it quoted): callers fail closed on None."""
    rc, out, _err = _git(top, "worktree", "list", "--porcelain")
    if rc != 0:
        return None
    tops: list[Path] = []
    for raw in out.decode("utf-8", "replace").splitlines():
        if not raw.startswith("worktree "):
            continue
        name = raw[len("worktree ") :].rstrip("\r")
        if not name or name.startswith('"'):
            return None  # git C-quotes odd paths: not worth guessing
        tops.append(Path(name))
    return tops or None


def other_worktrees_using_private(top: Path | str) -> tuple[list[Path], str]:
    """(the OTHER work trees of the clone that still hold a `.claude/hr-eng.toml` or a `.claude/hr` folder, "") or ([],
    why git could not say). The exclude block is shared by all of them: the caller must leave it alone while any is listed."""
    tops = worktree_tops(top)
    if tops is None:
        return [], "git could not list the work trees of this clone"
    root = Path(os.path.abspath(os.fspath(top)))
    found: list[Path] = []
    for other in tops:
        if _same_place(other, root):
            continue
        if os.path.lexists(other / ".claude" / "hr-eng.toml") or os.path.lexists(
            other / ".claude" / "hr"
        ):
            found.append(other)
    return found, ""


# ---- the exclude block ----------------------------------------------------------------------------------------------


@dataclass
class ExcludeResult:
    ok: bool
    state: str  # added | updated | already | removed | absent | partial | refused
    reason: str = ""
    path: Path | None = None


def _norm(line: str) -> str:
    return line.rstrip("\r").strip()


def _scan(lines: list[str]) -> tuple[str, int, int]:
    """("absent" | "present" | "partial", begin index, end index) of the one block in `lines`."""
    begins = [i for i, line in enumerate(lines) if _norm(line) == BEGIN_MARK]
    ends = [i for i, line in enumerate(lines) if _norm(line) == END_MARK]
    if not begins and not ends:
        return "absent", -1, -1
    if len(begins) == 1 and len(ends) == 1 and begins[0] < ends[0]:
        return "present", begins[0], ends[0]
    return "partial", -1, -1


def _read_exclude(path: Path) -> tuple[str | None, str]:
    """(text, "") of the exclude file ("" when it does not exist yet), or (None, why it is refused)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "", ""
    except OSError as exc:
        return None, f"{path} cannot be examined ({exc.__class__.__name__})"
    if _is_link(path) or not stat.S_ISREG(st.st_mode):
        return None, f"{path} is not a plain file (a link is refused)"
    if st.st_size > MAX_EXCLUDE_BYTES:
        return None, f"{path} is larger than {MAX_EXCLUDE_BYTES // 1000} KB"
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_EXCLUDE_BYTES + 1)
    except OSError as exc:
        return None, f"{path} cannot be read ({exc.__class__.__name__})"
    if len(data) > MAX_EXCLUDE_BYTES:
        return None, f"{path} is larger than {MAX_EXCLUDE_BYTES // 1000} KB"
    return data.decode("utf-8", "surrogateescape"), ""


def block_state(exclude: Path | str) -> str:
    """ "absent", "present" or "partial" (a half-present block) for the file; "refused" when it cannot be read."""
    text, why = _read_exclude(Path(exclude))
    if text is None:
        return "refused"
    return _scan(text.split("\n"))[0]


def _atomic_write(path: Path, text: str) -> None:
    import tempfile

    folder = path.parent
    if not os.path.lexists(folder):
        os.mkdir(folder)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".hr-excl-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8", "surrogateescape"))
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _writable(path: Path) -> str:
    """Why the exclude file cannot be written, "" when it can: a read-only file, or a folder one cannot write to."""
    if os.path.lexists(path):
        if not os.access(path, os.W_OK):
            return f"{path} is read-only"
    else:
        parent = path.parent
        probe = parent if os.path.lexists(parent) else parent.parent
        if not os.access(probe, os.W_OK):
            return f"{probe} is not writable"
    return ""


def add_block(exclude: Path | str, entries: tuple[str, ...] = PRIVATE_ENTRIES) -> ExcludeResult:
    """Add the marked block listing `entries` to the exclude file. Idempotent: "already" when it is there with these
    entries, "updated" when a complete block held other lines, "added" otherwise. A half-present block, an unreadable,
    oversized, read-only or linked file: nothing is written (state "partial" or "refused", `reason` says why). Never raises."""
    path = Path(exclude)
    try:
        text, why = _read_exclude(path)
        if text is None:
            return ExcludeResult(False, "refused", why, path)
        eol = "\r\n" if "\r\n" in text else "\n"
        lines = text.split("\n")
        state, begin, end = _scan(lines)
        if state == "partial":
            return ExcludeResult(
                False,
                "partial",
                f"{path} has a half-present claude-hr block (one marker, or markers out of order); fix it by hand",
                path,
            )
        block = [BEGIN_MARK, *entries, END_MARK]
        if state == "present":
            inner = [_norm(x) for x in lines[begin + 1 : end]]
            if inner == list(entries):
                return ExcludeResult(True, "already", "", path)
            problem = _writable(path)
            if problem:
                return ExcludeResult(False, "refused", problem, path)
            tail = "\r" if lines[end].endswith("\r") else ""
            new = lines[:begin] + [line + tail for line in block] + lines[end + 1 :]
            _atomic_write(path, "\n".join(new))
            return ExcludeResult(True, "updated", "", path)
        problem = _writable(path)
        if problem:
            return ExcludeResult(False, "refused", problem, path)
        if text and not text.endswith("\n"):
            text += eol
        new_text = text + "".join(line + eol for line in block)
        _atomic_write(path, new_text)
        return ExcludeResult(True, "added", "", path)
    except (OSError, ValueError) as exc:
        return ExcludeResult(
            False, "refused", f"{path} cannot be written ({exc.__class__.__name__})", path
        )


def remove_block(exclude: Path | str) -> ExcludeResult:
    """Remove the marked block (the markers and every line between them) from the exclude file: "removed", or "absent"
    when there was none. A half-present block or an unusable file is left alone (state "partial" / "refused")."""
    path = Path(exclude)
    try:
        text, why = _read_exclude(path)
        if text is None:
            return ExcludeResult(False, "refused", why, path)
        lines = text.split("\n")
        state, begin, end = _scan(lines)
        if state == "absent":
            return ExcludeResult(True, "absent", "", path)
        if state == "partial":
            return ExcludeResult(
                False,
                "partial",
                f"{path} has a half-present claude-hr block; remove the marker lines by hand",
                path,
            )
        problem = _writable(path)
        if problem:
            return ExcludeResult(False, "refused", problem, path)
        _atomic_write(path, "\n".join(lines[:begin] + lines[end + 1 :]))
        return ExcludeResult(True, "removed", "", path)
    except (OSError, ValueError) as exc:
        return ExcludeResult(
            False, "refused", f"{path} cannot be written ({exc.__class__.__name__})", path
        )


# ---- the whole fail-closed step -------------------------------------------------------------------------------------


@dataclass
class Prepared:
    """The outcome of `prepare_private`: ok means the exclude block is written and git confirms both paths are ignored, so
    files may be created. Otherwise nothing was left behind and `reason` says why (`code` is the machine-readable form)."""

    ok: bool
    reason: str = ""
    code: str = ""  # no-git-dir | tracked | exclude | not-ignored | git-unavailable
    location: GitLocation | None = None
    block: str = ""  # added | updated | already
    notes: list[str] = field(default_factory=list)

    @property
    def exclude(self) -> Path | None:
        return self.location.exclude if self.location else None


def prepare_private(top: Path | str, *, entries: tuple[str, ...] = PRIVATE_ENTRIES) -> Prepared:
    """Locate the exclude file, refuse when files are tracked at the private paths, write the block, then ask git to
    confirm that both paths are ignored. A block this call added is taken out again when git does not confirm, so a
    refusal leaves nothing behind."""
    loc, why = locate(top)
    if loc is None:
        return Prepared(False, why, "no-git-dir")
    tracked, problem = tracked_conflicts(loc.top)
    if problem:
        return Prepared(False, problem, "git-unavailable", loc)
    if tracked:
        shown = ", ".join(tracked[:3]) + (" ..." if len(tracked) > 3 else "")
        return Prepared(
            False,
            f"files are tracked by git at the private paths ({shown}): this repository carries them itself",
            "tracked",
            loc,
        )
    result = add_block(loc.exclude, entries)
    if not result.ok:
        return Prepared(False, result.reason, "exclude", loc)
    block = result.state
    ignored, detail = check_ignored(loc.top)
    if ignored is not True:
        if block in ("added", "updated"):
            remove_block(loc.exclude)  # leave no half-done state behind
        if ignored is None:
            return Prepared(False, detail, "git-unavailable", loc)
        return Prepared(
            False,
            f"git does not ignore {detail} even with the exclude entry (a '!' rule in the repository's own .gitignore, "
            "or an exclude file git does not read)",
            "not-ignored",
            loc,
        )
    return Prepared(True, "", "", loc, block)


def verify_private(top: Path | str) -> tuple[bool | None, str]:
    """For a session start or `eng doctor`: are the private paths still ignored? (True, "") yes, (False, which) a path became
    visible (the exclude entry vanished, or a .gitignore rule now wins), (None, why) git could not answer."""
    return check_ignored(top)


# ---- the no-auto marker ---------------------------------------------------------------------------------------------


def no_auto_path(common_dir: Path | str) -> Path:
    return Path(common_dir) / STATE_FOLDER / NO_AUTO_NAME


def has_no_auto(common_dir: Path | str) -> bool:
    try:
        path = no_auto_path(common_dir)
        return _is_file(path) and not _is_link(path.parent)
    except OSError:
        return False


def write_no_auto(common_dir: Path | str) -> bool:
    """Create the empty marker (and its folder when missing); True when it is there afterwards. Best effort, never raises."""
    try:
        folder = Path(common_dir) / STATE_FOLDER
        if _is_link(folder):
            return False
        if not os.path.lexists(folder):
            os.mkdir(folder, 0o700)
        if not _is_dir(folder):
            return False
        path = folder / NO_AUTO_NAME
        if _is_link(path):
            return False
        with open(path, "ab"):
            pass
        return _is_file(path)
    except (OSError, ValueError):
        return False


def remove_no_auto(common_dir: Path | str) -> bool:
    """Remove the marker; True when it is gone afterwards. Never raises."""
    try:
        path = no_auto_path(common_dir)
        if _is_link(path.parent):
            return False
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return not os.path.lexists(path)
    except OSError:
        return False
