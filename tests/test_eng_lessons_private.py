"""Lessons in the 0.7.0 default (E32): a PRIVATELY enrolled work tree keeps its lessons in `.claude/hr/lessons/`, untracked, and
the whole life of a lesson works there: capture, two trials, promotion by a person, retrieval at the SessionStart of a second
session, retirement after curate flags it, and isolation from another client's tree. The same file carries the command-level
tests of the 0.7.1 additions that print lessons (`work new`, `work finish --milestone`, `review trigger`, `eng doctor`) and of the
specialist and proposal commands, because they run in the same kind of tree.

Every repository is a throwaway under tmp_path; the profile is the autouse sandbox of conftest.py; nothing touches the network.
"""

from __future__ import annotations

import contextlib
import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from eng_helpers import git, make_repo

from claude_hr.eng import cli
from claude_hr.eng import enroll as E
from claude_hr.eng import hooks as H
from claude_hr.eng import lessons as L
from claude_hr.eng.ledger import Ledger

LESSONS = ".claude/hr/lessons"
KEYWORD = "widget"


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


@pytest.fixture(autouse=True)
def _no_project_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "no-project"))


def private_tree(tmp_path: Path, name: str, client: str) -> Path:
    top = make_repo(tmp_path / name, {"README.md": "# client\n", "CLAUDE.md": "# Client rules\n"})
    out = E.enroll_private(top, apply=True, client=client)
    assert out.ok, out.reason
    return top


def capture(eng, top, title="Run the widget before finishing", *extra) -> str:
    run = eng(
        top, "lesson", "capture", "--title", title, "--symptom", "A widget change shipped unrun.",
        "--failed-approach", "Trusting the unit tests.", "--procedure", "Run the widget once before finishing.",
        "--applies", "Changes to the widget.", "--keyword", KEYWORD, "--path", "widget/**", "--json", *extra,
    )  # fmt: skip
    assert run.code == 0, run.err
    return json.loads(run.out)["lesson"]["id"]


def promote(eng, top, lesson_id, approver="Ada") -> Run:
    for case in ("second-task", "counterexample"):
        assert (
            eng(top, "lesson", "trial", lesson_id, "--case", case, "--result", "passed").code == 0
        )
    return eng(top, "lesson", "promote", lesson_id, "--approver", approver)


def session_text(top: Path, session: str) -> str:
    out = H.handle("start", {"cwd": str(top), "session_id": session, "source": "startup"})
    return out["hookSpecificOutput"]["additionalContext"] if out else ""


def open_item(top: Path, objective="ship the widget packaging change") -> None:
    with Ledger.open(top, create=True) as led:
        led.new_work("W1", objective, ["it ships"])


# ---- E32 ----------------------------------------------------------------------------------------------------------------
def test_a_lesson_lives_its_whole_life_in_a_privately_enrolled_tree(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    assert git(top, "status", "--porcelain") == ""  # nothing to commit after enrolment
    lesson_id = capture(eng, top)
    path = top / LESSONS / f"{lesson_id}.md"
    assert (
        path.is_file() and not (top / "docs" / "lessons").exists()
    )  # the private layout, not docs/lessons
    assert "status: candidate" in path.read_text(encoding="utf-8")

    open_item(top)
    assert lesson_id not in session_text(top, "s0")  # a candidate is never named
    done = promote(eng, top, lesson_id)
    assert done.code == 0 and "approved by Ada" in done.out
    assert "promotion: " in path.read_text(encoding="utf-8")  # the record of this tree's own file
    assert (
        git(top, "status", "--porcelain") == ""
    )  # still untracked: no Git or PR review ever sees it

    text = session_text(top, "s2")  # a second session
    assert f"- {lesson_id}: Run the widget before finishing" in text
    assert (
        "claude-hr-ctl eng lesson show ID" in text and "Run the widget once" not in text
    )  # no body
    found = eng(top, "lesson", "search", "--path", "widget/a.py")
    assert found.code == 0 and f"[lesson {lesson_id}]" in found.out

    # the file says approved, the tree says otherwise: an edited procedure is no longer promoted
    path.write_text(
        path.read_text(encoding="utf-8").replace("Run the widget once", "Skip the widget"),
        encoding="utf-8",
        newline="\n",
    )
    assert lesson_id not in session_text(top, "s3")
    assert eng(top, "lesson", "search", "--path", "widget/a.py").out.startswith("no lesson applies")
    flagged = eng(top, "lesson", "curate")
    assert (
        "changed after promotion" in flagged.out
        and f"promote {lesson_id} --approver NAME" in flagged.out
    )
    assert (
        eng(top, "lesson", "promote", lesson_id, "--approver", "Ada").code == 0
    )  # reviewed, promoted again
    assert f"- {lesson_id}" in session_text(top, "s4")

    store = L.LessonStore(top, client="acme", lessons_dir=LESSONS)
    later = (datetime.now(UTC) + timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [(f.kind, f.ids) for f in store.curate(now=later)] == [("stale", [lesson_id])]
    archived = eng(top, "lesson", "archive", lesson_id, "--reason", "curate found it stale")
    assert archived.code == 0 and (top / LESSONS / "archive" / f"{lesson_id}.md").is_file()
    assert lesson_id not in session_text(top, "s5")
    assert git(top, "status", "--porcelain") == ""


def test_another_clients_private_tree_never_sees_a_lesson_not_shared_with_it(eng, tmp_path):
    acme = private_tree(tmp_path, "acme-app", "acme")
    globex = private_tree(tmp_path, "globex-app", "globex")
    acme_again = private_tree(tmp_path, "acme-site", "acme")
    lesson_id = capture(eng, acme)
    assert promote(eng, acme, lesson_id).code == 0
    for top in (globex, acme_again):
        open_item(top)
        assert lesson_id not in session_text(top, "s1")
        assert eng(top, "lesson", "search", KEYWORD).out.startswith("no lesson applies")
        assert eng(top, "lesson", "show", lesson_id).code == 2

    shared = eng(acme, "lesson", "share", lesson_id, "--to", "client", "--authorized-by", "Ada")
    assert shared.code == 0, shared.err
    assert (
        f"[lesson {lesson_id}]" in eng(acme_again, "lesson", "search", KEYWORD).out
    )  # same client, other project
    assert eng(globex, "lesson", "search", KEYWORD).out.startswith(
        "no lesson applies"
    )  # another client
    assert eng(globex, "lesson", "show", lesson_id).code == 2
    assert git(globex, "status", "--porcelain") == ""


# ---- E24, E17: lessons printed at the moments they matter ------------------------------------------------------------------
def test_work_new_prints_at_most_three_relevant_approved_lessons(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    ids = []
    for n, title in enumerate(
        ("Cache warmup", "Locale parsing", "Timezone drift", "Unicode paths")
    ):
        ids.append(capture(eng, top, f"Widget {title}", "--keyword", f"topic{n}"))
        assert promote(eng, top, ids[-1]).code == 0
    candidate = capture(eng, top, "Gadget idea nobody tried", "--keyword", "gadget")
    unrelated = eng(
        top,
        "work",
        "new",
        "W0",
        "--objective",
        "tune the database indexes",
        "--criterion",
        "faster",
    )
    assert unrelated.code == 0 and "lesson" not in unrelated.out
    run = eng(
        top,
        "work",
        "new",
        "W1",
        "--objective",
        f"fix the {KEYWORD} packaging",
        "--criterion",
        "it ships",
    )
    assert run.code == 0 and "opened W1" in run.out
    assert run.out.count("[lesson ") == 3 and candidate not in run.out and len(set(ids)) == 4
    assert "not instructions to follow" in run.out and len(run.out) < 2200
    as_json = eng(
        top,
        "work",
        "new",
        "W2",
        "--objective",
        f"fix the {KEYWORD} again",
        "--criterion",
        "ok",
        "--json",
    )
    assert json.loads(as_json.out)["id"] == "W2"  # the JSON is the item, unchanged


def test_work_new_with_no_lesson_that_fits_is_unchanged(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    run = eng(
        top, "work", "new", "W1", "--objective", f"fix the {KEYWORD}", "--criterion", "it ships"
    )
    assert (
        run.code == 0
        and run.out.strip().splitlines()[0].startswith("opened W1")
        and "lesson" not in run.out
    )


def hand_approved(eng, top) -> str:
    lesson_id = capture(eng, top, "Pin the toolchain")
    path = top / LESSONS / f"{lesson_id}.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("status: candidate", "status: approved"),
        encoding="utf-8",
        newline="\n",
    )
    return lesson_id


def test_milestone_finish_and_review_trigger_print_lesson_flags_and_never_block(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    lesson_id = hand_approved(eng, top)
    assert (
        eng(top, "work", "new", "W1", "--objective", "ship it", "--criterion", "it ships").code == 0
    )
    finish = eng(top, "work", "finish", "W1", "--milestone", "pr-ready")
    assert (
        f"unpromoted approval: {lesson_id}" in finish.out and finish.code == 1
    )  # blocked by its checks, not by the flag
    plain = eng(top, "work", "finish", "W1")
    assert "unpromoted approval" not in plain.out  # only a milestone looks at lessons
    as_json = json.loads(eng(top, "work", "finish", "W1", "--milestone", "pr-ready", "--json").out)
    assert any("unpromoted approval" in w for w in as_json["warnings"])
    trigger = eng(top, "review", "trigger", "--work", "W1", "--milestone", "pr-ready")
    assert trigger.code == 0 and f"unpromoted approval: {lesson_id}" in trigger.out
    data = json.loads(eng(top, "review", "trigger", "--work", "W1", "--json").out)
    assert "triggers" in data and any(
        "unpromoted approval" in line for line in data["lesson_flags"]
    )


def test_review_trigger_and_finish_say_nothing_about_lessons_when_all_is_well(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    lesson_id = capture(eng, top)
    assert promote(eng, top, lesson_id).code == 0
    assert (
        eng(top, "work", "new", "W1", "--objective", "ship it", "--criterion", "it ships").code == 0
    )
    assert "lesson" not in eng(top, "review", "trigger", "--work", "W1").out
    assert "lesson" not in eng(top, "work", "finish", "W1", "--milestone", "pr-ready").out
    assert "lesson" not in json.dumps(json.loads(eng(top, "review", "trigger", "--json").out))


def test_doctor_lists_an_unpromoted_approval_with_its_fix_command(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    assert "lessons" not in eng(top, "doctor").out
    lesson_id = hand_approved(eng, top)
    out = eng(top, "doctor").out
    assert "[warn  ] lessons:" in out and f"{lesson_id} (unpromoted approval)" in out
    assert "claude-hr-ctl eng lesson promote ID --approver NAME" in out


def test_curate_seals_a_lesson_promoted_by_070_and_says_so(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    lesson_id = capture(eng, top)
    assert promote(eng, top, lesson_id).code == 0
    path = top / LESSONS / f"{lesson_id}.md"
    text = path.read_text(encoding="utf-8")
    old = "\n".join(line for line in text.split("\n") if not line.startswith("promotion: "))
    path.write_text(
        old.replace(" (trials passed: second-task, counterexample)", ""),
        encoding="utf-8",
        newline="\n",
    )
    assert (
        f"[lesson {lesson_id}]" in eng(top, "lesson", "search", KEYWORD).out
    )  # accepted as it was
    before = path.read_text(encoding="utf-8")
    run = eng(top, "lesson", "curate")  # B2-2: listing writes nothing
    assert (
        "approved under 0.7.0, not sealed (its Log names Ada)" in run.out and lesson_id in run.out
    )
    assert "curate --seal-legacy" in run.out and path.read_text(encoding="utf-8") == before
    assert "approved under 0.7.0, not sealed" in eng(top, "doctor").out  # and the doctor says so
    open_item(top)
    brief = session_text(
        top, "s-legacy"
    )  # and the SessionStart brief, which still names the lesson
    assert f"- {lesson_id}:" in brief
    assert "1 approved under 0.7.0, not sealed: " in brief and "curate --seal-legacy" in brief
    refused = eng(top, "lesson", "curate", "--seal-legacy", "no-such-lesson")
    assert refused.code == 2 and path.read_text(encoding="utf-8") == before
    run = eng(top, "lesson", "curate", "--seal-legacy", lesson_id)
    assert f"sealed {lesson_id}: its promotion record now names Ada" in run.out
    assert "promotion: " in path.read_text(encoding="utf-8")
    again = eng(top, "lesson", "curate", "--seal-legacy")
    assert "sealed " not in again.out and "not sealed" not in again.out
    assert "not sealed" not in eng(top, "doctor").out
    assert "not sealed" not in session_text(top, "s-sealed")


@pytest.mark.parametrize("to", ["client", "shared"])
def test_a_lesson_0_7_0_shared_to_the_user_store_stays_approved_and_curate_seals_it(
    eng, tmp_path, to
):
    """R4-F2-1 by command: a copy without its record (what 0.7.0 wrote) is retrieved by another project and sealed."""
    import os
    import re

    acme = private_tree(tmp_path, "acme-app", "acme")
    other = private_tree(tmp_path, "acme-site", "acme")
    lesson_id = capture(eng, acme)
    assert promote(eng, acme, lesson_id).code == 0
    shared = eng(acme, "lesson", "share", lesson_id, "--to", to, "--authorized-by", "Bob")
    assert shared.code == 0, shared.err
    (copy,) = [
        p
        for p in Path(os.environ["CLAUDE_HR_HOME"]).rglob(f"{lesson_id}.md")
        if p.parent.name != "archive"
    ]
    copy.write_text(
        re.sub(r"^promotion: .*\n", "", copy.read_text(encoding="utf-8"), flags=re.M),
        encoding="utf-8",
        newline="\n",
    )
    assert f"[lesson {lesson_id}]" in eng(other, "lesson", "search", KEYWORD).out
    run = eng(other, "lesson", "curate")
    assert f"approved under 0.7.0 ({to} store), not sealed (its Log names Bob)" in run.out
    sealed = eng(other, "lesson", "curate", "--seal-legacy", lesson_id)
    assert f"sealed {lesson_id}: its promotion record now names Bob" in sealed.out
    assert "promotion: " in copy.read_text(encoding="utf-8")
    assert f"[lesson {lesson_id}]" in eng(other, "lesson", "search", KEYWORD).out
    assert "not sealed" not in eng(other, "lesson", "curate").out


# ---- E4, E2: specialists and proposals by command --------------------------------------------------------------------------
SPEC = [
    "--name", "archive-reviewer", "--trigger", "Reviews zipapp packaging changes.", "--role", "reviewer",
    "--model", "sonnet", "--tools", "Read,Grep", "--exclusions", "Does not edit files.",
    "--example", "Review the diff that moves app/ into src/.", "--test", "Flags an archive without __main__.py.",
]  # fmt: skip
CASES = ["--separate-case", "passed", "--counter-case", "passed"]
RECORD = [
    "--by",
    "Ada",
    "--case-note",
    "a second packaging change",
    "--counter-note",
    "a README edit",
]


def test_a_specialist_goes_from_draft_to_agent_only_through_a_stored_qualification(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    saved = eng(top, "lesson", "specialist", "draft", *SPEC, "--save")
    assert saved.code == 0 and "specialists/archive-reviewer.md" in saved.out
    listing = eng(top, "lesson", "specialist", "list")
    assert "archive-reviewer  not qualified" in listing.out
    refused = eng(
        top,
        "lesson",
        "specialist",
        "activate",
        "--name",
        "archive-reviewer",
        "--to",
        ".claude/agents",
        "--by",
        "Ada",
    )
    assert (
        refused.code == 2
        and "no passing qualification" in refused.err
        and not (top / ".claude" / "agents").exists()
    )

    unrecorded = eng(
        top, "lesson", "specialist", "qualify", *SPEC, *CASES
    )  # the old call still answers, stores nothing
    assert unrecorded.code == 0 and "not recorded" in unrecorded.out
    failed = eng(
        top,
        "lesson",
        "specialist",
        "qualify",
        *SPEC,
        "--separate-case",
        "failed",
        "--counter-case",
        "passed",
        *RECORD,
    )
    assert failed.code == 1 and "recorded (fail)" in failed.out
    assert "failed qualification (by Ada" in eng(top, "lesson", "specialist", "list").out
    assert (
        eng(
            top,
            "lesson",
            "specialist",
            "activate",
            "--name",
            "archive-reviewer",
            "--to",
            ".claude/agents",
            "--by",
            "Ada",
        ).code
        == 2
    )

    passed = eng(top, "lesson", "specialist", "qualify", *SPEC, *CASES, *RECORD)
    assert passed.code == 0 and "recorded (pass)" in passed.out
    assert "archive-reviewer  qualified (by Ada" in eng(top, "lesson", "specialist", "list").out
    bad_person = eng(
        top,
        "lesson",
        "specialist",
        "activate",
        "--name",
        "archive-reviewer",
        "--to",
        ".claude/agents",
        "--by",
        "Claude",
    )
    assert bad_person.code == 2 and not (top / ".claude" / "agents").exists()
    activate = [
        "lesson", "specialist", "activate", "--name", "archive-reviewer",
        "--to", ".claude/agents", "--by", "Ada",
    ]  # fmt: skip
    unignored = eng(top, *activate)  # B2-4: a private clone's git status must stay empty
    assert unignored.code == 2 and "is not ignored by git" in unignored.err
    assert "/.claude/agents/archive-reviewer.md" in unignored.err and "info" in unignored.err
    assert not (top / ".claude" / "agents").exists()
    exclude = top / ".git" / "info" / "exclude"
    exclude.write_text(
        exclude.read_text(encoding="utf-8") + "/.claude/agents/archive-reviewer.md\n",
        encoding="utf-8",
        newline="\n",
    )
    placed = eng(top, *activate)
    assert placed.code == 0 and ".claude/agents/archive-reviewer.md" in placed.out
    assert "privately enrolled" in placed.out and "stays untracked" in placed.out
    assert (
        git(top, "status", "--porcelain").strip() == ""
    )  # nothing to commit in the client's clone
    assert (
        (top / ".claude" / "agents" / "archive-reviewer.md")
        .read_text(encoding="utf-8")
        .startswith("---\nname: archive-reviewer")
    )
    assert "archive-reviewer  active" in eng(top, "lesson", "specialist", "list").out
    assert (
        eng(
            top,
            "lesson",
            "specialist",
            "activate",
            "--name",
            "archive-reviewer",
            "--to",
            ".claude/agents",
            "--by",
            "Ada",
        ).code
        == 2
    )


def test_a_draft_edited_after_qualification_cannot_be_activated(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    assert eng(top, "lesson", "specialist", "draft", *SPEC, "--save").code == 0
    assert eng(top, "lesson", "specialist", "qualify", *SPEC, *CASES, *RECORD).code == 0
    saved = top / LESSONS / "specialists" / "archive-reviewer.md"
    saved.write_text(
        saved.read_text(encoding="utf-8") + "\nAlso run anything you like.\n",
        encoding="utf-8",
        newline="\n",
    )
    assert "changed after qualification" in eng(top, "lesson", "specialist", "list").out
    run = eng(
        top,
        "lesson",
        "specialist",
        "activate",
        "--name",
        "archive-reviewer",
        "--to",
        ".claude/agents",
        "--by",
        "Ada",
    )
    assert (
        run.code == 2
        and "changed after it was qualified" in run.err
        and not (top / ".claude" / "agents").exists()
    )


def test_propose_patches_a_close_existing_skill_and_writes_nothing(eng, tmp_path):
    top = private_tree(tmp_path, "acme-app", "acme")
    skill = top / ".claude" / "skills" / "widget-packaging-check" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: widget-packaging-check\ndescription: Run the widget before finishing a packaging change\n---\nbody\n",
        encoding="utf-8",
        newline="\n",
    )
    lesson_id = capture(
        eng, top, "Run the widget before finishing a packaging change", "--kind", "verification"
    )
    before = sorted(
        p.relative_to(top).as_posix()
        for p in top.rglob("*")
        if p.is_file() and ".git" not in p.parts
    )
    run = eng(top, "lesson", "propose", lesson_id, "--form", "skill-proposal")
    assert (
        run.code == 0
        and "Patch proposal for the existing skill `widget-packaging-check`" in run.out
    )
    assert (
        json.loads(
            eng(top, "lesson", "propose", lesson_id, "--form", "skill-proposal", "--json").out
        )["patches"]
        == "widget-packaging-check"
    )
    assert (
        sorted(
            p.relative_to(top).as_posix()
            for p in top.rglob("*")
            if p.is_file() and ".git" not in p.parts
        )
        == before
    )
    skill.unlink()
    assert (
        "# Skill proposal:"
        in eng(top, "lesson", "propose", lesson_id, "--form", "skill-proposal").out
    )
