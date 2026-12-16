"""The master-plan format (docs/ENGINEERING.md section 3): parse, render, the capture checksum, the scope signature, every
plan blocker code, revisions, and choosing the authoritative plan. Fixtures: the repository's own master plan and a plan
built with new_plan in tmp_path."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest
from eng_helpers import REPO_ROOT, write

from claude_hr.eng import plan as P
from claude_hr.eng.errors import EngError
from claude_hr.eng.model import BLOCKER_CODES

REAL_PLAN = "docs/plans/2026-12-12-v9-engineering-workflow.md"
REAL_CAPTURE = "d42cbcf09d4c2a9ef7caa474527d855b2cce378324fa795362046833313262c7"
PLAN_REL = "docs/plans/2026-12-13-widget.md"
BRIEF_REL = "docs/plans/briefs/2026-12-13-widget.md"
BRIEF = b"Build the widget and ship its archive.\n"


def codes(blockers) -> list[tuple[str, str]]:
    return [(b.code, b.subject) for b in blockers]


def clean_plan(top: Path) -> P.Plan:
    """A draft with two deliverables, each mapped by one requirement, the brief on disk: check_plan finds nothing."""
    write(top, BRIEF_REL, BRIEF.decode())
    plan = P.new_plan(
        title="The widget",
        initiative="widget",
        owner="fixture",
        objective="Ship a widget whose archive runs",
        brief_path=BRIEF_REL,
        brief_sha256=hashlib.sha256(BRIEF).hexdigest(),
        deliverables=[("D1", "Build the widget", "request, line 1"), ("D2", "Ship its archive")],
        date="2026-12-13",
    )
    plan = P.add_requirement(
        plan,
        P.Requirement(
            "R1", "The widget builds", ["D1"], "builder", "pytest -q tests/test_widget.py"
        ),
    )
    plan = P.add_requirement(
        plan,
        P.Requirement(
            "R2", "The archive runs", ["D2"], "builder", "python dist/widget.pyz prints Hello"
        ),
    )
    plan.path = PLAN_REL
    write(top, PLAN_REL, P.render_plan(plan))
    return P.load_plan(top, PLAN_REL)


# ---- the real master plan --------------------------------------------------------------------------------------------


def test_real_master_plan_parses_renders_byte_identical_and_has_no_blockers():
    plan = P.load_plan(REPO_ROOT, REAL_PLAN)
    text = (REPO_ROOT / REAL_PLAN).read_text(encoding="utf-8")
    assert plan.title.startswith("claude-hr v9")
    assert plan.revision == 5 and len(plan.revisions) == 5
    assert [d[0] for d in plan.deliverables] == [f"D{i}" for i in range(1, 15)]
    assert plan.capture_sha256 == REAL_CAPTURE
    assert (
        P.capture_checksum(plan.deliverables) == REAL_CAPTURE
    )  # the known answer of the scratch script
    assert plan.requirement("R2").deliverables == ["D5"]
    assert [r.id for r in plan.requirements if r.disposition == "deferred"] == [
        f"L{i}" for i in range(1, 8)
    ]
    assert plan.exclusions and plan.exclusions[0].startswith("publication")
    assert plan.open_questions and plan.open_questions[0][0] is False
    assert P.render_plan(plan) == text
    # what the tool says about the plan today: nothing, the brief included
    brief = P.read_brief(REPO_ROOT, plan)
    assert brief is not None
    assert P.check_plan(REPO_ROOT, plan, brief_bytes=brief) == []


def test_real_plan_state_edit_changes_only_that_row_and_stays_clean():
    plan = P.load_plan(REPO_ROOT, REAL_PLAN)
    edited = P.set_requirement(
        plan, "R2", disposition="done", evidence="tests/test_eng_plan.py passed"
    )
    text = P.render_plan(edited)
    before = (REPO_ROOT / REAL_PLAN).read_text(encoding="utf-8").splitlines()
    after = text.splitlines()
    assert len(before) == len(after)
    changed = [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b]
    assert len(changed) == 1 and after[changed[0]].startswith("| R2 |")
    again = P.parse_plan(text, REAL_PLAN)
    assert again.requirement("R2").disposition == "done"
    assert P.scope_signature(again) == P.scope_signature(plan)
    assert P.check_plan(REPO_ROOT, again) == []


def test_a_brief_checked_out_with_crlf_is_still_the_same_brief(tmp_path):
    """Git for Windows' autocrlf turns the owner's request into CRLF: that is not a tampered brief (review PORT-1)."""
    plan = clean_plan(tmp_path)
    crlf = BRIEF.replace(b"\n", b"\r\n")
    assert (
        crlf != BRIEF
        and P.brief_digest(crlf) == P.brief_digest(BRIEF) == hashlib.sha256(BRIEF).hexdigest()
    )
    assert P.check_plan(tmp_path, plan, known_ids=["D1", "D2", "R1", "R2"], brief_bytes=crlf) == []
    # a digest an older plan recorded over the raw CRLF bytes still matches the same file
    raw = P.parse_plan(
        P.render_plan(plan).replace(
            hashlib.sha256(BRIEF).hexdigest(), hashlib.sha256(crlf).hexdigest()
        ),
        PLAN_REL,
    )
    assert P.check_plan(tmp_path, raw, known_ids=["D1", "D2", "R1", "R2"], brief_bytes=crlf) == []
    assert (
        P.check_plan(tmp_path, plan, known_ids=["D1", "D2", "R1", "R2"], brief_bytes=BRIEF + b"x")
        != []
    )


# ---- generated plan, round trip ----------------------------------------------------------------------------------------


def _fields(plan: P.Plan) -> dict:
    keep = (
        "front title objective scope_in exclusions deliverables capture_sha256 requirements work_items blockers "
        "decisions open_questions next_action revisions revision"
    ).split()
    return {k: copy.deepcopy(getattr(plan, k)) for k in keep}


def test_new_plan_is_a_draft_at_revision_one_and_round_trips(tmp_path):
    plan = clean_plan(tmp_path)
    assert plan.front["status"] == "draft" and plan.revision == 1
    assert plan.front["brief"] == f"{BRIEF_REL}@sha256:{hashlib.sha256(BRIEF).hexdigest()}"
    assert plan.front["scope_sha256"] == P.scope_signature(plan)
    assert plan.capture_sha256 == P.capture_checksum(plan.deliverables)
    assert plan.revisions[0]["added"] == "D1 D2"
    assert plan.deliverables[1] == ("D2", "Ship its archive", "request")
    rendered = P.render_plan(plan)
    assert _fields(P.parse_plan(rendered, PLAN_REL)) == _fields(plan)
    assert P.render_plan(P.parse_plan(rendered, PLAN_REL)) == rendered
    assert "\r" not in rendered and rendered.endswith("\n")


def test_round_trip_after_every_kind_of_change_keeps_unread_prose(tmp_path):
    plan = clean_plan(tmp_path)
    text = P.render_plan(plan).replace(
        "## Latest evidence\n",
        "## Latest evidence\n- a hand-written note\n\n## Notes for people\nKeep this.\n\n",
    )
    text = text.replace(
        "# Plan: The widget\n", "# Plan: The widget\n\nIntro prose the tool never reads.\n"
    )
    plan = P.parse_plan(text, PLAN_REL)
    plan.blockers = ["waiting for the archive format | decided by the owner"]
    plan.decisions = ["use zipapp"]
    plan.open_questions = [(True, "Which Python version?"), (False, "Colour?")]
    plan.next_action = ("Write the archive build. " * 12).strip()
    plan.work_items = [
        {"id": "W1", "objective": "build", "state": "active", "parent": "", "next_action": "go"}
    ]
    plan.scope_in, plan.exclusions = ["the widget"], ["the website"]
    plan.title = "The widget, v2"
    plan.front["status"] = "approved"
    out = P.render_plan(plan)
    for kept in (
        "Intro prose the tool never reads.",
        "## Notes for people\nKeep this.",
        "- a hand-written note",
    ):
        assert kept in out
    again = P.parse_plan(out, PLAN_REL)
    assert _fields(again) == _fields(plan)
    assert again.blockers[0] == "waiting for the archive format | decided by the owner"


def test_scope_signature_follows_scope_not_state(tmp_path):
    plan = clean_plan(tmp_path)
    base = P.scope_signature(plan)
    state = P.set_requirement(
        plan, "R1", evidence="passed in run 4", disposition="done", owner="tester"
    )
    state.work_items = [
        {"id": "W9", "objective": "x", "state": "active", "parent": "", "next_action": "y"}
    ]
    state.next_action, state.blockers = "something else", ["a blocker"]
    assert P.scope_signature(state) == base
    assert [c for c, _ in codes(P.check_plan(tmp_path, state))] == []
    text_edit = copy.deepcopy(plan)
    text_edit.requirements[0].text = "The widget builds   and installs"
    assert P.scope_signature(text_edit) != base
    spacing_only = copy.deepcopy(plan)
    spacing_only.requirements[0].text = "The   widget\tbuilds"
    assert P.scope_signature(spacing_only) == base
    mapping = copy.deepcopy(plan)
    mapping.requirements[0].deliverables = ["D1", "D2"]
    assert P.scope_signature(mapping) != base


# ---- every blocker code ---------------------------------------------------------------------------------------------


def test_clean_fixture_has_no_blockers(tmp_path):
    plan = clean_plan(tmp_path)
    assert P.check_plan(tmp_path, plan, known_ids=["D1", "D2", "R1", "R2"], brief_bytes=BRIEF) == []


def _rescope(plan: P.Plan) -> P.Plan:
    plan.front["scope_sha256"] = P.scope_signature(plan)
    return plan


def test_deliverable_missing_names_the_deliverable(tmp_path):
    plan = clean_plan(tmp_path)
    broken = copy.deepcopy(plan)
    broken.requirements = [broken.requirement("R1")]
    _rescope(broken)
    found = P.check_plan(tmp_path, broken)
    assert codes(found) == [("PLAN_DELIVERABLE_MISSING", "D2")]
    assert "D2" in found[0].next_action
    # a requirement that is dropped does not deliver anything either
    dropped = P.set_requirement(plan, "R2", disposition="dropped", evidence="out of budget")
    assert codes(P.check_plan(tmp_path, dropped)) == [("PLAN_DELIVERABLE_MISSING", "D2")]


def test_deleting_a_deliverable_from_a_draft_names_its_id(tmp_path):
    plan = clean_plan(tmp_path)
    text = (tmp_path / PLAN_REL).read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| D2 |"))
    write(tmp_path, PLAN_REL, text.replace(row + "\n", ""))
    edited = P.load_plan(tmp_path, PLAN_REL)
    found = codes(P.check_plan(tmp_path, edited))
    assert ("PLAN_ID_DROPPED", "D2") in found  # D2 was added in revision 1
    assert ("PLAN_CAPTURE_TAMPERED", "capture") in found
    # removing the requirement that covers it instead
    req_row = next(line for line in text.splitlines() if line.startswith("| R2 |"))
    write(tmp_path, PLAN_REL, text.replace(req_row + "\n", ""))
    found = codes(P.check_plan(tmp_path, P.load_plan(tmp_path, PLAN_REL), known_ids=plan.ids()))
    assert ("PLAN_DELIVERABLE_MISSING", "D2") in found and ("PLAN_ID_DROPPED", "R2") in found
    assert plan.ids() == {"D1", "D2", "R1", "R2"}


def test_id_dropped_only_for_ids_that_vanished_without_a_disposition(tmp_path):
    plan = clean_plan(tmp_path)
    found = P.check_plan(tmp_path, plan, known_ids={"R1", "R2", "R3"})
    assert codes(found) == [("PLAN_ID_DROPPED", "R3")]
    assert "R3" in found[0].next_action
    assert P.check_plan(tmp_path, plan, known_ids={"R1", "R2"}) == []
    # an ID the log records as superseded is accounted for
    plan.revisions.append(
        {
            "rev": "2",
            "date": "d",
            "change": "c",
            "reason": "r",
            "added": "",
            "superseded": "R3->R2",
            "deferred": "",
        }
    )
    plan.revision = 2
    plan.front["plan_revision"] = "2"
    assert P.check_plan(tmp_path, plan, known_ids={"R3"}) == []


def test_ref_broken_names_the_path_and_skips_rows_still_open(tmp_path):
    plan = clean_plan(tmp_path)
    seeded = copy.deepcopy(plan)
    seeded.decisions = [
        "see [the record](../decisions/0007-missing.md) and [web](https://example.invalid/x)"
    ]
    found = P.check_plan(tmp_path, seeded)
    assert codes(found) == [("PLAN_REF_BROKEN", "../decisions/0007-missing.md")]
    assert "../decisions/0007-missing.md" in found[0].next_action
    write(tmp_path, "docs/decisions/0007-missing.md", "# decision\n")
    assert P.check_plan(tmp_path, seeded) == []
    # a backticked repository path in a done row is checked, in an open row it is a promise
    done = P.set_requirement(
        plan, "R1", disposition="done", evidence="built by `src/widget/build.py`"
    )
    assert codes(P.check_plan(tmp_path, done)) == [("PLAN_REF_BROKEN", "src/widget/build.py")]
    still_open = P.set_requirement(plan, "R1", evidence="will be built by `src/widget/build.py`")
    assert P.check_plan(tmp_path, still_open) == []
    write(tmp_path, "src/widget/build.py", "print('x')\n")
    assert P.check_plan(tmp_path, done) == []
    # a missing brief file is a broken reference too
    (tmp_path / BRIEF_REL).unlink()
    assert codes(P.check_plan(tmp_path, plan)) == [("PLAN_REF_BROKEN", BRIEF_REL)]


def test_ref_check_ignores_code_names_anchors_and_paths_outside_tables_in_fences(tmp_path):
    plan = clean_plan(tmp_path)
    plan.decisions = [
        "the `model.Blocker` type, `--json`, [the top](#objective), `{out}/app.pyz`",
        "```text",
    ]
    assert P.check_plan(tmp_path, plan) == []


def test_unmapped_requirement(tmp_path):
    plan = clean_plan(tmp_path)
    broken = copy.deepcopy(plan)
    broken.requirements[1].acceptance = ""
    found = P.check_plan(tmp_path, _rescope(broken))
    assert codes(found) == [("PLAN_UNMAPPED", "R2")]
    assert "Acceptance" in found[0].next_action


@pytest.mark.parametrize(
    "disposition,evidence,log",
    [
        ("finished", "", None),
        ("deferred", "", None),
        ("superseded", "", None),
        ("dropped", "", None),
    ],
)
def test_disposition_invalid(tmp_path, disposition, evidence, log):
    plan = clean_plan(tmp_path)
    broken = copy.deepcopy(plan)
    broken.requirements[0].disposition = disposition
    if disposition == "dropped":  # keep D1 delivered so only the disposition is wrong
        broken.requirements[1].deliverables = ["D1", "D2"]
        _rescope(broken)
    if disposition == "superseded":
        broken.requirements[1].deliverables = ["D1", "D2"]
        _rescope(broken)
    found = P.check_plan(tmp_path, broken)
    assert codes(found) == [("PLAN_DISPOSITION_INVALID", "R1")], found


def test_disposition_fixes_clear_the_blocker(tmp_path):
    plan = clean_plan(tmp_path)
    # deferred with the authorization in the log
    deferred = P.revise_plan(
        plan,
        reason="owner moved it",
        change="R1 later",
        deferred=["R1"],
        authorized_by="owner",
        date="d",
    )
    assert P.check_plan(tmp_path, deferred) == []
    assert "R1 (authorized by owner)" in deferred.revisions[-1]["deferred"]
    # superseded naming its successor (which also maps D1)
    successor = P.Requirement(
        "R3", "The widget builds reproducibly", ["D1"], "builder", "make build twice"
    )
    superseded = P.revise_plan(
        plan,
        reason="sharper",
        change="R3 replaces R1",
        added=[successor],
        superseded=[("R1", "R3")],
        date="d",
    )
    assert superseded.requirement("R1").disposition == "superseded"
    assert superseded.revisions[-1]["superseded"] == "R1->R3"
    assert P.check_plan(tmp_path, superseded) == []
    # dropped with a reason
    both = P.revise_plan(plan, reason="R2 covers both", change="map D1 too", date="d")
    both.requirements[1].deliverables = ["D1", "D2"]
    both = _rescope(both)
    dropped = P.set_requirement(both, "R1", disposition="dropped", evidence="covered by R2")
    assert P.check_plan(tmp_path, dropped) == []


def test_material_open_question_blocks_until_resolved(tmp_path):
    plan = clean_plan(tmp_path)
    asked = copy.deepcopy(plan)
    asked.open_questions = [(False, "Colour?"), (True, "Does D2 include a Windows build?")]
    found = P.check_plan(tmp_path, asked)
    assert codes(found) == [("PLAN_AMBIGUITY_OPEN", "D2")]
    reparsed = P.parse_plan(P.render_plan(asked), PLAN_REL)
    assert reparsed.open_questions == asked.open_questions
    asked.open_questions = [(False, "Colour?")]
    assert P.check_plan(tmp_path, asked) == []


def test_revision_unlogged_for_scope_edits_and_count_mismatch(tmp_path):
    plan = clean_plan(tmp_path)
    edited = copy.deepcopy(plan)
    edited.requirements[0].acceptance = "pytest -q"
    found = P.check_plan(tmp_path, edited)
    assert codes(found) == [("PLAN_REVISION_UNLOGGED", "scope")]
    assert "eng plan revise" in found[0].next_action
    logged = P.revise_plan(
        edited, reason="narrower check", change="R1 acceptance", date="2026-12-14"
    )
    assert P.check_plan(tmp_path, logged) == []
    counted = copy.deepcopy(plan)
    counted.front["plan_revision"], counted.revision = "2", 2
    assert codes(P.check_plan(tmp_path, counted)) == [("PLAN_REVISION_UNLOGGED", "plan_revision")]
    # a plan without scope_sha256 is not flagged for scope edits
    legacy = copy.deepcopy(edited)
    del legacy.front["scope_sha256"]
    assert P.check_plan(tmp_path, legacy) == []


def test_capture_tampered_by_an_edited_row_or_a_changed_brief(tmp_path):
    plan = clean_plan(tmp_path)
    text = (tmp_path / PLAN_REL).read_text(encoding="utf-8")
    write(
        tmp_path,
        PLAN_REL,
        text.replace("| D2 | Ship its archive |", "| D2 | Ship its archive later |"),
    )
    found = P.check_plan(tmp_path, P.load_plan(tmp_path, PLAN_REL))
    assert codes(found) == [("PLAN_CAPTURE_TAMPERED", "capture")]
    # whitespace inside a captured cell is not a change
    write(
        tmp_path,
        PLAN_REL,
        text.replace("| D2 | Ship its archive |", "| D2 | Ship  its   archive |"),
    )
    assert P.check_plan(tmp_path, P.load_plan(tmp_path, PLAN_REL)) == []
    found = P.check_plan(tmp_path, plan, brief_bytes=BRIEF + b"and a website\n")
    assert codes(found) == [("PLAN_CAPTURE_TAMPERED", "brief")]
    assert P.check_plan(tmp_path, plan, brief_bytes=P.read_brief(tmp_path, plan)) == []


def test_every_blocker_has_a_shared_code_a_subject_and_a_next_action(tmp_path):
    plan = clean_plan(tmp_path)
    bad = copy.deepcopy(plan)
    bad.requirements[0].acceptance = ""
    bad.requirements[1].disposition = "nope"
    bad.open_questions = [(True, "what?")]
    bad.decisions = ["[x](nowhere.md)"]
    bad.deliverables[0] = ("D1", "changed", "request")
    found = P.check_plan(tmp_path, bad, known_ids={"Q7"}, brief_bytes=b"other")
    assert {b.code for b in found} == {
        "PLAN_UNMAPPED",
        "PLAN_DISPOSITION_INVALID",
        "PLAN_AMBIGUITY_OPEN",
        "PLAN_REF_BROKEN",
        "PLAN_CAPTURE_TAMPERED",
        "PLAN_ID_DROPPED",
        "PLAN_REVISION_UNLOGGED",
    }
    for blocker in found:
        assert (
            blocker.code in BLOCKER_CODES
            and blocker.subject
            and blocker.next_action
            and blocker.detail
        )


# ---- revising -------------------------------------------------------------------------------------------------------


def test_revise_adds_a_row_keeps_ids_and_records_scope(tmp_path):
    plan = clean_plan(tmp_path)
    extra = P.Requirement("R3", "Docs explain the archive", ["D2"], "lead", "README section exists")
    revised = P.revise_plan(
        plan, reason="review", change="docs requirement", added=[extra], date="2026-12-14"
    )
    assert revised.revision == 2 and revised.front["plan_revision"] == "2"
    assert revised.revisions[-1] == {
        "rev": "2",
        "date": "2026-12-14",
        "change": "docs requirement",
        "reason": "review",
        "added": "R3",
        "superseded": "",
        "deferred": "",
    }
    assert revised.front["scope_sha256"] == P.scope_signature(revised)
    assert plan.ids() <= revised.ids()
    assert plan.revision == 1 and plan.requirement("R3") is None  # the input is not modified
    reparsed = P.parse_plan(P.render_plan(revised), PLAN_REL)
    assert _fields(reparsed) == _fields(revised)
    assert P.check_plan(tmp_path, reparsed) == []


def test_revise_refusals(tmp_path):
    plan = clean_plan(tmp_path)
    with pytest.raises(EngError, match="authorized"):
        P.revise_plan(plan, reason="r", change="c", deferred=["R1"], date="d")
    with pytest.raises(EngError, match="supersede"):
        P.revise_plan(plan, reason="r", change="c", superseded=[("R1", "R9")], date="d")
    with pytest.raises(EngError, match="already used"):
        P.revise_plan(
            plan,
            reason="r",
            change="c",
            added=[P.Requirement("D1", "x", ["D1"], "", "a")],
            date="d",
        )
    with pytest.raises(EngError, match="reason"):
        P.revise_plan(plan, reason="", change="c", date="d")


def test_set_requirement_refuses_scope_and_validates_state(tmp_path):
    plan = clean_plan(tmp_path)
    for name, value in (("text", "x"), ("acceptance", "y"), ("deliverables", ["D2"])):
        with pytest.raises(EngError, match="revise_plan") as info:
            P.set_requirement(plan, "R1", **{name: value})
        assert info.value.code == "scope-change"
    with pytest.raises(EngError, match="disposition"):
        P.set_requirement(plan, "R1", disposition="finished")
    with pytest.raises(EngError, match="no requirement"):
        P.set_requirement(plan, "R9", owner="x")
    with pytest.raises(EngError, match="one line"):
        P.set_requirement(plan, "R1", evidence="a\nb")


def test_add_requirement_outside_a_draft_needs_a_revision(tmp_path):
    plan = clean_plan(tmp_path)
    plan.front["status"] = "in-progress"
    added = P.add_requirement(plan, P.Requirement("R3", "More", ["D1"], "x", "check"))
    assert codes(P.check_plan(tmp_path, added)) == [("PLAN_REVISION_UNLOGGED", "scope")]
    logged = P.revise_plan(added, reason="more", change="R3", added=["R3"], date="d")
    assert P.check_plan(tmp_path, logged) == []
    with pytest.raises(EngError, match="already used"):
        P.add_requirement(added, P.Requirement("R3", "dup", ["D1"], "x", "c"))
    with pytest.raises(EngError):
        P.add_requirement(added, P.Requirement("bad id", "x", ["D1"], "x", "c"))


def test_new_plan_refusals():
    kwargs = dict(
        title="t",
        initiative="x",
        owner="o",
        objective="obj",
        brief_path="b.md",
        brief_sha256="0" * 64,
        date="d",
    )
    with pytest.raises(EngError, match="64"):
        P.new_plan(**{**kwargs, "brief_sha256": "abc"}, deliverables=[("D1", "a")])
    with pytest.raises(EngError, match="twice"):
        P.new_plan(**kwargs, deliverables=[("D1", "a"), ("D1", "b")])
    with pytest.raises(EngError, match="capitals"):
        P.new_plan(**kwargs, deliverables=[("deliverable-1", "a")])
    with pytest.raises(EngError, match="at least one"):
        P.new_plan(**kwargs, deliverables=[])


# ---- unparseable plans ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutate,line,expected",
    [
        (lambda t: t.replace("---\n", "", 1), 1, "front matter"),
        (lambda t: t.replace("# Plan: The widget\n", ""), None, "Plan: title"),
        (
            lambda t: t.replace("| R1 | The widget builds | D1 |", "| R1 | The widget builds |"),
            None,
            "7 cells",
        ),
        (
            lambda t: t.replace("| ID | Requirement |", "| Key | Requirement |"),
            None,
            "table header",
        ),
        (lambda t: t.replace("<!-- /eng:capture -->\n", ""), None, "closing"),
        (lambda t: t.replace("plan_revision: 1", "plan_revision: one"), 8, "whole number"),
        (lambda t: t.replace("| R2 |", "| R1 |"), None, "appears twice"),
        (lambda t: t.replace("| R2 |", "| req2 |"), None, "capitals"),
    ],
)
def test_unparseable_plans_name_the_line_and_the_expectation(tmp_path, mutate, line, expected):
    clean_plan(tmp_path)
    text = (tmp_path / PLAN_REL).read_text(encoding="utf-8")
    with pytest.raises(EngError) as info:
        P.parse_plan(mutate(text), PLAN_REL)
    assert info.value.code == "PLAN_UNPARSEABLE"
    message = str(info.value)
    assert expected in message and f"{PLAN_REL}:" in message
    if line is not None:
        assert f"{PLAN_REL}:{line}:" in message
    else:  # the reported line really is where the problem is
        number = int(message.split(":", 2)[1])
        assert 1 <= number <= len(mutate(text).splitlines()) + 1


def test_load_plan_missing_and_crlf(tmp_path):
    with pytest.raises(EngError) as info:
        P.load_plan(tmp_path, "docs/plans/none.md")
    assert info.value.code == "PLAN_MISSING"
    plan = clean_plan(tmp_path)
    crlf = P.render_plan(plan).replace("\n", "\r\n")
    (tmp_path / "crlf.md").write_bytes(crlf.encode("utf-8"))
    assert _fields(P.load_plan(tmp_path, "crlf.md")) == _fields(plan)


# ---- the authoritative plan -------------------------------------------------------------------------------------------


def _plan_file(top: Path, rel: str, status: str, date: str) -> None:
    write(top, rel, f"---\nstatus: {status}\ndate: {date}\nowner: x\n---\n# Plan: {rel}\n")


def test_authoritative_plan_prefers_linked_then_active_then_newest(tmp_path):
    layout = {"plans": "docs/plans", "handoff": "docs/handoff", "entry": "CLAUDE.md"}
    assert P.authoritative_plan(tmp_path, layout) is None
    _plan_file(tmp_path, "docs/plans/2026-01-01-old.md", "done", "2026-01-01")
    _plan_file(tmp_path, "docs/plans/2026-03-01-draft.md", "draft", "2026-03-01")
    assert P.authoritative_plan(tmp_path, layout) == "docs/plans/2026-03-01-draft.md"
    _plan_file(tmp_path, "docs/plans/2026-02-01-active.md", "in-progress", "2026-02-01")
    _plan_file(tmp_path, "docs/plans/2026-01-15-approved.md", "approved", "2026-01-15")
    assert P.authoritative_plan(tmp_path, layout) == "docs/plans/2026-02-01-active.md"
    # not plans: underscore files, briefs, archive, README
    _plan_file(tmp_path, "docs/plans/_template-initiative.md", "in-progress", "2027-01-01")
    _plan_file(tmp_path, "docs/plans/briefs/2027-01-01-brief.md", "in-progress", "2027-01-01")
    _plan_file(tmp_path, "docs/plans/archive/2027-01-01-gone.md", "in-progress", "2027-01-01")
    _plan_file(tmp_path, "docs/plans/README.md", "in-progress", "2027-01-01")
    assert P.authoritative_plan(tmp_path, layout) == "docs/plans/2026-02-01-active.md"
    # the generated handoff only repeats the last answer: its link must not pin a plan that a newer one replaced
    write(tmp_path, "docs/handoff/CURRENT.md", "# Handoff\n- [plan](../plans/2026-01-01-old.md)\n")
    assert P.authoritative_plan(tmp_path, layout) == "docs/plans/2026-02-01-active.md"
    # a person's link from the entry file wins over status and date
    write(tmp_path, "CLAUDE.md", "Active plan: [old](docs/plans/2026-01-01-old.md)\n")
    assert P.authoritative_plan(tmp_path, layout) == "docs/plans/2026-01-01-old.md"


def test_authoritative_plan_reads_the_entry_file_and_a_custom_layout(tmp_path):
    from claude_hr.eng.project import Layout

    layout = Layout(plans="doc/plan", entry="AGENTS.md")
    _plan_file(tmp_path, "doc/plan/2026-01-01-a.md", "in-progress", "2026-01-01")
    _plan_file(tmp_path, "doc/plan/2026-02-01-b.md", "in-progress", "2026-02-01")
    assert P.authoritative_plan(tmp_path, layout) == "doc/plan/2026-02-01-b.md"
    write(tmp_path, "AGENTS.md", "Active plan: [a](doc/plan/2026-01-01-a.md)\n")
    assert P.authoritative_plan(tmp_path, layout) == "doc/plan/2026-01-01-a.md"


def test_plan_template_parses_and_only_its_placeholders_block(tmp_path):
    template = REPO_ROOT / "src/claude_hr/data/eng/plan-template.md"
    plan = P.parse_plan(template.read_text(encoding="utf-8"), "docs/plans/_template-initiative.md")
    assert plan.capture_sha256 == P.capture_checksum(plan.deliverables)
    assert [r.id for r in plan.requirements] == ["R1"] and plan.work_items and plan.revisions
    found = codes(P.check_plan(tmp_path, plan))
    # the example material question and the placeholder brief path are the only findings
    assert found == [
        ("PLAN_AMBIGUITY_OPEN", "Q1"),
        ("PLAN_REF_BROKEN", "docs/plans/briefs/YYYY-MM-DD-slug.md"),
    ]
    assert b"\r" not in template.read_bytes()


# ---- a plan path from a committed state.json (security review F3) ---------------------------------------------------------


@pytest.mark.parametrize(
    "rel",
    [
        "//attacker.example/share/p.md",
        "\\\\attacker.example\\share\\p.md",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "c:relative.md",
        "../outside.md",
        "docs/../../outside.md",
    ],
)
def test_load_plan_refuses_a_path_outside_the_repository(tmp_path, rel):
    with pytest.raises(EngError) as err:
        P.load_plan(tmp_path / "repo", rel)
    assert err.value.code == "PLAN_MISSING"
    assert "inside the repository" in str(err.value) or "outside the repository" in str(err.value)


def test_load_plan_refuses_a_link_that_leaves_the_repository(tmp_path):
    import os

    repo = tmp_path / "repo"
    clean_plan(repo)
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "p.md").write_text((repo / PLAN_REL).read_text(encoding="utf-8"), encoding="utf-8")
    try:
        os.symlink(outside, repo / "docs" / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("this OS refuses to create a symlink")
        import subprocess

        run = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(repo / "docs" / "linked"), str(outside)],
            capture_output=True,
            text=True,
        )
        if run.returncode != 0:
            pytest.skip("cannot create a junction here")
    with pytest.raises(EngError, match="outside the repository"):
        P.load_plan(repo, "docs/linked/p.md")
    assert P.load_plan(repo, PLAN_REL).path == PLAN_REL


# ---- refresh_plan writes ledger text into a tracked file: it is data -----------------------------------------------------


def _outside_generated(text: str) -> str:
    keep, skip = [], False
    for line in text.split("\n"):
        if line.startswith("## "):
            skip = line.strip() in ("## Work items", "## Latest evidence")
        if not skip:
            keep.append(line)
    return "\n".join(keep)


def test_refresh_plan_neutralises_withholds_and_touches_nothing_else(tmp_path):
    plan = clean_plan(tmp_path)
    original = P.render_plan(plan)
    token = "ghp_" + "a1B2c3D4e5F6" * 3
    rows = [
        {"id": "W1", "state": "active", "parent": "",
         "objective": "ship `src/feature.py` | R1 [x](docs/none.md)\nand <!-- /eng:evidence -->",
         "next_action": "add `src/new.py`, then R2 | R10"},
        {"id": "W2", "state": "active", "parent": "", "objective": f"use {token}",
         "next_action": "edit C:\\Users\\bob\\proj\\x.py"},
        {"id": "W3", "state": "active", "parent": "", "objective": "see /home/bob/notes",
         "next_action": "plain words"},
    ]  # fmt: skip
    lines = [
        "Generated.",
        "- W1 (active) covers R1: 1 of 1; https://github.com/a/b/pull/9",
        f"- {token}",
    ]
    out = P.refresh_plan(plan, rows, lines)
    assert out.withheld == 4
    text = P.render_plan(out)
    reparsed = P.parse_plan(text, PLAN_REL)
    by = {w["id"]: w for w in reparsed.work_items}
    assert [by[k]["objective"] for k in ("W2", "W3")] == [P.WITHHELD, P.WITHHELD]
    assert by["W2"]["next_action"] == P.WITHHELD and by["W3"]["next_action"] == "plain words"
    w1 = by["W1"]
    assert "`" not in w1["objective"] + w1["next_action"]
    assert "](" not in w1["objective"] and "<!--" not in w1["objective"]
    real = {r.id for r in plan.requirements}
    assert real and not real & set(
        P._ID_TOKEN.findall(w1["objective"] + " " + w1["next_action"])
    )  # no requirement ID of this plan to read (R10 is not one: it stays)
    assert "ghp_" not in text and "Users" not in text and "/home/" not in text
    assert (
        "covers R1: 1 of 1; https://github.com/a/b/pull/9" in text
    )  # the evidence line names its requirements
    assert (
        P.check_plan(tmp_path, reparsed, known_ids=["D1", "D2", "R1", "R2"], brief_bytes=BRIEF)
        == []
    )
    assert _outside_generated(text) == _outside_generated(original)
    assert P.render_plan(P.refresh_plan(reparsed, rows, lines)) == text  # idempotent


def test_refresh_plan_changes_only_the_requirement_ids_of_this_plan(tmp_path):
    """R2-FD-4: EC2, UTF8, SHA256, S3 and a work ID such as W12 are ordinary words and stay as the ledger wrote them."""
    plan = clean_plan(tmp_path)
    rows = [
        {"id": "W12", "state": "active", "parent": "", "objective": "ship UTF8 and SHA256 to S3, covers R1",
         "next_action": "deploy to EC2 after W12 merges; R2 follows"},
    ]  # fmt: skip
    out = P.refresh_plan(plan, rows, [])
    (row,) = out.work_items
    assert row["objective"] == "ship UTF8 and SHA256 to S3, covers R-1"
    assert row["next_action"] == "deploy to EC2 after W12 merges; R-2 follows"
    assert P.generated_text("D1 and R1 and X9", ids={"R1"}) == ("D1 and R-1 and X9", False)
    assert P.generated_text("R1") == ("R1", False)  # no ID given: nothing is rewritten
