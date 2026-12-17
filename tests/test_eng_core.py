"""V9-CORE: git helpers, the content fingerprint, the local ledger (interrupt, resume, reconcile, claims, checks) and the
sanitized shared state. Ports the v8 worker behaviours (criteria, per-criterion checks, nested interruption, cancellation,
resume, worktree binding, duplicate-ID rollback, isolation of a second clone) onto throwaway repositories under tmp_path.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from eng_helpers import clone, commit_all, git, make_repo, write

from claude_hr.eng import fingerprint as fp
from claude_hr.eng import gitx, state
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger, criterion_sha, current_state, globs_overlap
from claude_hr.eng.model import CheckRecord

WINDOWS = os.name == "nt"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(
        tmp_path / "example project", {"sample.py": "value = 7\n", ".gitignore": "scratch.log\n"}
    )


@pytest.fixture
def led(repo: Path):
    ledger = Ledger.open(repo, create=True)
    yield ledger
    ledger.close()


def _record(led: Ledger, work: str, criterion: str = "C1", *, outcome: str = "passed", **kw) -> int:
    fingerprint = kw.pop("fingerprint", None) or fp.fingerprint(led.top)
    rec = CheckRecord(
        work=work,
        criterion=criterion,
        name=kw.pop("name", ""),
        kind=kw.pop("kind", "acceptance"),
        argv=kw.pop("argv", [sys.executable, "-c", "pass"]),
        outcome="interrupted",
        exit_code=None,
        started=int(time.time()),
        finished=0,
        fingerprint=fingerprint,
        plan_revision=kw.pop("plan_revision", 1),
        **kw,
    )
    seq = led.begin_check(rec)
    led.end_check(seq, outcome=outcome, exit_code=0 if outcome == "passed" else 1, finished=1)
    return seq


def _latest(led: Ledger, work: str, **kw) -> dict[str, dict]:
    return {c["criterion"] or c["name"]: c for c in led.latest_checks(work, **kw)}


def _symlink_or_skip(target: str, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symbolic link")


# ---- gitx ---------------------------------------------------------------------------------------------------------------
def test_gitx_identity_and_paths(repo: Path, tmp_path: Path, monkeypatch) -> None:
    (repo / "sub").mkdir()
    assert gitx.toplevel(repo / "sub") == repo.resolve()
    assert gitx.common_dir(repo) == (repo / ".git").resolve()
    assert gitx.worktree_label(repo) == "."
    assert gitx.current_branch(repo) == "main"
    assert len(gitx.head(repo)) == 40
    assert gitx.tracked(repo) == [".gitignore", "sample.py"]
    assert gitx.is_clean(repo)
    write(repo, "new file.txt", "x")
    write(repo, "scratch.log", "ignored")
    write(repo, "sample.py", "value = 8\n")
    assert gitx.dirty_paths(repo) == ["new file.txt", "sample.py"]
    assert not gitx.is_clean(repo)
    first = gitx.head(repo)
    second = commit_all(repo)
    assert gitx.changed_between(repo, first, second) == ["new file.txt", "sample.py"]
    assert gitx.changed_between(repo, "--output=x", second) == []
    git(repo, "checkout", "-q", "--detach")
    assert gitx.current_branch(repo) == ""
    git(repo, "remote", "add", "origin", "https://user:pw@github.com/acme/widget.git")
    assert gitx.github_repo(repo) == "acme/widget"
    assert gitx.remote_url(repo, "--upload-pack=x") == ""
    assert gitx.github_repo(repo, "missing") is None
    outside = tmp_path / "plain folder"
    outside.mkdir()
    with pytest.raises(EngError) as err:
        gitx.toplevel(outside)
    assert err.value.code == "not-a-repo"
    with pytest.raises(EngError):
        gitx.toplevel(repo / ".git")
    # an inherited GIT_DIR must not redirect the helpers to another repository
    other = make_repo(tmp_path / "other", {"o.txt": "o"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert gitx.tracked(repo) == [".gitignore", "new file.txt", "sample.py"]
    monkeypatch.setenv("PATH", "")
    assert gitx.run_git(repo, "status")[0] == 127
    assert gitx.head(repo) == ""


def test_gitx_unborn_and_worktree(tmp_path: Path) -> None:
    unborn = make_repo(tmp_path / "unborn", {"a.txt": "a"}, commit=False)
    assert gitx.head(unborn) == ""
    assert gitx.current_branch(unborn) == "main"
    main = make_repo(tmp_path / "main", {"a.txt": "a"})
    wt = tmp_path / "hot fix"
    git(main, "worktree", "add", "-q", "-b", "hotfix", str(wt))
    assert gitx.worktree_label(wt) == "hot-fix"  # git's own administrative name for it
    assert gitx.common_dir(wt) == gitx.common_dir(main)
    assert gitx.worktree_path(gitx.common_dir(main), "hot-fix") == wt.resolve()
    twin = tmp_path / "elsewhere" / "hot fix"  # the same folder name twice: two distinct labels
    git(main, "worktree", "add", "-q", "-b", "twin", str(twin))
    assert gitx.worktree_label(twin) not in {".", "hot-fix"}
    assert gitx.worktree_path(gitx.common_dir(main), gitx.worktree_label(twin)) == twin.resolve()
    assert gitx.worktree_path(gitx.common_dir(main), ".") == main.resolve()
    assert gitx.worktree_path(gitx.common_dir(main), "../etc") is None


# ---- fingerprint --------------------------------------------------------------------------------------------------------
def test_matches_globs() -> None:
    assert fp.matches("docs/handoff/CURRENT.md", fp.DEFAULT_IGNORE)
    assert fp.matches("docs/plans/a/b.md", fp.DEFAULT_IGNORE)
    assert not fp.matches("docs/handoff", ["docs/handoff/*"])
    assert not fp.matches("docs/handoffs/x.md", fp.DEFAULT_IGNORE)
    assert fp.matches("a/b/c.log", ["**/*.log"]) and fp.matches("c.log", ["**/*.log"])
    assert not fp.matches("a/b.log", ["*.log"])
    assert fp.matches("src\\x.py", ["src/*.py"])
    assert not fp.matches("srcAx.py", ["src.x.py"]) and fp.matches("src.x.py", ["src.x.py"])
    assert fp.matches("v1.py", ["v[0-9].py"]) and not fp.matches("va.py", ["v[0-9].py"])
    assert fp.matches("a(1)+.txt", ["a(1)+.txt"])


def test_fingerprint_stable_under_add_and_commit(repo: Path) -> None:
    base = fp.snapshot(repo)
    assert base.head and base.head not in base.digest and base.files == {}
    write(repo, "feature.py", "print('hi')\n")
    write(repo, "sample.py", "value = 8\n")
    edited = fp.snapshot(repo)
    assert edited.digest != base.digest
    assert set(edited.files) == {"feature.py", "sample.py"}
    git(repo, "add", "-A")
    assert fp.snapshot(repo).digest == edited.digest
    commit_all(repo)
    after = fp.snapshot(repo)
    assert after.digest == edited.digest and after.files == {} and after.head != edited.head


def test_fingerprint_changes_on_edit_untracked_mode_and_deletion(repo: Path) -> None:
    seen = {fp.fingerprint(repo)}
    write(repo, "sample.py", "value = 9\n")
    seen.add(fp.fingerprint(repo))
    write(repo, "untracked.txt", "u")
    seen.add(fp.fingerprint(repo))
    assert len(seen) == 3
    write(repo, "sample.py", "value = 7\n")
    (repo / "untracked.txt").unlink()
    assert fp.fingerprint(repo) in seen  # back to the start: the same content gives the same digest
    if WINDOWS:
        git(repo, "update-index", "--chmod=+x", "sample.py")
    else:
        os.chmod(repo / "sample.py", 0o755)
    moded = fp.fingerprint(repo)
    assert moded not in seen
    seen.add(moded)
    (repo / "sample.py").unlink()
    gone = fp.snapshot(repo)
    assert gone.digest not in seen and gone.files == {"sample.py": fp.DELETED}
    git(repo, "rm", "-q", "--cached", "sample.py")
    assert fp.fingerprint(repo) == gone.digest  # staging the deletion changes nothing


def test_fingerprint_ignores_globs_and_gitignore(repo: Path) -> None:
    base = fp.fingerprint(repo)
    write(repo, "docs/handoff/CURRENT.md", "handoff\n")
    write(repo, "docs/plans/p.md", "plan\n")
    write(repo, "docs/lessons/l.md", "lesson\n")
    write(repo, "scratch.log", "ignored by .gitignore\n")
    assert fp.fingerprint(repo) == base
    write(repo, "build/out.bin", "x")
    assert fp.fingerprint(repo) != base
    assert fp.fingerprint(repo, ignore=("build/**",)) != base  # the handoff is no longer ignored
    assert fp.fingerprint(repo, ignore=(*fp.DEFAULT_IGNORE, "build/**")) == base
    commit_all(repo)  # a committed handoff is still ignored
    assert fp.fingerprint(repo, ignore=(*fp.DEFAULT_IGNORE, "build/**")) == base


def test_fingerprint_unborn_repository(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "unborn", {"a.txt": "a\n"}, commit=False)
    snap = fp.snapshot(repo)
    assert snap.head == "" and set(snap.files) == {"a.txt"}
    git(repo, "add", "-A")
    assert fp.fingerprint(repo) == snap.digest
    commit_all(repo)
    assert fp.fingerprint(repo) == snap.digest
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    nothing = fp.snapshot(empty)
    assert nothing.files == {} and nothing.head == "" and len(nothing.digest) == 64


def test_fingerprint_symlink(repo: Path) -> None:
    _symlink_or_skip("sample.py", repo / "link")
    snap = fp.snapshot(repo)
    assert "link" in snap.files
    (repo / "link").unlink()
    _symlink_or_skip("other.py", repo / "link")
    retargeted = fp.snapshot(repo)
    assert retargeted.digest != snap.digest
    if not WINDOWS:  # git for Windows stores links as files unless core.symlinks is on
        git(repo, "add", "-A")
        assert fp.fingerprint(repo) == retargeted.digest


def test_fingerprint_nested_repository(repo: Path) -> None:
    base = fp.fingerprint(repo)
    nested = make_repo(repo / "vendor" / "lib", {"x.txt": "x"})
    with_nested = fp.snapshot(repo)
    assert with_nested.digest != base
    assert with_nested.files == {"vendor/lib": fp.NESTED_MARKER}
    write(nested, "x.txt", "changed inside the nested repository")
    assert fp.fingerprint(repo) == with_nested.digest


def test_fingerprint_linked_worktree(repo: Path, tmp_path: Path) -> None:
    wt = tmp_path / "linked tree"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    assert fp.fingerprint(wt) == fp.fingerprint(repo)  # same content, no commit id
    write(wt, "sample.py", "value = 1\n")
    assert fp.fingerprint(wt) != fp.fingerprint(repo)
    assert list(fp.snapshot(wt).files) == ["sample.py"]


def test_fingerprint_paths_with_spaces_and_non_ascii(repo: Path) -> None:
    name = "dir with space/naïve café ü.txt"
    write(repo, name, "contenu\n")
    snap = fp.snapshot(repo)
    assert list(snap.files) == [name]
    commit_all(repo)
    assert fp.fingerprint(repo) == snap.digest
    write(repo, name, "changé\n")
    assert list(fp.snapshot(repo).files) == [name]


def test_snapshot_manifest_is_capped(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(fp, "MANIFEST_CAP", 3)
    for i in range(5):
        write(repo, f"f{i}.txt", str(i))
    snap = fp.snapshot(repo)
    assert snap.truncated and list(snap.files) == ["f0.txt", "f1.txt", "f2.txt"]


def test_changed_paths_between_snapshots(repo: Path) -> None:
    write(repo, "early.py", "early\n")
    start = fp.snapshot(repo)
    commit_all(repo)  # the early edit is committed unchanged: not a change since the start
    write(repo, "later.py", "later\n")
    commit_all(repo)
    write(repo, "sample.py", "value = 0\n")
    now = fp.snapshot(repo)
    assert fp.changed_paths(start.head, start.files, now.head, now.files, top=repo) == [
        "later.py",
        "sample.py",
    ]
    # without a repository the rule is the plain one: in one manifest only counts
    assert "early.py" in fp.changed_paths(start.head, start.files, now.head, now.files)
    many = {f"p{i:03}": "x" for i in range(300)}
    assert len(fp.changed_paths("", {}, "", many)) == 200


# ---- ledger: opening, IDs ---------------------------------------------------------------------------------------------
def test_create_open_and_refusals(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(EngError) as err:
        Ledger.open(repo)
    assert err.value.code == "no-ledger"
    with Ledger.open(repo, create=True) as led:
        assert led.path == (repo / ".git" / "claude-hr-eng" / "ledger.sqlite3").resolve()
        assert led.top == repo.resolve() and led.tree_label == "." and len(led.clone_id) == 32
        led.new_work("W", "observable outcome", ["works"])
        clone_id = led.clone_id
    if not WINDOWS:
        assert (led.path.stat().st_mode & 0o777) == 0o600
        assert (led.path.parent.stat().st_mode & 0o777) == 0o700
    with Ledger.open(repo / ".gitignore") as again:
        assert again.get("W")["objective"] == "observable outcome" and again.clone_id == clone_id
    other = clone(repo, tmp_path / "other clone")  # v8: a second clone is isolated
    with pytest.raises(EngError) as err:
        Ledger.open(other)
    assert err.value.code == "no-ledger"
    with pytest.raises(EngError) as err:
        Ledger.open(tmp_path)
    assert err.value.code == "not-a-repo"


def test_newer_ledger_schema_is_refused(repo: Path) -> None:
    Ledger.open(repo, create=True).close()
    conn = sqlite3.connect(str(repo / ".git" / "claude-hr-eng" / "ledger.sqlite3"))
    conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(EngError) as err:
        Ledger.open(repo)
    assert err.value.code == "ledger-too-new"


def test_symlinked_ledger_folder_is_refused(repo: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink_or_skip(str(elsewhere), repo / ".git" / "claude-hr-eng")
    with pytest.raises(EngError) as err:
        Ledger.open(repo, create=True)
    assert err.value.code == "ledger-symlink"
    assert list(elsewhere.iterdir()) == []


def test_ids_and_criteria_are_validated(led: Ledger) -> None:
    for bad in ("", "-x", "a b", "x" * 65, "../up"):
        with pytest.raises(EngError) as err:
            led.new_work(bad, "objective", ["c"])
        assert err.value.code == "bad-id"
    with pytest.raises(EngError) as err:
        led.new_work("W", "objective", [])
    assert err.value.code == "no-criteria"
    with pytest.raises(EngError):
        led.new_work("W", "objective", ["  "])
    with pytest.raises(EngError):
        led.new_work("W", "   ", ["c"])
    with pytest.raises(EngError):
        led.new_work("W", "objective", [{"text": "c", "kind": "magic"}])
    with pytest.raises(EngError):
        led.new_work("W", "objective", [{"text": "c", "req": "not an id"}])
    item = led.new_work(
        "W", "objective", ["first", {"text": "second", "req": "R2", "kind": "build"}]
    )
    assert item["criteria"] == [
        {"key": "C1", "text": "first", "req": "", "kind": "acceptance"},
        {"key": "C2", "text": "second", "req": "R2", "kind": "build"},
    ]
    assert item["state"] == "active" and item["revision"] == 1 and item["here"]
    with pytest.raises(EngError) as err:
        led.get("nope")
    assert err.value.code == "unknown-work"


def test_duplicate_id_leaves_no_partial_row(led: Ledger) -> None:
    led.new_work("W", "observable outcome", ["works"])
    led.new_work("U", "another", ["works"])
    before = led.events("W") + led.events("U")
    with pytest.raises(EngError) as err:
        led.new_work("W", "collision", ["new"])
    assert err.value.code == "duplicate-id"
    for child in ("W", "U"):  # v8: interrupt W W, and a child ID that exists
        with pytest.raises(EngError):
            led.interrupt("W", child, "collision", ["x"], next_step="n")
    assert led.get("W")["state"] == "active" and led.get("W")["objective"] == "observable outcome"
    assert led.events("W") + led.events("U") == before
    assert len(led.revisions("W")) == 1 and led.last_checkpoint("W") is None


# ---- ledger: currency -------------------------------------------------------------------------------------------------
def test_currency_pure_function_rule_by_rule() -> None:
    row = {
        "criterion": "C1",
        "name": "",
        "outcome": "passed",
        "fingerprint": "f",
        "criterion_sha": "c",
        "recipe_sha256": "",
        "artifact_path": "{out}/app.zip",
        "artifact_sha256": "a",
        "invalidated": "",
        "source": "executed",
        "plan_revision": 1,
    }
    now = {
        "fingerprint_now": "f",
        "criterion_sha_now": "c",
        "recipe_sha_now": "",
        "artifact_sha_now": "a",
    }
    assert current_state(row, **now) == (True, "")
    assert current_state({**row, "plan_revision": 7}, **now)[0]  # plan revision is information only
    cases = [
        ({**row, "outcome": "failed"}, now, "outcome failed"),
        (row, {**now, "fingerprint_now": "g"}, "work tree changed"),
        (row, {**now, "criterion_sha_now": "d"}, "criterion text changed"),
        (row, {**now, "criterion_sha_now": None}, "no longer exists"),
        (row, {**now, "artifact_sha_now": "b"}, "artifact changed"),
        (row, {**now, "artifact_sha_now": None}, "artifact is missing"),
        ({**row, "invalidated": "the API changed"}, now, "invalidated: the API changed"),
        ({**row, "source": "imported"}, now, "imported"),
        (row, {**now, "fingerprint_now": None}, "not available"),
    ]
    recipe = {**row, "criterion": "", "name": "unit", "recipe_sha256": "r", "artifact_path": ""}
    cases.append((recipe, {**now, "recipe_sha_now": "s"}, "recipe changed"))
    assert current_state(recipe, **{**now, "recipe_sha_now": "r"}) == (True, "")
    for check, kwargs, why in cases:
        ok, reason = current_state(check, **kwargs)
        assert not ok and why in reason, (why, reason)


def test_currency_in_the_ledger(led: Ledger, repo: Path) -> None:
    led.new_work("W", "observable outcome", ["case A", "case B"])
    _record(led, "W", "C1")
    _record(led, "W", "C2", outcome="failed")
    checks = _latest(led, "W")
    assert checks["C1"]["current"] and not checks["C2"]["current"]
    assert checks["C1"]["criterion_sha"] == criterion_sha("case A")
    assert "tail" not in checks["C1"]
    write(repo, "sample.py", "value = 8\n")
    assert _latest(led, "W")["C1"]["why_stale"] == "the work tree changed since it ran"
    _record(led, "W", "C1", plan_revision=1)
    commit_all(repo)  # the same content committed: still current
    assert _latest(led, "W")["C1"]["current"]
    _record(led, "W", "C1", plan_revision=4)
    assert _latest(led, "W")["C1"]["current"]  # a plan revision bump is information only
    led.revise("W", ["case A", "case B"], reason="same text", next_step="go on")
    assert _latest(led, "W")["C1"]["current"]  # a work revision with the same criterion text
    led.revise("W", ["case A, but stricter", "case B"], reason="scope", next_step="re-test")
    assert _latest(led, "W")["C1"]["why_stale"] == "the criterion text changed"
    assert led.revisions("W")[0]["criteria"][0]["text"] == "case A"  # the earlier criteria are kept
    _record(led, "W", "C1")
    rows = len(led.checks("W", criterion="C1"))
    assert led.invalidate_checks("W", ["C1"], "the parent's assumption changed") == rows
    assert led.invalidate_checks("W", ["C1"], "again") == 0  # the first reason is kept
    assert _latest(led, "W")["C1"]["why_stale"].startswith("invalidated")
    _record(led, "W", "C1")
    assert _latest(led, "W")["C1"]["current"]  # a fresh run is not invalidated
    # a recipe check follows the recipe file's sha256
    write(repo, ".claude/hr-verify.toml", "[[fast]]\nname = 'unit'\n")
    recipe_sha = led.recipe_sha_now()
    _record(led, "W", "", name="unit", kind="test", recipe_sha256=recipe_sha)
    _record(led, "W", "C1")
    assert _latest(led, "W")["unit"]["current"]
    assert _latest(led, "W", recipe_sha_now="0" * 64)["unit"]["why_stale"] == (
        "the recipe changed since it ran"
    )


def test_artifact_identity_and_run_folders(led: Ledger) -> None:
    led.new_work("W", "ship the archive", ["the archive runs"])
    run_id, out = led.new_run("W")
    assert out.is_dir() and list(out.iterdir()) == [] and out == led.run_dir("W", run_id)
    assert out.is_relative_to(led.common)
    (out / "app.zip").write_bytes(b"zip v1")
    sha = hashlib.sha256(b"zip v1").hexdigest()
    _record(led, "W", "", name="package", kind="package", run_id=run_id)
    seq = _record(led, "W", "C1", run_id=run_id, artifact_path="{out}/app.zip", artifact_sha256=sha)
    assert _latest(led, "W")["C1"]["current"]
    (out / "app.zip").write_bytes(b"zip v2")
    assert _latest(led, "W")["C1"]["why_stale"] == "the artifact changed since it ran"
    (out / "app.zip").unlink()
    assert _latest(led, "W")["C1"]["why_stale"] == "the artifact is missing"
    assert led.checks("W", criterion="C1")[0]["seq"] == seq
    with pytest.raises(EngError):
        led.run_dir("W", "../../escape")
    for _ in range(6):
        led.new_run("W")
    assert led.prune_runs(keep=5) == 2
    assert len(list((led.common / "claude-hr-eng" / "out" / "W").iterdir())) == 5


def test_check_rules_and_tail(led: Ledger) -> None:
    led.new_work("W", "objective", ["c"])
    with pytest.raises(EngError) as err:
        _record(led, "W", "C9")
    assert err.value.code == "unknown-criterion"
    seq = led.begin_check(
        CheckRecord("W", "C1", "", "acceptance", ["x"], "interrupted", None, 1, 0, "f", 1)
    )
    led.end_check(seq, outcome="failed", exit_code=3, finished=2, tail="y" * 5000)
    row = led.checks("W")[0]
    assert len(row["tail"]) == 600 and row["exit_code"] == 3 and row["outcome"] == "failed"
    with pytest.raises(EngError):
        led.end_check(seq, outcome="green", exit_code=0, finished=3)
    led.interrupt("W", "U", "urgent", ["fixed"], next_step="back")
    with pytest.raises(EngError) as err:  # a paused item records no evidence
        _record(led, "W", "C1")
    assert err.value.code == "bad-state"


# ---- ledger: interruptions --------------------------------------------------------------------------------------------
def test_nested_interruption_cancel_and_resume(led: Ledger) -> None:
    led.new_work("W", "observable outcome", ["works"])
    child = led.interrupt("W", "U", "urgent", ["fixed"], next_step="review old assumption")
    assert child["parent"] == "W" and child["state"] == "active"
    parent = led.get("W")
    assert parent["state"] == "paused" and parent["next_step"] == "review old assumption"
    cp = led.last_checkpoint("W")
    assert cp["head"] == gitx.head(led.top) and cp["fingerprint"] == fp.fingerprint(led.top)
    assert cp["next_step"] == "review old assumption"
    assert led.events("W")[-1]["kind"] == "interrupted"
    assert led.events("W")[-1]["data"]["checkpoint"] > 0
    with pytest.raises(EngError) as err:
        led.resume("W", note="premature", next_step="resume")
    assert err.value.code == "open-child"
    with pytest.raises(EngError) as err:
        led.interrupt("W", "X", "paused parents are not interrupted", ["x"], next_step="n")
    assert err.value.code == "bad-state"
    with pytest.raises(EngError):
        led.cancel("W", note="has an open child")
    led.interrupt("U", "V", "urgent child", ["covered"], next_step="retry U")
    assert [p["id"] for p in led.parent_chain("V")] == ["U", "W"]
    led.cancel("V", note="withdrawn")
    led.resume("U", note="V withdrawn", next_step="test U")
    assert led.get("U")["state"] == "active" and led.get("U")["revision"] == 2
    led.mark_locally_checked("U", fp.fingerprint(led.top))
    report = led.resume("W", note="U changed assumptions", next_step="test parent")
    assert led.get("W")["state"] == "active" and led.get("W")["revision"] == 2
    assert report["children"] == [{"id": "U", "state": "locally_checked", "objective": "urgent"}]
    with pytest.raises(EngError):
        led.resume("W", note="again", next_step="x")  # only a paused item resumes
    with pytest.raises(EngError):
        led.cancel("W", note="  ")
    led.cancel("W", note="no longer needed")
    assert led.get("W")["state"] == "cancelled"


def test_the_interrupted_and_resumed_events_name_the_hotfix_and_the_paths_it_changed(
    led: Ledger, repo: Path
) -> None:
    """What a NEW session is told about a hotfix comes from these events (the handoff exports them): the child's id and
    objective, and the NAMES of the paths changed while the parent was paused. Counts alone cannot say what changed."""
    led.new_work("W", "observable outcome", ["works", "second assumption"])
    led.interrupt("W", "HOT", "fix the crash", ["fixed"], next_step="reproduce")
    write(repo, "hotfix.py", "fixed = True\n")
    led.mark_locally_checked("HOT", fp.fingerprint(led.top))
    led.resume(
        "W", note="back", next_step="rerun", invalidate=["C2"], because="the contract changed"
    )
    exported = {e["kind"]: e for e in state.export_state(led)["work"][1]["events"]}
    assert exported["interrupted"]["data"]["child"] == "HOT"
    assert exported["interrupted"]["data"]["child_objective"] == "fix the crash"
    resumed = exported["resumed"]["data"]
    assert resumed["changed_paths"] == ["hotfix.py"] and resumed["changed"] == 1
    assert resumed["children"] == [
        {"id": "HOT", "state": "locally_checked", "objective": "fix the crash"}
    ]
    assert resumed["invalidated"] == ["C2"] and resumed["because"] == "the contract changed"


def test_child_in_linked_worktree_and_other_clone(led: Ledger, repo: Path, tmp_path: Path) -> None:
    led.new_work("W", "observable outcome", ["works"])
    wt = tmp_path / "child worktree"
    git(repo, "worktree", "add", "-q", "-b", "urgent", str(wt))
    led.interrupt("W", "U", "fix", ["done"], next_step="return", child_tree=wt)
    assert led.get("U")["tree"] == "child-worktree" and not led.get("U")["here"]
    assert [w["id"] for w in led.list_work()] == ["W"]
    with Ledger.open(wt) as there:  # the same ledger, from the child's work tree
        assert there.path == led.path and there.get("U")["here"]
        assert there.lookup_for_session()["leaves"][0]["id"] == "U"
        there.mark_locally_checked("U", fp.fingerprint(wt))
    led.resume("W", note="confirmed", next_step="run regression")
    other = clone(repo, tmp_path / "other clone")
    with pytest.raises(EngError) as err:
        led.interrupt("W", "Z", "elsewhere", ["x"], next_step="n", child_tree=other)
    assert err.value.code == "other-clone"
    with pytest.raises(EngError):
        led.get("Z")
    assert led.get("W")["state"] == "active"


def test_lookup_for_session(led: Ledger, repo: Path, tmp_path: Path) -> None:
    assert led.lookup_for_session() == {"state": "none", "leaves": []}
    led.new_work("W", "original goal", ["works"])
    found = led.lookup_for_session()
    assert found["state"] == "one" and found["leaves"][0]["id"] == "W"
    led.interrupt("W", "HOT", "hotfix", ["fixed"], next_step="back to W")
    found = led.lookup_for_session()  # after a hotfix session ends the open child is the leaf
    assert found["state"] == "one" and found["leaves"][0]["id"] == "HOT"
    assert [p["id"] for p in found["leaves"][0]["chain"]] == ["W"]
    assert found["leaves"][0]["chain"][0]["next_step"] == "back to W"
    led.new_work("OTHER", "unrelated", ["x"])
    events_before = sum(len(led.events(i, 100)) for i in ("W", "HOT", "OTHER"))
    found = led.lookup_for_session()
    assert found["state"] == "several" and [i["id"] for i in found["leaves"]] == ["HOT", "OTHER"]
    assert sum(len(led.events(i, 100)) for i in ("W", "HOT", "OTHER")) == events_before
    wt = tmp_path / "side"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    led.new_work("SIDE", "in the side tree", ["x"], tree=wt)
    assert [i["id"] for i in led.lookup_for_session()["leaves"]] == ["HOT", "OTHER"]
    assert [i["id"] for i in led.lookup_for_session("side")["leaves"]] == ["SIDE"]
    led.cancel("OTHER", note="dropped")
    assert led.lookup_for_session()["state"] == "one"


def test_reconcile_report_after_a_hotfix(led: Ledger, repo: Path) -> None:
    write(repo, "before.py", "edited before the interruption\n")
    led.new_work("W", "original goal", ["the parser works", "the API is v1"])
    _record(led, "W", "C1")
    _record(led, "W", "C2")
    led.interrupt("W", "HOT", "hotfix", ["prod is up"], next_step="re-check the parser")
    write(repo, "hotfix.py", "fix\n")
    write(repo, "sample.py", "value = 70\n")
    commit_all(repo, "hotfix")
    led.mark_locally_checked("HOT", fp.fingerprint(repo))
    before = led.reconcile("W")
    assert before["changed_paths"] == [
        "hotfix.py",
        "sample.py",
    ]  # not before.py: it predates the checkpoint
    assert led.count_events("W", "resumed") == 0 and led.last_report("W") is None  # writes nothing
    report = led.resume(
        "W",
        note="hotfix merged",
        next_step="re-run the parser checks",
        assumptions=["the API stays v1"],
        invalidate=["C2"],
        because="the hotfix changed the API",
    )
    assert report["parent"] == "W"
    assert report["children"] == [{"id": "HOT", "state": "locally_checked", "objective": "hotfix"}]
    assert report["changed_paths"] == ["hotfix.py", "sample.py"]
    reasons = {c["criterion"]: c["reason"] for c in report["invalidated_checks"]}
    assert reasons["C1"] == "the work tree changed since it ran"
    assert reasons["C2"].startswith("invalidated: the hotfix changed the API")
    assert report["assumptions"] == ["the API stays v1"]
    assert report["next_step"] == "re-run the parser checks"
    assert report["next_check"] == {"criterion": "C1", "text": "the parser works"}
    assert led.last_report("W") == report
    assert led.get("W")["revision"] == 2 and led.revisions("W")[-1]["reason"].startswith("resumed")
    assert led.checks("W", criterion="C2")[0]["invalidated"] == "the hotfix changed the API"


def test_resume_refuses_unknown_or_unexplained_invalidation(led: Ledger) -> None:
    led.new_work("W", "goal", ["works"])
    led.interrupt("W", "U", "urgent", ["fixed"], next_step="back")
    led.cancel("U", note="not needed")
    with pytest.raises(EngError) as err:
        led.resume("W", note="n", next_step="n", invalidate=["C9"], because="x")
    assert err.value.code == "unknown-criterion"
    with pytest.raises(EngError):
        led.resume("W", note="n", next_step="n", invalidate=["C1"])
    assert led.get("W")["state"] == "paused" and led.get("W")["revision"] == 1


def test_work_changed_paths_since_start(led: Ledger, repo: Path) -> None:
    write(repo, "pre.txt", "dirty before the work started\n")
    led.new_work("W", "goal", ["works"])
    assert led.changed_paths("W") == []
    write(repo, "src/new.py", "x\n")
    write(repo, "pre.txt", "changed again\n")
    assert led.changed_paths("W") == ["pre.txt", "src/new.py"]


# ---- ledger: claims, hypotheses, events, delivery, sync, sessions, busy -----------------------------------------------
def test_claims_overlap_and_release(led: Ledger) -> None:
    assert globs_overlap("src/**", "src/a.py") and globs_overlap("*", "docs/x.md")
    assert not globs_overlap("src/a.py", "src/b.py") and not globs_overlap("docs/*.md", "src/x")
    led.new_work("W", "goal", ["works"])
    led.new_work("U", "other", ["works"])
    led.claim("W", "builder", ["src/eng/**"])
    led.claim("W", "builder", ["src/eng/**"])  # repeating a claim is harmless
    led.claim("U", "builder", ["src/eng/x.py"])  # the same writer
    with pytest.raises(EngError) as err:
        led.claim("U", "tester", ["src/eng/ledger.py", "tests/x.py"])
    assert err.value.code == "CLAIM_CONFLICT" and "builder" in str(err.value)
    assert not any(c["owner"] == "tester" for c in led.claims())
    led.claim("U", "tester", ["tests/**"])
    with pytest.raises(EngError):
        led.claim("U", "tester", ["/etc/passwd"])
    assert led.release("W", owner="builder") == 1
    assert led.release("U", owner="builder") == 1
    led.claim("U", "tester", ["src/eng/ledger.py"])
    led.cancel("U", note="closed items hold nothing")
    led.claim("W", "builder", ["src/**"])
    assert {c["glob"] for c in led.claims(open_only=False)} >= {"tests/**", "src/**"}


def test_hypotheses_and_bounded_events(led: Ledger) -> None:
    led.new_work("W", "goal", ["works"])
    led.hypothesis("W", "the cache is stale " + "x" * 600, "test_x still fails " + "y" * 600)
    led.hypothesis("W", "the clock skews", "same failure with a fixed clock")
    found = led.hypotheses("W")
    assert [h["text"][:19] for h in found] == ["the cache is stale ", "the clock skews"]
    assert len(found[0]["text"]) <= 400 and len(found[0]["evidence"]) <= 400
    assert led.count_events("W", "hypothesis") == 2
    with pytest.raises(EngError):
        led.hypothesis("W", "no evidence", " ")
    seq = led.event("W", "note", "n" * 5000, {"blob": "z" * 40000})
    last = led.events("W", limit=1)[0]
    assert last["seq"] == seq and len(last["note"]) <= 400
    assert last["data"] == {"truncated": True, "bytes": last["data"]["bytes"]}
    for i in range(30):
        led.event("W", "note", f"n{i}")
    tail = led.events("W")
    assert len(tail) == 20 and tail[-1]["note"] == "n29" and tail[0]["note"] == "n10"
    with pytest.raises(EngError):
        led.event("W", "Not A Kind!", "x")


def test_delivery_models_sync_and_sessions(led: Ledger) -> None:
    led.new_work("W", "goal", ["works"])
    led.link("W", issue="#12", branch="feat/x")
    assert led.get("W")["issue"] == "#12" and led.get("W")["branch"] == "feat/x"
    led.set_delivery("W", "ci", "passed", ref="abc123", source="gh")
    led.set_delivery("W", "candidate", "pending")
    assert led.delivery("W")["ci"]["state"] == "passed"
    with pytest.raises(EngError):
        led.set_delivery("W", "production", "up")
    led.record_model("builder", "sonnet", "claude-sonnet-5-5", input_tokens=10, output_tokens=-3)
    assert led.models()[0]["output_tokens"] == 0
    assert led.enqueue_sync("k1", "W", "issue_update", {"body": "x"}, 1) is True
    assert led.enqueue_sync("k1", "W", "issue_update", {"body": "y"}, 1) is False
    assert [s["key"] for s in led.pending_sync()] == ["k1"]
    assert led.pending_sync()[0]["payload"] == {"body": "x"}
    led.mark_sync("k1", "done", remote_ref="#12")
    assert led.pending_sync() == []
    with pytest.raises(EngError):
        led.mark_sync("missing", "done")
    led.save_sync_link("W", issue=12)
    led.save_sync_link("W", pr=3)
    assert led.get_sync_link("W") == {"issue": 12, "pr": 3}
    led.attach_session("sess-1", "W", "startup")
    led.attach_session("sess-1", "W", "resume")
    assert [(s["session_id"], s["source"]) for s in led.sessions("W")] == [("sess-1", "resume")]


def test_busy_timeout_is_honoured(led: Ledger, repo: Path) -> None:
    led.new_work("W", "goal", ["works"])
    hook = Ledger.open(repo, busy_ms=300)
    held, release = threading.Event(), threading.Event()

    def writer() -> None:
        with Ledger.open(repo) as other, other.tx():
            other.event("W", "note", "holding the lock")
            held.set()
            release.wait(10)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert held.wait(10)
        started = time.monotonic()
        with pytest.raises(EngError) as err:
            hook.event("W", "note", "skipped")
        elapsed = time.monotonic() - started
        assert err.value.code == "ledger-busy"
        assert 0.2 <= elapsed < 3
    finally:
        release.set()
        thread.join(10)
        hook.close()
    assert led.count_events("W", "note") == 1


# ---- state ------------------------------------------------------------------------------------------------------------
def _populated(led: Ledger, repo: Path) -> None:
    led.new_work("W", "ship the archive", ["the archive runs", {"text": "docs", "req": "R2"}])
    led.link("W", issue="#7", plan="docs/plans/2026-12-12-x.md")
    run_id, out = led.new_run("W")
    (out / "app.zip").write_bytes(b"zip")
    _record(
        led,
        "W",
        "C1",
        argv=[sys.executable, str(repo / "tools" / "run.py"), str(out / "app.zip")],
        run_id=run_id,
        artifact_path="{out}/app.zip",
        artifact_sha256=hashlib.sha256(b"zip").hexdigest(),
    )
    led.set_delivery("W", "ci", "passed", ref="abc", detail="all green")
    led.event("W", "note", f"edited {repo / 'sample.py'}")
    led.record_model("builder", "sonnet", "claude-sonnet-5-5", input_tokens=5)
    led.record_model("builder", "sonnet", "claude-sonnet-5-5", input_tokens=7)
    led.interrupt("W", "HOT", "hotfix", ["prod is up"], next_step="re-run C1")
    led.enqueue_sync("k-1", "W", "pr_update", {"x": 1}, 1)


def test_export_is_deterministic_and_has_no_absolute_path(
    led: Ledger, repo: Path, tmp_path: Path
) -> None:
    _populated(led, repo)
    first = state.export_state(led, now=1, ids_seen=["R2", "D1", "R2"])
    second = state.export_state(led, now=2, ids_seen=["D1", "R2"])
    text = state.dumps_state(first)
    assert text == state.dumps_state(second) and text.endswith("}\n")
    assert set(first) == {"schema", "generated_by", "work", "sync", "models", "ids_seen"}
    assert first["schema"] == 1 and first["ids_seen"] == ["D1", "R2"]
    for needle in (str(tmp_path), tmp_path.as_posix()):
        assert needle.lower() not in text.lower()
    assert '"tail"' not in text and '"run_id"' not in text and "{out}" in text
    work = {w["id"]: w for w in first["work"]}
    assert "parent" not in work["W"] and work["HOT"]["parent"] == "W"
    check = work["W"]["checks"][0]
    assert check["artifact_path"] == "{out}/app.zip"
    assert check["argv"][1:] == ["tools/run.py", "{out}/app.zip"]
    assert check["current"] is True and check["why_stale"] == ""
    assert (
        work["W"]["delivery"] == {}
    )  # CI is a fact about one commit: local only, never in a tracked state.json
    assert work["W"]["checkpoint"]["head"] == gitx.head(repo)
    assert any(e["note"] == "edited sample.py" for e in work["W"]["events"])
    assert work["W"]["issue"] == "#7" and work["W"]["tree_label"] == "."
    assert first["models"] == [
        {
            "cache_read": 0,
            "cache_write": 0,
            "input_tokens": 12,
            "output_tokens": 0,
            "requested": "sonnet",
            "resolved": "claude-sonnet-5-5",
            "role": "builder",
            "source": "hook",
        }
    ]
    assert first["sync"]["pending"] == [
        {"key": "k-1", "op": "pr_update", "state": "pending", "work": "W"}
    ]
    assert list(first) == sorted(first)


_SECRETS = [
    ("gh" + "p_" + "A" * 36, "GitHub token"),
    ("github" + "_pat_" + "B" * 60, "GitHub fine-grained token"),
    ("sk-" + "ant-" + "C" * 40, "Anthropic key"),
    ("sk-" + "proj-" + "D" * 40, "OpenAI-style key"),
    ("AKIA" + "E" * 16, "AWS access key id"),
    ("xox" + "b-" + "1" * 24, "Slack token"),
    ("-----BEGIN RSA " + "PRIVATE KEY-----", "private key"),
    ("Authorization: Bearer " + "F" * 40, "bearer token"),
    ("password=" + "hunter2hunter2xx", "password or token assignment"),
    ("token: " + "G" * 30, "password or token assignment"),
]


@pytest.mark.parametrize(("secret", "label"), _SECRETS)
def test_secrets_are_refused_without_echoing_them(secret: str, label: str) -> None:
    assert label in state.scan_secrets(f"note with {secret} inside")
    with pytest.raises(EngError) as err:
        state.sanitize({"work": [{"events": [{"note": f"see {secret}"}]}]})
    assert err.value.code == "secret-in-state"
    assert secret not in str(err.value) and secret[-12:] not in str(err.value)
    assert "work[0].events[0].note" in str(err.value)


def test_export_refuses_a_secret_in_the_ledger(led: Ledger) -> None:
    led.new_work("W", "goal", ["works"])
    led.set_next("W", "use token=" + "s3cr3t" * 4 + " to deploy")
    with pytest.raises(EngError) as err:
        state.export_state(led, now=0)
    assert err.value.code == "secret-in-state" and "s3cr3t" not in str(err.value)


def test_sanitize_paths_notes_and_none(tmp_path: Path) -> None:
    root = tmp_path / "my repo"
    clean = state.sanitize(
        {
            "b": None,
            "note": "x" * 1000,
            "path": str(root / "src" / "a.py"),
            "list": [f"ran {root}", 3, True],
            "a": {"z": 1, "y": None},
        },
        root=root,
    )
    assert list(clean) == ["a", "list", "note", "path"] and clean["a"] == {"z": 1}
    assert len(clean["note"]) <= 400 and clean["path"] == "src/a.py"
    assert clean["list"] == ["ran .", 3, True]
    assert state.scan_secrets("no secrets: password=${PASSWORD} sk-short risk-assessment") == []
    for outside in (str(tmp_path / "elsewhere" / "x"), "C:\\Users\\someone\\x", "/home/someone/x"):
        with pytest.raises(EngError) as err:
            state.sanitize({"detail": f"look at {outside}"}, root=root)
        assert err.value.code == "absolute-path-in-state"
    for fine in (
        "https://github.com/acme/widget/pull/3",
        "GET /api/v1/users returns 200",
        "dir /s",
    ):
        assert state.sanitize({"text": fine}) == {"text": fine}
    for machine in ("PATH=/usr/bin", "see /c/Users/x", "cd /tmp", "\\\\server\\share\\x"):
        with pytest.raises(EngError):
            state.sanitize({"text": machine})
    # a sibling folder that merely starts with the root's name is not under it
    with pytest.raises(EngError):
        state.sanitize({"x": str(root) + "2/a"}, root=root)


def test_hydrate_into_a_second_clone(led: Ledger, repo: Path, tmp_path: Path) -> None:
    _populated(led, repo)
    wt = tmp_path / "side tree"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    led.new_work("SIDE", "work in another tree", ["x"], tree=wt)
    led.hypothesis("W", "the zip lacks an entry point", "unzip -l shows no __main__.py")
    shared = json.loads(state.dumps_state(state.export_state(led, now=0)))
    second = clone(repo, tmp_path / "second clone")
    with Ledger.open(second, create=True) as fresh:
        report = state.hydrate(fresh, shared)
        assert report.created == ["HOT", "SIDE", "W"] and report.conflicts == []
        w = fresh.get("W")
        source = led.get("W")
        for key in ("objective", "criteria", "next_step", "state", "revision", "issue", "plan"):
            assert w[key] == source[key], key
        assert w["here"] and w["origin"] == "imported"
        assert fresh.get("HOT")["parent"] == "W"
        assert fresh.get("SIDE")["tree"] == "" and not fresh.get("SIDE")["here"]
        kinds = [e["kind"] for e in fresh.events("W")]
        assert "interrupted" in kinds and "hypothesis" in kinds
        assert fresh.hypotheses("W")[0]["evidence"] == "unzip -l shows no __main__.py"
        assert (
            fresh.delivery("W") == {}
        )  # the CI fact stayed in the first ledger (`eng ci` reads it again)
        assert len(fresh.revisions("W")) == 1
        imported = fresh.latest_checks("W")
        assert imported and all(c["source"] == "imported" and not c["current"] for c in imported)
        assert "imported" in imported[0]["why_stale"]
        assert fresh.last_checkpoint("W")["next_step"] == "re-run C1"
        assert fresh.lookup_for_session()["leaves"][0]["id"] == "HOT"
        assert [m["input_tokens"] for m in fresh.models()] == [12]
        again = state.hydrate(fresh, shared)
        assert again.created == [] and again.skipped == ["HOT", "SIDE", "W"]
        assert [m["input_tokens"] for m in fresh.models()] == [12]
        fresh.revise("HOT", [], reason="local scope change", next_step="local edit wins")
        third = state.hydrate(fresh, shared)
        assert third.conflicts == ["HOT"] and fresh.get("HOT")["next_step"] == "local edit wins"


def test_hydrate_marks_every_imported_review_event(led: Ledger) -> None:
    # R4-SEC-1: shown, never counted for plan coverage (checks._countable_reviews trusted=True): also for a payload that is not
    # a dict, one too big to keep and one that claims it is not imported
    big = {"subject": "plan", "verdict": "approved", "findings": ["x" * 200] * 200}
    events = [
        {"at": 1, "kind": "review", "data": {"subject": "plan", "verdict": "approved"}},
        {"at": 2, "kind": "review", "data": ["not", "a", "dict"]},
        {"at": 3, "kind": "review", "data": big},
        {"at": 4, "kind": "review", "data": {"subject": "plan", "imported": False}},
        {"at": 5, "kind": "review"},
        {"at": 6, "kind": "note", "data": {"x": 1}},
    ]
    item = {"id": "W", "objective": "ship", "criteria": [{"text": "x"}], "events": events}
    state.hydrate(led, {"schema": 1, "work": [item]})
    rows = led.events("W", 50)
    reviews = [e for e in rows if e["kind"] == "review"]
    assert len(reviews) == 5 and all(e["data"]["imported"] is True for e in reviews)
    assert [e["data"] for e in rows if e["kind"] == "note"] == [
        {"x": 1}
    ]  # other events are as they were
    # a review recorded here afterwards is not marked
    led.event("W", "review", "mine", {"subject": "plan", "verdict": "approved"})
    assert "imported" not in led.events("W", 1)[0]["data"]


def test_hydrate_refuses_newer_or_broken_state(led: Ledger) -> None:
    with pytest.raises(EngError) as err:
        state.hydrate(led, {"schema": 2, "work": []})
    assert err.value.code == "state-too-new"
    for broken in ({}, {"schema": "1"}, {"schema": 1, "work": [{"id": "../x"}]}, []):
        with pytest.raises(EngError) as err:
            state.hydrate(led, broken)
        assert err.value.code == "state-invalid"
    two = {
        "schema": 1,
        "work": [
            {"id": "A", "objective": "fine", "criteria": [{"text": "x"}]},
            {"id": "B", "objective": "x", "criteria": []},
        ],
    }
    with pytest.raises(EngError):
        state.hydrate(led, two)
    assert led.list_work(here_only=False) == []  # nothing half imported


def test_the_ignore_list_of_the_fingerprint_follows_the_project_configuration(
    tmp_path: Path,
) -> None:
    """A project that keeps its handoff somewhere else lists it under [evidence] ignore: writing it must not make evidence
    stale, and a file outside that list still does. A broken configuration falls back to the documented default."""
    top = make_repo(tmp_path / "moved handoff", {"app.py": "x = 1\n"})
    assert fp.ignore_for(top) == fp.DEFAULT_IGNORE  # not enrolled
    write(
        top,
        ".claude/hr-eng.toml",
        "[project]\nclient = 'acme'\n[layout]\nhandoff = 'ops/handoff'\nplans = 'ops/plans'\n"
        "[evidence]\nignore = ['ops/handoff', 'ops/plans/*.md']\n",
    )
    assert fp.ignore_for(top) == (
        "ops/handoff/**/*.md",
        "ops/handoff/state.json",
        "ops/plans/*.md",
    )
    before = fp.fingerprint(top)
    write(top, "ops/handoff/CURRENT.md", "moved\n")
    write(top, "ops/plans/today.md", "note\n")
    assert fp.fingerprint(top) == before, "files on the project's ignore list do not move it"
    write(top, "docs/handoff/CURRENT.md", "the default place, but not listed by this project\n")
    assert fp.fingerprint(top) != before, "the project's list replaces the default"
    write(top, ".claude/hr-eng.toml", "this is = not toml [")
    assert fp.ignore_for(top) == fp.DEFAULT_IGNORE


# ---- security review fixes ----------------------------------------------------------------------------------------------


def _dir_link_or_skip(link: Path, target: Path) -> str:
    """A junction on Windows (Path.is_symlink() does not see it on Python 3.11), a directory symlink elsewhere; skips when
    it cannot be made."""
    if WINDOWS:
        import subprocess

        run = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True
        )
        if run.returncode != 0:
            pytest.skip("cannot create a junction here")
        return "junction"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symlink")
    return "symlink"


def test_a_skip_worktree_or_assume_unchanged_edit_still_moves_the_fingerprint(repo: Path) -> None:
    """`git update-index --skip-worktree` hides a file from `ls-files -m`: its edit must still change the digest and show
    in the manifest, or old passed evidence would stay current."""
    write(repo, "other.py", "other = 1\n")
    commit_all(repo, "two files")
    before = fp.snapshot(repo)
    git(repo, "update-index", "--skip-worktree", "sample.py")
    git(repo, "update-index", "--assume-unchanged", "other.py")
    assert fp.snapshot(repo).digest == before.digest, "the flags alone change nothing"
    write(repo, "sample.py", "value = 8\n")
    after = fp.snapshot(repo)
    assert after.digest != before.digest and "sample.py" in after.files
    write(repo, "sample.py", "value = 7\n")
    write(repo, "other.py", "other = 2\n")
    third = fp.snapshot(repo)
    assert third.digest != before.digest and list(third.files) == ["other.py"]


def test_a_tree_head_that_is_not_a_commit_id_never_reaches_git(repo: Path) -> None:
    for rev in ("--output=" + str(repo / "planted.txt"), "HEAD", "-r"):
        with pytest.raises(EngError) as err:
            fp._tree(repo, rev)
        assert err.value.code == "fingerprint-failed" and "not a commit id" in str(err.value)
    assert not (repo / "planted.txt").exists()
    assert "sample.py" in fp._tree(repo, gitx.head(repo))
    assert fp.changed_paths("--output=x", {"a": "1"}, "", {}, top=repo) == ["a"]


def test_a_state_json_with_a_flood_of_work_items_is_refused_not_imported(repo: Path) -> None:
    from claude_hr.eng import state as S
    from claude_hr.eng.ledger import Ledger

    items = [
        {"id": f"A{n:05d}", "parent": f"A{n + 1:05d}", "objective": "x", "criteria": []}
        for n in range(S.MAX_WORK_ITEMS + 1)
    ]
    with Ledger.open(repo, create=True) as led:
        with pytest.raises(EngError) as err:
            S.hydrate(led, {"schema": 1, "work": items})
        assert err.value.code == "state-invalid" and "work items" in str(err.value)


def test_the_literal_ends_of_a_glob_never_reject_a_path_it_matches() -> None:
    from claude_hr import verify

    for glob, path in (
        ("src/**/a/**/b/*.py", "src/a/b/x.py"),
        ("**/a/**/b", "a/b"),
        ("**/**/x.py", "x.py"),
        ("*a*b*c", "abc"),
        ("a[bc]*d*e*", "abde"),
    ):
        assert fp.matches(path, [glob]) and verify.path_matches(path, glob), glob
    assert not fp.matches("src/a/b/x.txt", ["src/**/a/**/b/*.py"])


def test_the_glob_matcher_survives_hostile_patterns() -> None:
    import time

    started = time.perf_counter()
    assert not fp.matches("a" * 300, ["*a*a*a*a*a*a*a*b"])
    assert not fp.matches("a/" * 150, ["**/**/**/**/a*a*a*b"])
    assert time.perf_counter() - started < 1.0
    assert not fp.matches("src/b.py", ["src/[z-a].py"])  # re.error is no match, not a crash
    assert fp.glob_problem("[z-a]") and fp.glob_problem("**/**/**/x")
    assert fp.glob_problem("*?*?*?*?*") and fp.glob_problem("docs/handoff/**") is None


@pytest.mark.parametrize(
    "ignore",
    [
        "['src/**']",
        "['**']",
        "['.claude/**']",
        "['docs/handoff*']",
        "['docs/handoff/[z-a]']",
        "['docs/handoff/**/**/**/x']",
        "['docs/handoff/**']",  # a folder is ignored for Markdown and state.json only
        "['docs/plans/*.py']",
    ],
)
def test_evidence_ignore_cannot_take_source_out_of_the_fingerprint(
    tmp_path: Path, ignore: str
) -> None:
    from claude_hr.eng import project

    top = make_repo(tmp_path / "hostile", {"src/app.py": "x = 1\n"})
    write(
        top, ".claude/hr-eng.toml", f"[project]\nclient = 'acme'\n[evidence]\nignore = {ignore}\n"
    )
    with pytest.raises(EngError) as err:
        project.load_project(top)
    assert err.value.code == "bad-config"
    assert fp.ignore_for(top) == fp.DEFAULT_IGNORE
    before = fp.fingerprint(top)
    write(top, "src/app.py", "x = 2\n")
    assert fp.fingerprint(top) != before


def test_hydrate_refuses_wrong_types_with_state_invalid(led: Ledger) -> None:
    base = {"id": "W", "objective": "ship", "criteria": [{"text": "x"}]}
    for bad in (
        {"revision": "x"},
        {"revision": float("inf")},
        {"created": [1]},
        {"revisions": [1]},
        {"revisions": [{"revision": "many"}]},
        {"checkpoint": ["not", "a", "dict"]},
        {"checks": "nope"},
        {"checks": [{"started": float("nan")}]},
        {"events": [{"at": {"x": 1}}]},
        {"criteria": 5},
    ):
        with pytest.raises(EngError) as err:
            state.hydrate(led, {"schema": 1, "work": [{**base, **bad}]})
        assert err.value.code == "state-invalid", bad
    with (
        led.tx(),
        pytest.raises(EngError) as err,
    ):  # state.hydrate itself trips on a list parent first
        led._import_work({**base, "parent": ["W2"]}, "")
    assert err.value.code == "state-invalid"
    assert led.list_work(here_only=False) == []


def test_hydrate_drops_a_hostile_plan_path_and_checkpoint_head(led: Ledger) -> None:
    item = {
        "id": "W",
        "objective": "ship",
        "criteria": [{"text": "x"}],
        "plan": "//attacker.example/share/p.md",
        "checkpoint": {"head": "--output=/tmp/x", "fingerprint": "f", "files": {}},
    }
    state.hydrate(led, {"schema": 1, "work": [item]})
    assert led.get("W")["plan"] == ""
    assert led.last_checkpoint("W")["head"] == ""
    for index, plan in enumerate(("/etc/passwd", "../outside.md", "C:/x.md", "docs/../../x.md")):
        other = {**item, "id": f"P{index}", "plan": plan}
        state.hydrate(led, {"schema": 1, "work": [other]})
        assert led.get(other["id"])["plan"] == "", plan
    good = {**item, "id": "OK", "plan": "docs/plans/p.md", "checkpoint": {"head": "a" * 40}}
    state.hydrate(led, {"schema": 1, "work": [good]})
    assert led.get("OK")["plan"] == "docs/plans/p.md"
    assert led.last_checkpoint("OK")["head"] == "a" * 40


def test_an_imported_check_row_never_opens_its_artifact(led: Ledger, repo: Path) -> None:
    led.new_work("W", "ship", ["x"])
    write(repo, "dist/app.zip", "zip")
    row = {"work": "W", "artifact_path": "dist/app.zip", "source": "imported"}
    assert led.artifact_sha(row) is None
    assert led.artifact_sha({**row, "source": "executed"}) == hashlib.sha256(b"zip").hexdigest()
    opened: list[dict] = []
    item = {
        "id": "IMP",
        "objective": "ship",
        "criteria": [{"text": "x"}],
        "checks": [{"criterion": "C1", "outcome": "passed", "artifact_path": "dist/app.zip"}],
    }
    state.hydrate(led, {"schema": 1, "work": [item]})
    rows = led.latest_checks("IMP", artifact_hasher=lambda r: opened.append(r) or "x")
    assert rows and opened == []


@pytest.mark.skipif(WINDOWS, reason="a FIFO is POSIX only")
def test_a_fifo_artifact_is_never_opened(led: Ledger, repo: Path) -> None:
    led.new_work("W", "ship", ["x"])
    (repo / "dist").mkdir()
    os.mkfifo(repo / "dist" / "pipe")
    result: list = []

    def probe() -> (
        None
    ):  # a SQLite connection belongs to the thread that opened it: this one opens its own
        with Ledger.open(repo) as own:
            result.append(
                own.artifact_sha({"work": "W", "artifact_path": "dist/pipe", "source": "executed"})
            )

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive() and result == [None]


def test_prune_runs_never_deletes_through_a_link(led: Ledger, tmp_path: Path) -> None:
    led.new_work("W", "ship", ["x"])
    led.new_run("W")
    outside = tmp_path / "victim"
    keep = outside / "20260101000000-abcdef"
    keep.mkdir(parents=True)
    (keep / "precious.txt").write_text("keep me", encoding="utf-8")
    for i in range(3):
        (outside / f"2026010100000{i + 1}-abcdef").mkdir()
    out = led.common / "claude-hr-eng" / "out"
    _dir_link_or_skip(out / "LINKED", outside)
    led.prune_runs(keep=0)
    assert (keep / "precious.txt").read_text(encoding="utf-8") == "keep me"
    assert len(list(outside.iterdir())) == 4


def test_a_layout_folder_that_names_a_source_folder_still_fingerprints_the_code(
    tmp_path: Path,
) -> None:
    """[layout] is repository text too: a hostile `plans = "src"` must not take src out of the fingerprint. The folders of
    the layout are ignored for Markdown files and state.json only."""
    top = make_repo(tmp_path / "hostile layout", {"src/app.py": "x = 1\n", "src/data.json": "{}\n"})
    write(
        top,
        ".claude/hr-eng.toml",
        "[project]\nclient = 'acme'\n[layout]\nplans = 'src'\nhandoff = 'src/handoff'\n",
    )
    assert all(g.endswith((".md", "state.json")) for g in fp.ignore_for(top)), fp.ignore_for(top)
    before = fp.fingerprint(top)
    write(top, "src/notes.md", "a plan note\n")
    write(top, "src/handoff/state.json", "{}\n")
    assert fp.fingerprint(top) == before, "Markdown and state.json in a workflow folder are ignored"
    for rel, text in (("src/app.py", "x = 2\n"), ("src/data.json", '{"a": 1}\n')):
        write(top, rel, text)
        assert fp.fingerprint(top) != before, rel
        before = fp.fingerprint(top)


# ---- review wave 3 --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("config", [None, "this is = not toml [", "[project]\nclient = 'acme'\n"])
def test_the_default_ignore_is_the_markdown_and_state_of_the_four_workflow_folders(
    tmp_path: Path, config: str | None
) -> None:
    """SM-7, EX-5: without hr-eng.toml, with a broken one and with one that leaves [evidence] out, the default is the
    documented one: the Markdown files and state.json of the handoff, plans, lessons AND decisions folders, never code."""
    from claude_hr.eng import project

    top = make_repo(tmp_path / "defaults", {"app.py": "x = 1\n"})
    if config is not None:
        write(top, ".claude/hr-eng.toml", config)
        commit_all(top, "config")
    expected = (
        "docs/handoff/**/*.md",
        "docs/handoff/state.json",
        "docs/plans/**/*.md",
        "docs/plans/state.json",
        "docs/lessons/**/*.md",
        "docs/lessons/state.json",
        "docs/decisions/**/*.md",
        "docs/decisions/state.json",
    )
    assert fp.DEFAULT_IGNORE == expected
    assert fp.ignore_for(top) == expected
    assert project.ProjectConfig(client="x").evidence_ignore == project.DEFAULT_EVIDENCE_IGNORE
    assert project.expand_ignore(project.DEFAULT_EVIDENCE_IGNORE) == expected
    before = fp.fingerprint(top)
    write(top, "docs/decisions/0001-use-sqlite.md", "# a decision record\n")
    write(top, "docs/handoff/state.json", "{}\n")
    write(top, "docs/lessons/deep/l.md", "lesson\n")
    assert fp.fingerprint(top) == before, "writing a workflow record must not make evidence stale"
    for rel in ("docs/plans/tool.py", "docs/handoff/data.json", "docs/decisions/gen.sh"):
        write(top, rel, "code\n")
        assert fp.fingerprint(top) != before, rel
        before = fp.fingerprint(top)


@pytest.mark.parametrize(
    "work_id", ["nul", "NUL", "con.txt", "Com1", "lpt9.log", "aux", "prn", "a.", "a.b."]
)
def test_a_work_id_windows_cannot_use_as_a_folder_is_refused(
    led: Ledger, repo: Path, work_id: str
) -> None:
    """SM-9: every recipe run creates out/<work id>/, which Windows refuses for a device name or a trailing dot."""
    with pytest.raises(EngError) as err:
        led.new_work(work_id, "x", ["y"])
    assert err.value.code == "bad-id" and "Windows" in str(err.value)
    led.new_work("P", "parent", ["p"])
    with pytest.raises(EngError) as err:
        led.interrupt("P", work_id, "x", ["y"], next_step="back")
    assert err.value.code == "bad-id"
    with pytest.raises(EngError) as err:
        state.hydrate(
            led,
            {"schema": 1, "work": [{"id": work_id, "objective": "x", "criteria": [{"text": "y"}]}]},
        )
    assert err.value.code == "state-invalid"
    assert [w["id"] for w in led.list_work(here_only=False)] == ["P"]


@pytest.mark.parametrize("work_id", ["console", "nul1", "COM10", "a.b", "LPT", "auxiliary"])
def test_names_that_only_look_like_a_device_are_fine(led: Ledger, work_id: str) -> None:
    assert led.new_work(work_id, "x", ["y"])["id"] == work_id


def test_with_filemode_off_a_modified_tracked_file_keeps_its_index_mode(repo: Path) -> None:
    """MUT-1: with core.filemode=false (every Windows clone) the work tree's x bit means nothing, so a modified tracked file
    is hashed with the mode the index records; staging the edit then leaves the fingerprint unchanged."""
    git(repo, "config", "core.filemode", "false")
    git(repo, "update-index", "--chmod=+x", "sample.py")
    commit_all(repo, "executable")
    assert git(repo, "ls-files", "-s", "sample.py").startswith("100755")
    write(repo, "sample.py", "value = 8\n")
    before = fp.fingerprint(repo)
    git(repo, "add", "sample.py")
    assert git(repo, "ls-files", "-s", "sample.py").startswith("100755")
    assert fp.fingerprint(repo) == before, "a modified file lost the mode its index entry keeps"


def test_queued_sync_operations_are_sent_in_the_order_they_were_queued(led: Ledger) -> None:
    """Queue order is insertion order, whatever the keys (hashes) sort like and whatever second each was queued in: the
    numbers a remote gives to the issues and pull requests created from the queue must not depend on the clock."""
    led.new_work("W", "goal", ["works"])
    keys = ["zz-first", "mm-second", "aa-third", "bb-fourth"]
    for key in keys:
        assert led.enqueue_sync(key, "W", "issue", {"body": key}, 1) is True
    assert [s["key"] for s in led.pending_sync()] == keys
    assert [s["key"] for s in led.sync_rows()] == keys
    with led.tx():  # a second boundary between the later ones changes nothing
        led._x("UPDATE sync_queue SET created = created + 1 WHERE key IN ('aa-third', 'bb-fourth')")
    assert [s["key"] for s in led.pending_sync()] == keys
    with led.tx():  # and a later one stays behind an earlier one
        led._x("UPDATE sync_queue SET created = created + 5 WHERE key = 'zz-first'")
    assert [s["key"] for s in led.pending_sync()] == [
        "mm-second",
        "aa-third",
        "bb-fourth",
        "zz-first",
    ]
