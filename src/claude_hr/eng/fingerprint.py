"""The content fingerprint of a work tree: what evidence is bound to (docs/ENGINEERING.md section 2).

The digest is sha256 over the sorted (path, mode, blob id) of every non-ignored path as it is in the WORK TREE: the index
blob id for an unmodified tracked file, `git hash-object` (batched through --stdin-paths, so clean filters and line-ending
rules apply exactly as `git add` would) for a modified or untracked file, the blob id of the link target for a symlink,
and a fixed marker for a nested repository. It contains no commit id, so staging or committing the same content leaves it
unchanged; any content, mode or path change, and any untracked file that .gitignore does not exclude, changes it. Paths
matching the ignore globs (the project's `[evidence] ignore`, by default the Markdown files and state.json of its handoff,
plans, lessons and decisions folders; see ignore_for) are left out so that writing the handoff never makes the evidence it describes stale. Git objects are never written.

Limits: a nested repository counts as one fixed marker whatever its content (a tracked submodule counts with the commit
its index entry records); a path containing a newline is hashed from its raw bytes (no clean filter); the compact manifest
keeps at most 2000 entries and the manifest value is the blob id only, so a change of mode alone is in the digest but not
in `changed_paths`. `snapshot` raises EngError (code "fingerprint-failed") when git cannot answer; hooks catch it.

Public entry points: DEFAULT_IGNORE, ignore_for, matches, glob_problem, Snapshot, snapshot, fingerprint, changed_paths.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import gitx
from .errors import EngError
from .project import DEFAULT_EVIDENCE_IGNORE, expand_ignore

# the default [evidence] ignore (project.DEFAULT_EVIDENCE_IGNORE: the handoff, plans, lessons and decisions folders),
# expanded: the Markdown files and state.json under each folder, never code or data
DEFAULT_IGNORE = expand_ignore(DEFAULT_EVIDENCE_IGNORE)
MANIFEST_CAP = 2000
CHANGED_CAP = 200
NESTED_MARKER = "nested-repo"
DELETED = "deleted"
_VERSION = b"claude-hr-fingerprint-1\n"


# A glob comes from a repository that may be hostile ([evidence] ignore, a recipe's `paths`): validation refuses more
# wildcards than any real pattern needs, and matching never backtracks exponentially (see _glob_matcher).
MAX_DOUBLE_STARS = 2
MAX_WILDCARDS = 8  # `*` and `?` characters together (`**` counts two)


def _glob_tokens(glob: str) -> list[tuple[str, str]]:
    """The glob as (kind, regex text) tokens: kind "star" ([^/]*), "dstar" (.*), "dslash" ((?:.*/)?), "one" (one
    character other than "/"), "cls" (a character class) or "lit" (one literal character)."""
    out: list[tuple[str, str]] = []
    i, n = 0, len(glob)
    while i < n:
        ch = glob[i]
        if glob.startswith("**/", i):
            out.append(("dslash", "(?:.*/)?"))
            i += 3
        elif glob.startswith("**", i):
            out.append(("dstar", ".*"))
            i += 2
        elif ch == "*":
            out.append(("star", "[^/]*"))
            i += 1
        elif ch == "?":
            out.append(("one", "[^/]"))
            i += 1
        elif ch == "[" and glob.find("]", i + 2) != -1:
            end = glob.find("]", i + 2)
            body = glob[i + 1 : end]
            negate = body[:1] in ("!", "^")
            body = body[1:] if negate else body
            cls = "".join("\\" + c if c in "\\^]" else c for c in body)
            out.append(("cls", ("[^/" if negate else "[") + cls + "]"))
            i = end + 1
        else:
            out.append(("lit", re.escape(ch)))
            i += 1
    return out


@lru_cache(maxsize=256)
def _glob_regex(glob: str) -> re.Pattern[str]:
    """Translate one posix glob: `**` crosses folders (`a/**` is the whole subtree, `**/x` any depth), `*` and `?` stay
    inside one component, `[...]` is a character class; everything else is literal (no regex surprises). Raises
    re.error for a class the regex engine refuses (`[z-a]`)."""
    return re.compile("".join(text for _, text in _glob_tokens(glob)), re.DOTALL)


def glob_problem(glob: str) -> str | None:
    """Why `glob` is refused as a configured pattern, None when it is fine: too many wildcards (more than
    MAX_DOUBLE_STARS `**`, more than MAX_WILDCARDS `*` and `?` together) or a character class that does not compile."""
    text = str(glob)
    if text.count("**") > MAX_DOUBLE_STARS:
        return f"{text!r} has more than {MAX_DOUBLE_STARS} '**'"
    if text.count("*") + text.count("?") > MAX_WILDCARDS:
        return f"{text!r} has more than {MAX_WILDCARDS} wildcards ('*' and '?')"
    try:
        _glob_regex(_norm(text))
    except re.error as exc:
        return f"{text!r} is not a valid glob ({exc})"
    return None


def _dp_match(tokens: list[tuple[str, str]], classes: list, s: str) -> bool:
    """Match without backtracking: O(len(tokens) * len(s)), whatever the pattern (same rules as _glob_regex)."""
    n = len(s)
    nxt = [False] * (n + 1)
    nxt[n] = True
    for index in range(len(tokens) - 1, -1, -1):
        kind, text = tokens[index]
        cur = [False] * (n + 1)
        if kind == "star":
            cur[n] = nxt[n]
            for j in range(n - 1, -1, -1):
                cur[j] = nxt[j] or (s[j] != "/" and cur[j + 1])
        elif kind == "dstar":
            cur[n] = nxt[n]
            for j in range(n - 1, -1, -1):
                cur[j] = nxt[j] or cur[j + 1]
        elif kind == "dslash":
            seen = False  # some k >= j with s[k] == "/" and the rest matching after it
            for j in range(n, -1, -1):
                if j < n and s[j] == "/" and nxt[j + 1]:
                    seen = True
                cur[j] = nxt[j] or seen
        else:
            cls = classes[index]
            for j in range(n):
                if not nxt[j + 1]:
                    continue
                ch = s[j]
                if kind == "one":
                    cur[j] = ch != "/"
                elif kind == "lit":
                    cur[j] = ch == cls
                else:
                    cur[j] = cls.fullmatch(ch) is not None
        nxt = cur
    return nxt[0]


@lru_cache(maxsize=256)
def _glob_matcher(glob: str):
    """A predicate for one glob. A pattern with at most two variable-length parts uses the compiled regex (at worst
    quadratic); one with more uses _dp_match, so `*a*a*a*a*b` against a long name cannot backtrack for minutes. A glob
    that does not compile matches nothing."""
    try:
        regex = _glob_regex(glob)
    except re.error:
        return lambda _s: False
    tokens = _glob_tokens(glob)
    if sum(1 for kind, _ in tokens if kind in ("star", "dstar", "dslash")) <= 2:
        return lambda s: regex.fullmatch(s) is not None
    # per token: the compiled class, or the literal character (re.escape of one character ends with that character)
    classes = [
        re.compile(text, re.DOTALL) if kind == "cls" else (text[-1] if kind == "lit" else None)
        for kind, text in tokens
    ]
    head, tail = _literal_ends(glob)
    return lambda s: s.startswith(head) and s.endswith(tail) and _dp_match(tokens, classes, s)


def _literal_ends(glob: str) -> tuple[str, str]:
    """The characters before the first wildcard and after the last one: a path without them cannot match, which a cheap
    test settles before the pattern is matched character by character (the same rule as verify.py)."""
    marks = [i for i, c in enumerate(glob) if c in "*?[]"]
    if not marks:
        return glob, ""
    first = marks[0]
    head, tail = glob[:first], glob[marks[-1] + 1 :]
    if glob.startswith("**", first):
        head = head.rstrip("/")  # `a/**/b` also matches `a/b`: the slash may be shared
    if glob[marks[-1]] == "*":
        tail = tail.lstrip("/")
    return head, tail


def _norm(path: str) -> str:
    text = path.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def matches(path: str, globs) -> bool:
    """True when the repo-relative posix `path` matches one of `globs` (whole path, not the basename). A glob that does
    not compile matches nothing."""
    target = _norm(path)
    for glob in globs or ():
        pattern = _norm(str(glob))
        if pattern and _glob_matcher(pattern)(target):
            return True
    return False


@dataclass
class Snapshot:
    digest: str
    head: str
    # the compact manifest: paths whose work-tree content differs from HEAD (modified, untracked, or "deleted")
    files: dict[str, str] = field(default_factory=dict)
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "digest": self.digest,
            "head": self.head,
            "files": dict(self.files),
            "truncated": self.truncated,
        }


def _git(top: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    rc, out, err = gitx.run_git(top, *args, timeout=120, input_bytes=input_bytes)
    if rc != 0:
        detail = gitx.decode_path(err).strip().splitlines()[:1]
        raise EngError(
            f"git {args[0]} failed while fingerprinting ({rc}: {' '.join(detail)[:200]})",
            code="fingerprint-failed",
        )
    return out


def _split_z(out: bytes) -> list[bytes]:
    return [part for part in out.split(b"\0") if part]


class _Hasher:
    """Blob ids computed in Python (for symlink targets and odd paths), in the repository's object format."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self._algo: str | None = None

    def algo(self) -> str:
        if self._algo is None:
            rc, out, _ = gitx.run_git(self.top, "rev-parse", "--show-object-format")
            name = out.decode("ascii", "replace").strip() if rc == 0 else ""
            self._algo = "sha256" if name == "sha256" else "sha1"
        return self._algo

    def blob(self, data: bytes) -> str:
        import hashlib

        h = hashlib.new(self.algo())
        h.update(b"blob %d\0" % len(data))
        h.update(data)
        return h.hexdigest()

    def blob_file(self, path: Path) -> str | None:
        """The blob id of a REGULAR file, streamed in 1 MB chunks (never the whole file in memory); None when it is gone,
        is not a regular file (a FIFO or device swapped in is never read: O_NONBLOCK and an fstat check), or changed
        size while it was read."""
        import hashlib

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            h = hashlib.new(self.algo())
            h.update(b"blob %d\0" % st.st_size)
            total = 0
            while total <= st.st_size:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                h.update(chunk)
            return h.hexdigest() if total == st.st_size else None
        except OSError:
            return None
        finally:
            os.close(fd)


def _filemode(top: Path) -> bool:
    rc, out, _ = gitx.run_git(top, "config", "--bool", "--get", "core.filemode")
    return not (rc == 0 and out.strip() == b"false")


def ignore_for(top: Path | str) -> tuple[str, ...]:
    """The ignore globs for the project at `top`: its `[evidence] ignore` (a folder `docs/handoff` means its Markdown files and
    its state.json: `docs/handoff/**/*.md`, `docs/handoff/state.json`) when `.claude/hr-eng.toml` exists and loads, else
    DEFAULT_IGNORE. Never raises: a broken file must not make every
    fingerprint fail, and the ledger, the checks and the hooks all call this so that they agree on one list."""
    try:
        config = Path(top) / ".claude" / "hr-eng.toml"
        if not config.is_file():
            return DEFAULT_IGNORE
        from .project import load_project

        project = load_project(Path(top))
        if project is None:
            return DEFAULT_IGNORE
        # a whole workflow folder means its Markdown files and state.json, never code or data (the folder is configurable)
        globs = expand_ignore(project.evidence_ignore)
        if any(glob_problem(g) for g in globs):
            return DEFAULT_IGNORE
        return globs
    except Exception:  # noqa: BLE001 - fail open to the documented default
        return DEFAULT_IGNORE


def snapshot(top: Path | str, ignore=None) -> Snapshot:
    """Fingerprint the work tree at `top` and list what differs from HEAD (see the module docstring). `ignore` None means
    the project's own list (ignore_for)."""
    import hashlib

    top = Path(top)
    ignore = tuple(ignore_for(top) if ignore is None else ignore)
    head = gitx.head(top)
    hasher = _Hasher(top)

    index: dict[str, tuple[str, str]] = {}
    unmerged: set[str] = set()
    # assume-unchanged (lower-case tag) and skip-worktree (S) entries: `ls-files -m` never lists them, so an edit to such
    # a file would leave the digest unchanged; they are always hashed from the work tree instead
    flagged: set[str] = set()
    skipped: set[str] = set()  # skip-worktree only
    for raw in _split_z(_git(top, "ls-files", "-s", "-v", "-z")):
        meta, _, name = raw.partition(b"\t")
        parts = meta.split()
        if len(parts) != 4:
            continue
        path = gitx.decode_path(name)
        if matches(path, ignore):
            continue
        tag = parts[0].decode("ascii", "replace")
        if tag.islower() or tag == "S":
            flagged.add(path)
        if tag in ("S", "s"):
            skipped.add(path)
        mode, blob, stage = (p.decode("ascii", "replace") for p in parts[1:])
        if stage != "0":
            unmerged.add(path)
            index.setdefault(path, (mode, blob))
        else:
            index[path] = (mode, blob)

    others: set[str] = set()
    nested: set[str] = set()
    for raw in _split_z(_git(top, "ls-files", "-z", "-m", "-o", "--exclude-standard")):
        path = gitx.decode_path(raw)
        if path.endswith("/"):
            path = path.rstrip("/")
            if not matches(path, ignore):
                nested.add(path)
            continue
        if not matches(path, ignore):
            others.add(path)
    others |= unmerged | flagged

    filemode: bool | None = None
    entries: dict[str, tuple[str, str]] = {}
    for path, (mode, blob) in index.items():
        if path not in others or mode == "160000":
            entries[path] = (mode, blob)
    to_hash: list[tuple[str, str]] = []
    for path in sorted(others):
        if index.get(path, ("", ""))[0] == "160000":
            continue
        full = top / path
        try:
            st = os.lstat(full)
        except OSError:
            if path in skipped and path not in unmerged:
                entries[path] = index[
                    path
                ]  # a sparse checkout leaves skip-worktree files out: the index blob counts
            continue  # deleted from the work tree: absent from the digest
        if stat.S_ISLNK(st.st_mode):
            target = os.fsencode(os.readlink(full))
            entries[path] = ("120000", hasher.blob(target))
        elif stat.S_ISDIR(st.st_mode):
            entries[path] = ("160000", NESTED_MARKER)
        elif stat.S_ISREG(st.st_mode):
            if filemode is None:
                filemode = _filemode(top)
            if filemode:
                mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
            else:
                kept = index.get(path, ("100644", ""))[0]
                mode = kept if kept in ("100644", "100755") else "100644"
            to_hash.append((path, mode))
        else:
            entries[path] = ("0", "special")
    for path in nested:
        entries[path] = ("160000", NESTED_MARKER)

    batch = [(p, m) for p, m in to_hash if "\n" not in p and "\r" not in p]
    odd = [(p, m) for p, m in to_hash if "\n" in p or "\r" in p]
    if batch:
        payload = b"".join(p.encode("utf-8", "surrogateescape") + b"\n" for p, _ in batch)
        rc, out, _ = gitx.run_git(top, "hash-object", "--stdin-paths", input_bytes=payload)
        ids = out.decode("ascii", "replace").split()
        if rc == 0 and len(ids) == len(batch):
            for (path, mode), blob in zip(batch, ids, strict=True):
                entries[path] = (mode, blob)
        else:
            odd.extend(batch)  # a file vanished mid-way or git refused: hash what is there now
    for path, mode in odd:
        blob = hasher.blob_file(top / path)
        if blob is not None:
            entries[path] = (mode, blob)

    digest = hashlib.sha256(_VERSION)
    for path in sorted(entries):
        mode, blob = entries[path]
        digest.update(path.encode("utf-8", "surrogateescape"))
        digest.update(b"\0" + mode.encode() + b"\0" + blob.encode() + b"\n")

    base: dict[str, tuple[str, str]] = {}
    if head:
        base = _tree(top, head, ignore)
    diff: dict[str, str] = {}
    for path, (mode, blob) in entries.items():
        if base.get(path) != (mode, blob):
            diff[path] = blob
    for path in base:
        if path not in entries:
            diff[path] = DELETED
    names = sorted(diff)
    return Snapshot(
        digest=digest.hexdigest(),
        head=head,
        files={p: diff[p] for p in names[:MANIFEST_CAP]},
        truncated=len(names) > MANIFEST_CAP,
    )


_COMMIT_ID = re.compile(r"[0-9a-f]{7,64}\Z")


def _tree(top: Path, commit: str, ignore=()) -> dict[str, tuple[str, str]]:
    # a head can come from an imported state.json: only a commit id reaches git (never an option such as --output=...)
    if not _COMMIT_ID.match(str(commit or "")):
        raise EngError(f"not a commit id: {str(commit)[:40]!r}", code="fingerprint-failed")
    out = _git(top, "ls-tree", "-r", "-z", "--full-tree", commit)
    result: dict[str, tuple[str, str]] = {}
    for raw in _split_z(out):
        meta, _, name = raw.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3:
            continue
        path = gitx.decode_path(name)
        if ignore and matches(path, ignore):
            continue
        result[path] = (parts[0].decode("ascii", "replace"), parts[2].decode("ascii", "replace"))
    return result


def fingerprint(top: Path | str, ignore=None) -> str:
    """Only the digest of `snapshot`."""
    return snapshot(top, ignore).digest


def changed_paths(
    old_head: str,
    old_files: dict[str, str],
    new_head: str,
    new_files: dict[str, str],
    top: Path | str | None = None,
    *,
    limit: int | None = CHANGED_CAP,
) -> list[str]:
    """Names (sorted, at most `limit`, default 200; None: all) of the paths whose content differs between two snapshots.

    A path is a candidate when its blob differs between the manifests, when it is in one manifest only, or (with `top`)
    when `git diff --name-only` lists it between two different heads. With `top` a path that is in one manifest only is
    compared with the other side's HEAD, so an edit that was committed unchanged since is not reported.
    """
    old_files = old_files or {}
    new_files = new_files or {}
    candidates: set[str] = set()
    for path in set(old_files) | set(new_files):
        if old_files.get(path) != new_files.get(path):
            candidates.add(path)
    if top is not None and old_head and new_head and old_head != new_head:
        candidates |= set(gitx.changed_between(top, old_head, new_head))
    if top is not None and candidates and (old_head or new_head):
        try:
            old_tree = _tree(Path(top), old_head) if old_head else {}
            new_tree = (
                old_tree
                if new_head == old_head
                else (_tree(Path(top), new_head) if new_head else {})
            )
        except EngError:
            old_tree = new_tree = None
        if old_tree is not None and new_tree is not None:
            kept = set()
            for path in candidates:
                before = old_files.get(path, old_tree.get(path, ("", DELETED))[1])
                after = new_files.get(path, new_tree.get(path, ("", DELETED))[1])
                if before != after:
                    kept.add(path)
            candidates = kept
    names = sorted(candidates)
    return names if limit is None else names[:limit]
