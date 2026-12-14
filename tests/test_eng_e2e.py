"""The v9 end-to-end release exercise as tests: one test per step of the owner's exercise
(docs/plans/briefs/2026-12-12-v9-build-plan.md, "End-to-end release exercise"), one per negative control, the three
user-visible numbers, the transcript and determinism.

The exercise itself is tests/v9_exercise.py (run once per module: it takes minutes on Windows); every observation it
makes is in its ExerciseResult. It sandboxes every user location into its own work folder by itself, so it is safe even
though a module-scoped fixture is set up before the autouse per-test sandbox of conftest.py.

Every observation must hold: test_every_observation_of_the_exercise_holds lists the ones that do not. (The first run of
this exercise found three product bugs, all fixed since: a stale handoff pinned the old plan, the resume brief did not show
the issue, the pull request, the CI state or the decisions, and a plain revision was shown as an invalidated check.)
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import v9_exercise as X


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    work = tmp_path_factory.mktemp("v9e2e") / "w"
    res = X.run(work, say=lambda line: None)
    copy = tmp_path_factory.getbasetemp() / "v9-exercise-transcript.txt"
    shutil.copyfile(work / "transcript.txt", copy)
    print(f"\nv9 exercise transcript: {copy}")
    return res


def unexpected(res, step: str, prefix: str = "") -> list[str]:
    """Failed observations of `step` that no known product bug explains."""
    return [
        f"{o.label}: {o.evidence}"
        for o in res.failed(step)
        if not o.bug and o.label.startswith(prefix)
    ]


def labels(res, step: str) -> list[str]:
    return [o.label for o in res.observations if o.step == step]


def test_step1_adopt_enroll_plan_tidy_and_a_fresh_clone(result):
    assert unexpected(result, "Step 1") == []
    assert ("PLAN_DELIVERABLE_MISSING", "D3") in [
        tuple(c) for c in result.facts["plan_check_codes"]
    ]
    assert result.facts["reach_path"][1:] == ["docs/handoff/CURRENT.md", result.facts["plan"]]
    assert len(labels(result, "Step 1")) >= 14


def test_step2_hotfix_and_a_fresh_session(result):
    assert unexpected(result, "Step 2") == []
    brief = result.facts["brief_step2"]
    for needle in (X.OBJECTIVE, "D1 D2 D3", X.CHILD, "Invalidated: C1", "check record G1 C1 --"):
        assert needle in brief


def test_step3_the_broken_build_blocks_completion(result):
    assert unexpected(result, "Step 3") == []
    found = {tuple(c) for c in result.facts["finish_broken_codes"]}
    assert {("RECIPE_CHECK_FAILED", "build"), ("RECIPE_CHECK_NOT_RUN", "smoke")} <= found
    assert result.facts["failing_outcomes"]["unit"] == "passed"
    assert any(c == "RECIPE_CHECK_STALE" for c, _ in result.facts["finish_stale_codes"])


def test_step4_synchronize_and_a_clean_second_clone(result):
    assert unexpected(result, "Step 4") == []
    issues, prs, creates, _updates = result.facts["sync_first"]
    assert (issues, prs, creates) == (2, 1, 3)
    assert result.facts["ci_state"] == "success"


def test_step5_learning_isolation_and_governance(result):
    assert unexpected(result, "Step 5") == []
    assert 1 <= result.facts["search_hits"] <= 3 and result.facts["search_chars"] <= 1500
    assert result.facts["shared_visible"] == 1


@pytest.mark.parametrize(
    ("prefix", "fact", "code"),
    [
        ("N1", "control_definition", "CHECK_DEFINITION_CHANGED"),
        ("N2", "control_untrusted", "RECIPE_UNTRUSTED"),
        ("N3", "control_skipped", "RECIPE_CHECK_SKIPPED"),
    ],
    ids=["deleted-build-check", "untrusted-recipe", "skipped-build"],
)
def test_negative_control(result, prefix, fact, code):
    assert any(o.label.startswith(prefix) for o in result.observations)
    assert unexpected(result, "Controls", prefix) == []
    assert code in {c for c, _ in result.facts[fact]}


def test_the_three_user_visible_numbers(result):
    chars = result.facts["session_start_chars"]
    latency = result.facts["session_start_latency_s"]
    decision = result.facts["stop_decision"]
    print(f"\nSessionStart: {chars} characters in {latency} s; Stop decision: {decision}")
    assert 0 < chars <= 2400
    assert 0 < latency < 30
    assert decision == "block"


def test_the_transcript_is_written_and_reads_like_a_story(result):
    text = (Path(result.workdir) / "transcript.txt").read_text(encoding="utf-8")
    for step in ("Step 1", "Step 2", "Step 3", "Step 4", "Step 5", "Controls", "Result"):
        assert f"=== {step}" in text
    assert "$ claude-hr-ctl eng work finish G1" in text and "[OK    ]" in text
    assert text.count("[OK    ]") + text.count("[FAILED]") == len(result.observations)
    assert result.not_exercised  # what this offline exercise cannot prove is said, not omitted


def signature(res) -> dict:
    facts = res.facts
    keys = sorted(k for k in facts if k.endswith("_codes") or k.startswith("control_"))
    return {
        "observations": [(o.step, o.label, o.ok) for o in res.observations],
        "codes": {k: [tuple(c) for c in facts[k]] for k in keys},
        "ids": (facts["lesson"], tuple(facts["links"]), facts["sync_first"], facts["queued"]),
        "plan": facts["plan"].rsplit("-", 1)[-1],
    }


def test_two_runs_give_the_same_blocker_codes_and_ids(result, tmp_path):
    again = X.run(tmp_path / "w2", say=lambda line: None)
    first, second = signature(result), signature(again)
    differ = {k: (first[k], second[k]) for k in first if first[k] != second[k]}
    assert not differ, differ  # says which part of the signature differs, and how


def test_every_observation_of_the_exercise_holds(result):
    failed = [f"[{o.step}] {o.label}: {o.evidence}" for o in result.failed()]
    assert failed == []
    assert result.ok
