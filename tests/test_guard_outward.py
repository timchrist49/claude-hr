"""The Bash guard asks before outward and hard-to-undo commands (0.5.1): pushing a tag, a force-push of any branch, deleting a
branch or a tag, gh release create / delete, gh repo delete, claude-hr's own migrate export / import, pilot apply / rollback.

Every command here is only TEXT handed to hooks.bash_guard(): nothing is run, nothing touches git, GitHub or a profile."""

import io
import json
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_hr import baseline, hooks

ASK_OUTWARD = [
    # pushing a tag: by name, with --tags, with --follow-tags, by refspec
    "git push origin v0.5.1",
    "git push origin v1",
    "git push origin v1.0.0-rc.1",
    "git push upstream v2.3.4",
    "git push origin refs/tags/build-7",
    "git push origin HEAD:refs/tags/nightly",
    "git push origin HEAD:v0.5.1",
    "git push origin tag nightly",
    "git push origin main v0.5.1",
    "git push --tags",
    "git push origin --tags",
    "git push --follow-tags",
    "git push origin main --follow-tags",
    "git push origin --tag",
    "git push --follow origin main",
    # a force-push of a branch that is not protected
    "git push -f origin feature",
    "git push --force origin feature",
    "git push origin feature --force",
    "git push --force-with-lease origin feature",
    "git push --force-with-lease=feature:abc123 origin feature",
    "git push --force-if-includes origin feature",
    "git push origin +feature",
    "git push origin +HEAD:feature",
    "git push -fu origin feature",
    "git push -uf origin feature",
    "git push -f",
    # ... and of a protected one (the older rule)
    "git push --force origin main",
    "git push origin main --force-with-lease",
    "git push origin +main",
    "git push origin feature:release/1.2 -f",
    # deleting on the remote
    "git push origin --delete feat/old",
    "git push --delete origin feat/old",
    "git push origin -d feat/old",
    "git push -d origin feat/old",
    "git push origin :feat/old",
    "git push origin --delete v0.5.0",
    "git push origin :refs/tags/v0.5.0",
    "git push origin --del feat/old",
    # deleting locally
    "git branch -D feat/old",
    "git branch -D feat/a feat/b",
    "git branch -vD feat/old",
    "git branch -d -f feat/old",
    "git branch -df feat/old",
    "git branch --delete --force feat/old",
    "git branch -fd feat/old",
    "git tag -d v0.5.0",
    "git tag --delete v0.5.0",
    "git tag -d v1 v2",
    "git tag -ld v1",
    # GitHub
    "gh release create v0.5.1 --notes x",
    "gh release create v0.5.1 dist/x.tar.gz --title t",
    "gh release delete v0.5.1 --yes",
    "gh repo delete owner/name --yes",
    "gh -R owner/name release delete v1",
    "gh release --repo owner/name create v1",
    # claude-hr's own commands, however they are started
    "claude-hr-ctl migrate export owner/repo",
    "claude-hr-ctl migrate export owner/repo --dry-run",
    "claude-hr-ctl migrate import owner/repo",
    "claude-hr ctl migrate export owner/repo",
    "claude-hr ctl migrate import owner/repo",
    "python -I -m claude_hr.launcher ctl migrate export owner/repo",
    "python -m claude_hr.launcher ctl eng pilot apply pkg.tar.gz --sha256 abc",
    "python -m claude_hr.ctl migrate export owner/repo --yes",
    "python -B -m claude_hr.ctl migrate import owner/repo",
    "python3 -I -m claude_hr.ctl migrate export owner/repo",
    "py -3 -m claude_hr.ctl migrate import owner/repo",
    "python src/claude_hr/ctl.py migrate export owner/repo",
    "uv run claude-hr-ctl migrate export owner/repo",
    "uv run --with pytest claude-hr-ctl migrate import owner/repo",
    "uvx claude-hr-ctl migrate export owner/repo",
    "/home/user/.local/bin/claude-hr-ctl migrate import owner/repo",
    "~/.local/bin/claude-hr-ctl.exe migrate import owner/repo",
    '"C:\\Users\\a\\AppData\\Local\\Programs\\claude-hr-ctl.exe" migrate export owner/repo',
    "claude-hr-ctl.cmd migrate export owner/repo",
    "./claude-hr-ctl migrate export owner/repo",
    "claude-hr-ctl eng pilot apply pkg.tar.gz --sha256 abc",
    "claude-hr-ctl eng pilot rollback",
    "claude-hr ctl eng pilot apply pkg.tar.gz --sha256 abc",
    "python3 -I pilot.py apply pkg.tar.gz --sha256 abc",
    "python3 -I /tmp/pkg/pilot.py rollback --profile-only",
    "py -3 -I pilot.py apply pkg.tar.gz --sha256 abc",
    "python -m claude_hr.eng.pilot rollback",
    "python src/claude_hr/eng/pilot.py apply pkg.tar.gz --sha256 abc",
    "./pilot.py rollback",
    # command position: after separators, prefixes, nesting
    "cd repo && git push origin v0.5.1",
    "git status; git push --tags",
    "git status\ngit push --tags",
    "git status || git push --tags",
    "git log | git push --tags",
    "(git push --tags)",
    "{ git push --tags; }",
    "FOO=1 git push --tags",
    "GIT_SSH_COMMAND='ssh -i k' git push --tags",
    "sudo git push --tags",
    "env GIT_TRACE=1 git push --tags",
    "command git push --tags",
    "time git branch -D x",
    "nohup git push --tags",
    "exec git push --tags",
    "! git push --tags",
    "if true; then git push --tags; fi",
    "/usr/bin/git push --tags",
    "git.exe push --tags",
    "GIT push --tags",
    "git -C repo push --tags",
    "git -c user.name=x push origin --tags",
    "git --git-dir=.git push --tags",
    "git push \\\n  --tags",
    "echo $(git push --tags)",
    'echo "$(git push --tags)"',
    "x=`git push --tags`",
    "sh -c 'git push --tags'",
    'bash -lc "git branch -D x"',
    "eval git push --tags",
    "sh -c \"sh -c 'git tag -d v1'\"",
    "FOO=1 sudo env X=2 claude-hr-ctl migrate export owner/repo",
    "cd r && uv run claude-hr-ctl migrate import owner/repo",
    "git push origin feature && git push origin v0.5.1",
    # a program that runs another one, with its own options and their values (the security review of 0.5.1)
    "sudo -u deploy git push --tags",
    "sudo -E git push origin v0.5.1",
    "sudo -u deploy -g staff git branch -D old",
    "sudo --user=deploy git push --force origin feature",
    "env -i git push --tags",
    "env -u HOME git push origin v0.5.1",
    "env -C /tmp git tag -d v1",
    "env -S 'A=1' git push --tags",
    "env -- git push --tags",
    "timeout 60 git push origin v0.5.1",
    "timeout -k 5 60 git push --tags",
    "timeout --signal=KILL 60 git push --delete origin x",
    "nice -n 5 git push --force origin feature",
    "nohup git push --tags",
    "time -p git push --tags",
    "command git push --tags",
    "exec git push --tags",
    "doas -u root git push --tags",
    "sudo -u deploy env -i X=1 timeout 9 git push --tags",
    "/usr/bin/sudo -u deploy /usr/bin/git push --tags",
    # long options of a prefix program, a short cluster that ends in a value option, and `env -S`
    "sudo --user root git push --tags",
    "sudo --user=root --group staff git push origin v0.5.1",
    "sudo -Eu root git push --tags",
    "sudo -iu root git branch -D x",
    "sudo -a bsdauth git push --tags",
    "env -S 'git push --tags'",
    "env -S'git push --tags'",
    "env --split-string='git push origin v0.5.1'",
    "env -i -S 'A=1 git branch -D x'",
    "timeout --kill-after=5 60 git push --tags",
    "nice --adjustment=5 git push --tags",
    # abbreviations that git accepts, a "." pathspec wherever it stands, and an upper-case subcommand
    "git push --mi",
    "git push --mir origin",
    "git reset --ha",
    "git reset --har HEAD~2",
    "git clean --fo",
    "git clean --forc -d",
    "git restore -s HEAD .",
    "git restore --source HEAD .",
    "git restore --source=HEAD~1 --worktree .",
    "git checkout HEAD .",
    "git checkout main -- .",
    "git checkout HEAD -- .",
    "git RESET --hard",
    "git Clean -f",
    # long options that take no value and share their start with one that does (`--login` is not `--login-class`)
    "sudo --login git push --tags",
    "sudo --login --user root git push --tags",
    "sudo --preserve-env git push --tags",
    "sudo --shell git branch -D x",
    "sudo --set-home git push origin v0.5.1",
    "env --ignore-environment git push --tags",
    "timeout --foreground 5 git push --tags",
    "timeout --preserve-status 5 git push --tags",
    # abbreviated long options of a prefix program and of env -S, and the other spellings of the whole tree
    "sudo --us root git push --tags",
    "sudo --gro staff git push --tags",
    "env --unse HOME git push --tags",
    "env --sp 'git push --tags'",
    "env --split='git push --tags'",
    "git restore ./",
    "git checkout ./",
    "git restore :/",
    "git checkout -- :/",
    "git restore ':(top)'",
    "git restore --source=HEAD :/.",
    # --mirror and --prune delete on the remote
    "git push --mirror",
    "git push --mirror origin",
    "git push origin --mirror",
    "git push --mir origin",
    "git push --prune origin 'refs/heads/*:refs/heads/*'",
    "git push --prune origin",
    # the older asks, now read on words
    "git reset --hard",
    "git reset --hard origin/main",
    "git reset HEAD~1 --hard",
    "git -C repo reset --hard",
    "sudo -u x git reset --hard",
    "git clean -f",
    "git clean -fd",
    "git clean -xdf",
    "git clean -df",
    "git clean --force",
    "git clean -n -f",
    "git checkout .",
    "git checkout -- .",
    "git restore .",
    "git restore --staged .",
    "git restore --source=HEAD~1 .",
    "echo ok; git reset --hard",
]
NO_ASK_OUTWARD = [
    # the new words and options, used without any outward effect
    "sudo --us root git status",
    "env --unse HOME git status",
    "git restore ./file.txt",
    "git restore :/docs/file.txt",
    "sudo --user root git status",
    "sudo -Eu root git log",
    "env -S 'git status'",
    "git reset --h",
    "git restore -s HEAD file.txt",
    "git checkout HEAD file.txt",
    "git checkout main -- file.txt",
    "git clean --dry-run -d",
    "sudo -u deploy git status",
    "sudo -u deploy git push origin feature",
    "env -i git log --oneline",
    "timeout 60 git push origin feature",
    "nice -n 5 git fetch --tags",
    "git push --dry-run origin feature",
    "git reset HEAD file.txt",
    "git reset --soft HEAD~1",
    "git reset --mixed",
    "git clean -n",
    "git clean -nd",
    "git clean --dry-run",
    "git checkout feature",
    "git checkout -b feature",
    "git checkout -- file.txt",
    "git restore file.txt",
    "git restore --staged file.txt",
    "echo 'git reset --hard'",
    "git commit -m 'git clean -f'",
    # ordinary pushes and what looks like a tag, a force or a delete but is not
    "git push",
    "git push origin main",
    "git push origin feature",
    "git push -u origin feature",
    "git push --set-upstream origin feature",
    "git push origin HEAD",
    "git push origin feature:feature",
    "git push -n origin feature",
    "git push --dry-run origin feature",
    "git push origin v2-fix",
    "git push origin feature-v1",
    "git push origin release-notes",
    "git push origin vendor",
    "git push origin version",
    "git push -o ci.skip origin feature",
    "git push -o v1 origin feature",
    "git push --push-option=-f origin feature",
    "git push --push-option -f origin feature",
    "git push origin tags",
    "git push origin --no-tags",
    "git pull --tags",
    "git fetch --tags",
    "git fetch --prune origin",
    "git remote prune origin",
    # local tags and branches
    "git tag",
    "git tag -l",
    "git tag --list 'v*'",
    "git tag v1",
    "git tag v0.5.1",
    "git tag -a v1 -m 'release'",
    "git tag -a v1 -m '-d'",
    "git tag -m -d v1",
    "git tag -f v1",
    "git tag -n",
    "git tag -v v1",
    "git tag --contains abc",
    "git branch",
    "git branch -d feat/merged",
    "git branch --delete feat/merged",
    "git branch -a",
    "git branch -vv",
    "git branch --list 'feat/*'",
    "git branch -m old new",
    "git branch -u origin/main",
    "git branch --contains D",
    "git branch --sort=-D",
    "git branch feat/new",
    "git checkout -b feat/new",
    # GitHub
    "gh release view v0.5.1",
    "gh release list",
    "gh release download v0.5.1",
    "gh release upload v1 dist/x",
    "gh repo view",
    "gh repo view owner/name",
    "gh repo clone owner/name",
    "gh repo list",
    "gh repo create owner/name --private",
    "gh pr create --fill",
    "gh pr view 3",
    "gh issue list",
    "gh --version",
    "gh",
    # claude-hr and other tools
    "claude-hr-ctl migrate --help",
    "claude-hr-ctl migrate",
    "claude-hr-ctl status",
    "claude-hr-ctl config get claude.default_flags",
    "claude-hr-ctl eng pilot build . --out out",
    "claude-hr-ctl eng pilot preview pkg.tar.gz --sha256 abc",
    "claude-hr-ctl eng pilot health",
    "claude-hr ctl status",
    "python -m claude_hr.launcher ctl status",
    "python -m claude_hr.launcher migrate export owner/repo",
    "claude-hr migrate export owner/repo",  # that is claude's own command line, not claude-hr-ctl
    "python3 -I pilot.py build . --out out",
    "python3 -I pilot.py preview pkg.tar.gz --sha256 abc",
    "python3 -I pilot.py health",
    "python migrate_export.py",
    "python migrate_import.py owner/repo",
    "python3 scripts/migrate-export.py export",
    "alembic migrate --help",
    "somecli migrate export",
    "somecli migrate import data.csv",
    "rails db:migrate",
    "python manage.py migrate",
    "npx prisma migrate dev",
    "uv run pytest -k migrate",
    "uv run python -m pytest tests/test_migrate.py",
    "uv run ruff check src",
    "pytest tests/test_migrate.py",
    "cat docs/migrate_export.md",
    "ls migrate",
    "pilot apply",
    "pilot.txt apply",
    "my-pilot.py apply",
    # the words inside quotes or after echo are not a command
    'echo "git push --tags"',
    "echo 'git push --tags'",
    "echo git push --force origin feature",
    'echo "gh repo delete owner/name"',
    "echo claude-hr-ctl migrate export owner/repo",
    'printf "%s" "git branch -D x"',
    'git commit -m "git push --force"',
    "git commit -m 'git push origin v1.0.0'",
    'git commit -m "docs: git tag -d v1 and git branch -D x"',
    'git commit -m "run claude-hr-ctl migrate export first"',
    'git commit -am "gh release create v1"',
    'git commit --message="git push --tags"',
    'grep "migrate export" README.md',
    'grep -rn "git push --force" docs',
    "git log --grep='git push --tags'",
    "git log --oneline -n 5",
    "git commit -m \"$(cat <<'EOF'\nrelease: run git push --tags later\nand claude-hr-ctl migrate export too\nEOF\n)\"",
    "cat <<'EOF'\nnote: git push --tags and gh repo delete are asked about\nEOF",
    "ls",
    "git status",
    "git diff",
]


def run_guard(monkeypatch, cmd, tool=None):
    payload = {"tool_input": {"command": cmd}}
    if tool is not None:
        payload["tool_name"] = tool
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks.bash_guard()


def guard_output(monkeypatch, capsys, cmd, tool=None):
    rc = run_guard(monkeypatch, cmd, tool)
    out = capsys.readouterr().out
    return rc, (json.loads(out) if out else None)


def spec_of(out):
    return out["hookSpecificOutput"] if out else None


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    monkeypatch.delenv("CLAUDE_HR_GIT_GUARD", raising=False)
    monkeypatch.delenv("CLAUDE_HR_GUARD_OFF", raising=False)


@pytest.mark.parametrize("cmd", ASK_OUTWARD)
def test_outward_commands_ask(monkeypatch, capsys, cmd):
    rc, out = guard_output(monkeypatch, capsys, cmd)
    spec = spec_of(out)
    assert rc == 0 and spec, cmd
    assert spec["hookEventName"] == "PreToolUse" and spec["permissionDecision"] == "ask"
    assert spec["permissionDecisionReason"].startswith("claude-hr: this command ")
    assert spec["permissionDecisionReason"].endswith(".")


@pytest.mark.parametrize("cmd", NO_ASK_OUTWARD)
def test_look_alikes_are_not_interrupted(monkeypatch, capsys, cmd):
    assert guard_output(monkeypatch, capsys, cmd) == (0, None), cmd


# The PowerShell tool is read by the crude splitter, not by the word reader: what it takes is a plain command and the
# commands that need no quote handling. `sh -c '...'`, `VAR='a b' git ...` and a line continuation with a backslash are
# Bash things (PowerShell has no such syntax).
POWERSHELL_GAPS = {
    "env --sp 'git push --tags'",
    "env --split='git push --tags'",
    "git restore ':(top)'",  # the simple splitter cuts at parentheses
    "GIT_SSH_COMMAND='ssh -i k' git push --tags",
    "env -S 'git push --tags'",  # a command line inside an option's value is a Bash-reader feature
    "env -S'git push --tags'",
    "env --split-string='git push origin v0.5.1'",
    "sh -c 'git push --tags'",
    'bash -lc "git branch -D x"',
    "eval git push --tags",
    "sh -c \"sh -c 'git tag -d v1'\"",
    "git push \\\n  --tags",
}


@pytest.mark.parametrize("cmd", [c for c in ASK_OUTWARD if c not in POWERSHELL_GAPS])
def test_the_powershell_tool_asks_too(monkeypatch, capsys, cmd):
    assert spec_of(guard_output(monkeypatch, capsys, cmd, "PowerShell")[1]), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        c
        for c in NO_ASK_OUTWARD
        # a quote that holds a separator is split by the crude reader: it can ask where the word reader does not
        if "EOF" not in c and "-m '-d'" not in c
    ],
)
def test_the_powershell_tool_does_not_ask_for_look_alikes(monkeypatch, capsys, cmd):
    assert guard_output(monkeypatch, capsys, cmd, "PowerShell") == (0, None), cmd


def test_a_payload_without_a_tool_name_is_read_like_the_bash_tool(monkeypatch, capsys):
    cmd = "sh -c 'git push --tags'"
    assert spec_of(guard_output(monkeypatch, capsys, cmd)[1])
    assert spec_of(guard_output(monkeypatch, capsys, cmd, "Bash")[1])


@pytest.mark.parametrize(
    ("cmd", "words"),
    [
        ("git push origin v0.5.1", ("tag",)),
        ("git push --tags", ("tags",)),
        ("git push --follow-tags", ("tags",)),
        ("git push -f origin feature", ("force-pushes",)),
        ("git push --force-with-lease origin feature", ("force-pushes",)),
        ("git push --force origin main", ("force-pushes", "protected")),
        ("git push origin +release/1.2", ("force-pushes", "protected")),
        ("git push origin --delete old", ("deletes", "remote")),
        ("git push origin :old", ("deletes", "remote")),
        ("git branch -D old", ("deletes", "branch")),
        ("git tag -d v1", ("deletes", "tag")),
        ("gh release create v1", ("creates", "release")),
        ("gh release delete v1", ("deletes", "release")),
        ("gh repo delete o/r", ("deletes", "repository")),
        ("claude-hr-ctl migrate export o/r", ("GitHub", "export")),
        ("claude-hr-ctl migrate import o/r", ("import",)),
        ("python3 -I pilot.py apply p --sha256 x", ("pilot apply",)),
        ("python3 -I pilot.py rollback", ("pilot rollback",)),
    ],
)
def test_the_reason_says_what_the_command_does_in_plain_words(cmd, words):
    why = hooks.git_risk(cmd, "Bash")
    assert why, cmd
    for word in words:
        assert word in why, (cmd, why)
    assert not any(loud in why for loud in ("ALWAYS", "MUST", "CRITICAL", "NEVER", "!"))
    assert len(why) < 100


def test_the_mode_decides_between_ask_deny_and_off(monkeypatch, capsys):
    cmds = [
        "git push origin v0.5.1",
        "git branch -D x",
        "gh repo delete o/r",
        "claude-hr-ctl migrate export o/r",
    ]
    monkeypatch.setenv("CLAUDE_HR_GIT_GUARD", "deny")  # security.profile = strict
    for cmd in cmds:
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1])["permissionDecision"] == "deny"
    monkeypatch.setenv("CLAUDE_HR_GIT_GUARD", "off")
    for cmd in cmds:
        assert guard_output(monkeypatch, capsys, cmd) == (0, None)
    monkeypatch.setenv("CLAUDE_HR_GIT_GUARD", "ask")
    for cmd in cmds:
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1])["permissionDecision"] == "ask"


def test_the_user_can_still_switch_the_whole_guard_off(monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_HR_GUARD_OFF", "1")
    assert guard_output(monkeypatch, capsys, "git push origin v0.5.1") == (0, None)


def test_the_secret_rules_still_win_over_the_new_asks(monkeypatch):
    secret = "." + "env"
    assert run_guard(monkeypatch, f"git push --tags && cat {secret}") == 2


def test_a_command_the_word_reader_cannot_parse_is_still_judged_by_the_crude_reader(
    monkeypatch, capsys
):
    # an unbalanced quote (an apostrophe in a comment, a heredoc written outside quotes): shlex raises
    for cmd in (
        'git push --tags "unterminated',
        "cat <<EOF\ndon't\nEOF\ngit push origin v0.5.1",
        "echo it's; git branch -D old",
        "git push --force origin feature  # don't",
    ):
        with pytest.raises(ValueError):
            hooks._outward_words(cmd)
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1]), cmd
    # ... and what is not outward stays silent there
    assert guard_output(monkeypatch, capsys, "git push origin feature  # don't") == (0, None)


def test_an_unquoted_backtick_substitution_is_read_as_a_command(monkeypatch, capsys):
    """The shell runs what stands between two backticks: it is a command position (and so for the hook bypasses)."""
    for cmd in (
        "x=`git commit -n -m x`",
        "echo `git commit --no-verify -m x`",
        "echo `git push origin v0.5.1`",
        "ls `git branch -D old`",
    ):
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1]), cmd
    assert guard_output(monkeypatch, capsys, "echo `git status` `date`") == (0, None)
    assert guard_output(monkeypatch, capsys, 'echo "`git status`"') == (0, None)


def test_the_words_after_a_backtick_substitution_stay_with_their_command(monkeypatch, capsys):
    """Released 0.5.0 asked about `git commit -m `cat msg` -n`; reading the substitution as a command of its own must not
    cut the words that follow it away from the command they belong to."""
    for cmd in (
        "git commit -m `cat msg` -n",
        "git commit -m `cat msg` --no-verify",
        "git push `git remote | head -1` main --force",
        "git push `git remote` --tags",
        "git push origin `git describe --tags` --delete",
        "git branch `echo x` -D",
        "git commit -m `cat a` -m `cat b` -n",
        "git push origin v1 `date",  # a backtick that is never closed
    ):
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1]), cmd
    for cmd in (
        "git commit -m `cat msg`",
        "git push origin `git describe --tags`",
        "git push `git remote` main",
        "git branch `echo x` -d",
    ):
        assert guard_output(monkeypatch, capsys, cmd) == (0, None), cmd


def test_nesting_is_followed_three_levels_deep_and_never_further(monkeypatch, capsys):
    import shlex

    def nest(command, levels):
        for _ in range(levels):
            command = "sh -c " + shlex.quote(command)
        return command

    for levels in (1, 2, 3):
        assert spec_of(guard_output(monkeypatch, capsys, nest("git push --tags", levels))[1]), (
            levels
        )
    for levels in (4, 12):
        assert guard_output(monkeypatch, capsys, nest("git push --tags", levels)) == (0, None)


def test_the_four_literal_baseline_rules_are_still_there():
    """The hook is the first layer, these `Bash(...)` ask rules are the second: they stay as they are."""
    for prefix in ("claude-hr-ctl", "claude-hr ctl"):
        for verb in ("export", "import"):
            assert f"Bash({prefix} migrate {verb}*)" in baseline.TAMPER_ASK


# A hook that runs past its timeout is killed and the command is let through, so time is part of what the guard promises.
# The shapes are the ones that made a pattern with an open gap run for minutes (a lazy gap before the verb and a greedy one
# after it: the square of the line, or its cube with a third gap). Run in a child process with a hard limit, so that a
# regression fails the test instead of hanging it.
_SHAPES = """
import sys
N = int(sys.argv[1])
shapes = {
    "pad": "git push origin feature " + "a " * (N // 2),
    "open-paren": "(git " * (N // 5),
    "open-paren-push": "(git push -f " * (N // 13),
    "force-words": "git push " + "-f " * (N // 3),
    "cubic": "git " + "push " * (N // 10) + "-f " * (N // 6),
    "cubic-tags": "git " + "push " * (N // 10) + "--tags " * (N // 14),
    "reset-words": "git " + "reset " * (N // 6),
    "clean-words": "git " + "clean " * (N // 6),
    "no-verify": "git " * (N // 4) + "--no-verify",
    "separators": "git push -f ;" * (N // 13),
    "newlines": "git push -f\\n" * (N // 12),
    "command-subst": "echo $(git push --tags " * (N // 24),
    "backticks": "`git push --tags" * (N // 16),
    "shell-c": "sh -c 'git push " * (N // 16),
    "quotes": "git commit -m '" * (N // 15),
    "tag-words": "git push origin " + "v1.2.3 " * (N // 7),
    "gh-words": "gh release " * (N // 11),
    "ctl-words": "uv run " + "claude-hr-ctl " * (N // 14),
    "migrate-words": "python " + "migrate export " * (N // 15),
    "branch-flags": "git branch " + "-d -f " * (N // 6),
    "dq-substs": '"' + "$(git push --tags " * (N // 19) + '"',
    "echo-dq-substs": 'echo "' + "$(git push -f " * (N // 14) + '"',
    "eval-words": "eval " + "git push x " * (N // 11),
    "shell-c-words": "sh -c " + "'git push x' " * (N // 13),
    "one-word": "git push origin " + "a" * N,
    "punct": "git push " + "(" * N,
    "many-env": "A=1 " * (N // 4) + "git push --tags",
    "many-prefix": "sudo " * (N // 5) + "git push --tags",
    "git-options": "git " + "-c a=b " * (N // 7) + "push --tags",
}
"""


def _timed_run(tool, size):
    code = (
        "import time\n"
        "from claude_hr import hooks\n" + _SHAPES + "for name, cmd in shapes.items():\n"
        "    t = time.perf_counter()\n"
        f"    hooks.git_risk(cmd, {tool!r})\n"
        "    print(name, len(cmd), round(time.perf_counter() - t, 3), flush=True)\n"
    )
    env = {
        **__import__("os").environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    result = subprocess.run(
        [sys.executable, "-c", code, str(size)],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return [line.split() for line in result.stdout.splitlines()]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_a_200_kb_padded_command_is_judged_in_bounded_time(tool):
    rows = _timed_run(tool, 200_000)
    assert len(rows) >= 25
    for name, _size, seconds in rows:
        # the hook's own timeout is 10 s; measured: well under a second for each shape
        assert float(seconds) < 8, (name, seconds)
    assert (
        sum(int(size) > hooks._TOKEN_MAX for _, size, _ in rows) >= 20
    )  # the shapes that go the crude way


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_a_60_kb_padded_command_is_judged_in_bounded_time_by_the_word_reader(tool):
    rows = _timed_run(tool, 60_000)
    assert len(rows) >= 25
    for name, size, seconds in rows:
        assert int(size) <= hooks._TOKEN_MAX, name  # this is the word reader's range
        assert float(seconds) < 8, (name, seconds)


def test_a_200_kb_padded_command_passes_through_the_whole_hook_in_bounded_time(monkeypatch, capsys):
    pad = "a " * 100_000
    started = time.perf_counter()
    assert guard_output(monkeypatch, capsys, "git push origin feature " + pad) == (0, None)
    ask = guard_output(monkeypatch, capsys, "git push origin v0.5.1 " + pad)[1]
    tail = guard_output(monkeypatch, capsys, pad + " ; git push --tags")[1]
    assert time.perf_counter() - started < 8
    assert spec_of(ask) and spec_of(tail)


def test_the_older_asks_read_a_long_command_whole_up_to_the_word_reader_limit(monkeypatch, capsys):
    """0.5.1 first read these through patterns that saw only the ends of a command over 8 KiB; the security review pointed at
    the gap, so they are judged on words like the rest: a `git reset --hard` in the middle of a long command is found."""
    pad = "a " * 5_000  # 10 KB
    for risky in (
        "git reset --hard",
        "git clean -fd",
        "git checkout .",
        "git restore .",
        "git push --mirror",
    ):
        for cmd in (f"{pad}\n{risky}\n{pad}", f"echo {pad}; {risky}; echo {pad}"):
            assert 8_192 < len(cmd) < hooks._TOKEN_MAX
            assert spec_of(guard_output(monkeypatch, capsys, cmd)[1]), (risky, len(cmd))
    assert guard_output(monkeypatch, capsys, f"{pad}\ngit status\n{pad}") == (0, None)


def test_the_backstop_reads_a_command_whole_up_to_the_word_reader_limit():
    assert hooks._views("x" * 10) == ("x" * 10,)
    whole = "a" * hooks._TOKEN_MAX
    assert hooks._views(whole) == (whole,)
    long = "a" * (hooks._TOKEN_MAX + 1)
    head, tail = hooks._views(long)
    assert len(head) == len(tail) == hooks._SCAN


def test_a_command_over_the_word_reader_limit_is_looked_at_from_its_ends(monkeypatch, capsys):
    pad = "a " * (hooks._TOKEN_MAX // 2 + 10)
    assert len(pad) > hooks._TOKEN_MAX
    assert spec_of(guard_output(monkeypatch, capsys, "git push --tags " + pad)[1])
    assert spec_of(guard_output(monkeypatch, capsys, pad + "\ngit push --tags")[1])
    assert spec_of(guard_output(monkeypatch, capsys, pad + "; git branch -D x")[1])
    # a stated limit: the middle of such a command is not read
    assert guard_output(monkeypatch, capsys, pad + "; git push --tags ; " + pad) == (0, None)
    # and an ordinary long command is not asked about
    assert guard_output(monkeypatch, capsys, "git push origin feature " + pad) == (0, None)


def test_nothing_in_the_outward_check_raises_or_gets_slow_on_odd_input():
    """A seeded fuzz: any mix of the words of these commands, separators, quotes and line breaks gives a str or None."""
    rng = random.Random(20261214)
    words = [
        "git", "gh", "push", "branch", "tag", "release", "repo", "create", "delete", "-d", "-D", "-f", "--force", "--tags",
        "--delete", "origin", "v1.0", "main", "feature", ":old", "+main", "claude-hr-ctl", "claude-hr", "ctl", "migrate",
        "export", "import", "eng", "pilot", "apply", "rollback", "pilot.py", "python", "-m", "claude_hr.ctl", "uv", "run",
        "sudo", "env", "FOO=1", "&&", ";", "|", "(", ")", "$(", "`", "'", '"', "\\", "\n", "sh", "-c", "echo", "#", "<<EOF",
        "--", "-C", ".", "-o", "x",
    ]  # fmt: skip
    for _ in range(4000):
        command = " ".join(rng.choice(words) for _ in range(rng.randint(1, 16)))
        for tool in ("Bash", "PowerShell"):
            result = hooks.git_risk(command, tool)
            assert result is None or isinstance(result, str)


def test_an_error_inside_the_outward_check_is_no_decision(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(hooks, "_segment_outward", boom)
    assert hooks.git_risk("git push --tags", "Bash") is None
    assert hooks.git_risk("git push --tags", "PowerShell") is None
    assert guard_output(monkeypatch, capsys, "git push --tags") == (0, None)


def test_the_new_check_does_not_load_shlex_for_a_command_without_its_words():
    code = (
        "import sys, claude_hr.hooks as h\n"
        "assert h.git_risk('ls -la', 'Bash') is None\n"
        "assert h.git_risk('npm run build && node x.js', 'Bash') is None\n"
        "assert 'shlex' not in sys.modules\n"
        "assert h.git_risk('git push origin v1.0.0', 'Bash')\n"
        "assert 'shlex' in sys.modules\n"
    )
    env = {
        **__import__("os").environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=60).returncode == 0


@pytest.mark.parametrize("tool", ["PowerShell", "Bash"])
def test_a_no_verify_in_the_middle_of_a_long_command_is_found(monkeypatch, capsys, tool):
    """Until 0.5.2 the backstop saw only the first and last 4 KiB of a command over 8 KiB. The Bash case ends in a lone quote so
    that the word reader cannot parse it and the backstop is the only judge."""
    pad = "a " * 3000
    cmd = f"git commit -m x {pad}--no-verify {pad}"
    if tool == "Bash":
        cmd += " '"
    assert len(cmd) > 8_192
    assert spec_of(guard_output(monkeypatch, capsys, cmd, tool)[1])
    clean = f"git commit -m x {pad}{pad}" + (" '" if tool == "Bash" else "")
    assert guard_output(monkeypatch, capsys, clean, tool) == (0, None)


def test_a_long_run_of_env_words_in_front_of_git_is_judged_in_time_and_still_asks(
    monkeypatch, capsys
):
    """`env env env ... git push --tags`: a pass per `env` word was quadratic (24 KB took 9.5 s, 32 KB ran past the hook's 10 s
    limit, so nothing was asked); it is one pass now."""
    for unit in ("env ", "env -S a ", "env A=1 ", "env -u A "):
        cmd = unit * (60_000 // len(unit)) + "git push --tags"
        assert len(cmd) <= hooks._TOKEN_MAX
        started = time.perf_counter()
        rc, out = guard_output(monkeypatch, capsys, cmd)
        elapsed = time.perf_counter() - started
        assert elapsed < 4, (unit, elapsed)
        assert rc == 0
        assert spec_of(out), unit


@pytest.mark.parametrize("fillers", [0, 15, 16, 17, 40, 1000])
def test_an_env_s_command_line_is_read_however_many_options_stand_before_it(
    monkeypatch, capsys, fillers
):
    """0.5.2 first capped the `env -S` command lines it read at 16, which let a later `env -S 'git push --tags'` hide behind
    sixteen fillers; every one is read."""
    for tail in ("git push --tags", "git commit --no-verify -m x", "git branch -D old"):
        cmd = "env" + " -S -uX" * fillers + f" -S '{tail}'"
        assert spec_of(guard_output(monkeypatch, capsys, cmd)[1]), (fillers, tail)
    clean = "env" + " -S -uX" * fillers + " -S 'git status'"
    assert guard_output(monkeypatch, capsys, clean) == (0, None), fillers


def test_three_layers_of_nesting_that_each_carry_every_kind_of_piece_stay_in_time(
    monkeypatch, capsys
):
    """eval, a command substitution and env -S at every one of the three levels that are followed, each padded: the work stays
    in step with the text (measured 0.4 s at 53 KB)."""
    import shlex

    def layer(inner, pad):
        return f"eval {shlex.quote(inner)} ; echo $({inner}) ; env -S {shlex.quote(inner)} {pad}"

    cmd = "git push --tags"
    for _ in range(3):
        cmd = layer(cmd, "a " * 2_000)
    assert 40_000 < len(cmd) <= hooks._TOKEN_MAX
    started = time.perf_counter()
    rc, out = guard_output(monkeypatch, capsys, cmd)
    assert time.perf_counter() - started < 4
    assert rc == 0 and spec_of(out)
