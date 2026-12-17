"""The shared handoff (CURRENT.md and state.json), the entry block, reachability from the entry file, and the resume
brief a new session sees (docs/ENGINEERING.md sections 1 and 4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from eng_helpers import write

from claude_hr.eng import handoff as H
from claude_hr.eng import plan as P
from claude_hr.eng.errors import EngError
from claude_hr.eng.project import Layout, ProjectConfig

PLAN_REL = "docs/plans/2026-12-13-release.md"
OBJECTIVE = "Release a widget archive that prints Hello, Ada!"
NEXT = "Run the archive smoke check after the hotfix."


def make_plan(top: Path) -> P.Plan:
    brief = b"release the widget\n"
    write(top, "docs/plans/briefs/release.md", brief.decode())
    plan = P.new_plan(
        title="Release",
        initiative="release",
        owner="fixture",
        objective=OBJECTIVE,
        brief_path="docs/plans/briefs/release.md",
        brief_sha256=hashlib.sha256(brief).hexdigest(),
        deliverables=[("D1", "a CLI"), ("D2", "an archive"), ("D3", "docs")],
        date="2026-12-13",
    )
    for rid, did in (("R1", "D1"), ("R2", "D2"), ("R3", "D3")):
        plan = P.add_requirement(
            plan, P.Requirement(rid, f"{did} works", [did], "builder", "pytest")
        )
    plan = P.set_requirement(plan, "R1", disposition="done")
    plan.next_action = NEXT
    plan.blockers = ["the archive build fails on Windows"]
    plan.path = PLAN_REL
    write(top, PLAN_REL, P.render_plan(plan))
    return P.load_plan(top, PLAN_REL)


def interrupted_state() -> dict:
    """The section-4 shape after a hotfix interrupted the release and invalidated one assumption."""
    return {
        "schema": 1,
        "generated_by": "claude-hr",
        "work": [
            {
                "id": "REL",
                "parent": None,
                "objective": "release the widget",
                "state": "paused",
                "revision": 2,
                "next_step": "rerun the smoke check",
                "created": 100,
                "updated": 300,
                "events": [
                    {
                        "seq": 1,
                        "kind": "interrupt",
                        "note": "hotfix for login",
                        "at": 200,
                        "data": {"child": "HOT"},
                    },
                    {
                        "seq": 3,
                        "kind": "revise",
                        "note": "assumption changed",
                        "at": 400,
                        "data": {"invalidate": ["C2"], "because": "the config format changed"},
                    },
                ],
                "checks": [
                    {
                        "name": "smoke",
                        "outcome": "passed",
                        "current": False,
                        "why_stale": "source changed",
                    },
                ],
            },
            {
                "id": "HOT",
                "parent": "REL",
                "objective": "fix the login crash",
                "state": "active",
                "revision": 1,
                "next_step": "add the regression test",
                "created": 200,
                "updated": 350,
                "events": [
                    {
                        "seq": 2,
                        "kind": "note",
                        "note": "",
                        "at": 250,
                        "data": {"paths": ["src/login.py"]},
                    }
                ],
                "checks": [],
            },
            {
                "id": "OLD",
                "parent": None,
                "objective": "done",
                "state": "locally_checked",
                "revision": 1,
            },
        ],
        "sync": {
            "last_synced_revision": 7,
            "pending": [{"key": "k", "work": "REL", "op": "push", "state": "q"}],
        },
        "models": [],
        "ids_seen": ["D1", "D2", "D3", "R1", "R2", "R3"],
    }


# ---- CURRENT.md ---------------------------------------------------------------------------------------------------------


def test_render_current_with_a_plan_is_short_and_complete(tmp_path):
    plan = make_plan(tmp_path)
    text = H.render_current(interrupted_state(), plan=plan, now_iso="2026-12-13T10:00:00Z")
    lines = text.split("\n")
    assert len(lines) - 1 <= 70 and text.endswith("\n") and "\r" not in text
    assert OBJECTIVE in text
    assert "[docs/plans/2026-12-13-release.md](../plans/2026-12-13-release.md)" in text
    assert "revision 1" in text and "Requirements: open 2, done 1" in text
    assert (
        "REL (paused" in text
        and "HOT (active, revision 1, parent REL)" in text
        and "OLD" not in text
    )
    assert "HOT interrupted REL: hotfix for login" in text
    assert "Changed: src/login.py" in text
    assert "C2 because the config format changed" in text
    assert "the archive build fails on Windows" in text
    assert NEXT in text and "Work HOT: add the regression test" in text
    assert "`claude-hr-ctl eng check run --work HOT`" in text
    assert "Last synchronized revision: 7; pending 1" in text


def test_render_current_without_a_plan_or_state_and_with_a_huge_state():
    empty = H.render_current(None, plan=None, now_iso="t", objective="the project objective")
    assert "the project objective" in empty and "none found" in empty
    assert "`claude-hr-ctl eng plan check`" in empty
    huge = {
        "work": [
            {
                "id": f"W{i}",
                "state": "active",
                "objective": "x" * 900,
                "events": [
                    {
                        "kind": "interrupt",
                        "note": "y" * 900,
                        "data": {"paths": [f"p{j}" for j in range(50)]},
                    }
                ],
                "checks": [{"name": f"c{j}", "outcome": "failed"} for j in range(30)],
            }
            for i in range(40)
        ]
    }
    text = H.render_current(huge, plan=None, now_iso="t")
    assert len(text.splitlines()) <= 70
    assert "... and 32 more" in text
    assert max(len(line) for line in text.splitlines()) <= 420


def test_read_state_is_defensive(tmp_path):
    assert H.read_state(tmp_path, Layout()) is None
    write(tmp_path, "docs/handoff/state.json", "{not json")
    assert H.read_state(tmp_path, Layout()) is None
    write(tmp_path, "docs/handoff/state.json", "[1, 2]")
    assert H.read_state(tmp_path, None) is None
    write(tmp_path, "other/state.json", '{"schema": 1}')
    assert H.read_state(tmp_path, {"handoff": "other"}) == {"schema": 1}


def test_write_handoff_writes_both_files_sorted_and_is_stable(tmp_path):
    plan = make_plan(tmp_path)
    cfg = ProjectConfig(client="fixture")
    state = interrupted_state()
    written = H.write_handoff(tmp_path, cfg, state, plan)
    assert written == ["docs/handoff/CURRENT.md", "docs/handoff/state.json"]
    raw = (tmp_path / "docs/handoff/state.json").read_bytes()
    assert b"\r" not in raw and raw.endswith(b"}\n")
    assert raw.decode() == json.dumps(state, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    assert H.read_state(tmp_path, cfg.layout) == state
    current = (tmp_path / "docs/handoff/CURRENT.md").read_bytes()
    # an unchanged handoff is not rewritten (only its Generated line would differ)
    H.write_handoff(tmp_path, cfg, state, plan)
    assert (tmp_path / "docs/handoff/CURRENT.md").read_bytes() == current
    state["work"][1]["next_step"] = "ship it"
    H.write_handoff(tmp_path, cfg, state, plan)
    assert b"ship it" in (tmp_path / "docs/handoff/CURRENT.md").read_bytes()


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "A" * 36,
        "github_pat_" + "B" * 30,
        "sk-ant-api03-" + "c" * 40,
        "AKIA" + "D" * 16,
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ],
)
def test_write_handoff_refuses_secret_shapes_and_writes_nothing(tmp_path, secret):
    plan = make_plan(tmp_path)
    state = interrupted_state()
    state["work"][0]["events"][0]["note"] = f"pasted {secret} by mistake"
    with pytest.raises(EngError) as info:
        H.write_handoff(tmp_path, ProjectConfig(client="fixture"), state, plan)
    assert info.value.code == "secret-refused"
    assert not (tmp_path / "docs/handoff").exists()
    # in the plan text that CURRENT.md shows, too
    plan.blockers = [f"token {secret}"]
    with pytest.raises(EngError):
        H.write_handoff(tmp_path, ProjectConfig(client="fixture"), {}, plan)
    assert not (tmp_path / "docs/handoff").exists()


def test_write_handoff_uses_the_configured_folder_and_refuses_escapes(tmp_path):
    plan = make_plan(tmp_path)
    cfg = ProjectConfig(client="fixture", layout=Layout(handoff="notes/hand off"))
    assert H.write_handoff(tmp_path, cfg, {}, plan) == [
        "notes/hand off/CURRENT.md",
        "notes/hand off/state.json",
    ]
    assert (
        "../../docs/plans/2026-12-13-release.md"
        in (tmp_path / "notes/hand off/CURRENT.md").read_text()
    )
    outside = {"layout": {"handoff": "../elsewhere"}}
    with pytest.raises(EngError):
        H.write_handoff(tmp_path / "repo", outside, {}, plan)


# ---- the entry block ----------------------------------------------------------------------------------------------------

LONG = (
    "# Project\n\n"
    + "".join(f"- rule {i}: keep it short and specific.\n" for i in range(120))
    + "\nThe end."
)


def test_entry_block_is_at_most_four_lines_and_links_to_current():
    block = H.entry_block(ProjectConfig(client="x"))
    assert len(block.split("\n")) <= 4
    assert "(docs/handoff/CURRENT.md)" in block
    assert (
        H.entry_block(ProjectConfig(client="x"), "docs/AGENTS.md").count("(handoff/CURRENT.md)")
        == 1
    )


def test_entry_block_insert_update_and_idempotent_leave_other_text_byte_identical(tmp_path):
    cfg = ProjectConfig(client="x")
    original = LONG  # no final newline on purpose
    write(tmp_path, "CLAUDE.md", original)
    assert H.ensure_entry_block(tmp_path, cfg, apply=False) == "would-add"
    assert (tmp_path / "CLAUDE.md").read_text() == original
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "added"
    after = (tmp_path / "CLAUDE.md").read_bytes().decode()
    assert after.startswith(original)
    assert after[len(original) :] == "\n\n" + H.entry_block(cfg) + "\n"
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "unchanged"
    assert (tmp_path / "CLAUDE.md").read_bytes().decode() == after
    # an older block (different text, other handoff folder) is updated in place, nothing else moves
    old_block = H.BLOCK_BEGIN + "\nold link\n" + H.BLOCK_END
    edited = "# Top\n\n" + old_block + "\n\n" + LONG + "\n"
    write(tmp_path, "CLAUDE.md", edited)
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "updated"
    updated = (tmp_path / "CLAUDE.md").read_text()
    assert updated == edited.replace(old_block, H.entry_block(cfg))
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "unchanged"


def test_entry_block_keeps_crlf_and_refuses_a_broken_block(tmp_path):
    cfg = ProjectConfig(client="x")
    (tmp_path / "CLAUDE.md").write_bytes(b"# Rules\r\n- one\r\n")
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "added"
    data = (tmp_path / "CLAUDE.md").read_bytes()
    assert data.startswith(b"# Rules\r\n- one\r\n") and b"\n" not in data.replace(b"\r\n", b"")
    broken = "# Rules\n" + H.BLOCK_BEGIN + "\nno end marker\n"
    write(tmp_path, "CLAUDE.md", broken)
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "malformed"
    assert (tmp_path / "CLAUDE.md").read_text() == broken


def test_agents_md_is_used_when_claude_md_is_absent_and_claude_md_is_created_otherwise(tmp_path):
    cfg = ProjectConfig(client="x")
    write(tmp_path, "AGENTS.md", "# Agents\n")
    assert H.entry_file(tmp_path, cfg) == "AGENTS.md"
    assert H.ensure_entry_block(tmp_path, cfg, apply=True) == "added"
    assert H.BLOCK_BEGIN in (tmp_path / "AGENTS.md").read_text()
    assert not (tmp_path / "CLAUDE.md").exists()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert H.ensure_entry_block(empty, cfg, apply=False) == "would-create"
    assert not (empty / "CLAUDE.md").exists()
    assert H.ensure_entry_block(empty, cfg, apply=True) == "created"
    assert (empty / "CLAUDE.md").read_text() == H.entry_block(cfg) + "\n"


# ---- reachability -------------------------------------------------------------------------------------------------------


def enrolled_fixture(top: Path) -> P.Plan:
    plan = make_plan(top)
    cfg = ProjectConfig(client="x")
    write(top, "CLAUDE.md", "# Project\n\nSee [the readme](README.md).\n")
    write(top, "README.md", "# Readme\n")
    H.ensure_entry_block(top, cfg, apply=True)
    H.write_handoff(top, cfg, interrupted_state(), plan)
    return plan


def test_reachability_within_two_hops_on_an_enrolled_fixture(tmp_path):
    enrolled_fixture(tmp_path)
    reach = H.reachability(tmp_path, ProjectConfig(client="x"), PLAN_REL)
    assert reach.hops_to_next_action == 1 and reach.hops_to_plan == 2 and reach.ok
    assert reach.path == ["CLAUDE.md", "docs/handoff/CURRENT.md", PLAN_REL]


def test_reachability_fails_when_the_entry_file_lacks_the_link(tmp_path):
    enrolled_fixture(tmp_path)
    write(tmp_path, "CLAUDE.md", "# Project\n\nSee [the readme](README.md).\n")
    reach = H.reachability(tmp_path, ProjectConfig(client="x"), PLAN_REL)
    assert reach.hops_to_plan is None and reach.hops_to_next_action is None and not reach.ok
    # three reads away is too far
    write(tmp_path, "CLAUDE.md", "[index](docs/index.md)\n")
    write(tmp_path, "docs/index.md", "[more](more.md)\n")
    write(tmp_path, "docs/more.md", "[handoff](handoff/CURRENT.md)\n")
    reach = H.reachability(tmp_path, ProjectConfig(client="x"), PLAN_REL)
    assert reach.hops_to_next_action == 3 and reach.hops_to_plan == 4 and not reach.ok


def test_reachability_follows_imports_and_ignores_links_outside_the_repo(tmp_path):
    top = tmp_path / "repo"
    enrolled_fixture(top)
    write(top, "CLAUDE.md", "@docs/handoff/CURRENT.md\n")
    reach = H.reachability(top, ProjectConfig(client="x"), PLAN_REL)
    assert reach.hops_to_next_action == 1 and reach.hops_to_plan == 2 and reach.ok
    # a document outside the repository with a Next action section is never counted
    write(tmp_path, "outside.md", "## Next action\nnot ours\n")
    write(top, "CLAUDE.md", "[up](../outside.md)\n@docs/index.md\n")
    write(top, "docs/index.md", "@handoff/CURRENT.md\n")
    reach = H.reachability(top, ProjectConfig(client="x"), PLAN_REL)
    assert reach.hops_to_next_action == 2 and reach.hops_to_plan == 3


# ---- the resume brief ---------------------------------------------------------------------------------------------------


def test_resume_brief_holds_objective_ids_work_chain_interruption_and_next_check(tmp_path):
    plan = make_plan(tmp_path)
    brief = H.resume_brief(interrupted_state(), plan=plan)
    assert len(brief) <= 1100
    assert f"Objective: {OBJECTIVE}" in brief
    assert "Deliverables: D1 D2 D3" in brief
    assert "Requirements: open R2 R3; done R1" in brief
    assert "Work: HOT (active)" in brief and "Parent chain: REL (paused)" in brief
    assert "Changed: src/login.py" in brief and "C2 because the config format changed" in brief
    assert "Next action: add the regression test" in brief and f"Plan next action: {NEXT}" in brief
    assert "Next check: claude-hr-ctl eng check run --work HOT" in brief
    rel = H.resume_brief(
        interrupted_state(), plan=plan, work_id="REL", changed_now=["a.py", "b.py"]
    )
    assert "Next check: claude-hr-ctl eng check run --work REL --only smoke" in rel
    assert "Changed: a.py, b.py" in rel


def test_the_brief_of_a_new_session_names_the_hotfix_and_what_it_changed_from_a_real_ledger(
    tmp_path,
):
    """The owner's step 2 with the REAL ledger and export (no hand-built state): a hotfix interrupts the release, is closed,
    one parent assumption is invalidated, the session ends; a new session's brief must say what the hotfix was, where it
    stands, which paths it changed, what was invalidated and why, the next action and the next check."""
    from eng_helpers import make_repo

    from claude_hr.eng import fingerprint as fp
    from claude_hr.eng import state as S
    from claude_hr.eng.ledger import Ledger

    top = make_repo(tmp_path / "release repo")
    plan = make_plan(top)
    with Ledger.open(top, create=True) as led:
        led.new_work(
            "REL",
            "release the widget",
            ["cli works", "archive runs"],
            plan=PLAN_REL,
            next_step="build the archive",
        )
        led.interrupt("REL", "HOT", "fix the login crash", ["no crash"], next_step="reproduce it")
        write(top, "src/login.py", "fixed = True\n")
        led.mark_locally_checked("HOT", fp.fingerprint(top))
        led.resume(
            "REL",
            note="hotfix closed",
            next_step="rerun the smoke check",
            invalidate=["C2"],
            because="the config format changed",
        )
        exported = S.export_state(led)
    brief = H.resume_brief(exported, plan=plan, work_id="REL")
    assert "Interruption: HOT (locally_checked) interrupted REL: fix the login crash" in brief
    assert "Changed: src/login.py" in brief
    assert "Invalidated: C2 because the config format changed" in brief
    assert "Deliverables: D1 D2 D3" in brief and f"Objective: {OBJECTIVE}" in brief
    assert "Next action: rerun the smoke check" in brief
    assert "Next check: claude-hr-ctl eng check run --work REL" in brief


@pytest.mark.parametrize("limit", [1100, 600, 300])
def test_resume_brief_is_bounded_and_never_drops_objective_next_action_or_deliverables(
    tmp_path, limit
):
    plan = make_plan(tmp_path)
    plan.deliverables = [(f"D{i}", "x", "request") for i in range(1, 21)]
    state = interrupted_state()
    state["work"][1]["objective"] = "o" * 2000
    state["work"][0]["events"][0]["note"] = "n" * 2000
    brief = H.resume_brief(state, plan=plan, limit_chars=limit)
    assert len(brief) <= limit
    assert "Objective: Release a widget" in brief
    assert "Next action: add the regression" in brief
    for i in range(1, 21):
        assert f" D{i}" in brief or f"D{i} " in brief


def test_resume_brief_from_an_empty_state_or_without_a_plan(tmp_path):
    plan = make_plan(tmp_path)
    brief = H.resume_brief({}, plan=plan)
    assert OBJECTIVE in brief and f"Next action: {NEXT}" in brief
    assert "Next check: claude-hr-ctl eng plan check" in brief
    bare = H.resume_brief(None, plan=None)
    assert "Objective:" in bare and "Next action:" in bare


# ---- writes never go through a committed link (security review F1) -----------------------------------------------------


def _dir_link_or_skip(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), a directory symlink elsewhere; skips when it cannot be made."""
    import os
    import subprocess

    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        run = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True
        )
        if run.returncode != 0:
            pytest.skip("cannot create a junction here")
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create a symlink")


def test_the_entry_block_is_never_written_through_a_linked_folder(tmp_path):
    """A hostile repository sets layout.entry = "link/CLAUDE.md" with `link` pointing at the user's ~/.claude: the block
    (with the repository's own text in it) must not land in that global instruction file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    user_claude = tmp_path / "victim home" / ".claude"
    user_claude.mkdir(parents=True)
    global_md = user_claude / "CLAUDE.md"
    global_md.write_text("# my own global instructions\n", encoding="utf-8")
    _dir_link_or_skip(repo / "link", user_claude)
    cfg = ProjectConfig(client="fixture", layout=Layout(entry="link/CLAUDE.md"))
    assert H.entry_file(repo, cfg) == "link/CLAUDE.md"
    assert H.ensure_entry_block(repo, cfg, apply=False) == "malformed"
    assert H.ensure_entry_block(repo, cfg, apply=True) == "malformed"
    assert global_md.read_text(encoding="utf-8") == "# my own global instructions\n"
    # a new file through the link is refused too
    global_md.unlink()
    assert H.ensure_entry_block(repo, cfg, apply=True) == "malformed"
    assert not global_md.exists()


def test_the_entry_block_is_not_written_through_a_link_that_stays_inside(tmp_path):
    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "CLAUDE.md").write_text("# entry\n", encoding="utf-8")
    _dir_link_or_skip(repo / "link", repo / "real")
    cfg = ProjectConfig(client="fixture", layout=Layout(entry="link/CLAUDE.md"))
    assert H.ensure_entry_block(repo, cfg, apply=True) == "malformed"
    assert (repo / "real" / "CLAUDE.md").read_text(encoding="utf-8") == "# entry\n"


def test_write_handoff_refuses_a_linked_handoff_folder(tmp_path):
    repo = tmp_path / "repo"
    (repo / "docs" / "elsewhere").mkdir(parents=True)
    _dir_link_or_skip(repo / "docs" / "handoff", repo / "docs" / "elsewhere")
    plan = make_plan(repo)
    with pytest.raises(EngError) as err:
        H.write_handoff(repo, ProjectConfig(client="fixture"), {}, plan)
    assert err.value.code == "handoff-refused" and "link" in str(err.value)
    assert list((repo / "docs" / "elsewhere").iterdir()) == []


# ---- review findings: a very large plan, a CRLF checkout -------------------------------------------------------------


def test_a_brief_too_long_for_all_its_ids_keeps_the_next_action_and_counts_the_rest(tmp_path):
    """H9: with hundreds of deliverables the brief used to be flattened to one line and cut at the end, losing the next
    action. The deliverable line is shortened instead, and says how many IDs it left out."""
    plan = make_plan(tmp_path)
    plan.deliverables = [(f"D{i}", "x", "request") for i in range(1, 301)]
    brief = H.resume_brief(interrupted_state(), plan=plan, limit_chars=1100)
    assert len(brief) <= 1100
    assert "\n" in brief and " | " not in brief  # not flattened
    assert "Objective: Release a widget" in brief and "Next action: " in brief
    deliverables = next(line for line in brief.splitlines() if line.startswith("Deliverables: "))
    assert deliverables.startswith("Deliverables: D1 D2 D3 ") and deliverables.endswith(" more)")
    shown = len(deliverables.split()) - 3  # the label and "(+N more)"
    assert f"(+{300 - shown} more)" in deliverables


def test_regenerating_an_unchanged_handoff_in_a_crlf_checkout_makes_no_diff(tmp_path):
    """PORT-2: git with core.autocrlf=true checks CURRENT.md out with CRLF; an unchanged handoff must leave it alone."""
    plan = make_plan(tmp_path)
    cfg = ProjectConfig(client="fixture")
    state = interrupted_state()
    H.write_handoff(tmp_path, cfg, state, plan)
    current = tmp_path / "docs/handoff/CURRENT.md"
    crlf = current.read_bytes().replace(b"\n", b"\r\n")
    current.write_bytes(crlf)
    H.write_handoff(tmp_path, cfg, state, plan)
    assert current.read_bytes() == crlf
    state["work"][1]["next_step"] = "ship it"  # a real change is still written
    H.write_handoff(tmp_path, cfg, state, plan)
    assert b"ship it" in current.read_bytes()


# ---- f2: `eng handoff write` never replaces the handoff of a clone whose ledger has not taken it over ----------------------
def _two_clones(tmp_path):
    from eng_helpers import bare_remote, clone, commit_all, ctl, git, make_repo

    first = make_repo(tmp_path / "first", {".gitignore": "__pycache__/\n", "README.md": "# f\n"})
    assert ctl("eng", "enroll", "--apply", cwd=first).returncode == 0
    commit_all(first, "enroll")
    origin = bare_remote(tmp_path / "origin.git")
    git(first, "remote", "add", "origin", str(origin))
    new = ctl(
        "eng", "work", "new", "W1", "--objective", "greet", "--criterion", "it works", cwd=first
    )
    assert new.returncode == 0, new.stderr
    assert ctl("eng", "handoff", "write", cwd=first).returncode == 0
    commit_all(first, "handoff")
    git(first, "push", "-q", "origin", "main")
    return first, clone(origin, tmp_path / "second")


def _listed(repo: Path) -> list[str]:
    return [
        w["id"] for w in json.loads((repo / "docs/handoff/state.json").read_text("utf-8"))["work"]
    ]


def test_handoff_write_in_a_clone_with_an_empty_ledger_keeps_the_committed_items(tmp_path):
    """R3-FA-1: auto-enrolment opens an empty ledger before the state.json of another machine is looked at."""
    from eng_helpers import ctl

    from claude_hr.eng.ledger import Ledger

    _, second = _two_clones(tmp_path)
    with Ledger.open(second, create=True):
        pass  # what SessionStart's auto-enrolment does: a ledger with no work items
    before = (second / "docs/handoff/state.json").read_bytes()
    run = ctl("eng", "handoff", "write", cwd=second)
    assert run.returncode == 0, (run.stdout, run.stderr)
    assert _listed(second) == ["W1"]
    assert "W1" in (second / "docs/handoff/CURRENT.md").read_text("utf-8")
    assert json.loads(before)["work"][0]["id"] == "W1"
    assert [
        w["id"]
        for w in json.loads(ctl("eng", "work", "list", "--all", "--json", cwd=second).stdout)
    ] == ["W1"]


def test_handoff_write_refuses_to_drop_items_a_non_empty_ledger_lacks(tmp_path):
    from eng_helpers import ctl

    _, second = _two_clones(tmp_path)
    other = ctl("eng", "work", "new", "W9", "--objective", "other", "--criterion", "c", cwd=second)
    assert other.returncode == 0, (
        other.stderr
    )  # the ledger has work, but not W1 of the committed state.json
    before = (second / "docs/handoff/state.json").read_bytes()
    run = ctl("eng", "handoff", "write", cwd=second)
    assert run.returncode == 2 and "W1" in run.stderr and "eng recover" in run.stderr
    assert (
        "open a claude-hr session" not in run.stderr
    )  # R4-F2-3: a session does nothing for a non-empty ledger
    assert (second / "docs/handoff/state.json").read_bytes() == before
    assert ctl("eng", "recover", cwd=second).returncode == 0
    assert ctl("eng", "handoff", "write", cwd=second).returncode == 0
    assert sorted(_listed(second)) == ["W1", "W9"]


def _break_state(repo: Path, edit) -> bytes:
    path = repo / "docs/handoff/state.json"
    data = json.loads(path.read_text("utf-8"))
    edit(data)
    path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    return path.read_bytes()


@pytest.mark.parametrize("ledger", ["other-work", "empty"])
def test_handoff_write_names_why_a_state_json_the_ledger_cannot_take_is_rejected(tmp_path, ledger):
    """R4-F2-4: valid JSON that hydrate rejects: say why, never point to `eng recover` (it fails on the same file)."""
    from eng_helpers import ctl

    from claude_hr.eng.ledger import Ledger

    _, second = _two_clones(tmp_path)
    if ledger == "other-work":
        run = ctl("eng", "work", "new", "W9", "--objective", "o", "--criterion", "c", cwd=second)
        assert run.returncode == 0, run.stderr
    else:
        Ledger.open(second, create=True).close()
    before = _break_state(second, lambda d: d["work"][0].update(revision="x"))
    run = ctl("eng", "handoff", "write", cwd=second)
    assert run.returncode == 2 and "revision" in run.stderr, run.stderr
    assert str(second / "docs" / "handoff" / "state.json") in run.stderr.replace("\\\\", "\\")
    assert "eng recover" not in run.stderr and "open a claude-hr session" not in run.stderr
    assert (
        "delete" not in run.stderr
    )  # R5-F2-3: deleting the file drops the very items the refusal protects
    assert "Repair that file" in run.stderr
    assert (second / "docs/handoff/state.json").read_bytes() == before
    if ledger == "other-work":  # the dry run left no trace in the ledger
        kept = json.loads(ctl("eng", "work", "list", "--all", "--json", cwd=second).stdout)
        assert [w["id"] for w in kept] == ["W9"]


def test_handoff_write_for_a_state_json_of_a_newer_claude_hr_says_upgrade_not_delete(tmp_path):
    """R5-F2-3: a state.json with a higher schema is cured by upgrading; deleting it would replace newer state."""
    from eng_helpers import ctl

    from claude_hr.eng.model import SCHEMA_VERSION

    _, second = _two_clones(tmp_path)
    ctl("eng", "work", "new", "W9", "--objective", "o", "--criterion", "c", cwd=second)
    before = _break_state(second, lambda d: d.update(schema=SCHEMA_VERSION + 1))
    run = ctl("eng", "handoff", "write", cwd=second)
    assert run.returncode == 2, run.stderr
    assert "upgrade claude-hr" in run.stderr and "delete" not in run.stderr
    assert (second / "docs/handoff/state.json").read_bytes() == before


def test_one_junk_entry_in_state_json_does_not_block_the_handoff_write(tmp_path):
    """Missed r3-f2 #5: an entry whose id is no work ID is not a work item the ledger could lack."""
    from eng_helpers import ctl

    _, second = _two_clones(tmp_path)
    run = ctl("eng", "work", "new", "W9", "--objective", "o", "--criterion", "c", cwd=second)
    assert run.returncode == 0, run.stderr
    run = ctl("eng", "recover", cwd=second)
    assert run.returncode == 0, run.stderr
    _break_state(second, lambda d: d["work"].append({"id": "no good/id"}))
    run = ctl("eng", "handoff", "write", cwd=second)
    assert run.returncode == 0, run.stderr
    assert sorted(_listed(second)) == ["W1", "W9"]
