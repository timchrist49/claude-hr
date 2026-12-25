"""Oversight (V9-GOV, R8): the triggers for an independent check, the deterministic comparison that comes before any model
call, the bounded review packet; the per-role model report and the ordering of qualification runs; and the pagination
fixture of the live qualification run (ported from v8 eval/fixture).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claude_hr.eng import models as M
from claude_hr.eng.model import BLOCKER_CODES
from claude_hr.eng.oversight import (
    REVIEW_CODES,
    Trigger,
    deterministic_review,
    review_packet,
    triggers,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "eng" / "pagination"


# ---- triggers -----------------------------------------------------------------------------------------------------------
def names(found: list[Trigger]) -> list[tuple[str, str, str]]:
    return [(t.name, t.role, t.severity) for t in found]


@pytest.mark.parametrize(
    "facts, expected",
    [
        ({}, []),
        (None, []),
        ({"milestone": ""}, []),
        ({"milestone": "finish"}, [("milestone", "hr-engineering:reviewer", "review")]),
        ({"milestone": "pr-ready"}, [("milestone", "hr-engineering:reviewer", "review")]),
        ({"milestone": "plan-revised"}, [("milestone", "hr-engineering:reviewer", "review")]),
        (
            {"conflicting_evidence": True},
            [("conflicting-evidence", "hr-engineering:reviewer", "block")],
        ),
        ({"failed_hypotheses": 1}, []),
        ({"failed_hypotheses": 2}, [("failed-hypotheses", "hr-engineering:architect", "review")]),
        (
            {"check_definition_changed": True},
            [("check-definition-changed", "hr-engineering:reviewer", "block")],
        ),
        ({"plan_revisions": 2}, []),
        ({"plan_revisions": 3}, [("scope-change", "hr-engineering:plan-reviewer", "review")]),
        # a quarter of the IDs changed in one revision: plan review, and the analyst because requirements changed
        (
            {"requirements_changed": 2, "requirements_total": 8},
            [
                ("scope-change", "hr-engineering:plan-reviewer", "review"),
                ("plan-review-due", "hr-engineering:plan-reviewer", "review"),
                ("requirements-intake", "hr-engineering:requirements-analyst", "info"),
            ],
        ),
        # less than a quarter: no scope-change review, but a plan of 3 or more requirements is due for the plan reviewer
        # (plan-review-due) and the analyst still looks at a change since the last review
        (
            {"requirements_changed": 1, "requirements_total": 8},
            [
                ("plan-review-due", "hr-engineering:plan-reviewer", "review"),
                ("requirements-intake", "hr-engineering:requirements-analyst", "info"),
            ],
        ),
        ({"new_deliverables": 2}, []),
        (
            {"new_deliverables": 3},
            [("requirements-intake", "hr-engineering:requirements-analyst", "info")],
        ),
    ],
)
def test_triggers_table(facts, expected):
    assert names(triggers(facts)) == expected


def test_trigger_reasons_are_specific():
    found = {
        t.name: t
        for t in triggers(
            {
                "milestone": "finish",
                "requirements_changed": 3,
                "requirements_total": 10,
                "plan_revisions": 4,
                "failed_hypotheses": 2,
            }
        )
    }
    assert "material milestone finish" in found["milestone"].reason
    assert "3 of 10 requirement IDs changed (30%)" in found["scope-change"].reason
    assert "the plan has 4 revisions" in found["scope-change"].reason
    assert "2 failed hypotheses" in found["failed-hypotheses"].reason
    assert "3 requirement IDs changed since the last review" in found["requirements-intake"].reason


def test_triggers_a_typo_milestone_is_still_material_and_strings_are_read():
    found = triggers(
        {"milestone": "finsh", "conflicting_evidence": "yes", "failed_hypotheses": "3"}
    )
    assert names(found)[0] == ("milestone", "hr-engineering:reviewer", "review")
    assert "unknown, treated as material" in found[0].reason
    assert "conflicting-evidence" in [t.name for t in found]
    # a count given as text is not a count: no architect on garbage
    assert "failed-hypotheses" not in [t.name for t in found]
    assert triggers({"conflicting_evidence": "no", "failed_hypotheses": -4}) == []


def test_triggers_accept_an_object_with_attributes():
    class Facts:
        milestone = "pr-ready"
        check_definition_changed = True

    assert [t.name for t in triggers(Facts())] == ["milestone", "check-definition-changed"]


# ---- deterministic_review -----------------------------------------------------------------------------------------------
def clean_facts() -> dict:
    """A plan, a change and evidence that agree."""
    return {
        "objective": "Paginate the listing API",
        "plan": "docs/plans/2026-12-01-pages.md",
        "work": "W-7",
        "requirements": [
            {
                "id": "R1",
                "text": "Return one 1-based page",
                "disposition": "done",
                "acceptance": "check_pagination passes",
                "evidence": "C1 passed",
                "files": ["src/pagination.py", "tests/"],
            },
            {
                "id": "R2",
                "text": "Reject a page size of zero",
                "disposition": "in-progress",
                "acceptance": "ValueError for size 0",
                "evidence": "",
                "files": ["src/validate*.py"],
            },
            {
                "id": "R0",
                "text": "Old wording",
                "disposition": "superseded",
                "acceptance": "",
                "files": [],
            },
        ],
        "criteria": [{"key": "C1", "req": "R1"}, {"key": "C2", "req": "R2"}],
        "changed_files": [
            "src/pagination.py",
            "tests/test_pagination.py",
            "src\\validate_size.py",
            "docs/handoff/state.json",
        ],
        "checks": [
            {
                "criterion": "C1",
                "name": "",
                "kind": "acceptance",
                "outcome": "passed",
                "current": True,
            },
            {
                "criterion": "C2",
                "name": "",
                "kind": "acceptance",
                "outcome": "failed",
                "current": True,
            },
            {
                "criterion": "C2",
                "name": "",
                "kind": "acceptance",
                "outcome": "passed",
                "current": False,
            },
            {"criterion": "", "name": "unit", "kind": "test", "outcome": "passed", "current": True},
        ],
        "remaining": ["R2: reject a size of zero"],
        "next_action": "make C2 pass",
    }


def codes(found) -> list[str]:
    return [b.code for b in found]


def only(found, code: str):
    hits = [b for b in found if b.code == code]
    assert len(hits) == 1, codes(found)
    return hits[0]


def test_clean_case_has_no_findings():
    # the failed C2 record is superseded by the later (stale) pass of the same criterion, so it hides nothing
    assert deterministic_review(clean_facts()) == []


def test_every_code_is_known_and_every_finding_has_a_next_action():
    facts = clean_facts()
    facts["requirements"][1]["acceptance"] = "TBD"
    facts["next_action"] = ""
    facts["changed_files"].append("src/unrelated.py")
    found = deterministic_review(facts)
    assert found
    for blocker in found:
        assert blocker.code in REVIEW_CODES or blocker.code in BLOCKER_CODES
        assert blocker.next_action and blocker.detail and blocker.subject
    assert not REVIEW_CODES & BLOCKER_CODES


def test_changed_file_claimed_by_no_requirement():
    facts = clean_facts()
    facts["changed_files"] += [
        "./src/extra.py",
        "src/extra.py",
        "docs/plans/2026-12-01-pages.md",
        "build/out.bin",
    ]
    facts["ignore"] = ["build/**"]
    finding = only(deterministic_review(facts), "REVIEW_UNCLAIMED_FILES")
    assert finding.subject == "src/extra.py"
    assert "1 changed file(s) are claimed by no requirement: src/extra.py" in finding.detail
    assert "eng sync discover W-7" in finding.next_action


def test_files_of_a_superseded_requirement_claim_nothing():
    facts = clean_facts()
    facts["requirements"][2]["files"] = ["src/legacy.py"]
    facts["changed_files"].append("src/legacy.py")
    assert only(deterministic_review(facts), "REVIEW_UNCLAIMED_FILES").subject == "src/legacy.py"


def test_requirement_done_without_a_current_passing_check():
    facts = clean_facts()
    facts["checks"][0]["current"] = False  # C1 passed once, but the tree moved on
    finding = only(deterministic_review(facts), "REVIEW_DONE_WITHOUT_EVIDENCE")
    assert finding.subject == "R1"
    assert "R1 is marked done but it has no current passing check (C1: stale)" in finding.detail
    assert (
        "eng plan set docs/plans/2026-12-01-pages.md R1 --disposition in-progress"
        in finding.next_action
    )


def test_requirement_done_with_nothing_linked():
    facts = clean_facts()
    facts["criteria"] = [{"key": "C2", "req": "R2"}]
    finding = only(deterministic_review(facts), "REVIEW_DONE_WITHOUT_EVIDENCE")
    assert "no criterion or check is linked to it" in finding.detail
    assert "eng check record W-7 CRITERION" in finding.next_action


def test_passing_evidence_for_a_requirement_not_done():
    facts = clean_facts()
    facts["checks"] = [c for c in facts["checks"] if c["outcome"] != "failed"]
    facts["checks"][1]["current"] = True  # C2 now passes on the current tree
    finding = only(deterministic_review(facts), "REVIEW_EVIDENCE_NOT_DONE")
    assert finding.subject == "R2"
    assert "the plan still says in-progress" in finding.detail
    assert "--disposition done" in finding.next_action


def test_requirement_without_acceptance():
    facts = clean_facts()
    facts["requirements"][1]["acceptance"] = " n/a "
    finding = only(deterministic_review(facts), "PLAN_UNMAPPED")
    assert finding.subject == "R2" and "R2 has no acceptance" in finding.detail
    assert "eng plan check" in finding.next_action


def test_failed_required_check_hidden_behind_a_green_one():
    facts = clean_facts()
    facts["checks"].append(
        {"criterion": "", "name": "lint", "kind": "lint", "outcome": "failed", "current": True}
    )
    finding = only(deterministic_review(facts), "REVIEW_FAILED_HIDDEN")
    assert finding.subject == "lint"
    assert "lint (lint) ended failed while" in finding.detail
    assert "eng check run --only lint" in finding.next_action
    # an optional check the caller marks as not required is not a hidden failure
    facts["checks"][-1]["required"] = False
    assert "REVIEW_FAILED_HIDDEN" not in codes(deterministic_review(facts))


def test_a_failure_with_nothing_green_is_not_hidden():
    facts = clean_facts()
    facts["checks"] = [
        {"criterion": "C1", "name": "", "kind": "acceptance", "outcome": "timeout", "current": True}
    ]
    assert "REVIEW_FAILED_HIDDEN" not in codes(deterministic_review(facts))


def test_latest_record_of_a_check_wins():
    facts = clean_facts()
    facts["checks"] = [
        {"criterion": "", "name": "unit", "kind": "test", "outcome": "failed", "current": True},
        {"criterion": "C1", "name": "", "kind": "acceptance", "outcome": "passed", "current": True},
        {"criterion": "", "name": "unit", "kind": "test", "outcome": "passed", "current": True},
    ]
    assert "REVIEW_FAILED_HIDDEN" not in codes(deterministic_review(facts))


def test_open_work_with_no_next_action():
    facts = clean_facts()
    facts["next_action"] = "   "
    finding = only(deterministic_review(facts), "REVIEW_NO_NEXT_ACTION")
    assert "1 remaining item(s)" in finding.detail
    assert "eng work next W-7" in finding.next_action
    # open requirements alone are open work too
    facts["remaining"] = []
    assert (
        "1 requirement(s) not done"
        in only(deterministic_review(facts), "REVIEW_NO_NEXT_ACTION").detail
    )


def test_objective_with_no_live_requirement():
    facts = clean_facts()
    facts["requirements"] = [facts["requirements"][2]]  # only a superseded one is left
    facts["criteria"] = []
    finding = only(deterministic_review(facts), "REVIEW_NO_REQUIREMENT")
    assert "Paginate the listing API" in finding.detail
    assert "eng plan revise docs/plans/2026-12-01-pages.md" in finding.next_action


def test_findings_come_in_a_fixed_order():
    facts = clean_facts()
    facts["changed_files"].append("src/stray.py")
    facts["checks"][0]["current"] = False
    facts["requirements"][1]["acceptance"] = ""
    facts["checks"].append(
        {"criterion": "", "name": "lint", "kind": "lint", "outcome": "failed", "current": True}
    )
    facts["next_action"] = ""
    assert codes(deterministic_review(facts)) == [
        "REVIEW_UNCLAIMED_FILES",
        "REVIEW_DONE_WITHOUT_EVIDENCE",
        "PLAN_UNMAPPED",
        "REVIEW_FAILED_HIDDEN",  # lint only: C2's failure is superseded by its later (stale) pass
        "REVIEW_NO_NEXT_ACTION",
    ]


def test_unsafe_plan_path_is_never_pasted_into_a_command():
    facts = clean_facts()
    facts["plan"] = "docs/plans/x.md; rm -rf /"
    facts["work"] = "W 7"
    facts["checks"][0]["current"] = False
    facts["changed_files"].append("src/stray.py")
    found = deterministic_review(facts)
    done = only(found, "REVIEW_DONE_WITHOUT_EVIDENCE")
    assert "rm -rf" not in done.next_action and "eng plan set PLAN R1" in done.next_action
    assert 'discover "W 7"' in only(found, "REVIEW_UNCLAIMED_FILES").next_action


def test_garbage_facts_do_not_raise():
    for facts in (
        None,
        {},
        {"requirements": "R1", "checks": 7, "changed_files": None},
        {"requirements": [None, {}, 3]},
    ):
        assert isinstance(deterministic_review(facts), list)
    assert deterministic_review({}) == []


# ---- review_packet ------------------------------------------------------------------------------------------------------
def test_packet_order_and_contents():
    facts = clean_facts()
    facts["changed_files"].append("src/stray.py")
    text = review_packet(facts)
    assert text.splitlines()[0].startswith("Project data read from the repository")
    order = [
        "## Deterministic findings (1)",
        "## Objective",
        "## Requirements (3)",
        "## Changed files (names only) (5)",
        "## Evidence (3)",
        "## Remaining work",
    ]
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions)
    assert "REVIEW_UNCLAIMED_FILES src/stray.py" in text
    assert "R1 [done] Return one 1-based page | evidence: C1 passed" in text
    assert "R2 [in-progress]" in text and "evidence: none" in text
    assert "src/validate_size.py" in text  # a Windows separator is shown as a forward slash
    assert "C2 (R2) | acceptance | passed | not current" in text
    assert "unit | test | passed | current" in text
    assert "Next action: make C2 pass" in text


def test_packet_carries_names_not_contents(tmp_path):
    secret = tmp_path / "src" / "config.py"
    secret.parent.mkdir()
    secret.write_text("API_KEY = 'do-not-ship'\n", encoding="utf-8")
    facts = clean_facts()
    # the repository-relative name, as the callers pass it: a name is clipped at 120 characters, and an absolute path under the temporary
    # folder of macOS (/private/var/folders/...) is longer than that, which cut the file name off
    facts["changed_files"] = [secret.relative_to(tmp_path).as_posix()]
    text = review_packet(facts)
    assert "src/config.py" in text and "do-not-ship" not in text


def test_packet_is_bounded_and_keeps_the_findings_first():
    facts = clean_facts()
    facts["changed_files"] = [f"src/generated/module_{i:04}.py" for i in range(600)]
    facts["requirements"] += [
        {
            "id": f"R{i}",
            "text": "x" * 300,
            "disposition": "open",
            "acceptance": "a",
            "files": ["src/a.py"],
        }
        for i in range(10, 200)
    ]
    facts["remaining"] = ["more work " * 40] * 50
    for limit in (6000, 2500, 900):
        text = review_packet(facts, limit_chars=limit)
        assert len(text) <= limit, limit
        assert "## Deterministic findings" in text
        assert "REVIEW_UNCLAIMED_FILES" in text
    full = review_packet(facts, limit_chars=6000)
    assert re.search(r"\.\.\. \+\d+ more", full)
    assert "## Evidence" in full and "## Remaining work" in full
    assert len(review_packet(facts, limit_chars=40)) <= 40
    assert review_packet(facts, limit_chars=0) == ""


def test_packet_strips_control_characters():
    facts = clean_facts()
    facts["objective"] = "Paginate\x1b[31m the\r\nAPI\x00"
    text = review_packet(facts)
    assert "\x1b" not in text and "\x00" not in text and "\r" not in text
    assert "Paginate [31m the API" in text


def test_packet_of_nothing():
    text = review_packet({})
    assert "## Deterministic findings (0)" in text
    assert text.count("none") >= 4


# ---- model reports and qualification runs (models.summarize, summarize_qualification) ------------------------------
def test_summarize_per_role():
    rows = M.summarize(
        [
            M.Observation(
                requested="opus",
                resolved="claude-opus-5-5",
                input_tokens=5,
                output_tokens=1,
                role="reviewer",
            ),
            {
                "role": "reviewer",
                "requested": "opus",
                "resolved": "claude-opus-4-1",
                "output_tokens": 2,
            },
            M.Observation(requested="haiku", role="scout"),
            M.Observation(requested="opus", resolved="claude-opus-5-5", role="architect"),
            {"role": "mystery", "resolved": "claude-haiku-4-5"},
        ],
        pins={"opus": "claude-opus-5-5"},
        fallback={"fable": "opus"},
    )
    by_role = {row["role"]: row for row in rows}
    assert [row["role"] for row in rows] == ["scout", "reviewer", "architect", "mystery"]
    reviewer = by_role["reviewer"]
    assert (
        reviewer["runs"] == 2 and reviewer["output_tokens"] == 3 and reviewer["input_tokens"] == 5
    )
    assert reviewer["resolved"] == {"claude-opus-4-1": 1, "claude-opus-5-5": 1}
    assert reviewer["pin_mismatch"] is True and reviewer["family_mismatch"] is False
    assert by_role["scout"]["unverified"] is True
    # the architect on the approved fallback is inside its family
    assert by_role["architect"]["family_mismatch"] is False


def test_summarize_flags_a_role_on_another_family():
    rows = M.summarize([M.Observation(role="scout", resolved="claude-opus-5-5")])
    assert rows[0]["family_mismatch"] is True


def test_qualification_ordering_correctness_first():
    rows = M.summarize_qualification(
        [
            {
                "label": "cheap-wrong",
                "task": "page",
                "arm": "pilot",
                "correct": False,
                "input_tokens": 1,
            },
            {
                "label": "slow",
                "task": "page",
                "arm": "baseline",
                "correct": True,
                "input_tokens": 50,
                "elapsed_s": 90,
            },
            {
                "label": "fast",
                "task": "page",
                "arm": "pilot",
                "correct": True,
                "input_tokens": 50,
                "elapsed_s": 10,
            },
            {
                "label": "lean",
                "task": "page",
                "arm": "baseline",
                "correct": True,
                "input_tokens": 20,
            },
            M.QualificationRecord(
                label="cache", task="page", correct=True, input_tokens=20, cache_read=500
            ),
            {"label": "other", "task": "review", "correct": True, "credits": "free"},
        ]
    )
    page = [row["label"] for row in rows if row["task"] == "page"]
    assert page == ["lean", "cache", "fast", "slow", "cheap-wrong"]
    assert [row["rank"] for row in rows if row["task"] == "page"] == [1, 2, 3, 4, 5]
    wrong = next(row for row in rows if row["label"] == "cheap-wrong")
    assert any("not correct" in c for c in wrong["caveats"])
    other = next(row for row in rows if row["label"] == "other")
    assert other["credits"] == 0.0 and any("one pilot run" in c for c in other["caveats"])


def test_qualification_ties_go_to_retries_then_time_then_credits():
    base = {"task": "t", "correct": True, "input_tokens": 10, "output_tokens": 10}
    rows = M.summarize_qualification(
        [
            {**base, "label": "credits", "credits": 2.0},
            {**base, "label": "retries", "retries": 1},
            {**base, "label": "time", "elapsed_s": 5},
            {**base, "label": "best"},
        ]
    )
    assert [row["label"] for row in rows] == ["best", "credits", "time", "retries"]


def test_qualification_procedure_is_shipped_and_honest():
    text = M.qualification_text()
    assert "What only a live worker can show" in text
    assert "test_full_final_page" in text
    assert "unknown-upstream" in text and "OmniRoute stays Planned" in text
    assert "claudehr" + "-omni" not in text


# ---- the pagination fixture of the live run (v8 eval/fixture) -----------------------------------------------------------
def run_acceptance(folder: Path) -> dict[str, str]:
    """Each test of check_pagination.py and its verdict (ok, FAIL, ERROR), run the way the procedure says."""
    run = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "unittest",
            "discover",
            "-s",
            str(folder),
            "-p",
            "check_*.py",
            "-v",
        ],
        cwd=str(folder),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    verdicts = dict(
        re.findall(r"^(test_\w+) \(.*?\) \.\.\. (ok|FAIL|ERROR)", run.stderr, flags=re.M)
    )
    assert verdicts, run.stderr
    return verdicts


def stage(tmp_path: Path, name: str, implementation: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    shutil.copyfile(FIXTURE / "check_pagination.py", folder / "check_pagination.py")
    shutil.copyfile(FIXTURE / implementation, folder / "pagination.py")
    return folder


def test_pagination_baseline_fails_only_the_full_final_page(tmp_path):
    verdicts = run_acceptance(stage(tmp_path, "baseline repo", "pagination.py"))
    assert len(verdicts) == 5
    assert {name for name, verdict in verdicts.items() if verdict != "ok"} == {
        "test_full_final_page"
    }


def test_pagination_reference_fix_passes_all_five(tmp_path):
    verdicts = run_acceptance(stage(tmp_path, "pilot repo", "reference_pagination.py"))
    assert verdicts == dict.fromkeys(
        [
            "test_empty_range",
            "test_full_final_page",
            "test_another_item_remains",
            "test_partial_and_past_end",
            "test_invalid_arguments",
        ],
        "ok",
    )


def test_pagination_fixture_matches_the_procedure():
    from claude_hr.eng.models import qualification_text

    text = qualification_text()
    for name in ("pagination.py", "check_pagination.py"):
        body = (FIXTURE / name).read_text(encoding="utf-8").strip()
        assert body in text, f"{name} in qualification.md differs from the fixture"
