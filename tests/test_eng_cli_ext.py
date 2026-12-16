"""Tests for claude_hr.eng.cli_ext: the tidy, sync, ci, review, route, model, bind, lesson and pilot groups of `eng`.

Most scenarios call claude_hr.eng.cli.main in-process (no new interpreter per command; a FixtureRemote can be taken offline
only in memory). A few go through `python -m claude_hr.ctl eng` to prove the wiring. Every repository is a throwaway under
tmp_path, the profile is the autouse sandbox, and GitHub is the JSON-file FixtureRemote named by
CLAUDE_HR_ENG_FIXTURE_REMOTE: nothing here can reach the real gh or the network.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from eng_helpers import commit_all, ctl, git, make_repo, write

from claude_hr import paths, verify
from claude_hr.eng import checks, cli, cli_common, pilot, project, routing
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger
from claude_hr.eng.remote import FixtureRemote, RemoteCheck

REPO = "fixture/project"
PY = sys.executable
GROUPS = {
    "tidy": ["audit", "plan", "apply", "undo"],
    "sync": ["status", "push", "pull", "replay", "resolve", "discover"],
    "review": ["trigger", "packet", "record"],
    "model": ["observe", "report", "qualify", "compare", "exact"],
    "bind": ["show", "check"],
    "lesson": [
        "capture",
        "list",
        "show",
        "search",
        "trial",
        "promote",
        "use",
        "correct",
        "archive",
        "restore",
        "revert",
        "share",
        "curate",
        "propose",
        "specialist",
    ],
    "pilot": ["build", "preview", "apply", "health", "rollback"],
    "delivery": ["show"],
}


@dataclass
class Run:
    code: int
    out: str
    err: str


@pytest.fixture
def eng(monkeypatch):
    """eng(top, *argv) -> Run: `claude-hr-ctl eng argv` in-process, with `top` as the working directory."""

    def run(top, *argv) -> Run:
        monkeypatch.chdir(top)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return Run(code, out.getvalue(), err.getvalue())

    return run


@pytest.fixture
def remote_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "remote.json"
    monkeypatch.setenv("CLAUDE_HR_ENG_FIXTURE_REMOTE", str(path))
    return path


def test_the_fixture_remote_seam_is_honoured_only_inside_the_temporary_folder(
    tmp_path, monkeypatch, capsys
):
    """A variable a repository or an agent can set must not redirect GitHub work to a file anywhere on the disk."""
    inside = tmp_path / "remote.json"
    monkeypatch.setenv("CLAUDE_HR_ENG_FIXTURE_REMOTE", str(inside))
    assert cli_common.fixture_remote_from_env() is not None
    assert "NOTHING is sent to GitHub" in capsys.readouterr().err
    outside = Path.home() / "hr-eng-fixture-seam-test.json"
    monkeypatch.setenv("CLAUDE_HR_ENG_FIXTURE_REMOTE", str(outside))
    with pytest.raises(EngError) as err:
        cli_common.fixture_remote_from_env()
    assert err.value.code == "fixture-refused" and not outside.exists()
    monkeypatch.delenv("CLAUDE_HR_ENG_FIXTURE_REMOTE")
    assert cli_common.fixture_remote_from_env() is None


def enrolled(tmp_path, name="proj", *, github=REPO, files=None, branch="") -> Path:
    """A committed repository with a reviewed `.claude/hr-eng.toml` (what `eng enroll --apply` writes)."""
    top = make_repo(tmp_path / name, {".gitignore": "__pycache__/\n", **(files or {})})
    cfg = project.default_project(top, client="acme", github_repo=github or None)
    write(top, project.CONFIG_REL, project.render_project(cfg))
    commit_all(top, "enroll")
    if branch:
        git(top, "checkout", "-q", "-b", branch)
    return top


def open_work(top, work_id="A1", objective="Add greeting", criteria=("greets",)) -> None:
    with Ledger.open(top, create=True) as led:
        led.new_work(work_id, objective, list(criteria))


def ledger(top) -> Ledger:
    return Ledger.open(top)


def no_ledger(top) -> bool:
    try:
        ledger(top).close()
    except EngError as exc:
        return exc.code == "no-ledger"
    return False


def state(top) -> str:
    return git(top, "status", "--porcelain", "--untracked-files=all")


# ---- the frame: help for every group and verb, exit codes ----------------------------------------------------------------------
@pytest.mark.parametrize("group", [*GROUPS, "route", "ci"])
def test_every_group_has_help_and_a_bare_group_is_a_usage_error(eng, tmp_path, group):
    assert eng(tmp_path, group, "--help").code == 0
    assert (
        eng(tmp_path, group).code == 2
    )  # a group alone, a route without its kind, a ci outside a repository
    assert group in eng(tmp_path, "--help").out


@pytest.mark.parametrize(
    ("group", "verb"), [(g, v) for g, verbs in GROUPS.items() for v in verbs], ids=lambda x: x
)
def test_every_verb_has_help_outside_a_repository(eng, tmp_path, group, verb):
    run = eng(tmp_path, group, verb, "--help")
    assert run.code == 0 and f"eng {group} {verb}" in run.out


def test_a_missing_argument_is_exit_2_and_prints_nothing_on_stdout(eng, tmp_path):
    run = eng(tmp_path, "lesson", "promote", "x")  # --approver is required
    assert run.code == 2 and run.out == "" and "--approver" in run.err


def test_a_command_in_a_folder_that_is_not_enrolled_is_refused_not_a_traceback(eng, tmp_path):
    top = make_repo(tmp_path / "plain", {"a.txt": "a\n"})
    for argv in (
        ["sync", "status"],
        ["review", "record", "A1", "--subject", "x", "--verdict", "y"],
    ):
        run = eng(top, *argv)
        assert run.code == 2 and run.err.startswith("eng: ") and "Traceback" not in run.err
    assert no_ledger(top) and state(top) == ""


# ---- tidy ----------------------------------------------------------------------------------------------------------------------
def plan_text(status: str, date: str, title: str) -> str:
    return (
        f"---\nstatus: {status}\ndate: {date}\ninitiative: greeting\n---\n# Plan: {title}\n\n"
        "## Objective\n\nGreet people.\n"
    )


CURRENT = "docs/plans/2026-12-10-greeting.md"
DRAFT = "docs/plans/2026-11-01-greeting-draft.md"
ARCHIVED = "docs/plans/archive/2026-11-01-greeting-draft.md"
UNTIDY = {
    "CLAUDE.md": f"# Project\n\nSee [the draft]({DRAFT}) and [the plan]({CURRENT}).\n",
    CURRENT: plan_text("in-progress", "2026-12-10", "Greeting"),
    DRAFT: plan_text("draft", "2026-11-01", "Greeting draft"),
    "PLAN-old.md": "# Notes\n\nold notes\n",
}


def tidy_map(eng, top, name="map.md") -> tuple[Path, str]:
    """Save a map and return it with the sha256 the same run printed (every plan is a new map: its time is in it)."""
    out = top.parent / name
    run = eng(top, "tidy", "plan", "--out", str(out), "--json")
    assert run.code == 0 and out.is_file()
    sha = json.loads(run.out)["sha256"]
    assert sha in out.read_text(encoding="utf-8")
    return out, sha


def test_tidy_audit_reports_the_untidy_folders_and_writes_nothing(eng, tmp_path):
    top = enrolled(tmp_path, files=UNTIDY)
    before = state(top)
    run = eng(top, "tidy", "audit")
    assert run.code == 0 and "duplicate-plan" in run.out and "misplaced-output" in run.out
    data = json.loads(eng(top, "tidy", "audit", "--json").out)
    assert {f["kind"] for f in data["findings"]} == {"duplicate-plan", "misplaced-output"}
    assert data["authoritative"]["authoritative"] == CURRENT
    assert eng(top, "tidy", "audit", "--changed").code == 0
    assert state(top) == before and no_ledger(top)


def test_tidy_audit_of_a_tidy_project_says_so(eng, tmp_path):
    top = enrolled(tmp_path, files={"README.md": "# x\n"})
    assert eng(top, "tidy", "audit").out.startswith("nothing untidy found")


def test_tidy_plan_prints_the_sha_and_saves_only_when_asked_and_never_over_a_file(eng, tmp_path):
    top = enrolled(tmp_path, files=UNTIDY)
    shown = eng(top, "tidy", "plan")
    assert shown.code == 0 and "sha256:" in shown.out and "not saved" in shown.out
    assert state(top) == ""
    out, sha = tidy_map(eng, top)
    assert json.loads(out.read_text(encoding="utf-8"))["moves"][0]["source"]
    assert state(top) == ""
    again = eng(top, "tidy", "plan", "--out", str(out))
    assert again.code == 2 and "exists" in again.err


def test_tidy_apply_wrong_sha_is_refused_and_the_right_one_moves_and_undo_restores(eng, tmp_path):
    top = enrolled(tmp_path, files=UNTIDY)
    map_file, sha = tidy_map(eng, top)
    before = {p: (top / p).read_text(encoding="utf-8") for p in UNTIDY}
    for wrong in ("0" * 64, sha[:-1] + ("0" if sha[-1] != "0" else "1")):
        run = eng(top, "tidy", "apply", str(map_file), "--approve", wrong)
        assert run.code == 2 and "does not match" in run.err
        assert (top / DRAFT).is_file() and (top / "PLAN-old.md").is_file()
    run = eng(top, "tidy", "apply", str(map_file), "--approve", sha)
    assert run.code == 0 and "moved 2 file(s)" in run.out
    assert (top / ARCHIVED).is_file() and not (top / DRAFT).exists()
    assert (top / "docs/plans/PLAN-old.md").is_file() and not (top / "PLAN-old.md").exists()
    assert ARCHIVED in (top / "CLAUDE.md").read_text(encoding="utf-8")  # the link followed the move
    assert "no verify" in run.out or "verify: none ran" in run.out  # no recipe: it says so
    map_id = json.loads(map_file.read_text(encoding="utf-8"))["id"]
    undone = eng(top, "tidy", "undo", map_id)
    assert undone.code == 0 and "reversed" in undone.out
    assert {p: (top / p).read_text(encoding="utf-8") for p in UNTIDY} == before


@pytest.mark.parametrize("trusted", [False, True])
def test_tidy_apply_runs_the_build_checks_of_a_trusted_recipe_only(eng, tmp_path, trusted):
    ran = tmp_path / "ran.txt"
    code = f"open({str(ran)!r}, 'w').write('ran')"
    recipe = f'[[full]]\nname = "build"\nargv = {json.dumps([PY, "-c", code])}\nkind = "build"\n'
    top = enrolled(tmp_path, files={**UNTIDY, ".claude/hr-verify.toml": recipe})
    if trusted:
        paths.state_dir().mkdir(parents=True, exist_ok=True)
        verify.trust(top, paths.state_dir())
    map_file, sha = tidy_map(eng, top)
    run = eng(top, "tidy", "apply", str(map_file), "--approve", sha)
    assert run.code == 0, run.err
    assert (top / ARCHIVED).is_file()
    if trusted:
        assert ran.read_text(encoding="utf-8") == "ran" and "verify: none ran" not in run.out
    else:
        assert not ran.exists()  # a recipe nobody trusted never runs for the user, and it says so
        assert "trust" in run.out.lower() and "verify: none ran" in run.out


def test_tidy_apply_is_refused_for_a_file_that_is_not_a_map_and_an_unknown_undo(eng, tmp_path):
    top = enrolled(tmp_path, files=UNTIDY)
    junk = tmp_path / "junk.md"
    junk.write_text("not a map\n", encoding="utf-8")
    assert eng(top, "tidy", "apply", str(junk), "--approve", "0" * 64).code == 2
    assert eng(top, "tidy", "apply", str(tmp_path / "missing.md"), "--approve", "0" * 64).code == 2
    assert eng(top, "tidy", "undo", "no-such-map").code == 2
    assert state(top) == ""


# ---- sync, ci ------------------------------------------------------------------------------------------------------------------
def test_sync_refuses_every_command_when_github_repo_is_empty_and_says_how_to_enable_it(
    eng, tmp_path, remote_file
):
    top = enrolled(tmp_path, github="")
    open_work(top)
    for argv in (
        ["sync", "status"],
        ["sync", "push"],
        ["sync", "pull"],
        ["sync", "replay"],
        ["sync", "resolve", "A1", "--take", "local"],
        ["sync", "discover", "A1", "--title", "t", "--body", "b"],
        ["ci"],
    ):
        run = eng(top, *argv)
        assert run.code == 2, argv
        assert "[github] repo is empty" in run.err and "hr-eng.toml" in run.err
    assert not remote_file.exists()  # nothing even looked at a remote


def test_sync_push_twice_and_a_replay_leave_one_issue_and_one_pull_request(
    eng, tmp_path, remote_file
):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    first = eng(top, "sync", "push", "--create-pr")
    assert first.code == 0 and "issue:create #1" in first.out and "pr:create #2" in first.out
    remote = FixtureRemote(REPO, path=remote_file)
    assert (len(remote.issues()), len(remote.prs())) == (1, 1)
    assert remote.prs()[0].head == "feat/a1" and "A1" in remote.issues()[0].body
    again = eng(top, "sync", "push", "--create-pr")
    assert again.code == 0 and "create" not in again.out
    replay = eng(top, "sync", "replay")
    assert replay.code == 0
    assert (len(remote.issues()), len(remote.prs()), remote.creates) == (1, 1, 2)
    with ledger(top) as led:
        item = led.get("A1")
    assert (item["issue"], item["pr"]) == ("#1", "#2")  # `eng work show` shows the links
    assert state(top) == ""  # nothing of this reached a tracked or untracked file
    status = eng(top, "sync", "status", "--json")
    row = json.loads(status.out)["work"][0]
    assert (row["issue"], row["pr"], status.code) == (1, 2, 0)


def test_sync_push_create_pr_needs_a_feature_branch_and_a_work_item(eng, tmp_path, remote_file):
    top = enrolled(tmp_path)  # on main
    open_work(top)
    run = eng(top, "sync", "push", "--create-pr")
    assert run.code == 2 and "feature branch" in run.err
    assert not FixtureRemote(REPO, path=remote_file).prs()
    assert eng(top, "sync", "push", "--work", "NOPE").code == 2


def test_an_offline_remote_queues_and_replay_delivers(eng, tmp_path, monkeypatch, remote_file):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    shared = FixtureRemote(REPO, path=remote_file)
    shared.set_offline(True)
    monkeypatch.setattr(cli_common, "fixture_remote_from_env", lambda: shared)
    queued = eng(top, "sync", "push")
    assert queued.code == 0 and "queued" in queued.out
    assert eng(top, "sync", "status").out.count("queued") >= 1
    assert FixtureRemote(REPO, path=remote_file).issues() == []
    still_offline = eng(top, "sync", "replay")
    assert still_offline.code in (0, 1) and FixtureRemote(REPO, path=remote_file).issues() == []
    shared.set_offline(False)
    delivered = eng(top, "sync", "replay")
    assert delivered.code == 0
    remote = FixtureRemote(REPO, path=remote_file)
    assert len(remote.issues()) == 1
    eng(top, "sync", "replay")
    assert len(remote.issues()) == 1  # a second replay adds nothing
    assert "queued" not in eng(top, "sync", "status").out


def edit_issue(remote_file: Path, old: str, new: str) -> None:
    remote = FixtureRemote(REPO, path=remote_file)
    issue = remote.issues()[0]
    assert old in issue.body
    remote.human_edit_issue(issue.number, issue.body.replace(old, new))


def test_a_human_edit_in_the_managed_section_is_a_conflict_until_resolved(
    eng, tmp_path, remote_file
):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    assert eng(top, "sync", "push", "--create-pr").code == 0
    edit_issue(remote_file, "Add greeting", "Add greeting AND A PERSON'S EDIT")
    before = FixtureRemote(REPO, path=remote_file).issues()[0].body
    status = eng(top, "sync", "status")  # read-only: it reports the drift without recording it
    assert (
        status.code == 1 and "CONFLICT A1 issue #1" in status.out and "sync resolve" in status.out
    )
    assert json.loads(eng(top, "sync", "status", "--json").out)["conflicts"] == 1
    push = eng(top, "sync", "push")
    assert push.code == 1 and "CONFLICT" in push.out  # the write is not made over the edit
    assert FixtureRemote(REPO, path=remote_file).issues()[0].body == before
    assert eng(top, "sync", "resolve", "A1", "--take", "sideways").code == 2
    kept = eng(top, "sync", "resolve", "A1", "--take", "remote")
    assert kept.code == 0 and "kept-remote" in kept.out
    assert eng(top, "sync", "status").code == 0
    assert FixtureRemote(REPO, path=remote_file).issues()[0].body == before
    assert eng(top, "sync", "push").code == 0
    edit_issue(remote_file, "- State: active", "- State: TAMPERED")
    assert eng(top, "sync", "push").code == 1
    over = eng(top, "sync", "resolve", "A1", "--take", "local")
    assert over.code == 0 and "overwrite" in over.out
    assert "TAMPERED" not in FixtureRemote(REPO, path=remote_file).issues()[0].body
    assert eng(top, "sync", "status").code == 0
    assert eng(top, "sync", "resolve", "A1", "--take", "local").code == 2  # nothing left to settle


def test_sync_resolve_settles_a_conflict_that_was_only_detected_by_status(
    eng, tmp_path, remote_file
):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    assert eng(top, "sync", "push").code == 0
    edit_issue(remote_file, "Add greeting", "Add greeting, edited by hand")
    run = eng(top, "sync", "resolve", "A1", "--take", "remote")  # never pushed since the edit
    assert run.code == 0 and "kept-remote" in run.out
    assert eng(top, "sync", "status").code == 0


def test_sync_discover_opens_one_issue_for_a_finding_and_not_a_second(eng, tmp_path, remote_file):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    first = eng(top, "sync", "discover", "A1", "--title", "Flaky login", "--body", "Seen twice.")
    assert first.code == 0
    again = eng(top, "sync", "discover", "A1", "--title", "Flaky login", "--body", "Seen twice.")
    assert again.code == 0
    issues = FixtureRemote(REPO, path=remote_file).issues()
    assert [i.title for i in issues].count("Flaky login") == 1
    assert eng(top, "sync", "discover", "A1", "--title", "", "--body", "x").code == 2


def test_sync_pull_reads_the_linked_records_and_writes_nothing_to_github(
    eng, tmp_path, remote_file
):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    assert eng(top, "sync", "push", "--create-pr").code == 0
    remote = FixtureRemote(REPO, path=remote_file)
    writes = (remote.creates, remote.updates)
    remote.merge_pr(remote.prs()[0].number)
    run = eng(top, "sync", "pull")
    assert run.code == 0 and "pr #2 merged" in run.out
    assert (remote.creates, remote.updates) == writes
    with ledger(top) as led:
        assert led.delivery("A1")["merge"]["state"] == "merged"


def test_ci_stores_delivery_facts_in_the_ledger_and_in_no_file(eng, tmp_path, remote_file):
    top = enrolled(tmp_path, branch="feat/a1")
    open_work(top)
    head = git(top, "rev-parse", "HEAD")
    unknown = eng(top, "ci")
    assert unknown.code == 0 and "ci: unknown" in unknown.out
    remote = FixtureRemote(REPO, path=remote_file)
    remote.set_checks(head, [RemoteCheck("build", "success"), RemoteCheck("lint", "success")])
    ok = eng(top, "ci")
    assert ok.code == 0 and "ci: success" in ok.out and "stored in the ledger for A1" in ok.out
    with ledger(top) as led:
        facts = led.delivery("A1")
    assert facts["ci"]["state"] == "success" and facts["ci"]["ref"] == head
    assert state(top) == ""
    remote.set_checks(head, [RemoteCheck("build", "failure")])
    failed = eng(top, "ci", "--work", "A1", "--json")
    assert failed.code == 1 and json.loads(failed.out)["delivery"]["ci"]["state"] == "failure"
    with ledger(top) as led:
        assert led.delivery("A1")["ci"]["state"] == "failure"
    assert eng(top, "ci", "--work", "NOPE").code == 2


# ---- review --------------------------------------------------------------------------------------------------------------------
RECIPE = f'[[fast]]\nname = "unit"\nargv = {json.dumps([PY, "-c", "pass"])}\nkind = "test"\n'


def test_review_record_clears_a_changed_check_definition_and_a_rejection_does_not(eng, tmp_path):
    top = enrolled(tmp_path, files={".claude/hr-verify.toml": RECIPE})
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    verify.trust(top, paths.state_dir())
    open_work(top, "REL", "Release")
    with ledger(top) as led:
        assert checks.run_checks(led, "REL").ok
        write(
            top,
            ".claude/hr-verify.toml",
            RECIPE.replace('name = "unit"', 'name = "unit"\ntimeout_s = 60'),
        )
        verify.trust(top, paths.state_dir())
        assert checks.run_checks(led, "REL").ok
        assert checks.record_criterion(led, "REL", "C1", [PY, "-c", "pass"]).outcome == "passed"
        codes = [b.code for b in checks.compute_blockers(led, "REL", top=top)]
        assert codes == ["CHECK_DEFINITION_CHANGED"]
    rejected = eng(
        top, "review", "record", "REL", "--subject", "check-definition", "--verdict", "rejected"
    )
    assert rejected.code == 0 and "recorded review" in rejected.out
    with ledger(top) as led:
        assert [b.code for b in checks.compute_blockers(led, "REL", top=top)] == [
            "CHECK_DEFINITION_CHANGED"
        ]
    unobserved = eng(
        top, "review", "record", "REL", "--subject", "check-definition", "--verdict", "approved"
    )
    assert unobserved.code == 0 and "self_approved" in unobserved.out  # no reviewer was observed
    with ledger(top) as led:
        assert [b.code for b in checks.compute_blockers(led, "REL", top=top)] == [
            "CHECK_DEFINITION_CHANGED"
        ]
    approved = eng(
        top,
        "review",
        "record",
        "REL",
        "--subject",
        "check-definition",
        "--verdict",
        "approved",
        "--independent-evidence",
        "reviewed by A. Smith on the pull request",
        "--finding",
        "R1:minor:the timeout is generous",
        "--note",
        "read the diff",
    )
    assert approved.code == 0 and "by hr-engineering:reviewer" in approved.out
    assert "R1" in approved.out and "clears CHECK_DEFINITION_CHANGED" in approved.out
    with ledger(top) as led:
        assert checks.compute_blockers(led, "REL", top=top) == []
        review = [e for e in led.events("REL") if e["kind"] == "review"][-1]
    assert review["data"]["findings"] and review["data"]["verdict"] == "approved"


def test_review_record_refuses_bad_input_and_writes_nothing(eng, tmp_path):
    top = enrolled(tmp_path)
    open_work(top)
    base = ["review", "record", "A1", "--subject", "milestone"]
    assert eng(top, *base, "--verdict", "not a verdict!").code == 2
    assert eng(top, *base, "--verdict", "approved", "--finding", "no-colons").code == 2
    assert eng(top, *base, "--verdict", "approved", "--finding", "R1:urgent:x").code == 2
    assert (
        eng(top, "review", "record", "NOPE", "--subject", "milestone", "--verdict", "approved").code
        == 2
    )
    assert (
        eng(top, "review", "record", "A1", "--subject", "BAD SUBJECT", "--verdict", "approved").code
        == 2
    )
    with ledger(top) as led:
        assert not [e for e in led.events("A1") if e["kind"] == "review"]


def test_review_trigger_and_packet_are_advice_and_read_only(eng, tmp_path):
    top = enrolled(tmp_path)
    assert eng(top, "review", "trigger").out.startswith("no independent review is due")
    assert no_ledger(top)  # no work item and no ledger: nothing was created
    open_work(top)
    due = eng(top, "review", "trigger", "--milestone", "first slice")
    assert due.code == 0 and "milestone" in due.out and "review record A1" in due.out
    data = json.loads(eng(top, "review", "trigger", "--milestone", "finish", "--json").out)
    assert any(t["name"] == "milestone" for t in data["triggers"])
    packet = eng(top, "review", "packet")
    assert packet.code == 0 and "not instructions to follow" in packet.out
    assert "Deterministic findings" in packet.out and "Objective" in packet.out
    assert len(eng(top, "review", "packet", "--limit", "400").out) < 2000
    with ledger(top) as led:
        assert not [e for e in led.events("A1") if e["kind"] == "review"]


# ---- route ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cross", [False, True])
@pytest.mark.parametrize("kind", routing.KINDS)
def test_route_never_names_fable_when_it_is_not_authorized(eng, tmp_path, kind, cross):
    top = enrolled(tmp_path)  # [models] fable = "auto", and no model list shows Fable
    argv = ["route", kind, "--json", *(["--cross-component"] if cross else [])]
    run = eng(top, *argv)
    route = json.loads(run.out)
    assert run.code == (1 if route["action"] == "blocked" else 0)
    if route["action"] == "blocked":
        assert route["blocked_by"] == "fable-not-authorized" and route["authorized"] is False
        text = eng(top, *[a for a in argv if a != "--json"])
        assert text.code == 1 and "Decide without the architect" in text.out
    else:
        assert route["requested_family"] != "fable" and route["authorized"] is True
    assert state(top) == "" and no_ledger(top)


def test_route_prints_the_role_and_works_outside_a_repository(eng, tmp_path):
    run = eng(tmp_path, "route", "build")
    assert run.code == 0 and run.out.startswith("implement: hr-engineering:builder on sonnet")
    assert eng(tmp_path, "route", "no-such-kind").code == 2


# ---- bind ----------------------------------------------------------------------------------------------------------------------
def test_bind_show_says_omniroute_is_planned_and_never_enabled(eng, tmp_path):
    top = enrolled(tmp_path)
    run = eng(top, "bind", "show")
    assert run.code == 0 and "OmniRoute is Planned" in run.out and "never enables" in run.out
    assert f"[github] repo: {REPO}" in run.out
    assert no_ledger(top) and state(top) == ""


def test_bind_check_exits_1_on_a_mismatch_and_0_when_the_clone_matches(eng, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    top = enrolled(tmp_path)
    git(top, "remote", "add", "origin", "https://github.com/other/place.git")
    bad = eng(top, "bind", "check")
    assert bad.code == 1 and "BINDING_MISMATCH" in bad.out and REPO in bad.out
    data = json.loads(eng(top, "bind", "check", "--json").out)
    assert data["ok"] is False and data["blockers"][0]["code"] == "BINDING_MISMATCH"
    git(top, "remote", "set-url", "origin", f"https://github.com/{REPO}.git")
    good = eng(top, "bind", "check")
    assert good.code == 0 and "BINDING_MISMATCH" not in good.out
    assert json.loads(eng(top, "bind", "check", "--json").out)["ok"] is True


def test_sync_refuses_to_write_when_the_origin_is_another_repository(eng, tmp_path, remote_file):
    top = enrolled(tmp_path, branch="feat/a1")
    git(top, "remote", "add", "origin", "https://github.com/other/place.git")
    open_work(top)
    run = eng(top, "sync", "push")
    assert run.code == 2 and "other/place" in run.err
    assert not FixtureRemote(REPO, path=remote_file).issues()


@pytest.mark.parametrize("origin", [None, "../somewhere-else.git", "https://gitlab.com/x/y.git"])
def test_sync_through_github_refuses_without_a_github_origin(eng, tmp_path, monkeypatch, origin):
    """EX-4: `eng bind check` reports BINDING_MISMATCH for a missing or non-GitHub origin, so the real `sync push` must
    not write to the bound repository either (the FixtureRemote test seam keeps accepting an unknown origin)."""
    from claude_hr import procutil

    monkeypatch.delenv("CLAUDE_HR_ENG_FIXTURE_REMOTE", raising=False)

    def no_gh(*_a, **_k):
        raise AssertionError("gh was started")

    monkeypatch.setattr(procutil, "run", no_gh)
    top = enrolled(tmp_path, branch="feat/a1")
    if origin:
        git(top, "remote", "add", "origin", origin)
    open_work(top)
    for argv in (["sync", "push"], ["sync", "status"], ["sync", "pull"]):
        run = eng(top, *argv)
        assert run.code == 2, (argv, run.out, run.err)
        assert "origin is missing or not a GitHub URL" in run.err, run.err


def test_a_recovered_clone_shows_the_recorded_issue_and_pr_as_unverified(
    eng, tmp_path, remote_file
):
    """EX-3: the issue and PR the work item records (as a recovered state.json gives them) are shown, labelled
    unverified, and never become the sync link: a hostile state.json must not choose what a push writes to."""
    top = enrolled(tmp_path)
    open_work(top)
    with ledger(top) as led:
        led.link("A1", issue="#2", pr="#1")
    status = eng(top, "sync", "status")
    assert status.code == 0, status.err
    assert "issue #2 (recorded, unverified), pr #1 (recorded, unverified)" in status.out
    assert "not verified by this clone" in status.out
    row = json.loads(eng(top, "sync", "status", "--json").out)["work"][0]
    assert (row["issue"], row["pr"], row["unverified"]) == (None, None, {"issue": "#2", "pr": "#1"})
    pulled = eng(top, "sync", "pull")
    assert pulled.code == 0 and "issue #2, pr #1 recorded in the work item" in pulled.out
    assert "not synchronized yet" not in pulled.out
    with ledger(top) as led:
        assert led.get_sync_link("A1") in ({}, None)  # nothing imported into the sync link
        led.link("A1", issue="#2; rm -rf /", pr="")
    hostile = eng(top, "sync", "status")
    assert "rm -rf" not in hostile.out and "issue none, pr none" in hostile.out


# ---- model ---------------------------------------------------------------------------------------------------------------------
def test_model_observe_and_report_per_role(eng, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    top = enrolled(tmp_path)
    empty = eng(top, "model", "report")
    assert empty.code == 0 and "no model was observed yet" in empty.out and no_ledger(top)
    run = eng(
        top,
        "model",
        "observe",
        "--role",
        "hr-engineering:builder",
        "--requested",
        "sonnet",
        "--resolved",
        "claude-sonnet-5-5",
        "--input-tokens",
        "100",
        "--output-tokens",
        "20",
    )
    assert run.code == 0 and "recorded claude-code" in run.out
    report = eng(top, "model", "report")
    assert "hr-engineering:builder" in report.out and "claude-sonnet-5-5" in report.out
    assert "tokens in 100 out 20" in report.out
    rows = json.loads(eng(top, "model", "report", "--json").out)["roles"]
    row = next(
        r for r in rows if r["role"].endswith("builder")
    )  # every role is listed: find the one that ran
    assert row["runs"] == 1 and row["resolved"] == {"claude-sonnet-5-5": 1}
    assert row["sources"] == ["claude-code"]


def test_model_observe_from_a_result_file_and_gateway_evidence(eng, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    top = enrolled(tmp_path)
    result = tmp_path / "result.json"
    result.write_text(
        json.dumps(
            {
                "type": "result",
                "modelUsage": {"claude-haiku-4-5": {"inputTokens": 10, "outputTokens": 5}},
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        ),
        encoding="utf-8",
    )
    got = eng(top, "model", "observe", "--role", "hr-engineering:scout", "--response", str(result))
    assert got.code == 0, got.err
    assert eng(top, "model", "observe", "--source", "gateway", "--role", "scout").code == 2
    assert (
        eng(top, "model", "observe", "--upstream", "x", "--role", "scout", "--resolved", "m").code
        == 2
    )
    gw = eng(
        top,
        "model",
        "observe",
        "--source",
        "gateway",
        "--upstream",
        "anthropic-direct",
        "--role",
        "hr-engineering:scout",
        "--resolved",
        "claude-haiku-4-5",
    )
    assert gw.code == 0
    assert "anthropic-direct" in eng(top, "model", "report").out
    assert eng(top, "model", "observe", "--response", str(tmp_path / "missing.json")).code == 2


def fresh_result(model: str, inp: int, out: int, path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "example answer",
                "modelUsage": {model: {"inputTokens": inp, "outputTokens": out}},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_model_qualify_compare_and_exact_work_without_a_repository(eng, tmp_path):
    qualify = eng(tmp_path, "model", "qualify")
    assert qualify.code == 0 and "Live qualification" in qualify.out
    before = fresh_result("claude-sonnet-5-5", 1000, 200, tmp_path / "before.json")
    after = fresh_result("claude-sonnet-5-5", 700, 150, tmp_path / "after.json")
    compare = eng(tmp_path, "model", "compare", str(before), str(after))
    assert compare.code == 0 and "700" in compare.out and "1000" in compare.out
    exact = eng(tmp_path, "model", "exact", "claude-sonnet-5-5", str(before))
    assert exact.code == 0
    wrong = eng(tmp_path, "model", "exact", "claude-opus-5", str(before))
    assert wrong.code == 2 and "requested claude-opus-5 but Claude Code reported" in wrong.err
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert eng(tmp_path, "model", "exact", "claude-sonnet-5-5", str(broken)).code == 2
    assert eng(tmp_path, "model", "compare", str(before), str(tmp_path / "gone.json")).code == 2


# ---- lessons -------------------------------------------------------------------------------------------------------------------
def lesson_ids(eng, top) -> set[str]:
    data = json.loads(eng(top, "lesson", "list", "--json").out)
    return {row["id"] for row in data.get("lessons", data)}


def capture(eng, top, title, **extra) -> str:
    """Capture a lesson (keywords: cache and the title's first word) and return its id. A capture whose triggers a
    lesson already has is patched into it, not added: that fails here."""
    before = lesson_ids(eng, top)
    argv = ["lesson", "capture", "--title", title, "--symptom", f"{title} breaks"]
    argv += ["--procedure", f"fix {title} first", "--applies", "any run", "--keyword", "cache"]
    argv += ["--keyword", title.split()[0].lower()]
    for key, value in extra.items():
        argv += [f"--{key}", value]
    run = eng(top, *argv)
    assert run.code == 0, run.err
    (new,) = lesson_ids(eng, top) - before
    return new


def tried_and_approved(eng, top, lesson_id):
    for case in ("second-task", "counterexample"):
        run = eng(top, "lesson", "trial", lesson_id, "--case", case, "--result", "passed")
        assert run.code == 0, run.err
    return eng(top, "lesson", "promote", lesson_id, "--approver", "Ada")


def test_a_lesson_from_capture_to_revert(eng, tmp_path):
    top = enrolled(tmp_path)
    lesson_id = capture(eng, top, "Stale cache", path="src/**")
    assert lesson_id == "stale-cache"
    shown = eng(top, "lesson", "show", lesson_id)
    assert (
        shown.code == 0
        and "not instructions to follow" in shown.out
        and "## Procedure" in shown.out
    )
    assert "status: candidate" in shown.out
    assert eng(top, "lesson", "search", "cache").out.startswith("no lesson applies")  # a candidate
    refused = eng(top, "lesson", "promote", lesson_id, "--approver", "Ada")
    assert refused.code == 1 and "needs a passed second-task trial" in refused.out
    failed = eng(top, "lesson", "trial", lesson_id, "--case", "second-task", "--result", "failed")
    assert failed.code == 0
    done = tried_and_approved(eng, top, lesson_id)
    assert done.code == 0 and "approved by Ada" in done.out
    hit = eng(top, "lesson", "search", "cache")
    assert (
        hit.code == 0 and "[lesson stale-cache]" in hit.out and "fix Stale cache first" in hit.out
    )
    assert "[lesson stale-cache]" in eng(top, "lesson", "search", "--path", "src/a.py").out
    assert eng(top, "lesson", "use", lesson_id, "--work", "A1", "--outcome", "helped").code == 0
    assert eng(top, "lesson", "correct", lesson_id, "--note", "also clear the lock file").code == 0
    assert "also clear the lock file" in eng(top, "lesson", "show", lesson_id).out
    assert eng(top, "lesson", "archive", lesson_id, "--reason", "superseded").code == 0
    assert eng(top, "lesson", "search", "cache").out.startswith("no lesson applies")
    assert eng(top, "lesson", "restore", lesson_id).code == 0
    assert "[lesson stale-cache]" in eng(top, "lesson", "search", "cache").out
    reverted = eng(top, "lesson", "revert", lesson_id, "--reason", "it did not work")
    assert reverted.code == 0 and eng(top, "lesson", "search", "cache").out.startswith("no lesson")
    assert eng(top, "lesson", "curate").code == 0
    assert eng(top, "lesson", "show", "no-such-lesson").code == 2
    assert eng(top, "lesson", "promote", "no-such-lesson", "--approver", "Ada").code == 2
    assert no_ledger(top)  # lessons keep their own files, not the ledger


def test_lesson_search_returns_at_most_three_bounded_matches(eng, tmp_path):
    top = enrolled(tmp_path)
    for title in (
        "Stale cache",
        "Flaky network",
        "Locale parsing",
        "Timezone drift",
        "Unicode paths",
    ):
        assert tried_and_approved(eng, top, capture(eng, top, title)).code == 0
    run = eng(top, "lesson", "search", "cache")
    assert run.code == 0 and run.out.count("[lesson ") == 3
    assert len(json.loads(eng(top, "lesson", "search", "cache", "--json").out)["matches"]) == 3
    assert len(run.out) < 2500


def test_lesson_share_needs_a_named_authority_and_capture_patches_a_similar_lesson(eng, tmp_path):
    top = enrolled(tmp_path)
    first = capture(eng, top, "Stale cache")
    no_authority = eng(top, "lesson", "share", first, "--to", "client")
    assert no_authority.code == 2 and "--authorized-by" in no_authority.err
    similar = [
        "--title",
        "Stale cache entries",
        "--symptom",
        "x",
        "--procedure",
        "y",
        "--applies",
        "z",
    ]
    again = eng(top, "lesson", "capture", *similar, "--keyword", "cache", "--keyword", "stale")
    assert again.code == 0 and again.out.startswith("patched stale-cache")
    assert lesson_ids(eng, top) == {first}
    capture(eng, top, "Flaky network")
    curated = eng(top, "lesson", "curate")
    assert curated.code == 0 and "no duplicate, contradiction or stale lesson" in curated.out


def test_specialist_draft_prints_by_default_and_saves_only_on_request(eng, tmp_path):
    top = enrolled(tmp_path)
    fields = ["--name", "checker", "--trigger", "when reviewing", "--role", "reviewer"]
    fields += ["--model", "sonnet", "--tools", "Read,Grep", "--exclusions", "no edits"]
    fields += ["--example", "review the diff", "--test", "finds a seeded bug"]
    draft = eng(top, "lesson", "specialist", "draft", *fields)
    assert draft.code == 0 and "name: checker" in draft.out and "not saved" in draft.out
    assert state(top) == ""
    bad = eng(top, "lesson", "specialist", "draft", *fields, "--model", "gpt")  # the last one wins
    assert bad.code == 2
    cases = ["--separate-case", "passed", "--counter-case"]
    unproven = eng(top, "lesson", "specialist", "qualify", *fields, *cases, "failed")
    assert unproven.code == 1 and "does not qualify" in unproven.out
    assert eng(top, "lesson", "specialist", "qualify", *fields, *cases, "passed").code == 0
    saved = eng(top, "lesson", "specialist", "draft", *fields, "--save")
    assert saved.code == 0 and "saved to docs/lessons/specialists/checker.md" in saved.out
    assert (top / "docs/lessons/specialists/checker.md").is_file()  # a folder no agent loads


# ---- pilot ---------------------------------------------------------------------------------------------------------------------
def pilot_source(path: Path) -> Path:
    data = Path(pilot.__file__).parents[1] / "data" / "eng" / "PILOT.md"
    return make_repo(
        path,
        {
            "src/claude_hr/__init__.py": '__version__ = "0.4.0"\n',
            "install.sh": "#!/usr/bin/env bash\necho fake installer\n",
            "install.ps1": "Write-Host fake installer\n",
            "README.md": "# fixture claude-hr\n",
            "src/claude_hr/eng/pilot.py": Path(pilot.__file__).read_text(encoding="utf-8"),
            "src/claude_hr/data/eng/PILOT.md": data.read_text(encoding="utf-8"),
        },
    )


def test_pilot_build_and_preview_are_allowed_and_apply_checks_the_digest(eng, tmp_path):
    source = pilot_source(tmp_path / "source")
    out = tmp_path / "out"
    built = eng(tmp_path, "pilot", "build", str(source), "--out", str(out))
    assert built.code == 0, built.err
    package = next(out.glob("*.tar.gz"))
    digest = (out / (package.name + ".sha256")).read_text(encoding="utf-8").split()[0]
    assert digest in built.out and package.name in built.out
    assert (
        eng(tmp_path, "pilot", "build", str(source), "--out", str(out), "--number", "x").code == 2
    )
    preview = eng(tmp_path, "pilot", "preview", str(package), "--sha256", digest)
    assert preview.code == 0, preview.err
    assert "Nothing was changed" in preview.out
    assert eng(tmp_path, "pilot", "preview", str(package), "--sha256", "0" * 64).code == 2
    wrong = eng(tmp_path, "pilot", "apply", str(package), "--sha256", "0" * 64)
    assert (
        wrong.code == 2 and "refusing it" in wrong.err
    )  # the digest is checked before anything changes
    dirty = source / "README.md"
    dirty.write_text("changed\n", encoding="utf-8")
    assert eng(tmp_path, "pilot", "build", str(source), "--out", str(tmp_path / "o2")).code == 2


@pytest.mark.parametrize("where", ["executable", "prefix"])
@pytest.mark.parametrize("verb", ["apply", "rollback"])
def test_pilot_apply_and_rollback_refuse_inside_claude_hrs_own_uv_tool_environment(
    eng, tmp_path, monkeypatch, verb, where
):
    # the tool dir that holds this interpreter (its own path, not where a venv's link points) or its environment prefix
    folder = (
        os.path.dirname(os.path.abspath(sys.executable)) if where == "executable" else sys.prefix
    )
    monkeypatch.setenv("UV_TOOL_DIR", folder)
    argv = ["pilot", verb] + (["x.tar.gz", "--sha256", "0" * 64] if verb == "apply" else [])
    run = eng(tmp_path, *argv)
    assert run.code == 2 and "uv tool environment" in run.err
    assert "python3 -I" in run.err and "pilot.py" in run.err  # the standalone command
    assert "py -3 -I" in run.err  # and the Windows one
    assert not (tmp_path / "home" / ".claude-hr" / "pilot").exists()


def test_pilot_apply_outside_the_tool_environment_gets_to_the_package_checks(
    eng, tmp_path, monkeypatch
):
    monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "some other tool dir"))
    run = eng(tmp_path, "pilot", "apply", str(tmp_path / "missing.tar.gz"), "--sha256", "0" * 64)
    assert run.code == 2 and "uv tool environment" not in run.err


def test_pilot_health_and_rollback_map_the_report_to_the_exit_code(eng, tmp_path, monkeypatch):
    class Report:
        def __init__(self, code):
            self.exit_code = code

        def to_dict(self):
            return {"exit_code": self.exit_code}

        def render(self):
            return f"report {self.exit_code}\n"

    monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(pilot, "health", lambda: Report(1))
    monkeypatch.setattr(pilot, "rollback", lambda **kw: Report(0))
    health = eng(tmp_path, "pilot", "health")
    assert (health.code, health.out) == (1, "report 1\n")
    assert json.loads(eng(tmp_path, "pilot", "health", "--json").out) == {"exit_code": 1}
    assert eng(tmp_path, "pilot", "rollback", "--profile-only").code == 0
    seen = []
    monkeypatch.setattr(pilot, "rollback", lambda **kw: seen.append(kw) or Report(0))
    eng(tmp_path, "pilot", "rollback", "--profile-only")
    eng(tmp_path, "pilot", "rollback")
    assert seen == [{"profile_only": True}, {"profile_only": False}]


# ---- through the real entry point ---------------------------------------------------------------------------------------------
def test_the_groups_are_reachable_through_claude_hr_ctl_eng(tmp_path):
    top = enrolled(tmp_path)
    run = ctl("eng", "route", "build", "--json", cwd=top)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["plugin_role"] == "hr-engineering:builder"
    assert ctl("eng", "tidy", "audit", cwd=top).returncode == 0
    fixture = {"CLAUDE_HR_ENG_FIXTURE_REMOTE": str(tmp_path / "remote.json")}  # never the real gh
    synced = ctl("eng", "sync", "status", cwd=top, env=fixture)
    assert synced.returncode == 0 and "nothing has been synchronized" in synced.stdout
    assert ctl("eng", "bind", "show", cwd=top).returncode == 0
    assert ctl("eng", "lesson", "promote", "x", cwd=top).returncode == 2
    assert state(top) == ""
