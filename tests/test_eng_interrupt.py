"""Interruptions, sessions and capture nudges of the engineering hooks (docs/ENGINEERING.md section 8): a typed urgent
request opens a linked child and the session follows it, a finished child hands the session back, `eng resume ID` and
`eng work interrupt` leave a pick for the next hook, a start reconciles a paused or dead item, the substantial-work line,
the lesson capture nudges, the reconcile report (decisions, dependencies, assumptions) and the rule that no payload text
reaches the ledger or the handoff.

The hooks run in-process (claude_hr.eng.hooks.handle); the command line runs through python -m claude_hr.ctl. Nothing here
depends on a model obeying a line: every assertion reads the ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from eng_helpers import commit_all, ctl, make_repo, write

from claude_hr.eng import handoff as HO
from claude_hr.eng import hooks as H
from claude_hr.eng import plan as P
from claude_hr.eng import project as PR
from claude_hr.eng import state as S
from claude_hr.eng.ledger import Ledger, pending_path
from claude_hr.eng.model import CheckRecord

PLAN_REL = "docs/plans/2026-12-13-release.md"
URGENT = "urgent: production is down, the login page returns 500 for every customer"
OFF = {**os.environ, "CLAUDE_HR_ENGINEERING__AUTO_CHILD": "0"}


@pytest.fixture(autouse=True)
def _no_hidden_crash(tmp_path, monkeypatch):
    """handle() swallows every exception: a test that asserts a result must not pass on a crash."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "no-project"))
    yield
    crash = Path(os.environ["CLAUDE_HR_HOME"]) / "logs" / "crash.log"
    assert not crash.exists(), crash.read_text(encoding="utf-8")[-2000:]


# ---- helpers ------------------------------------------------------------------------------------------------------------


def enrolled(path: Path) -> Path:
    top = make_repo(path)
    write(top, PR.CONFIG_REL, PR.render_project(PR.default_project(top, client="fixture")))
    commit_all(top, "enroll")
    return top


def work_repo(tmp_path, **kw) -> Path:
    """An enrolled repository with the active item W (next action 'write the widget')."""
    top = enrolled(tmp_path / "repo")
    with Ledger.open(top, create=True) as led:
        led.new_work(
            "W", "ship the widget", ["widget prints hello"], next_step="write the widget", **kw
        )
    return top


def fire(event: str, top: Path, env=None, **payload):
    return H.handle(event, {"cwd": str(top), **payload}, env=env)


def start(top: Path, session: str, source: str = "startup") -> str:
    out = fire("start", top, session_id=session, source=source)
    assert out is not None
    return out["hookSpecificOutput"]["additionalContext"]


def prompt(top: Path, text: str, session: str = "s1", env=None):
    return fire("prompt", top, env=env, prompt=text, session_id=session)


def line_of(out) -> str:
    assert out is not None
    return out["hookSpecificOutput"]["additionalContext"]


def children(top: Path, parent: str = "W") -> list[dict]:
    with Ledger.open(top) as led:
        return led.children(parent)


def checkpoint_notes(top: Path, work_id: str) -> list[str]:
    with Ledger.open(top) as led:
        return [e["note"] for e in led.events(work_id, limit=500) if e["kind"] == "checkpoint"]


def current_item(top: Path, session: str, **kw) -> str:
    with Ledger.open(top) as led:
        item = H._session_item(led, session, **kw)
        return item["id"] if item else ""


def make_plan(top: Path, decisions=()) -> P.Plan:
    brief = b"release the widget\n"
    write(top, "docs/plans/briefs/release.md", brief.decode())
    plan = P.new_plan(
        title="Release",
        initiative="release",
        owner="fixture",
        objective="Release a widget",
        brief_path="docs/plans/briefs/release.md",
        brief_sha256=hashlib.sha256(brief).hexdigest(),
        deliverables=[("D1", "a CLI")],
        date="2026-12-13",
    )
    plan.next_action = "Build the archive."
    plan.path = PLAN_REL
    plan.decisions = list(decisions)
    write(top, PLAN_REL, P.render_plan(plan))
    return P.load_plan(top, PLAN_REL)


def set_decisions(top: Path, decisions) -> None:
    plan = P.load_plan(top, PLAN_REL)
    plan.decisions = list(decisions)
    write(top, PLAN_REL, P.render_plan(plan))


def check_row(work: str, outcome: str, criterion: str = "C1", ago: int = 0) -> CheckRecord:
    now = int(time.time()) - ago
    return CheckRecord(work, criterion, "", "acceptance", ["x"], outcome, 0, now, now, "f", 1)


def sessions_of(top: Path, *ids: str) -> dict:
    with Ledger.open(top) as led:
        return {w: led.sessions(w) for w in ids}


# ---- B2, B16, BM3: a typed urgent request opens a child and the session follows it -------------------------------------


def test_an_urgent_prompt_opens_a_child_and_precompact_and_stop_act_on_the_child(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    out = prompt(top, URGENT)
    text = line_of(out)
    assert "\n" not in text and "W is paused" in text and "auto-opened" in text
    (child,) = children(top)
    cid = child["id"]
    assert child["objective"].startswith("auto-opened: urgent: production is down")
    assert len(child["objective"]) <= 120 and child["state"] == "active"
    with Ledger.open(top) as led:
        parent = led.get("W")
        assert parent["state"] == "paused" and parent["next_step"] == "write the widget"
        assert led.get(cid)["parent"] == "W"
        assert led.last_checkpoint("W")["note"] == f"interrupted by {cid}"
    assert (
        current_item(top, "s1") == cid
    )  # the session follows the child, though both were attached in one second
    # PreCompact and Interrupt checkpoint the CHILD; the paused parent keeps the checkpoint of the interruption
    for name in ("PreCompact", "Interrupt"):
        assert fire("checkpoint", top, session_id="s1", hook_event_name=name) is None
    assert checkpoint_notes(top, cid) == ["PreCompact checkpoint", "Interrupt checkpoint"]
    assert checkpoint_notes(top, "W") == []
    # Stop judges the child (its criterion has no check), not the paused parent (WORK_NOT_ACTIVE)
    blocked = fire(
        "stop", top, session_id="s1", last_assistant_message="All done, fixed and verified."
    )
    assert blocked["decision"] == "block"
    reason = blocked["reason"]
    assert f"work finish {cid}" in reason and "CRITERION_NO_CHECK" in reason
    assert "WORK_NOT_ACTIVE" not in reason


@pytest.mark.parametrize("how", ["finish", "cancel"])
def test_a_finished_or_cancelled_child_gives_the_session_back_to_the_parent(tmp_path, how):
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (child,) = children(top)
    with Ledger.open(top) as led:
        if how == "finish":
            led.mark_locally_checked(child["id"], "fp")
        else:
            led.cancel(child["id"], note="not needed")
    assert current_item(top, "s1") == "W"
    fire("checkpoint", top, session_id="s1", hook_event_name="PreCompact")
    assert checkpoint_notes(top, "W") == ["PreCompact checkpoint"]
    assert checkpoint_notes(top, child["id"]) == []
    # a Stop now judges the parent, which is paused and so cannot be called finished
    blocked = fire("stop", top, session_id="s1", last_assistant_message="All done.")
    assert blocked is not None and "WORK_NOT_ACTIVE" in blocked["reason"]
    # resumed, a second urgent request opens a second child of the parent
    with Ledger.open(top) as led:
        led.resume("W", note="back", next_step="write the widget")
    prompt(top, "urgent: the nightly export is corrupt, look at it now")
    assert len(children(top)) == 2
    assert current_item(top, "s1") == [c["id"] for c in children(top) if c["state"] == "active"][0]


def test_the_same_urgent_prompt_twice_in_one_session_makes_one_child(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    first = line_of(prompt(top, URGENT))
    again = line_of(prompt(top, "  " + URGENT.upper().replace("URGENT", "urgent") + "  "))
    assert len(children(top)) == 1 and "already exists" in again and "is paused" in first
    # a second session that starts while the child is the open leaf is attached to it, and the same text opens nothing
    start(top, "s2")
    assert "already exists" in line_of(prompt(top, URGENT, session="s2"))
    assert len(children(top)) == 1
    with Ledger.open(top) as led:  # no grandchild
        assert (
            led.parent_chain(children(top)[0]["id"])[0]["id"] == "W" and len(led.list_work()) == 2
        )


def test_the_objective_is_the_first_line_without_escape_codes_in_at_most_120_characters(
    tmp_path,
):
    top = work_repo(tmp_path)
    start(top, "s1")
    text = (
        "urgent:\x1b[31m the \x07build\u200b is down "
        + "x" * 300
        + "\nsecond line must not be stored"
    )
    prompt(top, text)
    (child,) = children(top)
    objective = child["objective"]
    assert len(objective) <= 120 and objective.startswith("auto-opened: urgent:")
    assert all(ord(c) >= 32 and ord(c) != 0x7F for c in objective) and "\u200b" not in objective
    assert "second line" not in objective


@pytest.mark.parametrize(
    "first_line",
    [
        "urgent: the key ghp_abcdefghijklmnopqrstuvwxyz0123456789 leaked",
        "urgent: C:\\Users\\someone\\app\\login.py crashes",
        "urgent: /home/someone/app/login.py crashes",
    ],
)
def test_a_first_line_with_a_secret_or_a_path_is_never_stored(tmp_path, first_line):
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, first_line + "\nmore")
    (child,) = children(top)
    assert "not stored" in child["objective"] and child["objective"].startswith("auto-opened: ")
    with Ledger.open(top) as led:
        stored = Path(led.path).read_bytes()
    assert b"ghp_abcdefgh" not in stored and b"someone" not in stored


def test_the_off_switch_only_checkpoints_and_the_default_is_on(tmp_path):
    assert H.settings({})["auto_child"] is True
    assert H.settings({"CLAUDE_HR_ENGINEERING__AUTO_CHILD": "0"})["auto_child"] is False
    top = work_repo(tmp_path)
    start(top, "s1")
    text = line_of(prompt(top, URGENT, env=OFF))
    assert "checkpoint written for W" in text and "eng work interrupt W CHILD" in text
    assert children(top) == []
    with Ledger.open(top) as led:
        assert (
            led.get("W")["state"] == "active"
            and led.last_checkpoint("W")["note"] == "priority switch typed"
        )


def test_no_child_when_the_item_is_not_active_or_the_session_is_unknown(tmp_path):
    top = work_repo(tmp_path)
    with Ledger.open(top) as led:
        led.interrupt("W", "HOT", "fix it", ["fixed"], next_step="back")
        led.attach_session("s1", "W", "auto")  # a session still attached to the paused parent
    # (the old lookup would have picked the paused parent: the open leaf of the same worktree is not preferred here)
    out = prompt(top, URGENT, session="s1")
    assert "checkpoint written for W" in line_of(out) and "eng work interrupt W CHILD" in line_of(
        out
    )
    assert [c["id"] for c in children(top)] == ["HOT"]
    # without a session id nothing can follow a child: the old line, no child
    top2 = work_repo(tmp_path / "other")
    assert "eng work interrupt W CHILD" in line_of(fire("prompt", top2, prompt=URGENT))
    assert children(top2) == []


def test_nesting_stops_at_three_ancestors(tmp_path):
    top = work_repo(tmp_path)
    with Ledger.open(top) as led:
        led.interrupt("W", "A", "a", ["x"], next_step="n")
        led.interrupt("A", "B", "b", ["x"], next_step="n")
        led.interrupt("B", "C", "c", ["x"], next_step="n")
        led.attach_session("s1", "C", "auto")
    text = line_of(prompt(top, URGENT))
    assert "checkpoint written for C" in text
    assert children(top, "C") == []


def test_an_explicit_interrupt_leaves_a_pending_attach_that_the_next_hook_consumes(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    run = ctl(
        "eng", "work", "interrupt", "W", "HOT", "--objective", "fix the crash",
        "--criterion", "no crash", "--next", "back to the widget", cwd=top,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    with Ledger.open(top) as led:
        assert os.path.exists(pending_path(led.common, led.tree_label))
        assert H._session_item(led, "s1")["id"] == "W"  # not yet: the CLI has no session id
    fire("checkpoint", top, session_id="s1", hook_event_name="PreCompact")
    assert (
        checkpoint_notes(top, "HOT") == ["PreCompact checkpoint"]
        and checkpoint_notes(top, "W") == []
    )
    with Ledger.open(top) as led:
        assert not os.path.exists(pending_path(led.common, led.tree_label))
    # a Stop of the same session judges HOT as well
    blocked = fire("stop", top, session_id="s1", last_assistant_message="All done.")
    assert "work finish HOT" in blocked["reason"]


# ---- B8: the pick of `eng resume ID` attaches the session ------------------------------------------------------------------


def two_items(tmp_path) -> Path:
    top = enrolled(tmp_path / "repo")
    with Ledger.open(top, create=True) as led:
        led.new_work("A1", "first thing", ["a works"])
        led.new_work("B2", "second thing", ["b works"])
    return top


def test_the_pick_of_eng_resume_attaches_the_next_session_that_speaks(tmp_path):
    top = two_items(tmp_path)
    # before the pick: two open items and an unattached session, so the hooks write nothing
    fire("checkpoint", top, session_id="x", hook_event_name="PreCompact")
    assert checkpoint_notes(top, "A1") == checkpoint_notes(top, "B2") == []
    with Ledger.open(top) as led:
        db = Path(led.path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    run = ctl("eng", "resume", "B2", cwd=top)
    assert run.returncode == 0, run.stderr
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before  # the pick is not a ledger write
    # any hook of the work tree takes it, a prompt that triggers nothing too
    assert prompt(top, "ok, thanks", session="x") is None
    with Ledger.open(top) as led:
        assert [s["session_id"] for s in led.sessions("B2")] == ["x"]
    fire("checkpoint", top, session_id="x", hook_event_name="PreCompact")
    assert (
        checkpoint_notes(top, "B2") == ["PreCompact checkpoint"]
        and checkpoint_notes(top, "A1") == []
    )
    # taken once: another session finds nothing
    fire("checkpoint", top, session_id="y", hook_event_name="PreCompact")
    assert checkpoint_notes(top, "B2") == ["PreCompact checkpoint"]
    # Stop and the checkpoint hook take it too
    run = ctl("eng", "resume", "A1", cwd=top)
    assert run.returncode == 0, run.stderr
    blocked = fire("stop", top, session_id="z", last_assistant_message="All done.")
    assert (
        blocked is not None and "work finish A1" in blocked["reason"]
    )  # the gate already judges the pick
    assert current_item(top, "z") == "A1"


def test_the_newest_attachment_wins_even_inside_the_same_second(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        led.attach_session("s1", "B2", "auto")
        led.attach_session("s1", "A1", "picked")  # same second, and A1 is listed before B2
    assert current_item(top, "s1") == "A1"
    with Ledger.open(top) as led:
        led.attach_session("s1", "B2", "picked")
    assert current_item(top, "s1") == "B2"


def test_a_stale_or_forged_pick_attaches_nothing(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        led.set_pending_attach("A1")
        assert path.is_file()
        old = int(time.time()) - 7200
        path.write_text(json.dumps({"work": "A1", "at": old}), encoding="utf-8")
        assert led.take_pending_attach("s1") == "" and not path.exists()  # too old, and deleted
        for note in (
            {"work": "../../etc", "at": int(time.time())},  # not a work ID
            {"work": "NOPE", "at": int(time.time())},  # unknown
            {"work": 5, "at": "x"},
            ["A1"],
        ):
            path.write_text(json.dumps(note), encoding="utf-8")
            assert led.take_pending_attach("s1") == ""
        path.write_text("not json", encoding="utf-8")
        assert led.take_pending_attach("s1") == ""
        led.cancel("A1", note="gone")
        led.set_pending_attach("B2")
        led.cancel("B2", note="gone")  # no longer open when the hook comes
        assert led.take_pending_attach("s1") == ""
        led.new_work("C3", "third", ["c"])
        led.set_pending_attach("C3")
        assert led.take_pending_attach("bad session id!") == "" and path.exists()
        assert led.sessions("C3") == []


# ---- B3: the reconcile report ----------------------------------------------------------------------------------------------


def test_reconcile_lists_the_plan_decisions_that_changed_since_the_checkpoint(tmp_path):
    top = enrolled(tmp_path / "repo")
    make_plan(top, ["Use SQLite for the ledger", "Keep the hooks stdlib only"])
    commit_all(top, "plan")
    with Ledger.open(top, create=True) as led:
        led.new_work("W", "ship the widget", ["widget prints hello"], plan=PLAN_REL)
        led.checkpoint("W", note="before")
        assert led.reconcile("W")["decisions"] == []  # nothing changed
        set_decisions(top, ["Use SQLite for the ledger", "Use WAL mode"])
        report = led.reconcile("W")
        assert report["decisions"] == [
            {"change": "added", "text": "Use WAL mode"},
            {"change": "removed", "text": "1 earlier decision(s) removed or reworded"},
        ]
        # the event keeps hashes, not the text of a decision (an event is exported into state.json)
        stored = json.dumps(led.events("W", limit=50))
        assert "SQLite" not in stored and "WAL" not in stored
        # a new checkpoint is the new baseline
        led.checkpoint("W", note="after")
        assert led.reconcile("W")["decisions"] == []
    # an item with no plan has nothing to compare
    with Ledger.open(top) as led:
        led.new_work("N", "no plan", ["c"])
        led.checkpoint("N", note="x")
        assert led.reconcile("N")["decisions"] == []


def test_reconcile_names_dependencies_and_assumptions_and_the_cli_exposes_them(tmp_path):
    top = work_repo(tmp_path)
    run = ctl(
        "eng", "work", "interrupt", "W", "HOT", "--objective", "fix the crash",
        "--criterion", "no crash", "--next", "re-run C1",
        "--assumption", "the config format is stable", "--assumption", "the parser is not touched", cwd=top,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    shown = ctl("eng", "work", "reconcile", "W", "--json", cwd=top)
    report = json.loads(shown.stdout)
    assert report["assumptions"] == ["the config format is stable", "the parser is not touched"]
    assert report["dependencies"] == [{"id": "HOT", "state": "active", "settled": False}]
    text = ctl("eng", "work", "reconcile", "W", cwd=top).stdout
    assert (
        "depends on HOT (active, still open)" in text
        and "assumption: the config format is stable" in text
    )
    # a new session sees them in its brief, whether it lands on the child (via the parent chain) or on the parent
    assert "Assumptions: W: the config format is stable; the parser is not touched" in start(
        top, "n1"
    )
    with Ledger.open(top) as led:
        led.mark_locally_checked("HOT", "fp")
    assert "Assumptions: W: the config format is stable" in start(top, "n2")
    resumed = ctl(
        "eng", "resume", "W", "--note", "hotfix done", "--next", "go on",
        "--assumption", "the hotfix changed the retry rule", "--json", cwd=top,
    )  # fmt: skip
    assert resumed.returncode == 0, resumed.stderr
    body = json.loads(resumed.stdout)
    assert body["assumptions"] == [
        "the config format is stable",
        "the parser is not touched",
        "the hotfix changed the retry rule",
    ]
    assert body["dependencies"] == [{"id": "HOT", "state": "locally_checked", "settled": True}]
    assert "Assumptions: W: the hotfix changed the retry rule" in start(top, "n3")
    # --assumption belongs to a resume that writes
    refused = ctl("eng", "resume", "W", "--assumption", "x", cwd=top)
    assert refused.returncode == 2 and "--assumption" in refused.stderr


# ---- B10: a start reconciles a paused leaf and a dead session --------------------------------------------------------------


def test_a_start_names_a_paused_parent_whose_child_is_finished_and_the_next_command(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (child,) = children(top)
    write(top, "src/login.py", "fixed = True\n")
    fire("checkpoint", top, session_id="s1", hook_event_name="SessionEnd", reason="exit")
    with Ledger.open(top) as led:
        led.mark_locally_checked(child["id"], "fp")
    text = start(top, "s2")
    assert (
        f"W is paused and its child {child['id']} (locally_checked) is settled and was never resumed"
        in text
    )
    assert "claude-hr-ctl eng resume W --note T --next T" in text and "eng work reconcile W" in text
    assert "Changed since the last checkpoint: src/login.py" in text
    assert "ended without SessionEnd" not in text
    # it keeps saying so until the parent is resumed, and writes no event for it
    fire("checkpoint", top, session_id="s2", hook_event_name="SessionEnd", reason="exit")
    assert "W is paused" in start(top, "s3")
    fire("checkpoint", top, session_id="s3", hook_event_name="SessionEnd", reason="exit")
    with Ledger.open(top) as led:
        assert [e for e in led.events("W", limit=100) if e["kind"] == "reconciled"] == []
        led.resume("W", note="back", next_step="go")
    fire("checkpoint", top, session_id="s3", hook_event_name="SessionEnd", reason="exit")
    assert "is paused" not in start(top, "s4")


def test_a_clean_end_on_the_hotfix_child_is_not_a_dead_session_of_the_parent(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (child,) = children(top)
    assert (
        fire("checkpoint", top, session_id="s1", hook_event_name="SessionEnd", reason="exit")
        is None
    )
    with Ledger.open(top) as led:  # SessionEnd wrote its row on the child, the item s1 ended on
        assert [e["kind"] for e in led.events(child["id"], limit=50)].count("session_end") == 1
        led.mark_locally_checked(child["id"], "fp")
    assert "ended without SessionEnd" not in start(top, "s2")


def test_a_dead_session_is_named_when_a_start_lists_several_open_items(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        led.attach_session(
            "dead", "B2", "picked"
        )  # the person picked B2 in a session that then died
    before = sessions_of(top, "A1", "B2")
    text = start(top, "s2")
    assert "- B2 (active): second thing [its last session ended without SessionEnd: " in text
    assert "claude-hr-ctl eng work reconcile B2]" in text
    assert "- A1 (active): first thing\n" in text + "\n"
    assert sessions_of(top, "A1", "B2") == before  # nothing was written
    # the end of that session leaves its SessionEnd row on B2 and the line goes away
    fire("checkpoint", top, session_id="dead", hook_event_name="SessionEnd")
    assert "ended without SessionEnd" not in start(top, "s3")


def test_a_dead_active_session_gets_the_exact_command(tmp_path):
    top = work_repo(tmp_path)
    start(top, "first")
    text = start(top, "second")
    assert "The previous session on W ended without SessionEnd" in text
    assert "claude-hr-ctl eng work reconcile W before you continue" in text


# ---- B12: substantial work without an item ---------------------------------------------------------------------------------

SUBSTANTIAL = [
    "implement dark mode for the settings page of the app",  # 10 words, a keyword
    "Our customers keep telling us that the dashboard feels slow when they open it on Monday mornings after the "
    "weekend batch jobs ran and we want it to feel much faster",  # 25 words or more, no keyword
    "Please migrate the whole billing module to the new payment provider API this week",
    "We should fix all the failing tests in the export module before the release",
    "Can you add a feature that exports invoices as CSV with totals at the bottom",  # a request, no question mark
    "Add a retry with exponential backoff to the GitHub client, covering rate limits and transient server errors too",
]
NOT_SUBSTANTIAL = [
    "build it",
    "implement it now",
    "Is it possible to implement this in a different way at all?",  # a question under 25 words
    "How would I add a new column to this table without breaking the existing migrations in the production database?",
    "Fix the typo in the README heading please",
    "Rename the build script to make.sh and update every reference to it in the docs and the workflow files",
    "/hr-plan implement the export of invoices as CSV with a header row and one line per invoice and totals at the end",
    'The log says "implement" and "refactor" again and again, what does that mean for the work we planned today',
    None,
]


@pytest.mark.parametrize("text", SUBSTANTIAL)
def test_substantial_prompts(text):
    assert H.substantial_without_work(text)


@pytest.mark.parametrize("text", NOT_SUBSTANTIAL)
def test_prompts_that_are_not_substantial(text):
    assert not H.substantial_without_work(text)


def test_a_substantial_prompt_without_an_item_says_once_per_session_to_open_a_plan_and_an_item(
    tmp_path,
):
    top = enrolled(tmp_path / "repo")
    first = line_of(prompt(top, SUBSTANTIAL[0], session="s1"))
    assert "\n" not in first and "before editing" in first
    assert "claude-hr-ctl eng plan new" in first and "claude-hr-ctl eng work new" in first
    assert prompt(top, SUBSTANTIAL[2], session="s1") is None  # once per session
    assert prompt(top, SUBSTANTIAL[2], session="s2") is not None
    assert prompt(top, NOT_SUBSTANTIAL[2], session="s3") is None  # a question never
    with Ledger.open(top) as led:
        led.new_work("W1", "ship it", ["it ships"])
    assert prompt(top, SUBSTANTIAL[2], session="s4") is None  # an open item: no line


# ---- E5: capture nudges ----------------------------------------------------------------------------------------------------

CORRECTIONS = [
    "No, that is the wrong file",
    "Fine. No, use the other function",
    "wrong, the config lives in settings.toml",
    "That's not what I asked for",
    "that is not what I meant at all",
    "you forgot to update the changelog",
    "the build is still failing on Windows",
    "It still fails after your change",
]
NOT_CORRECTIONS = [
    "What is wrong with this regex?",
    "Is the build still failing?",
    'Add the answers "no, thanks" and "wrong" to the parser table',
    "There is no database here",
    "I know, thanks",
    "/compact wrong",
    "Please add the function to the module",
    None,
]


@pytest.mark.parametrize("text", CORRECTIONS)
def test_correction_phrases(text):
    assert H.correction_phrase(text)


@pytest.mark.parametrize("text", NOT_CORRECTIONS)
def test_not_correction_phrases(text):
    assert not H.correction_phrase(text)


def test_a_correction_suggests_the_lesson_once_an_hour_and_needs_an_item(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    out = prompt(top, "No, that is the wrong file")
    message = out["systemMessage"]
    assert "hookSpecificOutput" not in out and "\n" not in message
    assert "/hr-engineering:eng-lesson" in message and "work W revision 1" in message
    assert prompt(top, "you forgot the tests", session="s1") is None  # once an hour per session
    assert prompt(top, "you forgot the tests", session="s2") is not None
    with Ledger.open(top) as led:
        led.set_meta("lessonnudge:s1", str(int(time.time()) - 3700))
    assert prompt(top, "you forgot the tests", session="s1") is not None
    # off with the nudge switch, silent without an item
    off = {**os.environ, "CLAUDE_HR_ENGINEERING__NUDGE": "0"}
    assert prompt(top, "that's not what I asked", session="s9", env=off) is None
    empty = enrolled(tmp_path / "empty")
    assert prompt(empty, "that's not what I asked", session="s1") is None


def test_a_check_that_went_from_failed_to_passing_suggests_the_lesson_at_stop(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    with Ledger.open(top) as led:
        led.begin_check(check_row("W", "failed"))
    assert fire("stop", top, session_id="s1", last_assistant_message="still working") is None
    assert fire("stop", top, session_id="s1", last_assistant_message="still working") is None
    with Ledger.open(top) as led:
        seq = led.begin_check(check_row("W", "passed"))
    out = fire("stop", top, session_id="s1", last_assistant_message="the test passes now")
    message = out["systemMessage"]
    assert "hookSpecificOutput" not in out and "\n" not in message
    assert "check C1 of W went from failed to passing" in message and f"W check #{seq}" in message
    assert "/hr-engineering:eng-lesson" in message
    assert fire("stop", top, session_id="s1", last_assistant_message="carrying on") is None
    # a later failure and fix inside the hour is not offered again; after the hour it is
    with Ledger.open(top) as led:
        led.begin_check(check_row("W", "failed"))
    fire("stop", top, session_id="s1", last_assistant_message="x")
    with Ledger.open(top) as led:
        led.begin_check(check_row("W", "passed"))
    assert fire("stop", top, session_id="s1", last_assistant_message="x") is None
    with Ledger.open(top) as led:
        led.set_meta("lessonnudge:s1", "1")
        led.begin_check(check_row("W", "failed"))
    fire("stop", top, session_id="s1", last_assistant_message="x")
    with Ledger.open(top) as led:
        led.begin_check(check_row("W", "passed"))
    assert fire("stop", top, session_id="s1", last_assistant_message="x") is not None


def test_a_first_stop_offers_a_fix_made_since_the_session_was_attached_but_not_an_old_one(tmp_path):
    top = work_repo(tmp_path)
    with Ledger.open(top) as led:  # an old failure and fix, before any session
        led.begin_check(check_row("W", "failed", ago=500))
        led.begin_check(check_row("W", "passed", ago=500))
    start(top, "s1")
    assert fire("stop", top, session_id="s1", last_assistant_message="x") is None
    with Ledger.open(top) as led:
        led.begin_check(check_row("W", "failed", "C1", ago=100))
        led.begin_check(check_row("W", "passed", "C1", ago=100))
    start(top, "s2")  # a second session, attached after those rows: they are older than it
    assert fire("stop", top, session_id="s2", last_assistant_message="x") is None
    # a session whose very first Stop already follows the fix
    with Ledger.open(top) as led:
        led.attach_session("s3", "W", "auto")
        led.begin_check(check_row("W", "failed", "C1"))
        led.begin_check(check_row("W", "passed", "C1"))
    assert fire("stop", top, session_id="s3", last_assistant_message="x") is not None


# ---- F22: no payload text reaches the ledger or the handoff ----------------------------------------------------------------

SENTINEL = "SENTINEL-4f9a1c-LEAK-CANARY"


def test_payload_text_never_reaches_the_ledger_or_the_handoff(tmp_path):
    top = enrolled(tmp_path / "repo")
    plan = make_plan(top)
    commit_all(top, "plan")
    with Ledger.open(top, create=True) as led:
        led.new_work(
            "W", "ship the widget", ["widget prints hello"], plan=PLAN_REL, next_step="write"
        )
    start(top, "s1")
    text = f"{SENTINEL} All done and fixed and verified."
    extra = {
        "last_assistant_message": text,
        "transcript": f"user: hi\nassistant: {SENTINEL}",
        "transcript_path": f"/tmp/{SENTINEL}.jsonl",
        "reason": "exit",
        "trigger": "auto",
        "custom_instructions": SENTINEL,
    }
    for name in ("Interrupt", "PreCompact", "SessionEnd"):
        assert fire("checkpoint", top, session_id="s1", hook_event_name=name, **extra) is None
    blocked = fire("stop", top, session_id="s1", **extra)
    assert blocked is not None and SENTINEL not in blocked["reason"]
    prompt(
        top, "thanks, that is fine for now", session="s1"
    )  # a prompt that triggers nothing stores nothing
    with Ledger.open(top) as led:
        assert SENTINEL.encode() not in Path(led.path).read_bytes()
        dump = json.dumps(S.export_state(led))
        assert SENTINEL not in dump
        HO.write_handoff(top, PR.load_project(top), S.export_state(led), plan)
    for path in (top / "docs").rglob("*"):
        if path.is_file():
            assert SENTINEL not in path.read_text(encoding="utf-8", errors="replace"), path


def test_a_decision_that_names_a_path_does_not_stop_the_state_export(tmp_path):
    top = enrolled(tmp_path / "repo")
    make_plan(top, ["Install the tool into C:\\tools\\widget and into /home/ada/bin"])
    commit_all(top, "plan")
    with Ledger.open(top, create=True) as led:
        led.new_work("W", "ship the widget", ["widget prints hello"], plan=PLAN_REL)
        led.checkpoint("W", note="before")
        S.export_state(
            led
        )  # raises EngError("absolute-path-in-state") when the decision text sits in an event
        set_decisions(top, ["Install the tool into C:\\tools\\widget2"])
        assert [d["change"] for d in led.reconcile("W")["decisions"]] == ["added", "removed"]
