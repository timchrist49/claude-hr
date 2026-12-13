"""Shared helpers for the engineering-workflow tests (tests/test_eng_*.py): throwaway git repositories, the `claude-hr-ctl`
and `claude-hr-hook` entry points run the way Claude Code and a person run them, and nothing else.

Every test that uses these runs under the autouse `sandbox` fixture of conftest.py, so CLAUDE_HR_HOME, the Claude config
folder and the git configuration all point into tmp_path. Keep it that way: no helper may touch the real profile.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
REPO_ROOT = Path(__file__).resolve().parents[1]

_IDENTITY = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
# GH_ and GITHUB_ carry tokens and hosts: a test child must never be able to reach the real GitHub (the build is local only).
_DROP_PREFIXES = (
    "CLAUDE_HR_SESSION",
    "CLAUDE_HR_NEST",
    "ANTHROPIC_",
    "GH_",
    "GITHUB_",
)


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of a child process: the sandboxed one plus PYTHONPATH for this checkout and a git identity.

    No GitHub token or host is passed on, and `gh` is pointed at an empty configuration folder, so even a test that ran the real
    `gh` by mistake would be unauthenticated.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(_DROP_PREFIXES):
            env.pop(key)
    env.update(_IDENTITY)
    env["GH_CONFIG_DIR"] = os.path.join(
        env.get("CLAUDE_HR_HOME") or os.path.dirname(str(SRC)), "no-gh-config"
    )
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def git(repo: Path | str, *args: str, check: bool = True, input_text: str | None = None) -> str:
    """Run git in `repo` and return stdout (stripped). A failing command raises with git's own message."""
    run = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_env(),
        input=input_text,
    )
    if check and run.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({run.returncode}): {run.stderr.strip()}"
        )
    return run.stdout.strip()


def write(repo: Path | str, rel: str, text: str) -> Path:
    """Write a text file with LF line endings (creating folders)."""
    path = Path(repo) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def make_repo(
    path: Path | str,
    files: dict[str, str] | None = None,
    *,
    commit: bool = True,
    branch: str = "main",
) -> Path:
    """A new git repository with `files` (relative path -> text) committed on `branch`."""
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", branch)
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "config", "core.autocrlf", "false")
    for rel, text in (files or {"README.md": "# fixture\n"}).items():
        write(root, rel, text)
    if commit:
        commit_all(root, "fixture baseline")
    return root


def commit_all(repo: Path | str, message: str = "change") -> str:
    """Stage everything and commit; returns the new commit's full SHA."""
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


def bare_remote(path: Path | str) -> Path:
    """An empty bare repository to push to and clone from (a fixture 'origin')."""
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "--bare", "-b", "main")
    return root


def clone(source: Path | str, dest: Path | str) -> Path:
    """`git clone` of a local path, with the same identity and no hooks of the user's own."""
    run = subprocess.run(
        ["git", "clone", "-q", str(source), str(dest)],
        capture_output=True,
        text=True,
        env=child_env(),
    )
    if run.returncode != 0:
        raise AssertionError(f"git clone failed: {run.stderr.strip()}")
    git(dest, "config", "user.name", "Fixture")
    git(dest, "config", "user.email", "fixture@example.invalid")
    git(dest, "config", "commit.gpgsign", "false")
    git(dest, "config", "core.autocrlf", "false")
    return Path(dest)


def ctl(
    *args: str,
    cwd: Path | str,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess:
    """`claude-hr-ctl <args>` as a person types it (python -m claude_hr.ctl), in `cwd`."""
    return subprocess.run(
        [sys.executable, "-m", "claude_hr.ctl", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_env(env),
        input=input_text,
        timeout=timeout,
    )


def hook(
    event: str,
    payload: dict,
    *,
    cwd: Path | str,
    env: dict[str, str] | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess:
    """`claude-hr-hook eng <event>` as Claude Code runs it: the JSON payload on stdin (cwd is also put into it)."""
    body = dict(payload)
    body.setdefault("cwd", str(cwd))
    return subprocess.run(
        [sys.executable, "-m", "claude_hr.hooks", "eng", event],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_env(env),
        input=json.dumps(body),
        timeout=timeout,
    )


def hook_json(result: subprocess.CompletedProcess) -> dict | None:
    """The JSON a hook printed (None when it printed nothing)."""
    text = result.stdout.strip()
    return json.loads(text) if text else None
