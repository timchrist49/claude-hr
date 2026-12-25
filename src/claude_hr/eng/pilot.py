"""The versioned pilot package of claude-hr: build it, and preview, apply, check and roll it back on a worker.

The machine that receives the package does not have the new claude-hr yet, so this file is standard library only and runs on
its own from the unpacked package (``python3 -I pilot.py <command>``) as well as being importable as ``claude_hr.eng.pilot``
(docs/ENGINEERING.md, section 10). Entry points, each also a command of the CLI at the bottom:

* ``build(repo, out_dir, number=1)``: ``claude-hr-worker-v9-pilot-N.tar.gz`` and its ``.sha256`` from a clean commit (git
  archive of HEAD, so untracked files can never get in), with PILOT.md, this file, MANIFEST.sha256 and BUILD.json. The archive is
  deterministic: sorted entries, the commit time as every mtime, owner 0 with no names, modes 0644/0755, gzip mtime 0.
* ``preview(package, expected_sha256=...)``: changes nothing. Checks the digest given out of band, extracts into a fresh
  temporary folder with a safe extractor, checks the manifest and says what apply would replace and what it leaves.
* ``apply(package, expected_sha256=..., profile=None)`` (``profile`` is accepted and ignored since 0.7.0): lock, journal, snapshot of the current install, the normal installer
  (``install.sh --local`` / ``install.ps1 -Local``), health; any failure after the snapshot restores it.
* ``health()``: the installed version, the hook, the three launcher names, the engineering plugin,
  ``claude --version``, and the ``claudehr-omni`` launcher unchanged since the snapshot.
* ``rollback(profile_only=False)``: restores the newest snapshot (the repo folder with its .git, the tool reinstalled from it);
  code only, plugins are left alone. ``rollback(profile_only=True)`` is a true no-op since 0.7.0 (no lock, no snapshot, no
  journal touched): the old "remove only the engineering plugin" command must never roll the code back.

Limits: every location comes from the environment given (CLAUDE_HR_HOME, CLAUDE_HR_USER_HOME, CLAUDE_CONFIG_DIR, UV_TOOL_DIR,
UV_TOOL_BIN_DIR, HOME or USERPROFILE). pilot.py itself never writes config.toml, settings, memory or projects: the installer and
claude-hr-ctl do what they always do. The
``claudehr-omni`` launcher is only hashed, never run or changed. The real tool folders are not copied into a snapshot; rollback
reinstalls the tool from the snapshot of the repo folder. With CLAUDE_HR_PILOT_SANDBOX=1 the installer steps refuse to run unless
the tool folders and the claude-hr and Claude homes are redirected. CLAUDE_HR_PILOT_CRASH_AT=<step> makes a step exit with code
99 right after its journal entry (tests of an interrupted apply; the next apply or rollback finishes or undoes it).
On Windows run it with a Python of the system, not the one of claude-hr's own tool environment, which the installer replaces.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

if __package__:  # imported as claude_hr.eng.pilot: the CLI catches EngError for every refusal
    from .errors import EngError as _Base
else:  # standalone copy inside the package: the same shape, nothing imported

    class _Base(ValueError):  # type: ignore[no-redef]
        def __init__(self, message: str, *, code: str = "error", hint: str = "") -> None:
            super().__init__(message)
            self.code = code
            self.hint = hint

        def __str__(self) -> str:
            base = super().__str__()
            return f"{base} ({self.hint})" if self.hint else base


class PilotError(_Base):
    """A refusal or a failure the pilot cannot get past; ``code`` names it (tests match on it), the CLI exits 2."""


PACKAGE_PREFIX = "claude-hr-worker-v9-pilot-"
PACKAGE_RE = re.compile(r"claude-hr-worker-v9-pilot-([1-9][0-9]{0,3})\Z")
FORMAT = 1  # of BUILD.json
STEPS = ("verified", "extracted", "snapshot", "installing", "health", "done")
ROLLBACK_STEPS = ("restoring", "reinstalling", "done")
OLD_STEPS = ("profile",)  # journals of 0.4 to 0.6 may end at this step; it is read, never written
LAUNCHERS = ("claude-hr", "claude-hr-ctl", "claude-hr-hook")
ENG_PLUGIN = "hr-engineering@claude-hr"
OMNI_LAUNCHER = "claudehr-omni"  # only hashed and reported: nothing here runs or changes it
ROUTING_WORDS = (
    "BASE_URL",
    "GATEWAY",
    "OMNI",
    "PROXY",
)  # an env key of settings.json with one of these looks like routing
KEEP_SNAPSHOTS = 3
CRASH_ENV = "CLAUDE_HR_PILOT_CRASH_AT"
SANDBOX_ENV = "CLAUDE_HR_PILOT_SANDBOX"
SANDBOX_REQUIRED = ("UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "CLAUDE_HR_HOME", "CLAUDE_CONFIG_DIR")
PROFILE_NOTE = "note: --profile is ignored; claude-hr has one setup since 0.7.0"
PROFILE_ONLY_NOOP = "nothing to do: --profile-only is ignored since 0.7.0"
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[.+-][0-9A-Za-z.+-]+)?)")

# Limits of the safe extractor: the package is a few megabytes, these only stop a hostile or broken archive.
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_MEMBERS = 50_000
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_NAME_CHARS = 1024
_STREAM_SLACK = 64 * 1024 * 1024  # headers and padding above the sum of the member sizes
_WINDOWS_RESERVED = (
    {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    | {f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}
    | {f"{p}{s}" for p in ("com", "lpt") for s in "¹²³"}  # superscript digits are devices too
)
_SNAPSHOT_NAME = re.compile(
    r"[0-9]{1,9}\Z"
)  # str.isdigit() also accepts superscripts and other scripts' digits

Runner = Callable[[list, dict, str], int]


# ---- reports ------------------------------------------------------------------------------------------------------------
@dataclass
class BuildResult:
    path: Path
    sha256: str
    version: str
    commit: str
    sha256_path: Path | None = None
    package_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "sha256": self.sha256,
            "version": self.version,
            "commit": self.commit,
            "sha256_path": str(self.sha256_path or ""),
            "package_name": self.package_name,
        }

    def render(self) -> str:
        return (
            f"{self.sha256}  {self.path.name}\n"
            f"package: {self.path}\n"
            f"digest file: {self.sha256_path}\n"
            f"version {self.version}, commit {self.commit}\n"
            "Send the digest to the worker out of band; apply refuses without it.\n"
        )


@dataclass
class HealthItem:
    name: str
    ok: bool
    reason: str


@dataclass
class HealthReport:
    items: list[HealthItem]
    expected_version: str = ""

    @property
    def ok(self) -> bool:
        return all(i.ok for i in self.items)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "expected_version": self.expected_version,
            "items": [asdict(i) for i in self.items],
        }

    def render(self) -> str:
        lines = [f"[{'ok ' if i.ok else 'FAIL'}] {i.name}: {i.reason}" for i in self.items]
        lines.append("healthy" if self.ok else "NOT healthy")
        return "\n".join(lines) + "\n"


@dataclass
class PreviewReport:
    package: str
    sha256: str
    package_name: str
    version: str
    commit: str
    branch: str
    commit_date: str
    files: int
    installed_version: str
    installed_detail: str
    relation: str
    already_installed: bool
    replaces: list[str]
    leaves: list[str]
    omni: dict[str, str]
    reapplies: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def render(self) -> str:
        out = [
            f"package {self.package_name}: digest verified, manifest verified ({self.files} files)",
            f"  version {self.version}, commit {self.commit} ({self.branch or 'detached'}, {self.commit_date})",
            f"installed: {self.installed_version or 'none'} ({self.installed_detail}); this would be: {self.relation}",
        ]
        if self.already_installed:
            out.append("this digest is already installed: apply would do nothing")
        out.append("apply would replace:")
        out += [f"  - {r}" for r in self.replaces]
        out.append("apply re-applies (the normal installer runs claude-hr setup):")
        out += [f"  - {r}" for r in self.reapplies]
        out.append("apply never touches:")
        out += [f"  - {r}" for r in self.leaves]
        if self.omni:
            out += [f"  {OMNI_LAUNCHER}: {p} sha256 {h}" for p, h in sorted(self.omni.items())]
        out.append("Nothing was changed.")
        return "\n".join(out) + "\n"


@dataclass
class ApplyReport:
    status: str  # installed | already installed | restored | restore-failed
    sha256: str
    version: str
    commit: str
    package_name: str
    snapshot: int | None = None
    message: str = ""
    recovered: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    health: HealthReport | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("installed", "already installed")

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in asdict(self).items() if k != "health"}
        d["ok"] = self.ok
        d["health"] = self.health.to_dict() if self.health else None
        return d

    def render(self) -> str:
        out = [f"recovered: {r}" for r in self.recovered]
        out += [f"ran: {c}" for c in self.commands]
        if self.health:
            out.append(self.health.render().rstrip("\n"))
        out.append(f"{self.status}: {self.message}")
        return "\n".join(out) + "\n"


@dataclass
class RollbackReport:
    ok: bool
    snapshot: int | None
    message: str = ""
    restored: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    left: list[str] = field(
        default_factory=list
    )  # what a rollback does not undo, and the commands to do it by hand

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def render(self) -> str:
        out = [f"recovered: {r}" for r in self.recovered]
        out += [f"ran: {c}" for c in self.commands]
        out += [f"restored: {r}" for r in self.restored]
        if self.ok and self.message.startswith(PROFILE_ONLY_NOOP):
            out.append(self.message)
        else:
            out.append(("rolled back: " if self.ok else "ROLLBACK FAILED: ") + self.message)
        if self.ok:
            out += self.left
        return "\n".join(out) + "\n"


# ---- small helpers ------------------------------------------------------------------------------------------------------
def _sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path | str, limit: int = MAX_PACKAGE_BYTES) -> str:
    import hashlib

    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            size += len(chunk)
            if size > limit:
                raise PilotError(f"{path} is larger than {limit} bytes", code="archive-too-large")
            h.update(chunk)
    return h.hexdigest()


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rmtree(path: Path | str) -> None:
    """Delete a file or a folder tree, read-only files included (git objects on Windows). A missing path is fine."""
    import shutil
    import stat

    p = str(path)
    if not os.path.lexists(p):
        return
    if os.path.islink(p) or not os.path.isdir(p):
        os.unlink(p)
        return

    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(p, onexc=retry)
    else:  # pragma: no cover - Python 3.11
        shutil.rmtree(p, onerror=retry)


def _copytree(src: Path, dst: Path) -> None:
    import shutil

    shutil.copytree(src, dst, symlinks=True)


def _tree_hash(root: Path) -> str:
    """One digest of every file below `root` (relative name, then content); used to say whether a folder changed."""
    import hashlib

    h = hashlib.sha256()
    if not root.is_dir():
        return ""
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            p = Path(base, name)
            rel = p.relative_to(root).as_posix()
            h.update(rel.encode("utf-8") + b"\0")
            if p.is_symlink():
                h.update(b"link:" + os.readlink(p).encode("utf-8"))
            else:
                h.update(_sha256_file(p, MAX_TOTAL_BYTES).encode())
    return h.hexdigest()


def _norm_digest(value: object) -> str:
    text = str(value or "").strip().lower()
    if not text:
        raise PilotError(
            "the expected sha256 of the package is required, from a channel other than the package itself",
            code="digest-required",
            hint="pass --sha256 <64 hex> as the builder reported it; the .sha256 file next to the package does not count",
        )
    if not DIGEST_RE.match(text):
        raise PilotError(f"not a sha256 digest: {text[:80]!r}", code="digest-required")
    return text


def _quote(argv: list[str]) -> str:
    out = []
    for a in argv:
        s = str(a)
        out.append(
            s
            if s and re.fullmatch(r"[A-Za-z0-9_./:=@%+,\\-]+", s)
            else '"' + s.replace('"', '\\"') + '"'
        )
    return " ".join(out)


def _version_tuple(v: str) -> tuple[int, ...]:
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else ()


# ---- locations ----------------------------------------------------------------------------------------------------------
class _Paths:
    """Every location the pilot reads or writes, from the environment given (never from the process's own)."""

    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        if os.name == "nt":
            user = env.get("CLAUDE_HR_USER_HOME") or env.get("USERPROFILE") or env.get("HOME")
        else:
            user = env.get("CLAUDE_HR_USER_HOME") or env.get("HOME") or env.get("USERPROFILE")
        self.user_home = Path(user) if user else Path.home()
        self.hr_home = Path(env.get("CLAUDE_HR_HOME") or self.user_home / ".claude-hr")
        cfg = env.get("CLAUDE_CONFIG_DIR")
        self.claude_home = Path(cfg).expanduser() if cfg else self.user_home / ".claude"
        self.repo = self.hr_home / "repo"
        self.config = self.hr_home / "config.toml"
        self.pilot = self.hr_home / "pilot"
        self.snapshots = self.pilot / "snapshots"
        self.staging = self.pilot / "staging"
        self.journal = self.pilot / "journal.json"
        self.lock = self.pilot / "lock"
        self.installed = self.pilot / "installed.json"
        self.tool_dir = env.get("UV_TOOL_DIR") or "the uv tool folder (uv tool dir)"

    def search_dirs(self) -> list[Path]:
        """Where the commands are looked for: the uv tool bin folder first, then PATH. Only absolute folders: a relative
        PATH entry (or the current folder, which Windows would search first) could hold a planted program."""
        first = self.env.get("UV_TOOL_BIN_DIR") or self.env.get("XDG_BIN_HOME") or ""
        cands = [first, str(self.user_home / ".local" / "bin")]
        cands += (self.env.get("PATH") or "").split(os.pathsep)
        out: list[Path] = []
        seen: set[str] = set()
        for c in cands:
            c = c.strip().strip('"')
            if not c or not os.path.isabs(c):
                continue
            key = os.path.normcase(os.path.abspath(c))
            if key not in seen:
                seen.add(key)
                out.append(Path(c))
        return out

    def fixed_dirs(self) -> list[Path]:
        """The folders a routing launcher lives in whatever PATH the calling process has: the uv tool bin folder (where the
        claude-hr launchers are), ~/.local/bin and ~/.claude-hr/bin. Never the rest of PATH: a record that depended on it
        would turn health red when a cron job or a non-login ssh has another PATH, or when an unrelated tool is updated."""
        first = self.env.get("UV_TOOL_BIN_DIR") or self.env.get("XDG_BIN_HOME") or ""
        cands = [first, str(self.user_home / ".local" / "bin"), str(self.hr_home / "bin")]
        return [
            Path(c)
            for c in dict.fromkeys(c.strip().strip('"') for c in cands)
            if c and os.path.isabs(c)
        ]

    def which(self, name: str) -> str | None:
        exts = (".exe", ".cmd", ".bat", ".com") if os.name == "nt" else ("",)
        for d in self.search_dirs():
            for ext in exts:
                p = d / (name + ext)
                if p.is_file() and (os.name == "nt" or os.access(p, os.X_OK)):
                    return str(p)
        return None

    def child_env(self) -> dict[str, str]:
        env = {k: v for k, v in self.env.items() if k != CRASH_ENV}
        env["CLAUDE_HR_NO_MODIFY_PATH"] = "1"
        return env


def _env(env: dict[str, str] | None) -> dict[str, str]:
    return {str(k): str(v) for k, v in (os.environ if env is None else env).items()}


def _sandboxed(env: dict[str, str]) -> bool:
    return env.get(SANDBOX_ENV) == "1"


def _guard_sandbox(env: dict[str, str]) -> None:
    if not _sandboxed(env):
        return
    missing = [k for k in SANDBOX_REQUIRED if not env.get(k)]
    if missing:
        raise PilotError(
            f"{SANDBOX_ENV}=1 but {', '.join(missing)} is not set: the installer would reach the real folders",
            code="sandbox-unsafe",
            hint="point every one of them at the sandbox, or unset the sandbox flag on a real worker",
        )


# ---- read-only probes ---------------------------------------------------------------------------------------------------
def _probe(
    argv: list[str], env: dict[str, str], *, stdin: bytes | None = None, timeout: float = 60
) -> tuple[int, str]:
    """Run a read-only command (`--version`) and return (exit code, output). Never raises."""
    import subprocess

    try:
        run = subprocess.run(
            argv,
            input=stdin if stdin is not None else b"",
            capture_output=True,
            env=env,
            timeout=timeout,
            creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
        )
    except subprocess.TimeoutExpired:
        return 124, f"no answer within {timeout:.0f} s"
    except OSError as exc:
        return 126, f"could not start: {exc}"
    text = (run.stdout + b"\n" + run.stderr).decode("utf-8", errors="replace").strip()
    return run.returncode, text


def _installed_version(P: _Paths) -> tuple[str, str]:
    ctl = P.which("claude-hr-ctl")
    if not ctl:
        return "", "claude-hr-ctl was not found in the uv tool folder or on PATH"
    rc, text = _probe([ctl, "--version"], P.child_env())
    m = VERSION_RE.search(text)
    if rc != 0 or not m:
        return "", f"{ctl} --version failed ({rc}): {text[:200]}"
    return m.group(1), f"{ctl} --version"


def _uv_tool_list(P: _Paths) -> str:
    uv = P.which("uv")
    if not uv:
        return "uv was not found on the search path\n"
    rc, text = _probe([uv, "tool", "list"], P.child_env())
    return f"$ uv tool list (exit {rc})\n{text}\n"


def _enabled_plugins(P: _Paths) -> dict:
    data = _read_json(P.claude_home / "settings.json")
    plugins = data.get("enabledPlugins")
    return plugins if isinstance(plugins, dict) else {}


def _omni(P: _Paths) -> dict[str, str]:
    """sha256 of every claudehr-omni launcher file on the search path. Looked at only: never run, never changed."""
    found: dict[str, str] = {}
    for d in [*P.search_dirs(), P.hr_home / "bin"]:
        for ext in ("", ".cmd", ".bat", ".ps1", ".exe", ".sh"):
            p = d / (OMNI_LAUNCHER + ext)
            try:
                if p.is_file():
                    found.setdefault(str(p), _sha256_file(p))
            except (OSError, PilotError):
                found.setdefault(str(p), "unreadable")
    return found


def _routing(P: _Paths) -> dict:
    """What a routed worker depends on, without reading a secret: the NAMES (never the values) of the settings.json env keys
    that look like routing (ROUTING_WORDS), the sha256 of every launcher or user unit file with 'omni' in its name (the exact
    claudehr-omni launcher is _omni's), and the names of the user systemd units with 'proxy' or 'omni' in theirs. Only the
    FIXED folders are looked in (`_Paths.fixed_dirs` and the systemd user unit folders), never every PATH folder, and the
    record names them (`dirs`) so a later comparison counts only folders both runs looked in. A file is read only to hash it
    (the hash is kept, never the content), and a unit with 'proxy' in its name is recorded by name alone. Looked at only:
    nothing here runs, starts, stops or changes any of it."""
    env = _read_json(P.claude_home / "settings.json").get("env")
    keys = sorted(
        str(k)
        for k in (env if isinstance(env, dict) else {})
        if any(w in str(k).upper() for w in ROUTING_WORDS)
    )
    unit_dirs = [P.user_home / ".config" / "systemd" / "user"]
    xdg = P.env.get("XDG_CONFIG_HOME") or ""
    if xdg and os.path.isabs(xdg):
        unit_dirs.append(Path(xdg) / "systemd" / "user")
    hashes: dict[str, str] = {}
    units: set[str] = set()
    seen: set[str] = set()
    for d in [*P.fixed_dirs(), *unit_dirs]:
        key = os.path.normcase(os.path.abspath(d))
        if key in seen:
            continue
        seen.add(key)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            low = name.lower()
            if d in unit_dirs and ("proxy" in low or "omni" in low):
                units.add(name)
            if "omni" in low and low.split(".")[0] != OMNI_LAUNCHER:
                p = Path(d, name)
                try:
                    if p.is_file():
                        hashes.setdefault(str(p), _sha256_file(p))
                except (OSError, PilotError):
                    hashes.setdefault(str(p), "unreadable")
    return {
        "env_keys": keys,
        "files": hashes,
        "units": sorted(units),
        "dirs": sorted({os.path.abspath(d) for d in [*P.fixed_dirs(), *unit_dirs]}),
    }


def _routing_changes(before: dict, now: dict) -> list[str]:
    out: list[str] = []
    for key, label in (("env_keys", "settings.json env key"), ("units", "unit")):
        a, b = set(before.get(key) or []), set(now.get(key) or [])
        out += [f"{label} {n} is gone" for n in sorted(a - b)]
        out += [f"{label} {n} is new" for n in sorted(b - a)]
    fa, fb = before.get("files") or {}, now.get("files") or {}
    # only a folder both runs looked in can say a file is gone or new (a run with another environment looked elsewhere)
    looked = (
        {os.path.normcase(d) for d in now["dirs"]} if isinstance(now.get("dirs"), list) else None
    )
    if looked is not None and isinstance(before.get("dirs"), list):
        looked &= {os.path.normcase(d) for d in before["dirs"]}
    for p in sorted(set(fa) | set(fb)):
        if looked is not None and os.path.normcase(os.path.dirname(p)) not in looked:
            continue
        if fa.get(p) != fb.get(p):
            out.append(f"{p} is {'gone' if p not in fb else 'new' if p not in fa else 'changed'}")
    return out


def _modified_files(P: _Paths, manifest: object) -> list[str]:
    """The files of the installed source folder that differ from the package manifest {relative name: sha256}: changed,
    replaced by a link, or missing. A file that is not in the manifest is not a change. Reads only; a name that could leave
    the folder is counted as changed, never opened."""
    if not isinstance(manifest, dict):
        return []
    bad: list[str] = []
    for rel, want in sorted(manifest.items()):
        try:
            _check_rel(str(rel))
            p = P.repo / str(rel)
            ok = not p.is_symlink() and p.is_file() and _sha256_file(p, MAX_MEMBER_BYTES) == want
        except (OSError, PilotError):
            ok = False
        if not ok:
            bad.append(str(rel))
    return bad


def _names(items: list[str], limit: int = 10) -> str:
    return ", ".join(items[:limit]) + (
        f" and {len(items) - limit} more" if len(items) > limit else ""
    )


# ---- build --------------------------------------------------------------------------------------------------------------
def _git(
    top: Path | str, *args: str, check: bool = True, input_bytes: bytes | None = None
) -> tuple[int, bytes]:
    import subprocess

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    # the bytes of the archive must not depend on this machine's line-ending settings
    argv = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(top), *args]
    try:
        run = subprocess.run(
            argv,
            capture_output=True,
            env=env,
            timeout=600,
            input=input_bytes if input_bytes is not None else b"",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PilotError(f"git could not run: {exc}", code="git-failed") from None
    if check and run.returncode != 0:
        msg = run.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise PilotError(f"git {' '.join(args[:2])} failed: {msg}", code="git-failed")
    return run.returncode, run.stdout


def _committed(top: Path, rel: str) -> bytes | None:
    rc, out = _git(top, "show", f"HEAD:{rel}", check=False)
    return out if rc == 0 else None


def _source_entries(top: Path) -> list[tuple[str, int, bytes]]:
    """(path, mode, bytes) of every file of HEAD: the committed blobs themselves (`git ls-tree` and `git cat-file`), not
    `git archive`, which would apply this machine's smudge filters, `ident` and `export-subst` rules (the local
    `.git/info/attributes` and config are not part of the commit). Untracked files cannot be in it."""
    _rc, listing = _git(top, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    wanted: list[tuple[str, int, str]] = []
    for rec in listing.split(b"\0"):
        if not rec:
            continue
        meta, _, raw = rec.partition(b"\t")
        try:
            mode, kind, oid = meta.decode("ascii").split()
            path = raw.decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            raise PilotError(
                "the commit holds a path that is not UTF-8 text", code="unsafe-member"
            ) from None
        if mode == "120000" or mode == "160000" or kind != "blob":
            raise PilotError(
                f"the commit holds a link or a submodule ({path[:200]}); the package carries regular files only",
                code="link-in-source",
            )
        wanted.append((path, 0o755 if mode == "100755" else 0o644, oid))
    entries: list[tuple[str, int, bytes]] = []
    if not wanted:
        return entries
    _rc, blobs = _git(
        top,
        "cat-file",
        "--batch",
        input_bytes="".join(f"{oid}\n" for _p, _m, oid in wanted).encode("ascii"),
    )
    pos = total = 0
    for path, mode, oid in wanted:
        end = blobs.find(b"\n", pos)
        head = blobs[pos:end].split() if end >= 0 else []
        if len(head) != 3 or head[0].decode("ascii", "replace") != oid or head[1] != b"blob":
            raise PilotError(f"git did not return the blob of {path[:200]}", code="git-failed")
        size = int(head[2])
        body = blobs[end + 1 : end + 1 + size]
        if len(body) != size:
            raise PilotError(f"git returned a short blob for {path[:200]}", code="git-failed")
        pos = end + 1 + size + 1  # the LF after the content
        total += size
        if total > MAX_TOTAL_BYTES:
            raise PilotError(
                "the commit is larger than the package limit", code="archive-too-large"
            )
        entries.append((path, mode, body))
    return entries


def build(repo: Path | str, out_dir: Path | str, *, number: int = 1) -> BuildResult:
    """Write claude-hr-worker-v9-pilot-<number>.tar.gz and its .sha256 into `out_dir` from HEAD of `repo` (clean only)."""
    import gzip
    import tarfile

    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 9999:
        raise PilotError(f"the package number must be 1 to 9999, not {number!r}", code="bad-number")
    rc, out = _git(repo, "rev-parse", "--show-toplevel", check=False)
    if rc != 0:
        raise PilotError(f"{repo} is not inside a git work tree", code="not-a-repo")
    top = Path(out.decode("utf-8", errors="replace").strip())
    if _git(top, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)[0] != 0:
        raise PilotError(
            "HEAD has no commit yet (unborn branch): nothing to package", code="unborn-head"
        )
    _rc, status = _git(top, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    if status.strip(b"\0"):
        names = [n.decode("utf-8", errors="replace")[3:] for n in status.split(b"\0") if n][:5]
        raise PilotError(
            f"the work tree has uncommitted changes ({', '.join(names)}): the package must be the commit",
            code="dirty-tree",
            hint="commit or stash them first; untracked files are fine, they are never packaged",
        )
    commit = _git(top, "rev-parse", "HEAD")[1].decode().strip()
    tree = _git(top, "rev-parse", "HEAD^{tree}")[1].decode().strip()
    rc, br = _git(top, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    branch = br.decode("utf-8", errors="replace").strip() if rc == 0 else ""
    ctime = int(_git(top, "show", "-s", "--format=%ct", "HEAD")[1].decode().strip())
    cdate = _git(top, "show", "-s", "--format=%cI", "HEAD")[1].decode().strip()
    init = _committed(top, "src/claude_hr/__init__.py") or b""
    m = re.search(rb"""^__version__\s*=\s*["']([^"']+)["']""", init, re.M)
    if not m:
        raise PilotError("src/claude_hr/__init__.py of HEAD has no __version__", code="no-version")
    version = m.group(1).decode()

    name = f"{PACKAGE_PREFIX}{number}"
    files: dict[str, tuple[int, bytes]] = {}
    for rel, mode, body in _source_entries(top):
        files[f"source/{rel}"] = (mode, body)
    # the package is reproducible from the commit alone: the script the worker runs and its notes are the COMMITTED copies,
    # never the running file (which may be modified, untracked or from another checkout)
    pilot_py = _committed(top, "src/claude_hr/eng/pilot.py")
    pilot_md = _committed(top, "src/claude_hr/data/eng/PILOT.md")
    if not pilot_py or not pilot_md:
        raise PilotError(
            "HEAD does not hold src/claude_hr/eng/pilot.py and src/claude_hr/data/eng/PILOT.md",
            code="not-committed",
            hint="commit both files first: the package carries the committed copies only",
        )
    files["pilot.py"] = (0o644, pilot_py)
    files["PILOT.md"] = (0o644, pilot_md)
    info = {
        "format": FORMAT,
        "package": name,
        "number": number,
        "version": version,
        "commit": commit,
        "tree": tree,
        "branch": branch,
        "commit_date": cdate,
        "commit_time": ctime,
    }
    files["BUILD.json"] = (0o644, _dumps(info).encode("utf-8"))
    manifest = "".join(f"{_sha256_bytes(files[rel][1])}  {rel}\n" for rel in sorted(files))
    files["MANIFEST.sha256"] = (0o644, manifest.encode("utf-8"))

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel in sorted(files):
            mode, body = files[rel]
            ti = tarfile.TarInfo(f"{name}/{rel}")
            ti.size, ti.mtime, ti.mode = len(body), ctime, mode
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            ti.type = tarfile.REGTYPE
            tf.addfile(ti, io.BytesIO(body))
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    blob = packed.getvalue()
    digest = _sha256_bytes(blob)
    out_path = Path(out_dir) / f"{name}.tar.gz"
    sha_path = Path(out_dir) / f"{name}.tar.gz.sha256"
    _write_atomic(out_path, blob)
    _write_atomic(sha_path, f"{digest}  {out_path.name}\n".encode())
    return BuildResult(out_path, digest, version, commit, sha_path, name)


# ---- verify and extract -------------------------------------------------------------------------------------------------
def _check_rel(name: str) -> list[str]:
    """The parts of a relative archive path, or a PilotError when it could land outside the folder or break on Windows."""
    bad = (
        not name
        or len(name) > MAX_NAME_CHARS
        or name.startswith(("/", "\\"))
        or "\\" in name
        or ":" in name
        or re.search(r"[\x00-\x1f\x7f]", name) is not None
    )
    parts = name.split("/")
    for part in parts:
        stem = part.split(".")[0].lower()
        if part in ("", ".", "..") or part.endswith((".", " ")) or stem in _WINDOWS_RESERVED:
            bad = True
    if bad:
        raise PilotError(f"unsafe path in the package: {name[:200]!r}", code="unsafe-member")
    return parts


def _stage(package: Path | str, expected: str, workdir: Path) -> Path:
    """Copy the package into `workdir` while hashing it, and check the digest of exactly the bytes that will be extracted."""
    import hashlib

    src = Path(package)
    if not src.is_file():
        raise PilotError(f"no package file at {src}", code="not-a-package")
    workdir.mkdir(parents=True, exist_ok=True)
    staged = workdir / "package.tar.gz"
    h = hashlib.sha256()
    size = 0
    with open(src, "rb") as fin, open(staged, "wb") as fout:
        while chunk := fin.read(1 << 20):
            size += len(chunk)
            if size > MAX_PACKAGE_BYTES:
                raise PilotError("the package is larger than the limit", code="archive-too-large")
            h.update(chunk)
            fout.write(chunk)
    got = h.hexdigest()
    if got != expected:
        staged.unlink()
        raise PilotError(
            f"the package digest is {got}, the expected one is {expected}: refusing it",
            code="digest-mismatch",
            hint="get the package again; never take the digest from the package or the file next to it",
        )
    return staged


class _CappedReader:
    """A read-only wrapper that ends a decompression bomb with a PilotError after `limit` bytes."""

    def __init__(self, inner: Any, limit: int) -> None:
        self.inner, self.limit, self.used = inner, limit, 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 1 << 20  # never an unbounded read
        data = self.inner.read(min(size, self.limit - self.used + 1))
        self.used += len(data)
        if self.used > self.limit:
            raise PilotError("the package expands to more than the limit", code="archive-too-large")
        return data


def _extract(archive: Path, dest: Path) -> Path:
    """Extract a .tar.gz with no trust in it: one top folder named like a pilot package, regular files and folders only
    (no links, devices or FIFOs), no absolute or climbing path, no two names that differ only by case, size and count
    limits, modes 0644/0755. Returns the top folder."""
    import gzip
    import tarfile
    import zlib

    dest.mkdir(parents=True, exist_ok=True)
    root = os.path.realpath(dest)
    top_name = ""
    seen: set[str] = set()
    count = total = 0
    try:
        # a stream, read through a counter: tarfile reads a whole PAX or GNU long-name header into memory before this loop
        # sees the member, so the cap has to sit under it (a header that claims gigabytes ends here, not in MemoryError)
        with (
            open(archive, "rb") as raw,
            tarfile.open(
                fileobj=_CappedReader(
                    gzip.GzipFile(fileobj=raw, mode="rb"), MAX_TOTAL_BYTES + _STREAM_SLACK
                ),
                mode="r|",
            ) as tf,
        ):
            for m in tf:
                count += 1
                if count > MAX_MEMBERS:
                    raise PilotError("too many entries in the package", code="archive-too-large")
                name = m.name.rstrip("/") if m.isdir() else m.name
                parts = _check_rel(name)
                if not (m.isreg() or m.isdir()):
                    raise PilotError(
                        f"the package holds a link or device: {name[:200]!r}", code="unsafe-member"
                    )
                if not top_name:
                    top_name = parts[0]
                    if not PACKAGE_RE.match(top_name):
                        raise PilotError(
                            f"not a pilot package folder: {top_name!r}", code="not-a-package"
                        )
                if parts[0] != top_name:
                    raise PilotError(
                        "the package has more than one top folder", code="unsafe-member"
                    )
                key = name.casefold()
                if key in seen:
                    raise PilotError(
                        f"two entries with the same name: {name[:200]!r}", code="unsafe-member"
                    )
                seen.add(key)
                target = os.path.join(root, *parts)
                if os.path.commonpath([root, os.path.realpath(os.path.dirname(target))]) != root:
                    raise PilotError(
                        f"{name[:200]!r} would land outside the folder", code="unsafe-member"
                    )
                if m.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                if m.size > MAX_MEMBER_BYTES or total + m.size > MAX_TOTAL_BYTES:
                    raise PilotError(
                        "the package is larger than the limit", code="archive-too-large"
                    )
                total += m.size
                os.makedirs(os.path.dirname(target), exist_ok=True)
                fh = tf.extractfile(m)
                left = m.size
                with open(target, "xb") as out:
                    while left > 0 and fh is not None:
                        chunk = fh.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                if os.name != "nt":
                    os.chmod(target, 0o755 if m.mode & 0o100 else 0o644)
    except (tarfile.TarError, EOFError, OSError, ValueError, zlib.error) as exc:
        if isinstance(exc, PilotError):
            raise
        raise PilotError(
            f"the package cannot be read as a .tar.gz: {exc}", code="bad-archive"
        ) from None
    if not top_name:
        raise PilotError("the package is empty", code="not-a-package")
    return Path(root) / top_name


def _verify_manifest(top: Path) -> int:
    """Every file below `top` but MANIFEST.sha256 is listed once with its sha256, and nothing else is listed."""
    try:
        text = (top / "MANIFEST.sha256").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise PilotError(
            "the package has no readable MANIFEST.sha256", code="manifest-mismatch"
        ) from None
    listed: dict[str, str] = {}
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not m:
            raise PilotError(f"bad MANIFEST.sha256 line: {line[:120]!r}", code="manifest-mismatch")
        _check_rel(m.group(2))
        if m.group(2) in listed:
            raise PilotError(f"MANIFEST.sha256 lists {m.group(2)} twice", code="manifest-mismatch")
        listed[m.group(2)] = m.group(1)
    actual: set[str] = set()
    for base, _dirs, files in os.walk(top):
        for f in files:
            actual.add(Path(base, f).relative_to(top).as_posix())
    actual.discard("MANIFEST.sha256")
    if set(listed) != actual:
        extra = sorted(actual - set(listed))[:5]
        missing = sorted(set(listed) - actual)[:5]
        raise PilotError(
            f"the package does not match its manifest (not listed: {extra}, missing: {missing})",
            code="manifest-mismatch",
        )
    for rel, want in listed.items():
        if _sha256_file(top / rel, MAX_MEMBER_BYTES) != want:
            raise PilotError(
                f"{rel} does not match MANIFEST.sha256: the package was altered",
                code="manifest-mismatch",
            )
    return len(listed)


def _source_manifest(top: Path) -> dict[str, str]:
    """{name: sha256} of every file of the package source, as the installer copies it into the repo folder."""
    out: dict[str, str] = {}
    for line in (top / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines():
        digest, _sep, rel = line.partition("  ")
        if rel.startswith("source/"):
            out[rel[len("source/") :]] = digest
    return out


def _read_build(top: Path) -> dict:
    info = _read_json(top / "BUILD.json")
    ok = (
        info.get("format") == FORMAT
        and info.get("package") == top.name
        and isinstance(info.get("version"), str)
        and VERSION_RE.match(info["version"]) is not None
        and isinstance(info.get("commit"), str)
        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", info["commit"]) is not None
    )
    if not ok:
        raise PilotError(
            "BUILD.json is missing or does not describe this package", code="bad-build-info"
        )
    if (
        not (top / "source" / "install.sh").is_file()
        or not (top / "source" / "install.ps1").is_file()
    ):
        raise PilotError(
            "the package source has no install.sh and install.ps1", code="not-a-package"
        )
    return info


def _open(package: Path | str, expected: str, workdir: Path) -> tuple[Path, dict, int]:
    staged = _stage(package, expected, workdir)
    top = _extract(staged, workdir / "x")
    files = _verify_manifest(top)
    return top, _read_build(top), files


# ---- preview ------------------------------------------------------------------------------------------------------------
def _relation(installed: str, version: str) -> str:
    if not installed:
        return "a first install"
    a, b = _version_tuple(installed), _version_tuple(version)
    if not a or not b:
        return "unknown"
    return "an upgrade" if b > a else "a downgrade" if b < a else "the same version again"


def preview(
    package: Path | str, *, expected_sha256: str, env: dict[str, str] | None = None
) -> PreviewReport:
    """What apply would do, changing nothing: the extraction goes to a fresh temporary folder that is removed again."""
    import tempfile

    env = _env(env)
    P = _Paths(env)
    expected = _norm_digest(expected_sha256)
    tmp = Path(tempfile.mkdtemp(prefix="hrpilot-"))
    try:
        top, info, files = _open(package, expected, tmp)
    finally:
        _rmtree(tmp)
    installed, detail = _installed_version(P)
    record = _read_json(P.installed)
    already = record.get("digest") == expected and installed == info["version"]
    git_note = (
        ", a git checkout: its .git goes into the snapshot" if (P.repo / ".git").exists() else ""
    )
    replaces = [
        f"{P.repo} (the installed source folder{git_note}) by a copy of the package source without .git, so this "
        "worker stops following release tags and stays on this digest",
        f"the claude-hr tool environment in {P.tool_dir} and its commands {', '.join(LAUNCHERS)}",
    ]
    modified = _modified_files(P, record.get("manifest"))
    if modified:
        replaces.append(
            f"your edits to the installed copy: {_names(modified)}; apply refuses to replace them without --force-replace"
        )
    reapplies = [
        f"managed settings.json keys, the CLAUDE.md block and the plugins in {P.claude_home}, Headroom and the scheduled "
        "jobs, as claude-hr setup does (your own settings keep their values); rollback does not undo them",
        f"{P.config}: setup rewrites it (your comments in it are lost) only when a lite Headroom footprint is chosen and "
        "not saved in it yet; the snapshot keeps a copy",
    ]
    leaves = [
        "your project folders, memory, transcripts and credentials",
        f"the {OMNI_LAUNCHER} launcher: only looked at and hashed"
        + ("" if _omni(P) else " (none found on this machine)"),
    ]
    return PreviewReport(
        package=str(package),
        sha256=expected,
        package_name=top.name,
        version=info["version"],
        commit=info["commit"],
        branch=str(info.get("branch") or ""),
        commit_date=str(info.get("commit_date") or ""),
        files=files,
        installed_version=installed,
        installed_detail=detail,
        relation=_relation(installed, info["version"]),
        already_installed=already,
        replaces=replaces,
        leaves=leaves,
        omni=_omni(P),
        reapplies=reapplies,
    )


# ---- health -------------------------------------------------------------------------------------------------------------
def _snapshot_numbers(P: _Paths) -> list[int]:
    try:
        return sorted(
            int(p.name)
            for p in P.snapshots.iterdir()
            if _SNAPSHOT_NAME.match(p.name) and (p / "meta.json").is_file()
        )
    except OSError:
        return []


def _health(P: _Paths, expected: str, manifest: dict | None = None) -> HealthReport:
    """`manifest` {name: sha256} of the installed source folder; None: the one in the install record (an apply that has not
    recorded yet, and the recovery of one, hand over theirs)."""
    items: list[HealthItem] = []
    env = P.child_env()
    installed, detail = _installed_version(P)
    if not installed:
        items.append(HealthItem("version", False, detail))
    elif not expected:
        items.append(
            HealthItem(
                "version",
                False,
                f"claude-hr {installed}, but no pilot package is recorded as installed",
            )
        )
    elif installed != expected:
        items.append(
            HealthItem(
                "version", False, f"claude-hr-ctl says {installed}, the package is {expected}"
            )
        )
    else:
        items.append(
            HealthItem("version", True, f"claude-hr-ctl {installed} is the package version")
        )

    hook = P.which("claude-hr-hook")
    if not hook:
        items.append(HealthItem("hook", False, "claude-hr-hook was not found"))
    else:
        rc, text = _probe([hook, "bash-guard"], env, stdin=b"{}")
        items.append(
            HealthItem(
                "hook", rc == 0, "claude-hr-hook starts" if rc == 0 else f"exit {rc}: {text[:200]}"
            )
        )

    missing = [n for n in LAUNCHERS if not P.which(n)]
    items.append(
        HealthItem(
            "launchers",
            not missing,
            f"{', '.join(LAUNCHERS)} resolve"
            if not missing
            else f"not found: {', '.join(missing)}",
        )
    )

    on = _enabled_plugins(P).get(ENG_PLUGIN) is True
    why = (
        f"{ENG_PLUGIN} is enabled"
        if on
        else f"{ENG_PLUGIN} is wanted, settings.json does not enable it"
    )
    items.append(HealthItem("engineering plugin", on, why))

    claude = P.which("claude")
    if not claude:
        items.append(HealthItem("claude", False, "claude was not found"))
    else:
        rc, text = _probe([claude, "--version"], env)
        items.append(
            HealthItem(
                "claude",
                rc == 0,
                text.splitlines()[0][:120] if rc == 0 and text else f"exit {rc}: {text[:200]}",
            )
        )

    now = _omni(P)
    numbers = _snapshot_numbers(P)
    if not numbers:
        items.append(
            HealthItem(
                OMNI_LAUNCHER, True, f"no snapshot to compare with; found {len(now)} file(s)"
            )
        )
    else:
        before = (
            _read_json(P.snapshots / str(numbers[-1]) / "meta.json").get("launcher_hashes") or {}
        )
        if before == now:
            items.append(
                HealthItem(
                    OMNI_LAUNCHER,
                    True,
                    f"unchanged since snapshot {numbers[-1]} ({len(now)} file(s))",
                )
            )
        else:
            changed = sorted(k for k in set(before) | set(now) if before.get(k) != now.get(k))
            items.append(
                HealthItem(
                    OMNI_LAUNCHER,
                    False,
                    f"changed since snapshot {numbers[-1]}: {', '.join(changed)}",
                )
            )
    if not numbers:
        items.append(HealthItem("routing", True, "no snapshot to compare with"))
    else:
        known = _read_json(P.snapshots / str(numbers[-1]) / "meta.json").get("routing")
        if not isinstance(known, dict):
            items.append(
                HealthItem("routing", True, f"snapshot {numbers[-1]} holds no routing record")
            )
        else:
            diff = _routing_changes(known, _routing(P))
            items.append(
                HealthItem(
                    "routing",
                    not diff,
                    f"unchanged since snapshot {numbers[-1]} ({len(known.get('env_keys') or [])} env key name(s), "
                    f"{len(known.get('files') or {})} omni file(s), {len(known.get('units') or [])} unit(s))"
                    if not diff
                    else f"changed since snapshot {numbers[-1]}: {'; '.join(diff)}",
                )
            )
    if manifest is None:
        manifest = _read_json(P.installed).get("manifest")
    if not isinstance(manifest, dict) or not manifest:
        items.append(
            HealthItem("installed copy", True, "no file list is recorded for the installed package")
        )
    else:
        bad = _modified_files(P, manifest)
        items.append(
            HealthItem(
                "installed copy",
                not bad,
                f"{len(manifest)} files match the package manifest"
                if not bad
                else f"installed copy was modified: {_names(bad)}",
            )
        )
    return HealthReport(items, expected)


def health(
    env: dict[str, str] | None = None, *, expected_version: str | None = None
) -> HealthReport:
    """Check the installed claude-hr against the package recorded as installed (or `expected_version`). Read only."""
    env = _env(env)
    P = _Paths(env)
    if expected_version is None:
        expected_version = str(_read_json(P.installed).get("version") or "")
    return _health(P, expected_version)


# ---- lock and journal ---------------------------------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _host() -> str:
    import platform

    return platform.node() or "unknown"


class _Lock:
    """A lock file created with O_EXCL. An owner that is gone (same host, dead pid) or a lock older than six hours from
    another host is stale and taken over; anything else refuses."""

    STALE_S = 6 * 3600

    def __init__(self, path: Path) -> None:
        self.path = path
        self.token = f"{os.getpid()}-{time.time_ns()}"

    def __enter__(self) -> _Lock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                owner = _read_json(self.path)
                if not self._stale(owner):
                    raise PilotError(
                        f"another pilot run holds {self.path} (pid {owner.get('pid', '?')} on {owner.get('host', '?')})",
                        code="locked",
                        hint="wait for it; a lock whose process is gone is taken over automatically",
                    ) from None
                # take over only the lock that was judged stale: re-read it first, so that a second run that already
                # replaced it (a new owner, a new token) is not unlinked from under its feet. The window that is left
                # needs two runs within the same few microseconds after a crash, and the journal step that follows
                # (recovery) is idempotent.
                if _read_json(self.path).get("token") != owner.get("token"):
                    continue
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(
                    _dumps(
                        {
                            "pid": os.getpid(),
                            "host": _host(),
                            "started": int(time.time()),
                            "token": self.token,
                        }
                    )
                )
            return self
        raise PilotError(f"could not take the lock {self.path}", code="locked")

    def _stale(self, owner: dict) -> bool:
        try:
            pid = int(owner.get("pid", 0))
            started = float(owner.get("started", 0))
        except (TypeError, ValueError):
            pid, started = 0, 0.0
        if (
            not owner
        ):  # unreadable or half-written: stale once it is old enough not to be a writer in progress
            try:
                return time.time() - self.path.stat().st_mtime > 60
            except OSError:
                return True
        if owner.get("host") == _host():
            return not _pid_alive(pid)
        return time.time() - started > self.STALE_S

    def __exit__(self, *exc: object) -> None:
        if _read_json(self.path).get("token") == self.token:
            try:
                self.path.unlink()
            except OSError:
                pass


class _Journal:
    """journal.json, written before each step so that an interrupted run can be finished or undone by the next one."""

    def __init__(self, P: _Paths, data: dict) -> None:
        self.P = P
        self.data = data

    def save(self) -> None:
        _write_atomic(self.P.journal, _dumps(self.data).encode("utf-8"))

    def step(self, name: str) -> None:
        self.data.setdefault("steps", []).append({"step": name, "at": int(time.time())})
        self.save()
        if self.P.env.get(CRASH_ENV) == name:
            raise SystemExit(99)

    def finish(self, state: str) -> None:
        self.data["state"] = state
        self.save()

    @property
    def last(self) -> str:
        steps = self.data.get("steps") or []
        return str(steps[-1].get("step", "")) if steps else ""


class _Run:
    """The runner given (default: subprocess), recording what it ran for the report."""

    def __init__(self, P: _Paths, runner: Runner | None) -> None:
        self.P = P
        self.runner = runner or _default_runner
        self.commands: list[str] = []

    def __call__(self, argv: list[str]) -> int:
        self.commands.append(_quote(argv))
        try:
            return int(self.runner(list(argv), self.P.child_env(), str(self.P.hr_home)))
        except (OSError, ValueError) as exc:
            self.commands.append(f"  (could not run: {exc})")
            return 126


def _default_runner(argv: list, env: dict, cwd: str) -> int:
    """Run an installer step with its output on our stderr (stdout stays free for --json)."""
    import subprocess

    out: Any = sys.stderr
    try:
        out.fileno()
    except (AttributeError, OSError, ValueError):
        out = None
    exe = str(argv[0])
    if not os.path.isabs(exe):
        # a bare name is looked up by CreateProcess in the Python folder and the current folder first on Windows
        sys.stderr.write(f"pilot: refusing to run {exe!r}: it was not found as an absolute path\n")
        return 127
    if (
        os.name == "nt"
        and exe.lower().endswith((".cmd", ".bat"))
        and any(re.search(r'[&|<>^%!"]', str(a)) for a in argv[1:])
    ):
        # cmd.exe parses the arguments of a batch file: a path with these characters would split the command
        sys.stderr.write(f"pilot: refusing to pass shell characters to the batch file {exe}\n")
        return 126
    try:
        Path(cwd).mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, timeout=3600
        ).returncode
    except subprocess.TimeoutExpired:
        return 124
    except FileNotFoundError:
        return 127
    except OSError:
        return 126


# ---- snapshot and restore -----------------------------------------------------------------------------------------------
def _take_snapshot(P: _Paths, digest: str) -> int:
    P.snapshots.mkdir(parents=True, exist_ok=True)
    for p in P.snapshots.glob("*.partial"):
        _rmtree(p)
    numbers = [int(p.name) for p in P.snapshots.iterdir() if _SNAPSHOT_NAME.match(p.name)]
    n = max(numbers, default=0) + 1
    part = P.snapshots / f"{n}.partial"
    part.mkdir()
    repo_present = P.repo.is_dir()
    if repo_present:
        _copytree(P.repo, part / "repo")
    config_sha = ""
    if P.config.is_file():
        import shutil

        shutil.copy2(P.config, part / "config.toml")
        config_sha = _sha256_file(P.config)
    (part / "tools.txt").write_text(_uv_tool_list(P), encoding="utf-8")
    installed, _detail = _installed_version(P)
    meta = {
        "n": n,
        "taken_at": int(time.time()),
        "for_digest": digest,
        "repo_present": repo_present,
        "repo_git": (P.repo / ".git").exists(),
        "repo_tree": _tree_hash(P.repo) if repo_present else "",
        "config_present": bool(config_sha),
        "config_sha256": config_sha,
        "installed_version": installed,
        "install_record": _read_json(P.installed) or None,
        "launcher_hashes": _omni(P),
        "routing": _routing(P),
        "enabled_plugins": sorted(k for k, v in _enabled_plugins(P).items() if v is True),
    }
    (part / "meta.json").write_text(_dumps(meta), encoding="utf-8")
    _replace(part, P.snapshots / str(n))
    return n


def _replace(src: Path | str, dst: Path | str, tries: int = 14) -> None:
    """os.replace, tried again for a few seconds when Windows refuses it ('Access is denied'): a virus scanner or the
    search indexer that has just seen a freshly copied folder holds a handle on it, and renaming a folder with an open
    file inside fails until it lets go. Any other error, and the last refusal, are raised."""
    delay = 0.1
    for attempt in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 1.6, 1.5)


def _swap_in(src: Path, target: Path) -> None:
    """Replace `target` by a copy of `src`: copy next to it first, then two renames, so a crash leaves either folder."""
    new = target.with_name(target.name + ".pilot-new")
    old = target.with_name(target.name + ".pilot-old")
    _rmtree(new)
    _copytree(src, new)
    _rmtree(old)
    if os.path.lexists(target):
        _replace(target, old)
    _replace(new, target)
    _rmtree(old)


def _restore_install(P: _Paths, run: _Run, n: int, journal: _Journal | None = None) -> list[str]:
    """Snapshot `n` back: the repo folder (with its .git), the tool reinstalled from it, the pilot record."""
    snap = P.snapshots / str(n)
    meta = _read_json(snap / "meta.json")
    if not meta:
        raise PilotError(f"snapshot {n} is missing or damaged ({snap})", code="no-snapshot")
    if journal:
        journal.step("restoring")
    if meta.get("repo_present"):
        _swap_in(snap / "repo", P.repo)
    else:
        _rmtree(P.repo)
    if journal:
        journal.step("reinstalling")
    uv = P.which("uv")
    if not uv:
        raise PilotError(
            "uv was not found on PATH: the previous claude-hr cannot be reinstalled",
            code="restore-failed",
            hint="install uv, then run the rollback again; the repo folder is already back",
        )
    if meta.get("repo_present"):
        rc = run([uv, "tool", "install", "--force", "--reinstall", str(P.repo)])
    else:
        rc = run([uv, "tool", "uninstall", "claude-hr"])
    if rc != 0:
        raise PilotError(
            f"reinstalling the previous claude-hr failed (exit {rc})", code="restore-failed"
        )
    record = meta.get("install_record")
    if record:
        _write_atomic(P.installed, _dumps(record).encode("utf-8"))
    elif P.installed.exists():
        P.installed.unlink()
    return [
        f"{P.repo} from snapshot {n}",
        f"claude-hr {meta.get('installed_version') or '(none)'}",
    ]


def _prune_snapshots(P: _Paths) -> None:
    for n in _snapshot_numbers(P)[:-KEEP_SNAPSHOTS]:
        _rmtree(P.snapshots / str(n))


def _finish_apply(P: _Paths, journal: _Journal) -> None:
    d = journal.data
    record = {
        k: d.get(k) for k in ("digest", "version", "commit", "package", "snapshot", "manifest")
    }
    _write_atomic(P.installed, _dumps(record).encode("utf-8"))
    journal.finish("done")
    _rmtree(P.staging)
    _prune_snapshots(P)


def _undo_apply(P: _Paths, run: _Run, journal: _Journal) -> list[str]:
    n = journal.data.get("snapshot")
    journal.finish("restoring")
    try:
        if not isinstance(n, int):
            raise PilotError("the interrupted apply recorded no snapshot", code="restore-failed")
        restored = _restore_install(P, run, n)
    except BaseException:
        journal.finish("restore-failed")
        raise
    journal.finish("restored")
    _rmtree(P.staging)
    # the install equals this snapshot again: dropping it keeps "the newest snapshot" = the state before the last apply
    # that succeeded, which is what a later rollback must return to
    _rmtree(P.snapshots / str(n))
    return restored


def _recover(P: _Paths, run: _Run) -> list[str]:
    """Finish or undo whatever an interrupted apply or rollback left. Returns what it did."""
    data = _read_json(P.journal)
    op = data.get("op")
    if op == "rollback" and data.get("state") in ("running", "failed"):
        if data.get("profile_only"):
            # an interrupted 0.4 to 0.6 "rollback --profile-only": its only job (the plugin profile) no longer exists
            _Journal(P, data).finish("done")
            return [
                "closed an interrupted profile-only rollback of an older claude-hr: nothing to finish"
            ]
        report = _rollback_locked(P, run)
        if not report.ok:
            raise PilotError(
                f"an earlier rollback did not finish and still fails: {report.message}",
                code="restore-failed",
                hint="fix the cause and run rollback again",
            )
        return [f"finished the interrupted rollback ({report.message})"]
    if op != "apply" or data.get("state") not in ("running", "restoring", "restore-failed"):
        return []
    journal = _Journal(P, data)
    last = journal.last
    if data.get("state") != "running" or last in (
        "installing",
        "restoring",
        "reinstalling",
        *OLD_STEPS,
    ):
        return [
            f"undid the apply interrupted at '{last}': " + "; ".join(_undo_apply(P, run, journal))
        ]
    if last == "health":
        report = _health(P, str(data.get("version") or ""), data.get("manifest") or {})
        if report.ok:
            _finish_apply(P, journal)
            return ["finished the apply interrupted at 'health': the install is healthy"]
        return [
            "undid the apply interrupted at 'health' (not healthy): "
            + "; ".join(_undo_apply(P, run, journal))
        ]
    if last == "done":
        _finish_apply(P, journal)
        return ["finished the apply interrupted at 'done'"]
    # verified, extracted or snapshot: nothing was installed yet; the snapshot of an abandoned apply is not kept
    for p in P.snapshots.glob("*.partial") if P.snapshots.is_dir() else ():
        _rmtree(p)
    if isinstance(data.get("snapshot"), int):
        _rmtree(P.snapshots / str(data["snapshot"]))
    _rmtree(P.staging)
    journal.finish("abandoned")
    return [f"dropped the apply interrupted at '{last or 'start'}': nothing had been installed"]


# ---- apply and rollback -------------------------------------------------------------------------------------------------
def _installer_argv(P: _Paths, source: Path) -> list[str]:
    sandbox = _sandboxed(P.env)
    if os.name == "nt":
        root = P.env.get("SystemRoot") or "C:\\Windows"
        shell = P.which("powershell") or os.path.join(
            root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        argv = [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(source / "install.ps1"),
        ]
        argv += ["-Local", str(source)]
        if sandbox:
            argv += ["-SkipSchedule", "-NoHeadroomInstall"]
        return argv
    argv = [
        P.which("bash") or "/bin/bash",
        str(source / "install.sh"),
        "--local",
        str(source),
        "--no-modify-path",
    ]
    if sandbox:
        argv += ["--skip-schedule", "--no-headroom-install"]
    return argv


def apply(
    package: Path | str,
    *,
    expected_sha256: str,
    profile: str | None = None,
    env: dict[str, str] | None = None,
    installer_runner: Runner | None = None,
    force_replace: bool = False,
) -> ApplyReport:
    """Install the package through the normal installer, with a snapshot to fall back to. An installed copy that differs from
    the manifest recorded by the last apply (somebody edited it) is refused unless `force_replace`; the snapshot keeps the edit.

    `installer_runner(argv, env, cwd) -> exit code` runs the installer and the tool commands (default: subprocess). Refusals
    before anything changed raise PilotError; a failure after the snapshot restores it and returns status 'restored'."""
    env = _env(env)
    P = _Paths(env)
    expected = _norm_digest(expected_sha256)
    _guard_sandbox(env)
    if not Path(package).is_file():
        raise PilotError(f"no package file at {package}", code="not-a-package")
    got = _sha256_file(package)
    if got != expected:
        raise PilotError(
            f"the package digest is {got}, the expected one is {expected}: refusing it",
            code="digest-mismatch",
        )
    run = _Run(P, installer_runner)
    with _Lock(P.lock):
        recovered = _recover(P, run)
        record = _read_json(P.installed)
        modified = _modified_files(P, record.get("manifest"))
        if modified and not force_replace:
            raise PilotError(
                f"the installed copy in {P.repo} was modified: {_names(modified)}",
                code="installed-modified",
                hint="apply replaces the installed copy: pass --force-replace to go on (the snapshot keeps your edit), "
                "or put the files back",
            )
        # the same digest, still the version it installed (and not edited since): nothing to do
        if record.get("digest") == expected and not modified:
            installed, _ = _installed_version(P)
            if installed and installed == record.get("version"):
                return ApplyReport(
                    "already installed",
                    expected,
                    installed,
                    str(record.get("commit") or ""),
                    str(record.get("package") or ""),
                    record.get("snapshot"),
                    f"claude-hr {installed} from this package is already installed; nothing to do",
                    recovered,
                    run.commands,
                )
        journal = _Journal(
            P,
            {
                "op": "apply",
                "digest": expected,
                "package": str(package),
                "state": "running",
                "steps": [],
            },
        )
        journal.step("verified")
        try:  # nothing is changed before the snapshot: a refusal here only clears the staging folder
            _rmtree(P.staging)
            staged = _stage(package, expected, P.staging)
            journal.step("extracted")
            top = _extract(staged, P.staging / "x")
            _verify_manifest(top)
            info = _read_build(top)
        except PilotError:
            _rmtree(P.staging)
            journal.finish("refused")
            raise
        manifest = _source_manifest(top)
        journal.data.update(
            version=info["version"],
            commit=info["commit"],
            package=info["package"],
            manifest=manifest,
        )
        journal.step("snapshot")
        n = _take_snapshot(P, expected)
        journal.data["snapshot"] = n
        journal.save()
        failure = ""
        report: HealthReport | None = None
        try:
            journal.step("installing")
            rc = run(_installer_argv(P, top / "source"))
            if rc != 0:
                failure = f"the installer exited with {rc}"
            else:
                journal.step("health")
                report = _health(P, info["version"], manifest)
                if not report.ok:
                    failure = "the health check failed: " + "; ".join(
                        f"{i.name}: {i.reason}" for i in report.items if not i.ok
                    )
        except (
            Exception,
            KeyboardInterrupt,
        ) as exc:  # SystemExit (a crash, or the injected one) is left to the next run
            failure = f"{type(exc).__name__}: {exc}"
        args = (expected, info["version"], info["commit"], info["package"], n)
        if failure:
            try:
                restored = _undo_apply(P, run, journal)
            except (Exception, KeyboardInterrupt) as exc:
                return ApplyReport(
                    "restore-failed",
                    *args,
                    f"{failure}; restoring snapshot {n} ALSO failed ({exc}): run `pilot.py rollback`",
                    recovered,
                    run.commands,
                    report,
                )
            return ApplyReport(
                "restored",
                *args,
                f"{failure}; the previous install was restored from snapshot {n} ({'; '.join(restored)})",
                recovered,
                run.commands,
                report,
            )
        journal.step("done")
        _finish_apply(P, journal)
        return ApplyReport(
            "installed",
            *args,
            f"claude-hr {info['version']} ({info['commit'][:12]}) installed; snapshot {n} holds the previous install",
            recovered,
            run.commands,
            report,
        )


def _left_as_is(P: _Paths, meta: dict) -> list[str]:
    """What a rollback leaves as it is, with the commands to undo each by hand. The plugin names are the enabled plugins that
    the snapshot (taken before the apply) did not have; unknown when the snapshot is gone or older than this field."""
    before = meta.get("enabled_plugins")
    if isinstance(before, list):
        added = sorted(k for k, v in _enabled_plugins(P).items() if v is True and k not in before)
        names = ", ".join(added) if added else "none found"
    else:
        added, names = [], "names not recorded: see `claude plugin list`"
    headroom = ""
    try:
        text = (P.snapshots / str(meta.get("n")) / "tools.txt").read_text(encoding="utf-8")
        m = re.search(r"^headroom-ai v?(\d+\.\d+\.\d+\S*)", text, re.M)
        headroom = f" (before the apply: {m.group(1)})" if m else ""
    except OSError:
        pass
    lines = [
        "left as it is (rollback restores the code only): managed settings and CLAUDE.md block, plugins enabled since "
        f"the snapshot ({names}), Headroom version{headroom}, scheduled jobs",
        "a later `claude-hr-ctl setup`, or the update job, applies the managed settings, the CLAUDE.md block and the "
        "plugins again",
        "to undo by hand:",
    ]
    lines += [f"  claude plugin uninstall {n} --scope user" for n in added] or [
        "  claude plugin uninstall NAME --scope user    (one per plugin enabled since the snapshot)"
    ]
    lines += [
        "  claude-hr-ctl headroom install --version VERSION    (the Headroom version above)",
        "  claude-hr-ctl schedule remove    (the scheduled jobs; claude-hr-ctl schedule install writes them again)",
        "or, to remove everything claude-hr set up on this machine, not only what the newer setup added:",
        "  claude-hr-ctl uninstall    (removes the managed settings keys, the CLAUDE.md block, the MCP entry, the "
        "claude-hr plugins and the scheduled jobs, and stops Headroom; your own settings stay)",
    ]
    return lines


def _rollback_locked(P: _Paths, run: _Run) -> RollbackReport:
    numbers = _snapshot_numbers(P)
    if not numbers:
        raise PilotError(
            "there is no snapshot to roll back to", code="no-snapshot", hint="apply takes one first"
        )
    n = numbers[-1]
    journal = _Journal(
        P,
        {
            "op": "rollback",
            "snapshot": n,
            "state": "running",
            "steps": [],
        },
    )
    journal.save()
    try:
        restored = _restore_install(P, run, n, journal)
        journal.step("done")
    except (PilotError, OSError) as exc:
        journal.finish("failed")
        return RollbackReport(False, n, str(exc), [], [], run.commands)
    journal.finish("done")
    left = _left_as_is(P, _read_json(P.snapshots / str(n) / "meta.json"))
    return RollbackReport(
        True, n, f"the previous install from snapshot {n}", restored, [], run.commands, left
    )


def rollback(
    *,
    profile_only: bool = False,
    env: dict[str, str] | None = None,
    installer_runner: Runner | None = None,
) -> RollbackReport:
    """Restore the newest snapshot (code only). `profile_only` makes it a no-op: that flag only ever removed the engineering
    plugin, which no longer exists, so an old runbook calling it must not roll the code back. Safe to repeat; refuses without one."""
    if profile_only:
        return RollbackReport(True, None, PROFILE_ONLY_NOOP)
    env = _env(env)
    P = _Paths(env)
    _guard_sandbox(env)
    run = _Run(P, installer_runner)
    with _Lock(P.lock):
        recovered = []
        if _read_json(P.journal).get("op") == "apply":
            recovered = _recover(P, run)
        if recovered and _read_json(P.journal).get("state") in ("restored", "abandoned"):
            # the interrupted apply is what this rollback is about, and it has just been undone (or never installed)
            return RollbackReport(
                True,
                None,
                "the interrupted apply was undone; the install is the one from before it",
                [],
                recovered,
                run.commands,
                _left_as_is(P, {}),
            )
        report = _rollback_locked(P, run)
        report.recovered = recovered
        report.commands = run.commands
        return report


# ---- CLI ----------------------------------------------------------------------------------------------------------------
def _parser():
    import argparse

    p = argparse.ArgumentParser(
        prog="pilot.py",
        description="claude-hr worker pilot package (docs/ENGINEERING.md, section 10)",
    )
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("build", help="build the package from a clean commit")
    s.add_argument("repo")
    s.add_argument("--out", required=True)
    s.add_argument("--number", type=int, default=1)
    for name, text in (
        ("preview", "show what apply would change; changes nothing"),
        ("apply", "install the package"),
    ):
        s = sub.add_parser(name, help=text)
        s.add_argument("package")
        s.add_argument("--sha256", required=True, help="the digest, received out of band")
        if name == "apply":
            s.add_argument("--profile", help="ignored since 0.7.0")
            s.add_argument(
                "--force-replace",
                action="store_true",
                help="replace an installed copy that was edited since the last apply (the snapshot keeps the edit)",
            )
    sub.add_parser("health", help="check the installed claude-hr")
    s = sub.add_parser("rollback", help="restore the newest snapshot")
    s.add_argument("--profile-only", action="store_true", help="ignored since 0.7.0")
    for s in sub.choices.values():
        s.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    if getattr(a, "profile", None) is not None or getattr(a, "profile_only", False):
        sys.stderr.write(PROFILE_NOTE + "\n")
    try:
        if a.command == "build":
            result: Any = build(a.repo, a.out, number=a.number)
        elif a.command == "preview":
            result = preview(a.package, expected_sha256=a.sha256)
        elif a.command == "apply":
            result = apply(
                a.package,
                expected_sha256=a.sha256,
                profile=a.profile,
                force_replace=a.force_replace,
            )
        elif a.command == "health":
            result = health()
        else:
            result = rollback(profile_only=a.profile_only)
    except PilotError as exc:
        sys.stderr.write(f"pilot: {exc.code}: {exc}\n")
        return 2
    sys.stdout.write(_dumps(result.to_dict()) if a.json else result.render())
    return int(getattr(result, "exit_code", 0))


if __name__ == "__main__":
    sys.exit(main())
