"""The PRIVATE engineering workspace: `mode = "private"` projects, `eng enroll --private`, the SessionStart auto-enrollment,
`eng unenroll`, and the one promise under all of it: nothing that could be committed or pushed into a client's repository
is ever written.

Everything here runs against real git repositories in temporary folders (the autouse sandbox of conftest.py keeps the
profile, the git configuration and the temporary folder away from the machine's own). The three tests that carry the promise
(`git status` stays empty, git must confirm the ignore before a file exists, the repository's own docs/handoff/CURRENT.md is
never touched) are listed in REVERT_PROOF at the bottom: they fail when the code that makes them true is taken out.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from eng_helpers import commit_all, ctl, git, hook, hook_json, make_repo, write

from claude_hr import gitexclude as G
from claude_hr.eng import enroll as E
from claude_hr.eng import fingerprint as FP
from claude_hr.eng import handoff as HO
from claude_hr.eng import hooks as H
from claude_hr.eng import project as PR
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger

FRAME = H.FRAME
CREATED = "claude-hr created a private engineering workspace for this repository"
PRIVATE_LINE = "Engineering notes for this repository are private (untracked) in .claude/hr/"
PY = sys.executable
PRIVATE_FILES = [
    ".claude/hr-eng.toml",
    ".claude/hr/handoff/CURRENT.md",
    ".claude/hr/handoff/README.md",
    ".claude/hr/lessons/README.md",
    ".claude/hr/plans/README.md",
    ".claude/hr/plans/_template-initiative.md",
    ".claude/hr/decisions/README.md",
]
OPT_OUT = {"CLAUDE_HR_ENGINEERING__AUTO_ENROLL": "0"}


# ---- helpers ----------------------------------------------------------------------------------------------------------
def crash_log() -> Path:
    return Path(os.environ["CLAUDE_HR_HOME"]) / "logs" / "crash.log"


@pytest.fixture(autouse=True)
def _no_hidden_crash(tmp_path, monkeypatch):
    """handle() swallows every exception: a test asserting "nothing happened" must not pass on a crash."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "no-project"))
    yield
    assert not crash_log().exists(), crash_log().read_text(encoding="utf-8")[-2000:]


def snapshot(top: Path) -> dict[str, bytes]:
    """Every file outside .git, by relative path."""
    out = {}
    for path in sorted(top.rglob("*")):
        rel = path.relative_to(top)
        if ".git" in rel.parts or not path.is_file():
            continue
        out[rel.as_posix()] = path.read_bytes()
    return out


def client_repo(tmp_path: Path, name: str = "client", files: dict[str, str] | None = None) -> Path:
    base = {"README.md": "# client\n", "CLAUDE.md": "# Client rules\n- be brief\n"}
    return make_repo(tmp_path / name, {**base, **(files or {})})


def enrol(top: Path, **kw) -> E.PrivateOutcome:
    out = E.enroll_private(top, apply=True, **kw)
    assert out.ok, out.reason
    return out


def start(top: Path, *, session: str = "s1", env: dict | None = None, **payload) -> dict | None:
    body = {"cwd": str(top), "session_id": session, "source": "startup", **payload}
    return H.handle("start", body, env=env)


def text_of(out: dict | None) -> str:
    assert out is not None
    return out["hookSpecificOutput"]["additionalContext"]


def ctl_eng(top: Path, *args: str, rc: int = 0) -> subprocess.CompletedProcess:
    run = ctl("eng", *args, cwd=top)
    assert run.returncode == rc, (args, run.returncode, run.stdout, run.stderr)
    return run


def exclude_text(top: Path) -> str:
    return (top / ".git" / "info" / "exclude").read_text(encoding="utf-8")


def symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create symbolic links")


def link_or_junction_or_skip(link: Path, target: Path) -> None:
    """A symbolic link, or on Windows without the privilege a directory junction (both are links to claude-hr)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("this account cannot create symbolic links")
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True
    )
    if made.returncode != 0:
        pytest.skip("this account can create neither symbolic links nor junctions")


# ---- the project mode ---------------------------------------------------------------------------------------------------
def test_mode_round_trips_through_render_and_load_and_a_tracked_file_has_no_mode_line(tmp_path):
    private = PR.default_project(tmp_path / "x", client="acme", private=True)
    assert private.mode == "private" and private.private
    assert private.layout == PR.PRIVATE_LAYOUT
    text = PR.render_project(private)
    assert 'mode = "private"' in text and 'plans = ".claude/hr/plans"' in text
    write(tmp_path, PR.CONFIG_REL, text)
    assert PR.load_project(tmp_path) == private
    tracked = PR.default_project(tmp_path / "x", client="acme")
    assert tracked.mode == "tracked" and not tracked.private
    assert "mode = " not in PR.render_project(tracked), (
        "today's files stay byte for byte as they were"
    )


def test_a_file_without_a_mode_loads_as_tracked_with_the_old_defaults(tmp_path):
    write(tmp_path, PR.CONFIG_REL, "schema = 1\n[project]\nclient = 'acme'\n")
    cfg = PR.load_project(tmp_path)
    assert cfg.mode == "tracked" and cfg.layout == PR.Layout()


def test_a_private_file_without_a_layout_gets_the_private_layout(tmp_path):
    write(tmp_path, PR.CONFIG_REL, "[project]\nclient = 'acme'\nmode = 'private'\n")
    cfg = PR.load_project(tmp_path)
    assert cfg.layout == PR.PRIVATE_LAYOUT and cfg.evidence_ignore[0] == ".claude/hr/handoff"


@pytest.mark.parametrize("mode", ["'secret'", "1", "true", "''"])
def test_an_unknown_mode_is_refused(tmp_path, mode):
    write(tmp_path, PR.CONFIG_REL, f"[project]\nmode = {mode}\n")
    with pytest.raises(EngError) as info:
        PR.load_project(tmp_path)
    assert info.value.code == "bad-config" and "mode" in str(info.value)


@pytest.mark.parametrize(
    "value,allowed",
    [
        (".claude/hr", True),
        (".claude/hr/plans", True),
        (".claude/hr/a/b", True),
        (".CLAUDE/HR/plans", True),
        (".claude/plans", False),
        (".claude/hrx", False),
        (".claude", False),
        (".claude/hr/../skills", False),
        (".claude/skills/hr", False),
        ("docs/.claude/hr", True),  # not under the top level .claude: an ordinary folder
    ],
)
def test_only_the_private_folder_of_claude_is_a_layout_path(tmp_path, value, allowed):
    write(tmp_path, PR.CONFIG_REL, f"[layout]\nplans = '{value}'\n")
    if allowed:
        assert PR.load_project(tmp_path).layout.plans.lower().endswith(value.lower().strip("/"))
    else:
        with pytest.raises(EngError) as info:
            PR.load_project(tmp_path)
        assert info.value.code == "bad-config"


@pytest.mark.parametrize("key", ["plans", "decisions", "handoff", "lessons"])
@pytest.mark.parametrize("value", ["docs/handoff", "docs/.claude/hr", ".CLAUDE/HR/handoff", "src"])
def test_a_private_project_cannot_name_a_tracked_folder_in_its_layout(tmp_path, key, value):
    """The exclude file covers .claude/hr/ only: a private layout that points elsewhere would write into the repository."""
    write(
        tmp_path,
        PR.CONFIG_REL,
        f"[project]\nclient = 'acme'\nmode = 'private'\n[layout]\n{key} = '{value}'\n",
    )
    with pytest.raises(EngError) as info:
        PR.load_project(tmp_path)
    assert info.value.code == "bad-config"
    assert f"layout.{key}" in str(info.value) and "private" in str(info.value)
    # the same file in a tracked project is fine (only the .claude rules apply there)
    write(tmp_path, PR.CONFIG_REL, f"[project]\nclient = 'acme'\n[layout]\n{key} = 'docs/{key}'\n")
    assert getattr(PR.load_project(tmp_path).layout, key) == f"docs/{key}"


def test_a_private_project_may_keep_its_layout_below_the_private_folder(tmp_path):
    write(
        tmp_path,
        PR.CONFIG_REL,
        "[project]\nmode = 'private'\n[layout]\nplans = '.claude/hr'\nhandoff = '.claude/hr/notes/handoff'\n",
    )
    cfg = PR.load_project(tmp_path)
    assert cfg.layout.plans == ".claude/hr" and cfg.layout.handoff == ".claude/hr/notes/handoff"


# ---- a private enrollment writes nothing the repository can see ---------------------------------------------------------
def test_private_enrollment_writes_only_private_files_and_git_status_stays_empty(tmp_path):
    repo = client_repo(
        tmp_path, files={"docs/plans/existing.md": "# theirs\n", "src/app.py": "x = 1\n"}
    )
    before = snapshot(repo)
    out = enrol(repo)
    assert out.block == "added" and out.exclude == repo / ".git" / "info" / "exclude"
    assert sorted(out.result.written) == sorted(PRIVATE_FILES) and not out.result.errors
    after = snapshot(repo)
    changed = {p for p in after if before.get(p) != after[p]} | (set(before) - set(after))
    assert changed == set(PRIVATE_FILES), (
        "nothing outside .claude/hr/ and .claude/hr-eng.toml was written"
    )
    assert git(repo, "status", "--porcelain") == ""
    git(repo, "add", "-A")
    git(repo, "add", ".")
    assert (
        git(repo, "status", "--porcelain") == ""
        and git(repo, "diff", "--cached", "--name-only") == ""
    )
    git(repo, "commit", "-q", "-a", "-m", "nothing", "--allow-empty")
    assert git(repo, "ls-files").splitlines() == sorted(before)  # only the client's own files
    cfg = PR.load_project(repo)
    assert cfg.private and cfg.layout == PR.PRIVATE_LAYOUT and cfg.github_repo == ""
    assert exclude_text(repo).count(G.BEGIN_MARK) == 1


def test_a_second_private_enrollment_changes_nothing(tmp_path):
    repo = client_repo(tmp_path)
    enrol(repo)
    files = snapshot(repo)
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    again = enrol(repo)
    assert again.block == "already" and again.result.written == [] and not again.result.errors
    assert snapshot(repo) == files and (repo / ".git" / "info" / "exclude").read_bytes() == excl


def test_the_entry_file_and_the_clients_own_docs_are_never_used_or_touched(tmp_path):
    repo = client_repo(
        tmp_path,
        files={
            "docs/plans/2026-01-a.md": "# their plan\n",
            "docs/adr/0001-x.md": "# their adr\n",
            "AGENTS.md": "# agents\n",
        },
    )
    before = {p: b for p, b in snapshot(repo).items()}
    enrol(repo)
    cfg = PR.load_project(repo)
    assert cfg.layout.plans == ".claude/hr/plans" and cfg.layout.decisions == ".claude/hr/decisions"
    after = snapshot(repo)
    for rel, data in before.items():
        assert after[rel] == data, f"{rel} was changed"
    assert not [p for p in after if p.startswith("docs/") and p not in before], (
        "no new file under docs/"
    )
    assert all(
        HO.BLOCK_BEGIN.encode() not in data for rel, data in after.items() if rel.endswith(".md")
    )


def test_private_enrollment_prints_no_commit_advice_and_no_codeowners_note(tmp_path):
    repo = client_repo(tmp_path)
    actions, notes = E.plan_enrollment(repo, private=True)
    joined = "\n".join(notes)
    assert (
        "CODEOWNERS" not in joined
        and "commit and push" not in joined
        and "marked block" not in joined
    )
    assert "nothing to commit" in joined
    assert [a.path for a in actions] == PRIVATE_FILES and all(not a.exists for a in actions)
    run = ctl_eng(repo, "enroll", "--private", "--apply")
    assert "CODEOWNERS" not in run.stdout and "commit them" not in run.stdout
    assert "nothing to commit" in run.stdout


def test_a_private_project_never_gets_the_entry_block_even_when_asked(tmp_path):
    repo = client_repo(tmp_path)
    enrol(repo)
    cfg = PR.load_project(repo)
    assert HO.ensure_entry_block(repo, cfg, apply=True) == "unchanged"
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "# Client rules\n- be brief\n"
    actions, _ = E.plan_enrollment(repo)  # the plan of an already private project stays private
    assert [a.path for a in actions] == PRIVATE_FILES and all(a.exists for a in actions)


def test_a_read_only_exclude_file_makes_it_write_nothing_and_refuse(tmp_path, monkeypatch):
    repo = client_repo(tmp_path)
    path = repo / ".git" / "info" / "exclude"
    before = path.read_bytes()
    before_files = snapshot(repo)
    real = os.access
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: False if Path(p) == path else real(p, mode, **kw)
    )
    out = E.enroll_private(repo, apply=True)
    assert not out.ok and out.code == "exclude" and "read-only" in out.reason
    assert path.read_bytes() == before and snapshot(repo) == before_files
    assert not (repo / ".claude").exists()


def test_a_gitignore_negation_in_the_client_repository_makes_it_write_nothing_and_refuse(tmp_path):
    repo = client_repo(tmp_path, files={".gitignore": "!/.claude/hr/\n"})
    before = (repo / ".git" / "info" / "exclude").read_bytes()
    out = E.enroll_private(repo, apply=True)
    assert not out.ok and out.code == "not-ignored" and "CURRENT.md" in out.reason
    assert not (repo / ".claude").exists(), "git said no, so not one file was created"
    assert (repo / ".git" / "info" / "exclude").read_bytes() == before
    run = ctl_eng(repo, "enroll", "--private", "--apply", rc=2)
    assert (
        run.stderr.startswith("eng: not enrolled, nothing was written")
        and not (repo / ".claude").exists()
    )


def test_a_gitdir_of_the_other_operating_system_makes_it_write_nothing(tmp_path):
    """A work tree whose `.git` file names a folder of the other operating system (a Windows clone read from WSL, or the
    reverse): git cannot read it, so there is no exclude file to trust."""
    folder = tmp_path / "other-os"
    folder.mkdir()
    (folder / ".git").write_text(
        "gitdir: Z:/nowhere/other-os/.git/worktrees/wt\n", encoding="utf-8"
    )
    out = E.enroll_private(folder, apply=True)
    assert not out.ok and out.code == "no-git-dir"
    assert sorted(p.name for p in folder.iterdir()) == [".git"]
    assert E.auto_enroll(folder).status == "skipped"
    assert not (folder / ".claude").exists()


def test_git_missing_makes_it_write_nothing(tmp_path, monkeypatch):
    repo = client_repo(tmp_path)
    before = snapshot(repo)
    from claude_hr import procutil

    monkeypatch.setattr(procutil, "resolve_exe", lambda *a, **k: None)
    out = E.enroll_private(repo, apply=True)
    assert not out.ok and out.code == "git-unavailable"
    assert (
        snapshot(repo) == before and G.block_state(repo / ".git" / "info" / "exclude") == "absent"
    )


def test_a_linked_worktree_enrols_itself_and_shares_the_exclude(tmp_path):
    repo = client_repo(tmp_path)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    out = enrol(wt)
    assert os.path.samefile(out.exclude, repo / ".git" / "info" / "exclude")
    assert (wt / ".claude" / "hr-eng.toml").is_file() and not (repo / ".claude").exists()
    assert git(wt, "status", "--porcelain") == "" and git(repo, "status", "--porcelain") == ""
    again = enrol(repo)  # the main work tree can join too: the block is already there
    assert again.block == "already" and git(repo, "status", "--porcelain") == ""
    assert PR.load_project(repo).private and PR.load_project(wt).private


def test_a_submodule_enrols_or_refuses_cleanly(tmp_path):
    inner = make_repo(tmp_path / "inner")
    outer = client_repo(tmp_path, "outer")
    git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
    commit_all(outer, "add submodule")
    sub = outer / "sub"
    out = E.enroll_private(sub, apply=True)
    if out.ok:
        assert git(sub, "status", "--porcelain") == "" and git(outer, "status", "--porcelain") == ""
        assert (sub / ".claude" / "hr-eng.toml").is_file()
    else:  # a clean refusal is acceptable too: nothing written
        assert not (sub / ".claude").exists()
    assert not (outer / ".claude").exists()


def test_files_tracked_at_the_private_paths_make_it_refuse_before_anything_is_written(tmp_path):
    repo = client_repo(tmp_path, files={".claude/hr/notes.md": "the client's own file\n"})
    before = snapshot(repo)
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    out = E.enroll_private(repo, apply=True)
    assert not out.ok and out.code == "tracked" and ".claude/hr/notes.md" in out.reason
    assert snapshot(repo) == before and (repo / ".git" / "info" / "exclude").read_bytes() == excl


def test_a_committed_hr_eng_toml_is_a_tracked_enrollment_nobody_enrols_over(tmp_path):
    """A client repository that already commits .claude/hr-eng.toml: it is treated as tracked (it loads as before), the
    hook does not enrol, and no exclude entry is written for it."""
    repo = client_repo(
        tmp_path, files={".claude/hr-eng.toml": "schema = 1\n[project]\nclient = 'theirs'\n"}
    )
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    assert PR.load_project(repo).mode == "tracked"
    result = E.auto_enroll(repo)
    assert result.status == "skipped" and result.reason == "already enrolled" and not result.marker
    assert (repo / ".git" / "info" / "exclude").read_bytes() == excl
    assert not (repo / ".claude" / "hr").exists() and not G.has_no_auto(repo / ".git")
    out = text_of(start(repo))
    assert PRIVATE_LINE not in out and CREATED not in out and out.splitlines()[0] == FRAME
    explicit = E.enroll_private(repo, apply=True)
    assert not explicit.ok and explicit.code == "tracked"
    run = ctl_eng(repo, "enroll", "--private", "--apply", rc=2)
    assert "tracked" in run.stderr and (repo / ".git" / "info" / "exclude").read_bytes() == excl


def test_tracked_enrollment_the_old_way_is_untouched(tmp_path):
    repo = client_repo(tmp_path, files={"docs/plans/a.md": "# a\n"})
    ctl_eng(repo, "enroll", "--apply")
    cfg = PR.load_project(repo)
    assert (
        cfg.mode == "tracked"
        and cfg.layout.plans == "docs/plans"
        and cfg.layout.entry == "CLAUDE.md"
    )
    assert HO.BLOCK_BEGIN in (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert G.BEGIN_MARK not in exclude_text(repo)
    status = git(repo, "status", "--porcelain")
    assert ".claude/" in status and "docs/handoff/" in status, (
        "tracked files are visible to git, as before"
    )
    assert "mode = " not in (repo / PR.CONFIG_REL).read_text(encoding="utf-8")
    again = ctl_eng(repo, "enroll", "--apply")
    assert "already enrolled" in again.stdout


def test_a_tracked_project_and_a_private_one_refuse_each_others_command(tmp_path):
    tracked = client_repo(tmp_path, "tracked")
    ctl_eng(tracked, "enroll", "--apply")
    run = ctl_eng(tracked, "enroll", "--private", rc=2)
    assert "enrolled as tracked" in run.stderr and "git rm" in run.stderr
    private = client_repo(tmp_path, "private")
    ctl_eng(private, "enroll", "--private", "--apply")
    run = ctl_eng(private, "enroll", rc=2)
    assert "enrolled privately" in run.stderr and "eng unenroll" in run.stderr
    run = ctl_eng(private, "enroll", "--apply", rc=2)
    assert "eng unenroll" in run.stderr
    run = ctl_eng(tracked, "enroll", "--repair", rc=2)
    assert "--private" in run.stderr


def test_the_fingerprint_and_the_evidence_do_not_see_the_private_files(tmp_path):
    repo = client_repo(tmp_path, files={"src/app.py": "x = 1\n"})
    enrol(repo)
    first = FP.fingerprint(repo)
    write(repo, ".claude/hr/plans/p.md", "# plan\n")
    write(repo, ".claude/hr/handoff/state.json", "{}\n")
    write(
        repo,
        ".claude/hr-eng.toml",
        (repo / ".claude" / "hr-eng.toml").read_text(encoding="utf-8") + "# edited\n",
    )
    assert FP.fingerprint(repo) == first, "private notes are no part of what was tested"
    write(repo, "src/app.py", "x = 2\n")
    assert FP.fingerprint(repo) != first


# ---- the explicit commands -----------------------------------------------------------------------------------------------
def test_enroll_private_dry_run_writes_nothing_then_apply_then_a_second_apply(tmp_path):
    repo = client_repo(tmp_path)
    before = snapshot(repo)
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    dry = ctl_eng(repo, "enroll", "--private")
    assert "dry run" in dry.stdout and ".claude/hr/handoff/CURRENT.md" in dry.stdout
    assert snapshot(repo) == before and (repo / ".git" / "info" / "exclude").read_bytes() == excl
    done = ctl_eng(repo, "enroll", "--private", "--apply")
    assert "exclude  added" in done.stdout and "enrolled privately" in done.stdout
    assert git(repo, "status", "--porcelain") == ""
    again = ctl_eng(repo, "enroll", "--private", "--apply")
    assert "already enrolled privately" in again.stdout
    as_json = json.loads(ctl_eng(repo, "enroll", "--private", "--json").stdout)
    assert as_json["mode"] == "private" and as_json["changes"] is False


def test_doctor_checks_the_private_folder_every_time_and_repair_puts_it_back(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    first = ctl_eng(repo, "doctor").stdout
    assert "[ok    ] private" in first and "codeowners" not in first
    assert "plugin:" in first and "profile" not in first
    G.remove_block(repo / ".git" / "info" / "exclude")
    assert git(repo, "status", "--porcelain") != "", "the folder is visible now"
    sick = ctl_eng(repo, "doctor", rc=1).stdout
    assert "[fail  ] private" in sick and "eng enroll --private --repair" in sick
    fixed = ctl_eng(repo, "enroll", "--private", "--repair")
    assert "git confirms" in fixed.stdout
    assert git(repo, "status", "--porcelain") == ""
    assert "[ok    ] private" in ctl_eng(repo, "doctor").stdout


def test_doctor_of_a_tracked_project_still_has_its_codeowners_item(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--apply")
    out = ctl_eng(repo, "doctor").stdout
    assert "codeowners" in out and "private:" not in out


def test_status_and_handoff_say_private_nothing_to_commit(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    status = ctl_eng(repo, "status")
    assert "mode: private" in status.stdout
    assert json.loads(ctl_eng(repo, "status", "--json").stdout)["project"]["mode"] == "private"
    ctl_eng(repo, "work", "new", "W1", "--objective", "ship it", "--criterion", "it works")
    written = ctl_eng(repo, "handoff", "write")
    assert (
        "private: nothing to commit" in written.stdout
        and "committing and pushing" not in written.stdout
    )
    assert (repo / ".claude/hr/handoff/state.json").is_file()
    check = ctl_eng(repo, "handoff", "check")
    assert "private handoff is up to date" in check.stdout
    ctl_eng(repo, "work", "next", "W1", "do the next thing")
    behind = ctl_eng(repo, "handoff", "check", rc=1)
    assert "private handoff is behind" in behind.stdout and "commit" not in behind.stdout.replace(
        "nothing to commit", ""
    )
    assert git(repo, "status", "--porcelain") == ""


def test_the_help_lists_unenroll_and_the_private_flags(tmp_path):
    top = ctl("eng", "--help", cwd=tmp_path)
    assert top.returncode == 0 and "unenroll" in top.stdout
    enroll = ctl("eng", "enroll", "--help", cwd=tmp_path)
    assert "--private" in enroll.stdout and "--repair" in enroll.stdout
    unenroll = ctl("eng", "unenroll", "--help", cwd=tmp_path)
    for flag in ("--apply", "--purge", "--yes", "--no-auto"):
        assert flag in unenroll.stdout, flag


# ---- unenroll ---------------------------------------------------------------------------------------------------------------
def test_unenroll_dry_run_changes_nothing(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    before = snapshot(repo)
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    dry = ctl_eng(repo, "unenroll")
    assert "would delete: .claude/hr-eng.toml" in dry.stdout and "dry run" in dry.stdout
    assert "--no-auto" in dry.stdout, "it says the next session enrols again unless told not to"
    assert snapshot(repo) == before and (repo / ".git" / "info" / "exclude").read_bytes() == excl


def test_unenroll_apply_keeps_the_folder_and_keeps_it_out_of_git(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    write(repo, ".claude/hr/plans/mine.md", "# my plan\n")
    done = ctl_eng(repo, "unenroll", "--apply")
    assert "deleted .claude/hr-eng.toml" in done.stdout and "kept .claude/hr/" in done.stdout
    assert not (repo / ".claude" / "hr-eng.toml").exists()
    assert (repo / ".claude/hr/plans/mine.md").read_text(encoding="utf-8") == "# my plan\n"
    assert git(repo, "status", "--porcelain") == "", "the kept folder is still excluded"
    assert exclude_text(repo).count(
        "/.claude/hr/"
    ) == 1 and "/.claude/hr-eng.toml" not in exclude_text(repo)
    assert PR.load_project(repo) is None


def test_unenroll_purge_deletes_the_folder_and_the_whole_block_but_keeps_the_ledger_without_yes(
    tmp_path,
):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    ctl_eng(repo, "work", "new", "W1", "--objective", "ship it", "--criterion", "it works")
    ledger = (
        Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "claude-hr-eng"
    )
    assert ledger.is_dir()
    done = ctl_eng(repo, "unenroll", "--apply", "--purge")
    assert "deleted .claude/hr/" in done.stdout
    assert not (repo / ".claude").exists(), "the emptied .claude folder goes too"
    assert G.BEGIN_MARK not in exclude_text(repo)
    assert ledger.is_dir(), "the ledger needs --yes"
    ctl_eng(repo, "enroll", "--private", "--apply")
    assert "add --yes to delete it too" in ctl_eng(repo, "unenroll", "--purge").stdout
    gone = ctl_eng(repo, "unenroll", "--apply", "--purge", "--yes")
    assert "deleted the ledger" in gone.stdout and not ledger.exists()


def test_unenroll_yes_without_purge_is_refused(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    run = ctl_eng(repo, "unenroll", "--yes", "--apply", rc=2)
    assert "--purge" in run.stderr and (repo / ".claude" / "hr-eng.toml").is_file()


def test_unenroll_refuses_a_tracked_project_and_a_folder_with_no_enrollment(tmp_path):
    tracked = client_repo(tmp_path, "tracked")
    ctl_eng(tracked, "enroll", "--apply")
    before = snapshot(tracked)
    run = ctl_eng(tracked, "unenroll", "--apply", rc=2)
    assert "tracked project: nothing private to remove; use git rm" in run.stderr
    assert snapshot(tracked) == before
    bare = client_repo(tmp_path, "bare")
    run = ctl_eng(bare, "unenroll", "--apply", rc=2)
    assert "no engineering enrollment" in run.stderr and "--no-auto" in run.stderr
    assert not (bare / ".claude").exists()


def test_unenroll_no_auto_stops_the_hook_from_enrolling_again(tmp_path):
    repo = client_repo(tmp_path)
    assert CREATED in text_of(start(repo))  # the hook enrolled it
    ctl_eng(repo, "unenroll", "--apply", "--no-auto")
    assert G.has_no_auto(repo / ".git") and not (repo / ".claude" / "hr-eng.toml").exists()
    assert start(repo, session="s2") is None
    assert not (repo / ".claude" / "hr-eng.toml").exists()
    # an explicit enrollment still works, and the marker does not stop an enrolled project
    ctl_eng(repo, "enroll", "--private", "--apply")
    assert PRIVATE_LINE in text_of(start(repo, session="s3"))


def test_unenroll_without_no_auto_lets_the_next_session_enrol_again_and_reuse_the_kept_folder(
    tmp_path,
):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    write(repo, ".claude/hr/plans/mine.md", "# my plan\n")
    ctl_eng(repo, "unenroll", "--apply")
    assert CREATED in text_of(start(repo))
    assert (repo / ".claude/hr/plans/mine.md").read_text(encoding="utf-8") == "# my plan\n"
    assert PR.load_project(repo).private and git(repo, "status", "--porcelain") == ""


def test_unenroll_no_auto_alone_on_a_repository_that_was_never_enrolled_only_places_the_marker(
    tmp_path,
):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "unenroll", "--apply", "--no-auto")
    assert G.has_no_auto(repo / ".git") and not (repo / ".claude").exists()
    assert G.BEGIN_MARK not in exclude_text(repo)


def test_a_later_purge_cleans_up_what_a_plain_unenroll_kept(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    ctl_eng(repo, "unenroll", "--apply", "--no-auto")
    assert (repo / ".claude" / "hr").is_dir() and "/.claude/hr/" in exclude_text(repo)
    ctl_eng(repo, "unenroll", "--apply", "--purge")
    assert not (repo / ".claude").exists() and G.BEGIN_MARK not in exclude_text(repo)
    assert G.has_no_auto(repo / ".git"), "the purge does not undo the decision not to enrol"


# ---- auto-enrollment: the hook --------------------------------------------------------------------------------------------------
def test_the_first_session_enrols_privately_and_says_so_exactly_once(tmp_path):
    repo = client_repo(tmp_path)
    before = snapshot(repo)
    out = text_of(start(repo))
    lines = out.splitlines()
    assert lines[0] == FRAME and lines[1].startswith(CREATED), lines[:3]
    assert out.count(CREATED) == 1 and PRIVATE_LINE not in out
    assert (
        ".claude/hr/ and .claude/hr-eng.toml, both listed in .git/info/exclude (nothing to commit)"
        in lines[1]
    )
    assert lines[1].endswith("Remove it with: claude-hr-ctl eng unenroll.")
    assert len(out) <= H.INJECT_MAX
    after = snapshot(repo)
    assert set(after) - set(before) == set(PRIVATE_FILES)
    assert git(repo, "status", "--porcelain") == ""
    # a later session: the one private line instead, never the created line again
    again = text_of(start(repo, session="s2"))
    assert again.count(PRIVATE_LINE) == 1 and CREATED not in again
    assert ".claude/hr/handoff/CURRENT.md" in again and len(again) <= H.INJECT_MAX
    assert snapshot(repo) == after


def test_the_whole_hook_through_the_real_entry_point_enrols_a_repository(tmp_path):
    repo = client_repo(tmp_path)
    result = hook("start", {"session_id": "e1", "source": "startup"}, cwd=repo)
    assert result.returncode == 0, result.stderr
    assert CREATED in hook_json(result)["hookSpecificOutput"]["additionalContext"]
    assert git(repo, "status", "--porcelain") == ""
    result = hook("start", {"session_id": "e2", "source": "resume"}, cwd=repo / ".claude")
    assert PRIVATE_LINE in hook_json(result)["hookSpecificOutput"]["additionalContext"]


def test_the_first_session_stays_within_a_small_cap_with_the_created_line_and_long_state(tmp_path):
    """The created line (first session only) together with a long pre-existing state, under a cap of 400 characters."""
    repo = client_repo(tmp_path)
    with Ledger.open(repo, create=True) as led:
        led.new_work("W1", "x" * 600, ["y" * 300], next_step="z" * 300)
    out = text_of(start(repo, env={"CLAUDE_HR_ENGINEERING__INJECT_CHARS": "400"}))
    lines = out.splitlines()
    assert len(out) <= 400 and lines[0] == FRAME and lines[1].startswith(CREATED), lines[:3]
    assert (repo / ".claude" / "hr-eng.toml").is_file(), (
        "the cap trims the text, never the enrollment"
    )
    assert git(repo, "status", "--porcelain") == ""


def test_the_injection_of_a_later_session_stays_within_the_cap_with_long_state(tmp_path):
    repo = client_repo(tmp_path)
    start(repo)
    with Ledger.open(repo, create=True) as led:
        led.new_work("W1", "x" * 600, ["y" * 300], next_step="z" * 300)
    out = text_of(start(repo, session="s9", env={"CLAUDE_HR_ENGINEERING__INJECT_CHARS": "800"}))
    assert len(out) <= 800 and out.splitlines()[0] == FRAME
    full = text_of(start(repo, session="s10"))
    assert len(full) <= H.INJECT_MAX and PRIVATE_LINE in full


def test_the_environment_turns_auto_enrollment_off_and_nothing_is_written_or_marked(tmp_path):
    repo = client_repo(tmp_path)
    before = snapshot(repo)
    excl = (repo / ".git" / "info" / "exclude").read_bytes()
    assert start(repo, env=OPT_OUT) is None
    assert snapshot(repo) == before and (repo / ".git" / "info" / "exclude").read_bytes() == excl
    assert not G.has_no_auto(repo / ".git"), (
        "an opt-out for the whole machine is not a decision about this repository"
    )
    result = hook("start", {"session_id": "o1"}, cwd=repo, env=OPT_OUT)
    assert (result.returncode, result.stdout) == (0, "")
    assert snapshot(repo) == before
    assert CREATED in text_of(start(repo, session="s2")), "and turning it back on works"


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "OFF"])
def test_every_false_spelling_turns_it_off(tmp_path, value):
    repo = client_repo(tmp_path)
    assert start(repo, env={"CLAUDE_HR_ENGINEERING__AUTO_ENROLL": value}) is None
    assert not (repo / ".claude").exists()


def assert_declined(repo: Path, *, marker: bool = True) -> None:
    assert (
        not (repo / ".claude" / "hr-eng.toml").exists() and not (repo / ".claude" / "hr").exists()
    )
    assert G.BEGIN_MARK not in exclude_text(repo)
    assert G.has_no_auto(repo / ".git") is marker


def test_condition_the_home_folder(tmp_path):
    home = Path(os.environ["CLAUDE_HR_USER_HOME"])
    make_repo(home)  # a dotfiles repository in the home folder
    assert start(home) is None
    assert_declined(home)
    assert E.auto_enroll(home).status == "skipped"


def test_condition_a_folder_that_contains_the_home_folder(tmp_path):
    outer = make_repo(tmp_path / "outer")
    assert E._auto_blocked(outer) == "", "a plain parent of nothing"
    home = Path(os.environ["CLAUDE_HR_USER_HOME"])
    assert E._auto_blocked(home.parent) == "the home folder", (
        "tmp_path itself holds the sandbox home"
    )


def test_condition_claudes_and_claude_hrs_own_folders(tmp_path):
    for base in (Path(os.environ["CLAUDE_CONFIG_DIR"]), Path(os.environ["CLAUDE_HR_HOME"])):
        repo = make_repo(base / "plugins" / "some-clone")
        assert start(repo) is None
        assert_declined(repo)


def test_condition_a_folder_of_several_repositories(tmp_path):
    many = make_repo(tmp_path / "many")
    for number in range(4):
        make_repo(many / f"child{number}")
    assert start(many) is None
    assert_declined(many)
    few = make_repo(tmp_path / "few")
    for number in range(3):
        make_repo(few / f"child{number}")
    assert CREATED in text_of(start(few)), "three nested repositories are still a project"


def test_condition_the_system_temporary_folder(tmp_path, monkeypatch):
    import tempfile

    repo = make_repo(tmp_path / "pretend-temp")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(repo))
    assert start(repo) is None
    assert_declined(repo)


def test_condition_a_file_system_root():
    assert E._auto_blocked(Path(Path.cwd().anchor)) == "a file system root"


def test_condition_an_existing_toml_is_left_alone_and_not_marked(tmp_path):
    repo = client_repo(tmp_path)
    write(repo, PR.CONFIG_REL, "schema = 1\n[project]\nclient = 'mine'\n")
    result = E.auto_enroll(repo)
    assert (result.status, result.reason, result.marker) == ("skipped", "already enrolled", False)
    assert G.BEGIN_MARK not in exclude_text(repo) and not (repo / ".claude" / "hr").exists()


def test_condition_the_repository_has_its_own_handoff(tmp_path):
    repo = client_repo(tmp_path, files={"docs/handoff/CURRENT.md": "# the owner's own handoff\n"})
    before = snapshot(repo)
    assert start(repo) is None
    assert snapshot(repo) == before, "the owner's handoff convention is left alone"
    assert_declined(repo)
    ctl_eng(repo, "enroll", "--apply")  # and the old way is still there for it
    assert PR.load_project(repo).mode == "tracked"
    assert (repo / "docs/handoff/CURRENT.md").read_text(
        encoding="utf-8"
    ) == "# the owner's own handoff\n"


def test_condition_the_no_auto_marker(tmp_path):
    repo = client_repo(tmp_path)
    assert G.write_no_auto(repo / ".git")
    before = snapshot(repo)
    assert start(repo) is None
    assert snapshot(repo) == before and G.BEGIN_MARK not in exclude_text(repo)


def test_condition_a_folder_that_is_not_writable(tmp_path, monkeypatch):
    repo = client_repo(tmp_path)
    real = os.access
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: False if Path(p) == repo else real(p, mode, **kw)
    )
    assert start(repo) is None
    assert_declined(repo)


def test_condition_a_claude_folder_that_is_a_link(tmp_path):
    repo = client_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    symlink_or_skip(repo / ".claude", elsewhere)
    assert start(repo) is None
    assert list(elsewhere.iterdir()) == []
    assert G.BEGIN_MARK not in exclude_text(repo)


def test_condition_not_a_git_work_tree(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert start(plain) is None
    assert list(plain.iterdir()) == []
    assert E.auto_enroll(plain).reason == "not inside a git work tree"


def test_condition_a_repository_whose_exclude_cannot_be_trusted_is_declined_with_the_marker(
    tmp_path,
):
    repo = client_repo(tmp_path, files={".gitignore": "!/.claude/hr/\n"})
    assert start(repo) is None
    assert not (repo / ".claude").exists()
    assert G.has_no_auto(repo / ".git"), "a declined repository costs the Python start once"
    assert G.BEGIN_MARK not in exclude_text(repo)


def test_a_declined_repository_is_not_tried_again(tmp_path, monkeypatch):
    repo = client_repo(tmp_path, files={"docs/handoff/CURRENT.md": "# theirs\n"})
    assert start(repo) is None and G.has_no_auto(repo / ".git")

    def boom(*a, **k):
        raise AssertionError("a declined repository must not be examined again")

    monkeypatch.setattr(E, "enroll_private", boom)
    monkeypatch.setattr(E, "_auto_blocked", boom)
    assert start(repo, session="s2") is None
    assert E.auto_enroll(repo).reason.startswith("declined")


def test_auto_enrollment_works_from_a_subfolder_and_from_a_linked_worktree(tmp_path):
    repo = client_repo(tmp_path, files={"src/pkg/mod.py": "x = 1\n"})
    out = text_of(start(repo / "src" / "pkg"))
    assert CREATED in out and (repo / ".claude" / "hr-eng.toml").is_file()
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    side = text_of(start(wt, session="w1"))
    assert CREATED in side, (
        "each work tree has its own .claude folder (the exclude entry is shared)"
    )
    assert git(wt, "status", "--porcelain") == "" and git(repo, "status", "--porcelain") == ""


def test_the_auto_enrollment_step_is_fast(tmp_path):
    import time

    repo = client_repo(tmp_path)
    began = time.perf_counter()
    result = E.auto_enroll(repo)
    elapsed = time.perf_counter() - began
    assert result.status == "enrolled" and elapsed < 5.0, (
        elapsed
    )  # the hook's own timeout is 10 s; the target is 0.5 s


def test_a_session_start_check_that_git_still_ignores_the_folder(tmp_path):
    repo = client_repo(tmp_path)
    start(repo)
    snap = snapshot(repo)
    G.remove_block(repo / ".git" / "info" / "exclude")
    out = text_of(start(repo, session="s2"))
    assert "WARNING" in out and "eng enroll --private --repair" in out and PRIVATE_LINE not in out
    assert "Write no further files there" in out
    assert snapshot(repo) == snap, "it wrote nothing while the folder was visible"
    ctl_eng(repo, "enroll", "--private", "--repair")
    assert PRIVATE_LINE in text_of(start(repo, session="s3"))


# ---- a brand-new private project is quiet ------------------------------------------------------------------------------------------
def test_a_new_private_project_with_no_plan_and_no_work_item_is_quiet(tmp_path):
    repo = client_repo(tmp_path)
    start(repo)
    stopped = H.handle(
        "stop",
        {
            "cwd": str(repo),
            "session_id": "s1",
            "last_assistant_message": "All done, everything is complete.",
        },
    )
    assert stopped is None, "Stop adds nothing and does not block"
    question = {
        "cwd": str(repo),
        "session_id": "s1",
        "prompt": "How does the login flow work here?",
    }
    assert H.handle("prompt", question) is None
    big = (
        "Please implement a new export feature for the reports page with filters, sorting and a csv download "
        "option, and add tests for it as well"
    )
    nudge = H.handle("prompt", {"cwd": str(repo), "session_id": "s1", "prompt": big})
    assert nudge is not None
    line = nudge["hookSpecificOutput"]["additionalContext"]
    assert (
        "no active work item" in line and "PLAN_MISSING" not in line and len(line.splitlines()) == 1
    )
    assert H.handle("prompt", {"cwd": str(repo), "session_id": "s1", "prompt": big}) is None, (
        "once per session"
    )
    with Ledger.open(repo) as led:
        assert led.list_work(here_only=False) == []
    status = ctl_eng(repo, "status")
    assert "PLAN_MISSING" not in status.stdout and "plan: none" in status.stdout


# ---- the handoff of a private project is recovered from its own folder -------------------------------------------------------------------
def test_recovery_names_the_private_handoff_folder(tmp_path):
    first = client_repo(tmp_path, "first")
    enrol(first)
    cfg = PR.load_project(first)
    with Ledger.open(first, create=True) as led:
        led.new_work("W1", "ship the widget", ["it works"], next_step="build it")
        from claude_hr.eng import state as S

        HO.write_handoff(first, cfg, S.export_state(led), None)
    second = client_repo(tmp_path, "second")
    for rel in (PR.CONFIG_REL, ".claude/hr/handoff/state.json", ".claude/hr/handoff/CURRENT.md"):
        write(second, rel, (first / rel).read_text(encoding="utf-8"))
    G.prepare_private(second)
    out = text_of(start(second, session="fresh"))
    assert "Recovered from .claude/hr/handoff/state.json: W1" in out
    assert "docs/handoff" not in out


def test_the_tracked_recovery_line_still_names_docs_handoff(tmp_path):
    first = client_repo(tmp_path, "first")
    ctl_eng(first, "enroll", "--apply")
    cfg = PR.load_project(first)
    with Ledger.open(first, create=True) as led:
        led.new_work("W1", "ship the widget", ["it works"], next_step="build it")
        from claude_hr.eng import state as S

        HO.write_handoff(first, cfg, S.export_state(led), None)
    commit_all(first, "handoff")
    second = tmp_path / "second"
    subprocess.run(["git", "clone", "-q", str(first), str(second)], check=True, capture_output=True)
    out = text_of(start(second, session="fresh"))
    assert "Recovered from docs/handoff/state.json: W1" in out and CREATED not in out


# ---- the verify recipe stays out of git status wherever the workflow itself writes it ------------------------------------------------
def test_nothing_in_a_private_enrollment_writes_the_verify_recipe(tmp_path):
    repo = client_repo(tmp_path)
    enrol(repo)
    assert not (repo / ".claude" / "hr-verify.toml").exists()
    assert "hr-verify.toml" not in " ".join(snapshot(repo))


# ---- revert proof -------------------------------------------------------------------------------------------------------------------------
REVERT_PROOF = (
    "test_private_enrollment_writes_only_private_files_and_git_status_stays_empty",
    "test_a_gitignore_negation_in_the_client_repository_makes_it_write_nothing_and_refuse",
    "test_condition_the_repository_has_its_own_handoff",
)


# ---- the review fixes -----------------------------------------------------------------------------------------------------
def test_unenroll_purge_refuses_to_delete_what_the_repository_tracks(tmp_path):
    """A repository that commits .claude/hr/... (and a hr-eng.toml that says private) owns those files."""
    repo = client_repo(
        tmp_path,
        files={
            ".claude/hr/x.md": "client file\n",
            ".claude/hr-eng.toml": "[project]\nmode = 'private'\n",
        },
    )
    before = snapshot(repo)
    for extra in ([], ["--apply"]):
        run = ctl_eng(repo, "unenroll", "--purge", *extra, rc=2)
        assert "tracks files" in run.stderr and ".claude/hr" in run.stderr
        assert snapshot(repo) == before
    only_folder = client_repo(tmp_path, "b", files={".claude/hr/x.md": "client file\n"})
    before = snapshot(only_folder)
    run = ctl_eng(only_folder, "unenroll", "--purge", "--apply", rc=2)
    assert "tracks files" in run.stderr and snapshot(only_folder) == before
    assert git(only_folder, "status", "--porcelain") == ""


def test_unenroll_refuses_the_deletion_when_git_cannot_say_what_is_tracked(tmp_path, monkeypatch):
    from claude_hr.eng import cli

    repo = client_repo(tmp_path)
    enrol(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(G, "tracked_conflicts", lambda top: ([], "git ls-files failed (124)"))
    code = cli.main(["unenroll", "--purge", "--apply"])
    assert code == 2
    assert (repo / ".claude" / "hr-eng.toml").is_file() and (repo / ".claude" / "hr").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="a POSIX-only property (symlinks, modes)")
def test_purge_never_changes_the_mode_of_a_file_a_link_points_at(tmp_path):
    """shutil.rmtree's error handler used to chmod the failing path; chmod follows a link to its TARGET on POSIX."""
    if os.geteuid() == 0:
        pytest.skip("root can delete from a read-only folder, so the handler is never reached")
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    outside = tmp_path / "outside-secret"
    outside.write_text("key\n", encoding="utf-8")
    outside.chmod(0o600)
    sub = repo / ".claude" / "hr" / "x"
    sub.mkdir()
    os.symlink(outside, sub / "k")
    sub.chmod(0o555)  # unlinking k fails: the folder is not writable
    try:
        ctl_eng(repo, "unenroll", "--apply", "--purge", rc=2)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o600
        assert outside.read_text(encoding="utf-8") == "key\n"
    finally:
        sub.chmod(0o755)


def test_unenroll_never_deletes_through_a_claude_folder_that_is_a_link(tmp_path):
    """A committed `.claude` link must not turn `eng unenroll` into a delete of a file outside the repository."""
    repo = client_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    private = PR.default_project(tmp_path / "x", client="acme", private=True)
    (elsewhere / "hr-eng.toml").write_text(PR.render_project(private), encoding="utf-8")
    bystander = elsewhere / "settings.json"
    bystander.write_text("{}\n", encoding="utf-8")
    link_or_junction_or_skip(repo / ".claude", elsewhere)
    for extra in ((), ("--purge", "--yes")):
        run = ctl_eng(repo, "unenroll", "--apply", *extra, rc=2)
        assert "link" in (run.stdout + run.stderr).lower()
        assert (elsewhere / "hr-eng.toml").is_file() and bystander.is_file()
        assert (repo / ".claude").exists()
    dry = ctl_eng(repo, "unenroll", rc=2)
    assert "link" in (dry.stdout + dry.stderr).lower()


def test_the_second_work_tree_keeps_the_exclude_block_when_the_first_unenrols(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    ctl_eng(wt, "enroll", "--private", "--apply")
    block = exclude_text(repo)
    assert G.BEGIN_MARK in block
    # the shared block is not touched while the main tree still has its private folder: dry run, apply, apply with purge
    plan = ctl_eng(wt, "unenroll", "--purge")
    assert "another work tree of this clone still has a private workspace" in plan.stdout
    for args in (["--apply"], ["--apply", "--purge"]):
        run = ctl_eng(wt, "unenroll", *args)
        assert "left the claude-hr block" in run.stdout, run.stdout
        assert exclude_text(repo) == block
        assert git(repo, "status", "--porcelain") == ""
        ctl_eng(wt, "enroll", "--private", "--apply")
    # the other direction; and once the last one leaves, the block goes
    ctl_eng(repo, "unenroll", "--apply", "--purge")
    assert exclude_text(repo) == block, "the linked work tree still uses it"
    assert git(wt, "status", "--porcelain") == ""
    ctl_eng(wt, "unenroll", "--apply", "--purge")
    assert G.BEGIN_MARK not in exclude_text(repo)


def test_a_work_tree_that_keeps_only_its_folder_leaves_the_other_ones_config_excluded(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    ctl_eng(wt, "enroll", "--private", "--apply")
    ctl_eng(wt, "unenroll", "--apply")  # keeps wt's folder; the main tree keeps its config
    assert "/.claude/hr-eng.toml" in exclude_text(repo)
    assert git(repo, "status", "--porcelain") == ""


def test_git_that_cannot_list_the_work_trees_leaves_the_block_alone(tmp_path, monkeypatch):
    from claude_hr.eng import cli

    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    block = exclude_text(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(G, "worktree_tops", lambda top: None)
    assert cli.main(["unenroll", "--apply", "--purge"]) == 0
    assert exclude_text(repo) == block and not (repo / ".claude" / "hr-eng.toml").exists()


def test_a_purge_keeps_an_earlier_no_auto_opt_out_and_names_it(tmp_path):
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    ctl_eng(repo, "unenroll", "--apply", "--no-auto")
    assert G.has_no_auto(repo / ".git")
    ctl_eng(repo, "enroll", "--private", "--apply")
    with Ledger.open(repo, create=True) as led:
        led.new_work("W1", "something", ["c"], next_step="x")
    ledger = repo / ".git" / G.STATE_FOLDER
    plan = ctl_eng(repo, "unenroll", "--purge", "--yes").stdout
    assert "the no-auto marker stays" in plan
    done = ctl_eng(repo, "unenroll", "--apply", "--purge", "--yes").stdout
    assert "deleted the ledger" in done and "kept the no-auto marker" in done
    assert sorted(p.name for p in ledger.iterdir()) == [G.NO_AUTO_NAME]
    assert start(repo, session="s2") is None, "and the next session does not enrol the clone again"
    assert not (repo / ".claude" / "hr-eng.toml").exists()


# ---- transient and permanent refusals of the hook -----------------------------------------------------------------------------
def slow_check_ignore(monkeypatch) -> None:
    real = G._git

    def slow(top, *args, **kw):
        if args and args[0] == "check-ignore":
            return 124, b"", b"git timed out after 5s"
        return real(top, *args, **kw)

    monkeypatch.setattr(G, "_git", slow)


def test_a_slow_git_is_a_transient_refusal_no_marker_one_line_and_the_next_session_tries_again(
    tmp_path, monkeypatch
):
    repo = client_repo(tmp_path)
    before = snapshot(repo)
    with monkeypatch.context() as patch:
        slow_check_ignore(patch)
        result = E.auto_enroll(repo)
        assert result.status == "skipped" and result.transient and not result.marker
        out = text_of(start(repo))
    lines = out.splitlines()
    assert lines[0] == FRAME and len(lines) == 2 and "next session tries again" in lines[1]
    assert "timed out" not in out, "the text git printed is not repeated in the injection"
    assert not G.has_no_auto(repo / ".git") and snapshot(repo) == before
    assert G.BEGIN_MARK not in exclude_text(repo)
    assert CREATED in text_of(start(repo, session="s2")), "the next session enrols it"


def test_git_missing_from_the_hooks_path_is_transient_too(tmp_path, monkeypatch):
    repo = client_repo(tmp_path)
    monkeypatch.setattr(G, "_git", lambda *a, **k: (127, b"", b"git: not found on PATH"))
    result = E.auto_enroll(repo)
    assert result.status == "skipped" and result.transient and not G.has_no_auto(repo / ".git")
    assert not (repo / ".claude").exists()


def test_a_read_only_exclude_file_is_transient(tmp_path, monkeypatch):
    repo = client_repo(tmp_path)
    monkeypatch.setattr(G, "_writable", lambda path: f"{path} is read-only")
    result = E.auto_enroll(repo)
    assert result.status == "skipped" and result.transient and not result.marker
    assert not G.has_no_auto(repo / ".git") and not (repo / ".claude").exists()


@pytest.mark.parametrize(
    "files",
    [
        {".gitignore": "!/.claude/hr/\n"},
        {".claude/hr/x.md": "theirs\n"},
        {"docs/handoff/CURRENT.md": "# t\n"},
    ],
)
def test_a_permanent_refusal_still_places_the_marker(tmp_path, files):
    repo = client_repo(tmp_path, files=files)
    result = E.auto_enroll(repo)
    assert result.status == "skipped" and result.marker and not result.transient
    assert G.has_no_auto(repo / ".git")


def test_purge_still_deletes_a_read_only_file_in_the_private_folder(tmp_path):
    """Windows refuses to delete a file with the read-only attribute: the error handler clears it first (and only there)."""
    repo = client_repo(tmp_path)
    ctl_eng(repo, "enroll", "--private", "--apply")
    note = write(repo, ".claude/hr/plans/locked.md", "# kept read-only\n")
    note.chmod(stat.S_IREAD)
    ctl_eng(repo, "unenroll", "--apply", "--purge")
    assert not (repo / ".claude").exists()
