"""Completion truth and plan evidence (work package D of 0.7.1): a plan marked done cannot hide open requirements, a
requirement no criterion names blocks the owning root item, a build that nothing checks is reported, a root item finished
with no recipe says so, deterministic review findings block after a material plan change, the plan's Work items and Latest
evidence are generated from the ledger (links, never CI), evidence records the authoritative plan's revision, a stale
handoff is flagged, failed hypotheses travel in state.json, and the repository's brief copy still matches its recorded hash.
Throwaway git repositories under tmp_path; the CLI runs the way a person types it."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from eng_helpers import REPO_ROOT, commit_all, ctl, make_repo, write

from claude_hr import paths, verify
from claude_hr.eng import checks as C
from claude_hr.eng import handoff as H
from claude_hr.eng import plan as P
from claude_hr.eng import state as S
from claude_hr.eng.ledger import Ledger
from claude_hr.eng.oversight import Trigger

PY = sys.executable
IGNORE = "__pycache__/\n*.pyc\n*.log\n"
BRIEF = "Build the widget and ship its archive.\n"
BRIEF_REL = "docs/plans/briefs/widget.md"
PLAN_REL = "docs/plans/2026-12-13-widget.md"
PASS = [PY, "-B", "-c", "pass"]


def codes(blockers) -> list[tuple[str, str]]:
    return [(b.code, b.subject) for b in blockers]


@pytest.fixture
def opened():
    held: list[Ledger] = []

    def _open(root: Path) -> Ledger:
        led = Ledger.open(root, create=True)
        held.append(led)
        return led

    yield _open
    for led in held:
        led.close()


def make_plan(root: Path, *, status: str = "draft", done: tuple[str, ...] = ()) -> str:
    """The widget plan (D1, D2 -> R1, R2) saved in `root`; `done` lists the requirements already done."""
    write(root, BRIEF_REL, BRIEF)
    plan = P.new_plan(
        title="The widget",
        initiative="widget",
        owner="fixture",
        objective="Ship a widget whose archive runs",
        brief_path=BRIEF_REL,
        brief_sha256=hashlib.sha256(BRIEF.encode()).hexdigest(),
        deliverables=[("D1", "Build the widget"), ("D2", "Ship its archive")],
        date="2026-12-13",
    )
    plan = P.add_requirement(plan, P.Requirement("R1", "It builds", ["D1"], "b", "unit test"))
    plan = P.add_requirement(plan, P.Requirement("R2", "It ships", ["D2"], "b", "smoke test"))
    for rid in done:
        plan = P.set_requirement(plan, rid, disposition="done", evidence="ran")
    plan.front["status"] = status
    plan.path = PLAN_REL
    write(root, PLAN_REL, P.render_plan(plan))
    return PLAN_REL


def plain(tmp_path: Path, name: str = "plain", extra: dict[str, str] | None = None) -> Path:
    return make_repo(tmp_path / name, {"a.txt": "a\n", ".gitignore": IGNORE, **(extra or {})})


def two_criteria() -> list[dict]:
    return [{"text": "one", "req": "R1"}, {"text": "two", "req": "R2"}]


def pass_all(led: Ledger, work: str, keys=("C1", "C2")) -> None:
    for key in keys:
        assert C.record_criterion(led, work, key, PASS).outcome == "passed"


# ---- AM3: a plan marked done cannot hide open requirements ------------------------------------------------------------------
@pytest.mark.parametrize("status", ["done", "Complete"])
def test_a_plan_marked_done_with_open_requirements_is_reported(tmp_path, status):
    root = plain(tmp_path)
    rel = make_plan(root, status=status, done=("R1",))
    found = P.check_plan(root, P.load_plan(root, rel), brief_bytes=BRIEF.encode())
    assert codes(found) == [("PLAN_DONE_WITH_OPEN_REQUIREMENTS", "R2")]
    assert "eng plan set" in found[0].next_action and "in-progress" in found[0].next_action


def test_a_done_plan_with_every_requirement_closed_and_an_unfinished_plan_are_clean(tmp_path):
    root = plain(tmp_path)
    rel = make_plan(root, status="done", done=("R1", "R2"))
    assert P.check_plan(root, P.load_plan(root, rel), brief_bytes=BRIEF.encode()) == []
    root2 = plain(tmp_path, "other")
    rel = make_plan(root2, status="in-progress")
    assert P.check_plan(root2, P.load_plan(root2, rel), brief_bytes=BRIEF.encode()) == []


def test_finish_of_a_root_item_blocks_on_a_done_plan_with_open_requirements(tmp_path, opened):
    root = plain(tmp_path)
    rel = make_plan(root, status="done")
    led = opened(root)
    led.new_work("W", "x", two_criteria(), plan=rel)
    pass_all(led, "W")
    blocked = C.finish(led, "W")
    assert codes(blocked.blockers) == [("PLAN_DONE_WITH_OPEN_REQUIREMENTS", "R1 R2")]
    assert led.get("W")["state"] == "active"


# ---- A3: a requirement no criterion names ------------------------------------------------------------------------------------
def test_a_requirement_without_a_criterion_blocks_the_owning_root_item(tmp_path, opened):
    root = plain(tmp_path)
    rel = make_plan(root)
    led = opened(root)
    led.new_work("W", "x", [{"text": "one", "req": "R1"}], plan=rel)
    pass_all(led, "W", ("C1",))
    blocked = C.finish(led, "W")
    assert codes(blocked.blockers) == [("REQUIREMENT_WITHOUT_CRITERION", "R2")]
    assert (
        "--criterion" in blocked.blockers[0].next_action and "R2" in blocked.blockers[0].next_action
    )
    # a criterion on another item judges it: the requirement is then judged through that criterion
    led.new_work("OTHER", "second piece", [{"text": "two", "req": "R2"}])
    assert C.finish(led, "W").ok
    # a cancelled item judges nothing
    led.cancel("OTHER", note="not needed")
    assert codes(C.finish(led, "W").blockers) == [("REQUIREMENT_WITHOUT_CRITERION", "R2")]


def test_a_deferred_requirement_is_exempt_and_an_unlinked_item_is_not_judged_by_coverage(
    tmp_path, opened
):
    root = plain(tmp_path)
    rel = make_plan(root)
    plan = P.load_plan(root, rel)
    deferred = P.revise_plan(
        plan,
        reason="later",
        change="R2 waits",
        deferred=["R2"],
        authorized_by="owner",
        date="2026-12-14",
    )
    write(root, rel, P.render_plan(deferred))
    led = opened(root)
    led.new_work("W", "x", [{"text": "one", "req": "R1"}], plan=rel)
    pass_all(led, "W", ("C1",))
    assert C.finish(led, "W").ok
    # no explicit plan link and no enrolled project: no plan, no coverage rule
    led.new_work("U", "unlinked", ["y"])
    pass_all(led, "U", ("C1",))
    assert C.finish(led, "U").ok


def test_a_deliverable_deleted_from_the_draft_is_caught_before_and_after(tmp_path, opened):
    """The end-to-end case: R2 had no criterion (blocked), got one (finish), then its row was deleted from the draft."""
    root = plain(tmp_path)
    rel = make_plan(root)
    led = opened(root)
    led.new_work("W", "x", [{"text": "one", "req": "R1"}], plan=rel)
    pass_all(led, "W", ("C1",))
    assert codes(C.finish(led, "W").blockers) == [("REQUIREMENT_WITHOUT_CRITERION", "R2")]
    led.revise("W", two_criteria(), reason="R2 needs a check", next_step="check both")
    pass_all(led, "W")
    assert C.finish(led, "W").ok
    text = (root / rel).read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| R2 |"))
    write(root, rel, text.replace(row + "\n", ""))
    after = C.finish(led, "W")
    assert ("PLAN_DELIVERABLE_MISSING", "D2") in codes(after.blockers)
    assert after.state == "not_verified" and not after.ok


def test_plan_check_lists_requirements_without_a_criterion_as_findings(tmp_path):
    root = make_repo(tmp_path / "enrolled", {".gitignore": IGNORE, "README.md": "# x\n"})
    run = ctl("eng", "enroll", "--apply", cwd=root)
    assert run.returncode == 0, run.stderr
    commit_all(root, "enroll")
    rel = make_plan(root)
    run = ctl(
        "eng",
        "work",
        "new",
        "W",
        "--objective",
        "o",
        "--criterion",
        "one::R1::acceptance",
        "--plan",
        rel,
        cwd=root,
    )
    assert run.returncode == 0, run.stderr
    run = ctl("eng", "plan", "check", rel, "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 0 and data["ok"] is True and data["blockers"] == []
    assert [(f["code"], f["subject"]) for f in data["findings"]] == [
        ("REQUIREMENT_WITHOUT_CRITERION", "R2")
    ]
    text = ctl("eng", "plan", "check", rel, cwd=root).stdout
    assert "no blockers" in text and "finding REQUIREMENT_WITHOUT_CRITERION R2" in text


# ---- A8: a build nothing checks ------------------------------------------------------------------------------------------------
def q(text: str) -> str:
    return json.dumps(text)


def check_toml(tier: str, name: str, kind: str, **extra: object) -> str:
    lines = [
        f"[[{tier}]]",
        f"name = {q(name)}",
        f'argv = [{q(PY)}, "-c", "pass"]',
        f"kind = {q(kind)}",
    ]
    for key, value in extra.items():
        lines.append(
            f"{key} = " + (json.dumps(list(value)) if isinstance(value, list) else q(str(value)))
        )
    return "\n".join(lines) + "\n\n"


def trusted_recipe(tmp_path: Path, name: str, recipe: str) -> tuple[Path, C.RecipeState]:
    root = plain(tmp_path, name, {".claude/hr-verify.toml": recipe})
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    verify.trust(root, paths.state_dir())
    return root, C.load_recipe(root)


def test_a_build_without_produces_or_without_a_consumer_is_reported(tmp_path):
    base = check_toml("fast", "unit", "test")
    _, none = trusted_recipe(tmp_path, "bare", base + check_toml("full", "build", "build"))
    bare = C.unchecked_builds(none.recipe)
    assert codes(bare) == [("RECIPE_BUILD_NOT_CHECKED", "build")]
    assert "produces" in bare[0].next_action and 'needs = ["build"]' in bare[0].next_action
    _, half = trusted_recipe(
        tmp_path, "half", base + check_toml("full", "pack", "package", produces="{out}/x.zip")
    )
    found = C.unchecked_builds(half.recipe)
    assert codes(found) == [("RECIPE_BUILD_NOT_CHECKED", "pack")]
    assert "produces" not in found[0].next_action and 'needs = ["pack"]' in found[0].next_action


def test_a_build_with_an_artifact_and_a_smoke_check_that_needs_it_is_fine(tmp_path):
    recipe = (
        check_toml("fast", "unit", "test")
        + check_toml("full", "build", "build", produces="{out}/x.zip")
        + check_toml("full", "smoke", "smoke", needs=["build"])
    )
    _, state = trusted_recipe(tmp_path, "good", recipe)
    assert C.unchecked_builds(state.recipe) == []


def test_finish_and_doctor_report_the_unchecked_build_as_a_warning(tmp_path, opened):
    recipe = check_toml("fast", "unit", "test") + check_toml("full", "build", "build")
    root, _ = trusted_recipe(tmp_path, "warn", recipe)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    blocked = C.finish(led, "W")  # the build never ran: it blocks, and the warning explains the gap
    assert ("RECIPE_CHECK_NOT_RUN", "build") in codes(blocked.blockers)
    assert any(w.startswith("RECIPE_BUILD_NOT_CHECKED build") for w in blocked.warnings)
    enrolled = make_repo(tmp_path / "doc", {".gitignore": IGNORE, ".claude/hr-verify.toml": recipe})
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    verify.trust(enrolled, paths.state_dir())
    assert ctl("eng", "enroll", "--apply", cwd=enrolled).returncode == 0
    report = json.loads(ctl("eng", "doctor", "--json", cwd=enrolled).stdout)
    item = next(i for i in report["items"] if i["name"] == "RECIPE_BUILD_NOT_CHECKED")
    assert item["status"] == "warn" and "build" in item["detail"] and "produces" in item["detail"]
    assert report["ok"] is True  # a warning, not a failure


# ---- AM1/F11: criteria only ------------------------------------------------------------------------------------------------------
def test_a_root_item_finished_with_no_recipe_says_so_everywhere(tmp_path, opened):
    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    pass_all(led, "W", ("C1",))
    done = C.finish(led, "W")
    assert done.ok and done.notice == C.CRITERIA_ONLY_NOTICE
    assert done.to_dict()["notice"] == C.CRITERIA_ONLY_NOTICE
    assert "no trusted verification recipe covers build, test or package" in done.notice
    assert any(e["kind"] == "criteria_only" and e["note"] == done.notice for e in led.events("W"))
    st = S.export_state(led)
    assert H.NOTICE_TEXT == C.CRITERIA_ONLY_NOTICE
    current = H.render_current(st, plan=None, now_iso="2026-12-16T00:00:00Z")
    assert f"- W: {C.CRITERIA_ONLY_NOTICE}" in current
    assert C.recipe_notice(root) == C.CRITERIA_ONLY_NOTICE


def test_no_notice_with_a_recipe_for_a_hotfix_child_or_after_a_later_finish_with_one(
    tmp_path, opened
):
    root, _ = trusted_recipe(tmp_path, "with", check_toml("fast", "unit", "test"))
    assert C.recipe_notice(root) == ""
    led = opened(root)
    led.new_work("W", "x", ["y"])
    pass_all(led, "W", ("C1",))
    C.run_checks(led, "W")
    done = C.finish(led, "W")
    assert done.ok and done.notice == ""
    assert not any(e["kind"] == "criteria_only" for e in led.events("W"))
    bare = plain(tmp_path, "bare")
    led2 = opened(bare)
    led2.new_work("P", "parent", ["p"])
    led2.interrupt("P", "K", "child", ["k"], next_step="back")
    pass_all(led2, "K", ("C1",))
    child = C.finish(led2, "K")
    assert (
        child.ok and child.notice == ""
    )  # the hotfix gate of a child does not claim the whole deliverable


def test_a_lint_only_recipe_finishes_with_the_criteria_only_notice(tmp_path, opened):
    root, state = trusted_recipe(tmp_path, "lint", check_toml("fast", "style", "lint"))
    assert state.trusted and C.recipe_notice(root) == C.CRITERIA_ONLY_NOTICE
    led = opened(root)
    led.new_work("W", "x", ["y"])
    pass_all(led, "W", ("C1",))
    C.run_checks(led, "W")
    done = C.finish(led, "W")
    assert done.ok and done.notice == C.CRITERIA_ONLY_NOTICE
    assert any(e["kind"] == "criteria_only" for e in led.events("W"))


def test_the_notice_is_printed_by_work_finish(tmp_path):
    root = make_repo(tmp_path / "cli", {".gitignore": IGNORE, "README.md": "# x\n"})
    assert ctl("eng", "enroll", "--apply", cwd=root).returncode == 0
    commit_all(root, "enroll")
    assert (
        ctl("eng", "work", "new", "W", "--objective", "o", "--criterion", "it", cwd=root).returncode
        == 0
    )
    assert (
        ctl("eng", "check", "record", "W", "C1", "--", PY, "-B", "-c", "pass", cwd=root).returncode
        == 0
    )
    run = ctl("eng", "work", "finish", "W", cwd=root)
    assert run.returncode == 0 and f"notice: {C.CRITERIA_ONLY_NOTICE}" in run.stdout, run.stdout


# ---- A13: deterministic findings after a material plan change ------------------------------------------------------------
def test_review_findings_block_only_when_the_plan_changed_materially():
    from claude_hr.eng.model import Blocker

    findings = [
        Blocker("REVIEW_EVIDENCE_NOT_DONE", "R1", "d", "a"),
        Blocker("REVIEW_NO_NEXT_ACTION", "next_action", "d", "a"),
        Blocker("REVIEW_UNCLAIMED_FILES", "f", "d", "a"),
        Blocker("REVIEW_FAILED_HIDDEN", "x", "d", "a"),  # a trigger's business, never decided here
    ]
    scope = Trigger("scope-change", "r", "hr-engineering:plan-reviewer", "review")
    milestone = Trigger("milestone", "r", "hr-engineering:reviewer", "review")
    # the unclaimed-files finding can never fire on the finish path (no requirement lists files): advice, never a blocker
    blocking, advice = C.review_findings(findings, [scope])
    assert [b.code for b in blocking] == ["REVIEW_EVIDENCE_NOT_DONE", "REVIEW_NO_NEXT_ACTION"]
    assert len(advice) == 1 and advice[0].startswith("REVIEW_UNCLAIMED_FILES")
    blocking, advice = C.review_findings(findings, [milestone])
    assert blocking == [] and len(advice) == 3 and advice[0].startswith("REVIEW_EVIDENCE_NOT_DONE")
    assert C.review_findings([], None) == ([], [])
    # the caller's own decision (eng work finish: revisions since the last review or the first check) wins over `due`
    assert C.review_findings(findings, [scope], False)[0] == []
    assert len(C.review_findings(findings, [], True)[0]) == 2


def test_review_baseline_is_the_revision_of_the_last_plan_review_and_ignores_self_approval(
    tmp_path, opened
):
    root = plain(tmp_path)
    rel = make_plan(root)
    led = opened(root)
    led.new_work("W", "x", ["y"], plan=rel)
    assert C.review_baseline(led, "W") == 0
    led.event(
        "W", "review", "m", {"subject": "milestone", "verdict": "approved", "plan_revision": 5}
    )
    led.event(
        "W", "review", "s", {"subject": "plan", "verdict": C.SELF_APPROVED, "plan_revision": 6}
    )
    assert C.review_baseline(led, "W") == 0  # another subject; a claimed approval
    led.event("W", "review", "p", {"subject": "plan", "verdict": "approved", "plan_revision": 3})
    assert C.review_baseline(led, "W") == 3
    led.event(
        "W", "review", "p", {"subject": "plan", "verdict": "changes-requested", "plan_revision": 4}
    )
    # a review that does not approve moves nothing, and it cancels the approval it follows (R2-FD-2)
    assert C.review_baseline(led, "W") == 0
    led.event("W", "review", "p", {"subject": "plan", "verdict": "approved", "plan_revision": 3})
    assert C.review_baseline(led, "W") == 3
    led.event(
        "W", "review", "old", {"subject": "plan", "verdict": "approved"}
    )  # recorded before 0.7.1
    assert C.review_baseline(led, "W") > 1000
    C.record_review(led, "W", subject="plan", reviewer="r", verdict="approved", top=root)
    assert led.events("W", 1)[0]["data"]["plan_revision"] == P.load_plan(root, rel).revision >= 1


def _cli_widget(tmp_path: Path, name: str, revisions: int, link: bool = True) -> tuple[Path, str]:
    root = make_repo(tmp_path / name, {".gitignore": IGNORE, "README.md": "# x\n"})
    assert ctl("eng", "enroll", "--apply", cwd=root).returncode == 0
    write(root, BRIEF_REL, BRIEF)
    run = ctl(
        "eng", "plan", "new", "--initiative", "widget", "--title", "W", "--objective", "ship",
        "--brief", BRIEF_REL, "--deliverable", "D1::the widget", "--json", cwd=root,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    rel = json.loads(run.stdout)["path"]
    text = (root / rel).read_text(encoding="utf-8")
    header = "|---|---|---|---|---|---|---|\n"
    at = text.index(header) + len(header)
    row = "| R1 | the widget works | D1 | dev | the unit test | open | |\n"
    write(root, rel, text[:at] + row + text[at:])
    for n in range(2, revisions + 1):
        add = ["--add", "R1"] if n == 2 else []
        run = ctl(
            "eng", "plan", "revise", rel, "--reason", f"r{n}", "--change", f"c{n}", *add, cwd=root
        )
        assert run.returncode == 0, run.stderr
    commit_all(root, "plan")
    run = ctl("eng", "work", "new", "W", "--objective", "o", *(["--plan", rel] if link else []),
              "--criterion", "it works::R1::acceptance", cwd=root)  # fmt: skip
    assert run.returncode == 0, run.stderr
    run = ctl("eng", "check", "record", "W", "C1", "--", PY, "-B", "-c", "pass", cwd=root)
    assert run.returncode == 0, run.stderr
    return root, rel


def _approve_plan(root: Path):
    """An approving plan review that counts (no reviewer was dispatched here: the person states the evidence)."""
    return ctl("eng", "review", "record", "W", "--subject", "plan", "--verdict", "approved",
               "--independent-evidence", "reviewed by the owner in the pull request", cwd=root)  # fmt: skip


def _revise_again(root: Path, rel: str, times: int) -> None:
    """`times` more plan revisions after the item ran its first check; the check is run again (the plan is part of the tree)."""
    for n in range(times):
        run = ctl(
            "eng", "plan", "revise", rel, "--reason", f"later{n}", "--change", f"l{n}", cwd=root
        )
        assert run.returncode == 0, run.stderr
    rerun = ctl("eng", "check", "record", "W", "C1", "--", PY, "-B", "-c", "pass", cwd=root)
    assert rerun.returncode == 0, rerun.stderr


def test_a_plan_that_was_revised_before_the_item_opened_does_not_block_its_finish(tmp_path):
    """The defect: a plan at revision 3 or more made the findings block every later item, for good."""
    root, rel = _cli_widget(tmp_path, "standing", revisions=3)
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 0 and data["ok"] is True, run.stdout
    assert any(w.startswith("REVIEW_EVIDENCE_NOT_DONE R1") for w in data["warnings"])


def test_two_items_sharing_a_requirement_can_finish_while_the_plan_is_unchanged(tmp_path):
    root, rel = _cli_widget(tmp_path, "split", revisions=3)
    run = ctl("eng", "work", "new", "W2", "--objective", "o2", "--plan", rel,
              "--criterion", "also R1::R1::acceptance", cwd=root)  # fmt: skip
    assert run.returncode == 0, run.stderr
    assert ctl("eng", "work", "finish", "W", cwd=root).returncode == 0


def test_after_a_material_plan_change_an_open_requirement_with_passing_evidence_blocks_finish(
    tmp_path,
):
    root, rel = _cli_widget(tmp_path, "material", revisions=1)
    _revise_again(root, rel, 2)
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    got = {(b["code"], b["subject"]) for b in json.loads(run.stdout)["blockers"]}
    assert run.returncode == 1
    assert ("REVIEW_REQUIRED", "scope-change") in got and ("REVIEW_EVIDENCE_NOT_DONE", "R1") in got
    review = _approve_plan(root)
    assert review.returncode == 0, review.stderr
    # recording the plan review answers the change: the findings are advice again (the plan reviewer saw this revision)
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 0 and data["ok"] is True, run.stdout
    assert any(w.startswith("REVIEW_EVIDENCE_NOT_DONE R1") for w in data["warnings"])


def test_a_plan_change_after_the_last_review_blocks_again_and_a_new_review_clears_it(tmp_path):
    root, rel = _cli_widget(tmp_path, "again", revisions=1)
    _revise_again(root, rel, 2)
    review = _approve_plan(root)
    assert review.returncode == 0, review.stderr
    _revise_again(root, rel, 1)  # one more revision after the review: not yet a material change
    assert ctl("eng", "work", "finish", "W", cwd=root).returncode == 0
    _revise_again(root, rel, 2)  # three after it
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    got = {(b["code"], b["subject"]) for b in json.loads(run.stdout)["blockers"]}
    assert run.returncode == 1 and ("REVIEW_EVIDENCE_NOT_DONE", "R1") in got
    review = _approve_plan(root)
    assert review.returncode == 0, review.stderr
    assert ctl("eng", "work", "finish", "W", cwd=root).returncode == 0


def test_an_item_that_links_no_plan_is_not_blocked_by_the_review_findings_of_the_fallback_plan(
    tmp_path,
):
    root, rel = _cli_widget(tmp_path, "unlinked", revisions=1, link=False)
    _revise_again(root, rel, 2)
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    got = {(b["code"], b["subject"]) for b in json.loads(run.stdout)["blockers"]}
    assert ("REVIEW_EVIDENCE_NOT_DONE", "R1") not in got and (
        "REVIEW_NO_NEXT_ACTION",
        "next_action",
    ) not in got
    review = _approve_plan(root)
    assert review.returncode == 0, review.stderr
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 0, run.stdout
    assert any(w.startswith("REVIEW_EVIDENCE_NOT_DONE R1") for w in data["warnings"])


def test_without_a_material_plan_change_the_same_findings_are_only_advice(tmp_path):
    root, _ = _cli_widget(tmp_path, "light", revisions=2)
    run = ctl("eng", "work", "finish", "W", "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 0 and data["ok"] is True
    assert any(w.startswith("REVIEW_EVIDENCE_NOT_DONE R1") for w in data["warnings"])


# ---- A24: evidence records the plan revision --------------------------------------------------------------------------------------
def _enrolled_plain(tmp_path: Path, name: str) -> Path:
    return plain(tmp_path, name, {".claude/hr-eng.toml": "[project]\nclient = 'acme'\n"})


def test_evidence_records_the_linked_plan_revision_and_falls_back_to_the_authoritative_one(
    tmp_path, opened
):
    root = _enrolled_plain(tmp_path, "enrolled")
    rel = make_plan(root, status="in-progress")
    revision = P.load_plan(root, rel).revision
    assert revision >= 1
    led = opened(root)
    led.new_work("LINKED", "x", [{"text": "one", "req": "R1"}], plan=rel)
    led.new_work("BARE", "y", ["y"])
    for work in ("LINKED", "BARE"):
        assert C.record_criterion(led, work, "C1", PASS).outcome == "passed"
        assert led.checks(work)[-1]["plan_revision"] == revision, work
    plain_root = plain(tmp_path, "unplanned")
    led2 = opened(plain_root)
    led2.new_work("N", "z", ["z"])
    assert C.record_criterion(led2, "N", "C1", PASS).outcome == "passed"
    assert led2.checks("N")[-1]["plan_revision"] == 0  # no plan anywhere: nothing to record


def test_a_recipe_run_records_the_authoritative_plan_revision_for_an_unlinked_item(
    tmp_path, opened
):
    root = _enrolled_plain(tmp_path, "run")
    write(root, ".claude/hr-verify.toml", check_toml("fast", "unit", "test"))
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    verify.trust(root, paths.state_dir())
    rel = make_plan(root, status="in-progress")
    led = opened(root)
    led.new_work("BARE", "y", ["y"])
    report = C.run_checks(led, "BARE")
    assert [o.outcome for o in report.outcomes] == ["passed"]
    assert led.checks("BARE")[-1]["plan_revision"] == P.load_plan(root, rel).revision


# ---- B23: a stale handoff --------------------------------------------------------------------------------------------------------
def _state(**items: str) -> dict:
    return {
        "schema": 1,
        "work": [{"id": k, "state": v, "objective": "o"} for k, v in items.items()],
    }


class _Plan:
    def __init__(self, next_action: str):
        self.next_action = next_action
        self.front: dict = {}
        self.revision = 1
        self.deliverables: list = []
        self.requirements: list = []
        self.blockers: list = []
        self.decisions: list = []
        self.path = "docs/plans/p.md"


@pytest.mark.parametrize("finished", ["locally_checked", "cancelled"])
def test_a_next_action_that_names_finished_work_is_stale(finished):
    state = _state(R052=finished, W1="active")
    reasons = H.stale_reasons(state, _Plan("Finish the 0.5.2 patch release (work item R052)."))
    assert len(reasons) == 1 and "R052" in reasons[0] and finished in reasons[0]
    assert H.stale_reasons(state, _Plan("Continue W1; R0520 is another matter.")) == []
    assert H.stale_reasons(state, _Plan("")) == []
    brief = H.resume_brief(state, plan=_Plan("Finish R052."))
    assert "Stale handoff:" in brief and "R052" in brief


def test_a_handoff_older_than_the_newest_code_commit_by_more_than_seven_days_is_stale():
    text = "# Handoff\n\nGenerated 2026-12-01T00:00:00Z. Project data.\n"
    day = 86400
    generated = 1796083200  # 2026-12-01T00:00:00Z
    assert H._generated_ts(text) == generated
    assert H.stale_reasons({}, None, text, generated + 7 * day) == []
    reasons = H.stale_reasons({}, None, text, generated + 8 * day)
    assert len(reasons) == 1 and "8 days" in reasons[0] and "handoff write" in reasons[0]
    assert H.stale_reasons({}, None, "no generated line", generated + 99 * day) == []
    assert H.stale_reasons({}, None, text, None) == []


def test_the_newest_code_commit_skips_documentation(monkeypatch):
    log = b"@@300\ndocs/a.md\nREADME.md\n@@200\nsrc/app.py\ndocs/b.md\n@@100\nsrc/old.py\n"
    from claude_hr.eng import gitx

    monkeypatch.setattr(gitx, "run_git", lambda *a, **k: (0, log, b""))
    assert H.newest_code_commit("x") == 200
    monkeypatch.setattr(gitx, "run_git", lambda *a, **k: (0, b"@@5\ndocs/a.md\n", b""))
    assert H.newest_code_commit("x") is None
    monkeypatch.setattr(gitx, "run_git", lambda *a, **k: (128, b"", b"bad"))
    assert H.newest_code_commit("x") is None


def test_write_handoff_refreshes_an_old_generated_line_and_keeps_a_recent_one(tmp_path):
    from claude_hr.eng.project import ProjectConfig

    cfg = ProjectConfig(client="fixture")
    path = tmp_path / "docs/handoff/CURRENT.md"
    H.write_handoff(tmp_path, cfg, _state(), None)
    fresh = path.read_text(encoding="utf-8")
    old = fresh.replace(fresh.split("Generated ", 1)[1].split(".", 1)[0], "2026-01-01T00:00:00Z", 1)
    path.write_text(old, encoding="utf-8", newline="\n")
    H.write_handoff(tmp_path, cfg, _state(), None)
    assert "Generated 2026-01-01" not in path.read_text(
        encoding="utf-8"
    )  # older than the limit: rewritten
    kept = path.read_text(encoding="utf-8")
    H.write_handoff(tmp_path, cfg, _state(), None)
    assert path.read_text(encoding="utf-8") == kept  # recent and unchanged: not touched


def test_handoff_check_flags_a_plan_next_action_that_names_cancelled_work(tmp_path):
    root, rel = _cli_widget(tmp_path, "stale", revisions=2)
    text = (root / rel).read_text(encoding="utf-8")
    head, _, tail = text.partition("## Next action\n")
    _, _, rest = tail.partition("\n## ")
    write(root, rel, head + "## Next action\nFinish W and then merge.\n\n## " + rest)
    assert ctl("eng", "work", "cancel", "W", "--note", "not needed", cwd=root).returncode == 0
    assert ctl("eng", "handoff", "write", cwd=root).returncode == 0
    commit_all(root, "handoff")
    run = ctl("eng", "handoff", "check", "--json", cwd=root)
    data = json.loads(run.stdout)
    assert run.returncode == 1 and data["behind"] is False
    assert len(data["stale"]) == 1 and "names W" in data["stale"][0]
    write(root, rel, head + "## Next action\nOpen the next piece of work.\n\n## " + rest)
    assert ctl("eng", "handoff", "write", cwd=root).returncode == 0
    commit_all(root, "handoff again")
    run = ctl("eng", "handoff", "check", "--json", cwd=root)
    assert run.returncode == 0 and json.loads(run.stdout)["stale"] == []


# ---- A15/A16/A30: the plan from the ledger, links not CI ---------------------------------------------------------------
def test_plan_refresh_writes_work_items_and_latest_evidence_with_links_and_no_ci(tmp_path):
    root, rel = _cli_widget(tmp_path, "refresh", revisions=2)
    text = (root / rel).read_text(encoding="utf-8")
    write(
        root,
        rel,
        text.replace("## Latest evidence\n", "## Latest evidence\n- A hand-written note.\n", 1),
    )
    with Ledger.open(root) as led:
        led.link("W", pr="#9", issue="#4")
        led.set_delivery("W", "ci", "success", ref="deadbeef")
    cfg = (root / ".claude/hr-eng.toml").read_text(encoding="utf-8")
    assert "[github]" in cfg
    write(root, ".claude/hr-eng.toml", cfg.replace('repo = ""', 'repo = "acme/widget"'))
    # the configuration edit above changed the tree: record the evidence again, so it is current
    rerun = ctl("eng", "check", "record", "W", "C1", "--", PY, "-B", "-c", "pass", cwd=root)
    assert rerun.returncode == 0, rerun.stderr
    first = ctl("eng", "plan", "refresh", rel, "--json", cwd=root)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"changed": True, "path": rel, "work_items": 1}
    plan = P.load_plan(root, rel)
    with Ledger.open(root) as led:
        item_next = led.get("W")["next_step"]
    assert item_next and plan.work_items == [
        {"id": "W", "objective": "o", "state": "active", "parent": "", "next_action": item_next}
    ]
    body = (root / rel).read_text(encoding="utf-8")
    assert "- A hand-written note." in body
    assert "https://github.com/acme/widget/pull/9" in body
    assert "https://github.com/acme/widget/issues/4" in body
    assert "W (active) covers R1: 1 of 1 criteria pass now" in body and "open the PR" in body
    assert "success" not in body and "deadbeef" not in body
    again = json.loads(ctl("eng", "plan", "refresh", rel, "--json", cwd=root).stdout)
    assert again["changed"] is False
    assert P.check_plan(root, P.load_plan(root, rel), brief_bytes=BRIEF.encode()) == []


def test_refresh_plan_keeps_other_rows_and_replaces_a_none_yet_section(tmp_path):
    root = plain(tmp_path)
    rel = make_plan(root)
    plan = P.load_plan(root, rel)
    first = P.refresh_plan(plan, [{"id": "W1", "objective": "a | b", "state": "active"}], ["- one"])
    second = P.refresh_plan(first, [{"id": "W2", "objective": "c", "state": "active"}], ["- two"])
    third = P.refresh_plan(second, [{"id": "W1", "objective": "a2", "state": "done"}], ["- three"])
    assert [(w["id"], w["objective"]) for w in third.work_items] == [("W1", "a2"), ("W2", "c")]
    text = P.render_plan(third)
    assert text.count(P.EVIDENCE_OPEN) == 1 and "- three" in text and "- one" not in text
    reparsed = P.parse_plan(text, rel)
    assert reparsed.work_items == third.work_items


def test_the_handoff_and_state_never_store_a_ci_state_and_say_where_to_look(tmp_path, opened):
    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    led.link("W", pr="#9", issue="https://github.com/acme/widget/issues/4")
    led.set_delivery("W", "ci", "success", ref="deadbeef")
    led.set_delivery("W", "merge", "open", ref="")
    st = S.export_state(led)
    assert st["work"][0]["delivery"] == {"merge": {"detail": "", "ref": "", "state": "open"}}
    assert "deadbeef" not in S.dumps_state(st) and "success" not in S.dumps_state(st)
    current = H.render_current(
        st, plan=None, now_iso="2026-12-16T00:00:00Z", github_repo="acme/widget"
    )
    assert "PR https://github.com/acme/widget/pull/9" in current
    assert "issue https://github.com/acme/widget/issues/4" in current
    assert "look it up on the PR" in current and "success" not in current
    # an older state.json that still holds a ci fact is not repeated by the brief
    old = {
        "schema": 1,
        "work": [
            {
                "id": "W",
                "state": "active",
                "delivery": {"ci": {"state": "success"}, "merge": {"state": "open"}},
            }
        ],
    }
    brief = H.resume_brief(old, plan=None)
    assert "ci success" not in brief and "merge open" in brief and "look it up on the PR" in brief
    assert H.item_link("pr", "#9", "") == "#9" and H.item_link("pr", "12", "bad repo") == "12"


# ---- C9: failed hypotheses travel in state.json ------------------------------------------------------------------------------
def test_failed_hypotheses_are_exported_imported_shown_and_never_evidence(tmp_path, opened):
    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    led.hypothesis("W", "the zip lacks an entry point", "unzip -l shows no __main__.py")
    for n in range(30):  # push the hypothesis event out of the last 20 events
        led.event("W", "note", f"note {n}")
    shared = json.loads(S.dumps_state(S.export_state(led)))
    item = shared["work"][0]
    assert not any(e["kind"] == "hypothesis" for e in item["events"])
    assert [(h["text"], h["evidence"]) for h in item["hypotheses"]] == [
        ("the zip lacks an entry point", "unzip -l shows no __main__.py")
    ]
    second = plain(tmp_path, "second")
    fresh = opened(second)
    assert S.hydrate(fresh, shared).created == ["W"]
    got = fresh.hypotheses("W")
    assert [(h["text"], h["evidence"]) for h in got] == [
        ("the zip lacks an entry point", "unzip -l shows no __main__.py")
    ]
    assert S.hydrate(fresh, shared).skipped == ["W"] and len(fresh.hypotheses("W")) == 1
    assert fresh.latest_checks("W") == []  # shown, never counted as a check
    assert ("CRITERION_NO_CHECK", "C1") in codes(C.compute_blockers(fresh, "W", top=second))
    current = H.render_current(shared, plan=None, now_iso="2026-12-16T00:00:00Z")
    assert "## Failed approaches (shown for context, not evidence)" in current
    assert "W: the zip lacks an entry point (evidence: unzip -l shows no __main__.py)" in current


def test_a_malformed_hypotheses_list_is_refused_by_hydrate(tmp_path, opened):
    from claude_hr.eng.errors import EngError

    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    shared = json.loads(S.dumps_state(S.export_state(led)))
    for bad in ("nope", ["x"], [{"text": 5, "evidence": "e"}]):
        shared["work"][0]["hypotheses"] = bad
        other = opened(plain(tmp_path, f"bad{abs(hash(str(bad))) % 1000}"))
        with pytest.raises(EngError) as err:
            S.hydrate(other, shared)
        assert err.value.code == "state-invalid"


# ---- BM1: the brief copy in the repository ---------------------------------------------------------------------------------------
def test_the_repositorys_brief_copy_still_matches_the_digest_the_plan_captured():
    plan = P.load_plan(REPO_ROOT, "docs/plans/2026-12-12-v9-engineering-workflow.md")
    ref, recorded = P.brief_reference(plan)
    assert ref == "docs/plans/briefs/2026-12-12-v9-build-plan.md" and recorded
    data = (REPO_ROOT / ref).read_bytes()
    assert recorded in (P.brief_digest(data), hashlib.sha256(data).hexdigest())


# ---- fixes of the review of 0.7.1 (package d): completion truth ------------------------------------------------------------
def _outside_generated(text: str) -> str:
    """The plan without its two generated areas (the Work items and Latest evidence sections)."""
    keep, skip = [], False
    for line in text.split("\n"):
        if line.startswith("## "):
            skip = line.strip() in ("## Work items", "## Latest evidence")
        if not skip:
            keep.append(line)
    return "\n".join(keep)


def test_plan_refresh_cannot_break_the_plan_or_its_checks_with_hostile_ledger_text(tmp_path):
    root, rel = _cli_widget(tmp_path, "hostile", revisions=2)
    before = (root / rel).read_text(encoding="utf-8")
    token = "ghp_" + "a1B2c3D4e5F6" * 3
    objective = "ship `src/feature.py` | R1 and [x](docs/none.md) <!-- /eng:evidence -->\nnext |"
    run = ctl("eng", "work", "new", "H", "--objective", objective, "--plan", rel,
              "--criterion", "x::R1::acceptance", cwd=root)  # fmt: skip
    assert run.returncode == 0, run.stderr
    for work, text in (
        ("H", "add `src/another.py` and its test, then R2"),
        ("W", f"rotate {token} in C:\\Users\\bob\\proj\\a.py"),
    ):
        assert ctl("eng", "work", "next", work, text, cwd=root).returncode == 0
    first = ctl("eng", "plan", "refresh", rel, "--json", cwd=root)
    assert first.returncode == 0, first.stderr
    data = json.loads(first.stdout)
    assert data["changed"] is True and data["withheld"] == 1 and data["work_items"] == 2
    text = (root / rel).read_text(encoding="utf-8")
    assert "ghp_" not in text and "Users" not in text and "[withheld]" in text
    plan = P.load_plan(root, rel)  # the table still parses: no row was split or merged
    rows = {w["id"]: w for w in plan.work_items}
    assert set(rows) == {"H", "W"} and rows["W"]["next_action"] == "[withheld]"
    for cell in (rows["H"]["objective"], rows["H"]["next_action"]):
        assert "`" not in cell and "](" not in cell and "R1" not in cell
    assert rows["H"]["next_action"].endswith(
        "then R2"
    )  # R2 is no requirement of this plan: it is an ordinary word
    work_section = text.split("## Work items")[1].split("\n## ")[0]
    assert "src/feature.py" in rows["H"]["objective"] and "<!--" not in work_section
    assert P.check_plan(root, plan, brief_bytes=BRIEF.encode()) == []  # no PLAN_REF_BROKEN
    assert _outside_generated(text) == _outside_generated(before)  # nothing else was touched
    again = json.loads(ctl("eng", "plan", "refresh", rel, "--json", cwd=root).stdout)
    assert again["changed"] is False  # idempotent
    run = ctl("eng", "work", "finish", "H", "--json", cwd=root)
    got = {b["code"] for b in json.loads(run.stdout)["blockers"]}
    assert "PLAN_REF_BROKEN" not in got


def test_a_criterion_of_another_plans_same_looking_id_does_not_cover_this_plans_requirement(
    tmp_path, opened
):
    root = plain(tmp_path)
    rel_a = make_plan(root)
    rel_b = "docs/plans/2026-12-14-other.md"
    write(root, rel_b, (root / rel_a).read_text(encoding="utf-8"))
    led = opened(root)
    led.new_work("A1", "plan A", [{"text": "one", "req": "R1"}], plan=rel_a)
    led.new_work("B1", "plan B", two_criteria(), plan=rel_b)
    pass_all(led, "A1", ("C1",))
    blocked = C.finish(led, "A1")
    assert codes(blocked.blockers) == [("REQUIREMENT_WITHOUT_CRITERION", "R2")]
    assert (
        rel_a in blocked.blockers[0].next_action
    )  # the fix names this plan and the way to open the item
    assert "eng work new" in blocked.blockers[0].next_action
    assert [b.subject for b in C.requirement_findings(led, P.load_plan(root, rel_a))] == ["R2"]
    assert C.requirement_findings(led, P.load_plan(root, rel_b)) == []
    # an item of the same plan covers it
    led.new_work("A2", "second piece", [{"text": "two", "req": "R2"}], plan=rel_a)
    assert C.finish(led, "A1").ok


def test_a_child_that_links_no_plan_covers_for_the_plan_of_its_parent(tmp_path, opened):
    """R2-FD-3: `eng work new W1C --parent W1` stores no plan; its criterion still counts for the plan of W1 although
    another plan is the authoritative one."""
    root = _enrolled_plain(tmp_path, "child")
    rel_a = make_plan(root)
    rel_b = "docs/plans/2026-12-20-newer.md"
    newer = (root / rel_a).read_text(encoding="utf-8")
    newer = newer.replace("2026-12-13", "2026-12-20").replace(
        "status: draft", "status: in-progress"
    )
    write(root, rel_b, newer)
    assert C._authoritative_plan(root) == rel_b
    led = opened(root)
    led.new_work("W1", "x", [{"text": "one", "req": "R1"}], plan=rel_a)
    led.new_work("W1C", "child", [{"text": "two", "req": "R2"}], parent="W1")
    assert led.get("W1C")["plan"] == ""
    pass_all(led, "W1C", ("C1",))
    assert C.finish(led, "W1C").ok
    pass_all(led, "W1", ("C1",))
    assert C.finish(led, "W1").ok
    # an unlinked item with no parent still belongs to the authoritative plan (B), not to A
    led.new_work("LOOSE", "z", [{"text": "three", "req": "R2"}])
    led.cancel("W1C", note="not needed")  # the child that covered R2 is gone
    assert [b.subject for b in C.requirement_findings(led, P.load_plan(root, rel_a), root)] == [
        "R2"
    ]


def test_the_stop_hook_names_the_coverage_fix_and_says_finish_may_block_for_more(tmp_path, opened):
    from claude_hr.eng import hooks

    root = _enrolled_plain(tmp_path, "stop")
    rel = make_plan(root, status="in-progress")
    commit_all(root, "plan")
    with Ledger.open(root, create=True) as led:
        led.new_work("W1", "ship it", [{"text": "one", "req": "R1"}], plan=rel)
        pass_all(led, "W1", ("C1",))
    payload = {"cwd": str(root), "session_id": "s1", "last_assistant_message": "All done."}
    out = hooks.handle("stop", payload)
    reason = out["reason"]
    assert out["decision"] == "block" and "REQUIREMENT_WITHOUT_CRITERION R2" in reason
    assert "eng work new ID" in reason and "may block for more" in reason


def _failed_state(now: int) -> dict:
    day = 86400
    row = lambda text, at: {"text": text, "evidence": "ev", "at": at}  # noqa: E731
    return {
        "schema": 1,
        "work": [
            {"id": "OLD", "state": "cancelled", "updated": now - 30 * day,
             "hypotheses": [row("an old failure", now - 30 * day)]},
            {"id": "RECENT", "state": "locally_checked", "updated": now - day,
             "hypotheses": [row("a recent failure", now - day)]},
            {"id": "ACTIVE", "state": "active", "updated": now - 40 * day,
             "hypotheses": [row("first", now - 5), row("second " + "x" * 400, now - 3)]},
        ],
    }  # fmt: skip


def test_failed_approaches_list_open_and_recently_closed_work_newest_first_and_capped():
    now = 1_800_000_000
    got = H._failed_approaches(_failed_state(now), now)
    assert [g.split(":")[0] for g in got] == ["ACTIVE", "ACTIVE", "RECENT"]
    assert got[0].startswith("ACTIVE: second ") and len(got[0]) < 260  # newest first, capped
    assert not any(g.startswith("OLD") for g in got)
    many = {
        "schema": 1,
        "work": [
            {"id": "A", "state": "active", "hypotheses": [
                {"text": f"t{n}", "evidence": "e", "at": n} for n in range(20)]}
        ],
    }  # fmt: skip
    assert len(H._failed_approaches(many, now)) == H.FAILED_MAX == 8
    brief = H.resume_brief(_failed_state(int(__import__("time").time())), plan=None)
    assert "ACTIVE: second" in brief and "OLD" not in brief
    current = H.render_current(
        _failed_state(int(__import__("time").time())), plan=None, now_iso="2026-12-16T00:00:00Z"
    )
    assert "RECENT: a recent failure" in current and "OLD: an old failure" not in current


def test_a_hypothesis_with_only_whitespace_is_skipped_and_the_dedupe_collapses_whitespace(
    tmp_path, opened
):
    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    led.hypothesis("W", "the zip  lacks\nan entry point", "unzip -l shows nothing")
    shared = json.loads(S.dumps_state(S.export_state(led)))
    item = shared["work"][0]
    item["events"] = [
        e for e in item["events"] if e["kind"] != "hypothesis"
    ]  # only the hypotheses list carries it
    item["hypotheses"] = [
        {"text": "  ", "evidence": "e"},
        {"text": "t", "evidence": "\n "},
        {"text": "the zip   lacks an  entry point", "evidence": "unzip -l  shows nothing"},
        {"text": "a new\tone", "evidence": "its  evidence"},
    ]
    second = opened(plain(tmp_path, "second"))
    assert S.hydrate(second, shared).created == ["W"]
    assert [(h["text"], h["evidence"]) for h in second.hypotheses("W")] == [
        ("the zip lacks an entry point", "unzip -l shows nothing"),
        ("a new one", "its evidence"),
    ]


def test_a_plain_word_work_id_is_not_a_stale_reference_and_the_stale_line_ranks_below_work(
    monkeypatch,
):
    state = _state(release="cancelled", W1="locally_checked", W2="active")
    assert H.stale_reasons(state, _Plan("prepare the release notes")) == []
    assert len(H.stale_reasons(state, _Plan("W1 is merged; continue with W2"))) == 1
    seen: list = []
    monkeypatch.setattr(H, "_fit", lambda lines, limit: seen.extend(lines) or "")
    H.resume_brief(state, plan=_Plan("W1 is merged; continue with W2"), work_id="W2")
    rank = {text.split(":")[0]: priority for priority, text in seen}
    assert rank["Stale handoff"] < rank["Work"]


def test_handoff_check_does_not_call_every_item_behind_after_the_upgrade_from_0_7_0(
    tmp_path, opened
):
    import copy

    from claude_hr.eng import cli

    root = plain(tmp_path)
    led = opened(root)
    led.new_work("W", "x", ["y"])
    led.set_delivery("W", "ci", "success", ref="deadbeef")
    led.set_delivery("W", "merge", "open", ref="")
    fresh = S.export_state(led)
    committed = copy.deepcopy(fresh)  # what 0.7.0 wrote: no hypotheses, the CI fact and its event
    for item in committed["work"]:
        del item["hypotheses"]
        item["delivery"]["ci"] = {"state": "success", "ref": "deadbeef", "detail": ""}
        item["events"].append(
            {"seq": 99, "kind": "delivery", "note": "ci=success deadbeef", "at": 1, "data": None}
        )
    assert cli._differences(committed, fresh) == []
    committed["work"][0]["objective"] = "something else"  # a real difference is still reported
    assert [d["detail"] for d in cli._differences(committed, fresh)] == ["changed: objective"]
