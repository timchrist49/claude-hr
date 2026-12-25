"""The GitHub side of `eng sync`: a small protocol, a deterministic in-memory fake, and the real thing through `gh`.

`Remote` is everything reconciliation needs from a repository host: find, create, read and update issues and pull
requests, and read the checks of a commit. Any method may raise `Offline` (try again later), `Conflict` (the record
changed since it was read: the remote's current body and etag travel with it) or `RemoteError` (anything else, with
the HTTP status and a short fixed message, never the host's own text).

* `FixtureRemote` is a fake GitHub repository for tests and the offline exercise: deterministic numbering and etags,
  optional JSON-file persistence so two processes or two clones share one "GitHub", a switch for offline, a simulated
  lost response (the write is stored, the client sees `Offline`), human edits, checks per commit and merging. The
  counters `creates` and `updates` count client writes, so a test can assert that nothing was written twice.
  Limits: no locking between processes (each call loads, changes and saves the file), no search index lag.
* `GhRemote` talks to GitHub through `gh api` with argv lists only. The runner (claude_hr.procutil.run by default) is
  injected so tests never start `gh`. Request bodies travel on stdin as JSON (`--input -`), never in argv; no token is
  ever put into argv, a log or an error; the repository name is validated before it is used in a path. GitHub does not
  honour `If-Match` on issue and pull request updates, so `expect_etag` is checked by reading the record right before
  the write: a narrow race window remains (a live item, docs/ENGINEERING.md section 11). Every call names
  `--hostname github.com` and drops GH_HOST, GH_REPO and the enterprise tokens from gh's environment.

Both adopt a record found by marker or head branch only when a maintainer opened it (author_association OWNER, MEMBER or
COLLABORATOR, or the account gh is logged in as, read once with `gh api user`); the numbers of other matches are left in
`untrusted` for the caller to report. Limits: with a GitHub App token, which has no user, only author_association counts.

Public entry points: `Remote`, `RemoteIssue`, `RemotePR`, `RemoteCheck`, `Offline`, `Conflict`, `RemoteError`,
`FixtureRemote`, `GhRemote`, `valid_repo`.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

ISSUE_STATES = ("open", "closed")
PR_STATES = ("open", "closed", "merged")
CHECK_STATES = ("queued", "in_progress", "success", "failure", "cancelled", "skipped", "neutral")

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
# A branch name we are willing to put into a query: git's own rules are wider, but nothing here needs more.
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}\Z")
_SHA = re.compile(r"[0-9a-fA-F]{7,64}\Z")
_LABEL = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._:-]{0,49}\Z"
)  # a label GitHub accepts (at most 50 characters), nothing odd
_LABEL_PAGES = 100  # pages of 100 read from the label lookup (10 000 records of ours; every one carries the marker)
# Who may have opened a record that find_issue / find_pr adopts: GitHub's author_association for a maintainer. Anyone can
# open an issue that carries a guessable marker; such a record is listed in `untrusted` and never returned.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Variables that would send gh (and the token) to another host or repository than the bound one.
_GH_REDIRECT_ENV = ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
GH_HOSTNAME = "github.com"


class Offline(Exception):
    """The host could not be reached (or answered with a transient failure): queue the operation and retry later.
    `status` is the HTTP status of a transient answer (429, 5xx), 0 when nothing came back (timeout, no network)."""

    def __init__(self, message: str = "GitHub could not be reached", status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class Conflict(Exception):
    """The record changed since it was read. `body` and `etag` are the remote's current ones ("" when unknown)."""

    def __init__(
        self,
        message: str = "the record changed since it was read",
        *,
        body: str = "",
        etag: str = "",
    ):
        super().__init__(message)
        self.body = body
        self.etag = etag


class RemoteError(Exception):
    """Any other failure. The message is fixed and short; the host's own output is never included."""

    def __init__(self, status: int, message: str = "GitHub request failed") -> None:
        super().__init__(f"{message} (HTTP {status})" if status else message)
        self.status = status


def valid_repo(repo: str) -> bool:
    """`OWNER/NAME` with GitHub's characters only, and neither part made of dots (a path segment like `..`)."""
    if not isinstance(repo, str) or not _REPO.match(repo):
        return False
    return all(part.strip(".") for part in repo.split("/"))


@dataclass
class RemoteIssue:
    number: int
    title: str
    body: str
    etag: str
    state: str = "open"
    url: str = ""
    labels: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["labels"] = list(self.labels)
        return out


@dataclass
class RemotePR:
    number: int
    title: str
    body: str
    etag: str
    state: str = "open"  # open, closed or merged
    draft: bool = False
    head: str = ""
    base: str = ""
    url: str = ""
    head_sha: str = ""
    merged: bool = False
    merge_sha: str = (
        ""  # the commit a merged pull request produced on its base ("" when open or not known)
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RemoteCheck:
    name: str
    state: str  # one of CHECK_STATES
    url: str = ""
    required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Remote(Protocol):
    """What reconciliation needs from a repository host. Every method may raise Offline."""

    repo: str

    def find_issue(self, marker: str, label: str = "") -> RemoteIssue | None:
        """The oldest issue a maintainer opened that holds `marker` (`label`: the record's own label, a second way to
        find it). Matches opened by anyone else are not returned: their numbers are left in the optional attribute
        `untrusted` (a list, reset by every find_issue / find_pr)."""
        ...

    def create_issue(self, title: str, body: str, labels: Iterable[str] = ()) -> RemoteIssue: ...

    def get_issue(self, number: int) -> RemoteIssue: ...

    def update_issue(self, number: int, body: str, *, expect_etag: str) -> RemoteIssue: ...

    def find_pr(self, head: str) -> RemotePR | None: ...

    def create_pr(
        self, title: str, body: str, head: str, base: str, draft: bool = True
    ) -> RemotePR: ...

    def get_pr(self, number: int) -> RemotePR: ...

    def update_pr(self, number: int, body: str, *, expect_etag: str) -> RemotePR: ...

    def checks(self, sha: str) -> list[RemoteCheck]: ...

    # Optional (read with getattr; absent or failing means "unknown"): required_checks(branch) -> list[str] | None,
    # deployment(sha) -> {"state", "ref", "url"} | None, release(tag) -> {"tag", "url", "draft"} | None; for the
    # work label: ensure_label(name) -> bool (it exists, or was made) and add_label(number, name).


def _need_repo(repo: str) -> str:
    if not valid_repo(repo):
        raise ValueError("repository must be OWNER/NAME (letters, digits, '.', '_' and '-')")
    return repo


# ---- FixtureRemote ---------------------------------------------------------------------------------------------------


def _empty_state(repo: str) -> dict[str, Any]:
    return {
        "schema": 1,
        "repo": repo,
        "next": 1,
        "issues": {},
        "prs": {},
        "checks": {},
        "creates": 0,
        "updates": 0,
    }


class FixtureRemote:
    """A deterministic fake GitHub repository (see the module docstring)."""

    def __init__(self, repo: str = "fixture/project", path: str | os.PathLike[str] | None = None):
        self.repo = _need_repo(repo)
        self._path = Path(path) if path is not None else None
        self._offline = False
        self._drop = 0
        self._interleave: list[Callable[[], None]] = []
        self._mem = _empty_state(repo)
        self.untrusted: list[int] = []  # records the last find_* passed over: opened by a stranger
        if self._path is not None and not self._path.exists():
            self._save(self._mem)

    # ---- persistence: every call reads the file first, so two handles see each other's writes
    def _load(self) -> dict[str, Any]:
        if self._path is None:
            return self._mem
        with open(self._path, encoding="utf-8") as handle:
            return json.load(handle)

    def _save(self, state: dict[str, Any]) -> None:
        if self._path is None:
            self._mem = state
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, sort_keys=True, indent=1)
            handle.write("\n")
        os.replace(tmp, self._path)

    # ---- test controls
    def set_offline(self, offline: bool) -> None:
        self._offline = bool(offline)

    def drop_next_response(self, count: int = 1) -> None:
        """The next `count` writes are stored by the 'server' but the client sees Offline (a lost response)."""
        self._drop += max(0, int(count))

    def interleave(self, action: Callable[[], None]) -> None:
        """Run `action` at the start of the next update (after the client read, before the etag check)."""
        self._interleave.append(action)

    def foreign_issue(
        self, title: str, body: str, *, author: str = "stranger", association: str = "NONE"
    ) -> RemoteIssue:
        """An issue someone else opened (not a client write: `creates` does not count it). Records the client makes
        carry no author and are a maintainer's, as are those whose `association` is in TRUSTED_ASSOCIATIONS."""
        state = self._load()
        number = state["next"]
        state["next"] = number + 1
        rec = {
            "number": number,
            "title": title,
            "body": body,
            "version": 1,
            "state": "open",
            "labels": [],
            "author": str(author),
            "association": str(association),
        }
        state["issues"][str(number)] = rec
        self._save(state)
        return self._issue(rec)

    @staticmethod
    def _trusted(rec: dict[str, Any]) -> bool:
        if "author" not in rec and "association" not in rec:
            return True  # written by this client
        return str(rec.get("association") or "") in TRUSTED_ASSOCIATIONS

    def human_edit_issue(self, number: int, body: str) -> RemoteIssue:
        state = self._load()
        rec = self._issue_rec(state, number)
        rec["body"] = body
        rec["version"] += 1
        self._save(state)
        return self._issue(rec)

    def human_edit_pr(self, number: int, body: str) -> RemotePR:
        state = self._load()
        rec = self._pr_rec(state, number)
        rec["body"] = body
        rec["version"] += 1
        self._save(state)
        return self._pr(rec)

    def set_checks(self, sha: str, checks: Iterable[RemoteCheck | dict[str, Any]]) -> None:
        rows = []
        for check in checks:
            row = check.to_dict() if isinstance(check, RemoteCheck) else dict(check)
            if row.get("state") not in CHECK_STATES:
                raise ValueError(f"check state must be one of {', '.join(CHECK_STATES)}")
            rows.append(
                {
                    "name": str(row["name"]),
                    "state": row["state"],
                    "url": str(row.get("url", "")),
                    "required": bool(row.get("required", False)),
                }
            )
        state = self._load()
        state["checks"][sha] = rows
        self._save(state)

    def set_head(self, number: int, sha: str) -> RemotePR:
        """A push to the PR's branch: its head commit changes."""
        state = self._load()
        rec = self._pr_rec(state, number)
        rec["head_sha"] = sha
        rec["version"] += 1
        self._save(state)
        return self._pr(rec)

    def merge_pr(self, number: int) -> RemotePR:
        state = self._load()
        rec = self._pr_rec(state, number)
        rec["state"] = "merged"
        rec["merged"] = True
        rec["merge_sha"] = f"{number:04d}" + "f" * 36
        rec["version"] += 1
        self._save(state)
        return self._pr(rec)

    @property
    def creates(self) -> int:
        return int(self._load()["creates"])

    @property
    def updates(self) -> int:
        return int(self._load()["updates"])

    def issues(self) -> list[RemoteIssue]:
        state = self._load()
        return [self._issue(state["issues"][k]) for k in sorted(state["issues"], key=int)]

    def prs(self) -> list[RemotePR]:
        state = self._load()
        return [self._pr(state["prs"][k]) for k in sorted(state["prs"], key=int)]

    # ---- helpers
    def _gate(self) -> None:
        if self._offline:
            raise Offline("fixture remote is offline")

    def _answer(self) -> None:
        """Called after a write was stored: a lost response turns success into Offline."""
        if self._drop:
            self._drop -= 1
            raise Offline("the response was lost")

    @staticmethod
    def _etag(number: int, version: int) -> str:
        return f'"fx-{number}-{version}"'

    def _issue_rec(self, state: dict[str, Any], number: int) -> dict[str, Any]:
        rec = state["issues"].get(str(int(number)))
        if rec is None:
            raise RemoteError(404, "not found")
        return rec

    def _pr_rec(self, state: dict[str, Any], number: int) -> dict[str, Any]:
        rec = state["prs"].get(str(int(number)))
        if rec is None:
            raise RemoteError(404, "not found")
        return rec

    def _issue(self, rec: dict[str, Any]) -> RemoteIssue:
        return RemoteIssue(
            number=rec["number"],
            title=rec["title"],
            body=rec["body"],
            etag=self._etag(rec["number"], rec["version"]),
            state=rec["state"],
            url=f"https://github.invalid/{self.repo}/issues/{rec['number']}",
            labels=tuple(rec["labels"]),
        )

    def _pr(self, rec: dict[str, Any]) -> RemotePR:
        return RemotePR(
            number=rec["number"],
            title=rec["title"],
            body=rec["body"],
            etag=self._etag(rec["number"], rec["version"]),
            state=rec["state"],
            draft=rec["draft"],
            head=rec["head"],
            base=rec["base"],
            url=f"https://github.invalid/{self.repo}/pull/{rec['number']}",
            head_sha=rec["head_sha"],
            merged=rec["merged"],
            merge_sha=rec.get("merge_sha", ""),
        )

    def _run_interleaved(self) -> None:
        while self._interleave:
            self._interleave.pop(0)()

    # ---- Remote
    def find_issue(self, marker: str, label: str = "") -> RemoteIssue | None:
        self._gate()
        self.untrusted = []
        state = self._load()
        for key in sorted(state["issues"], key=int):
            rec = state["issues"][key]
            if marker and marker in rec["body"]:
                if self._trusted(rec):
                    return self._issue(rec)
                self.untrusted.append(int(rec["number"]))
        return None

    def create_issue(self, title: str, body: str, labels: Iterable[str] = ()) -> RemoteIssue:
        self._gate()
        state = self._load()
        number = state["next"]
        state["next"] = number + 1
        rec = {
            "number": number,
            "title": title,
            "body": body,
            "version": 1,
            "state": "open",
            "labels": sorted({str(x) for x in labels}),
        }
        state["issues"][str(number)] = rec
        state["creates"] += 1
        self._save(state)
        self._answer()
        return self._issue(rec)

    def get_issue(self, number: int) -> RemoteIssue:
        self._gate()
        return self._issue(self._issue_rec(self._load(), number))

    def update_issue(self, number: int, body: str, *, expect_etag: str) -> RemoteIssue:
        self._gate()
        self._run_interleaved()
        state = self._load()
        rec = self._issue_rec(state, number)
        current = self._issue(rec)
        if current.etag != expect_etag:
            raise Conflict(body=current.body, etag=current.etag)
        rec["body"] = body
        rec["version"] += 1
        state["updates"] += 1
        self._save(state)
        self._answer()
        return self._issue(rec)

    def ensure_label(self, name: str, color: str = "5319e7", description: str = "") -> bool:
        self._gate()
        return True

    def add_label(self, number: int, name: str) -> None:
        self._gate()
        state = self._load()
        rec = self._issue_rec(state, number)
        rec["labels"] = sorted({*rec["labels"], str(name)})
        self._save(state)

    def find_pr(self, head: str) -> RemotePR | None:
        self._gate()
        self.untrusted = []
        state = self._load()
        found = [state["prs"][k] for k in sorted(state["prs"], key=int)]
        found = [rec for rec in found if rec["head"] == head]
        self.untrusted = [int(rec["number"]) for rec in found if not self._trusted(rec)]
        found = [rec for rec in found if self._trusted(rec)]
        if not found:
            return None
        open_ = [rec for rec in found if rec["state"] == "open"]
        return self._pr((open_ or found)[-1])

    def create_pr(
        self, title: str, body: str, head: str, base: str, draft: bool = True
    ) -> RemotePR:
        self._gate()
        state = self._load()
        if any(r["head"] == head and r["state"] == "open" for r in state["prs"].values()):
            raise RemoteError(422, "a pull request for this branch already exists")
        number = state["next"]
        state["next"] = number + 1
        rec = {
            "number": number,
            "title": title,
            "body": body,
            "version": 1,
            "state": "open",
            "draft": bool(draft),
            "head": head,
            "base": base,
            "head_sha": f"{number:04d}" + "0" * 36,
            "merged": False,
        }
        state["prs"][str(number)] = rec
        state["creates"] += 1
        self._save(state)
        self._answer()
        return self._pr(rec)

    def get_pr(self, number: int) -> RemotePR:
        self._gate()
        return self._pr(self._pr_rec(self._load(), number))

    def update_pr(self, number: int, body: str, *, expect_etag: str) -> RemotePR:
        self._gate()
        self._run_interleaved()
        state = self._load()
        rec = self._pr_rec(state, number)
        current = self._pr(rec)
        if current.etag != expect_etag:
            raise Conflict(body=current.body, etag=current.etag)
        rec["body"] = body
        rec["version"] += 1
        state["updates"] += 1
        self._save(state)
        self._answer()
        return self._pr(rec)

    def checks(self, sha: str) -> list[RemoteCheck]:
        self._gate()
        rows = self._load()["checks"].get(sha, [])
        return [RemoteCheck(r["name"], r["state"], r["url"], r["required"]) for r in rows]

    # ---- delivery (test controls and the optional reads of the Remote protocol)
    def _put(self, bucket: str, key: str, value: Any) -> None:
        state = self._load()
        state.setdefault(bucket, {})[key] = value
        self._save(state)

    def set_required(self, branch: str, names: Iterable[str] | None) -> None:
        """What the branch's protection requires (None: GitHub cannot say)."""
        self._put("required", branch, None if names is None else sorted({str(n) for n in names}))

    def set_deployment(
        self, sha: str, state: str, environment: str = "production", url: str = ""
    ) -> None:
        self._put("deployments", sha, {"state": state, "ref": environment, "url": url})

    def set_release(self, tag: str, url: str = "", draft: bool = False) -> None:
        self._put("releases", tag, {"tag": tag, "url": url, "draft": bool(draft)})

    def required_checks(self, branch: str = "") -> list[str] | None:
        self._gate()
        return self._load().get("required", {}).get(branch or "main")

    def deployment(self, sha: str) -> dict[str, str] | None:
        self._gate()
        return self._load().get("deployments", {}).get(sha)

    def release(self, tag: str) -> dict[str, Any] | None:
        self._gate()
        return self._load().get("releases", {}).get(tag)


# ---- GhRemote --------------------------------------------------------------------------------------------------------

_HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)|HTTP (\d{3}):")
# Phrases gh and Go's net stack print when the host is unreachable; matched on lowercased stderr.
_NETWORK = (
    "error connecting to",
    "dial tcp",
    "no such host",
    "could not resolve",
    "connection refused",
    "network is unreachable",
    "i/o timeout",
    "tls handshake timeout",
    "connection reset",
    "timeout after",
    "context deadline exceeded",
)
_CONCLUSION = {
    "success": "success",
    "failure": "failure",
    "cancelled": "cancelled",
    "skipped": "skipped",
    "neutral": "neutral",
    "timed_out": "failure",
    "action_required": "failure",
    "startup_failure": "failure",
    "stale": "neutral",
}
_STATUS_STATE = {
    "success": "success",
    "failure": "failure",
    "error": "failure",
    "pending": "in_progress",
}


def _gh_env() -> dict[str, str] | None:
    """The environment for gh: the caller's, without the variables that redirect it to another host or repository
    (GH_CONFIG_DIR stays: the user's login lives there). None when there is nothing to drop (gh inherits as is)."""
    if not any(name in os.environ for name in _GH_REDIRECT_ENV):
        return None
    drop = {name.upper() for name in _GH_REDIRECT_ENV}
    return {k: v for k, v in os.environ.items() if k.upper() not in drop}


def _content_etag(*parts: str) -> str:
    import hashlib

    return '"gh-' + hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:20] + '"'


class GhRemote:
    """GitHub through the `gh` CLI (see the module docstring). `required` names the checks branch protection requires:
    reading them from GitHub needs admin rights, so the project configuration supplies them."""

    # sync.check_binding refuses a write through the real GitHub when origin is missing or not a GitHub URL: the same
    # condition that makes `eng bind check` report BINDING_MISMATCH (the fixture does not set this)
    requires_origin = True

    def __init__(
        self,
        repo: str,
        *,
        runner: Callable[..., Any] | None = None,
        gh: str = "gh",
        timeout: float = 30.0,
        required: Iterable[str] = (),
        max_pages: int = 10,
    ) -> None:
        self.repo = _need_repo(repo)
        if runner is None:
            from .. import procutil

            runner = procutil.run
        self._run = runner
        self._gh = gh
        self._timeout = float(timeout)
        self._required = frozenset(str(x) for x in required)
        self._max_pages = max(1, int(max_pages))
        self._login: str | None = (
            None  # the account gh is logged in as, read once ("" when it cannot be read)
        )
        self.untrusted: list[int] = []  # records the last find_* passed over: opened by a stranger
        self._labels: dict[str, bool] = {}  # ensure_label: what GitHub said, once per run

    # ---- who opened a record
    def _own_login(self) -> str:
        if self._login is None:
            try:
                data = self._api("GET", "user")
            except RemoteError:
                data = None  # an app token has no user: only author_association can vouch then
            login = data.get("login") if isinstance(data, dict) else None
            self._login = login if isinstance(login, str) else ""
        return self._login

    def _trusted(self, row: dict[str, Any]) -> bool:
        if str(row.get("author_association") or "") in TRUSTED_ASSOCIATIONS:
            return True
        user = row.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or not login:
            return False
        own = self._own_login()
        return bool(own) and login.casefold() == own.casefold()

    # ---- transport
    def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        argv = [self._gh, "api", "-X", method, "-H", "Accept: application/vnd.github+json"]
        # The bound repository is on github.com: a stray GH_HOST must not send the request (and the token) elsewhere.
        argv += ["--hostname", GH_HOSTNAME, path]
        for key, value in (params or {}).items():
            argv += ["-f", f"{key}={value}"]  # -f is a raw string: no @file or type interpretation
        stdin = None
        if body is not None:
            argv += ["--input", "-"]
            stdin = json.dumps(body)
        extra: dict[str, Any] = {}
        env = _gh_env()
        if env is not None:
            extra["env"] = env
        proc = self._run(argv, timeout=self._timeout, input_text=stdin, **extra)
        rc = getattr(proc, "returncode", 1)
        if rc == 0:
            text = (getattr(proc, "stdout", "") or "").strip()
            if not text:
                return None
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                raise RemoteError(0, "GitHub returned a response that is not JSON") from None
        raise self._failure(rc, getattr(proc, "stderr", "") or "")

    @staticmethod
    def _failure(rc: int, stderr: str) -> Exception:
        if rc == 124:
            return Offline("GitHub did not answer in time")
        if rc == 127:
            return RemoteError(0, "gh was not found on PATH")
        match = _HTTP_STATUS.search(stderr)
        status = int(match.group(1) or match.group(2)) if match else 0
        if status in (409, 412):
            return Conflict("GitHub refused the write: the record changed")
        if status == 429 or 500 <= status <= 599:
            return Offline(f"GitHub is unavailable (HTTP {status})", status)
        if status:
            return RemoteError(status)
        low = stderr.lower()
        if any(word in low for word in _NETWORK):
            return Offline("GitHub could not be reached")
        return RemoteError(0)

    # ---- parsing
    @staticmethod
    def _issue(data: dict[str, Any]) -> RemoteIssue:
        body = data.get("body") or ""
        return RemoteIssue(
            number=int(data["number"]),
            title=str(data.get("title") or ""),
            body=body,
            etag=_content_etag(str(data.get("number")), body),
            state=str(data.get("state") or "open"),
            url=str(data.get("html_url") or ""),
            labels=tuple(
                str(lab.get("name") if isinstance(lab, dict) else lab)
                for lab in data.get("labels") or ()
            ),
        )

    @staticmethod
    def _pr(data: dict[str, Any]) -> RemotePR:
        body = data.get("body") or ""
        merged = bool(data.get("merged") or data.get("merged_at"))
        state = "merged" if merged else str(data.get("state") or "open")
        head = data.get("head") or {}
        base = data.get("base") or {}
        return RemotePR(
            number=int(data["number"]),
            title=str(data.get("title") or ""),
            body=body,
            etag=_content_etag(str(data.get("number")), body),
            state=state,
            draft=bool(data.get("draft")),
            head=str(head.get("ref") or ""),
            base=str(base.get("ref") or ""),
            url=str(data.get("html_url") or ""),
            head_sha=str(head.get("sha") or ""),
            merged=merged,
            merge_sha=str(data.get("merge_commit_sha") or "") if merged else "",
        )

    # ---- Remote
    def find_issue(self, marker: str, label: str = "") -> RemoteIssue | None:
        """The record holding `marker`, looked for in three ways so that it is found however many issues the repository
        has: the issues that carry `label` (the label every record gets when it is created: listed to the end, no index
        lag, so a retry right after a lost create response finds it), then the search API (finds a record made before the
        label existed in a huge repository, but is indexed with a delay), then the plain issue list, oldest first, at
        most `max_pages` pages of 100 (a repository of more than that many issues is only covered by the first two ways).
        A transport failure (nothing came back) stops the search; a refusal or an HTTP 429/5xx of the label lookup or of
        the search goes on to the next way, and so does the plain list, except that a failure after its first page is
        Offline (the write is queued and retried, never a second record made on a half-read list)."""
        self.untrusted = []
        if not marker:
            return None
        strangers: set[int] = set()

        def scan(rows: Any) -> RemoteIssue | None:
            for row in rows if isinstance(rows, list) else ():
                if isinstance(row, dict) and "pull_request" not in row:
                    if marker in (row.get("body") or ""):
                        if self._trusted(row):
                            return self._issue(row)
                        strangers.add(int(row["number"]))
            return None

        def finish(found: RemoteIssue | None) -> RemoteIssue | None:
            self.untrusted = sorted(strangers)
            return found

        def listing(extra: dict[str, str], pages: int) -> RemoteIssue | None:
            for page in range(1, pages + 1):
                try:
                    rows = self._api(
                        "GET",
                        f"repos/{self.repo}/issues",
                        params={
                            "state": "all",
                            "per_page": "100",
                            "page": str(page),
                            "sort": "created",
                            "direction": "asc",
                            **extra,
                        },
                    )
                except (RemoteError, Offline) as exc:
                    if isinstance(exc, Offline) and not exc.status:
                        raise  # nothing came back: stop, the write is queued
                    if extra:
                        return None  # the label lookup is a shortcut: the next way follows
                    if page == 1 or isinstance(exc, Offline):
                        raise
                    raise Offline("the issue list could not be read to the end") from None
                if not isinstance(rows, list):
                    return None
                found = scan(rows)
                if found is not None or len(rows) < 100:
                    return found
            return None

        if _LABEL.match(label or ""):
            found = listing({"labels": label}, _LABEL_PAGES)
            if found is not None:
                return finish(found)
        query = f'"{marker.replace(chr(34), " ")}" repo:{self.repo} in:body is:issue'
        try:
            data = self._api(
                "GET",
                "search/issues",
                params={"q": query, "sort": "created", "order": "asc", "per_page": "100"},
            )
        except (RemoteError, Offline) as exc:
            if isinstance(exc, Offline) and not exc.status:
                raise
            data = None  # search is rate limited (30 a minute) and may be unavailable: the other ways still work
        found = scan(data.get("items") if isinstance(data, dict) else None)
        if found is not None:
            return finish(found)
        return finish(listing({}, self._max_pages))

    def ensure_label(self, name: str, color: str = "5319e7", description: str = "") -> bool:
        """Make sure the repository has label `name` (once per run): True when it exists (created now, or `already_exists`),
        False when GitHub refused (no right to create labels: the record is then made without it). Offline is raised."""
        if not _LABEL.match(name or ""):
            return False
        ready = self._labels
        if name not in ready:
            body = {"name": name, "color": color, "description": description[:100]}
            try:
                self._api("POST", f"repos/{self.repo}/labels", body=body)
                ready[name] = True
            except Offline as exc:
                if not exc.status:
                    raise
                ready[name] = False
            except RemoteError as exc:
                ready[name] = (
                    exc.status == 422
                )  # 422 is `already_exists` (or an invalid name: then create_issue drops it)
        return ready[name]

    def add_label(self, number: int, name: str) -> None:
        """Put label `name` on issue `number` (an existing record that was made before the label existed)."""
        if _LABEL.match(name or ""):
            self._api(
                "POST", f"repos/{self.repo}/issues/{int(number)}/labels", body={"labels": [name]}
            )

    def create_issue(self, title: str, body: str, labels: Iterable[str] = ()) -> RemoteIssue:
        payload: dict[str, Any] = {"title": title, "body": body}
        names = [str(x) for x in labels]
        if names:
            payload["labels"] = names
        return self._issue(self._api("POST", f"repos/{self.repo}/issues", body=payload))

    def get_issue(self, number: int) -> RemoteIssue:
        return self._issue(self._api("GET", f"repos/{self.repo}/issues/{int(number)}"))

    def update_issue(self, number: int, body: str, *, expect_etag: str) -> RemoteIssue:
        current = self.get_issue(number)
        if current.etag != expect_etag:
            raise Conflict(body=current.body, etag=current.etag)
        data = self._api("PATCH", f"repos/{self.repo}/issues/{int(number)}", body={"body": body})
        return self._issue(data)

    def find_pr(self, head: str) -> RemotePR | None:
        if not _BRANCH.match(head or "") or ".." in head:
            raise ValueError("not a branch name this tool accepts")
        self.untrusted = []
        owner = self.repo.split("/", 1)[0]
        rows = self._api(
            "GET",
            f"repos/{self.repo}/pulls",
            params={"head": f"{owner}:{head}", "state": "all", "per_page": "100"},
        )
        if not isinstance(rows, list) or not rows:
            return None
        rows = [r for r in rows if isinstance(r, dict)]
        self.untrusted = sorted(int(r["number"]) for r in rows if not self._trusted(r))
        prs = sorted((self._pr(r) for r in rows if self._trusted(r)), key=lambda p: p.number)
        open_ = [p for p in prs if p.state == "open"]
        return (open_ or prs)[-1] if prs else None

    def create_pr(
        self, title: str, body: str, head: str, base: str, draft: bool = True
    ) -> RemotePR:
        for name in (head, base):
            if not _BRANCH.match(name or "") or ".." in name:
                raise ValueError("not a branch name this tool accepts")
        payload = {"title": title, "body": body, "head": head, "base": base, "draft": bool(draft)}
        return self._pr(self._api("POST", f"repos/{self.repo}/pulls", body=payload))

    def get_pr(self, number: int) -> RemotePR:
        return self._pr(self._api("GET", f"repos/{self.repo}/pulls/{int(number)}"))

    def update_pr(self, number: int, body: str, *, expect_etag: str) -> RemotePR:
        current = self.get_pr(number)
        if current.etag != expect_etag:
            raise Conflict(body=current.body, etag=current.etag)
        data = self._api("PATCH", f"repos/{self.repo}/pulls/{int(number)}", body={"body": body})
        return self._pr(data)

    def checks(self, sha: str) -> list[RemoteCheck]:
        if not _SHA.match(sha or ""):
            raise ValueError("not a commit id")
        found: dict[str, tuple[int, RemoteCheck]] = {}
        runs = self._api(
            "GET", f"repos/{self.repo}/commits/{sha}/check-runs", params={"per_page": "100"}
        )
        for row in (runs or {}).get("check_runs") or ():
            name = str(row.get("name") or "")
            if not name:
                continue
            status = row.get("status")
            if status == "completed":
                state = _CONCLUSION.get(str(row.get("conclusion")), "failure")
            elif status == "in_progress":
                state = "in_progress"
            else:
                state = "queued"
            rank = int(row.get("id") or 0)  # a re-run has a higher id: the latest attempt wins
            check = RemoteCheck(name, state, str(row.get("html_url") or ""), name in self._required)
            if name not in found or rank > found[name][0]:
                found[name] = (rank, check)
        status = self._api("GET", f"repos/{self.repo}/commits/{sha}/status")
        for row in (status or {}).get("statuses") or ():
            name = str(row.get("context") or "")
            if not name or name in found:
                continue  # statuses come newest first; a check run of the same name wins
            state = _STATUS_STATE.get(str(row.get("state")), "queued")
            check = RemoteCheck(
                name, state, str(row.get("target_url") or ""), name in self._required
            )
            found[name] = (0, check)
        return [found[name][1] for name in sorted(found)]

    # ---- protection, deployments and releases (optional reads; callers treat any failure as "unknown")
    def required_checks(self, branch: str = "") -> list[str] | None:
        """The check names the branch's protection or rulesets require (the default branch when `branch` is empty); None
        when GitHub could not say (no right to read protection, offline): never a guess."""
        if branch and (not _BRANCH.match(branch) or ".." in branch):
            raise ValueError("not a branch name this tool accepts")
        try:
            if not branch:
                repo = self._api("GET", f"repos/{self.repo}")
                branch = str(repo.get("default_branch") or "") if isinstance(repo, dict) else ""
                if not _BRANCH.match(branch) or ".." in branch:
                    return None
            names: set[str] = set()
            read = False
            try:
                prot = self._api(
                    "GET", f"repos/{self.repo}/branches/{branch}/protection/required_status_checks"
                )
            except RemoteError:
                prot = None  # not protected, or no right to read it
            if isinstance(prot, dict):
                read = True
                names.update(str(c) for c in prot.get("contexts") or () if c)
                names.update(
                    str(c["context"])
                    for c in prot.get("checks") or ()
                    if isinstance(c, dict) and c.get("context")
                )
            try:
                rules = self._api("GET", f"repos/{self.repo}/rules/branches/{branch}")
            except RemoteError:
                rules = None
            if isinstance(rules, list):
                read = True
                for rule in rules:
                    if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
                        params = rule.get("parameters")
                        for c in (params or {}).get("required_status_checks") or ():
                            if isinstance(c, dict) and c.get("context"):
                                names.add(str(c["context"]))
            return sorted(names) if read else None
        except (Offline, RemoteError):
            return None

    def deployment(self, sha: str) -> dict[str, str] | None:
        """The latest status of the newest deployment of commit `sha`: {"state", "ref" (the environment), "url"}."""
        if not _SHA.match(sha or ""):
            raise ValueError("not a commit id")
        rows = self._api(
            "GET", f"repos/{self.repo}/deployments", params={"sha": sha, "per_page": "10"}
        )
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        if not rows:
            return None
        newest = max(rows, key=lambda r: str(r.get("created_at") or ""))
        statuses = self._api(
            "GET",
            f"repos/{self.repo}/deployments/{int(newest['id'])}/statuses",
            params={"per_page": "1"},
        )
        last = statuses[0] if isinstance(statuses, list) and statuses else {}
        state = re.sub(r"[^a-z0-9_]", "", str(last.get("state") or "pending").lower()) or "pending"
        url = str(
            last.get("log_url") or last.get("environment_url") or last.get("target_url") or ""
        )
        return {"state": state, "ref": str(newest.get("environment") or ""), "url": url}

    def release(self, tag: str) -> dict[str, Any] | None:
        """The GitHub release made for `tag`, None when there is none (a tag alone is not a release)."""
        if not _BRANCH.match(tag or "") or ".." in tag:
            raise ValueError("not a tag name this tool accepts")
        try:
            data = self._api("GET", f"repos/{self.repo}/releases/tags/{tag}")
        except RemoteError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(data, dict):
            return None
        return {
            "tag": tag,
            "url": str(data.get("html_url") or ""),
            "draft": bool(data.get("draft")),
        }
