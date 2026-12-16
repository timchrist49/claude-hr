"""`claude-hr-ctl eng ...`, the core workflow verbs (src/claude_hr/eng/cli.py, docs/ENGINEERING.md section 9), run the way
a person types them: through `python -m claude_hr.ctl` in throwaway git repositories under tmp_path.

Covered: help without a repository, the lazy import (ctl start-up never loads the engineering package), refusals outside
a repository and outside an enrolled project, exit codes 0/1/2, stable --json, enroll (dry run, apply, second run),
status, resume choices (read-only), the hotfix flow end to end, recover into a fresh clone, handoff write and check, plan
new/check/revise/set with a deleted deliverable, check run with a trusted recipe, and doctor.

Everything runs under the autouse sandbox of conftest.py (CLAUDE_HR_HOME and the Claude config in tmp_path); the
children inherit it through eng_helpers.child_env, so trust recorded here is the trust the child reads.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from eng_helpers import bare_remote, child_env, clone, commit_all, ctl, git, make_repo, write

from claude_hr import paths, verify

PY = sys.executable


def eng(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return ctl("eng", *args, cwd=repo)


def eng_json(repo: Path, *args: str, rc: int = 0):
    run = eng(repo, *args, "--json")
    assert run.returncode == rc, (run.returncode, run.stdout, run.stderr)
    data = json.loads(run.stdout)
    # stable: sorted keys, two-space indent
    assert run.stdout.strip() == json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False)
    return data


def ok(run: subprocess.CompletedProcess, rc: int = 0) -> str:
    assert run.returncode == rc, (run.returncode, run.stdout, run.stderr)
    return run.stdout


def refused(run: subprocess.CompletedProcess, fragment: str = "") -> str:
    assert run.returncode == 2, (run.returncode, run.stdout, run.stderr)
    assert run.stderr.startswith("eng: "), run.stderr
    assert "Traceback" not in run.stderr
    assert fragment in run.stderr, run.stderr
    return run.stderr


def ledger_dir(repo: Path) -> Path:
    return (
        Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "claude-hr-eng"
    )


def enrolled(tmp_path: Path, name: str = "work tree", files: dict[str, str] | None = None) -> Path:
    base = {".gitignore": "__pycache__/\n*.pyc\n", "README.md": "# fixture\n"}
    repo = make_repo(tmp_path / name, {**base, **(files or {})})
    ok(eng(repo, "enroll", "--apply"))
    commit_all(repo, "enroll")
    return repo


def new_work(repo: Path, work_id: str, *criteria: str, extra: tuple[str, ...] = ()) -> None:
    args = ["work", "new", work_id, "--objective", f"objective of {work_id}", *extra]
    for text in criteria or ("it works",):
        args += ["--criterion", text]
    ok(eng(repo, *args))


def passing(work_id: str, key: str = "C1") -> tuple[str, ...]:
    return ("check", "record", work_id, key, "--", PY, "-B", "-c", "print('ok')")


# ---- frame: help, laziness, refusals ------------------------------------------------------------------------------------------
def test_help_works_with_no_repository(tmp_path):
    for args in (
        ("--help",),
        ("work", "--help"),
        ("plan", "check", "--help"),
        ("doctor", "--help"),
    ):
        run = ctl("eng", *args, cwd=tmp_path)
        assert run.returncode == 0 and "usage: claude-hr-ctl eng" in run.stdout, (args, run.stderr)
    bare = ctl("eng", cwd=tmp_path)
    assert bare.returncode == 0 and "enroll" in bare.stdout and "handoff" in bare.stdout
    group_only = ctl("eng", "work", cwd=tmp_path)
    assert group_only.returncode == 2 and "finish" in group_only.stdout
    usage = ctl("eng", "work", "new", cwd=tmp_path)  # missing ID and --objective: argparse refuses
    assert usage.returncode == 2 and "required" in usage.stderr
    refused(ctl("eng", "status", cwd=tmp_path), "not inside a git work tree")


def test_ctl_start_up_never_imports_the_engineering_package(tmp_path):
    probe = (
        "import json, sys, time\n"
        "t = time.perf_counter()\n"
        "from claude_hr import ctl\n"
        "try:\n"
        "    ctl.main(['--version'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "after_version = sorted(m for m in sys.modules if m.startswith('claude_hr.eng'))\n"
        "before = set(sys.modules)\n"
        "rc = ctl.main(['eng', '--help'])\n"
        "added = sorted(set(sys.modules) - before)\n"
        "print(json.dumps({'version': after_version, 'rc': rc, 'added': added}))\n"
    )
    run = subprocess.run(
        [PY, "-c", probe],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=child_env(),
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout.strip().splitlines()[-1])
    assert data["version"] == [], "a plain claude-hr-ctl command imported the engineering package"
    assert data["rc"] == 0
    assert "claude_hr.eng.cli" in data["added"]
    # --help builds the parser only: no ledger, no SQLite, no git helpers, no plan parser
    for heavy in ("sqlite3", "claude_hr.eng.ledger", "claude_hr.eng.plan", "claude_hr.eng.checks"):
        assert heavy not in data["added"], heavy


def test_refused_outside_an_enrolled_project_and_nothing_is_created(tmp_path):
    repo = make_repo(tmp_path / "plain")
    for args in (("status",), ("work", "list"), ("resume",), ("doctor",), ("handoff", "check")):
        refused(eng(repo, *args), "eng enroll --apply")
    refused(eng(repo, "work", "new", "W1", "--objective", "x", "--criterion", "y"), "not enrolled")
    assert not ledger_dir(repo).exists()
    assert git(repo, "status", "--porcelain") == ""


# ---- enroll -------------------------------------------------------------------------------------------------------------------
def test_enroll_dry_run_then_apply_then_a_second_run_changes_nothing(tmp_path):
    repo = make_repo(tmp_path / "proj", {"README.md": "# p\n", "AGENTS.md": "# agents\n"})
    git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    dry = eng(repo, "enroll")
    text = ok(dry)
    assert "would create" in text and ".claude/hr-eng.toml" in text
    assert "nothing talks to GitHub (origin is github.com/acme/widgets)" in text
    assert not (repo / ".claude" / "hr-eng.toml").exists(), "a dry run wrote the config"
    assert git(repo, "status", "--porcelain") == ""
    plan = eng_json(repo, "enroll")
    assert plan["apply"] is False and plan["changes"] is True
    applied = eng_json(repo, "enroll", "--apply", "--client", "acme")
    assert ".claude/hr-eng.toml" in applied["written"] and applied["errors"] == []
    # SPEC-6: the existing AGENTS.md only got the block appended, and the report says so
    assert applied["how"]["AGENTS.md"] == "added"
    assert applied["how"][".claude/hr-eng.toml"] == "created"
    config = (repo / ".claude" / "hr-eng.toml").read_text(encoding="utf-8")
    assert 'client = "acme"' in config and "acme/widgets" not in config  # origin is never copied
    assert "claude-hr-eng" in (repo / "AGENTS.md").read_text(
        encoding="utf-8"
    )  # the existing entry file
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}
    again = eng(repo, "enroll", "--apply", "--github", "other/repo")
    assert "already enrolled: nothing changed" in ok(again)
    assert "--client and --github change nothing" in again.stdout
    after = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}
    assert before == after
    assert eng_json(repo, "enroll")["changes"] is False
    assert "already enrolled: nothing to change" in ok(eng(repo, "enroll"))


def test_enroll_refuses_a_bad_github_name_and_writes_nothing(tmp_path):
    repo = make_repo(tmp_path / "proj")
    refused(eng(repo, "enroll", "--apply", "--github", "not a repo"))
    assert not (repo / ".claude").exists()


# ---- status, resume, work ------------------------------------------------------------------------------------------------------
def test_status_before_and_after_work_exists(tmp_path):
    repo = enrolled(tmp_path)
    before = eng_json(repo, "status")
    assert before["ledger"] is False and before["work"] == [] and before["plan"] is None
    assert before["binding"]["ok"] is True
    assert "no ledger in this clone yet" in ok(eng(repo, "status"))
    assert not ledger_dir(repo).exists(), "status created a ledger"
    new_work(repo, "W1", "the parser accepts --name")
    after = eng_json(repo, "status")
    assert after["ledger"] is True and [w["id"] for w in after["work"]] == ["W1"]
    leaf = after["leaves"][0]
    assert [b["code"] for b in leaf["blockers"]] == ["CRITERION_NO_CHECK"]
    assert leaf["next_check"]["command"].startswith("claude-hr-ctl eng check record W1 C1 --")


def test_resume_lists_two_leaves_and_writes_nothing(tmp_path):
    repo = enrolled(tmp_path)
    new_work(repo, "A1")
    new_work(repo, "B2")
    db = ledger_dir(repo) / "ledger.sqlite3"
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    choices = eng_json(repo, "resume")
    assert choices["state"] == "several" and [x["id"] for x in choices["leaves"]] == ["A1", "B2"]
    text = ok(eng(repo, "resume"))
    assert "pick one (nothing was written)" in text and "claude-hr-ctl eng resume B2" in text
    shown = eng_json(repo, "resume", "A1")
    assert shown["work"]["id"] == "A1" and shown["report"] is None
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest, (
        "a read-only resume wrote the ledger"
    )
    refused(eng(repo, "resume", "A1", "--note", "only a note"), "--note and --next together")
    refused(eng(repo, "resume", "A1", "--note", "n", "--next", "x"), "expected paused")


def test_the_hotfix_flow_end_to_end(tmp_path):
    repo = enrolled(tmp_path)
    new_work(repo, "REL", "the release archive runs")
    ok(eng(repo, *passing("REL")))
    out = ok(
        eng(
            repo,
            "work",
            "interrupt",
            "REL",
            "HOT",
            "--objective",
            "fix prod login",
            "--criterion",
            "login works again",
            "--next",
            "rebuild the archive",
        )
    )
    assert "REL paused" in out and "HOT active (child of REL)" in out
    paused = eng(repo, "work", "finish", "REL", "--json")
    assert paused.returncode == 1
    assert "WORK_NOT_ACTIVE" in {b["code"] for b in json.loads(paused.stdout)["blockers"]}
    refused(eng(repo, "resume", "REL", "--note", "n", "--next", "x"), "open child")
    write(repo, "app/login.py", "OK = True\n")
    ok(eng(repo, *passing("HOT")))
    finished = eng_json(repo, "work", "finish", "HOT")
    assert finished["ok"] is True and finished["state"] == "locally_checked"
    report = eng_json(
        repo,
        "resume",
        "REL",
        "--note",
        "login fixed",
        "--next",
        "rebuild",
        "--invalidate",
        "C1",
        "--because",
        "the login module changed",
    )
    assert report["children"] == [
        {"id": "HOT", "objective": "fix prod login", "state": "locally_checked"}
    ]
    assert "app/login.py" in report["changed_paths"]
    assert any(c.get("criterion") == "C1" for c in report["invalidated_checks"])
    blocked = eng(repo, "work", "finish", "REL")
    assert blocked.returncode == 1 and "CRITERION_STALE C1" in blocked.stdout
    ok(eng(repo, *passing("REL")))
    assert eng_json(repo, "work", "finish", "REL")["ok"] is True


def test_work_verbs_and_their_refusals(tmp_path):
    repo = enrolled(tmp_path)
    refused(
        eng(repo, "work", "new", "W1", "--objective", "x", "--criterion", "a::r1::test"), "plan ID"
    )
    refused(
        eng(repo, "work", "new", "W1", "--objective", "x", "--criterion", "a::::nope"),
        "unknown kind",
    )
    assert not ledger_dir(repo).exists(), "a refused work new created the ledger"
    refused(eng(repo, "work", "show", "W1"), "no engineering ledger")
    new_work(repo, "W1", "first::R1::test", "second")
    shown = eng_json(repo, "work", "show", "W1")
    assert [c["req"] for c in shown["work"]["criteria"]] == ["R1", ""]
    assert [c["kind"] for c in shown["work"]["criteria"]] == ["test", "acceptance"]
    ok(eng(repo, "work", "note", "W1", "looked at the parser"))
    ok(eng(repo, "work", "next", "W1", "write the test"))
    assert eng_json(repo, "work", "list")[0]["next_step"] == "write the test"
    assert (
        eng_json(repo, "work", "hypothesis", "W1", "--text", "cache", "--evidence", "log")[
            "failed_hypotheses"
        ]
        == 1
    )
    ok(eng(repo, "work", "claim", "W1", "--owner", "builder", "--path", "src/**"))
    new_work(repo, "W2")
    refused(eng(repo, "work", "claim", "W2", "--owner", "tester", "--path", "src/a.py"), "overlaps")
    assert eng_json(repo, "work", "release", "W1")["released"] == 1
    revised = eng_json(
        repo, "work", "revise", "W1", "--reason", "scope", "--next", "again", "--criterion", "third"
    )
    assert revised["revision"] == 2 and [c["text"] for c in revised["criteria"]] == ["third"]
    assert eng_json(repo, "work", "reconcile", "W1")["parent"] == "W1"
    ok(eng(repo, "work", "cancel", "W2", "--note", "duplicate"))
    assert [w["id"] for w in eng_json(repo, "work", "list")] == ["W1"]
    assert {w["state"] for w in eng_json(repo, "work", "list", "--all")} == {"active", "cancelled"}
    refused(eng(repo, "work", "note", "NOPE", "x"))
    # the same command twice gives the same bytes
    assert (
        eng(repo, "work", "list", "--all", "--json").stdout
        == eng(repo, "work", "list", "--all", "--json").stdout
    )


# ---- recover and handoff --------------------------------------------------------------------------------------------------------
def test_handoff_write_then_check_reports_a_handoff_behind_the_ledger(tmp_path):
    repo = enrolled(tmp_path)
    no_ledger = eng_json(repo, "handoff", "check")
    assert no_ledger["ledger"] is False and no_ledger["behind"] is False
    new_work(repo, "W1")
    written = eng_json(repo, "handoff", "write")
    assert written["written"] == ["docs/handoff/CURRENT.md", "docs/handoff/state.json"]
    assert "committing and pushing is your act" in ok(eng(repo, "handoff", "write"))
    uncommitted = eng(repo, "handoff", "check")
    assert uncommitted.returncode == 1 and "W1: not in the committed handoff" in uncommitted.stdout
    commit_all(repo, "handoff")
    assert eng_json(repo, "handoff", "check")["behind"] is False
    ok(eng(repo, "work", "note", "W1", "progress"))
    behind = eng_json(repo, "handoff", "check", rc=1)
    assert behind["behind"] is True and behind["differences"][0]["work"] == "W1"
    assert "events" in behind["differences"][0]["detail"]
    ok(eng(repo, "work", "revise", "W1", "--reason", "more", "--next", "n"))
    again = eng_json(repo, "handoff", "check", rc=1)
    assert again["differences"][0]["detail"] == "revision 1 -> 2"


def test_recover_rebuilds_the_work_in_a_fresh_clone(tmp_path):
    origin = bare_remote(tmp_path / "origin.git")
    first = enrolled(tmp_path, "first clone")
    git(first, "remote", "add", "origin", str(origin))
    new_work(first, "W1", "it greets")
    ok(eng(first, "handoff", "write"))
    commit_all(first, "handoff")
    git(first, "push", "-q", "origin", "main")
    second = clone(origin, tmp_path / "second clone")
    assert not ledger_dir(second).exists()
    report = eng_json(second, "recover")
    assert report == {"conflicts": [], "created": ["W1"], "skipped": []}
    assert eng_json(second, "recover") == {"conflicts": [], "created": [], "skipped": ["W1"]}
    listed = eng_json(second, "work", "list")
    assert [w["id"] for w in listed] == ["W1"]
    third = enrolled(tmp_path, "no handoff")
    refused(eng(third, "recover"), "state.json")


def test_resume_in_a_fresh_clone_rebuilds_the_ledger_and_shows_the_objective_and_next_step(
    tmp_path,
):
    """`eng resume` is the first thing a person types in a clone: it rebuilds the ledger from the committed handoff."""
    origin = bare_remote(tmp_path / "origin.git")
    first = enrolled(tmp_path, "first clone")
    git(first, "remote", "add", "origin", str(origin))
    new_work(first, "W1", "it greets")
    ok(eng(first, "handoff", "write"))
    commit_all(first, "handoff")
    git(first, "push", "-q", "origin", "main")
    second = clone(origin, tmp_path / "second clone")
    assert not ledger_dir(second).exists()
    shown = ok(eng(second, "resume"))
    assert (
        "rebuilt the ledger" in shown
        and "W1" in shown
        and "objective of W1" in shown
        and "next step" in shown
    )
    assert [w["id"] for w in eng_json(second, "work", "list")] == ["W1"]
    # a clone with nothing committed still has nothing to resume, and a write never rebuilds
    third = enrolled(tmp_path, "no handoff")
    assert "nothing to resume" in ok(eng(third, "resume"))
    refused(eng(third, "resume", "W1", "--note", "n", "--next", "x"), "no ledger")


# ---- plan -------------------------------------------------------------------------------------------------------------------------
def _add_requirements(plan_file: Path, rows: list[str]) -> None:
    text = plan_file.read_text(encoding="utf-8")
    header = "|---|---|---|---|---|---|---|\n"
    first = text.index(header) + len(header)
    plan_file.write_bytes((text[:first] + "".join(r + "\n" for r in rows) + text[first:]).encode())


def test_plan_new_check_revise_set_and_a_deleted_deliverable(tmp_path):
    repo = enrolled(tmp_path)
    write(repo, "docs/plans/briefs/widget.md", "Build the widget and document it.\n")
    refused(eng(repo, "plan", "check"), "no plan under docs/plans")
    created = eng_json(
        repo,
        "plan",
        "new",
        "--initiative",
        "widget",
        "--title",
        "Widget",
        "--objective",
        "ship the widget",
        "--brief",
        "docs/plans/briefs/widget.md",
        "--deliverable",
        "D1::the widget",
        "--deliverable",
        "D2::its documentation",
    )
    rel = created["path"]
    assert rel.startswith("docs/plans/") and rel.endswith("-widget.md")
    digest = hashlib.sha256((repo / "docs/plans/briefs/widget.md").read_bytes()).hexdigest()
    assert created["brief_sha256"] == digest
    refused(
        eng(
            repo,
            "plan",
            "new",
            "--initiative",
            "widget",
            "--title",
            "W",
            "--objective",
            "o",
            "--brief",
            "docs/plans/briefs/widget.md",
            "--deliverable",
            "D1::x",
        ),
        "already exists",
    )
    first = eng_json(repo, "plan", "check", rc=1)
    assert {(b["code"], b["subject"]) for b in first["blockers"]} == {
        ("PLAN_DELIVERABLE_MISSING", "D1"),
        ("PLAN_DELIVERABLE_MISSING", "D2"),
    }
    plan_file = repo / rel
    _add_requirements(
        plan_file,
        [
            "| R1 | the widget works | D1 | dev | `widget --help` exits 0 | open | |",
            "| R2 | the docs exist | D2 | dev | README section | open | |",
        ],
    )
    unlogged = eng_json(repo, "plan", "check", rc=1)
    assert "PLAN_REVISION_UNLOGGED" in {b["code"] for b in unlogged["blockers"]}
    ok(
        eng(
            repo,
            "plan",
            "revise",
            rel,
            "--reason",
            "requirements written",
            "--change",
            "R1 R2",
            "--add",
            "R1,R2",
        )
    )
    assert eng_json(repo, "plan", "check")["ok"] is True
    assert eng_json(repo, "plan", "show")["revision"] == 2
    assert eng_json(repo, "plan", "authoritative")["path"] == rel
    set_done = eng_json(
        repo, "plan", "set", rel, "R1", "--disposition", "done", "--evidence", "test run"
    )
    assert set_done["disposition"] == "done"
    assert eng_json(repo, "plan", "check")["ok"] is True, "a state cell must not need a revision"
    refused(eng(repo, "plan", "set", rel, "R1", "--disposition", "finished"), "disposition")
    refused(
        eng(repo, "plan", "set", "../outside.md", "R1", "--disposition", "done"),
        "inside this repository",
    )
    # a deliverable and its requirement deleted by hand: the capture and the revision log still know D2 and R2
    text = plan_file.read_text(encoding="utf-8")
    text = text.replace("| D2 | its documentation | request |\n", "")
    text = text.replace("| R2 | the docs exist | D2 | dev | README section | open | |\n", "")
    plan_file.write_bytes(text.encode())
    deleted = eng_json(repo, "plan", "check", rc=1)
    found = {(b["code"], b["subject"]) for b in deleted["blockers"]}
    assert ("PLAN_ID_DROPPED", "R2") in found
    assert "PLAN_CAPTURE_TAMPERED" in {code for code, _ in found}
    blocked = eng(repo, "plan", "check")
    assert blocked.returncode == 1 and "PLAN_ID_DROPPED R2" in blocked.stdout


# ---- check and doctor ----------------------------------------------------------------------------------------------------------
def _recipe(*checks: tuple[str, list[str], str]) -> str:
    out = []
    for name, argv, kind in checks:
        out.append(f'[[fast]]\nname = "{name}"\nargv = {json.dumps(argv)}\nkind = "{kind}"\n')
    return "\n".join(out)


def test_check_run_with_a_trusted_recipe(tmp_path):
    recipe = _recipe(("unit", [PY, "-B", "-c", "print('unit ok')"], "test"))
    repo = enrolled(tmp_path, files={".claude/hr-verify.toml": recipe})
    refused(eng(repo, "check", "run"), "no engineering ledger")
    new_work(repo, "W1")
    untrusted = eng_json(repo, "check", "run", rc=1)
    assert [b["code"] for b in untrusted["blockers"]] == ["RECIPE_UNTRUSTED"]
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    verify.trust(repo, paths.state_dir())
    refused(eng(repo, "check", "run", "--skip", "unit"), "--skip needs --reason")
    skipped = eng_json(repo, "check", "run", "--skip", "unit", "--reason", "flaky today", rc=1)
    assert skipped["outcomes"][0]["outcome"] == "could_not_run"
    ran = eng_json(repo, "check", "run")
    assert ran["ok"] is True and ran["work"] == "W1"
    assert [(o["name"], o["outcome"]) for o in ran["outcomes"]] == [("unit", "passed")]
    status = eng_json(repo, "check", "status")
    assert status["checks"][0]["current"] is True and status["checks"][0]["required"] is True
    assert status["next"]["criterion"] == "C1"
    failing = eng(repo, "check", "record", "W1", "C1", "--", PY, "-B", "-c", "raise SystemExit(3)")
    assert failing.returncode == 1 and "failed" in failing.stdout and "exit 3" in failing.stdout
    refused(eng(repo, "check", "record", "W1", "C9", "--", PY, "-c", "0"), "no criterion C9")
    refused(eng(repo, "check", "record", "W1", "C1"), "after --")
    ok(eng(repo, *passing("W1")))
    assert eng_json(repo, "work", "finish", "W1")["ok"] is True
    new_work(repo, "W2")
    new_work(repo, "W3")
    refused(eng(repo, "check", "run"), "several open work items")


def test_doctor_reports_and_prune_removes_old_runs(tmp_path):
    recipe = _recipe(("unit", [PY, "-B", "-c", "print(1)"], "test"))
    recipe += (
        '\n[[full]]\nname = "build"\nargv = ["x"]\nkind = "build"\nproduces = "dist/app.zip"\n'
    )
    repo = enrolled(tmp_path, files={".claude/hr-verify.toml": recipe})
    report = eng_json(repo, "doctor")
    by_name = {i["name"]: i for i in report["items"]}
    assert report["ok"] is True
    assert by_name["ledger"]["status"] == "advice" and by_name["recipe"]["status"] == "warn"
    assert (
        by_name["produces"]["status"] == "warn" and "dist/app.zip" in by_name["produces"]["detail"]
    )
    assert by_name["codeowners"]["status"] == "advice" and by_name["runs"]["status"] == "ok"
    assert not ledger_dir(repo).exists(), "doctor created a ledger"
    write(repo, ".gitignore", "__pycache__/\n*.pyc\ndist/\n")
    write(repo, ".github/CODEOWNERS", "/.claude/ @owner\n")
    by_name = {i["name"]: i for i in eng_json(repo, "doctor")["items"]}
    assert "produces" not in by_name and by_name["codeowners"]["status"] == "ok"
    new_work(repo, "W1")
    out = ledger_dir(repo) / "out" / "W1"
    for n in range(7):
        (out / f"2026120100000{n}-abcdef").mkdir(parents=True)
    assert {i["name"]: i for i in eng_json(repo, "doctor")["items"]}["runs"]["status"] == "warn"
    assert eng_json(repo, "doctor", "prune")["removed"] == 2
    assert len(list(out.iterdir())) == 5


# ---- review wave 3 --------------------------------------------------------------------------------------------------------
def test_enroll_says_added_when_it_appends_the_block_to_an_existing_entry_file(tmp_path):
    """SPEC-6: the review output must not claim a file was created when only three lines were appended to it."""
    repo = make_repo(tmp_path / "proj", {"CLAUDE.md": "# Rules\n"})
    text = ok(eng(repo, "enroll", "--apply"))
    lines = text.splitlines()
    assert "added    CLAUDE.md" in lines, text
    assert "created  .claude/hr-eng.toml" in lines
    assert not any(line.startswith("created") and line.endswith("CLAUDE.md") for line in lines)


def test_a_finished_root_item_stays_in_sight_with_the_command_that_confirms_it(tmp_path):
    """EX-1: a locally_checked root item is not open work, but its evidence can go stale: status and work list show it."""
    repo = enrolled(tmp_path)
    new_work(repo, "W1")
    ok(eng(repo, *passing("W1")))
    assert eng_json(repo, "work", "finish", "W1")["ok"] is True
    status = eng_json(repo, "status")
    assert status["work"] == []
    assert [(f["id"], f["confirm"]) for f in status["finished"]] == [
        ("W1", "claude-hr-ctl eng work finish W1")
    ]
    text = ok(eng(repo, "status"))
    assert "finished here (locally_checked): 1" in text and "eng work finish W1" in text
    listed = eng_json(repo, "work", "list")
    assert [(w["id"], w["state"], w["confirm"]) for w in listed] == [
        ("W1", "locally_checked", "claude-hr-ctl eng work finish W1")
    ]
    assert "confirm the evidence is still current" in ok(eng(repo, "work", "list"))


def test_finish_enforces_the_review_triggers_of_review_trigger(tmp_path):
    """SPEC-1: repeated failed hypotheses (and the other triggers `eng review trigger` computes) block finish with
    REVIEW_REQUIRED until an independent review is recorded."""
    repo = enrolled(tmp_path)
    new_work(repo, "W1")
    ok(eng(repo, *passing("W1")))
    for n in (1, 2):
        ok(eng(repo, "work", "hypothesis", "W1", "--text", f"idea {n}", "--evidence", "log"))
    blocked = eng_json(repo, "work", "finish", "W1", rc=1)
    assert ("REVIEW_REQUIRED", "failed-hypotheses") in {
        (b["code"], b["subject"]) for b in blocked["blockers"]
    }
    outside = ("--independent-evidence", "reviewed by A. Smith on the pull request")
    # an approval nobody observed (no reviewer dispatch, no evidence) and a milestone approval do not answer the trigger
    ok(
        eng(
            repo,
            "review",
            "record",
            "W1",
            "--subject",
            "failed-hypotheses",
            "--verdict",
            "approved",
        )
    )
    ok(
        eng(
            repo,
            "review",
            "record",
            "W1",
            "--subject",
            "milestone",
            "--verdict",
            "approved",
            *outside,
        )
    )
    still = eng_json(repo, "work", "finish", "W1", rc=1)
    assert ("REVIEW_REQUIRED", "failed-hypotheses") in {
        (b["code"], b["subject"]) for b in still["blockers"]
    }
    ok(
        eng(
            repo,
            "review",
            "record",
            "W1",
            "--subject",
            "failed-hypotheses",
            "--verdict",
            "approved",
            *outside,
        )
    )
    assert eng_json(repo, "work", "finish", "W1")["ok"] is True
    milestone = eng_json(repo, "work", "finish", "W1", "--milestone", "pr-ready")
    assert milestone["ok"] is True  # the milestone review recorded above answers it
