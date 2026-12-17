"""claude-migrate: move the Claude Code TEXT state of one machine to another through a private GitHub repository.

    claude-hr-ctl migrate export OWNER/NAME [--dry-run] [--yes] [--allow-owner OWNER]... [--include-file PATH]... [--no-engineering]
    claude-hr-ctl migrate import OWNER/NAME [--apply] [--expect-commit FULL_SHA] [--overwrite] [--map OLD=NEW]... [--engineering-map SLUG=PATH]... [--allow-owner OWNER]...

`export` writes the text state (auto-memory, agents, skills, rules, hooks, plans, claude-hr configuration, a sanitized copy of
~/.claude.json, an inventory and a report of the git clones) into the repository you name; `import` restores it on the new
machine. Every file is scanned for secrets first: a file that looks like it holds one is WITHHELD and listed by pattern name
(never value) in state/MANIFEST.txt. NOT moved, by design: session transcripts, logins, ~/.claude/jobs, logs, caches, SSH keys.

The private plans of the work trees that claude-hr enrolled privately on this machine (their untracked `.claude/hr/` and
`.claude/hr-eng.toml`, listed in eng/enroll.py's registry) travel too, below state/engineering/ (`--no-engineering` leaves them
out). `import` puts them back into the local clone of the same repository (its origin URL is the same; `--engineering-map
SLUG=PATH` names one): only into a git work tree that git confirms ignores them, never over a file that exists (the incoming
copy goes to the review folder) and never through a link.

Safety, in short (the full list is docs/SECURITY.md): export refuses anything but a PRIVATE, non-fork, non-archived repository
owned by the logged-in GitHub account (or one you allow), never the remote of a git clone found on this machine (so a client
repository cannot be picked by mistake), and never a repository that holds something that claude-migrate did not write.
Import is a plan until --apply (the plan names the commit it read: --expect-commit FULL_SHA makes --apply refuse when the
repository is no longer at exactly that commit), verifies every file against the hashes in the marker, refuses hostile paths before it writes anything,
never overwrites a file you have changed (without --overwrite), and never touches settings.json or ~/.claude.json (those are
copied to a review folder). The tool never deletes the repository. Stdlib only; needs git and (logged in) gh.

The module imports cheaply: git, gh and the heavier standard modules are only used inside the functions that need them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as _stat
import sys
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__, paths

if TYPE_CHECKING:  # pragma: no cover
    import argparse

SCHEMA = 1
MARKER = "claude-migrate.json"
TOOL = "claude-migrate"
TEXT_SNIFF = 8192
MANAGED_FILES = ("README.md", "RESTORE.md", MARKER)
RESTORE_DIRS = (
    "agents",
    "commands",
    "skills",
    "rules",
    "output-styles",
    "hooks",
    "plans",
    "agent-memory",
)
PLUGIN_FILES = (
    "installed_plugins.json",
    "known_marketplaces.json",
    "plugin-directory-bindings.json",
)
SCAN_SECONDS = 25.0  # step 5: how long the search for git clones may take before it is given up
REPORT_SECONDS = 90.0  # how long state/REPOS.md may spend asking git about the clones
MAX_ENTRIES = 50_000  # most files an imported repository may hold
MAX_MARKER_BYTES = 8 * 1024 * 1024
TEMP_MARK = "made-by-claude-migrate.txt"
GIT_TIMEOUT = 180
GIT_NET_TIMEOUT = 600


class MigrateError(Exception):
    """A refusal or a failure that changed nothing (or, for a failed apply, said exactly what it did change)."""


# --------------------------------------------------------------------------------------------------------- small helpers
def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _utc_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Reporter:
    """Collects every human line and prints it through `out` as it is produced."""

    def __init__(self, out: Callable[[str], object]):
        self.lines: list[str] = []
        self._out = out

    def __call__(self, text: str = "") -> None:
        for line in str(text).split("\n"):
            self.lines.append(line)
            self._out(line)


def _printable(text: object, limit: int = 200) -> str:
    """Text that came from a repository or from a file name, safe to print: no control character (a terminal escape sequence
    in a file name must not reach the terminal)."""
    s = str(text)
    s = "".join(ch if (ch.isprintable() and not (0x80 <= ord(ch) <= 0x9F)) else "?" for ch in s)
    return s if len(s) <= limit else s[: limit - 3] + "..."


_SAFE_TEXT_RUN = re.compile(r"[^A-Za-z0-9._@:/\\]+")


def _safe_text(text: object, limit: int = 120) -> str:
    """Free text that came from a repository (a field of the marker, an MCP server name) and is shown to a person, and so
    possibly to a model that reads this output: letters, digits and `. _ @ : / \\` only, plus a single `-` between two of
    them (`docs-server`); every other run of characters (a blank, a quote, a backtick, `--`, shell or markup syntax) is shown
    as ONE '?', and the text is length-capped. No blank survives, so no sentence ("ignore previous instructions", "pass
    --overwrite") can be written with it: what is left is a word, a path or an identifier. File names are not shown through this
    (see _printable): they are read as paths."""
    s = str(text)

    def keep(m: re.Match[str]) -> str:
        return "-" if m.group() == "-" and m.start() > 0 and m.end() < len(s) else "?"

    s = _SAFE_TEXT_RUN.sub(keep, s)
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _fold(text: str) -> str:
    """The key for 'is this the same name?' on every system: APFS and NTFS ignore case (and APFS the Unicode normalization form)
    where ext4 does not, and a file must never be written over because its name is the same one on another disk."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _fs(path: Path | str) -> str:
    """A path string that Windows can open even when it is longer than 259 characters."""
    s = os.fspath(path)
    if os.name == "nt" and len(s) >= 240 and not s.startswith("\\\\?\\"):
        s = os.path.abspath(s)
        s = "\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s
    return s


def _is_reparse(st: os.stat_result) -> bool:
    """A symbolic link, or on Windows a junction or other reparse point: never followed."""
    return _stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _is_link_like(path: Path | str) -> bool:
    try:
        return _is_reparse(os.lstat(path))
    except OSError:
        return False


def _inside_real(root: Path, path: Path) -> bool:
    """Does `path` resolve (symbolic links followed) to `root` or something below it?"""
    try:
        r = os.path.normcase(os.path.realpath(root))
        t = os.path.normcase(os.path.realpath(path))
        return os.path.commonpath([r, t]) == r
    except (OSError, ValueError):
        return False


def _rmtree(path: Path) -> None:
    """Remove a folder tree, read-only files included (git makes its object files read-only: that blocks it on Windows)."""
    import shutil

    def fix(func, p, _exc):
        try:
            os.chmod(p, _stat.S_IWRITE | _stat.S_IREAD | _stat.S_IEXEC)
            func(p)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(_fs(path), onexc=fix)
    else:  # pragma: no cover  (3.11)
        shutil.rmtree(_fs(path), onerror=fix)


# --------------------------------------------------------------------------------------------------------- names and URLs
_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")


def _split_slug(text: str) -> tuple[str, str]:
    owner, _, name = text.partition("/")
    if name.endswith(".git"):
        name = name[:-4]
    if (
        not _OWNER_RE.fullmatch(owner)
        or not _NAME_RE.fullmatch(name)
        or name in (".", "..")
        or "/" in name
    ):
        raise MigrateError(
            f"not a GitHub repository name: {_printable(text, 80)!r} (expected OWNER/NAME)"
        )
    return owner, name


def parse_repo(text: str) -> str:
    """OWNER/NAME from `OWNER/NAME`, `https://github.com/OWNER/NAME[.git]` or `git@github.com:OWNER/NAME[.git]`; anything
    else (another host, credentials in the URL, an extra path, a query) is refused."""
    if not isinstance(text, str):
        raise MigrateError("the repository must be given as OWNER/NAME")
    s = text  # not stripped: a space or a newline around the name is a malformed name, not something to guess at
    if not s or len(s) > 300 or any(ord(c) <= 32 or ord(c) == 127 for c in s):
        raise MigrateError("the repository must be given as OWNER/NAME")
    m = re.fullmatch(r"https://(?i:github\.com)/([^/@:?#\s]+)/([^/@:?#\s]+)", s)
    if not m:
        m = re.fullmatch(r"git@(?i:github\.com):([^/@:?#\s]+)/([^/@:?#\s]+)", s)
    if m:
        owner, name = m.group(1), m.group(2)
    elif "://" in s or "@" in s or ":" in s or "\\" in s or s.count("/") != 1:
        raise MigrateError(
            f"not a GitHub repository: {_printable(s, 80)!r} (use OWNER/NAME, https://github.com/OWNER/NAME or git@github.com:OWNER/NAME.git)"
        )
    else:
        owner, _, name = s.partition("/")
    owner, name = _split_slug(f"{owner}/{name}")
    return f"{owner}/{name}"


def project_dir_name(path: str) -> str:
    """The folder name Claude Code gives a project path under ~/.claude/projects: every character that is not [A-Za-z0-9]
    becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://(?:[^/]*@)?([^/:@]+)(?::\d+)?/(.+)")
_SCP_RE = re.compile(r"(?:[^/@\s]+@)?([A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]):(?!//)(.+)")


def _remote_slug(url: str) -> str | None:
    """Lower-case `owner/name` of a remote URL (https, ssh://, git://, or scp-like), whatever the host: an ssh alias may
    stand for github.com, so only the last two path segments are compared. A local path or a file:// URL gives None."""
    u = url.strip()
    if u.lower().startswith("file:"):
        return None
    m = _URL_RE.fullmatch(u)
    if m:
        path = m.group(2)
    else:
        m = _SCP_RE.fullmatch(u)
        if not m:
            return None
        path = m.group(2)
    from urllib.parse import unquote

    parts = [
        unquote(p)  # a percent-encoded name reaches the same repository
        for p in re.split(r"[/\\]", path.split("?", 1)[0].split("#", 1)[0])
        if p
    ]
    if len(parts) < 2:
        return None
    owner, name = parts[-2], parts[-1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not owner or not name:
        return None
    return f"{owner}/{name}".lower()


# --------------------------------------------------------------------------------------------------------------- scanning
# Names (never values) of what a file contains. Used on every file before it can reach git, and again on every generated
# file. A false positive costs one file's export (it stays here and is listed); a miss puts a secret in git history.
_SECRET_SOURCES: list[tuple[str, bytes]] = [
    ("github-token", rb"gh[pousr]_[A-Za-z0-9]{30,}"),
    ("github-pat", rb"github_pat_[A-Za-z0-9_]{30,}"),
    ("anthropic-key", rb"sk-ant-[A-Za-z0-9_-]{20,}"),
    (
        "openai-style-key",
        rb"\bsk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9]{32,}",
    ),
    ("aws-access-key-id", rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("aws-secret-key", rb"(?i)aws_?secret_?access_?key[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9/+=]{30,}"),
    ("private-key-block", rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"),
    ("slack-token", rb"xox[a-z]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Za-z0-9-]{10,}"),
    ("slack-webhook", rb"hooks\.slack\.com/services/[A-Za-z0-9/]+"),
    ("google-api-key", rb"AIza[0-9A-Za-z_-]{35}"),
    ("google-oauth", rb"GOCSPX-[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9_-]{20,}"),
    ("stripe-key", rb"\b[rs]k_live_[A-Za-z0-9]{16,}"),
    (
        "jwt",
        rb"eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}",
    ),  # scanned by _jwt_hit, same meaning
    ("bearer-token", rb"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{24,}"),
    ("basic-auth-header", rb"(?i)authorization[\"']?\s*[:=]\s*[\"']?basic\s+[A-Za-z0-9+/=]{8,}"),
    # user:password@ (the password may itself contain an '@'; user of 2+ and password of 3+ characters, so the
    # documentation placeholder u:p@host and its variants pass)
    # (these two start at '://' and then check that a scheme precedes it, see _hit: a pattern that starts at every letter is
    # quadratic on a long run of letters, and a 5 MB text file made of one would keep the export busy for hours)
    ("url-credentials", rb"://[^\s/:@]{2,}:[^\s/$<{][^\s/]{2,}@"),
    ("url-token-as-user", rb"://[A-Za-z0-9_.~-]{20,}@"),
    ("gitlab-token", rb"glpat-[A-Za-z0-9_-]{20,}"),
    ("huggingface-token", rb"\bhf_[A-Za-z0-9]{30,}"),
    ("npm-token", rb"\bnpm_[A-Za-z0-9]{36}"),
    (
        "cli-password",
        rb"(?i)\bcurl\b[^\n]{0,200}?\s(?:-u|--user)[\s=]*[^\s:]+:\S+|\bmysql(?:dump)?\b[^\n]{0,200}?\s-p\S{4,}",
    ),
]
_PATTERNS: list[tuple[str, re.Pattern[bytes]]] | None = None


def _secret_patterns() -> list[tuple[str, re.Pattern[bytes]]]:
    global _PATTERNS
    if _PATTERNS is None:
        _PATTERNS = [(name, re.compile(rx)) for name, rx in _SECRET_SOURCES]
    return _PATTERNS


def __getattr__(name: str):  # SECRET_PATTERNS is compiled on first use, not at import
    if name == "SECRET_PATTERNS":
        return _secret_patterns()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# the key name (see _assign_hits), then ':' or '=', then a value of at least 6 characters (a quote or '$' may be part of it;
# whitespace, brackets, ',' ';' end it). The keyword comes first and the rest of the key is read backwards: a pattern that
# began with a run of key characters is quadratic on a long run of them.
_ASSIGN = re.compile(
    rb"(?i)(?P<kw>(?:api[_-]?key|secret|passw(?:or)?d|pwd|token|access[_-]?key|credential)s?)[\"']?\s*[:=]\s*[\"']?"
    rb"(?P<val>[^\s\"',;<>()\[\]{}`]{6,})"
)
_KEY_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_SCHEME_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_LETTERS = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SCHEME_CHECKED = {"url-credentials", "url-token-as-user"}
_PASSWORDISH = re.compile(rb"(?i)passw|pwd")
# What is not a secret value: placeholders, templates, references to a secret held elsewhere (hive://secret/NAME, op://...),
# a shell or template expression ($VAR, ${VAR}), a path or code identifier.
_PLACEHOLDER = re.compile(
    rb"(?i)^(?:x{3,}|\*{3,}|\.{3,}|-{3,}|_{3,}|your[-_]|example|changeme|placeholder|redacted|masked|required|optional|"
    rb"hive://|op://|vault:|secret://|arn:aws|\$|<|~/|\./|\.\./|/[a-z])"
)
_IDENTIFIER = re.compile(
    rb"^(?=[A-Za-z_.]*[._])[A-Za-z_][A-Za-z_.]*$"
)  # os.environ, request_token: has a '.' or '_' (code)
_PATHLIKE = re.compile(
    rb"^[a-z_.-]+(?:/[a-z_.-]+)+/?$"
)  # all-lowercase path or reference: runs/abc/def


def _is_secret_value(key: bytes, v: bytes) -> bool:
    if _PLACEHOLDER.match(v) or _IDENTIFIER.match(v) or _PATHLIKE.match(v):
        return False
    if not _PASSWORDISH.search(key) and re.fullmatch(
        rb"[a-z]+(?:[-_.][a-z]+)*", v
    ):  # alice-example, my-secret-name: a name
        return False
    if (
        len(v) < 10
    ):  # a short value counts only when it looks chosen or generated: a letter plus a digit or a symbol
        return (
            bool(re.search(rb"[A-Za-z]", v))
            and bool(re.search(rb"[^A-Za-z]", v))
            and not v.isalpha()
        )
    if v.isalpha() and not _PASSWORDISH.search(
        key
    ):  # a long all-letter value after a token/key name is prose or an identifier
        return False
    if v.isalpha():  # passwords: a CamelCase passphrase is mixed case; plain lowercase words ("authentication") are prose
        return not v.islower()
    return True


def _has_scheme(data: bytes, idx: int) -> bool:
    """Is the '://' at `idx` preceded by a URL scheme (a run of scheme characters that holds a letter)?"""
    j = idx
    while j > 0 and data[j - 1] in _SCHEME_CHARS:
        j -= 1
        if data[j] in _LETTERS:
            return True
    return False


_B64URL = re.compile(rb"[A-Za-z0-9_-]*")


def _jwt_hit(data: bytes) -> bool:
    """The `jwt` pattern (eyJ..., a dot, a segment, a dot, a segment) without trying it at every 'eyJ' of a long run of
    base64url characters: the run is read once, so the cost is linear in the file."""
    pos = run_end = -1
    tail_ok = False
    while True:
        i = data.find(b"eyJ", pos + 1)
        if i < 0:
            return False
        pos = i
        if i >= run_end:
            run_end = _B64URL.match(data, i).end()
            tail_ok = False
            if data[run_end : run_end + 1] == b".":
                e2 = _B64URL.match(data, run_end + 1).end()
                if e2 - run_end - 1 >= 15 and data[e2 : e2 + 1] == b".":
                    tail_ok = _B64URL.match(data, e2 + 1).end() - e2 - 1 >= 10
        if tail_ok and run_end - i >= 18:
            return True


def _hit(name: str, rx: re.Pattern[bytes], data: bytes) -> bool:
    if name == "jwt":
        return _jwt_hit(data)
    if name not in _SCHEME_CHECKED:
        return rx.search(data) is not None
    return any(_has_scheme(data, m.start()) for m in rx.finditer(data))


def _assign_hit(data: bytes) -> bool:
    for m in _ASSIGN.finditer(data):
        j = m.start("kw")
        while j > 0 and data[j - 1] in _KEY_CHARS:
            j -= 1
        if _is_secret_value(data[j : m.end("kw")], m.group("val")):
            return True
    return False


def scan_secrets(data: bytes) -> list[str]:
    """Names of the secret patterns found in `data` (never the values)."""
    found = [name for name, rx in _secret_patterns() if _hit(name, rx, data)]
    if _assign_hit(data):
        found.append("secret-assignment")
    return found


_USERINFO = re.compile(
    r"(?<=://)[^/\s]*@"
)  # greedy up to the LAST '@' before the path: a password may contain '@'


def _redact(text: str, limit: int = 400) -> str:
    """Error text of git/gh that is safe to show: URL credentials removed and token shapes masked."""
    s = _USERINFO.sub("", str(text))
    data = s.encode("utf-8", "replace")
    for _name, rx in _secret_patterns():
        data = rx.sub(b"<masked>", data)
    return data.decode("utf-8", "replace").strip()[:limit]


# ------------------------------------------------------------------------------------------------------------ text tier
# A file is never collected when its own name looks like a credential, a key, a token, a transcript or a log; and no
# file inside one of DENY_DIRS (jobs, .ssh, caches, node_modules, tool-results, .git ...).
DENY_NAME = re.compile(
    r"(^|/)(\.credentials[^/]*|\.env[^/]*|id_(rsa|ed25519|ecdsa|dsa)[^/]*|hosts\.yml|\.netrc|\.pgpass|\.git-credentials|"
    r"\.claude\.json[^/]*|"  # the raw file holds the login and the history: it goes out only as state/home/.claude.json.sanitized
    r"\.npmrc|\.pypirc|credentials|\.git|[^/]*(token|secret|credential)[^/]*|"
    r"[^/]*\.(pem|key|p12|pfx|kdbx|sqlite3?|db|pyc|gpg|asc|keystore|jks|jsonl|log))$",
    re.I,
)
DENY_DIRS = {
    "jobs", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".git", "node_modules", "__pycache__", ".venv",
    "venv", ".cache", "cache", "caches", "logs", "log", "tool-results",
}  # fmt: skip


@dataclass
class TextFile:
    dest: str  # path inside the repository, e.g. state/claude/CLAUDE.md
    data: bytes
    findings: list[str]
    mode: str = "644"


@dataclass
class TextCollection:
    files: list[TextFile] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (destination, reason)
    seen: dict[str, str] = field(
        default_factory=dict
    )  # final destination in the repository -> the path it was collected from
    folded: dict[str, str] = field(
        default_factory=dict
    )  # _fold(final destination) -> final destination, of the files that will be pushed: the first one of a pair of names that
    # differ only by case or accents keeps its place, the later one is skipped (import refuses a repository that holds both)
    folded_dirs: set[str] = field(
        default_factory=set
    )  # _fold(folder) of every folder on the way to a file that will be pushed: a file whose folded path is one of these (a file
    # `skills/Foo` next to a folder `skills/foo/`), or whose folder is the folded path of a pushed file, would clash on a disk
    # that ignores case: the later one is skipped like a pair of files
    total: int = 0  # bytes held so far
    budget: int = 0  # refuse as soon as `total` goes over this (0 = no limit): a huge folder must not be read to the end first


_DEVICE_RE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])", re.I)
_DRIVE_RE = re.compile(r"[A-Za-z]:")
_WIN_BAD = re.compile(r'[<>:"|?*]')
# NTFS keeps an 8.3 alias for a name it has to shorten: the folder `.git` also answers to `GIT~1`, `GIT~2` ...
_GIT_SHORT = re.compile(r"git~[0-9]+", re.I)


def _is_dot_git(component: str) -> bool:
    """Is this path component a git directory on some system: `.git` in any case, with the trailing dots and blanks Windows
    drops, or its 8.3 short name?"""
    bare = component.rstrip(". ")
    return bare.lower() == ".git" or bool(_GIT_SHORT.fullmatch(bare))


def hostile_path_reason(path: str) -> str | None:
    """Why a path inside a repository is refused on every system (a path from the repository is data, never trusted), or None."""
    if not isinstance(path, str) or not path:
        return "empty path"
    if len(path) > 1024:
        return "path too long"
    if any(ord(c) < 32 or ord(c) == 127 or 0x80 <= ord(c) <= 0x9F for c in path):
        return "control character in a path"
    if any(unicodedata.category(c) == "Cf" for c in path):
        # zero-width and other format characters: HFS+ and APFS ignore some of them, so `.g<U+200C>it` is `.git` there
        return "format character in a path"
    if "\\" in path:
        return "backslash in a path"
    if path.startswith("/"):
        return "absolute path"
    for i, part in enumerate(path.split("/")):
        if part == "":
            return "empty path component"
        if part in (".", ".."):
            return "'.' or '..' in a path"
        if len(part) > 255:
            return "path component too long"
        if i == 0 and _DRIVE_RE.match(part):
            return "drive letter in a path"
        if _DEVICE_RE.fullmatch(part.split(".")[0].rstrip(" ")):
            return "device name in a path"
        if _is_dot_git(part):
            return "'.git' (or its short name GIT~1) in a path"
    return None


def _real_below_git(root: Path, folder: Path) -> bool:
    """Does `folder`, with every link and every 8.3 alias of an existing folder resolved, lie inside a `.git` folder below
    `root`? Writing there would plant a git hook or a git configuration (a `core.fsmonitor` command) that git runs later. An
    unresolvable path counts as yes."""
    try:
        rel = os.path.relpath(os.path.realpath(folder), os.path.realpath(root))
    except (OSError, ValueError):
        return True
    return any(_is_dot_git(p) for p in re.split(r"[\\/]", rel) if p not in ("", "."))


def unrepresentable_here(path: str) -> bool:
    """True when this system cannot hold a file with that name (Windows: < > : " | ? * and a trailing dot or space)."""
    if not paths.IS_WINDOWS:
        return False
    return any(_WIN_BAD.search(c) or c.endswith((" ", ".")) for c in path.split("/"))


def _denied_reason(dest: str) -> str | None:
    parts = dest.split("/")
    if any(d.lower() in DENY_DIRS for d in parts[:-1]):
        return "excluded folder"
    if DENY_NAME.search(parts[-1]):
        return "credential-like, key, log, transcript or binary file name"
    return None


def _add_text(col: TextCollection, src: Path, dest: str, cap: int) -> None:
    # git applies a .gitattributes of the checkout (eol=crlf, filters) to every file next to it: store it under another
    # name, so that cloning this repository again gives back exactly the bytes that were exported (import renames it back)
    final = dest + ".hr-renamed" if src.name == ".gitattributes" else dest
    if final in col.seen:
        if (
            col.seen[final] != dest
        ):  # not the same file named twice: two files would become one entry of the repository
            col.skipped.append(
                (dest, f"its name in the repository is already taken by {col.seen[final]}")
            )
        return
    if scan_secrets(dest.encode("utf-8", "replace")):
        # the NAME of the file is the secret (a path ends up in the repository, the marker and the manifest): not exported,
        # and listed without the name
        col.skipped.append(
            ("(a file whose name looks like a secret)", "the file name looks like a secret")
        )
        return
    why = hostile_path_reason(dest)
    if why:
        col.skipped.append((dest, f"unsafe name: {why}"))
        return
    try:
        st = os.lstat(src)
    except OSError:
        return
    if _is_reparse(st):
        col.skipped.append((dest, "symbolic link"))
        return
    if not _stat.S_ISREG(st.st_mode):
        return
    deny = _denied_reason(dest) or (
        _denied_reason(src.name) if DENY_NAME.search(src.name) else None
    )
    if deny:
        col.skipped.append((dest, deny))
        return
    if st.st_size > cap:
        col.skipped.append((dest, f"larger than {cap} bytes ({st.st_size})"))
        return
    try:
        # O_NOFOLLOW: a file swapped for a symlink between the lstat above and this open is refused, not followed;
        # O_NONBLOCK: a swap for a FIFO cannot hang the run. What is read is checked again on the open descriptor.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(_fs(src), flags)
        with os.fdopen(fd, "rb") as fh:
            fst = os.fstat(fh.fileno())
            if not _stat.S_ISREG(fst.st_mode):
                col.skipped.append((dest, "changed while being read"))
                return
            data = fh.read(cap + 1)
    except OSError as exc:
        col.skipped.append((dest, f"unreadable ({exc.strerror or 'error'})"))
        return
    if len(data) > cap:
        col.skipped.append((dest, f"larger than {cap} bytes"))
        return
    if b"\0" in data[:TEXT_SNIFF]:
        col.skipped.append((dest, "binary file"))
        return
    findings = scan_secrets(data)
    if not findings:  # a withheld file is not pushed, so it does not count
        key = _fold(final)
        folders = [_fold(final[:i]) for i, ch in enumerate(final) if ch == "/"]
        if key in col.folded or key in col.folded_dirs or any(f in col.folded for f in folders):
            # Linux can hold `Foo.md` and `foo.md` (or an accent written two ways) side by side, and a file `skills/Foo` next
            # to a folder `skills/foo/`; macOS and Windows cannot, and a disk that ignores case would end one of them FAILED
            # during `migrate import --apply`. The first one in sorted order keeps its place: the later one is left out, and
            # listed. The clash is of a file with a file, with the folder of a file, or the folder of this file with a file.
            col.skipped.append((dest, "its name differs only by case or accents from another file"))
            return
        col.folded[key] = final
        col.folded_dirs.update(folders)
        col.total += len(data)
        if col.budget and col.total > col.budget:
            raise MigrateError(
                f"the export is over the limit of {col.budget // 1048576} MB ([migrate] max_total_mb): nothing was pushed"
            )
    col.seen[final] = dest
    mode = "755" if (not paths.IS_WINDOWS and fst.st_mode & 0o111) else "644"
    col.files.append(TextFile(final, data, findings, mode))


def _walk_text(
    col: TextCollection, base: Path, dest_prefix: str, cap: int, skip_top: tuple[str, ...] = ()
) -> None:
    if _is_link_like(base):
        col.skipped.append((dest_prefix, "symbolic link"))
        return
    if not base.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        here = Path(dirpath)
        keep: list[str] = []
        for d in sorted(dirnames):
            rel = (here / d).relative_to(base).as_posix()
            if _is_link_like(here / d):
                col.skipped.append((f"{dest_prefix}/{rel}", "symbolic link"))
            elif here == base and d in skip_top:
                col.skipped.append((f"{dest_prefix}/{rel}", "synced by the account, not exported"))
            elif d.lower() in DENY_DIRS:
                col.skipped.append((f"{dest_prefix}/{rel}", "excluded folder"))
            else:
                keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            p = here / fn
            _add_text(col, p, f"{dest_prefix}/{p.relative_to(base).as_posix()}", cap)


# ------------------------------------------------------------------------------------------ the sanitized ~/.claude.json
def _mask_url(url: str) -> str:
    """Keep scheme and host. Of the path keep only plain lowercase words (mcp, sse, api): an id or token in a path is masked."""
    url = re.sub(r"(?<=://)[^/\s]*@", "", url)
    had_query = re.search(r"[?#]", url) is not None
    m = re.match(
        r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s?#]*)(/[^\s?#]*)?", re.split(r"[?#]", url, maxsplit=1)[0]
    )
    if not m:
        return "<masked>"
    segs = [
        s if re.fullmatch(r"[a-z][a-z-]{0,19}", s) else "<masked>"
        for s in (m.group(2) or "").split("/")[1:]
        if s
    ]
    tail = ("/" + "/".join(segs)) if segs else ""
    return m.group(1) + tail + ("?<masked>" if had_query else "")


_SECRET_FLAG = re.compile(r"(?i)^--?[\w-]*(key|token|secret|pass|pwd|auth|cred|bearer)")


def _scrub_args(items: list, key: str) -> list:
    """The arguments of an MCP server command: the value after --api-key, --token=VALUE, and any long token-looking word."""
    out: list = []
    mask_next = False
    for x in items:
        if not isinstance(x, str):
            out.append(_scrub(x, key))
            mask_next = False
            continue
        if mask_next and not x.startswith("-"):
            out.append("<masked>")
            mask_next = False
            continue
        flag = bool(_SECRET_FLAG.match(x))
        mask_next = flag and "=" not in x
        if flag and "=" in x:
            out.append(x.split("=", 1)[0] + "=<masked>")
        elif scan_secrets(x.encode()) or re.fullmatch(r"[A-Za-z0-9_-]{24,}", x):
            out.append("<masked>")
        else:
            out.append(x)
    return out


def _scrub(value, key: str = ""):
    """Recursively mask what may hold a secret in an MCP definition: env, headers, URL paths and queries, token-like arguments."""
    if isinstance(value, dict):
        if key in ("env", "headers", "oauth", "authorization"):
            return {k: "<masked>" for k in value}
        return {k: _scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        if key == "args":
            return _scrub_args(value, key)
        return [
            ("<masked>" if isinstance(x, str) and scan_secrets(x.encode()) else _scrub(x, key))
            for x in value
        ]
    if isinstance(value, str):
        if key in ("url", "serverUrl", "endpoint"):
            return _mask_url(value)
        return "<masked>" if scan_secrets(value.encode()) else value
    return value


def sanitized_claude_json(path: Path, cap: int) -> bytes | None:
    """~/.claude.json reduced to the MCP server definitions and the per-project trust, with every env/header value, URL
    query, and token-looking argument masked. None when the file is missing, too large, a link or not a JSON object."""
    try:
        st = os.lstat(path)
        if st.st_size > 20 * cap or _is_reparse(st):
            return None
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    out: dict = {}
    for k in (
        "mcpServers",
        "theme",
        "verbose",
        "editorMode",
        "preferredNotifChannel",
        "autoUpdates",
    ):
        if k in data:
            out[k] = _scrub(data[k], k)
    projects: dict = {}
    raw_projects = data.get("projects")
    for p, v in raw_projects.items() if isinstance(raw_projects, dict) else ():
        if isinstance(v, dict):
            keep = {
                k: _scrub(v[k], k)
                for k in (
                    "mcpServers",
                    "allowedTools",
                    "enabledMcpjsonServers",
                    "disabledMcpjsonServers",
                    "hasTrustDialogAccepted",
                    "ignorePatterns",
                )
                if k in v
            }
            if keep:
                projects[p] = keep
    out["projects"] = projects
    out["_note"] = (
        "sanitized by claude-migrate: login, user id, history and every env/header value are dropped or masked"
    )
    return (json.dumps(out, indent=1, sort_keys=True) + "\n").encode()


def _home_rel(p: Path, home: Path) -> str:
    """p relative to home, or ValueError. A '..' anywhere is refused: relative_to compares text and would let
    `.config/../../../etc/x` through as if it were inside home."""
    if ".." in p.parts:
        raise ValueError("'..' in path")
    return p.relative_to(home).as_posix()


def _expand_home(item: str, home: Path) -> Path:
    s = str(item)
    if s == "~":
        return home
    if s.startswith(("~/", "~\\")):
        return home / s[2:]
    p = Path(s)
    return p if p.is_absolute() else home / p


def collect_text(mc: _Cfg, include_files: tuple[str, ...] = ()) -> TextCollection:
    """Every text file that may be exported, scanned. Nothing is read outside ~/.claude, claude-hr's own three files,
    ~/.claude.json (sanitized) and the extra files that lie under the home folder."""
    col = TextCollection(budget=mc.max_total_bytes)
    cap = mc.max_file_bytes
    c = paths.claude_home()
    for name in ("CLAUDE.md", "settings.json", "keybindings.json"):
        _add_text(col, c / name, f"state/claude/{name}", cap)
    for sub in RESTORE_DIRS:
        _walk_text(
            col,
            c / sub,
            f"state/claude/{sub}",
            cap,
            skip_top=("synced",) if sub == "skills" else (),
        )
    for name in PLUGIN_FILES:
        _add_text(col, c / "plugins" / name, f"state/claude/plugins/{name}", cap)
    projects = c / "projects"
    if _is_link_like(projects):
        col.skipped.append(("state/claude/projects", "symbolic link"))
    elif projects.is_dir():
        try:
            names = sorted(projects.iterdir())
        except OSError:
            names = []
        for proj in names:
            if _is_link_like(proj):
                col.skipped.append((f"state/claude/projects/{proj.name}", "symbolic link"))
            elif proj.is_dir():
                _walk_text(col, proj / "memory", f"state/claude/projects/{proj.name}/memory", cap)
    for src, dest in (
        (paths.user_config_file(), "state/home/.claude-hr/config.toml"),
        (paths.state_dir() / "install.json", "state/home/.claude-hr/state/install.json"),
        (
            paths.state_dir() / "applied-version.json",
            "state/home/.claude-hr/state/applied-version.json",
        ),
    ):
        _add_text(col, src, dest, cap)
    home = paths.home()
    for item in (*mc.extra_files, *include_files):
        p = _expand_home(item, home)
        try:
            rel = _home_rel(p, home)
        except ValueError:
            col.skipped.append((str(item), "outside the home folder"))
            continue
        if not _inside_real(home, p.parent):
            col.skipped.append(
                (str(item), "outside the home folder (a symbolic link leads out of it)")
            )
            continue
        try:
            is_folder = _stat.S_ISDIR(os.lstat(p).st_mode)
        except OSError:
            col.skipped.append((str(item), "not found"))
            continue
        if is_folder:
            col.skipped.append((str(item), "a folder, not a file: name the files you want"))
            continue
        _add_text(col, p, f"state/home/{rel}", cap)
    san = sanitized_claude_json(paths.claude_global_json(), cap)
    if san is not None:
        col.files.append(
            TextFile("state/home/.claude.json.sanitized", san, scan_secrets(san), "644")
        )
    return col


# ------------------------------------------------------------------------------------------ private engineering state
# The plans, decisions, handoff and lessons of a work tree that claude-hr enrolled PRIVATELY live in its untracked
# `.claude/hr/` and `.claude/hr-eng.toml` (eng/enroll.py keeps a registry of those work trees). They travel as text, scanned
# and capped like every other file, below state/engineering/<slug>/ with one index of what each folder is.
ENG_DIR = "state/engineering"
ENG_INDEX = f"{ENG_DIR}/index.json"
ENG_SCHEMA = 1
ENG_PATHS = (".claude/hr-eng.toml", ".claude/hr")
_ENG_SLUG = re.compile(
    r"[0-9a-f]{12}(?:-[0-9a-f]{4,8})?"
)  # the 0.7.0 shape, or the 0.7.1 one with the registry id


def eng_slug(origin: str | None, name: str, rid: int | None = None) -> str:
    """The stable name of a work tree in the export: 12 hex digits (a hash of the normalized origin, owner/name on any host,
    and the folder name), then, in a 0.7.1 export, '-' and the registry id of the work tree in hex (at least 4 digits). The id
    is always there, so a second clone that appears later changes nobody's slug. Every work tree gets its own slug."""
    key = f"{(_remote_slug(origin) if origin else None) or '-'}|{name.lower()}"
    slug = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return slug if rid is None else f"{slug}-{rid:04x}"


def collect_engineering(col: TextCollection, mc: _Cfg) -> list[dict]:
    """Add the private engineering text of every registered work tree that still has it to `col`. A work tree is left out
    (and listed as skipped) when a link is on the way to the folder, git does not find it, or the claude-hr exclude block
    is gone (the folder would show up in git). Returns [{slug, name, origin, prefix}] of the work trees collected from."""
    from . import gitexclude
    from .eng import enroll, project

    found: list[dict] = []
    used: set[str] = set()
    enroll.registry_ensure_ids()  # a row of 0.7.0 gets its id now, so the slug below never changes between exports
    rows = sorted(enroll.registry_read(), key=lambda r: r["id"])

    ready: list[tuple] = []
    for row in rows:
        top = Path(row["path"])
        name = _printable(top.name or str(top), 80)
        if not any(os.path.lexists(top / rel) for rel in ENG_PATHS):
            continue
        shown = f"engineering/{name}"
        if any(project.write_path_problem(top, rel) for rel in ENG_PATHS):
            col.skipped.append((shown, "a symbolic link or junction on the way"))
            continue
        loc, _why = gitexclude.locate(top)
        if loc is None or gitexclude.block_state(loc.exclude) != "present":
            col.skipped.append(
                (shown, "not a git work tree, or its claude-hr exclude block is gone")
            )
            continue
        ready.append((row, top, name, shown, enroll.origin_of(loc.common_dir)))
    for row, top, name, shown, origin in ready:
        slug = eng_slug(
            origin, top.name, row["id"]
        )  # always the id: a twin that appears later changes no slug
        if slug in used:  # only a hash collision gets here
            col.skipped.append((shown, "its export name is taken by another work tree"))
            continue
        used.add(slug)
        prefix = f"{ENG_DIR}/{slug}"
        _add_text(col, top / ENG_PATHS[0], f"{prefix}/{ENG_PATHS[0]}", mc.max_file_bytes)
        _walk_text(col, top / ENG_PATHS[1], f"{prefix}/{ENG_PATHS[1]}", mc.max_file_bytes)
        found.append({"slug": slug, "name": name, "origin": origin, "prefix": prefix})
    return found


def engineering_index(projects: list[dict], exported: set[str]) -> bytes:
    """state/engineering/index.json: for each work tree that has at least one exported file, its slug, display name,
    cleaned origin URL and the paths (below the work tree) of those files. b'' when there is none."""
    items = []
    for p in projects:
        pre = p["prefix"] + "/"
        rels = sorted(d[len(pre) :] for d in exported if d.startswith(pre))
        if rels:
            items.append(
                {"slug": p["slug"], "name": p["name"], "origin": p["origin"], "files": rels}
            )
    if not items:
        return b""
    return (json.dumps({"schema": ENG_SCHEMA, "projects": items}, indent=1) + "\n").encode()


# ------------------------------------------------------------------------------------------------------------- config
@dataclass(frozen=True)
class _Cfg:
    allowed_owners: tuple[str, ...]
    deny_repos: tuple[str, ...]
    scan_roots: tuple[str, ...]
    scan_depth: int
    max_file_bytes: int
    max_total_bytes: int
    extra_files: tuple[str, ...]


def _cfg_list(value, key: str) -> tuple[str, ...]:
    if (
        isinstance(value, str)
        or not isinstance(value, (list, tuple))
        or not all(isinstance(x, str) for x in value)
    ):
        raise MigrateError(f"configuration [migrate] {key} must be a list of strings")
    return tuple(value)


def _cfg_int(value, key: str, low: int) -> int:
    if isinstance(value, bool):
        raise MigrateError(f"configuration [migrate] {key} must be a whole number")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise MigrateError(f"configuration [migrate] {key} must be a whole number") from None
    if n < low:
        raise MigrateError(f"configuration [migrate] {key} must be at least {low}")
    return n


def _load_cfg(cfg) -> _Cfg:
    """The `[migrate]` section with its defaults; a wrong type refuses (it is a safety setting)."""

    def get(key: str, default):
        getter = getattr(cfg, "get", None)
        return getter(f"migrate.{key}", default) if getter else default

    owners = tuple(
        o.strip().lower() for o in _cfg_list(get("allowed_owners", []), "allowed_owners")
    )
    for o in owners:
        if not _OWNER_RE.fullmatch(o):
            raise MigrateError(
                f"configuration [migrate] allowed_owners: not a GitHub account name: {_printable(o, 60)!r}"
            )
    deny = tuple(parse_repo(r).lower() for r in _cfg_list(get("deny_repos", []), "deny_repos"))
    return _Cfg(
        allowed_owners=owners,
        deny_repos=deny,
        scan_roots=_cfg_list(get("repo_scan_roots", ["~"]), "repo_scan_roots"),
        scan_depth=_cfg_int(get("repo_scan_depth", 6), "repo_scan_depth", 0),
        max_file_bytes=_cfg_int(get("max_file_kb", 5120), "max_file_kb", 1) * 1024,
        max_total_bytes=_cfg_int(get("max_total_mb", 100), "max_total_mb", 1) * 1024 * 1024,
        extra_files=_cfg_list(get("extra_files", []), "extra_files"),
    )


# ---------------------------------------------------------------------------------------------- git and gh (external)
def _exe(name: str) -> str:
    from . import procutil

    exe = procutil.resolve_exe(
        name
    )  # absolute PATH entries only: never a `git.exe` that sits in the current folder
    if not exe:
        hint = "install git" if name == "git" else "install the GitHub CLI and run `gh auth login`"
        raise MigrateError(f"{name} was not found on PATH ({hint})")
    return exe


_GIT_STRIP = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_SYSTEM",
    "GIT_EXTERNAL_DIFF", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND", "GIT_EXEC_PATH",
    # who the commit is by comes from claude-migrate, not from the environment of the person who runs it
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_CURL_VERBOSE",
    # nothing from the environment may switch off or redirect the checks of the TLS connection that carries the gh token, or ask
    # for a password through another program. THIS LIST is the control for that: git reads GIT_SSL_NO_VERIFY after its
    # configuration files and the variable wins, so a `-c http.sslVerify=true` would not help against it
    "GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_SSL_CERT", "GIT_SSL_KEY", "GIT_SSL_VERSION",
    "GIT_SSL_CIPHER_LIST", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "GIT_SSH", "GIT_ALLOW_PROTOCOL",
    "GIT_PROTOCOL_FROM_USER", "GIT_TEMPLATE_DIR", "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS", "GIT_ATTR_SOURCE",
    "GIT_SSH_VARIANT", "GIT_HTTP_PROXY_AUTHMETHOD", "GIT_PUSH_CERT_NONCE",
    # where git's error text goes (a left-over value could send it to a file), and lazy fetching (the blob-less look at a
    # repository that is not ours needs it; the read-only questions about local clones set their own value, see _ro_env)
    "GIT_REDIRECT_STDERR", "GIT_NO_LAZY_FETCH",
)  # fmt: skip
_GIT_STRIP_PREFIXES = (  # whole families
    "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_", "GIT_TRACE", "GIT_SSL_", "GIT_CURLOPT", "GIT_PROXY_SSL", "GIT_CURL_",
)  # fmt: skip


def _github_com_env(source) -> dict[str, str]:
    """A copy of the environment that can only mean github.com: no GH_HOST, GH_REPO or enterprise token, and no GH_TOKEN or
    GITHUB_TOKEN when GH_HOST names another host (that token belongs to that host). Used for gh and, because the credential
    helper `gh auth git-credential` inherits it, for git."""
    drop = {"GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
    host = next((v for k, v in source.items() if k.upper() == "GH_HOST"), "github.com")
    if host.strip().lower() not in ("", "github.com"):
        drop |= {"GH_TOKEN", "GITHUB_TOKEN"}
    return {k: v for k, v in source.items() if k.upper() not in drop}


def _git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in _github_com_env(os.environ).items()
        if k.upper() not in _GIT_STRIP
        # no trace output (GIT_TRACE_CURL would write the Authorization header of the push to wherever it is pointed)
        and not k.upper().startswith(_GIT_STRIP_PREFIXES)
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        LC_ALL="C",
        GCM_INTERACTIVE="never",
    )
    return env


@dataclass
class _GitResult:
    rc: int
    out: bytes
    err: str

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", "replace")


def _git_base(extra: list[str]) -> list[str]:
    cmd = [_exe("git")]
    for kv in (
        f"core.hooksPath={os.devnull}",
        "core.fsmonitor=false",
        "core.autocrlf=false",
        "core.longpaths=true",
        "core.pager=cat",
        "commit.gpgsign=false",
        "log.showSignature=false",
        "user.name=claude-migrate",
        "user.email=claude-migrate@localhost.invalid",
        # the only network protocol is HTTPS to the named repository, and its certificate is checked (http.sslVerify=true
        # beats a `http.sslVerify=false` of a configuration file, but NOT a GIT_SSL_NO_VERIFY in the environment: git reads
        # that variable after the configuration, and it wins. That one is removed from the environment, see _GIT_STRIP).
        # `ext::`, `ssh`, plain `http` and `file` are refused: a backend that needs one of them (the tests' local
        # repositories) names it itself in git_config(), which comes after these.
        "protocol.allow=never",
        "protocol.https.allow=always",
        "http.sslVerify=true",
    ):
        cmd += ["-c", kv]
    items = iter(extra)
    for (
        item
    ) in items:  # `git_config()` items are `k=v`; a literal "-c" followed by `k=v` is accepted too
        cmd += ["-c", next(items, "")] if item == "-c" else ["-c", item]
    return cmd


def _git(
    args: list[str],
    *,
    cwd: Path,
    backend: Backend | None = None,
    timeout: int = GIT_TIMEOUT,
    check: bool = True,
    input: bytes | None = None,  # noqa: A002  (the name subprocess.run uses)
) -> _GitResult:
    """The ONE place git is run: no prompt, no user or system configuration, no hooks, no fsmonitor, no input from a
    terminal, a timeout, and the credential configuration of the backend. Output is never logged here; errors are redacted.

    `cwd` is always a folder that claude-migrate made (the temporary area, or a clone inside it), never the folder the command
    was started in: git reads the `.git/config` of the repository that contains its working folder, and the start folder may be
    somebody else's (a hostile `url.X.insteadOf`, `protocol.ext.allow`, `http.proxy` would act on the push). GIT_CEILING_DIRECTORIES
    keeps the search for a repository from climbing out of that folder into one of its parents (a home folder kept in git)."""
    import subprocess

    extra = backend.git_config() if backend is not None else []
    cmd = _git_base(list(extra)) + list(args)
    env = _git_env()
    env["GIT_CEILING_DIRECTORIES"] = str(Path(os.path.abspath(cwd)).parent)
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            cwd=str(cwd),
            env=env,
            timeout=timeout,
            **({"input": input} if input is not None else {"stdin": subprocess.DEVNULL}),
        )
    except subprocess.TimeoutExpired:
        raise MigrateError(f"git {args[0]} did not finish within {timeout} s") from None
    except OSError as exc:
        raise MigrateError(f"cannot run git: {exc.strerror or exc}") from None
    res = _GitResult(r.returncode, r.stdout, r.stderr.decode("utf-8", "replace"))
    if check and res.rc != 0:
        raise MigrateError(f"git {args[0]} failed: {_redact(res.err or res.text)}")
    return res


class Backend:
    """What migrate needs from GitHub. The production one is GhBackend; tests use a fake with a local bare repository."""

    def login(self) -> str:
        raise NotImplementedError

    def repo_info(self, owner: str, name: str) -> dict:
        raise NotImplementedError

    def remote_url(self, owner: str, name: str) -> str:
        raise NotImplementedError

    def git_config(self) -> list[str]:
        return []


class GhBackend(Backend):
    """GitHub through the `gh` CLI and git over HTTPS with gh's own login. No token is ever read, printed or stored here."""

    TIMEOUT = 60

    @staticmethod
    def _env() -> dict[str, str]:
        env = _github_com_env(os.environ)
        env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
        return env

    def _gh(self, *args: str) -> str:
        import subprocess

        cmd = [_exe("gh"), *args]
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                env=self._env(),
                timeout=self.TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise MigrateError(f"gh did not answer within {self.TIMEOUT} s") from None
        except OSError as exc:
            raise MigrateError(f"cannot run gh: {exc.strerror or exc}") from None
        err = r.stderr.decode("utf-8", "replace")
        if r.returncode != 0:
            low = err.lower()
            if "http 404" in low:
                raise MigrateError("not found or no access")
            if (
                "gh auth login" in low
                or "http 401" in low
                or "bad credentials" in low
                or "authentication" in low
            ):
                raise MigrateError("not logged in to GitHub: run `gh auth login`")
            raise MigrateError(
                f"gh failed: {_redact(err or r.stdout.decode('utf-8', 'replace'), 200)}"
            )
        return r.stdout.decode("utf-8", "replace")

    def login(self) -> str:
        try:
            data = json.loads(self._gh("api", "--hostname", "github.com", "user"))
        except ValueError:
            raise MigrateError("gh gave an unreadable answer for the logged-in user") from None
        login = data.get("login") if isinstance(data, dict) else None
        if not isinstance(login, str) or not login.strip():
            raise MigrateError("not logged in to GitHub: run `gh auth login`")
        return login.strip()

    def repo_info(self, owner: str, name: str) -> dict:
        try:
            data = json.loads(self._gh("api", "--hostname", "github.com", f"repos/{owner}/{name}"))
        except ValueError:
            raise MigrateError(f"gh gave an unreadable answer for {owner}/{name}") from None
        if not isinstance(data, dict):
            raise MigrateError(f"gh gave an unreadable answer for {owner}/{name}")
        full = str(data.get("full_name", "")).lower()
        if (
            full and full != f"{owner}/{name}".lower()
        ):  # (GitHub always sends full_name; an answer without it is not refused)
            # GitHub redirects a renamed or transferred repository: pushing would go to the new place, not to the named one
            raise MigrateError(
                f"{owner}/{name} was renamed or moved (GitHub says {_printable(full, 100)!r}): name it exactly"
            )
        perms = data.get("permissions")
        push = perms.get("push") if isinstance(perms, dict) else None
        return {
            "private": data.get("private") is True
            and str(data.get("visibility", "private")).lower() == "private",
            "fork": data.get("fork") is not False,
            "archived": data.get("archived") is not False,
            "default_branch": data.get("default_branch")
            if isinstance(data.get("default_branch"), str)
            else None,
            "can_push": push if isinstance(push, bool) else None,
        }

    def remote_url(self, owner: str, name: str) -> str:
        return f"https://github.com/{owner}/{name}.git"

    def git_config(self) -> list[str]:
        # the first entry empties the list of helpers (a configured helper would be asked first); then gh answers. The helper
        # starts with `!`, so git hands it to a shell: gh is named by its ABSOLUTE path (found like every other program here,
        # never through a PATH entry that is empty or relative, which a shell would read as the current folder), with `/`
        # separators and in single quotes, a single quote inside the path written as '\''.
        gh = _exe("gh").replace("\\", "/").replace("'", "'\\''")
        return ["credential.helper=", f"credential.helper=!'{gh}' auth git-credential"]


# ---------------------------------------------------------------------------------------------------------- temp folder
class _TempArea:
    """A fresh folder under <state>/migrate for clones, removed in every case. A marker file in the parent proves the parent is
    ours; only a child of such a parent is ever deleted."""

    def __enter__(self) -> _TempArea:
        import tempfile

        parent = paths.state_dir() / "migrate"
        try:
            if parent.is_symlink():
                raise MigrateError(f"{parent} is a symbolic link: refusing to use it")
            parent.mkdir(parents=True, exist_ok=True)
            mark = parent / TEMP_MARK
            if not mark.exists():
                mark.write_text(
                    "claude-migrate keeps its disposable clones and its review folders in this folder\n"
                )
            self.parent = parent
            self._sweep_stale()
            self.dir = Path(tempfile.mkdtemp(prefix="m-", dir=str(parent)))
        except OSError as exc:
            raise MigrateError(
                f"cannot create a temporary folder under {parent}: {exc.strerror or exc}"
            ) from None
        return self

    def new_dir(self, name: str) -> Path:
        return self.dir / name

    def _owned(self, child: Path) -> bool:
        return (
            child.parent == self.parent
            and child.name.startswith("m-")
            and (self.parent / TEMP_MARK).is_file()
            and not child.is_symlink()
        )

    def _sweep_stale(self) -> None:
        """Clones left by a run that was killed (older than a day; we hold the migrate lock)."""
        try:
            for child in self.parent.iterdir():
                if (
                    child.name.startswith("m-")
                    and child.is_dir()
                    and time.time() - child.stat().st_mtime > 86400
                ):
                    if self._owned(child):
                        _rmtree(child)
        except OSError:
            pass

    def __exit__(self, *_exc) -> None:
        child = getattr(self, "dir", None)
        if child is not None and self._owned(child):
            for _ in range(4):
                _rmtree(child)
                if not child.exists():
                    break
                time.sleep(0.3)
            if child.exists():
                print(
                    f"migrate: could not remove the temporary folder {child}: delete it by hand",
                    file=sys.stderr,
                )
        try:  # nothing else lives here (no review folder): leave no trace
            if os.listdir(self.parent) == [TEMP_MARK]:
                (self.parent / TEMP_MARK).unlink()
                self.parent.rmdir()
        except OSError:
            pass


def _migrate_lock():
    from . import filelock

    class _Locked:
        def __enter__(self):
            self._cm = filelock.locked(paths.state_dir() / "migrate.lock")
            try:
                return self._cm.__enter__()
            except filelock.LockTimeout:
                raise MigrateError(
                    "another claude-hr migrate is running (its lock was not released within 30 s)"
                ) from None
            except OSError as exc:
                raise MigrateError(f"cannot take the migrate lock: {exc.strerror or exc}") from None

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

    return _Locked()


# --------------------------------------------------------------------------------------------- local clones (rule 5, REPOS.md)
_SCAN_SKIP = {
    ".cache", ".local", ".npm", ".claude", ".cargo", ".rustup", "snap", ".venv", "venv", ".nvm", "node_modules",
    ".config", ".headroom", ".claude-hr", "__pycache__", "site-packages", ".gradle", ".m2", ".trash", ".docker",
    ".vscode-server",
}  # fmt: skip
_SCAN_SKIP_OS = {"win32": {"appdata"}, "darwin": {"library"}}


@dataclass
class _Scan:
    clones: list[Path] = field(default_factory=list)  # full clones (a .git folder), for REPOS.md
    remotes: list[tuple[Path, str]] = field(
        default_factory=list
    )  # (where, URL) of every clone, worktree, bare repo
    complete: bool = True
    unreadable: int = 0
    unparsed: int = 0  # remote URLs that are not local paths and could not be read as owner/name (see _refuse_if_local_clone)
    roots: tuple[str, ...] = ()
    depth: int = 0


_EXTENDED_DRIVE = re.compile(r"\\\\\?\\[A-Za-z]:\\")


def _looks_unc(text: str) -> bool:
    """Would Windows read this path as a place on the network? Windows swaps `/` for `\\` before it looks at a path, so
    `//host/share`, `/\\host\\share` and `\\/host/share` are all `\\\\host\\share`; `\\\\?\\UNC\\host\\share`, `\\\\.\\UNC\\...`, the device
    spelling `\\\\.\\C:\\..\\UNC\\host\\share` and the NT spelling `\\??\\UNC\\...` lead there too. The only path that starts with
    two separators and stays on this machine is the long form of a drive path, `\\\\?\\C:\\...`, with no `..` in it. A string
    test only: it says nothing about the system it runs on (see _network_path)."""
    s = text.strip().replace("/", "\\")
    if s.startswith("\\??\\"):
        return True
    if not s.startswith("\\\\"):
        return False
    m = _EXTENDED_DRIVE.match(s)
    if m is None:
        return True
    # `..` (and its look-alikes made of dots and blanks) in the long form would still climb out of the drive
    return any(c and not c.strip(". ") for c in s[m.end() :].split("\\"))


def _network_path(text: str) -> bool:
    """Windows opens an SMB connection (and offers the user's NTLM credentials) to open `\\\\host\\share` or `//host/share`: a
    path that a repository's own files point to is never followed there. Only Windows reads such a path that way."""
    return paths.IS_WINDOWS and _looks_unc(text)


def _read_small(path: Path, limit: int = 2_000_000) -> str | None:
    """The text of a small REGULAR file that is not a link, or None. The file belongs to somebody else's repository: it may be
    a link to /dev/zero (no size), a FIFO (opening it blocks forever), or larger than it says. So: lstat, open without
    following a link and without blocking, check the opened descriptor again, and never read more than `limit` + 1 bytes. A
    path on the network is never opened, whoever built it: the check is on the FINAL path, so every caller is covered (a
    pointer that was joined onto a git directory can replace its left side)."""
    if _network_path(str(path)):
        return None
    try:
        st = os.lstat(_fs(path))
        if _is_reparse(st) or not _stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(_fs(path), flags)
        with os.fdopen(fd, "rb") as fh:
            if not _stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            data = fh.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit:
        return None
    return data.decode("utf-8", "replace")


def _config_urls(text: str) -> list[str]:
    """The `url` and `pushurl` values of the [remote "..."] sections of a git config file."""
    urls: list[str] = []
    in_remote = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            head, _, rest = s.partition("]")  # git allows a key on the line of its section header
            in_remote = head.lower().startswith(("[remote ", "[remote.", '[remote"'))
            s = rest.strip()
        if in_remote and "=" in s:
            k, _, v = s.partition("=")
            if k.strip().lower() in ("url", "pushurl"):
                words = (
                    v.strip().strip('"').split()
                )  # a URL has no blank: what follows one is a comment
                if words:
                    urls.append(words[0].strip('"'))
    return urls


def _urls_of_gitdir(gitdir: Path) -> tuple[list[str], bool]:
    """(URLs, readable) of a git directory: its config, the config of the common directory of a worktree, and the configs of
    its submodules (.git/modules/**)."""
    urls: list[str] = []
    readable = False
    if _network_path(str(gitdir)):
        return urls, False
    cfgs = [gitdir / "config"]
    common = _read_small(gitdir / "commondir", 4096)
    blocked = False
    if common and common.strip():
        if _network_path(common):
            blocked = True  # not followed: the remotes of that git directory stay unread, and the answer says so
        else:
            cfgs.append((gitdir / common.strip()) / "config")
    mods = gitdir / "modules"
    if mods.is_dir() and not _is_link_like(mods):
        n = 0
        for dp, dns, fns in os.walk(mods, followlinks=False):
            dns[:] = [d for d in dns if not _is_link_like(os.path.join(dp, d))]
            if "config" in fns:
                cfgs.append(Path(dp) / "config")
            n += 1
            if n > 400 or len(Path(dp).relative_to(mods).parts) > 4:
                dns[:] = []
    for cfg_path in cfgs:
        text = _read_small(cfg_path)
        if text is not None:
            readable = True
            urls += _config_urls(text)
    return urls, readable and not blocked


def _gitdir_pointer(here: Path, text: str | None) -> Path | None:
    """The git directory a `.git` FILE points to (`gitdir: PATH`), or None when it is not such a file or the path is a network
    path (never followed on Windows)."""
    m = re.match(r"gitdir:\s*(.+)", (text or "").strip())
    if not m:
        return None
    target = m.group(1).strip()
    if _network_path(target):
        return None
    gd = Path(target)
    return gd if gd.is_absolute() else here / gd


def _dot_git_target(here: Path) -> tuple[Path | None, bool]:
    """(the git directory the `.git` entry of folder `here` leads to, or None when it cannot be used; whether `here` has a `.git`
    entry at all). A regular file is a pointer to a git directory (a worktree, a submodule); a LINK (or junction) is resolved
    once and must lead to a git directory; nothing is followed through a second link and nothing on the network."""
    p = here / ".git"
    try:
        st = os.lstat(_fs(p))
    except OSError:
        return None, False
    if _is_reparse(st):
        try:
            shown = os.readlink(_fs(p))
            if _network_path(shown):
                return None, True
            real = Path(os.path.realpath(p))
        except (OSError, ValueError):
            return None, True
        if _network_path(str(real)) or not real.is_dir() or _is_link_like(real):
            return None, True
        return real, True
    if _stat.S_ISDIR(st.st_mode):
        return p, True
    if _stat.S_ISREG(st.st_mode):
        return _gitdir_pointer(here, _read_small(p, 4096)), True
    return None, True


def _urls_of_dot_git(here: Path) -> tuple[list[str], bool] | None:
    """(URLs, readable) of the `.git` entry of folder `here`, or None when there is none."""
    gitdir, present = _dot_git_target(here)
    if not present:
        return None
    return ([], False) if gitdir is None else _urls_of_gitdir(gitdir)


# What git itself opens when it runs in a repository: besides the files of the git directory, every path that the repository's
# own configuration names. On Windows a path on a network share is opened by connecting to that host and offering the user's
# NTLM credentials, so a clone that names one is not asked anything (see _git_would_open_network).
_CONFIG_PATH_KEYS = frozenset({"excludesfile", "attributesfile", "worktree"})
_ALTERNATES_MAX = 64  # more alternates than this are not looked at one by one: not vetted


def _continues(line: str) -> bool:
    """Does this line of a git configuration file end in a backslash that joins it to the next line (an odd number of them: `\\\\`
    is an escaped backslash and joins nothing)?"""
    line = line.rstrip("\r")
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def _config_names_network(text: str) -> bool:
    """Does this git configuration file name a path on a network share where git would open it, or hold anything that is not
    vetted here? Looked at: `core.excludesFile`, `core.attributesFile`, `core.worktree`, `mailmap.file` (a value is read the way git reads it: git
    joins quoted and unquoted pieces, so `/""/host/share` is `//host/share`, and every `"` is dropped). (A remote's URL is not
    opened by the read-only questions, and `core.hooksPath` and `core.fsmonitor` are overridden on the command line: neither is
    looked at.) On Windows, where a path of that shape is a network share, two things are not vetted either, and make this
    answer yes: ANY entry of an `include` / `includeIf` section (the file it names is another configuration that would have to
    be followed, and includes can be nested), and a line that ends in a backslash (git joins it to the next line, but not in a
    comment: a reader that guesses wrong would miss a key; it is simpler to look no further)."""
    windows = paths.IS_WINDOWS
    text = text.lstrip("\ufeff")  # git skips a byte order mark
    if windows and any(_continues(ln) for ln in text.split("\n")):
        return True
    section = ""
    for line in text.splitlines():
        s = line.strip()
        while s.startswith(
            "["
        ):  # git takes several section headers on one line: `[core][include] path = x`
            head, _, rest = s.partition("]")  # and a key on the line of its section header
            section = head[1:].strip().lower()
            s = rest.strip()
        base = re.match(r"[a-z0-9-]*", section)
        is_include = base is not None and base.group() in ("include", "includeif")
        if windows and is_include and s and not s.startswith(("#", ";")):
            return True
        key, sep, value = s.partition("=")
        if not sep:
            continue
        key = key.strip().lower()
        value = value.replace('"', "").strip()
        if (
            (is_include and key == "path")
            or (section == "core" and key in _CONFIG_PATH_KEYS)
            or (section == "mailmap" and key == "file")
        ) and _network_path(value):
            return True
    return False


def _read_vet(path: Path, limit: int = 2_000_000) -> str | None:
    """The text of a file that git will read, '' when there is no such file, and None when there is one that cannot be read
    safely (a link, a FIFO, too large, or on the network): git is not run where that is so."""
    if _network_path(str(path)):
        return None
    if not os.path.lexists(_fs(path)):
        return ""
    return _read_small(path, limit)


def _git_dir_opens_network(gitdir: Path) -> bool:
    """Would git, in the repository whose git directory is `gitdir`, open a path on the network? True also when one of the files
    that tell cannot be read safely. Looked at: `commondir` (a worktree's shared git directory), the configuration of both
    directories (include paths, excludes, attributes, worktree: see _config_names_network), `objects/info/alternates` and, on
    Windows, the `info/alternates` of each alternate (git follows them, and they are not followed here), and the worktrees listed
    in `worktrees/*/gitdir` (`git worktree list` opens them). On Windows a `config.worktree` is not looked into either: its
    presence is enough."""
    dirs = [gitdir]
    common = _read_vet(gitdir / "commondir", 4096)
    if common is None:
        return True
    if common.strip():
        if _network_path(common):
            return True
        dirs.append(gitdir / common.strip())
    windows = paths.IS_WINDOWS
    for d in dirs:
        worktree_config = (
            d / "config.worktree"
        )  # a configuration of its own, read after `config`: not looked into
        if _network_path(str(worktree_config)) or (
            windows and os.path.lexists(_fs(worktree_config))
        ):
            return True
        config = _read_vet(d / "config")
        if config is None or _config_names_network(config):
            return True
        alternates = _read_vet(d / "objects" / "info" / "alternates")
        if alternates is None:
            return True
        entries = [
            ln.strip()
            for ln in alternates.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if windows and len(entries) > _ALTERNATES_MAX:
            return True
        for line in entries:
            # git joins quoted pieces and reads `\\` as one backslash; the entry is vetted in both readings
            plain = line.replace('"', "")
            for entry in (plain, plain.replace("\\\\", "\\")):
                if not entry:
                    continue
                if _network_path(entry):
                    return True
                if windows:
                    # git follows the alternates of an alternate; a repository that has some of its own is not followed here
                    nested = _read_vet(d / "objects" / entry / "info" / "alternates")
                    if nested is None or any(
                        x.strip() and not x.strip().startswith("#") for x in nested.splitlines()
                    ):
                        return True
    wdir = dirs[-1] / "worktrees"
    if _network_path(str(wdir)):
        return True
    if os.path.lexists(_fs(wdir)):
        if _is_link_like(wdir):
            return True
        try:
            with os.scandir(_fs(wdir)) as listing:
                names = [e.name for e in listing]
        except OSError:
            return True
        if len(names) > 300:  # more than a report looks at: not vetted, so not asked
            return True
        for name in names:
            pointer = _read_vet(wdir / name / "gitdir", 4096)
            if pointer is None or any(_network_path(ln) for ln in pointer.splitlines()):
                return True
    return False


def _git_would_open_network(folder: Path) -> bool:
    """Before any git command is run in the clone at `folder`: do its `.git` and the files git reads there name a path on a
    network share (or cannot be read safely)? A folder with no `.git` has nothing to look at: git finds no repository there (the
    ceiling of _ro_env stops it from climbing into a parent) and says so."""
    if _network_path(str(folder)):
        return True
    gitdir, present = _dot_git_target(folder)
    if not present:
        return False
    return gitdir is None or _git_dir_opens_network(gitdir)


def scan_clones(roots: tuple[str, ...], depth: int, budget: float) -> _Scan:
    """Find git clones (full clones, worktrees, submodules, bare repositories) under `roots`, to `depth` levels, within `budget`
    seconds, and the remote URLs they declare. Nothing is run: the git config files are read as text."""
    scan = _Scan(roots=tuple(roots), depth=depth)
    deadline = time.monotonic() + budget
    home = paths.home()
    skip = _SCAN_SKIP | _SCAN_SKIP_OS.get(sys.platform, set())

    def on_error(_exc: OSError) -> None:
        scan.unreadable += 1

    for root in roots:
        base = _expand_home(root, home)
        if not base.is_dir():
            continue
        base_depth = len(base.parts)
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False, onerror=on_error):
            if time.monotonic() > deadline:
                scan.complete = False
                return scan
            here = Path(dirpath)

            def note(urls_readable: tuple[list[str], bool], where: Path = here) -> None:
                urls, readable = urls_readable
                if not readable:
                    scan.unreadable += 1
                scan.remotes.extend((where, u) for u in urls)

            # A clone does NOT end the search below it: the scan root itself may be a clone (a home folder kept in git), and a
            # client repository may lie inside another working tree (an ignored sub-folder, a folder of repositories). Only the
            # git directory is not entered; the usual bulky folders are skipped below.
            if ".git" in dirnames and not _is_link_like(here / ".git"):
                scan.clones.append(here)
                note(_urls_of_gitdir(here / ".git"))
            elif ".git" in filenames or ".git" in dirnames:
                # a worktree or a submodule (a `.git` file: its remotes are those of the git directory it points to), or a `.git`
                # that is itself a link: resolved once and read only if it leads to a git directory
                note(_urls_of_dot_git(here) or ([], False))
            elif (
                "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames
            ):  # a bare repository: no working tree below it
                note(_urls_of_gitdir(here))
                dirnames[:] = []
                continue
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git"
                and d.lower() not in skip
                and not _is_link_like(os.path.join(dirpath, d))
            )
            if len(here.parts) - base_depth >= depth:
                dirnames[:] = []
    return scan


def add_cwd_clone(scan: _Scan) -> None:
    """The git clone this command was started in (if any) counts too, wherever it lies: it is the repository most likely to be
    named by mistake, and it may be outside the scan roots or deeper than the scan depth."""
    try:
        here = Path.cwd()
    except OSError:
        return
    for d in (here, *here.parents):
        found = _urls_of_dot_git(d)
        if found is None:
            continue
        urls, readable = found
        if not readable:
            scan.unreadable += 1
        scan.remotes.extend((d, u) for u in urls)
        return


def _is_local_remote(url: str) -> bool:
    """A remote that is a path on this machine (or a file: URL): it cannot be a repository of GitHub."""
    u = url.strip()
    return (
        not u
        or u.lower().startswith("file:")
        or u.startswith(("/", "./", "../", "~", "\\\\"))
        or bool(re.match(r"[A-Za-z]:[\\/]", u))
    )


def _refuse_if_local_clone(scan: _Scan, slug: str) -> None:
    want = slug.lower()
    unparsed = 0
    for where, url in scan.remotes:
        got = _remote_slug(url)
        if got == want:
            raise MigrateError(
                f"{slug} is a remote of the git clone at {_printable(where, 200)}: a repository you work in must never be the "
                f"migration target (choose a new, empty, private repository)"
            )
        if got is None and not _is_local_remote(url):
            unparsed += (
                1  # a shortcut (`url.X.insteadOf`) or an odd form: this check could not look at it
            )
    scan.unparsed = unparsed


# --------------------------------------------------------------------------------------------- inventory and REPOS.md
def _ro_env(repo: Path | None = None) -> dict[str, str]:
    """The environment of a read-only question: git's own (see _git_env), no optional locks, no lazy fetching and no transport
    of any kind. A clone that is not ours may declare itself a partial clone (`extensions.partialClone`) with a promisor remote
    whose URL is a program (`ext::...`) or is rewritten by `insteadOf`: `status`, `log` or `for-each-ref` then fetch the objects
    that are missing through it, which runs the program. A git new enough to know GIT_NO_LAZY_FETCH honours it and does not
    fetch at all; an older git ignores a variable it does not know (which version brought it is not relied on here), so the
    block does not rest on it: GIT_ALLOW_PROTOCOL=none switches every transport off whatever the repository's own configuration says
    (it is a list of the protocols that may be used, and `none` is not one, and it also reaches the `git fetch` that a lazy fetch
    starts), and `-c protocol.*.allow=never` (see _gcmd) says the same through git's configuration. With `repo`,
    git does not climb above the folder that holds it when it looks for a repository (see _git)."""
    env = _git_env()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = "none"
    if repo is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(Path(os.path.abspath(repo)).parent)
    return env


def _run_rc(cmd: list[str], timeout: int = 20, env: dict | None = None) -> tuple[int | None, str]:
    import subprocess

    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env or _ro_env(),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return r.returncode, r.stdout.decode("utf-8", "replace").strip()


def _run_ro(cmd: list[str], timeout: int = 20) -> str | None:
    """Output of a read-only command, or None when it failed or timed out (the caller must not read None as 'clean')."""
    rc, out = _run_rc(cmd, timeout)
    return out if rc == 0 else None


_RO_CONFIG = (
    "core.fsmonitor=false",
    f"core.hooksPath={os.devnull}",
    "core.pager=cat",
    "log.showSignature=false",
    # `git stash list` runs `git log -g`, which reads a mailmap (and the file `mailmap.file` names: a path on a network share
    # would be opened on Windows); the report never needs author names
    "log.mailmap=false",
    # no transport, whatever the repository's own configuration says (a `-c` beats the local file of the same key): see _ro_env
    "protocol.allow=never",
    "protocol.ext.allow=never",
    "protocol.file.allow=never",
    "protocol.ssh.allow=never",
    "protocol.git.allow=never",
    "protocol.http.allow=never",
    "protocol.https.allow=never",
    "fetch.recurseSubmodules=false",
    "remote.origin.promisor=false",
)


def _gcmd(repo: Path, *args: str) -> list[str]:
    cmd = [_exe("git"), "--no-optional-locks"]
    for kv in _RO_CONFIG:
        cmd += ["-c", kv]
    return [*cmd, "-C", str(repo), *args]


def _g_rc(repo: Path, *args: str, timeout: int = 30) -> tuple[int | None, str]:
    """(exit code, output) of a read-only git command in `repo`; the code is None when git could not be run or timed out."""
    return _run_rc(_gcmd(repo, *args), timeout, _ro_env(repo))


def _g_ro(repo: Path, *args: str, timeout: int = 30) -> str | None:
    """git in a repository we do NOT own (a client clone): no optional locks (never contends with their git), no fsmonitor,
    no hooks, no pager, no signature check (it would run gpg.program), no transport and no lazy fetch (see _ro_env), so a hostile
    .git/config cannot run anything through these commands and a busy repository is never blocked by us. `status` goes through
    _git_status(): it needs one more guard. Not run at all where the clone's own files name a network path (see
    _git_would_open_network, which the caller asks first)."""
    rc, out = _g_rc(repo, *args, timeout=timeout)
    return out if rc == 0 else None


def _git_status(repo: Path, timeout: int) -> str | None:
    """`git status --porcelain`, or None (read as UNKNOWN, never as clean). status refreshes the index, and a file whose
    timestamp changed is re-hashed through the repository's clean filter: a `filter.X.clean/process` command in a hostile
    .git/config would run. So it is only asked in a repository (and worktree) that defines no filter driver at all."""
    rc, _ = _g_rc(
        repo, "config", "--get-regexp", r"^filter\..*\.(clean|process|smudge)$", timeout=20
    )
    if rc != 1:  # 1 = no such key. 0 = a driver exists; anything else = could not tell
        return None
    return _g_ro(repo, "status", "--porcelain", "--ignore-submodules=all", timeout=timeout)


_CRON_WRAPPERS = {
    "nice", "ionice", "env", "flock", "timeout", "sudo", "setsid", "nohup", "python", "python3", "bash", "sh", "uv", "run",
}  # fmt: skip


_CRON_NAME = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|sun|mon|tue|wed|thu|fri|sat)"
_CRON_ITEM = (
    rf"(?:\*|[0-9]{{1,2}}|{_CRON_NAME})(?:-(?:[0-9]{{1,2}}|{_CRON_NAME}))?(?:/[0-9]{{1,2}})?"
)
_CRON_FIELD = re.compile(
    rf"{_CRON_ITEM}(?:,{_CRON_ITEM})*", re.I
)  # `*/5`, `1-5`, `mon-fri`, `0,30`: nothing that can be a token
_CRON_SPECIAL = {
    "@reboot", "@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly",
}  # fmt: skip
_CRON_ENV = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*\s*="
)  # `NAME=value`, and `NAME = value`, which cron accepts as well
CRON_UNPARSED = "<unparsed line>"


def _cron_summary(line: str) -> str:
    """A crontab line as schedule + program only: arguments may carry a password (curl -u user:pass, mysql -pSECRET). The
    schedule is written out only when it IS a schedule (five fields of numbers, `*`, ranges, steps, lists, month and day names,
    or one of the `@word`s): anything else is not shown at all. The program is a plain program name: a word with `=`
    (`B2_KEY=abc /usr/bin/backup`) or `://` (`HC_URL=https://ping.example/<id>`) is never taken for it."""
    words = line.split()
    if not words or _CRON_ENV.match(line.strip()):
        return CRON_UNPARSED
    if words[0].startswith("@"):
        if words[0].lower() not in _CRON_SPECIAL:
            return CRON_UNPARSED
        sched, cmd = words[0].lower(), words[1:]
    else:
        if len(words) < 6 or not all(_CRON_FIELD.fullmatch(w) for w in words[:5]):
            return CRON_UNPARSED
        sched, cmd = " ".join(words[:5]), words[5:]
    prog = "?"
    for w in cmd:
        if "=" in w or "://" in w or w.startswith("-") or w.isdigit():
            continue
        base = os.path.basename(w.replace("\\", "/"))
        if base in _CRON_WRAPPERS:
            continue
        prog = base if re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", base) else "?"
        break
    return f"{sched}  {prog}  [arguments not recorded]"


def cron_lines(crontab: str) -> list[str]:
    """What the inventory says of the output of `crontab -l`: one summary per job. Comments and environment lines (they carry
    passwords and ping URLs) are not recorded at all."""
    out: list[str] = []
    for raw in crontab.splitlines():
        s = raw.strip()
        if s and not s.startswith("#") and not _CRON_ENV.match(s):
            out.append(_cron_summary(s))
    return out


_VERSION_LINES: dict[tuple[str, ...], str] = {}


def _first_line(name: str, *args: str) -> str:
    """First line of `name args` (a version), looked up once per process."""
    key = (name, *args)
    if key not in _VERSION_LINES:
        from . import procutil

        exe = procutil.resolve_exe(name)
        out = _run_ro([exe, *args]) if exe else None
        _VERSION_LINES[key] = out.splitlines()[0] if out else "(not available)"
    return _VERSION_LINES[key]


def inventory_text() -> str:
    """What the source machine looked like (no secrets and no timestamp on purpose: an unchanged machine gives an unchanged
    file, so a repeated export commits nothing)."""
    import platform

    user = (
        os.environ.get("USER")
        or os.environ.get("USERNAME")
        or os.environ.get("LOGNAME")
        or paths.home().name
    )
    cron_jobs: list[str] = []
    if not paths.IS_WINDOWS:
        from . import procutil

        if procutil.resolve_exe("crontab"):
            cron_found = _run_ro([procutil.resolve_exe("crontab") or "crontab", "-l"]) or ""
            cron_jobs = cron_lines(cron_found)
    lines = [
        "# Inventory of the source machine (generated; no secrets, no timestamp on purpose: an unchanged machine gives an unchanged file)",
        "",
        f"- os: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- python: {sys.version.split()[0]}   git: {_first_line('git', '--version')}   gh: {_first_line('gh', '--version')}",
        f"- claude: {_first_line('claude', '--version')}   claude-hr: {__version__}",
        f"- user: {user}   home: {paths.home()}   claude folder: {paths.claude_home()}",
        "",
        "## crontab of this user (schedule and program only; arguments and environment lines are never recorded)",
        "",
    ]
    lines += [f"    {ln}" for ln in cron_jobs] or ["    (none)"]
    lines += [
        "",
        "Credentials are NOT in this export: after the import, log in to claude and gh again.",
        "",
    ]
    return "\n".join(lines)


def _tilde(path: Path) -> str:
    home = paths.home()
    try:
        return "~/" + path.relative_to(home).as_posix() if path != home else "~"
    except ValueError:
        return str(path)


def repos_text(scan: _Scan, budget: float = REPORT_SECONDS) -> str:
    """A REPORT of the git clones found and of the work that exists only on this machine (not a copy of that work)."""
    deadline = time.monotonic() + budget
    only_here: list[str] = []
    dirty_total = unknown_total = truncated = 0
    cut = not_run = 0
    body: list[str] = []
    for repo in scan.clones:
        if time.monotonic() > deadline:
            cut += 1
            continue
        rel = _tilde(repo)
        remotes = sorted({_mask_remote(u) for w, u in scan.remotes if w == repo})
        if _git_would_open_network(repo):
            # the clone's own files name a path on a network share (or cannot be read safely): git would open it. Not run here; the
            # remote URLs above were read from the files directly, so the check against the target repository is not affected.
            unknown_total += 1
            not_run += 1
            body += [
                f"### {rel}",
                f"- remote: {', '.join(remotes) or '(none)'}   HEAD: ?",
                "- git was NOT run here: this clone's own configuration (or its git directory) names a path on a network share, "
                "or a file that git reads there cannot be read safely. Its state is UNKNOWN",
                "",
            ]
            continue
        head = _g_ro(repo, "rev-parse", "--abbrev-ref", "HEAD") or "?"
        sha = _g_ro(repo, "rev-parse", "--short", "HEAD") or "?"
        detached = head == "HEAD"
        st = _git_status(repo, 60)
        dirty = None if st is None else len([ln for ln in st.splitlines() if ln.strip()])
        stash = _g_ro(repo, "stash", "list")
        no_up, ahead, gone = [], [], []
        refs = _g_ro(
            repo,
            "for-each-ref",
            "--format=%(refname:short)\t%(upstream:short)\t%(upstream:track)",
            "refs/heads",
        )
        for ln in (refs or "").splitlines():
            parts = ln.split("\t")
            if len(parts) < 3:
                continue
            name, up, track = parts[0], parts[1], parts[2]
            if not up:
                no_up.append(name)
            elif "gone" in track:
                gone.append(name)
            elif "ahead" in track:
                ahead.append(f"{name} {track}")
        wts = [
            ln[9:]
            for ln in (_g_ro(repo, "worktree", "list", "--porcelain") or "").splitlines()
            if ln.startswith("worktree ")
        ]
        wt_dirty = wt_unknown = 0
        listed_wts = wts[1:300]
        for n_done, w in enumerate(listed_wts):
            left = deadline - time.monotonic()
            if (
                left <= 0
            ):  # a clone with very many worktrees must not outlast the budget of the whole report
                wt_unknown += len(listed_wts) - n_done
                break
            if _network_path(
                w
            ):  # a path on a network share is not opened (Windows would offer the user's credentials)
                wt_unknown += 1
                continue
            if not Path(w).is_dir():
                continue
            if _git_would_open_network(
                Path(w)
            ):  # the worktree's own `.git` leads to a network path: git is not run in it
                wt_unknown += 1
                continue
            r = _git_status(Path(w), max(1, min(30, int(left))))
            if r is None:
                wt_unknown += 1
            elif r.strip():
                wt_dirty += 1
        if len(wts) > 300:
            truncated += len(wts) - 300
        dirty_total += (dirty or 0) + wt_dirty
        unknown_total += (1 if dirty is None else 0) + wt_unknown
        only_here += [f"{rel}: {b}" for b in no_up + gone] + [f"{rel}: {b}" for b in ahead]
        if detached:
            only_here.append(f"{rel}: detached HEAD at {sha}")
        body += [
            f"### {rel}",
            f"- remote: {', '.join(remotes) or '(none)'}   HEAD: {'DETACHED at ' + sha if detached else head + ' ' + sha}",
            f"- uncommitted or untracked entries: "
            f"{'UNKNOWN (not asked: a git filter driver is configured, or git did not answer)' if dirty is None else dirty}   "
            f"stashes: {len((stash or '').splitlines())}   worktrees: {len(wts)} (with changes: {wt_dirty}, unknown: {wt_unknown})",
            f"- local branches with no upstream (exist only on this machine): {', '.join(no_up) if no_up else 'none'}",
            f"- branches whose upstream is gone: {', '.join(gone) if gone else 'none'}",
            f"- branches ahead of their upstream (unpushed commits): {', '.join(ahead) if ahead else 'none'}",
            "",
        ]
    head_lines = [
        "# Git repositories on the source machine (generated)",
        "",
        "This is a REPORT of work that exists only on that machine. It is NOT a copy of that work: if the machine is deleted,",
        "those commits and changes are gone. Push the branches you care about, then clone the repositories again on the new machine.",
        "",
        f"- full clones found: {len(scan.clones)} (searched {', '.join(scan.roots) or '(nothing)'}, depth {scan.depth}; "
        "not searched: ~/.claude, ~/.cache, ~/.local, node_modules)",
        f"- the search {'finished' if scan.complete else 'was CUT SHORT (time limit): clones may be missing from this report'}",
        f"- branches that exist only here, are ahead of their remote, lost their upstream, or a detached HEAD: {len(only_here)}",
        f"- clones/worktrees with uncommitted or untracked changes: {dirty_total}",
        f"- clones/worktrees git did not answer for (read as NOT clean): {unknown_total}",
        f"- clones where git was not run because their own files name a network path: {not_run}",
        f"- worktrees beyond the first 300 per clone, not checked: {truncated}",
        f"- clones left out of this report because it ran out of time: {cut}",
        "",
    ]
    if only_here:
        head_lines += (
            ["## Work that exists only on the source machine", ""]
            + [f"- {x}" for x in only_here]
            + [""]
        )
    return "\n".join(head_lines + body)


def _mask_remote(url: str) -> str:
    s = _USERINFO.sub("", url)
    return "<masked>" if scan_secrets(s.encode("utf-8", "replace")) else s


# ------------------------------------------------------------------------------------------------- generated documents
README = """# Claude Code text state (generated by claude-migrate)

PRIVATE and TEMPORARY. This repository was written by `claude-hr-ctl migrate export` to move the Claude Code text state of one
machine to another. Do not edit `state/`, README.md, RESTORE.md or claude-migrate.json by hand: `import` checks every file
against the hashes in claude-migrate.json and refuses a repository that was changed. Delete the repository when the move is done.

- `state/claude/**`  the text files of ~/.claude: CLAUDE.md, settings, agents, skills, commands, rules, hooks, plans, plugin lists,
  and the auto-memory of every project
- `state/home/**`  claude-hr's own configuration and install record, and the extra files you asked for
- `state/engineering/**`  the private plans, decisions, handoff and lessons (`.claude/hr/`, `.claude/hr-eng.toml`) of the work
  trees that claude-hr enrolled privately; `state/engineering/index.json` names each one
- `state/home/.claude.json.sanitized`  MCP server definitions and per-project trust; env, headers and URL queries are masked
- `state/INVENTORY.md`  versions and the schedule of the source machine; `state/REPOS.md`  every git clone and the work that is not on a remote
- `state/MANIFEST.txt`  every file with size and sha256, plus what was skipped or WITHHELD (looked like a secret) and why

NOT in this repository, by design: session transcripts, login credentials, SSH keys, ~/.claude/jobs, caches, logs. See RESTORE.md.
"""

RESTORE = """# Restore on a new machine

This repository holds the TEXT state of another machine. It does not hold session transcripts, logins (claude, gh), SSH keys,
`~/.claude/jobs` or anything listed as WITHHELD in `state/MANIFEST.txt`.

1. Install Claude Code and claude-hr (version 0.7.1 or newer: an older importer silently skips `state/engineering/`), run `claude-hr-ctl setup`, then log in: `claude` and `gh auth login`.
2. See what would happen (changes nothing): `claude-hr-ctl migrate import @REPO@`
   Project folders are renamed when the home path of the new machine differs from the old one (`--map OLD=NEW` adds a rule).
3. Restore: `claude-hr-ctl migrate import @REPO@ --apply`
   Restored: agents, commands, skills, rules, output styles, hooks, plans, agent-memory and the auto-memory of every project.
   A file you already have that differs is NOT overwritten (the incoming copy is kept for you to compare; `--overwrite` replaces it
   and keeps the old copy). settings.json, keybindings.json, CLAUDE.md, the plugin lists, the sanitized ~/.claude.json and
   everything under `state/home` are copied to a review folder and never applied (`claude-hr-ctl setup` manages settings).
   The private plans of a work tree (`state/engineering/`) go back into a local clone of the same repository (found by its origin
   URL; `--engineering-map SLUG=PATH` names one). A file you already have is kept and the incoming copy is put in the review
   folder, except an unedited stub that enrollment wrote itself (CURRENT.md, the README templates): the incoming file replaces
   that. `.claude/hr-eng.toml` (the project's boundary: allowed providers, denied tools, GitHub repository, budgets) is never
   written or replaced, not even an unedited stub or when none exists: the incoming copy waits in the review folder. The import
   prints the command that copies it only when your file is the unedited enrollment stub (or missing); a file you edited is
   compared and merged by hand.
   A repository that has no clone here yet: clone it, run claude-hr once in it (with auto-enrollment
   off: `claude-hr-ctl eng enroll --private --apply` in it), then import again. Afterwards run `claude-hr-ctl eng recover`
   in the clone (a new session rebuilds the ledger from the restored state.json by itself only while the ledger has no work
   items yet).
4. Add the MCP servers again with `claude mcp add ...` (secrets were masked: supply them again), reinstall plugins with
   `claude plugin ...`, and clone the repositories listed in `state/REPOS.md` (branches that existed ONLY on the old machine are lost
   unless they were pushed).
5. Delete this temporary repository when you are finished: `gh repo delete @REPO@` (claude-migrate never deletes it).

Without claude-hr: copy `state/claude/<folder>` to `~/.claude/<folder>` yourself. A file ending in `.hr-renamed` is a
`.gitattributes` stored under another name (so that git does not rewrite its line endings): drop the suffix.
"""


HIDDEN_NAME = "(a name that looks like a secret)"


def _listable(name: str) -> str:
    """A name to list in the manifest or on the screen. Names of files that were collected are scanned as they are collected; the
    names of what was SKIPPED (a folder, a link, a file that was named with --include-file and is not there) are not, and a
    mistyped path or a folder that happens to be called like a token would be pushed in clear."""
    return HIDDEN_NAME if scan_secrets(str(name).encode("utf-8", "replace")) else str(name)


def build_manifest(
    files: dict[str, bytes], skipped: list[tuple[str, str]], withheld: list[tuple[str, list[str]]]
) -> str:
    listed = sorted(rel for rel in files if rel != "state/MANIFEST.txt")
    lines = [
        "# MANIFEST (generated): bytes, sha256, path",
        "",
        f"# counts: {len(listed)} files, {sum(len(files[r]) for r in listed)} bytes (this file and claude-migrate.json not counted); "
        f"withheld: {len(withheld)}; skipped: {len(skipped)}",
        "",
    ]
    for rel in listed:
        lines.append(
            f"{len(files[rel]):>9}  {hashlib.sha256(files[rel]).hexdigest()}  {_listable(rel)}"
        )
    lines += [
        "",
        "# WITHHELD: not exported, they look like they hold a secret (pattern names, never values)",
        "",
    ]
    lines += [f"{_listable(d)}  [{', '.join(p)}]" for d, p in sorted(withheld)] or ["(none)"]
    lines += ["", "# skipped", ""]
    lines += [f"{_listable(d)}  ({r})" for d, r in sorted(skipped)] or ["(none)"]
    return "\n".join(lines) + "\n"


def _generated(fn: Callable[[], str], what: str) -> bytes:
    try:
        return fn().encode("utf-8")
    except Exception as exc:  # noqa: BLE001  one failing report must not stop the files from being exported
        return f"# {what} could not be generated this time: {type(exc).__name__}\n".encode()


@dataclass
class _Built:
    files: dict[str, bytes]
    modes: dict[str, str]
    clean: list[TextFile]
    withheld: list[tuple[str, list[str]]]
    skipped: list[tuple[str, str]]

    @property
    def total_bytes(self) -> int:
        return sum(len(v) for v in self.files.values())


def build_files(
    mc: _Cfg,
    repo: str,
    include_files: tuple[str, ...],
    scan: _Scan,
    engineering: bool = True,
) -> _Built:
    """Collect, scan and generate everything that would be pushed (the marker is added at the last step)."""
    c = paths.claude_home()
    if not c.is_dir():
        raise MigrateError(
            f"{c} is not a folder: refusing to export an empty state (wrong user or configuration?)"
        )
    col = collect_text(mc, include_files)
    projects = collect_engineering(col, mc) if engineering else []
    if not any(f.dest.startswith("state/claude/") for f in col.files):
        raise MigrateError(
            "no text file found under the Claude folder: refusing to export an empty state"
        )
    clean = [f for f in col.files if not f.findings]
    withheld = [(f.dest, f.findings) for f in col.files if f.findings]
    files = {f.dest: f.data for f in clean}
    collected = set(files)
    modes = {f.dest: f.mode for f in clean}
    index = engineering_index(projects, collected)
    if index:  # generated, so the last-line scan below holds it to the secret rule too
        files[ENG_INDEX] = index
    files["state/INVENTORY.md"] = _generated(inventory_text, "the inventory")
    files["state/REPOS.md"] = _generated(lambda: repos_text(scan), "the repository report")
    files["README.md"] = README.encode()
    files["RESTORE.md"] = RESTORE.replace("@REPO@", repo).encode()
    # last line of defence: nothing that matches a secret pattern may reach git (collected files were scanned as they were read)
    for rel in [r for r in files if r not in collected]:
        hits = scan_secrets(files[rel])
        if hits:
            withheld.append((rel, hits))
            files[rel] = (
                f"# {rel} withheld: it matched secret pattern(s) {', '.join(hits)}\n".encode()
            )
    total = sum(len(v) for v in files.values())
    if total > mc.max_total_bytes:
        raise MigrateError(
            f"the export is {total / 1048576:.1f} MB, over the limit of {mc.max_total_bytes // 1048576} MB "
            f"([migrate] max_total_mb): nothing was pushed"
        )
    manifest = build_manifest(files, col.skipped, withheld).encode()
    hits = scan_secrets(
        manifest
    )  # the manifest is generated after the loop above, and is held to the same rule
    if hits:
        withheld.append(("state/MANIFEST.txt", hits))
        manifest = f"# state/MANIFEST.txt withheld: it matched secret pattern(s) {', '.join(hits)}\n".encode()
    files["state/MANIFEST.txt"] = manifest
    return _Built(files, modes, clean, withheld, col.skipped)


def _source_info() -> dict:
    import platform

    user = (
        os.environ.get("USER")
        or os.environ.get("USERNAME")
        or os.environ.get("LOGNAME")
        or paths.home().name
    )
    return {
        "os": f"{platform.system()} {platform.release()}",
        "home": str(paths.home()),
        "user": user,
        "claude_dir": str(paths.claude_home()),
    }


def build_marker(files: dict[str, bytes], modes: dict[str, str], old: dict | None) -> bytes:
    """claude-migrate.json. `created` keeps its old value while nothing else changed, so that a repeated export commits nothing."""
    core = {
        "tool": TOOL,
        "schema": SCHEMA,
        "claude_hr": __version__,
        "source": _source_info(),
        "files": {
            rel: {"sha256": hashlib.sha256(data).hexdigest(), "mode": modes.get(rel, "644")}
            for rel, data in sorted(files.items())
        },
    }
    created = _utc_iso()
    if isinstance(old, dict) and isinstance(old.get("created"), str):
        if {k: v for k, v in old.items() if k != "created"} == core:
            created = old["created"]
    return (json.dumps({**core, "created": created}, indent=1, sort_keys=True) + "\n").encode()


# --------------------------------------------------------------------------------------------- target repository (export)
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_LS_RE = re.compile(rb"(\d{6}) (\w+) ([0-9a-f]{40}|[0-9a-f]{64})(?: +(\d+|-))?\t(.+)", re.S)


def _valid_branch(b: object) -> bool:
    return (
        isinstance(b, str)
        and bool(_BRANCH_RE.fullmatch(b))
        and ".." not in b
        and "//" not in b
        and not b.endswith(("/", ".", ".lock"))
        and "/." not in b
        and "@{" not in b
    )


def _ls_remote(url: str, backend: Backend, cwd: Path) -> tuple[dict[str, str], str | None]:
    """({ref: sha}, the branch HEAD points at or None) of the remote. An empty repository gives ({}, None). `cwd` is the
    temporary area (see _git)."""
    r = _git(
        ["ls-remote", "--symref", "--", url], backend=backend, cwd=cwd, timeout=GIT_NET_TIMEOUT
    )
    refs: dict[str, str] = {}
    head: str | None = None
    for line in r.text.splitlines():
        if line.startswith("ref: "):
            target, _, what = line[5:].partition("\t")
            if what == "HEAD" and target.startswith("refs/heads/"):
                head = target[len("refs/heads/") :]
        else:
            sha, _, ref = line.partition("\t")
            if re.fullmatch(r"[0-9a-f]{40,64}", sha) and ref:
                refs[ref] = sha
    return refs, head


def _pick_branch(refs: dict[str, str], head: str | None, default: str | None) -> str:
    heads = {r[len("refs/heads/") :] for r in refs if r.startswith("refs/heads/")}
    for cand in (default, head):
        if cand is not None and cand in heads and _valid_branch(cand):
            return cand
    if len(heads) == 1:
        only = next(iter(heads))
        if _valid_branch(only):
            return only
    raise MigrateError("cannot tell which branch of the repository is its default branch")


def _clone_shallow(
    url: str, dest: Path, branch: str, backend: Backend, cwd: Path, *, blobless: bool = False
) -> None:
    args = [
        "clone",
        "--quiet",
        "--no-checkout",
        "--depth",
        "1",
        "--single-branch",
        f"--branch={branch}",
    ]
    if blobless:
        args.append(
            "--filter=blob:none"
        )  # a repository that is not ours is looked at, not downloaded
    _git([*args, "--", url, str(dest)], backend=backend, cwd=cwd, timeout=GIT_NET_TIMEOUT)


def _validate_marker_head(obj: object) -> dict:
    schema = obj.get("schema") if isinstance(obj, dict) else None
    # `true` and `1.0` compare equal to 1 in Python: only the integer 1 is this schema
    if (
        not isinstance(obj, dict)
        or obj.get("tool") != TOOL
        or type(schema) is not int
        or schema != SCHEMA
    ):
        raise MigrateError("claude-migrate.json is not a claude-migrate marker of this schema")
    return obj


def _read_head_marker(repo: Path, backend: Backend, slug: str) -> dict:
    """The marker of the clone's HEAD, or MigrateError: 'not empty and not made by claude-migrate'."""
    refusal = MigrateError(
        f"{slug} is not empty and not made by claude-migrate: refusing to write into it"
    )
    r = _git(["ls-tree", "-z", "HEAD", "--", MARKER], backend=backend, cwd=repo)
    rec = r.out.split(b"\0")[0]
    m = _LS_RE.fullmatch(rec) if rec else None
    if (
        not m
        or m.group(1) != b"100644"
        or m.group(2) != b"blob"
        or m.group(5).decode("utf-8", "replace") != MARKER
    ):
        raise refusal
    sha = m.group(3).decode()
    size = _git(["cat-file", "-s", sha], backend=backend, cwd=repo).text.strip()
    if (
        not size.isdigit() or int(size) > MAX_MARKER_BYTES
    ):  # asked BEFORE the blob is read into memory
        raise refusal
    blob = _git(["cat-file", "blob", sha], backend=backend, cwd=repo).out
    if len(blob) > MAX_MARKER_BYTES:
        raise refusal
    try:
        return _validate_marker_head(json.loads(blob.decode("utf-8")))
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise refusal from None


@dataclass
class _Target:
    url: str
    empty: bool
    branch: str


def _probe_target(area: _TempArea, backend: Backend, owner: str, name: str, info: dict) -> _Target:
    """Step 6: the target is empty, or holds the claude-migrate marker. Nothing is checked out; an unrelated repository is
    only looked at (blob-less shallow clone)."""
    url = backend.remote_url(owner, name)
    slug = f"{owner}/{name}"
    refs, head = _ls_remote(url, backend, area.dir)
    default = info.get("default_branch")
    if not refs:
        branch = default if _valid_branch(default) else "main"
        return _Target(url, True, branch)
    branch = _pick_branch(refs, head, default if isinstance(default, str) else None)
    probe = area.new_dir("p")
    _clone_shallow(url, probe, branch, backend, area.dir, blobless=True)
    _read_head_marker(probe, backend, slug)
    _rmtree(probe)
    return _Target(url, False, branch)


# -------------------------------------------------------------------------------------------------------------- mirror
def _managed(rel: str) -> bool:
    return rel == "state" or rel.startswith("state/") or rel in MANAGED_FILES


def mirror(repo: Path, files: dict[str, bytes], modes: dict[str, str]) -> tuple[int, int, int, int]:
    """Make the MANAGED files of the clone (state/, README.md, RESTORE.md, claude-migrate.json) equal to `files`; touch nothing
    else. Returns (written, removed, unchanged, left alone)."""
    if not (repo / ".git").is_dir():
        raise MigrateError("refusing to mirror into a folder that is not the temporary clone")
    root = repo.resolve()
    for rel in files:
        if not _managed(rel) or hostile_path_reason(rel):
            raise MigrateError(f"internal error: unmanaged or unsafe path {rel}")
    existing: set[str] = set()
    links: list[str] = []
    alone = 0
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        here = Path(dirpath)
        if here == repo and ".git" in dirnames:
            dirnames.remove(".git")
        for d in list(dirnames):
            rel = (here / d).relative_to(repo).as_posix()
            if _is_link_like(
                here / d
            ):  # a symbolic link committed earlier: removed if managed, never followed
                dirnames.remove(d)
                if _managed(rel):
                    links.append(rel)
                else:
                    alone += 1
        for fn in filenames:
            rel = (here / fn).relative_to(repo).as_posix()
            if _managed(rel):
                existing.add(rel)
            else:
                alone += 1
    removed = 0
    for rel in links:
        p = repo / rel
        try:
            p.unlink()
        except OSError:
            try:
                os.rmdir(p)
            except OSError:
                pass
        removed += 1
    for rel in sorted(existing - files.keys()):
        p = repo / rel
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    written = unchanged = 0
    for rel, data in files.items():
        dst = repo / rel
        anc = dst.parent
        while not anc.exists() and anc != repo:
            anc = anc.parent
        if os.path.commonpath(
            [os.path.normcase(str(root)), os.path.normcase(str(anc.resolve()))]
        ) != os.path.normcase(str(root)):
            raise MigrateError(f"path escapes the temporary clone: {rel}")
        try:
            if dst.is_dir() and not _is_link_like(dst):
                _rmtree(dst)
            elif _is_link_like(dst):
                dst.unlink()
            os.makedirs(_fs(dst.parent), exist_ok=True)
            if dst.is_file() and dst.read_bytes() == data:
                unchanged += 1
            else:
                _atomic_write(dst, data, None)
                written += 1
            if not paths.IS_WINDOWS:
                os.chmod(dst, 0o755 if modes.get(rel) == "755" else 0o644)
        except OSError as exc:
            raise MigrateError(
                f"cannot write {rel} into the temporary clone: {exc.strerror or exc}"
            ) from None
    for dirpath, _dirnames, _fns in os.walk(repo, topdown=False):
        pth = Path(dirpath)
        if pth == repo or ".git" in pth.relative_to(repo).parts:
            continue
        try:
            os.rmdir(dirpath)  # only succeeds when empty
        except OSError:
            pass
    return written, removed, unchanged, alone


def _make_private_dirs(folder: Path | str) -> None:
    """Create `folder` and the folders above it that are missing, each one owner-only (0o700) on POSIX whatever the umask: the
    names of restored notes must not be listable by other users of the machine (`os.makedirs(mode=...)` applies its mode to the
    last folder only). A folder that exists is never touched: not its mode, not its owner."""
    s = _fs(folder)
    missing: list[str] = []
    while s and not os.path.isdir(s):
        missing.append(s)
        parent = os.path.dirname(s)
        if parent == s:
            break
        s = parent
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except (
            FileExistsError
        ):  # made meanwhile (or a file is in the way: the write after this says so): left as it is
            continue
        if not paths.IS_WINDOWS:
            os.chmod(
                d, 0o700
            )  # mkdir's mode is cut by the umask (077 or 022 leave 700, 277 would not): exactly 700


def _atomic_write(path: Path, data: bytes, mode: str | None, before_replace=None) -> None:
    """Write `data` to `path` through a temporary file in the same folder and os.replace (a link at `path` is replaced, never
    followed). `mode`: an octal string on POSIX (restored files are '600', or '700' for a script: owner-only whatever the umask),
    None = leave the temporary file's own (owner-only) mode. Folders that are made on the way are owner-only (0o700) too.
    `before_replace()` runs right before the replace; what it raises leaves `path` as it was."""
    import tempfile

    parent = path.parent
    _make_private_dirs(parent)
    fd, tmp = tempfile.mkstemp(dir=_fs(parent), prefix=".cm-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None and not paths.IS_WINDOWS:
            os.chmod(tmp, int(mode, 8))
        if before_replace is not None:
            before_replace()
        os.replace(tmp, _fs(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _create_new(path: Path, data: bytes, mode: str | None) -> None:
    """Create `path` with `data` only if nothing is there (O_EXCL: the check and the creation are one step, a link or a file
    that appeared since the plan is never replaced). FileExistsError says it was taken; a failed write removes the half file."""
    _make_private_dirs(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(_fs(path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None and not paths.IS_WINDOWS:
            os.chmod(_fs(path), int(mode, 8))
    except BaseException:
        try:
            os.unlink(_fs(path))
        except OSError:
            pass
        raise


# ----------------------------------------------------------------------------------------------------------- reports
@dataclass
class ExportOptions:
    repo: str
    dry_run: bool = False
    yes: bool = False
    allow_owners: tuple = ()
    include_files: tuple = ()
    no_engineering: bool = (
        False  # leave out the private plans of the work trees claude-hr enrolled privately
    )


@dataclass
class ImportOptions:
    repo: str
    apply: bool = False
    overwrite: bool = False
    maps: tuple = ()
    allow_owners: tuple = ()
    expect_commit: str = ""  # the FULL commit id (never a prefix) that the plan the user saw named
    engineering_maps: tuple = ()  # SLUG=PATH: the local work tree that receives the private plans of that exported one


@dataclass
class Report:
    lines: list[str]
    ok: bool
    counts: dict
    review_dir: str = ""  # import --apply: the folder with the review-only files and the incoming/replaced copies ("" = none)
    commit: str = ""  # import: the commit of the repository that was read (the plan and the apply are of this commit)


# ------------------------------------------------------------------------------------------- shared safety checks 1 - 4
def _as_tuple(value) -> tuple:
    """A tuple from None, one string, or any iterable (a lone string must not be read letter by letter)."""
    if value is None:
        return ()
    return (value,) if isinstance(value, (str, bytes)) else tuple(value)


def _allowed_owners(mc: _Cfg, extra) -> set[str]:
    allowed = set(mc.allowed_owners)
    for o in _as_tuple(extra):
        o = str(o).strip().lower()
        if not _OWNER_RE.fullmatch(o):
            raise MigrateError(f"--allow-owner: not a GitHub account name: {_printable(o, 60)!r}")
        allowed.add(o)
    return allowed


def _check_login(backend: Backend) -> str:
    login = backend.login()
    if not isinstance(login, str) or not login.strip() or re.search(r"\s", login):
        raise MigrateError("not logged in to GitHub: run `gh auth login`")
    return login.strip()


def _check_owner(owner: str, name: str, login: str, allowed: set[str], mc: _Cfg) -> None:
    slug = f"{owner}/{name}".lower()
    if slug in mc.deny_repos:
        raise MigrateError(f"{owner}/{name} is in [migrate] deny_repos: refused in every case")
    if owner.lower() != login.lower() and owner.lower() not in allowed:
        raise MigrateError(
            f"{owner}/{name} is not owned by the logged-in GitHub account ({login}): "
            f"pass --allow-owner {owner} if that account is really yours to use"
        )


def _check_info(info: object, slug: str, *, exporting: bool) -> None:
    """Fail closed: a missing or odd field refuses."""
    if not isinstance(info, dict):
        raise MigrateError(f"GitHub gave no usable information about {slug}")
    if info.get("private") is not True:
        raise MigrateError(
            f"{slug} is not a private repository: refusing (Claude state in a public or internal repository is a leak)"
        )
    if info.get("archived") is not False:
        raise MigrateError(f"{slug} is archived (or its state is unknown): refusing")
    if exporting:
        if info.get("fork") is not False:
            raise MigrateError(
                f"{slug} is a fork (or its state is unknown): a fork carries somebody else's project; refusing"
            )
        if info.get("can_push") is False:
            raise MigrateError(f"you cannot push to {slug}: refusing")


# --------------------------------------------------------------------------------------------------------------- export
def _fmt_bytes(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.1f} KB"


def _summary(say: _Reporter, slug: str, login: str, built: _Built, scan: _Scan, total: int) -> None:
    n_claude = sum(1 for r in built.files if r.startswith("state/claude/"))
    n_home = sum(1 for r in built.files if r.startswith("state/home/"))
    n_eng = sum(1 for r in built.files if r.startswith(ENG_DIR + "/") and r != ENG_INDEX)
    eng = f"{n_eng} private engineering files (--no-engineering leaves them out), " if n_eng else ""
    say(f"migrate export: {slug} (private; logged in to GitHub as {login})")
    say(
        f"  {total} files to push ({_fmt_bytes(built.total_bytes)}): {n_claude} under ~/.claude, {n_home} from the home folder, "
        f"{eng}the rest generated (inventory, repository report, manifest, README, RESTORE, marker)"
    )
    try:  # which work trees' private plans leave the machine: name, cleaned origin, file count
        listed = json.loads(built.files.get(ENG_INDEX, b"{}").decode("utf-8")).get("projects", [])
    except (ValueError, RecursionError, UnicodeDecodeError, AttributeError):
        listed = []
    for item in listed[:30]:
        if isinstance(item, dict):
            say(
                f"    private plans of {_printable(item.get('name'), 60)} "
                f"(origin {_printable(item.get('origin') or 'none', 120)}): {len(item.get('files') or [])} files"
            )
    if len(listed) > 30:
        say(f"    ... and {len(listed) - 30} more work trees (all listed in {ENG_INDEX})")
    say(f"  withheld (looked like a secret, NOT exported): {len(built.withheld)}")
    for dest, pats in sorted(built.withheld)[:30]:
        say(f"    {_printable(_listable(dest))}  [{', '.join(pats)}]")
    if len(built.withheld) > 30:
        say(f"    ... and {len(built.withheld) - 30} more (all listed in state/MANIFEST.txt)")
    say(
        f"  skipped (credential-like names, links, binaries, oversize, outside the home folder): {len(built.skipped)}"
    )
    for dest, why in sorted(built.skipped)[:15]:
        say(f"    {_printable(_listable(dest))}  ({why})")
    if len(built.skipped) > 15:
        say(f"    ... and {len(built.skipped) - 15} more (all listed in state/MANIFEST.txt)")
    if scan.complete:
        say(
            f"  git clones searched on this machine: finished ({len(scan.clones)} full clones; none has {slug} as a remote)"
        )
    else:
        say(
            f"  git clones searched on this machine: NOT finished (stopped after {SCAN_SECONDS:g} s; "
            f"the {len(scan.clones)} found so far do not have {slug} as a remote)"
        )
    if scan.unreadable:
        say(
            f"  folders or git configs that could not be read during that search: {scan.unreadable}"
        )
    if scan.unparsed:
        say(
            f"  remote URL(s) of those clones that could not be read as owner/name (a shortcut, or an unusual form): "
            f"{scan.unparsed}; the check that {slug} is not one of them was partial"
        )


def _confirm(say: _Reporter, opts: ExportOptions, slug: str, n: int, ask, is_tty) -> None:
    if opts.yes:
        return
    tty = is_tty
    if tty is None:
        try:
            tty = bool(sys.stdin) and sys.stdin.isatty()
        except (OSError, ValueError):
            tty = False
    if not tty:
        raise MigrateError(
            "not a terminal and nothing was confirmed: pass --yes to push without asking"
        )
    try:
        answer = ask(f"Push {n} files to {slug} (private)? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if str(answer).strip().lower() not in ("y", "yes"):
        raise MigrateError("not confirmed: nothing was pushed")


def _setup_clone_files(work: Path) -> None:
    info = work / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    # nothing in the mirrored tree (a .gitattributes of a skill, say) may change the bytes that are committed
    (info / "attributes").write_text(
        "* -text -filter -diff -ident -working-tree-encoding\n", encoding="utf-8"
    )
    (info / "exclude").write_text("", encoding="utf-8")


def _commit_and_push(
    area: _TempArea, backend: Backend, target: _Target, slug: str, built: _Built, say: _Reporter
) -> dict:
    work = area.new_dir("w")
    old_marker: dict | None = None
    if target.empty:
        work.mkdir()
        _git(["init", "--quiet", "--template=", str(work)], backend=backend, cwd=area.dir)
        _git(["remote", "add", "origin", target.url], backend=backend, cwd=work)
    else:
        _clone_shallow(target.url, work, target.branch, backend, area.dir)
        old_marker = _read_head_marker(
            work, backend, slug
        )  # checked again: the repository may have changed since step 6
    _setup_clone_files(work)
    if not target.empty:
        _git(["reset", "--quiet", "--hard", "HEAD"], backend=backend, cwd=work)
    files = dict(built.files)
    files[MARKER] = build_marker(built.files, built.modes, old_marker)
    written, removed, unchanged, alone = mirror(work, files, built.modes)
    if alone:
        say(
            f"  note: {alone} other file(s) in the repository were left alone; "
            "`migrate import` refuses a repository with files that claude-migrate.json does not list"
        )
    _git(["add", "-A", "-f", "--", "."], backend=backend, cwd=work)
    staged = _git(["diff", "--cached", "--name-only", "-z"], backend=backend, cwd=work).out.split(
        b"\0"
    )
    for raw in staged:
        rel = raw.decode("utf-8", "replace")
        if rel and not _managed(rel):
            raise MigrateError(
                f"internal error: an unmanaged path is staged ({_printable(rel, 80)}): nothing was pushed"
            )
    info = {"written": written, "removed": removed, "unchanged": unchanged, "pushed": 0}
    if _git(["diff", "--cached", "--quiet"], backend=backend, cwd=work, check=False).rc == 0:
        say("  nothing changed since the last export: nothing was pushed")
        return info
    n = len(files)
    _git(
        [
            "commit",
            "--quiet",
            "-m",
            f"claude-migrate: {n} files ({written} written, {removed} removed)",
        ],
        backend=backend,
        cwd=work,
    )
    _git(
        ["push", "--quiet", "origin", f"HEAD:refs/heads/{target.branch}"],
        backend=backend,
        cwd=work,
        timeout=GIT_NET_TIMEOUT,
    )
    info["pushed"] = 1
    return info


def export_state(
    opts: ExportOptions, cfg, backend: Backend | None = None, *, out=print, ask=input, is_tty=None
) -> Report:
    """Write the Claude text state of this machine into the private repository `opts.repo` (see the module docstring)."""
    say = _Reporter(out)
    mc = _load_cfg(cfg)
    owner, name = _split_slug(parse_repo(opts.repo))  # 1
    slug = f"{owner}/{name}"
    allowed = _allowed_owners(mc, opts.allow_owners)
    backend = backend if backend is not None else GhBackend()
    include = tuple(str(x) for x in _as_tuple(opts.include_files))
    with _migrate_lock():
        login = _check_login(backend)  # 2
        _check_owner(owner, name, login, allowed, mc)  # 3
        info = backend.repo_info(owner, name)  # 4
        _check_info(info, slug, exporting=True)
        scan = scan_clones(mc.scan_roots, mc.scan_depth, SCAN_SECONDS)  # 5
        add_cwd_clone(scan)
        _refuse_if_local_clone(scan, slug)
        with _TempArea() as area:
            target = _probe_target(area, backend, owner, name, info)  # 6
            built = build_files(mc, slug, include, scan, not opts.no_engineering)  # 7
            total = len(built.files) + 1  # + the marker
            _summary(say, slug, login, built, scan, total)
            counts = {
                "files": total,
                "bytes": built.total_bytes,
                "withheld": len(built.withheld),
                "skipped": len(built.skipped),
                "pushed": 0,
                "written": 0,
                "removed": 0,
                "unchanged": 0,
            }
            if opts.dry_run:
                say("  dry run: nothing was cloned into a working folder and nothing was pushed")
                return Report(say.lines, True, counts)
            _confirm(say, opts, slug, total, ask, is_tty)  # 8
            result = _commit_and_push(area, backend, target, slug, built, say)  # 9
            counts.update(result)
    if counts["pushed"]:
        say(
            f"  pushed to {slug} ({target.branch}): {counts['written']} written, {counts['removed']} removed, {counts['unchanged']} unchanged"
        )
    say("Next: on the new machine install claude-hr (0.7.1 or newer), run `gh auth login`, then")
    say(f"  claude-hr-ctl migrate import {slug}          (a plan: changes nothing)")
    say(f"  claude-hr-ctl migrate import {slug} --apply")
    say(
        f"When you are finished, delete the temporary repository yourself: gh repo delete {slug}   (claude-migrate never deletes it)"
    )
    return Report(say.lines, True, counts)


# --------------------------------------------------------------------------------------------------------------- import
@dataclass
class _Entry:
    mode: str
    kind: str
    sha: str
    size: int | None
    path: str


def _ls_tree(repo: Path, backend: Backend) -> list[_Entry]:
    r = _git(["ls-tree", "-r", "-z", "-l", "--full-tree", "HEAD"], backend=backend, cwd=repo)
    entries: list[_Entry] = []
    for rec in r.out.split(b"\0"):
        if not rec:
            continue
        m = _LS_RE.fullmatch(rec)
        if not m:
            raise MigrateError("the repository has a tree entry that cannot be read: refusing")
        try:
            path = m.group(5).decode("utf-8")
        except UnicodeDecodeError:
            raise MigrateError(
                "the repository has a path that is not valid UTF-8: refusing"
            ) from None
        size = None if m.group(4) in (None, b"-") else int(m.group(4))
        entries.append(
            _Entry(m.group(1).decode(), m.group(2).decode(), m.group(3).decode(), size, path)
        )
        if len(entries) > MAX_ENTRIES:
            raise MigrateError(f"the repository holds more than {MAX_ENTRIES} files: refusing")
    return entries


def _read_blobs(repo: Path, backend: Backend, shas: set[str] | list[str]) -> dict[str, bytes]:
    """The bytes of the wanted blobs of the (shallow) clone, and of those only: their names go to `git cat-file --batch` on its
    standard input, so that a repository that holds more (a hostile one holds many large files) costs nothing more. The caller
    has already held the sizes (from `git ls-tree -l`) to the limits."""
    wanted = sorted(set(shas))
    if not wanted:
        return {}
    r = _git(
        ["cat-file", "--batch"],
        backend=backend,
        cwd=repo,
        input="".join(f"{sha}\n" for sha in wanted).encode("ascii"),
    )
    data = r.out
    pos = 0
    blobs: dict[str, bytes] = {}
    for sha in wanted:
        nl = data.find(b"\n", pos)
        header = data[pos:nl].split() if nl >= 0 else []
        if len(header) == 2 and header[1] == b"missing":
            raise MigrateError("the repository is missing a file that its tree lists: refusing")
        if (
            len(header) != 3
            or header[0].decode("ascii", "replace") != sha
            or header[1] != b"blob"
            or not header[2].isdigit()
        ):
            raise MigrateError("the repository's objects cannot be read: refusing")
        size = int(header[2])
        start = nl + 1
        if start + size > len(data):
            raise MigrateError("a file of the repository was cut short: refusing")
        blobs[sha] = data[start : start + size]
        pos = start + size + 1
    return blobs


_HEX64 = re.compile(r"[0-9a-f]{64}")


def _validate_marker(obj: object) -> dict:
    """The marker of an imported repository, strictly: a missing or odd field refuses."""
    bad = MigrateError("claude-migrate.json is malformed: refusing")
    obj = _validate_marker_head(obj)
    files = obj.get("files")
    source = obj.get("source")
    if not isinstance(files, dict) or not isinstance(source, dict):
        raise bad
    home = source.get("home")
    if (
        not isinstance(home, str)
        or not _is_abs_any(home)
        or len(home) > 1024
        or any(ord(c) < 32 for c in home)
    ):
        raise bad
    for k in ("os", "user", "claude_dir"):
        if not isinstance(source.get(k), str):
            raise bad
    for k in ("claude_hr", "created"):
        if not isinstance(obj.get(k), str):
            raise bad
    for rel, meta in files.items():
        if (
            hostile_path_reason(rel)
            or not isinstance(meta, dict)
            or not isinstance(meta.get("sha256"), str)
            or not _HEX64.fullmatch(meta["sha256"])
            or meta.get("mode") not in ("644", "755")
        ):
            raise bad
        if not (rel.startswith("state/") or rel in ("README.md", "RESTORE.md")):
            raise MigrateError(
                f"claude-migrate.json lists a file outside state/: {_printable(rel, 80)!r}: refusing"
            )
    return obj


def _is_abs_any(p: str) -> bool:
    """An absolute path in POSIX, drive-letter or UNC form, whatever system we run on."""
    return p.startswith("/") or bool(re.match(r"[A-Za-z]:[\\/]", p)) or p.startswith("\\\\")


@dataclass
class _Snapshot:
    layout: str  # "marker" or "legacy"
    files: dict[str, bytes]  # repository path -> bytes, every one read
    modes: dict[str, str]
    source_home: str | None
    marker: dict | None
    ignored: int


def read_snapshot(repo: Path, backend: Backend, mc: _Cfg) -> _Snapshot:
    """Everything the cloned repository holds that import may use, verified. Nothing is checked out: files are read as blobs, so
    a hostile attribute, filter or link in the repository has nothing to act on."""
    entries = _ls_tree(repo, backend)
    by_path: dict[str, _Entry] = {}
    for e in entries:
        why = hostile_path_reason(e.path)
        if why:
            raise MigrateError(
                f"the repository holds an unsafe path ({why}): {_printable(e.path, 80)!r}: refusing"
            )
        if e.kind != "blob" or e.mode not in ("100644", "100755"):
            raise MigrateError(
                f"the repository holds something that is not a plain file (a link or a submodule): {_printable(e.path, 80)!r}: refusing"
            )
        if e.path in by_path or e.size is None:
            raise MigrateError("the repository tree is inconsistent: refusing")
        by_path[e.path] = e
    if MARKER in by_path:
        return _snapshot_marker(repo, backend, mc, by_path)
    return _snapshot_legacy(repo, backend, mc, by_path)


def _check_sizes(by_path: dict[str, _Entry], mc: _Cfg, which) -> None:
    total = 0
    for p, e in by_path.items():
        if not which(p):
            continue
        if (e.size or 0) > mc.max_file_bytes:
            raise MigrateError(
                f"{_printable(p, 80)!r} is larger than the size limit ([migrate] max_file_kb): refusing"
            )
        total += e.size or 0
    if total > mc.max_total_bytes:
        raise MigrateError(
            "the repository is larger than the size limit ([migrate] max_total_mb): refusing"
        )


def _snapshot_marker(
    repo: Path, backend: Backend, mc: _Cfg, by_path: dict[str, _Entry]
) -> _Snapshot:
    me = by_path[MARKER]
    if (me.size or 0) > MAX_MARKER_BYTES:
        raise MigrateError("claude-migrate.json is too large: refusing")
    # the sizes come from the tree listing: the limits are applied before ANY blob is read into memory
    _check_sizes(by_path, mc, lambda p: p != MARKER)
    raw = _read_blobs(repo, backend, [me.sha])[me.sha]
    try:
        marker = _validate_marker(json.loads(raw.decode("utf-8")))
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise MigrateError("claude-migrate.json is malformed: refusing") from None
    listed = set(marker["files"])
    actual = set(by_path) - {MARKER}
    extra = sorted(actual - listed)
    missing = sorted(listed - actual)
    if extra:
        raise MigrateError(
            f"the repository holds {len(extra)} unlisted file(s) (not listed in the marker claude-migrate.json; for example "
            f"{_printable(extra[0], 80)!r}): it was changed after the export; refusing"
        )
    if missing:
        raise MigrateError(
            f"claude-migrate.json lists {len(missing)} file(s) that the repository does not hold (for example "
            f"{_printable(missing[0], 80)!r}): refusing"
        )
    blobs = _read_blobs(repo, backend, sorted({by_path[p].sha for p in actual}))
    files: dict[str, bytes] = {}
    for p in sorted(actual):
        data = blobs[by_path[p].sha]
        if hashlib.sha256(data).hexdigest() != marker["files"][p]["sha256"]:
            raise MigrateError(
                f"{_printable(p, 80)!r} does not match its recorded sha256: the repository was changed; refusing"
            )
        files[p] = data
    modes = {p: marker["files"][p]["mode"] for p in files}
    return _Snapshot("marker", files, modes, marker["source"]["home"], marker, 0)


def _snapshot_legacy(
    repo: Path, backend: Backend, mc: _Cfg, by_path: dict[str, _Entry]
) -> _Snapshot:
    if (
        "state/MANIFEST.txt" not in by_path
        or "RESTORE.md" not in by_path
        or not any(p.startswith("state/claude/") for p in by_path)
    ):
        raise MigrateError(
            "the repository was not made by claude-migrate (no claude-migrate.json, and not the older layout either)"
        )

    def wanted(p: str) -> bool:
        return p.startswith("state/")

    # EVERY entry is held to the limits, not only the ones that are used: git has already downloaded them all (a legacy
    # repository has no hashes, so nothing else bounds what it holds). Done before any blob is read into memory.
    _check_sizes(by_path, mc, lambda _p: True)
    take = sorted(p for p in by_path if wanted(p))
    blobs = _read_blobs(repo, backend, sorted({by_path[p].sha for p in take}))
    files = {p: blobs[by_path[p].sha] for p in take}
    modes = {p: "755" if by_path[p].mode == "100755" else "644" for p in take}
    home = None
    inv = files.get("state/INVENTORY.md", b"").decode("utf-8", "replace")
    for line in inv.splitlines():
        m = re.match(r"- user:.*?\bhome:\s*(.+?)(?:\s{2,}|$)", line)
        if m and _is_abs_any(m.group(1).strip()):
            home = m.group(1).strip()
            break
    return _Snapshot("legacy", files, modes, home, None, len(by_path) - len(take))


# ------------------------------------------------------------------------------------------------------ the plan (import)
@dataclass
class _Item:
    repo_path: str
    data: bytes
    mode: str
    kind: str  # "restore" or "review"
    rel_out: str  # restore: path below ~/.claude (also under incoming/ and replaced/); review: path below review/
    target: Path | None = None
    reason: str = ""
    state: str = ""  # restore: new | unchanged | differs | symlink | dir | blocked
    flag: str = ""  # restore: why the file deserves a read before --apply (what its front matter asks for), or ""


@dataclass
class _Plan:
    items: list[_Item]
    renames: dict[str, str]  # old project folder -> new
    rules: list[tuple[str, str]]
    skipped: list[tuple[str, str]]
    notes: list[str]
    ignored: int


def _parse_maps(maps) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in _as_tuple(maps):
        if isinstance(m, (tuple, list)) and len(m) == 2:
            old, new = str(m[0]), str(m[1])
        else:
            old, sep, new = str(m).partition("=")
            if not sep:
                raise MigrateError(
                    f"--map must look like OLD=NEW (two absolute paths), got {_printable(m, 60)!r}"
                )
        if not (_is_abs_any(old) and _is_abs_any(new)):
            raise MigrateError(
                f"--map needs two absolute paths, got {_printable(old, 60)!r} and {_printable(new, 60)!r}"
            )
        out.append(
            (project_dir_name(old.rstrip("/\\") or old), project_dir_name(new.rstrip("/\\") or new))
        )
    return out


def _remap_rules(source_home: str | None, maps: list[tuple[str, str]]) -> list[tuple[str, str]]:
    rules = list(maps)
    if source_home:
        old = project_dir_name(source_home.rstrip("/\\") or source_home)
        new = project_dir_name(str(paths.home()))
        rules.append((old, new))
    return [(o, n) for o, n in rules if o != n and re.search(r"[A-Za-z0-9]", o)]


def _remap(name: str, rules: list[tuple[str, str]]) -> str:
    for old, new in rules:
        if name == old or name.startswith(old + "-"):
            return new + name[len(old) :]
    return name


_REVIEW_REASONS = {
    "CLAUDE.md": "claude-hr manages the import line of CLAUDE.md: merge by hand what you want",
    "settings.json": "claude-hr manages settings.json: run `claude-hr-ctl setup` and compare",
    "keybindings.json": "never applied automatically: compare with your own keybindings.json",
}


def _classify(repo_path: str) -> tuple[str, str, list[str]]:
    """('restore' | 'review' | 'info' | 'ignore', reason, parts below ~/.claude for a restore)."""
    parts = repo_path.split("/")
    if repo_path.startswith("state/claude/"):
        rel = parts[2:]
        if rel[0] in RESTORE_DIRS and len(rel) >= 2:
            return "restore", "", rel
        if len(rel) >= 4 and rel[0] == "projects" and rel[2] == "memory":
            return "restore", "", rel
        if len(rel) == 1 and rel[0] in _REVIEW_REASONS:
            return "review", _REVIEW_REASONS[rel[0]], rel
        if len(rel) == 2 and rel[0] == "plugins" and rel[1].endswith(".json"):
            return (
                "review",
                "reinstall plugins with `claude plugin ...`; this lists what was installed",
                rel,
            )
        return "review", "not a category that import restores", rel
    if repo_path.startswith("state/home/"):
        if repo_path == "state/home/.claude.json.sanitized":
            return (
                "review",
                "MCP servers and trust of the old machine; secrets were masked: re-add with `claude mcp add`",
                parts[1:],
            )
        if repo_path.startswith("state/home/.claude-hr/"):
            return (
                "review",
                "claude-hr's own configuration: `claude-hr-ctl setup` creates the new machine's",
                parts[1:],
            )
        return "review", "files of the old home folder are never applied automatically", parts[1:]
    if repo_path in ("state/INVENTORY.md", "state/REPOS.md", "state/MANIFEST.txt"):
        reasons = {
            "state/INVENTORY.md": "what the old machine looked like",
            "state/REPOS.md": "the git clones to make again and the work that exists only on the old machine",
            "state/MANIFEST.txt": "what was skipped or withheld at the export",
        }
        return "review", reasons[repo_path], parts[1:]
    return "ignore", "", []


FRONT_MATTER_WINDOW = 262144  # how much of a file is read for its front matter (256 KB)
FRONT_MATTER_OPEN = (
    "a front matter that is not closed or too long"  # what _front_matter_risk says then
)
# Names that only mean something as a key of the front matter of an agent, a skill or a command (what it may use, what it may do
# without asking, what it runs). They are specific enough that they rarely occur in prose, so they are matched as WHOLE WORDS
# anywhere in the front matter, with no colon required: a key can be written in more ways than `key:` (quoted, in a flow
# mapping, as an explicit key `? key` with a comment or a block scalar before the colon, behind an alias ...), and a file that
# only mentions one in a sentence of its description is flagged too, which costs one more look.
_RISK_NAMES = (
    "allowed-tools|allowedTools|disallowedTools|permissionMode|mcpServers|mcp-servers|hooks"
)
_FRONT_MATTER_NAMES = re.compile(rf"(?<![\w-])(?:{_RISK_NAMES})(?![\w-])", re.I)
# The generic word `tools` is in many descriptions ("uses tools to search"), so it only counts where it is a key: optionally
# quoted, then blanks, line breaks and comments (`# ...` up to the end of its line), then `:`; or after `? ` (an explicit key).
_FRONT_MATTER_TOOLS = re.compile(r"(?<![\w-])[\"']?(tools)[\"']?", re.I)
_FRONT_MATTER_EXPLICIT = re.compile(r"(?m:^[ \t-]*\?[ \t]*[|>]?[ \t]*[\"']?(tools)(?![\w-]))", re.I)
# An alias used as a key (`x: &k tools` and later `*k : Bash`): what the key is cannot be told without the anchor, so any alias
# that is followed by a colon counts.
_FRONT_MATTER_ALIAS = re.compile(
    r"(?<![\w-])\*([^\s,\[\]{}*:]+)"
)  # no ':' in the name: `*k: Bash` is an alias key and its colon


def _colon_after(text: str, i: int) -> tuple[bool, int]:
    """From index `i`: skip blanks, line breaks and comments (`#` to the end of its line); is the next character a `:`? Also
    where the skipping ended. A hand-written loop, not a pattern: a pattern that skips comments is slow on a text made of
    thousands of `tools # tools # tools ...` (every one would read on to the end of the line)."""
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
        else:
            return c == ":", i
    return False, i


def _key_before_colon(text: str, rx: re.Pattern[str]) -> bool:
    """Is there a match of `rx` that is followed by `:` (after blanks and comments)? Each part of the text is looked at once: what
    lies between a match and the next thing that is not a blank or a comment cannot hold a key."""
    pos = 0
    for m in rx.finditer(text):
        if m.start() < pos:
            continue
        found, pos = _colon_after(text, m.end())
        if found:
            return True
    return False


_YAML_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))")


def _yaml_unescaped(text: str) -> str:
    """The front matter with what a double-quoted YAML key can spell differently put right: `\\x74ools` is `tools`, and a
    backslash at the end of a line joins the lines (`"allowed-\\` and `tools"` is `allowed-tools`)."""

    def char(m: re.Match[str]) -> str:
        try:
            return chr(int(m.group(1) or m.group(2) or m.group(3), 16))
        except (ValueError, OverflowError):
            return "?"

    text = re.sub(r"\\\n[ \t]*", "", text)
    return _YAML_ESCAPE.sub(char, text)


def _front_matter_risk(data: bytes) -> str:
    """What in the front matter of a file (the text between the first two `---` lines, read from the first 256 KB) widens what
    Claude may do or runs something: the key (allowed-tools, permissionMode, hooks, tools, mcpServers, disallowedTools), or
    FRONT_MATTER_OPEN when no closing `---` line is found in that window (the rest of the file may be front matter as well, so
    it cannot be vetted: read it); '' when there is none. A skill, an agent or a command that comes from a repository can ask
    for these; the check over-flags rather than miss a spelling. Only a line that is exactly `---` (blanks at its end aside)
    closes the block: an indented `  ---` does not, so what follows it is still read."""
    # most files have no front matter: a look at the first bytes says so without decoding the whole window of 256 KB
    probe = data[:4096].decode("utf-8", "replace").lstrip("\ufeff \t\r\n")
    if probe and not probe.startswith("---"):
        return ""
    # leading blank lines are skipped too: a reader that is more forgiving than ours would still find the front matter
    lines = (
        data[:FRONT_MATTER_WINDOW]
        .decode("utf-8", "replace")
        .lstrip("\ufeff \t\r\n")
        .replace("\r", "")
        .split("\n")
    )
    if not lines or lines[0].strip() != "---":
        return ""
    block: list[str] = []
    closed = False
    for ln in lines[1:]:
        if ln.rstrip() == "---":
            closed = True
            break
        block.append(ln)
    text = "\n".join(block)
    for candidate in (text, _yaml_unescaped(text)):
        m = _FRONT_MATTER_NAMES.search(candidate)
        if m:
            return m.group(0)
        if _key_before_colon(candidate, _FRONT_MATTER_TOOLS):
            return "tools"
        m = _FRONT_MATTER_EXPLICIT.search(candidate)
        if m:
            return m.group(1)
        if _key_before_colon(candidate, _FRONT_MATTER_ALIAS):
            return "an alias used as a key"
    return "" if closed else FRONT_MATTER_OPEN


def _target_parts(
    rel: list[str], rules: list[tuple[str, str]], renames: dict[str, str]
) -> list[str]:
    """The parts below ~/.claude where a restorable file goes (project folder renamed, .hr-renamed undone)."""
    parts = list(rel)
    if parts[0] == "projects":
        new = _remap(parts[1], rules)
        if new != parts[1]:
            renames[parts[1]] = new
            parts[1] = new
    if parts[-1].endswith(".gitattributes.hr-renamed"):
        parts[-1] = parts[-1][: -len(".hr-renamed")]
    return parts


# Next to a HEAD these make a folder a git directory (or configure one). git's is_git_directory() takes `objects/` and `refs/`
# from the folder named in a `commondir` file, and reads `config` from there and `config.worktree` from the folder itself: a
# repository can split the layout over two folders (`skills/HEAD` + `skills/commondir` containing `../agents/x`, and
# `agents/x/{objects,refs,config}`) so that no single folder holds HEAD next to objects/refs/config.
_GIT_DIR_SIGNS = frozenset({"objects", "refs", "config", "commondir", "config.worktree"})


def _refuse_planted_git_dir(items: list[_Item], root: Path) -> None:
    """A bare git repository planted under another name. The rule against `.git` does not cover it: a repository that restores
    `skills/HEAD`, `skills/objects/x` and `skills/refs/x` makes `~/.claude/skills` itself a git directory (git's
    `safe.bareRepository` defaults to `all`), and a `skills/config` next to them holds `core.fsmonitor` or `core.pager`: any git
    command that is run there (by a tool, a prompt, a status line) runs it. So the import is refused as a whole when a folder
    that would receive restored files (or review copies) gets a `HEAD` together with `objects`, `refs`, `config`, `commondir` or
    `config.worktree` (see _GIT_DIR_SIGNS), counting what is already in an existing folder, with every name compared by its fold
    (`Head`, `REFS` ...)."""
    folders: dict[
        tuple[str, str], tuple[str, set[str]]
    ] = {}  # (kind, folded folder) -> (folder as written, folded names in it)
    for i in items:
        parts = i.rel_out.split("/")
        space = "restore" if i.kind == "restore" else "review"
        for depth in range(
            len(parts)
        ):  # every folder on the way, with the name that is put directly into it
            rel = "/".join(parts[:depth])
            folders.setdefault((space, _fold(rel)), (rel, set()))[1].add(_fold(parts[depth]))
    for (space, _key), (rel, here) in sorted(folders.items()):
        if (
            space == "restore"
        ):  # what the folder already holds counts as well (a folder that is not ours is not changed)
            real = root.joinpath(*[p for p in rel.split("/") if p])
            # exactly the names that matter, not a listing of the folder (a listing is capped, and a folder with more
            # entries than the cap could hide a HEAD behind it)
            for name in ("HEAD", *_GIT_DIR_SIGNS):
                try:
                    if os.path.lexists(_fs(real / name)):
                        here.add(_fold(name))
                except (OSError, ValueError):
                    pass
        if "head" in here and here & _GIT_DIR_SIGNS:
            raise MigrateError(
                f"{_printable(rel or '(the Claude folder itself)', 80)!r} would be a git directory (it would hold HEAD together "
                f"with {', '.join(sorted(here & _GIT_DIR_SIGNS))}): git runs the configuration it holds when any git command is "
                f"run there. Nothing was restored: refusing"
            )


def _make_plan(snap: _Snapshot, rules: list[tuple[str, str]], root: Path) -> _Plan:
    items: list[_Item] = []
    renames: dict[str, str] = {}
    skipped: list[tuple[str, str]] = []
    notes: list[str] = []
    ignored = snap.ignored
    seen_targets: dict[str, str] = {}
    seen_review: set[str] = set()
    for rp in sorted(snap.files):
        if rp.startswith(ENG_DIR + "/"):
            continue  # the private engineering state has its own plan (_plan_engineering)
        kind, reason, rel = _classify(rp)
        data, mode = snap.files[rp], snap.modes.get(rp, "644")
        if kind == "ignore":
            if rp not in ("README.md", "RESTORE.md"):
                ignored += 1
            continue
        if unrepresentable_here("/".join(rel)):
            skipped.append((rp, "the name cannot exist on this system"))
            continue
        if kind == "review":
            out_rel = "/".join(rp.split("/")[1:])
            if (
                _fold(out_rel) in seen_review
            ):  # a system that ignores case or the form of a letter: one copy would replace the other
                skipped.append((rp, "its name differs only by case or accents from another file"))
                continue
            seen_review.add(_fold(out_rel))
            items.append(_Item(rp, data, mode, "review", out_rel, None, reason))
            continue
        parts = _target_parts(rel, rules, renames)
        target = root.joinpath(*parts)
        key = _fold(
            str(target)
        )  # on every system: the disk the files are restored to may ignore case or Unicode forms
        if key in seen_targets:
            raise MigrateError(
                f"two files of the repository would be restored to the same place ({_printable('/'.join(parts), 80)!r}): "
                f"refusing (check the folder-name remap)"
            )
        seen_targets[key] = rp
        if not _inside_real(root, target.parent):
            raise MigrateError(
                f"{_printable('/'.join(parts), 80)!r} would be written outside {root} (a symbolic link or junction on the way): refusing"
            )
        if _real_below_git(root, target.parent):
            raise MigrateError(
                f"{_printable('/'.join(parts), 80)!r} would be written into a .git folder (reached through a link or a short "
                f"name): a git hook or configuration planted there would run later: refusing"
            )
        risk = _front_matter_risk(data)
        if risk == FRONT_MATTER_OPEN:
            flag = "front matter not closed / too long: read it"
        else:
            flag = (
                f"widens permissions / has hooks ({risk} in its front matter): read it"
                if risk
                else ""
            )
        items.append(_Item(rp, data, mode, "restore", "/".join(parts), target, "", flag=flag))
    _refuse_planted_git_dir(items, root)
    tops = {i.rel_out.split("/")[0] for i in items if i.kind == "restore"}
    shown = [
        label
        for top, label in (
            ("agents", "agents"),
            ("commands", "commands"),
            ("skills", "skills"),
            ("rules", "rules"),
            ("output-styles", "output styles"),
            ("hooks", "hooks"),
            ("agent-memory", "agent memory"),
            ("projects", "project memory"),
        )
        if top in tops
    ]
    if shown:
        notes.append(
            f"{', '.join(shown)} change what Claude Code does or runs: skills and hooks hold scripts it may run later, and agents, "
            "commands, rules, output styles and memory are read into its context (an agent or skill can also widen its own "
            "permissions). Read what is listed above, the flagged files first, if you do not trust this repository"
        )
    return _Plan(items, renames, rules, skipped, notes, ignored)


def _state_of(target: Path, data: bytes, root: Path, cap: int) -> str:
    """new | unchanged | differs | symlink | dir | blocked, by looking at the target without following a link."""
    try:
        st = os.lstat(_fs(target))
    except FileNotFoundError:
        anc = target.parent
        while True:
            try:
                ast = os.lstat(_fs(anc))
            except FileNotFoundError:
                if anc == root or anc == anc.parent:
                    return "new"
                anc = anc.parent
                continue
            except OSError:
                return "blocked"
            return "new" if _stat.S_ISDIR(ast.st_mode) else "blocked"
    except (NotADirectoryError, OSError):
        return "blocked"
    if _is_reparse(st):
        return "symlink"
    if _stat.S_ISDIR(st.st_mode):
        return "dir"
    if not _stat.S_ISREG(st.st_mode):
        return "blocked"
    if st.st_size != len(data):
        return "differs"
    try:
        with open(_fs(target), "rb") as fh:
            return "unchanged" if fh.read(cap + 1) == data else "differs"
    except OSError:
        return "blocked"


PLAN_FILES = 200  # restored files named one by one in the plan (the flagged ones first); the rest are counted


def _state_label(item: _Item, overwrite: bool) -> str:
    kept_or_replaced = "overwritten" if overwrite else "kept"
    return {
        "new": "new",
        "unchanged": "unchanged",
        "differs": f"differs->{kept_or_replaced}",
        "symlink": f"symlink->{kept_or_replaced}",
        "dir": "folder-in-the-way",
        "blocked": "blocked",
    }.get(item.state, item.state)


def _print_plan(
    say: _Reporter,
    slug: str,
    snap: _Snapshot,
    plan: _Plan,
    root: Path,
    review_root: Path,
    mc: _Cfg,
    apply: bool,
    overwrite: bool,
    commit: str = "",
) -> dict:
    restore = [i for i in plan.items if i.kind == "restore"]
    review = [i for i in plan.items if i.kind == "review"]
    for i in restore:
        i.state = _state_of(i.target, i.data, root, mc.max_file_bytes)
    counts = {
        "restore": sum(1 for i in restore if i.state == "new"),
        "unchanged": sum(1 for i in restore if i.state == "unchanged"),
        "conflicts": sum(1 for i in restore if i.state in ("differs", "symlink", "dir", "blocked")),
        "review": len(review),
        "skipped": len(plan.skipped),
        "renamed": len(plan.renames),
        "flagged": sum(1 for i in restore if i.flag),
    }
    say(
        f"migrate import {'(apply)' if apply else '(plan only: nothing is changed without --apply)'}: {slug} (private)"
    )
    if commit:
        say(f"  commit: {commit}  (everything below is read from this one commit)")
    if snap.layout == "marker":
        m = snap.marker or {}
        src = m.get("source", {})
        # free text of the repository: shown with a restricted alphabet (see _safe_text), never as it was written
        say(
            f"  layout: claude-migrate, schema {SCHEMA}; {len(snap.files)} files, every sha256 verified; made by claude-hr "
            f"{_safe_text(m.get('claude_hr'), 30)} on {_safe_text(src.get('os'), 40)}, home {_safe_text(src.get('home'), 120)}, "
            f"exported {_safe_text(m.get('created'), 30)}"
        )
    else:
        say(
            "  layout: legacy repo, contents not hash-verified (the layout of the older private backup tool)"
        )
        say(
            f"  old home path: {_safe_text(snap.source_home, 120) if snap.source_home else 'unknown (use --map OLD=NEW if the project folders differ)'}"
        )
    say(f"  restored into {root} (applied with --apply):")
    by_top: dict[str, int] = {}
    for i in restore:
        top = i.rel_out.split("/")[0]
        by_top[top] = by_top.get(top, 0) + 1
    for top in sorted(by_top):
        say(f"    {top}: {by_top[top]} file(s)")
    if not restore:
        say("    (nothing)")
    else:
        say(
            f"  every file that --apply restores (path below {root}, what is there now); flagged files first:"
        )
        ordered = sorted(restore, key=lambda i: (not i.flag, i.rel_out))
        for i in ordered[:PLAN_FILES]:
            mark = f"   <-- FLAGGED, {i.flag}" if i.flag else ""
            say(f"    {_state_label(i, overwrite):<19} {_printable(i.rel_out, 300)}{mark}")
        if len(ordered) > PLAN_FILES:
            rest = ordered[PLAN_FILES:]
            n_flagged = sum(1 for i in rest if i.flag)
            say(
                f"    ... and {len(rest)} more file(s), "
                f"{f'{n_flagged} of them FLAGGED' if n_flagged else 'none of them flagged'}; "
                f"--apply restores all {len(ordered)}"
            )
    if plan.renames:
        say("  project folders renamed (the home path differs, or --map):")
        for old, new in sorted(plan.renames.items()):
            n = sum(1 for i in restore if i.rel_out.startswith(f"projects/{new}/"))
            say(f"    rename {_printable(old, 120)} -> {_printable(new, 120)}  ({n} file(s))")
    if plan.rules and not plan.renames:
        say("  project folder names: no project folder matches a rename rule")
    say(f"  unchanged (identical file already here): {counts['unchanged']}")
    conflicts = [i for i in restore if i.state in ("differs", "symlink", "dir", "blocked")]
    say(f"  conflicts (a file here differs): {len(conflicts)}")
    for i in conflicts[:50]:
        what = {
            "differs": "differs",
            "symlink": "a symbolic link is there",
            "dir": "a folder is in the way (never removed)",
            "blocked": "cannot be written (something is in the way)",
        }[i.state]
        dest = (
            "replaced, the old copy is kept"
            if (i.state in ("differs", "symlink") and overwrite)
            else "incoming copy kept"
        )
        say(f"    {_printable(i.rel_out, 120)}  ({what}; {dest})")
    if len(conflicts) > 50:
        say(f"    ... and {len(conflicts) - 50} more")
    where = (
        f"copied to {review_root / 'review'}"
        if apply
        else "--apply copies them to the review folder"
    )
    say(f"  review only (never applied; {where}): {len(review)}")
    for i in review[:60]:
        say(f"    {_printable(i.rel_out, 120)}  - {i.reason}")
    if len(review) > 60:
        say(f"    ... and {len(review) - 60} more")
    for rp, why in plan.skipped[:20]:
        say(f"  skipped {_printable(rp, 120)}: {why}")
    if plan.ignored:
        say(f"  not read (not part of the state layout): {plan.ignored} file(s)")
    for n in plan.notes:
        say(f"  note: {n}")
    _print_mcp(say, snap)
    return counts


def _print_mcp(say: _Reporter, snap: _Snapshot) -> None:
    raw = snap.files.get("state/home/.claude.json.sanitized")
    if raw is None:
        return
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError, UnicodeDecodeError):
        return
    names: set[str] = set()
    if isinstance(data, dict):
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            names.update(str(k) for k in servers)
        projects = data.get("projects")
        for v in projects.values() if isinstance(projects, dict) else ():
            if isinstance(v, dict) and isinstance(v.get("mcpServers"), dict):
                names.update(str(k) for k in v["mcpServers"])
    if names:
        shown = sorted(names)[:50]
        say(f"  MCP servers the old machine had: {', '.join(_safe_text(n, 60) for n in shown)}")
        say("    re-add each with `claude mcp add ...` (its secrets were masked in the export)")


# ----------------------------------------------------------------------------------------------------------- apply
def _readlink_text(path: Path) -> str:
    try:
        return os.readlink(_fs(path))
    except OSError:
        return "(unreadable link)"


def _apply(
    plan: _Plan, root: Path, review_root: Path, overwrite: bool, mc: _Cfg, say: _Reporter
) -> dict:
    counts = {
        "restored": 0,
        "replaced": 0,
        "unchanged": 0,
        "incoming": 0,
        "review_copies": 0,
        "failed": 0,
    }
    made_review = False

    def put(kind: str, rel: str, data: bytes) -> None:
        """Save a copy below review_root/<kind>/<rel>, and never over a file that is already there: the name may be the same one
        on a disk that ignores case or accents, and what is saved here is the only copy of what the user had. A clash gets a
        number appended (`Foo.md.2`)."""
        nonlocal made_review
        os.makedirs(_fs(review_root), mode=0o700, exist_ok=True)
        if not made_review:
            paths.make_private(review_root.parent, review_root)
            made_review = True
        dest = review_root / kind / rel
        n = 1
        while os.path.lexists(_fs(dest)):
            n += 1
            dest = review_root / kind / f"{rel}.{n}"
        _atomic_write(dest, data, "600")

    for item in plan.items:
        try:
            if item.kind == "review":
                put("review", item.rel_out, item.data)
                counts["review_copies"] += 1
                continue
            assert item.target is not None
            if not _inside_real(root, item.target.parent):
                raise MigrateError("the target now resolves outside the Claude folder")
            if _real_below_git(root, item.target.parent):
                raise MigrateError("the target now resolves into a .git folder")
            state = _state_of(
                item.target, item.data, root, mc.max_file_bytes
            )  # looked at again: it may have changed
            # owner-only, whatever the umask: the restored notes and memory are private (and a script keeps its owner's exec bit)
            mode = "700" if item.mode == "755" else "600"
            if state == "unchanged":
                counts["unchanged"] += 1
            elif state == "new":
                _atomic_write(item.target, item.data, mode)
                counts["restored"] += 1
            elif state in ("differs", "symlink") and overwrite:
                if state == "differs":
                    with open(_fs(item.target), "rb") as fh:
                        put("replaced", item.rel_out, fh.read())
                else:
                    # where the link pointed: a record of its own, in a folder of its own (a file of the repository may be
                    # called `<name>.symlink` too)
                    put(
                        "replaced-links",
                        item.rel_out,
                        _readlink_text(item.target).encode("utf-8", "replace"),
                    )
                _atomic_write(item.target, item.data, mode)
                counts["replaced"] += 1
            else:
                put("incoming", item.rel_out, item.data)
                counts["incoming"] += 1
        except (OSError, MigrateError) as exc:
            counts["failed"] += 1
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            say(f"  FAILED {_printable(item.rel_out, 120)}: {_printable(reason, 120)}")
    return counts


# ------------------------------------------------------------------------------ the private engineering state (import)
@dataclass
class _EngFile:
    rel: str  # path below the work tree: .claude/hr-eng.toml or .claude/hr/...
    data: bytes
    state: str = ""  # new | unchanged | differs | symlink | dir | blocked
    why: str = ""  # a path problem: the file is refused (and with it the whole work tree)


@dataclass
class _EngProject:
    slug: str
    name: str
    origin: str | None
    files: list[_EngFile]
    target: Path | None = (
        None  # the local work tree that receives the files; None = nothing is restored for it
    )
    problem: str = ""  # why target is None
    refused: bool = False  # a refusal (a failure), as against "no local clone found" (a skip)


def _parse_eng_maps(maps) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for m in _as_tuple(maps):
        slug, sep, where = str(m).partition("=")
        if (
            not sep
            or not _ENG_SLUG.fullmatch(slug)
            or not where.strip()
            or "\0" in where
            or slug in out
        ):
            raise MigrateError(
                f"--engineering-map must look like SLUG=PATH (the slug is 12 hex digits, the plan prints it), got {_printable(m, 60)!r}"
            )
        out[slug] = Path(os.path.abspath(os.path.expanduser(where.strip())))
    return out


def _read_engineering(snap: _Snapshot) -> tuple[list[_EngProject], list[str]]:
    """The work trees listed in state/engineering/index.json, strictly: a slug that is not 12 hex digits, a path that is not
    `.claude/hr-eng.toml` or below `.claude/hr/` (an absolute path, `..`, a drive letter, a backslash, `.git`), or a file the
    repository does not hold refuses the whole import. An export without the index (an older one) has none."""
    raw = snap.files.get(ENG_INDEX)
    if raw is None:
        return [], []
    if raw.startswith(f"# {ENG_INDEX} withheld".encode()):
        return [], [
            f"{ENG_INDEX} was withheld at the export (it looked like it held a secret): no private plans are restored"
        ]
    bad = MigrateError(f"{ENG_INDEX} is malformed: refusing")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise bad from None
    if (
        not isinstance(obj, dict)
        or obj.get("schema") != ENG_SCHEMA
        or not isinstance(obj.get("projects"), list)
        or len(obj["projects"]) > 500
    ):
        raise bad
    items = obj["projects"]
    out: list[_EngProject] = []
    seen_slugs: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise bad
        slug, name, origin, rels = (item.get(k) for k in ("slug", "name", "origin", "files"))
        if not isinstance(slug, str) or not _ENG_SLUG.fullmatch(slug) or slug in seen_slugs:
            raise MigrateError(
                f"{ENG_INDEX} holds a slug that is not 12 hex digits (or twice): refusing"
            )
        if (
            not isinstance(name, str)
            or len(name) > 200
            or not (origin is None or (isinstance(origin, str) and len(origin) <= 500))
            or not isinstance(rels, list)
            or len(rels) > MAX_ENTRIES
        ):
            raise bad
        seen_slugs.add(slug)
        files: list[_EngFile] = []
        folded: set[str] = set()
        for rel in rels:
            why = hostile_path_reason(rel) if isinstance(rel, str) else "not a path"
            if why is None and not (rel == ENG_PATHS[0] or rel.startswith(ENG_PATHS[1] + "/")):
                why = "not below .claude/hr/"
            if why:
                raise MigrateError(
                    f"{ENG_INDEX} lists an unsafe path ({why}): {_printable(rel, 80)!r}: refusing"
                )
            data = snap.files.get(f"{ENG_DIR}/{slug}/{rel}")
            if data is None:
                raise MigrateError(
                    f"{ENG_INDEX} lists a file that the repository does not hold ({_printable(rel, 80)!r}): refusing"
                )
            dest = rel[: -len(".hr-renamed")] if rel.endswith(".gitattributes.hr-renamed") else rel
            if _fold(dest) in folded:
                raise MigrateError(
                    f"two files of the repository would be restored to the same place ({_printable(dest, 80)!r}): refusing"
                )
            folded.add(_fold(dest))
            files.append(_EngFile(dest, data))
        out.append(_EngProject(slug, name, origin if isinstance(origin, str) else None, files))
    return out, []


def _plan_engineering(snap: _Snapshot, maps, cap: int) -> tuple[list[_EngProject], list[str]]:
    """Choose the local work tree of every exported one and look at what is there (reads only; writes nothing): the one given
    with --engineering-map, else the single registered work tree whose origin is the same repository (an export without an
    origin: the single registered tree of that folder name that has no origin either). Two exports for one clone, or two clones for one export, are
    never guessed: the problem line names the slugs."""
    from . import gitexclude
    from .eng import enroll, project

    named = _parse_eng_maps(maps)
    projects, notes = _read_engineering(snap)
    unknown = sorted(set(named) - {p.slug for p in projects})
    if unknown:
        raise MigrateError(f"--engineering-map names {unknown[0]}, which this export does not hold")
    registered = enroll.registry_read() if projects else []
    for p in projects:
        want = _remote_slug(p.origin) if p.origin else None
        if p.slug in named:
            target: Path | None = named[p.slug]
        else:
            name = p.name.lower()
            if want:  # by origin; the folder name only tells apart clones (or exported trees) that share one
                hits = {
                    os.path.normcase(r["path"]): Path(r["path"])
                    for r in registered
                    if r.get("origin") and _remote_slug(r["origin"]) == want
                }
                peers = [q for q in projects if q.origin and _remote_slug(q.origin) == want]
            else:  # no origin was exported: the folder name, among the registered trees that have no origin either
                hits = {
                    os.path.normcase(r["path"]): Path(r["path"])
                    for r in registered
                    if not r.get("origin") and Path(r["path"]).name.lower() == name
                }
                peers = [q for q in projects if not q.origin and q.name.lower() == name]
            if (
                len(hits) > 1 or bool(hits) and len(peers) > 1
            ):  # one clone for two exports is as unclear as two for one
                kin = [
                    q
                    for q in projects
                    if q.name.lower() == name
                    or want
                    and q.origin
                    and _remote_slug(q.origin) == want
                ]
                slugs = ", ".join(q.slug for q in kin)
                p.problem = (
                    "several local clones or exported work trees share this origin or folder name: "
                    f"name this one with --engineering-map {p.slug}=PATH (slugs involved: {slugs})"
                )
                continue
            target = next(iter(hits.values()), None)
            if target is None:
                p.problem = (
                    f"no local clone found for {_safe_text(p.name, 60)}: clone it and enroll it (run claude-hr once in it; with "
                    "auto-enrollment off run `claude-hr-ctl eng enroll --private --apply` in it), then import again, or name "
                    f"the folder with --engineering-map {p.slug}=PATH"
                )
                continue
        if not target.is_dir():
            p.problem, p.refused = f"refused: {_printable(target, 120)} is not a folder", True
            continue
        loc, why = gitexclude.locate(target)
        if loc is None:
            p.problem, p.refused = (
                f"refused: {_printable(target, 120)} is not a git work tree ({why})",
                True,
            )
            continue
        p.target = target
        for f in p.files:
            f.why = project.write_path_problem(target, f.rel) or (
                "the name cannot exist on this system" if unrepresentable_here(f.rel) else ""
            )
            if f.why:
                p.problem, p.refused, p.target = (
                    f"refused: {_printable(f.rel, 80)}: {f.why}",
                    True,
                    None,
                )
                break
            f.state = _eng_state(target, f, cap)
    # two exports that were not named by the person must not meet in one clone, whatever their origins say
    by_target: dict[str, list[_EngProject]] = {}
    for p in projects:
        if p.target is not None:
            by_target.setdefault(os.path.normcase(str(p.target)), []).append(p)
    for group in by_target.values():
        if len(group) > 1:
            slugs = ", ".join(q.slug for q in group)
            for p in group:
                if p.slug not in named:
                    p.problem = (
                        "another exported work tree would go into the same clone: "
                        f"name this one with --engineering-map {p.slug}=PATH (slugs involved: {slugs})"
                    )
                    p.target = None
    return projects, notes


def _eng_state(target: Path, f: _EngFile, cap: int) -> str:
    """_state_of, with `stub` for a file that differs but is exactly what private enrollment wrote and nobody edited: the
    incoming file replaces it (except `.claude/hr-eng.toml`, which is never replaced)."""
    from .eng import enroll

    st = _state_of(target / f.rel, f.data, target, cap)
    if (
        st == "differs" and f.rel != ENG_PATHS[0]
    ):  # hr-eng.toml is the project's boundary: never replaced, stub or not
        try:
            with open(_fs(target / f.rel), "rb") as fh:
                old = fh.read(cap + 1)
        except OSError:
            return "blocked"
        if len(old) <= cap and enroll.is_private_stub(target, f.rel, old):
            return "stub"
    return st


def _is_stub_file(target: Path, f: _EngFile, cap: int) -> bool:
    """True when the file of `f` in `target` is exactly the unedited stub that a private enrollment wrote."""
    from .eng import enroll

    try:
        with open(_fs(target / f.rel), "rb") as fh:
            old = fh.read(cap + 1)
    except OSError:
        return False
    return len(old) <= cap and enroll.is_private_stub(target, f.rel, old)


_ENG_STATE = {
    "new": "new",
    "stub": "replaces a stub",
    "unchanged": "unchanged",
    "differs": "differs->kept",
    "symlink": "symlink->kept",
    "dir": "folder-in-the-way",
    "blocked": "blocked",
}


def _print_engineering(say: _Reporter, projects: list[_EngProject], notes: list[str]) -> dict:
    for n in notes:
        say(f"  note: {n}")
    counts = {
        "eng_projects": 0,
        "eng_new": 0,
        "eng_unchanged": 0,
        "eng_conflicts": 0,
        "eng_skipped": 0,
        "eng_refused": 0,
    }
    if not projects:
        return counts
    say(
        f"  private plans (.claude/hr/, .claude/hr-eng.toml) of {len(projects)} work tree(s) of the old machine "
        "(a file that is already there is kept, its incoming copy goes to the review folder; an unedited stub that enrollment "
        "wrote is replaced, except .claude/hr-eng.toml, which is never written or replaced, also when none exists: "
        "it goes to the review folder):"
    )
    for p in projects:
        label = f"{_safe_text(p.name, 60)} [{p.slug}]"
        if p.target is None:
            say(f"    {label}: {p.problem}")
            counts["eng_refused" if p.refused else "eng_skipped"] += 1
            continue
        counts["eng_projects"] += 1
        n = {s: sum(1 for f in p.files if f.state == s) for s in ("new", "unchanged", "stub")}
        n["differs"] = len(p.files) - n["new"] - n["unchanged"] - n["stub"]
        counts["eng_new"] += n["new"]
        counts["eng_unchanged"] += n["unchanged"]
        counts["eng_conflicts"] += n["differs"]
        counts["eng_stubs"] = counts.get("eng_stubs", 0) + n["stub"]
        stubs = f"{n['stub']} replace a stub, " if n["stub"] else ""
        say(
            f"    {label} -> {_printable(p.target, 200)}: {n['new']} new, {stubs}{n['unchanged']} unchanged, {n['differs']} differ"
        )
        for f in sorted(p.files, key=lambda f: f.rel)[:40]:
            word = "new->review only" if f.rel == ENG_PATHS[0] and f.state == "new" else None
            say(f"      {word or _ENG_STATE.get(f.state, f.state):<19} {_printable(f.rel, 200)}")
        if len(p.files) > 40:
            say(f"      ... and {len(p.files) - 40} more")
    return counts


class _ChangedWhileImporting(Exception):
    """A stub that was about to be replaced is no longer what was checked: the replacement is called off."""


def _stub_sig(path: Path, cap: int) -> tuple[int, int, str] | None:
    """(size, mtime_ns, sha256) of the file at `path`, None when it cannot be read: what the stub looked like when checked."""
    try:
        with open(_fs(path), "rb") as fh:
            st = os.fstat(fh.fileno())
            data = fh.read(cap + 1)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns, hashlib.sha256(data).hexdigest()


def _stub_unchanged(path: Path, cap: int, sig: tuple[int, int, str]) -> None:
    if _stub_sig(path, cap) != sig:
        raise _ChangedWhileImporting(str(path))


def _copy_command(src: Path, dst: Path, *, compare: bool = False) -> str:
    """The shell command that copies `src` over `dst` (`cp` on POSIX, `copy` on Windows; with `compare` the command that
    shows how they differ: `diff`, `fc.exe`), '' when a path holds a character that cannot be quoted safely: the person then
    does it by hand. Only printable ASCII is allowed (PowerShell reads typographic quotes as quotes, and a terminal may
    show a look-alike letter); on Windows also not `$name`, `%VAR%` and backticks, which the shell expands in double quotes."""
    import shlex

    both = str(src) + str(dst)
    if not all(" " <= c <= "~" for c in both):
        return ""
    if paths.IS_WINDOWS:
        if any(c in both for c in '"$%`'):
            return ""
        return f'{"fc.exe" if compare else "copy"} "{src}" "{dst}"'  # PowerShell's `fc` is Format-Custom
    return f"{'diff' if compare else 'cp'} {shlex.quote(str(src))} {shlex.quote(str(dst))}"


def _save_incoming(review_root: Path, rel: str, data: bytes) -> Path:
    """Keep the copy of a file that was not restored below review_root/incoming/<rel>, never over one that is there."""
    _make_private_dirs(review_root)
    paths.make_private(review_root.parent, review_root)
    dest = review_root / "incoming" / rel
    n = 1
    while os.path.lexists(_fs(dest)):
        n += 1
        dest = review_root / "incoming" / f"{rel}.{n}"
    _atomic_write(dest, data, "600")
    return dest


def _apply_engineering(
    projects: list[_EngProject], review_root: Path, cap: int, say: _Reporter
) -> dict:
    """Write the new files of every work tree that has a target. For each one, in this order and fail closed (a refusal writes
    nothing for that work tree): git must find a work tree there, no destination may have a link or a path problem, git must
    confirm that the private paths are ignored (the exclude block is written first), and then only files that are absent are
    created (O_EXCL: one made since the plan is kept) and unedited enrollment stubs are replaced (atomically). Other files that
    exist keep their content; the incoming copy goes to the review folder."""
    from . import gitexclude
    from .eng import enroll, project

    res = {
        "eng_written": 0,
        "eng_replaced": 0,
        "eng_unchanged": 0,
        "eng_incoming": 0,
        "eng_failed": 0,
        "eng_skipped": 0,
        # (label, clone, need, how, partial) per clone that received plans; import_state pops it. need: "enrol" | "stub" |
        # "now" | "odd" (see _boundary_need); how: "cmd" (a copy command was printed) | "review" (the reviewed file is in
        # the review folder, no command) | "none" (the archive had no boundary file for this clone); partial: a file failed
        "eng_next": [],
    }
    for p in projects:
        label = f"{_safe_text(p.name, 60)} [{p.slug}]"
        if p.target is None:
            res["eng_failed" if p.refused else "eng_skipped"] += 1
            continue
        loc, why = gitexclude.locate(p.target)
        problem = "" if loc is not None else f"not a git work tree ({why})"
        states: dict[str, str] = {}
        for f in p.files:  # looked at again: it may have changed since the plan
            problem = problem or project.write_path_problem(p.target, f.rel) or ""
            if not problem:
                states[f.rel] = _eng_state(p.target, f, cap)
        if not problem and any(s in ("new", "stub") for s in states.values()):
            prep = gitexclude.prepare_private(p.target)
            problem = "" if prep.ok else prep.reason
        if problem:
            res["eng_failed"] += 1
            say(f"  REFUSED {label}: {_printable(problem, 200)}; nothing was written there")
            continue
        assert loc is not None
        wrote = partial = False
        how = "none"
        for f in p.files:
            st = states[f.rel]
            try:
                if st == "unchanged":
                    res["eng_unchanged"] += 1
                elif (
                    st == "new" and f.rel != ENG_PATHS[0]
                ):  # the boundary file is never written by an import
                    try:
                        _create_new(p.target / f.rel, f.data, "600")
                        res["eng_written"] += 1
                        wrote = True
                    except (
                        FileExistsError
                    ):  # made since the plan (a session, `eng handoff write`): kept
                        _save_incoming(review_root, f"engineering/{p.slug}/{f.rel}", f.data)
                        res["eng_incoming"] += 1
                elif (
                    st == "stub"
                    and (sig := _stub_sig(p.target / f.rel, cap)) is not None
                    and _eng_state(p.target, f, cap) == "stub"
                ):  # still unedited: looked at once more, and once more right before the replace
                    try:
                        _atomic_write(
                            p.target / f.rel,
                            f.data,
                            "600",
                            before_replace=lambda t=p.target / f.rel, s=sig: _stub_unchanged(
                                t, cap, s
                            ),
                        )
                        res["eng_replaced"] += 1
                        wrote = True
                    except _ChangedWhileImporting:
                        _save_incoming(review_root, f"engineering/{p.slug}/{f.rel}", f.data)
                        res["eng_incoming"] += 1
                        say(
                            f"  {label} {_printable(f.rel, 120)}: changed while importing: your file was kept, "
                            "the incoming copy is in the review folder"
                        )
                else:
                    dest = _save_incoming(review_root, f"engineering/{p.slug}/{f.rel}", f.data)
                    res["eng_incoming"] += 1
                    if f.rel == ENG_PATHS[0]:
                        how = "review"
                        local = p.target / f.rel
                        head = (
                            f"  {label} {f.rel} is the project's boundary file and is never written or replaced by an "
                            "import (allowed providers, denied tools, GitHub repository, budgets): read the incoming copy "
                            f"in the review folder ({_printable(dest, 400)})"
                        )
                        if st == "differs" and not _is_stub_file(p.target, f, cap):
                            cmp = _copy_command(dest, local, compare=True)
                            say(
                                f"{head}. Your file has local edits: compare: {cmp or 'by hand'}; merge what you want "
                                "by hand, it is never replaced automatically"
                            )
                        elif st in (
                            "new",
                            "differs",
                        ):  # no file here, or only the unedited enrollment stub
                            cmd = _copy_command(dest, local)
                            if cmd:
                                how = "cmd"
                            say(
                                head
                                + (
                                    f", then copy it with: {cmd}"
                                    if cmd
                                    else ", then copy it by hand (no command is printed for this path: it holds a "
                                    "character a shell could misread; the incoming copy is in the review folder)"
                                )
                            )
                        else:  # a folder, a link or a blocked path is in the way: no command can be right
                            say(
                                f"{head}. {_ENG_STATE.get(st, st)} at {local}: nothing was written, look at it by hand"
                            )
            except (OSError, MigrateError) as exc:
                res["eng_failed"] += 1
                partial = True
                say(
                    f"  FAILED {label} {_printable(f.rel, 120)}: {_printable(getattr(exc, 'strerror', None) or exc, 120)}"
                )
        if wrote or enroll.registry_has(
            p.target
        ):  # a clone that received nothing does not join the next export
            enroll.registry_add(p.target, loc.common_dir)
        if wrote:
            res["eng_next"].append((label, p.target, _boundary_need(p.target, cap), how, partial))
    return res


def _boundary_need(target: Path, cap: int) -> str:
    """Where a clone stands after the import wrote plans into it, by its boundary file (the import never writes it):
    `enrol` (no file: not enrolled), `stub` (only the unedited enrollment stub), `now` (the person's own file) or `odd`
    (a link, a folder, a device or a file that cannot be read: it is never opened, `eng recover` refuses it too)."""
    from .eng import enroll

    local = target / ENG_PATHS[0]
    try:
        st = os.lstat(_fs(local))
    except FileNotFoundError:
        return "enrol"
    except OSError:
        return "odd"
    if _is_reparse(st) or not _stat.S_ISREG(st.st_mode):
        return "odd"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:  # it was a regular file a moment ago: still checked on the open handle (a swap in between must not block)
        with os.fdopen(os.open(_fs(local), flags | getattr(os, "O_BINARY", 0)), "rb") as fh:
            if not _stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return "odd"
            old = fh.read(cap + 1)
    except OSError:
        return "odd"
    return (
        "stub" if len(old) <= cap and enroll.is_private_stub(target, ENG_PATHS[0], old) else "now"
    )


_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_COMMIT_ID_ANY_CASE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def _expected_commit(text: object) -> str:
    """`--expect-commit`: the FULL commit id (40 hex digits, 64 in a sha256 repository), lower-cased; '' when not given.

    A prefix is refused on purpose: anyone who can push to the repository can grind a commit whose id starts
    with the few digits a user copied (7 digits are 28 bits: minutes on one CPU) and push it between the plan
    and the apply. The comparison with the commit that was read is an equality of the whole id."""
    if text is None or text == "":
        return ""
    if not isinstance(text, str) or not _COMMIT_ID_ANY_CASE.fullmatch(
        text
    ):  # no blank or newline is tolerated around it
        raise MigrateError(
            "--expect-commit must be the FULL commit id (40 hex digits; 64 in a sha256 repository), not a prefix: "
            "copy the whole id that the plan printed "
            f"(got {_printable(text, 80)!r})"
        )
    return text.lower()


def _head_commit(repo: Path, backend: Backend) -> str:
    """The commit id the clone's HEAD is at: every file that is read, planned and applied comes from this one commit."""
    sha = _git(["rev-parse", "--verify", "HEAD^{commit}"], backend=backend, cwd=repo).text.strip()
    if not _COMMIT_ID.fullmatch(sha):
        raise MigrateError("cannot tell which commit of the repository was read: refusing")
    return sha


def import_state(opts: ImportOptions, cfg, backend: Backend | None = None, *, out=print) -> Report:
    """Restore the state in the private repository `opts.repo` on this machine. Without opts.apply: the plan only."""
    say = _Reporter(out)
    mc = _load_cfg(cfg)
    owner, name = _split_slug(parse_repo(opts.repo))
    slug = f"{owner}/{name}"
    allowed = _allowed_owners(mc, opts.allow_owners)
    maps = _parse_maps(opts.maps)
    expect = _expected_commit(opts.expect_commit)
    backend = backend if backend is not None else GhBackend()
    root = paths.claude_home()
    with _migrate_lock():
        login = _check_login(backend)
        _check_owner(owner, name, login, allowed, mc)
        info = backend.repo_info(owner, name)
        _check_info(info, slug, exporting=False)
        with _TempArea() as area:
            url = backend.remote_url(owner, name)
            refs, head = _ls_remote(url, backend, area.dir)
            if not refs:
                raise MigrateError(f"{slug} is empty: nothing to import")
            default = info.get("default_branch")
            branch = _pick_branch(refs, head, default if isinstance(default, str) else None)
            work = area.new_dir("w")
            _clone_shallow(url, work, branch, backend, area.dir)
            commit = _head_commit(work, backend)
            if expect and commit != expect:
                # the plan the user read was of another commit: whatever was pushed since is something they have not seen
                raise MigrateError(
                    f"the repository changed since the plan you saw: it is now at commit {commit[:12]}, not {_printable(expect[:12], 12)}: "
                    f"run the plan again (without --apply) and read it before you apply"
                )
            snap = read_snapshot(work, backend, mc)
            rules = _remap_rules(snap.source_home, maps)
            plan = _make_plan(snap, rules, root)
            eng, eng_notes = _plan_engineering(snap, opts.engineering_maps, mc.max_file_bytes)
            stamp = _utc_stamp()
            base = paths.state_dir() / "migrate"
            review_root = base / stamp
            n = 2
            while opts.apply and review_root.exists():
                review_root = base / f"{stamp}-{n}"
                n += 1
            pc = _print_plan(
                say,
                slug,
                snap,
                plan,
                root,
                review_root,
                mc,
                opts.apply,
                bool(opts.overwrite),
                commit,
            )
            counts = dict(pc)
            counts.update(_print_engineering(say, eng, eng_notes))
            if not opts.apply:
                say("  plan only: nothing was changed. Run again with --apply to restore.")
                say(
                    f"  to restore exactly this plan (it fails if the repository has changed since): "
                    f"--apply --expect-commit {commit}"
                )
                return Report(say.lines, True, counts, commit=commit)
            res = _apply(plan, root, review_root, bool(opts.overwrite), mc, say)
            counts.update(res)
            eres = _apply_engineering(eng, review_root, mc.max_file_bytes, say)
            eng_next = eres.pop(
                "eng_next"
            )  # a list, not a count: it stays out of the Report counts
            counts.update(eres)
    ok = counts.get("failed", 0) == 0 and eres["eng_failed"] == 0
    say(
        f"done: {res['restored']} restored, {res['replaced']} replaced, {res['unchanged']} unchanged, "
        f"{res['incoming']} kept as incoming copies, {res['review_copies']} review-only copies, {res['failed']} failed"
    )
    if eng:
        say(
            f"  private plans: {eres['eng_written']} restored, {eres['eng_replaced']} replaced a stub, {eres['eng_unchanged']} unchanged, "
            f"{eres['eng_incoming']} kept your file (the incoming copy is in the review folder), "
            f"{eres['eng_skipped']} work tree(s) without a local clone, {eres['eng_failed']} failed"
        )
        for (
            lab,
            clone,
            need,
            how,
            partial,
        ) in eng_next:  # per clone: the enrol step (if any) comes before its recover step
            where = f"  {lab} in {_printable(clone, 200)}: "
            copy = {
                "cmd": "copy the reviewed file (the command printed above)",
                "review": "copy the reviewed file by hand from the review folder",
            }.get(how, "")
            enrol = "run `claude-hr-ctl eng enroll --private --apply` there"
            part = (
                "; a file of this clone failed (see FAILED above): look at it first, the restore is partial"
                if partial
                else ""
            )
            if need == "enrol":
                say(
                    where
                    + f"not enrolled (an import never writes .claude/hr-eng.toml): {copy + ' or ' if copy else ''}{enrol}, "
                    "then `claude-hr-ctl eng recover`" + part
                )
            elif need == "stub":
                say(
                    where
                    + "only the enrollment stub is there: "
                    + (f"{copy} first, then " if copy else "")
                    + "run `claude-hr-ctl eng recover`"
                    + (" there" if not copy else "")
                    + part
                )
            elif need == "odd":
                say(
                    where
                    + ".claude/hr-eng.toml: inspect it by hand (it is a link, a folder or not readable), then enrol "
                    "(`claude-hr-ctl eng enroll --private --apply`), then `claude-hr-ctl eng recover`"
                    + part
                )
            else:
                say(where + "run `claude-hr-ctl eng recover` there now" + part)
        if eng_next:
            say(
                "  to pick up a restored work tree: `claude-hr-ctl eng recover` in that clone (a new session rebuilds "
                "the ledger from the restored state.json by itself only while the ledger has no work items yet), then "
                "`claude-hr-ctl eng status`"
            )
    say(f"  applied from commit {commit} of {slug}")
    rdir = ""
    if res["review_copies"] or res["incoming"] or res["replaced"] or eres["eng_incoming"]:
        rdir = str(review_root)
        say(f"  review folder: {rdir}")
        if res["incoming"] or eres["eng_incoming"]:
            say(
                "    incoming/  the files that differed from yours (compare, then copy what you want)"
            )
        if res["replaced"]:
            say(
                "    replaced/  your old copies of the files --overwrite replaced "
                "(replaced-links/: where a replaced symbolic link pointed)"
            )
    say("Next steps:")
    say(
        "  1. claude-hr-ctl setup            (settings, launchers, plugins; it manages settings.json)"
    )
    say("  2. log in: `claude` (Claude Code) and `gh auth login`")
    say("  3. re-add your MCP servers (see above) and reinstall plugins with `claude plugin ...`")
    say(
        "  4. clone the repositories listed in the review copy of REPOS.md; branches that existed only on the old machine are lost unless pushed"
    )
    say(
        f"  5. when you are finished, delete the temporary repository yourself: gh repo delete {slug}   (claude-migrate never deletes it)"
    )
    return Report(say.lines, ok, counts, rdir, commit)


# ------------------------------------------------------------------------------------------------------ command line
def _console_out(line: str) -> None:
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        print(line.encode(enc, "backslashreplace").decode(enc, "replace"), flush=True)
    except (OSError, ValueError):
        pass


def _run_command(fn) -> int:
    try:
        report = fn()
    except MigrateError as exc:
        print(f"migrate: {_printable(exc, 600)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("migrate: interrupted (temporary folders are removed)", file=sys.stderr)
        return 130
    except OSError as exc:
        print(f"migrate: failed: {_printable(exc.strerror or exc, 300)}", file=sys.stderr)
        return 1
    return 0 if report.ok else 1


def _opt_list(args, *names: str) -> tuple:
    for n in names:
        v = getattr(args, n, None)
        if v:
            return tuple(v)
    return ()


def cmd_export(args, cfg) -> int:
    opts = ExportOptions(
        repo=args.repo,
        dry_run=bool(getattr(args, "dry_run", False)),
        yes=bool(getattr(args, "yes", False)),
        allow_owners=_opt_list(args, "allow_owner", "allow_owners"),
        include_files=_opt_list(args, "include_file", "include_files"),
        no_engineering=bool(getattr(args, "no_engineering", False)),
    )
    return _run_command(lambda: export_state(opts, cfg, out=_console_out))


def cmd_import(args, cfg) -> int:
    opts = ImportOptions(
        repo=args.repo,
        apply=bool(getattr(args, "apply", False)),
        overwrite=bool(getattr(args, "overwrite", False)),
        maps=_opt_list(args, "map", "maps"),
        allow_owners=_opt_list(args, "allow_owner", "allow_owners"),
        expect_commit=str(getattr(args, "expect_commit", "") or ""),
        engineering_maps=_opt_list(args, "engineering_map", "engineering_maps"),
    )
    return _run_command(lambda: import_state(opts, cfg, out=_console_out))


def register_parser(parser: argparse.ArgumentParser) -> None:
    """Add the `export` and `import` sub-commands to the `migrate` parser."""
    sub = parser.add_subparsers(dest="migrate_cmd", required=True, metavar="{export,import}")
    e = sub.add_parser(
        "export",
        help="write this machine's Claude text state into a private GitHub repository",
        description="Write the Claude text state of this machine into the PRIVATE, empty (or earlier claude-migrate) repository OWNER/NAME.",
    )
    e.add_argument(
        "repo",
        metavar="OWNER/NAME",
        help="the temporary private repository (also https://github.com/OWNER/NAME or git@github.com:OWNER/NAME.git)",
    )
    e.add_argument(
        "--dry-run", action="store_true", help="collect, scan and print the summary; push nothing"
    )
    e.add_argument(
        "--yes",
        action="store_true",
        help="push without asking (needed when stdin is not a terminal)",
    )
    e.add_argument(
        "--allow-owner",
        action="append",
        default=[],
        metavar="OWNER",
        help="another GitHub account that may own the repository (repeatable)",
    )
    e.add_argument(
        "--include-file",
        action="append",
        default=[],
        metavar="PATH",
        help="one more file under the home folder to collect (repeatable)",
    )
    e.add_argument(
        "--no-engineering",
        action="store_true",
        help="leave out the private plans (.claude/hr/) of the work trees claude-hr enrolled privately on this machine",
    )
    e.set_defaults(fn=cmd_export)
    i = sub.add_parser(
        "import",
        help="restore the state from a private GitHub repository on this machine",
        description="Show the plan to restore the state in OWNER/NAME on this machine; with --apply, restore it.",
    )
    i.add_argument(
        "repo", metavar="OWNER/NAME", help="the private repository that `migrate export` wrote"
    )
    i.add_argument(
        "--apply", action="store_true", help="do it (without this flag only the plan is printed)"
    )
    i.add_argument(
        "--expect-commit",
        metavar="SHA",
        default="",
        help="refuse unless the repository is at this commit: the FULL id (40 hex digits) that the plan prints, not a prefix; "
        "give it with --apply, so that only the plan you read is applied",
    )
    i.add_argument(
        "--overwrite",
        action="store_true",
        help="replace a file that differs (the old copy is kept in the review folder)",
    )
    i.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="project folders under the absolute path OLD are named after NEW (repeatable)",
    )
    i.add_argument(
        "--engineering-map",
        action="append",
        default=[],
        metavar="SLUG=PATH",
        help="put the private plans with this slug (the plan prints it) into the git work tree PATH, when no registered "
        "clone has the same origin (repeatable)",
    )
    i.add_argument(
        "--allow-owner",
        action="append",
        default=[],
        metavar="OWNER",
        help="another GitHub account that may own the repository (repeatable)",
    )
    i.set_defaults(fn=cmd_import)
