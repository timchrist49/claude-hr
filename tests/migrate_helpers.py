"""Helpers for tests/test_migrate.py: a fake machine (a home folder with a Claude profile in it), a fake GitHub backend whose
remotes are local bare git repositories, repositories built by hand (hostile ones included), a spy on the processes the code
under test starts, and fake secrets assembled from pieces.

Everything lives under tmp_path. The environment of a machine is set through a monkeypatch (HOME, USERPROFILE and the
claude-hr variables all point at the fake home, so even a `~` in a configuration value cannot reach the real profile), and
no helper starts `gh` or reaches the network: the only remote is a bare repository on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from eng_helpers import child_env, git, make_repo

from claude_hr import config, migrate

REPO = "alice/tmp-state"
LOGIN = "alice"
MARKER = "claude-migrate.json"

# ---- fake secrets: every one is assembled from pieces, so no token-shaped literal sits in a source file --------------------
FAKE_GH = "ghp_" + "A" * 36
FAKE_GH_B = "ghp_" + "B" * 36
FAKE_PASSWORD = "Winter" + "2024!"
FAKE_URL_PASSWORD = "S3cret" + "Pass"
FAKE_QUERY = "QUERY" + "SECRET" + "1234"
FAKE_PATH_ID = "PATH" + "SECRET" + "5566"
FAKE_ARG = "ARG" + "SECRET" + "98765"
FAKE_ENV = "env" + "-value-" + "7431"
FAKE_HEADER = "hdr" + "-value-" + "8842"
FAKE_CRON_PASSWORD = "Hunter2" + "Hunter2"
FAKE_OAUTH_EMAIL = "someone" + "@example.invalid"
FAKE_USER_ID = "user-id-" + "0f3a9c"
ALL_FAKES = (
    FAKE_GH,
    FAKE_GH_B,
    FAKE_PASSWORD,
    FAKE_URL_PASSWORD,
    FAKE_QUERY,
    FAKE_PATH_ID,
    FAKE_ARG,
    FAKE_ENV,
    FAKE_HEADER,
    FAKE_CRON_PASSWORD,
    FAKE_OAUTH_EMAIL,
    FAKE_USER_ID,
)


def enc(path: str | Path) -> str:
    """Claude Code's folder name for a project path, written out on its own so a bug in migrate.project_dir_name shows."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def abs_path(*parts: str) -> str:
    """An absolute path that is valid on this platform and is not under any real folder of the machine."""
    root = "C:\\" if os.name == "nt" else "/"
    return str(Path(root, *parts))


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_dir_link(link: Path, target: Path) -> bool:
    """`link` becomes a link to the folder `target`: a symbolic link, or on Windows (where a plain account may not make one) a
    junction. False when neither could be made (the test then skips)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        return made.returncode == 0 and link.exists()
    return False


# ---- git on disk ----------------------------------------------------------------------------------------------------------
def git_bytes(*args: str, input: bytes | None = None, check: bool = True) -> bytes:
    run = subprocess.run(
        ["git", *args],
        capture_output=True,
        input=input,
        env=child_env(),
        stdin=None if input is not None else subprocess.DEVNULL,
    )
    if check and run.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({run.returncode}): {run.stderr.decode('utf-8', 'replace')}"
        )
    return run.stdout


def make_bare(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git_bytes("init", "-q", "--bare", "-b", branch, str(path))
    return path


def bare_refs(bare: Path) -> dict[str, str]:
    out = git_bytes("-C", str(bare), "for-each-ref", "--format=%(refname) %(objectname)").decode()
    return dict(line.split(" ") for line in out.splitlines() if line)


class Link(str):
    """A symbolic link in a hand-built tree (git mode 120000); the text is the link target."""


class Exec(bytes):
    """A file with the executable bit in a hand-built tree (git mode 100755)."""


def _write_object(bare: Path, kind: bytes, body: bytes) -> str:
    """Write one loose object into the bare repository without starting git (a hand-built repository has dozens of them)."""
    raw = kind + b" " + str(len(body)).encode() + b"\0" + body
    sha = hashlib.sha1(raw).hexdigest()  # noqa: S324  git's own object name, not a security measure
    target = bare / "objects" / sha[:2] / sha[2:]
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(zlib.compress(raw))
        os.replace(tmp, target)
    return sha


def _tree(bare: Path, node: dict) -> str:
    """Write the tree object for `node` (name -> dict | bytes | str | Exec | Link) and everything below it; return its name."""
    records = []
    for name, child in node.items():
        if isinstance(child, dict):
            mode, sha = b"40000", _tree(bare, child)
        elif isinstance(child, Link):
            mode, sha = b"120000", _write_object(bare, b"blob", child.encode())
        elif isinstance(child, Exec):
            mode, sha = b"100755", _write_object(bare, b"blob", bytes(child))
        else:
            data = child.encode() if isinstance(child, str) else bytes(child)
            mode, sha = b"100644", _write_object(bare, b"blob", data)
        records.append((name.encode("utf-8"), isinstance(child, dict), mode, sha))
    # git orders the entries of a tree by name, a folder as if its name ended in "/"
    records.sort(key=lambda r: r[0] + (b"/" if r[1] else b""))
    body = b"".join(
        mode + b" " + name + b"\0" + bytes.fromhex(sha) for name, _is_tree, mode, sha in records
    )
    return _write_object(bare, b"tree", body)


def push_tree(bare: Path, entries: dict, *, branch: str = "main", message: str = "state") -> str:
    """Commit exactly `entries` (path -> bytes | str | Exec | Link) as the new tip of `branch` of the bare repository, written
    straight into its object store: no work tree, no path checks, no line-ending rules. A path may contain `..` or a drive
    letter: that is the point of building hostile repositories this way."""
    root: dict = {}
    for path, value in entries.items():
        node = root
        *parents, leaf = path.split("/")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    tree = _tree(bare, root)
    parent = bare_refs(bare).get(f"refs/heads/{branch}")
    who = "Fixture <fixture@example.invalid> 1700000000 +0000"
    lines = [
        f"tree {tree}",
        *([f"parent {parent}"] if parent else []),
        f"author {who}",
        f"committer {who}",
        "",
        message,
        "",
    ]
    commit = _write_object(bare, b"commit", "\n".join(lines).encode())
    ref = bare / "refs" / "heads" / branch
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(commit + "\n", encoding="ascii")
    return commit


@dataclass
class RemoteTree:
    files: dict[str, bytes] = field(default_factory=dict)
    modes: dict[str, str] = field(
        default_factory=dict
    )  # "644", "755" or "120000" (a symbolic link)


def remote_tree(bare: Path, ref: str = "HEAD") -> RemoteTree:
    """What the bare repository holds at `ref`, byte for byte (no checkout, so no line-ending or attribute rules apply)."""
    if subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        env=child_env(),
    ).returncode:
        return RemoteTree()
    listing = git_bytes("-C", str(bare), "ls-tree", "-r", "-z", ref)
    found = []
    for record in listing.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, _kind, sha = meta.decode().split(" ")
            found.append((path.decode("utf-8"), mode[-3:] if mode != "120000" else mode, sha))
    tree = RemoteTree()
    if not found:
        return tree
    blob = git_bytes(
        "-C",
        str(bare),
        "cat-file",
        "--batch",
        input="".join(f"{sha}\n" for _, _, sha in found).encode(),
    )
    pos = 0
    for path, mode, _sha in found:
        newline = blob.index(b"\n", pos)
        size = int(blob[pos:newline].split()[2])
        tree.files[path] = blob[newline + 1 : newline + 1 + size]
        tree.modes[path] = mode
        pos = newline + 1 + size + 1
    return tree


def remote_log(bare: Path, ref: str = "HEAD") -> list[dict]:
    out = git_bytes(
        "-C", str(bare), "log", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s", ref, check=False
    ).decode()
    keys = ("sha", "author", "author_email", "committer", "committer_email", "subject")
    return [dict(zip(keys, line.split("\x1f"), strict=False)) for line in out.splitlines() if line]


def changed_paths(bare: Path, old: str, new: str) -> set[str]:
    out = git_bytes("-C", str(bare), "diff-tree", "-r", "--name-only", "-z", old, new).decode(
        "utf-8"
    )
    return {p for p in out.split("\0") if p}


# ---- the fake GitHub ------------------------------------------------------------------------------------------------------
DROP = object()  # in set_info: remove the field


class FakeBackend(migrate.Backend):
    """The seam of claude_hr.migrate: a GitHub that is a folder of bare repositories. Settable login and repository facts."""

    def __init__(self, remotes_dir: Path, login: str | None = LOGIN):
        self.remotes_dir = Path(remotes_dir)
        self.login_name = login
        self.infos: dict[tuple[str, str], dict] = {}
        self.bares: dict[tuple[str, str], Path] = {}
        self.calls: list[tuple] = []
        self.extra_git_config: list[str] = []
        self._made = 0

    @staticmethod
    def _key(owner: str, name: str) -> tuple[str, str]:
        return (owner.lower(), name.lower())

    def add_repo(
        self,
        full: str,
        *,
        bare: Path | None = None,
        private: object = True,
        fork: object = False,
        archived: object = False,
        default_branch: str | None = "main",
        can_push: object = True,
    ) -> Path:
        owner, name = full.split("/")
        if bare is None:
            self._made += 1
            bare = make_bare(self.remotes_dir / f"r{self._made}.git", default_branch or "main")
        path = Path(bare)
        self.bares[self._key(owner, name)] = path
        self.infos[self._key(owner, name)] = {
            "private": private,
            "fork": fork,
            "archived": archived,
            "default_branch": default_branch,
            "can_push": can_push,
        }
        return path

    def set_info(self, full: str, **changes) -> None:
        info = self.infos[self._key(*full.split("/"))]
        for key, value in changes.items():
            if value is DROP:
                info.pop(key, None)
            else:
                info[key] = value

    def bare_of(self, full: str) -> Path:
        return self.bares[self._key(*full.split("/"))]

    def login(self) -> str:
        self.calls.append(("login",))
        if self.login_name is None:
            raise migrate.MigrateError("not logged in to GitHub (run: gh auth login)")
        return self.login_name

    def repo_info(self, owner: str, name: str) -> dict:
        self.calls.append(("repo_info", owner, name))
        key = self._key(owner, name)
        if key not in self.infos:
            raise migrate.MigrateError("not found or no access")
        return dict(self.infos[key])

    def remote_url(self, owner: str, name: str) -> str:
        self.calls.append(("remote_url", owner, name))
        return self.bares[self._key(owner, name)].as_uri()

    def git_config(self) -> list[str]:
        # the code under test allows no protocol but https (`protocol.allow=never`): this backend's remotes are folders on
        # disk, so it names the file protocol for ITSELF, and for nothing else
        return ["protocol.file.allow=always", *self.extra_git_config]


# ---- a spy on the processes the code under test starts ----------------------------------------------------------------------
@dataclass
class ProcCall:
    argv: list[str]
    env: dict | None
    stdin: object
    cwd: object

    @property
    def is_git(self) -> bool:
        return bool(self.argv) and Path(self.argv[0]).stem.lower() == "git"


@contextmanager
def spy_processes():
    """Record every child process started inside the block (they all go through Popen.__init__), and run them as usual."""
    calls: list[ProcCall] = []
    original = subprocess.Popen.__init__

    def init(self, args, *a, **k):
        argv = [args] if isinstance(args, (str, bytes)) else [os.fsdecode(x) for x in args]
        calls.append(ProcCall([str(x) for x in argv], k.get("env"), k.get("stdin"), k.get("cwd")))
        return original(self, args, *a, **k)

    subprocess.Popen.__init__ = init
    try:
        yield calls
    finally:
        subprocess.Popen.__init__ = original


# ---- a fake machine -------------------------------------------------------------------------------------------------------
def isolate_env(mp, home: Path, scratch: Path) -> None:
    """Point every location the code may read or write at `home` / `scratch`, on top of what conftest's sandbox does (which
    a module-scoped fixture runs before). `mp` is a pytest MonkeyPatch (the `monkeypatch` fixture, or one made by hand)."""
    scratch.mkdir(parents=True, exist_ok=True)
    gitconfig = scratch / "gitconfig"
    if not gitconfig.exists():
        gitconfig.write_text("", encoding="utf-8")
    for key in list(os.environ):
        if key.startswith(
            ("GH_", "GITHUB_", "ANTHROPIC_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
        ) or key in {
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_SYSTEM",
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_HR_SESSION",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
        }:
            mp.delenv(key, raising=False)
    mp.setenv("HOME", str(home))
    mp.setenv("USERPROFILE", str(home))
    mp.setenv("CLAUDE_HR_USER_HOME", str(home))
    mp.setenv("CLAUDE_HR_HOME", str(home / ".claude-hr"))
    mp.setenv("LOCALAPPDATA", str(scratch / "localappdata"))
    mp.setenv("APPDATA", str(scratch / "appdata"))
    mp.setenv("XDG_CACHE_HOME", str(scratch / "cache"))
    mp.setenv("XDG_CONFIG_HOME", str(scratch / "xdg-config"))
    mp.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
    mp.setenv("GIT_TERMINAL_PROMPT", "0")


DEFAULT_MIGRATE = {
    "allowed_owners": [],
    "deny_repos": [],
    "repo_scan_roots": ["~"],
    "repo_scan_depth": 6,
    "max_file_kb": 5120,
    "max_total_mb": 100,
    "extra_files": [],
}


class Machine:
    """One computer: `base/<user>` is its home, with ~/.claude and ~/.claude-hr below it as on a real machine."""

    def __init__(self, base: Path, user: str):
        self.base = Path(base)
        self.user = user
        self.home = self.base / user
        self.claude = self.home / ".claude"
        self.hr = self.home / ".claude-hr"
        self.state = self.hr / "state"
        self.migrate_dir = self.state / "migrate"
        self.home.mkdir(parents=True, exist_ok=True)
        # folders of Claude's project memory, named from the paths the projects had on this machine
        self.proj_app = enc(self.home / "work" / "app")
        self.old_root = abs_path("srv", "oldroot")
        self.proj_svc = enc(Path(self.old_root, "svc"))
        self.proj_other = enc(Path(abs_path("srv", "oldroot2"), "other"))

    def activate(self, mp) -> None:
        isolate_env(mp, self.home, self.base / "scratch")

    def write(self, rel: str, data: str | bytes = "", *, mode: int | None = None) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        if mode is not None and os.name != "nt":
            path.chmod(mode)
        return path

    def cfg(self, **migrate_keys) -> config.Config:
        """The configuration object `migrate` gets: the [migrate] section with its documented defaults, scanning this home."""
        data = dict(DEFAULT_MIGRATE, repo_scan_roots=[str(self.home)])
        data.update(migrate_keys)
        return config.Config({"migrate": data})

    def populate(self, *, full: bool = True) -> None:
        """Write a Claude profile. `full` adds everything the export must collect, everything it must not, and a git clone."""
        self.write(".claude/CLAUDE.md", "# My rules\nBe brief.\n")
        self.write(".claude/agents/reviewer.md", "---\nname: reviewer\n---\nReview carefully.\n")
        self.write(
            f".claude/projects/{self.proj_app}/memory/MEMORY.md",
            "- [note](note.md): a first note\n",
        )
        if not full:
            return
        w = self.write
        w(".claude/settings.json", '{"permissions": {"allow": ["Bash(git status)"]}}\n')
        w(".claude/keybindings.json", '{"bindings": []}\n')
        w(".claude/commands/ship.md", "Ship it.\n")
        w(".claude/skills/mine/SKILL.md", "---\nname: mine\n---\nMy skill.\n")
        w(".claude/skills/mine/run.sh", "#!/bin/sh\necho hi\n", mode=0o755)
        w(".claude/skills/mine/.gitattributes", "* text eol=crlf\n")
        w(".claude/skills/mine/notes/crlf.txt", b"line one\r\nline two\r\n")
        w(".claude/skills/my skill/SKILL.md", "---\nname: my-skill\n---\nA name with a space.\n")
        w(".claude/skills/synced/skip.md", "the account re-syncs this folder\n")
        w(".claude/skills/mine/node_modules/pkg/index.md", "dependency\n")
        w(".claude/skills/mine/__pycache__/cache.md", "cache\n")
        w(".claude/skills/mine/.git/config", "[core]\n")
        w(".claude/rules/style.md", "Keep it short.\n")
        w(".claude/output-styles/terse.md", "Terse.\n")
        w(".claude/hooks/pre.sh", "#!/bin/sh\nexit 0\n", mode=0o755)
        w(".claude/plans/plan.md", "# Plan\n- step one\n")
        w(".claude/agent-memory/a/notes.md", "agent notes\n")
        for name in (
            "installed_plugins.json",
            "known_marketplaces.json",
            "plugin-directory-bindings.json",
        ):
            w(f".claude/plugins/{name}", '{"version": 1}\n')
        w(".claude/plugins/cache/x/README.md", "a plugin cache is not collected\n")
        w(".claude/plugins/other.json", "{}\n")
        w(".claude/settings.local.json", "{}\n")
        memory = f".claude/projects/{self.proj_app}/memory"
        w(f"{memory}/caf\u00e9-notes.md", "naive caf\u00e9 \u2603\n")
        w(f"{memory}/sub/deep.md", "a nested memory file\n")
        w(f".claude/projects/{self.proj_svc}/memory/MEMORY.md", "- service notes\n")
        w(f".claude/projects/{self.proj_other}/memory/MEMORY.md", "- other notes\n")
        # what must never be collected
        w(
            f".claude/projects/{self.proj_app}/0123abcd.jsonl",
            '{"type": "user", "message": "a transcript"}\n',
        )
        w(f"{memory}/trace.jsonl", '{"event": "a transcript-like file in a memory folder"}\n')
        w(".claude/jobs/job1/state.md", "a background job's working folder\n")
        w(".claude/.credentials.json", json.dumps({"accessToken": FAKE_GH}))
        w(".claude/logs/run.log", "log line\n")
        w(".claude/history.jsonl", '{"display": "a prompt"}\n')
        # denied by name, in folders that are collected
        for name in (
            "deploy.pem",
            "server.key",
            "id_rsa",
            "id_ed25519.pub",
            ".env",
            ".env.local",
            "my-token.md",
            "secret-notes.md",
            "credentials.json",
            "hosts.yml",
            ".netrc",
            ".pgpass",
            ".npmrc",
            ".git-credentials",
            "keys.p12",
            "store.kdbx",
            "app.db",
            "session.log",
        ):
            w(f".claude/rules/{name}", "harmless text\n")
        # folders that are never walked, in folders that are collected
        for folder in ("tool-results", "cache", ".cache", ".venv", "venv", "log", ".aws", ".kube"):
            w(f".claude/skills/mine/{folder}/denied.md", "harmless text\n")
        w(".claude/agents/blob.md", b"\x00\x01\x02 not text \x00")
        # a secret in a file that is collected: the file is withheld, the rest goes
        w(".claude/rules/leaky.md", f"Deploy with {FAKE_GH} from CI.\n")
        w(".claude/rules/pw.md", f"password: {FAKE_PASSWORD}\n")
        w(f"{memory}/creds.md", f"the token is {FAKE_GH_B}\n")
        # claude-hr's own files, and files the user may name
        w(".claude-hr/config.toml", "[migrate]\nallowed_owners = []\n")
        w(".claude-hr/state/install.json", '{"method": "uv"}\n')
        w(".claude-hr/state/applied-version.json", '{"version": "0.4.0"}\n')
        w(".claude-hr/state/gates.json", "{}\n")
        w("notes/todo.txt", "buy milk\n")
        w(".ssh/id_rsa", "not a real key\n")
        w(".aws/credentials", "not real\n")
        w(".env", "NOT=real\n")
        w(
            ".claude.json",
            json.dumps(
                {
                    "userID": FAKE_USER_ID,
                    "oauthAccount": {"emailAddress": FAKE_OAUTH_EMAIL},
                    "history": ["a prompt"],
                    "theme": "dark",
                    "mcpServers": {
                        "docs-server": {
                            "type": "sse",
                            "url": f"https://mcp.example.invalid/api/mcp/s/{FAKE_PATH_ID}/sse?api_key={FAKE_QUERY}",
                            "headers": {"Authorization": FAKE_HEADER},
                        },
                        "local-tool": {
                            "command": "npx",
                            "args": ["-y", "tool-pkg", "--api-key", FAKE_ARG],
                            "env": {"TOKEN": FAKE_ENV},
                        },
                    },
                    "projects": {
                        str(self.home / "work" / "app"): {
                            "allowedTools": [],
                            "hasTrustDialogAccepted": True,
                            "history": ["a prompt"],
                            "lastSessionId": "0123abcd",
                        }
                    },
                }
            ),
        )
        # a git clone with credentials in its remote URL and a branch that exists only here
        app = make_repo(self.home / "work" / "app", {"README.md": "# app\n"})
        git(
            app,
            "remote",
            "add",
            "origin",
            f"https://alice:{FAKE_URL_PASSWORD}@github.com/example-org/app.git",
        )
        git(app, "branch", "feature-x")
        try:  # a symbolic link in a collected folder (a Windows account may not be allowed to make one)
            os.symlink("../CLAUDE.md", self.claude / "agents" / "link.md")
        except (OSError, NotImplementedError):
            pass

    def snapshot(self) -> dict[str, tuple]:
        """Every file and folder of the home as (kind, sha256), except what claude-hr itself keeps under ~/.claude-hr (its
        folders, and ~/.claude-hr/state/migrate: an engine may create those; they are checked on their own)."""
        seen: dict[str, tuple] = {}
        for root, dirs, files in os.walk(self.home):
            for name in dirs + files:
                if (
                    name == "maintenance.lock"
                ):  # git's background maintenance makes and removes it at any moment
                    continue
                path = Path(root) / name
                rel = path.relative_to(self.home).as_posix()
                in_hr = rel == ".claude-hr" or rel.startswith(".claude-hr/")
                if rel.startswith(".claude-hr/state/migrate"):
                    continue
                if path.is_symlink():
                    seen[rel] = ("link", os.readlink(path))
                elif path.is_dir():
                    if not in_hr:
                        seen[rel] = ("dir", None)
                else:
                    try:
                        seen[rel] = ("file", sha256(path.read_bytes()))
                    except (
                        FileNotFoundError
                    ):  # git's background maintenance made it and removed it while we walked
                        continue
        return seen

    def temp_clones(self) -> list[Path]:
        """Git working folders still under ~/.claude-hr/state/migrate (a clone the tool did not delete)."""
        return sorted(self.migrate_dir.rglob(".git")) if self.migrate_dir.exists() else []

    def stray_folders(self) -> list[str]:
        """Every folder under ~/.claude-hr/state/migrate (after an export there must be none: the temp clone is gone)."""
        if not self.migrate_dir.exists():
            return []
        return sorted(p.name for p in self.migrate_dir.iterdir() if p.is_dir())

    def lock_left(self) -> bool:
        return (self.state / "migrate.lock").exists()

    def review_files(self) -> list[Path]:
        return (
            sorted(p for p in self.migrate_dir.glob("*/review/**/*") if p.is_file())
            if self.migrate_dir.exists()
            else []
        )

    def stamp_files(self, kind: str) -> list[Path]:
        """Files below ~/.claude-hr/state/migrate/<stamp>/<kind>/ ("incoming" or "replaced")."""
        return (
            sorted(p for p in self.migrate_dir.glob(f"*/{kind}/**/*") if p.is_file())
            if self.migrate_dir.exists()
            else []
        )


# ---- a pair of machines, a backend, one repository ------------------------------------------------------------------------
@dataclass
class Run:
    out: list[str] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    calls: list[ProcCall] = field(default_factory=list)
    report: object = None

    @property
    def text(self) -> str:
        return "\n".join(self.out)

    @property
    def git_calls(self) -> list[ProcCall]:
        return [c for c in self.calls if c.is_git]

    def git_words(self) -> set[str]:
        return {w for c in self.git_calls for w in c.argv}


class World:
    """Machine A (alice's VM, activated), a FakeBackend logged in as alice with the private repository `alice/tmp-state`."""

    def __init__(self, tmp_path: Path, monkeypatch, *, full: bool = False):
        self.tmp = Path(tmp_path)
        self.mp = monkeypatch
        self.a = Machine(self.tmp / "a", "alice")
        self.backend = FakeBackend(self.tmp / "remotes")
        self.bare = self.backend.add_repo(REPO)
        self.a.activate(monkeypatch)
        self.a.populate(full=full)
        self.last = Run()

    def machine_b(self, user: str = "bob", *, activate: bool = True) -> Machine:
        b = Machine(self.tmp / "b", user)
        if activate:
            b.activate(self.mp)
        return b

    def remote_state(self) -> dict:
        return {str(p): bare_refs(p) for p in self.backend.bares.values()}

    def export(
        self,
        *,
        repo: str = REPO,
        backend=None,
        cfg=None,
        tty: bool = False,
        answer: str = "y",
        **opts,
    ) -> Run:
        run = self.last = Run()
        opts.setdefault("yes", True)

        def ask(prompt: str = "") -> str:
            run.asked.append(prompt)
            return answer

        options = migrate.ExportOptions(repo=repo, **opts)
        with spy_processes() as calls:
            try:
                run.report = migrate.export_state(
                    options,
                    cfg or self.a.cfg(),
                    backend or self.backend,
                    out=run.out.append,
                    ask=ask,
                    is_tty=tty,
                )
            finally:
                run.calls = calls
        return run

    def importing(self, machine: Machine, **kw) -> Run:
        return do_import(machine, self.backend, **kw)


def do_import(
    machine: Machine, backend, *, repo: str = REPO, cfg=None, run: Run | None = None, **opts
) -> Run:
    """import_state for `machine` (whose environment must be the active one), with the output and the processes recorded
    (in `run`, when the caller wants to look at them after a refusal)."""
    run = run if run is not None else Run()
    options = migrate.ImportOptions(repo=repo, **opts)
    with spy_processes() as calls:
        try:
            run.report = migrate.import_state(
                options, cfg or machine.cfg(), backend, out=run.out.append
            )
        finally:
            run.calls = calls
    return run


# ---- a repository exported once, then forged ------------------------------------------------------------------------------
@dataclass
class Exported:
    machine: Machine
    backend: FakeBackend
    bare: Path
    files: dict[str, bytes]
    modes: dict[str, str]
    run: Run

    @property
    def marker(self) -> dict:
        return json.loads(self.files[MARKER])

    def entries(self) -> dict:
        """The repository as a tree for push_tree (the executable files keep their mode)."""
        return {p: (Exec(d) if self.modes.get(p) == "755" else d) for p, d in self.files.items()}


def marker_bytes(like: dict, listed: dict[str, bytes], modes: dict[str, str]) -> bytes:
    """A claude-migrate.json like `like`, listing exactly `listed` with the right hashes."""
    marker = dict(like)
    marker["files"] = {
        p: {
            "sha256": sha256(d.encode() if isinstance(d, str) else bytes(d)),
            "mode": modes.get(p, "644"),
        }
        for p, d in sorted(listed.items())
    }
    return (json.dumps(marker, indent=1, sort_keys=True) + "\n").encode()


def forge(
    backend: FakeBackend,
    exported: Exported,
    mutate=None,
    *,
    relist: bool = True,
    extra: dict | None = None,
    marker_edit=None,
) -> Path:
    """Replace the repository `alice/tmp-state` of `backend` with a copy of the exported one, changed by `mutate`
    (a function of the entries dict and the modes dict, which it edits in place; the marker is not in it).

    relist=True writes a claude-migrate.json that lists exactly the changed entries with correct hashes, so only a check
    other than the hash check can stop the import; relist=False keeps the exported marker, so the repository now disagrees
    with its marker. `extra` entries are added after the marker is written (and are therefore not listed in it).
    `marker_edit(marker_dict)` edits the fields of the new marker (its `source`, `claude_hr`, ...) before the file list is set."""
    entries = {p: d for p, d in exported.files.items() if p != MARKER}
    modes = dict(exported.modes)
    if mutate:
        mutate(entries, modes)
    like = exported.marker
    if (
        marker_edit
    ):  # a function that changes (in place) the copy of the marker the new one is made like
        like = json.loads(json.dumps(like))
        marker_edit(like)
    marker = marker_bytes(like, entries, modes) if relist else exported.files[MARKER]
    tree = {p: (Exec(d) if modes.get(p) == "755" else d) for p, d in entries.items()}
    tree[MARKER] = marker
    tree.update(extra or {})
    bare = backend.add_repo(REPO)
    push_tree(bare, tree)
    return bare


def _no_ask(prompt: str = "") -> str:
    raise AssertionError(f"nobody should have been asked: {prompt!r}")


def build_exported(root: Path) -> Exported:
    """One full export of a full machine into a fresh private repository, made under its own environment (for a module-scoped
    fixture, which runs before the per-test sandbox): the repository to read, to import from and to forge copies of."""
    import pytest

    mp = pytest.MonkeyPatch()
    try:
        machine = Machine(root / "a", "alice")
        machine.activate(mp)
        machine.populate(full=True)
        backend = FakeBackend(root / "remotes")
        bare = backend.add_repo(REPO)
        run = Run()
        with spy_processes() as calls:
            try:
                run.report = migrate.export_state(
                    migrate.ExportOptions(repo=REPO, yes=True),
                    machine.cfg(extra_files=["notes/todo.txt"]),
                    backend,
                    out=run.out.append,
                    ask=_no_ask,
                    is_tty=False,
                )
            finally:
                run.calls = calls
        tree = remote_tree(bare)
    finally:
        mp.undo()
    return Exported(machine, backend, bare, tree.files, tree.modes, run)


# ---- private engineering workspaces (the plans of a work tree that claude-hr enrolled privately) ------------------------------
def make_worktree(
    machine: Machine,
    name: str,
    *,
    origin: str | None = None,
    files: dict[str, str | bytes] | None = None,
    enroll: bool = True,
) -> Path:
    """A git work tree `<home>/work/<name>` (one commit), with an `origin` when given, privately enrolled when `enroll` (which
    also registers it, in the environment that is ACTIVE: activate the machine first), plus `files` (path -> text) written
    into it afterwards (untracked: under `.claude/hr/` they are ignored)."""
    from claude_hr.eng import enroll as eng_enroll

    top = make_repo(machine.home / "work" / name)
    if origin:
        git(top, "remote", "add", "origin", origin)
    if enroll:
        outcome = eng_enroll.enroll_private(top, apply=True)
        assert outcome.ok, outcome.reason
    for rel, data in (files or {}).items():
        path = top / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return top


def exported_from(world: World, run: Run) -> Exported:
    """What the last export of `world` pushed, as an Exported that `forge` can copy and change."""
    tree = remote_tree(world.bare)
    return Exported(world.a, world.backend, world.bare, tree.files, tree.modes, run)


def eng_index_of(files: dict[str, bytes]) -> dict:
    return json.loads(files["state/engineering/index.json"])
