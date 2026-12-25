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
from eng_helpers import commit_all, ctl, git, make_repo, write

from claude_hr.eng import handoff as HO
from claude_hr.eng import hooks as H
from claude_hr.eng import plan as P
from claude_hr.eng import project as PR
from claude_hr.eng import state as S
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger, pending_path
from claude_hr.eng.model import AUTO_OBJECTIVE, CheckRecord

PLAN_REL = "docs/plans/2026-12-13-release.md"
URGENT = "urgent: production is down, the login page returns 500 for every customer"
OFF = {**os.environ, "CLAUDE_HR_ENGINEERING__AUTO_CHILD": "0"}


@pytest.fixture(autouse=True)
def _no_hidden_crash(
    tmp_path, monkeypatch, sandbox
):  # `sandbox`: the env is set before this reads it
    """handle() swallows every exception: a test that asserts a result must not pass on a crash."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "no-project"))
    home = Path(
        os.environ["CLAUDE_HR_HOME"]
    )  # taken now: a test that ends with monkeypatch.undo() takes the sandbox env away
    yield
    crash = home / "logs" / "crash.log"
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
    assert child["objective"] == AUTO_OBJECTIVE and child["state"] == "active"
    assert "production" not in child["objective"]  # a fixed label, never prompt text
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
    # the parent was paused only by the automatic opening: it is active again with its next action, and a Stop judges it
    with Ledger.open(top) as led:
        assert led.get("W")["state"] == "active" and led.get("W")["next_step"] == "write the widget"
        assert [e["kind"] for e in led.events("W", limit=50)].count("resumed") == 1
        led.set_meta("autochild:s1", "0")  # the ten-minute pause between two children is over
    blocked = fire("stop", top, session_id="s1", last_assistant_message="All done.")
    assert blocked is not None and "WORK_NOT_ACTIVE" not in blocked["reason"]
    assert "CRITERION_NO_CHECK" in blocked["reason"]
    # a second urgent request opens a second child of the parent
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


@pytest.mark.parametrize(
    "first_line",
    [
        "urgent:\x1b[31m ACME invoices for Bob Smith are wrong " + "x" * 300,
        "urgent: the key ghp_"
        + "abcdefghijklmnopqrstuvwxyz0123456789 leaked",  # split: not one token-shaped literal
        "urgent: C:\\Users\\someone\\app\\login.py crashes",
        "urgent: /home/someone/app/login.py crashes",
    ],
)
def test_the_prompt_text_of_an_auto_child_is_never_stored_or_exported(tmp_path, first_line):
    """C3: the objective is the fixed label; nothing of the typed line reaches the ledger file, state.json or CURRENT.md."""
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, first_line + "\nsecond line must not be stored")
    (child,) = children(top)
    assert child["objective"] == AUTO_OBJECTIVE
    with Ledger.open(top) as led:
        stored = Path(led.path).read_bytes()
        exported = json.dumps(S.export_state(led))
    for needle in (b"ACME", b"Bob Smith", b"ghp_abcdefgh", b"someone", b"second line"):
        assert needle not in stored and needle.decode() not in exported
    assert AUTO_OBJECTIVE in exported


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
    with Ledger.open(
        top
    ) as led:  # a child a person opened (an automatic child resumes its parent by itself)
        led.interrupt("W", "HOT", "fix the login", ["login works"], next_step="x", session_id="s1")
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
    assert not list((top / ".git").glob("claude-hr-eng/*"))  # a prompt never makes a ledger
    with Ledger.open(top, create=True) as led:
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
        "reason": SENTINEL,  # SessionEnd stores a reason only when it is one of Claude Code's own
        "trigger": "auto",
        "custom_instructions": SENTINEL,
        "tool_input": {"description": SENTINEL, "prompt": SENTINEL},
        "agent_type": SENTINEL,
    }
    for name in ("Interrupt", "PreCompact", "SessionEnd"):
        assert fire("checkpoint", top, session_id="s1", hook_event_name=name, **extra) is None
    blocked = fire("stop", top, session_id="s1", **extra)
    assert blocked is not None and SENTINEL not in blocked["reason"]
    # prompts that trigger a reaction: a correction, a substantial request, a priority switch that opens a child
    for line in (
        f"No, {SENTINEL} is wrong",
        f"{SENTINEL} " + "implement the new export of invoices for the billing module " * 2,
        f"urgent: {SENTINEL} is broken, production is down",
    ):
        fire("prompt", top, prompt=line, session_id="s1", **extra)
    with Ledger.open(top) as led:
        assert led.children("W")  # the urgent line really opened a child
        assert [c["objective"] for c in led.children("W")] == [AUTO_OBJECTIVE]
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


# ---- fix package c: strict child rule, hook cost, pending note, hand-back ---------------------------------------------------

STRICT_YES = [
    "urgent: production is down, the login page returns 500",
    "Urgent - the export is corrupt",
    "hotfix needed for the login page",
    "Hotfix: the login page returns 500",
    "production is down",
    "Production is down, customers cannot pay",
    "stop what you are doing",
    "Stop what you're doing, the login page is broken",
    "emergency: the export deletes customer rows",
    "Urgent: the export is corrupt",
    "urgent: C:\\Users\\someone\\app\\login.py crashes on start",
    "switch to the billing bug now",
    "Drop everything now, the login page is down",
    "Drop everything: the export is corrupt",
    "urgent fix needed on the login page",
    "Urgent bug in the export",
    "Urgent, the export is corrupt",
    "Switch to the tests right now",
    # fix round 5 (h3, R4-FG3-4): real requests that the narrower rule had refused
    "Urgent: login, checkout and search are down",
    "Urgent: CI/CD is red",
    "Urgent: payments return 500\nhttps://sentry.io/issues/1",
    "Urgent: checkout broken\nTypeError: x is undefined",
    "Hotfix. Login is down",
    "Emergency. Login is down",
    "Urgent: ticket #4512 breaks the login page",
    # fix round 6 (i1, R5-H3-4): a glued "C#" is a word, not the start of a comment; a short list is not a slash list
    "Urgent: C# service crashes on every request",
    "Urgent: CI/CD pipeline is red on main",
    "Urgent: a, b are down for every customer",
]
# an explicit request after a first sentence is strict too, although priority_switch only reads the start of a prompt
STRICT_YES_LATE = [
    "Fine. Stop what you're doing, the login page is broken",
    "OK. Stop what you are doing and look at the login page",
]
# only "stop what you are doing" counts after a sentence boundary; everything else counts only
# at the very start (fix round 4: R3-FF3-1, R3-FF3-2, hotfix file names)
FALSE_POSITIVES = [
    "Keep the id column. Drop everything else.",
    "Drop everything else except the header row",
    "Urgent, high, medium",
    "Urgent, high, normal, low in that order.",
    "Sort the tickets by priority. Urgent, high, normal, low in that order.",
    "Add to config.yml:\nurgent: true\nretries: 3",
    "Add the field to Ticket; urgent: bool = False",
    "urgent: true",
    "Urgent: bool = False in the model",
    "Urgent: the export is corrupt\n- retries: 3",
    "Urgent, we use YAML\nretries: 3",
    "Switch to the tests next",
    "OK. switch to the billing bug now",
    "OK, fine. Urgent: the export is corrupt",
    "Fine. Emergency: the export is corrupt",
    "Fine. Production is down",
    "Fine. Hotfix: the login page",
    "Hotfix.py needs a docstring",
    "Hotfix-branches are cut from main; document that.",
    "Emergency.py needs a docstring",
    "Emergency-contacts need a table",
    # fix round 5 (h3, R4-FG3-4): "drop everything and" is an ordinary database instruction (the base priority-switch
    # rule still checkpoints it); data lines that start like an assignment, an annotation or a list item
    "Drop everything and recreate the tables from the migrations",
    "Reset the dev DB.\nDrop everything and reseed it from fixtures",
    "OK. drop everything and fix login",
    "drop everything and look at the login page",
    "urgent: optional[bool] = None",
    "urgent: true  # default for new tickets",
    "- urgent: page on-call for sev1 tickets",
    # fix round 6 (i1, R5-H3-4): a slash list is an enumeration like a comma list; a one-line list item is data whatever
    # word starts it; an incident that is only a list (a, b, c) is a checkpoint, not a child
    "Urgent, high/medium/low: add these as ticket priorities",
    "Urgent, high/medium",
    "Urgent: high/medium/low are the ticket priorities",
    "- Hotfix: bump the version in setup.py",
    "* Emergency: the export is corrupt",
    "Urgent: a, b, c are down",
]
STRICT_NO = [
    *FALSE_POSITIVES,
    # a real request with fewer than STRICT_URGENT_WORDS words after the colon only checkpoints (the price of refusing
    # "urgent: true"): the person types "Urgent - ..." or a longer sentence to open a child
    "urgent: fix login",
    "Urgent: disk full",
    "Drop everything after the first comma in the parser",
    "Set ticket.urgent to false by default",
    "sort them, e.g. urgent ones first",
    "Add a priority enum with:\nurgent\nnormal",
    "Urgent care is a field name.",
    "Switch to pnpm now that yarn is gone",
    "is this urgent?",
    "the urgent fix we did earlier broke X",
    "explain what a hotfix is",
    "wait, why did you delete that file?",
    "stop",
    "Stop adding comments",
    "switch to the feature branch",
    "add an emergency contact field",
    "Emergency contacts need a new table",
    "urgent: is production down?",
    "```\nurgent: x\n```",
    "ERROR 1\nERROR 2\nurgent: disk full\nERROR 4\n",
    'he said "urgent: now" in the log',
    "/urgent fix",
    "I had an incident yesterday, please explain it",
    "",
    None,
]


@pytest.mark.parametrize("text", STRICT_YES)
def test_strict_switches_are_explicit_urgent_requests(text):
    assert H.strict_priority_switch(text) and H.priority_switch(text)


@pytest.mark.parametrize("text", STRICT_YES_LATE)
def test_an_explicit_request_after_a_first_sentence_is_a_strict_switch(text):
    assert H.strict_priority_switch(text)


@pytest.mark.parametrize("text", STRICT_NO)
def test_ordinary_prompts_are_not_strict_switches(text):
    assert not H.strict_priority_switch(text)


def test_a_false_positive_of_the_detector_keeps_the_item_active_and_opens_no_child(tmp_path):
    """C1: the old detector fires on these; only the 0.7.0 reaction (a checkpoint and one line) may follow."""
    top = work_repo(tmp_path)
    start(top, "s1")
    for text in (
        "wait, why did you delete that file?",
        "stop",
        "Stop adding comments",
        "switch to the feature branch",
        "add an emergency contact field",
        "the urgent fix we did earlier broke the export",
        "ERROR a\nERROR b\nERROR c\nurgent: disk full\n",
        "Drop everything after the first comma in the parser",
        "Set ticket.urgent to false by default",
        "sort them, e.g. urgent ones first",
        "Add a priority enum with:\nurgent\nnormal",
        "Urgent care is a field name.",
        "Switch to pnpm now that yarn is gone",
        *FALSE_POSITIVES,
    ):
        out = prompt(top, text)
        assert out is None or "auto-opened" not in line_of(out), text
        assert children(top) == [], text
        assert current_item(top, "s1") == "W", text
        with Ledger.open(top) as led:
            assert led.get("W")["state"] == "active"
    assert "checkpoint written for W" in line_of(prompt(top, "stop"))


def test_at_most_one_child_per_session_every_ten_minutes_and_the_off_switches(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    # NUDGE=0 turns the whole reaction off: no line, no checkpoint, no child
    quiet = {**os.environ, "CLAUDE_HR_ENGINEERING__NUDGE": "0"}
    assert prompt(top, URGENT, env=quiet) is None and children(top) == []
    assert checkpoint_notes(top, "W") == []
    assert "is paused" in line_of(prompt(top, URGENT))
    (child,) = children(top)
    with Ledger.open(top) as led:
        led.cancel(child["id"], note="not needed")  # W is active again
    text = line_of(prompt(top, "urgent: the nightly export is corrupt, look at it now"))
    assert "checkpoint written for W" in text and len(children(top)) == 1  # inside the ten minutes
    with Ledger.open(top) as led:
        led.set_meta("autochild:s1", str(int(time.time()) - 601))
    prompt(top, "urgent: the nightly export is corrupt, look at it now")
    assert len(children(top)) == 2


def test_an_open_child_of_another_item_or_tree_is_not_reused(tmp_path):
    """C9: the same urgent line in a second work tree opens its own child under that tree's item."""
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (first,) = children(top)
    wt = tmp_path / "wt"
    git(top, "worktree", "add", "-q", str(wt), "-b", "other")
    with Ledger.open(wt) as led:
        led.new_work("X", "other thing", ["x works"], next_step="go on")
    start(wt, "s2")
    assert current_item(wt, "s2") == "X"
    text = line_of(prompt(wt, URGENT, session="s2"))
    assert "X is paused" in text and "already exists" not in text
    with Ledger.open(wt) as led:
        (second,) = led.children("X")
        assert second["id"] == first["id"] + "-2" and led.get("X")["state"] == "paused"
        assert H._attached(led, "s2")["id"] == second["id"]
        assert led.get("W")["state"] == "paused"  # tree A is untouched by tree B's prompt


def test_an_ordinary_prompt_starts_no_git_process_and_creates_no_ledger(tmp_path, monkeypatch):
    """C-1/C6: no `git rev-parse` for a prompt that is no priority switch, whatever it nudges."""
    top = work_repo(tmp_path)
    start(top, "s1")
    bare = enrolled(tmp_path / "bare")  # enrolled, no ledger yet
    from claude_hr.eng import gitx

    def no_git(*args, **kwargs):
        raise AssertionError("a prompt started a git process")

    monkeypatch.setattr(gitx, "run_git", no_git)
    long_prompt = SUBSTANTIAL[1]
    assert prompt(top, "what does this function do?") is None
    assert prompt(top, "that is wrong, the date should be UTC")["systemMessage"]
    assert prompt(top, long_prompt) is None  # an item is open: no line, and no git
    assert "before editing" in line_of(prompt(bare, long_prompt, session="s7"))
    assert (
        prompt(bare, long_prompt, session="s7") is None
    )  # once per session, with no ledger to keep the mark in
    assert prompt(bare, "that is wrong, the date should be UTC") is None
    with pytest.raises(
        AssertionError
    ):  # the control: a strict switch is allowed to run git, and here it does
        H._open(top, create=True)
    assert not (bare / ".git" / "claude-hr-eng").exists()


def test_the_quiet_prompt_path_does_not_import_the_ledger(tmp_path):
    import subprocess
    import sys

    from eng_helpers import child_env

    top = work_repo(tmp_path)
    code = (
        "import sys; from pathlib import Path; from claude_hr.eng import hooks as H; "
        f"H._quiet_pending(Path({str(top)!r}), 's1'); print('claude_hr.eng.ledger' in sys.modules)"
    )
    run = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=child_env(), timeout=120
    )
    assert run.returncode == 0 and run.stdout.strip() == "False", run.stderr


def test_a_pending_note_stays_when_the_ledger_is_busy_and_is_taken_by_the_next_hook(
    tmp_path, monkeypatch
):
    """C-2: the note is deleted only after the attach was written."""
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("B2") is True and path.is_file()

        def busy(self):
            raise EngError("ledger busy", code="busy")

        with monkeypatch.context() as m:
            m.setattr(Ledger, "tx", busy)
            H._take_pending(led, "x")  # swallowed, as in a hook
        assert path.is_file() and led.sessions("B2") == []
        H._take_pending(led, "x")
        assert not path.exists() and [s["session_id"] for s in led.sessions("B2")] == ["x"]


def test_an_unwritable_state_folder_does_not_fail_interrupt_or_resume(tmp_path):
    """C2: the pick is advice; the command that did its work still exits 0."""
    top = work_repo(tmp_path)
    state = Path(os.environ["CLAUDE_HR_HOME"], "state")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("a file, not a folder", encoding="utf-8")
    run = ctl("eng", "resume", "W", cwd=top)  # the read form notes the pick
    assert run.returncode == 0, run.stderr
    run = ctl(
        "eng", "work", "interrupt", "W", "HOT", "--objective", "fix the crash",
        "--criterion", "no crash", "--next", "back to the widget", cwd=top,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    with Ledger.open(top) as led:
        assert led.get("W")["state"] == "paused" and led.get("HOT")["state"] == "active"
        assert led.set_pending_attach("HOT") is False


def test_a_hand_back_resumes_only_a_parent_that_the_automatic_opening_paused(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (auto,) = children(top)
    run = ctl("eng", "work", "cancel", auto["id"], "--note", "not needed", cwd=top)
    assert run.returncode == 0 and "still paused" not in run.stdout, run.stderr
    with Ledger.open(top) as led:
        assert led.get("W")["state"] == "active" and led.get("W")["revision"] == 2
    # a child a person opened: the parent stays paused and the one command is printed
    with Ledger.open(top) as led:
        led.interrupt("W", "HOT", "fix it", ["fixed"], next_step="back", session_id="s1")
    run = ctl("eng", "work", "cancel", "HOT", "--note", "not needed", cwd=top)
    assert run.returncode == 0, run.stderr
    assert "W is still paused: claude-hr-ctl eng resume W --note T --next T" in run.stdout
    with Ledger.open(top) as led:
        assert led.get("W")["state"] == "paused"
        assert H._attached(led, "s1", states=("active", "paused"))["id"] == "W"


def test_a_resume_without_assumptions_ends_the_assumptions_of_the_interruption(tmp_path):
    """C10: the newest resumed event settles the interruption even when it carries no assumption."""
    top = work_repo(tmp_path)
    with Ledger.open(top) as led:
        led.interrupt(
            "W", "HOT", "fix the crash", ["fixed"], next_step="back",
            assumptions=["the parser is not touched"],
        )  # fmt: skip
    assert "Assumptions: W: the parser is not touched" in start(top, "s1")
    with Ledger.open(top) as led:
        led.mark_locally_checked("HOT", "fp")
        led.resume("W", note="back", next_step="go on")
    assert "Assumptions" not in start(top, "s2")


# ---- fix round 3 (f3): strict rule, child line, no-ledger line, auto-resume, cooldown, ID key, pending claim ----------------


def test_an_explicit_request_after_a_first_sentence_opens_a_child(tmp_path):
    top = work_repo(tmp_path)
    start(top, "s1")
    assert "is paused" in line_of(prompt(top, "OK. Stop what you're doing, fix login"))
    assert len(children(top)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Urgent: login, checkout and search are down",
        "Hotfix. Login is down",
        "Urgent: payments return 500\nhttps://sentry.io/issues/1",
    ],
)
def test_the_real_prompt_hook_opens_a_child_for_the_requests_the_narrow_rule_refused(
    tmp_path, text
):
    """R4-FG3-4: through the hook, not only the detector."""
    top = work_repo(tmp_path)
    start(top, "s1")
    assert "is paused" in line_of(prompt(top, text))
    assert len(children(top)) == 1


def test_the_child_line_says_the_parent_is_resumed_by_itself_and_that_is_true(tmp_path):
    """FC-R2: no `eng resume PARENT` in the line (it is refused once the finish has resumed the parent)."""
    top = work_repo(tmp_path)
    start(top, "s1")
    text = line_of(prompt(top, URGENT))
    assert "eng resume" not in text and "resumed automatically" in text
    (child,) = children(top)
    with Ledger.open(top) as led:
        led.mark_locally_checked(child["id"], "fp")
        assert led.get("W")["state"] == "active"
        with pytest.raises(EngError):  # the command the old line asked for
            led.resume("W", note="T", next_step="T")
    skill = Path(__file__).parent.parent / "plugins/hr-engineering/skills/eng-checkpoint/SKILL.md"
    assert "do not run `eng resume`" in skill.read_text(encoding="utf-8")


def test_a_prompt_does_not_claim_there_is_no_item_when_the_layout_cannot_be_read_without_git(
    tmp_path, monkeypatch
):
    """FC-R4: a submodule or a relative worktree has an open item that only git finds; only a proven absence nudges."""
    top = work_repo(tmp_path)
    monkeypatch.setattr(H, "_git_dirs_without_git", lambda start: None)
    assert prompt(top, SUBSTANTIAL[0], session="s9") is None
    monkeypatch.undo()


def test_the_once_per_session_mark_is_not_used_up_when_git_finds_an_open_item(
    tmp_path, monkeypatch
):
    """R4-FG3 (missed #2): in a layout only git reads, the mark means `the line was shown`, not `git was asked`."""
    top = work_repo(tmp_path)
    monkeypatch.setattr(H, "_git_dirs_without_git", lambda start: None)
    assert prompt(top, SUBSTANTIAL[0], session="s9") is None  # git finds W open: nothing is printed
    with Ledger.open(top) as led:
        led.cancel("W", note="not needed")
    monkeypatch.setattr(
        H, "GIT_ASK_SECONDS", 0
    )  # git asked again (it is limited to once per two minutes)
    assert "no active work item" in line_of(prompt(top, SUBSTANTIAL[0], session="s9"))
    assert prompt(top, SUBSTANTIAL[0], session="s9") is None  # now it is once per session


def test_a_correction_and_a_pending_pick_still_work_in_a_layout_only_git_can_read(
    tmp_path, monkeypatch
):
    """R4-FG3 (missed #3): the correction line and the pick of `eng resume ID` are not skipped on such a prompt."""
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        assert led.set_pending_attach("B2") is True
    monkeypatch.setattr(H, "_git_dirs_without_git", lambda start: None)
    out = prompt(top, "No, that is the wrong file", session="s5")
    assert out is not None and "reads like a correction" in out["systemMessage"]
    assert "work B2" in out["systemMessage"]  # the session was attached to the pick first
    monkeypatch.undo()
    assert current_item(top, "s5") == "B2"


def test_the_cooldown_write_failing_still_names_the_child_that_was_opened(tmp_path, monkeypatch):
    """FC-R6: the interrupt has committed; a busy ledger for the cooldown row must not send the model back to interrupt."""
    top = work_repo(tmp_path)
    start(top, "s1")
    real = Ledger.set_meta

    def flaky(self, key, value):
        if key.startswith("autochild:"):
            raise EngError("ledger busy", code="busy")
        return real(self, key, value)

    monkeypatch.setattr(Ledger, "set_meta", flaky)
    text = line_of(prompt(top, URGENT))
    assert "auto-opened" in text and "eng work interrupt" not in text
    (child,) = children(top)
    assert current_item(top, "s1") == child["id"]


def test_the_automatic_resume_runs_after_the_commit_and_a_failure_leaves_no_half_resume(
    tmp_path, monkeypatch
):
    """FC-R5: the snapshot is taken outside the write lock; a resume that raises leaves the child settled and the parent
    paused exactly as before (never a revision without a report), and cancel still succeeds."""
    top = work_repo(tmp_path)
    start(top, "s1")
    prompt(top, URGENT)
    (child,) = children(top)
    depths: list[int] = []
    real = Ledger._fresh_snapshot

    def spy(self, *a, **k):
        depths.append(self._depth)
        return real(self, *a, **k)

    with Ledger.open(top) as led:
        with monkeypatch.context() as m:
            m.setattr(Ledger, "_fresh_snapshot", spy)
            led.cancel(child["id"], note="not needed")
        assert depths == [0]  # no transaction (no write lock) while git is read
        assert led.get("W")["state"] == "active"
        assert [e["kind"] for e in led.events("W", limit=50)].count("resumed") == 1
    # a second child, and a resume that fails half way
    with Ledger.open(top) as led:
        led.set_meta("autochild:s1", "0")
    prompt(top, "urgent: the nightly export is corrupt, look at it now")
    (second,) = [c for c in children(top) if c["state"] == "active"]
    with Ledger.open(top) as led:
        revision = led.get("W")["revision"]

        def broken(self, *a, **k):
            raise OSError("disk trouble")

        with monkeypatch.context() as m:
            m.setattr(Ledger, "resume", broken)
            led.cancel(second["id"], note="not needed")  # does not raise
        assert led.get(second["id"])["state"] == "cancelled"
        assert led.get("W")["state"] == "paused" and led.get("W")["revision"] == revision


def test_the_auto_child_id_is_keyed_so_it_cannot_confirm_a_guessed_prompt(tmp_path):
    """SEC2-C-1: AUTO-<hash of the line> is no oracle: another ledger gives another ID, one ledger the same one."""
    ids = []
    for name in ("a", "b"):
        top = work_repo(tmp_path / name)
        start(top, "s1")
        prompt(top, URGENT)
        ids.append(children(top)[0]["id"])
    assert ids[0] != ids[1]
    plain = hashlib.sha256(" ".join(URGENT.lower().split()).encode()).hexdigest()[:8]
    assert all(i != "AUTO-" + plain for i in ids)
    with Ledger.open(top) as led:  # the key never leaves the ledger file
        assert led.get_meta("auto_child_key") not in ("", None)
        assert led.get_meta("auto_child_key") not in json.dumps(S.export_state(led))


def test_a_pending_note_is_claimed_before_the_attach_so_two_hooks_cannot_both_take_it(
    tmp_path, monkeypatch
):
    """SEC2-C-2: a second hook that runs between the commit of the first and its cleanup finds no note."""
    top = two_items(tmp_path)
    with Ledger.open(top) as first, Ledger.open(top) as second:
        path = pending_path(first.common, first.tree_label)
        assert first.set_pending_attach("B2") is True
        took: list[str] = []
        real_unlink = os.unlink

        def unlink(p, *a, **k):
            if not took and str(p).startswith(str(path.parent)):
                took.append(second.take_pending_attach("late"))  # the window after the commit
            return real_unlink(p, *a, **k)

        monkeypatch.setattr(os, "unlink", unlink)
        assert first.take_pending_attach("early") == "B2"
        monkeypatch.undo()
        assert took == [""]
        assert [s["session_id"] for s in first.sessions("B2")] == ["early"]
        assert not path.exists() and not claims(path)


def test_a_busy_ledger_gives_the_claimed_note_back(tmp_path, monkeypatch):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        led.set_pending_attach("B2")

        def busy(self):
            raise EngError("ledger busy", code="busy")

        with monkeypatch.context() as m:
            m.setattr(Ledger, "tx", busy)
            with pytest.raises(EngError):
                led.take_pending_attach("x")
        assert path.is_file() and not claims(path)


# ---- fix round 4 (g3): claim names, the keyed ID, and a layout only git can read ----------------------------------------------


def claims(path: Path) -> list[Path]:
    """The claim files of a pending note (<note>.claimed.<time>-<random>)."""
    return sorted(path.parent.glob(path.name + ".claimed*"))


def test_two_takers_of_pending_notes_never_share_a_claim_file(tmp_path, monkeypatch):
    """Missed (r3-f3 2): hook A has claimed a note; a new pick is written and hook C claims and takes it before A reads its
    claim. With one fixed claim name C replaced A's claim and A lost its pick."""
    import claude_hr.eng.ledger as L

    top = two_items(tmp_path)
    with Ledger.open(top) as first, Ledger.open(top) as second:
        path = pending_path(first.common, first.tree_label)
        assert first.set_pending_attach("A1") is True
        real, took = L._is_link, []

        def is_link(p):
            if ".claimed" in str(p) and not took:
                took.append(1)
                assert second.set_pending_attach("B2") is True
                took.append(second.take_pending_attach("late"))
            return real(p)

        monkeypatch.setattr(L, "_is_link", is_link)
        assert first.take_pending_attach("early") == "A1"
        monkeypatch.undo()
        assert took == [1, "B2"]
        assert not path.exists() and not claims(path)
        assert [s["session_id"] for s in first.sessions("A1")] == ["early"]
        assert [s["session_id"] for s in first.sessions("B2")] == ["late"]


def test_the_claim_of_a_crashed_taker_is_put_back_after_a_minute(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("B2") is True
        fresh = path.with_name(f"{path.name}.claimed.{int(time.time())}-aaaa")
        os.replace(path, fresh)  # a taker that is still at work
        assert led.take_pending_attach("x") == "" and fresh.exists()
        stale = path.with_name(f"{path.name}.claimed.{int(time.time()) - 120}-bbbb")
        os.replace(fresh, stale)  # a taker that died after claiming
        assert led.take_pending_attach("x") == "B2"
        assert not path.exists() and not claims(path)


def test_the_stale_claim_of_a_crashed_taker_yields_to_a_newer_pick(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("A1") is True
        stale = path.with_name(f"{path.name}.claimed.{int(time.time()) - 120}-bbbb")
        os.replace(path, stale)
        assert led.set_pending_attach("B2") is True
        assert led.take_pending_attach("x") == "B2"
        assert not claims(path)


def test_a_claim_left_after_the_attach_commit_is_not_used_a_second_time(tmp_path):
    """R4-FG3-6 (a): the hook died between the attach commit and the deletion of its claim; a minute later the claim must
    not come back as a note that attaches another session."""
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("A1") is True
        note = path.read_text(encoding="utf-8")
        assert led.take_pending_attach("s1") == "A1"
        stale = path.with_name(f"{path.name}.claimed.{int(time.time()) - 61}-cccc")
        stale.write_text(note, encoding="utf-8")  # the unlink that never ran
        assert led.take_pending_attach("s2") == ""
        assert not path.exists() and not claims(path)
        assert [s["session_id"] for s in led.sessions("A1")] == ["s1"]


@pytest.mark.parametrize("later", ["auto", "child-done"])
def test_a_used_claim_stays_used_after_a_later_attach_of_the_same_session_to_the_same_item(
    tmp_path, monkeypatch, later
):
    """R5-H3-5 / S5-5: the 'picked' row is keyed (session, work) and replaced by a compact/resume attach or a child's
    hand-back; the claim of the hook that died before its unlink must still be known as used (the nonce is in the meta)."""
    import claude_hr.eng.ledger as L

    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("A1") is True
        note = path.read_text(encoding="utf-8")
        real_unlink, left = os.unlink, []

        def dies_before_unlink(p, *a, **k):
            if ".claimed." in str(p):
                left.append(str(p))
                return None  # the hook was killed here: its claim stays
            return real_unlink(p, *a, **k)

        with monkeypatch.context() as m:
            m.setattr(L.os, "unlink", dies_before_unlink)
            assert led.take_pending_attach("s1") == "A1"
        (claim,) = claims(path)
        assert [str(claim)] == left
        led.attach_session("s1", "A1", later)  # replaces the 'picked' row
        assert [s["source"] for s in led.sessions("A1")] == [later]
        real_now = L._now
        with monkeypatch.context() as m:  # the claim is now more than a minute old
            m.setattr(L, "_now", lambda: real_now() + 100)
            assert led.take_pending_attach("s2") == ""
        assert not path.exists() and not claims(path), note
        assert [s["session_id"] for s in led.sessions("A1")] == ["s1"]
        assert len(json.loads(led.get_meta(L.USED_CLAIMS_KEY))) == 1


def test_only_the_last_twenty_used_claims_are_remembered(tmp_path):
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        for n in range(25):
            assert led.set_pending_attach("A1") is True
            assert led.take_pending_attach(f"s{n}") == "A1"
        used = json.loads(led.get_meta("pending.used"))
        assert len(used) == 20 and len(set(used)) == 20


def test_a_claim_left_before_the_attach_is_put_back_once(tmp_path):
    """R4-FG3-6 (a, other side): the hook died after claiming and before the attach: the pick is not lost."""
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("B2") is True
        stale = path.with_name(f"{path.name}.claimed.{int(time.time()) - 61}-dddd")
        os.replace(path, stale)
        assert led.take_pending_attach("s1") == "B2"
        assert led.take_pending_attach("s2") == ""
        assert not path.exists() and not claims(path)
        assert [s["session_id"] for s in led.sessions("B2")] == ["s1"]


def test_a_claim_stamped_in_the_future_is_fresh_and_a_newer_note_is_never_overwritten(tmp_path):
    """R4-FG3-6 (b, c): the clock went back, so the claim is not stale; and a stale claim never replaces a note."""
    top = two_items(tmp_path)
    with Ledger.open(top) as led:
        path = pending_path(led.common, led.tree_label)
        assert led.set_pending_attach("A1") is True
        future = path.with_name(f"{path.name}.claimed.{int(time.time()) + 30}-eeee")
        os.replace(path, future)
        assert led.take_pending_attach("s1") == "" and future.exists()
        assert not path.exists() and led.sessions("A1") == []
        os.unlink(future)
        assert led.set_pending_attach("A1") is True
        old = path.with_name(f"{path.name}.claimed.{int(time.time()) - 120}-ffff")
        old.write_text(json.dumps({"work": "B2", "at": int(time.time())}), encoding="utf-8")
        assert led.take_pending_attach("s2") == "A1"  # the note that was there, not the old claim's
        assert not claims(path) and led.sessions("B2") == []


def test_two_sessions_that_first_speak_together_agree_on_the_key_of_the_child_ids(
    tmp_path, monkeypatch
):
    """R3-FF3-7: a hook that read no key must not replace the one another hook wrote in between."""
    top = work_repo(tmp_path)
    start(top, "s1")
    assert "is paused" in line_of(prompt(top, URGENT))
    with Ledger.open(top) as led:
        key = led.get_meta("auto_child_key")
    start(top, "s2")
    real, blind = Ledger.get_meta, []

    def get_meta(self, k, default=""):
        if k == "auto_child_key" and not blind:
            blind.append(1)
            return ""  # this hook read before the other one wrote
        return real(self, k, default)

    monkeypatch.setattr(Ledger, "get_meta", get_meta)
    out = prompt(top, URGENT, session="s2")
    monkeypatch.undo()
    assert blind and "already exists" in line_of(out) and len(children(top)) == 1
    with Ledger.open(top) as led:
        assert led.get_meta("auto_child_key") == key


def test_git_is_asked_at_most_once_per_two_minutes_in_a_layout_only_git_can_read(
    tmp_path, monkeypatch
):
    """R5-H3-2 / S5-6: each substantial or correcting prompt used to run Ledger.open through git (three `git rev-parse`)
    for the whole session; now a session asks git at most once per GIT_ASK_SECONDS, whatever the prompts are."""
    top = work_repo(tmp_path)
    monkeypatch.setattr(H, "_git_dirs_without_git", lambda start: None)
    real, calls = H._open, []

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(H, "_open", counting)
    for text in (SUBSTANTIAL[0], SUBSTANTIAL[0], "No, that is the wrong file", "this is wrong"):
        prompt(top, text, session="s7")
    assert len(calls) == 1
    prompt(top, SUBSTANTIAL[0], session="s8")  # another session asks for itself
    assert len(calls) == 2
    monkeypatch.setattr(H, "GIT_ASK_SECONDS", 0)  # after the two minutes it asks again
    prompt(top, SUBSTANTIAL[0], session="s7")
    assert len(calls) == 3


def test_the_no_item_nudge_is_shown_once_in_a_layout_only_git_can_read(tmp_path, monkeypatch):
    """R3-FF3-8: a submodule with no ledger: git is asked once per session, and the nudge is not lost."""
    top = enrolled(tmp_path / "sub")
    monkeypatch.setattr(H, "_git_dirs_without_git", lambda start: None)
    assert "no active work item" in line_of(prompt(top, SUBSTANTIAL[0], session="s9"))
    assert prompt(top, SUBSTANTIAL[0], session="s9") is None  # once per session
    # an open item that only git finds: no "no item" claim (see the FC-R4 test above)
    top2 = work_repo(tmp_path / "other")
    assert prompt(top2, SUBSTANTIAL[0], session="s8") is None
