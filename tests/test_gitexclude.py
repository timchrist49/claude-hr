"""claude_hr.gitexclude: where git's exclude file is (found without git where possible, refused when a link is in the
way), the marked block (idempotent, atomic, CRLF kept, a half-present block untouched), the fail-closed `prepare_private`
(exclude first, then git has to confirm, otherwise nothing is left behind) and the no-auto marker.

Everything runs against REAL git repositories in temporary folders, under the autouse sandbox of conftest.py.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from eng_helpers import child_env, commit_all, git, make_repo, write

from claude_hr import gitexclude as G

BEGIN, END = G.BEGIN_MARK, G.END_MARK
BLOCK = f"{BEGIN}\n/.claude/hr-eng.toml\n/.claude/hr/\n{END}\n"


def exclude_of(repo: Path) -> Path:
    return repo / ".git" / "info" / "exclude"


def read(path: Path) -> bytes:
    return path.read_bytes()


def symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create symbolic links")


# ---- locating the exclude file ------------------------------------------------------------------------------------------
def test_a_plain_repository_is_located_without_running_git(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    monkeypatch.setattr(
        G, "_git", lambda *a, **k: pytest.fail("git must not run for a plain repository")
    )
    loc, why = G.locate(repo)
    assert why == "" and loc is not None and loc.via == "files"
    assert loc.exclude == repo / ".git" / "info" / "exclude"
    assert loc.common_dir == loc.git_dir == repo / ".git"
    assert loc.no_auto == repo / ".git" / "claude-hr-eng" / "no-auto"


def test_a_linked_worktree_shares_the_exclude_file_of_the_main_work_tree(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    monkeypatch.setattr(
        G, "_git", lambda *a, **k: pytest.fail("git must not run for a linked worktree")
    )
    loc, why = G.locate(wt)
    assert why == "" and loc is not None and loc.via == "files"
    assert os.path.samefile(loc.common_dir, repo / ".git")
    assert os.path.samefile(loc.exclude.parent, exclude_of(repo).parent)
    assert not os.path.samefile(
        loc.git_dir, loc.common_dir
    )  # the worktree's own administrative folder


def test_a_submodule_goes_through_git_and_gets_its_own_exclude_file(tmp_path):
    inner = make_repo(tmp_path / "inner")
    outer = make_repo(tmp_path / "outer")
    git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
    sub = outer / "sub"
    loc, why = G.locate(sub)
    assert why == "" and loc is not None and loc.via == "git"
    assert os.path.samefile(loc.exclude.parent.parent, outer / ".git" / "modules" / "sub")
    assert G.prepare_private(sub).ok  # and it works end to end
    assert G.BEGIN_MARK in loc.exclude.read_text(encoding="utf-8")
    assert not (outer / ".git" / "info" / "exclude").read_text(encoding="utf-8").count(G.BEGIN_MARK)


def test_a_git_file_that_names_another_repository_is_refused(tmp_path):
    """A hostile folder with `.git` = `gitdir: <someone else's repository>` must not get that repository's exclude edited."""
    victim = make_repo(tmp_path / "victim")
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / ".git").write_text(f"gitdir: {(victim / '.git').as_posix()}\n", encoding="utf-8")
    before = read(exclude_of(victim))
    loc, why = G.locate(evil)
    assert loc is None and why
    assert not G.prepare_private(evil).ok
    assert read(exclude_of(victim)) == before


def test_a_dot_git_folder_with_a_commondir_naming_another_repository_is_refused(tmp_path):
    """git honours a `commondir` file in any git directory: a planted `.git` FOLDER (a zip of a repository) that holds HEAD
    and `commondir = ../../victim/.git` made git report the victim's folder as the common directory."""
    victim = make_repo(tmp_path / "victim")
    evil = tmp_path / "evil"
    dot = evil / ".git"
    (dot / "objects").mkdir(parents=True)
    (dot / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (dot / "commondir").write_text("../../victim/.git\n", encoding="utf-8")
    before = read(exclude_of(victim))
    loc, why = G.locate(evil)
    assert loc is None and why
    assert not G.prepare_private(evil).ok
    assert read(exclude_of(victim)) == before
    assert not (victim / ".git" / "claude-hr-eng").exists()


def test_a_git_file_naming_a_folder_with_a_planted_commondir_and_config_is_refused(tmp_path):
    """`.git` = `gitdir: evil`, evil/ holds HEAD, `commondir = ../../victim/.git` and a config with `worktree = ..`: the
    config passes the point-back test, so the layout itself has to be verified (a linked worktree sits in worktrees/)."""
    victim = make_repo(tmp_path / "victim")
    top = tmp_path / "top"
    evil = top / "evil"
    (evil / "objects").mkdir(parents=True)
    (evil / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (evil / "commondir").write_text("../../victim/.git\n", encoding="utf-8")
    (evil / "config").write_text("[core]\n\tworktree = ..\n", encoding="utf-8")
    (top / ".git").write_text("gitdir: evil\n", encoding="utf-8")
    before = read(exclude_of(victim))
    loc, why = G.locate(top)
    assert loc is None and why
    prep = G.prepare_private(top)
    assert not prep.ok
    assert read(exclude_of(victim)) == before
    assert not (victim / ".git" / "claude-hr-eng").exists()


def test_a_folder_below_a_repository_is_not_located_as_that_repository(tmp_path):
    """No `.git` entry at the folder: git would name the parent repository, which is not what was asked for."""
    repo = make_repo(tmp_path / "repo")
    (repo / "sub").mkdir()
    loc, why = G.locate(repo / "sub")
    assert loc is None and why


def test_a_separate_git_dir_needs_its_config_to_name_the_work_tree(tmp_path):
    """`.git` = `gitdir: ../elsewhere.git` looks exactly like a planted pointer at another repository, so it is accepted only
    when that folder's own config lists this folder as its work tree (core.worktree, which submodules always have)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    gd = tmp_path / "elsewhere.git"
    git(repo, "init", "-q", f"--separate-git-dir={gd}")
    git(repo, "config", "user.email", "a@b.invalid")
    git(repo, "config", "user.name", "x")
    write(repo, "README.md", "x\n")
    commit_all(repo, "init")
    loc, _ = G.locate(repo)
    assert loc is None  # no core.worktree: refused, fail closed
    git(repo, "config", "core.worktree", str(repo))
    loc, why = G.locate(repo)
    assert why == "" and loc is not None and loc.via == "git"
    assert os.path.samefile(loc.exclude.parent.parent, gd)
    assert G.prepare_private(repo).ok


def test_a_symbolic_link_at_dot_git_is_refused(tmp_path):
    real = make_repo(tmp_path / "real")
    fake = tmp_path / "fake"
    fake.mkdir()
    symlink_or_skip(fake / ".git", real / ".git")
    loc, why = G.locate(fake)
    assert loc is None and "link" in why


def test_a_symbolic_link_at_info_or_exclude_is_refused(tmp_path):
    repo = make_repo(tmp_path / "repo")
    other = tmp_path / "elsewhere.txt"
    other.write_text("keep\n", encoding="utf-8")
    exclude = exclude_of(repo)
    exclude.unlink()
    symlink_or_skip(exclude, other)
    loc, why = G.locate(repo)
    assert loc is None and "not a plain file" in why
    assert not G.prepare_private(repo).ok
    assert other.read_text(encoding="utf-8") == "keep\n"


def test_a_folder_that_is_not_a_repository_is_not_located(tmp_path):
    (tmp_path / "plain").mkdir()
    loc, why = G.locate(tmp_path / "plain")
    assert loc is None and why


def test_a_dot_git_folder_without_head_or_objects_is_refused(tmp_path):
    fake = tmp_path / "fake"
    (fake / ".git").mkdir(parents=True)
    loc, why = G.locate(fake)
    assert loc is None and "not a git directory" in why


# ---- the block ----------------------------------------------------------------------------------------------------------
def test_add_is_idempotent_and_remove_gives_the_original_bytes_back(tmp_path):
    repo = make_repo(tmp_path / "repo")
    path = exclude_of(repo)
    original = read(path)
    first = G.add_block(path)
    assert (first.ok, first.state) == (True, "added")
    text = path.read_text(encoding="utf-8")
    assert text.endswith(BLOCK) and text.startswith(original.decode("utf-8"))
    after_first = read(path)
    second = G.add_block(path)
    assert (second.ok, second.state) == (True, "already")
    assert read(path) == after_first
    assert G.block_state(path) == "present"
    gone = G.remove_block(path)
    assert (gone.ok, gone.state) == (True, "removed")
    assert read(path) == original
    assert G.remove_block(path).state == "absent" and G.block_state(path) == "absent"


def test_a_file_without_a_final_newline_gets_one_before_the_block(tmp_path):
    path = tmp_path / "exclude"
    path.write_bytes(b"build/")
    assert G.add_block(path).state == "added"
    assert read(path) == b"build/\n" + BLOCK.encode()
    G.remove_block(path)
    assert read(path) == b"build/\n"


def test_a_missing_exclude_file_and_info_folder_are_created(tmp_path):
    repo = make_repo(tmp_path / "repo")
    info = repo / ".git" / "info"
    for child in info.iterdir():
        child.unlink()
    info.rmdir()
    assert G.add_block(info / "exclude").state == "added"
    assert read(info / "exclude") == BLOCK.encode()


def test_crlf_is_kept(tmp_path):
    path = tmp_path / "exclude"
    path.write_bytes(b"# mine\r\nbuild/\r\n")
    assert G.add_block(path).state == "added"
    assert read(path) == b"# mine\r\nbuild/\r\n" + BLOCK.replace("\n", "\r\n").encode()
    assert G.add_block(path).state == "already"
    G.remove_block(path)
    assert read(path) == b"# mine\r\nbuild/\r\n"


def test_a_complete_block_with_other_lines_is_rewritten_and_the_rest_kept(tmp_path):
    path = tmp_path / "exclude"
    path.write_text(f"first\n{BEGIN}\n/old\n{END}\nlast\n", encoding="utf-8", newline="\n")
    assert G.add_block(path).state == "updated"
    assert path.read_text(encoding="utf-8") == f"first\n{BLOCK}last\n"
    assert G.add_block(path, G.KEPT_ENTRIES).state == "updated"
    assert path.read_text(encoding="utf-8") == f"first\n{BEGIN}\n/.claude/hr/\n{END}\nlast\n"


@pytest.mark.parametrize(
    "text",
    [
        f"{BEGIN}\n/.claude/hr/\n",  # no end marker
        f"/.claude/hr/\n{END}\n",  # no begin marker
        f"{END}\n/.claude/hr/\n{BEGIN}\n",  # reversed
        f"{BEGIN}\n{BEGIN}\n/x\n{END}\n",  # a begin twice
        f"{BEGIN}\n/x\n{END}\n{BEGIN}\n/y\n{END}\n",  # two blocks
    ],
)
def test_a_half_present_block_is_never_touched(tmp_path, text):
    path = tmp_path / "exclude"
    path.write_text(text, encoding="utf-8", newline="\n")
    for operation in (G.add_block, G.remove_block):
        result = operation(path)
        assert (result.ok, result.state) == (False, "partial") and result.reason
        assert path.read_text(encoding="utf-8") == text
    assert G.block_state(path) == "partial"


def test_a_file_over_one_megabyte_is_refused_untouched(tmp_path):
    path = tmp_path / "exclude"
    path.write_bytes(b"# x\n" * 300_000)
    before = read(path)
    result = G.add_block(path)
    assert (result.ok, result.state) == (False, "refused") and "larger" in result.reason
    assert read(path) == before


def test_a_read_only_exclude_file_is_refused_untouched(tmp_path, monkeypatch):
    path = tmp_path / "exclude"
    path.write_text("keep\n", encoding="utf-8")
    real_access = os.access
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: False if Path(p) == path else real_access(p, mode, **kw)
    )
    result = G.add_block(path)
    assert (result.ok, result.state) == (False, "refused") and "read-only" in result.reason
    assert path.read_text(encoding="utf-8") == "keep\n"


def test_a_write_that_fails_leaves_no_temporary_file_and_the_old_file(tmp_path, monkeypatch):
    folder = tmp_path / "info"
    folder.mkdir()
    path = folder / "exclude"
    path.write_text("keep\n", encoding="utf-8")

    def broken(src, dst):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", broken)
    result = G.add_block(path)
    assert (result.ok, result.state) == (False, "refused")
    assert path.read_text(encoding="utf-8") == "keep\n"
    assert sorted(p.name for p in folder.iterdir()) == ["exclude"]


def test_a_real_read_only_file_is_refused(tmp_path):
    path = tmp_path / "exclude"
    path.write_text("keep\n", encoding="utf-8")
    path.chmod(0o444)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this account can write a read-only file (root)")
        assert G.add_block(path).state == "refused"
        assert path.read_text(encoding="utf-8") == "keep\n"
    finally:
        path.chmod(0o644)


# ---- git's own verdict --------------------------------------------------------------------------------------------------
def test_check_ignored_follows_the_block_and_a_paths_that_does_not_exist_yet_works(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert G.check_ignored(repo) == (False, ".claude/hr-eng.toml, .claude/hr/handoff/CURRENT.md")
    G.add_block(exclude_of(repo))
    assert G.check_ignored(repo) == (True, "")
    assert not (repo / ".claude").exists()  # git needed nothing on disk


def test_a_negation_in_the_repositorys_own_gitignore_wins_and_is_reported(tmp_path):
    repo = make_repo(tmp_path / "repo", {"README.md": "x\n", ".gitignore": "!/.claude/hr/\n"})
    G.add_block(exclude_of(repo))
    ignored, detail = G.check_ignored(repo)
    assert ignored is False and ".claude/hr/handoff/CURRENT.md" in detail


def test_git_that_cannot_run_is_unknown_not_a_yes(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    G.add_block(exclude_of(repo))
    from claude_hr import procutil

    monkeypatch.setattr(procutil, "resolve_exe", lambda *a, **k: None)
    ignored, detail = G.check_ignored(repo)
    assert ignored is None and "127" in detail


def test_tracked_files_at_the_private_paths_are_found(tmp_path):
    repo = make_repo(
        tmp_path / "repo", {"README.md": "x\n", ".claude/hr/notes.md": "client file\n"}
    )
    found, why = G.tracked_conflicts(repo)
    assert why == "" and found == [".claude/hr/notes.md"]
    other = make_repo(
        tmp_path / "other", {"README.md": "x\n", ".claude/hr-eng.toml": "schema = 1\n"}
    )
    assert G.tracked_conflicts(other) == ([".claude/hr-eng.toml"], "")
    clean = make_repo(tmp_path / "clean")
    assert G.tracked_conflicts(clean) == ([], "")


def test_tracked_files_are_found_whatever_their_case_on_a_case_insensitive_file_system(tmp_path):
    """core.ignorecase = true (Windows, macOS): a tracked `.claude/HR/..` is the folder the private files would land in."""
    repo = make_repo(
        tmp_path / "repo", {"README.md": "x\n", ".claude/HR/handoff/CURRENT.md": "client file\n"}
    )
    git(repo, "config", "core.ignorecase", "true")
    found, why = G.tracked_conflicts(repo)
    assert why == "" and found == [".claude/HR/handoff/CURRENT.md"]
    other = make_repo(
        tmp_path / "other", {"README.md": "x\n", ".Claude/HR-ENG.toml": "schema = 1\n"}
    )
    git(other, "config", "core.ignorecase", "true")
    assert G.tracked_conflicts(other) == ([".Claude/HR-ENG.toml"], "")
    prep = G.prepare_private(repo)
    assert not prep.ok and prep.code == "tracked"


def test_worktree_tops_lists_the_clone_and_other_work_trees_using_the_private_paths(tmp_path):
    repo = make_repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    tops = G.worktree_tops(wt)
    assert tops is not None and {os.path.normcase(os.path.realpath(t)) for t in tops} == {
        os.path.normcase(os.path.realpath(p)) for p in (repo, wt)
    }
    assert G.other_worktrees_using_private(wt) == ([], "")
    write(repo, ".claude/hr-eng.toml", "schema = 1\n")
    others, why = G.other_worktrees_using_private(wt)
    assert why == "" and [os.path.samefile(o, repo) for o in others] == [True]
    assert G.other_worktrees_using_private(repo) == ([], "")


def test_worktree_tops_is_none_when_git_cannot_answer(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    monkeypatch.setattr(G, "_git", lambda *a, **k: (124, b"", b"timed out"))
    assert G.worktree_tops(repo) is None
    assert G.other_worktrees_using_private(repo)[1]


# ---- the fail-closed step -----------------------------------------------------------------------------------------------
def test_prepare_private_writes_the_block_and_git_confirms(tmp_path):
    repo = make_repo(tmp_path / "repo")
    prep = G.prepare_private(repo)
    assert prep.ok and prep.block == "added" and prep.exclude == exclude_of(repo)
    assert G.prepare_private(repo).block == "already"
    assert git(repo, "status", "--porcelain") == ""


def test_prepare_private_refuses_and_leaves_nothing_when_a_gitignore_negation_wins(tmp_path):
    repo = make_repo(tmp_path / "repo", {"README.md": "x\n", ".gitignore": "!/.claude/hr/\n"})
    before = read(exclude_of(repo))
    prep = G.prepare_private(repo)
    assert (
        not prep.ok
        and prep.code == "not-ignored"
        and ".claude/hr/handoff/CURRENT.md" in prep.reason
    )
    assert read(exclude_of(repo)) == before, "the block it wrote is taken out again"


def test_prepare_private_refuses_before_writing_when_the_repository_tracks_the_paths(tmp_path):
    repo = make_repo(tmp_path / "repo", {"README.md": "x\n", ".claude/hr-eng.toml": "schema = 1\n"})
    before = read(exclude_of(repo))
    prep = G.prepare_private(repo)
    assert not prep.ok and prep.code == "tracked"
    assert read(exclude_of(repo)) == before


def test_prepare_private_refuses_a_half_present_block_and_a_read_only_file(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    path = exclude_of(repo)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{BEGIN}\n")
    before = read(path)
    prep = G.prepare_private(repo)
    assert not prep.ok and prep.code == "exclude" and "half-present" in prep.reason
    assert read(path) == before


def test_prepare_private_with_git_missing_writes_nothing(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    before = read(exclude_of(repo))
    from claude_hr import procutil

    monkeypatch.setattr(procutil, "resolve_exe", lambda *a, **k: None)
    prep = G.prepare_private(repo)
    assert not prep.ok and prep.code == "git-unavailable"
    assert read(exclude_of(repo)) == before


def test_prepare_private_works_from_a_linked_worktree_and_shares_the_block(tmp_path):
    repo = make_repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    assert G.prepare_private(wt).ok
    assert BEGIN in exclude_of(repo).read_text(encoding="utf-8")
    assert G.check_ignored(repo) == (True, "")  # the main work tree is covered by the same block
    assert git(wt, "status", "--porcelain") == ""


def test_verify_private_notices_that_the_entry_vanished(tmp_path):
    repo = make_repo(tmp_path / "repo")
    G.prepare_private(repo)
    assert G.verify_private(repo) == (True, "")
    G.remove_block(exclude_of(repo))
    ignored, detail = G.verify_private(repo)
    assert ignored is False and ".claude/hr-eng.toml" in detail


# ---- the no-auto marker -------------------------------------------------------------------------------------------------
def test_the_no_auto_marker_is_written_found_and_removed(tmp_path):
    repo = make_repo(tmp_path / "repo")
    common = repo / ".git"
    assert not G.has_no_auto(common)
    assert G.write_no_auto(common) and G.has_no_auto(common)
    assert (common / "claude-hr-eng" / "no-auto").read_bytes() == b""
    assert G.write_no_auto(common)  # idempotent
    assert G.remove_no_auto(common) and not G.has_no_auto(common)
    assert G.remove_no_auto(common)  # nothing left: still fine


def test_the_no_auto_marker_is_never_written_through_a_link(tmp_path):
    repo = make_repo(tmp_path / "repo")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    symlink_or_skip(repo / ".git" / "claude-hr-eng", elsewhere)
    assert not G.write_no_auto(repo / ".git")
    assert list(elsewhere.iterdir()) == []


def test_a_ledger_can_be_created_next_to_the_marker(tmp_path):
    from claude_hr.eng.ledger import Ledger

    repo = make_repo(tmp_path / "repo")
    assert G.write_no_auto(repo / ".git")
    with Ledger.open(repo, create=True) as led:
        assert led.list_work(here_only=False) == []
    assert G.has_no_auto(repo / ".git")


def test_git_status_is_clean_for_the_files_the_workspace_creates(tmp_path):
    repo = make_repo(tmp_path / "repo")
    commit_all(repo, "x")
    G.prepare_private(repo)
    write(repo, ".claude/hr-eng.toml", "schema = 1\n")
    write(repo, ".claude/hr/handoff/CURRENT.md", "# x\n")
    write(repo, ".claude/hr/plans/a.md", "# a\n")
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "add", "-A") == "" and git(repo, "status", "--porcelain") == ""
    run = subprocess.run(
        ["git", "-C", str(repo), "add", "-f", ".claude/hr/plans/a.md"],
        capture_output=True,
        env=child_env(),
    )
    assert run.returncode == 0, (
        "git add -f still adds it: the exclude file is a seatbelt, not a lock"
    )
