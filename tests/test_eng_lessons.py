"""Lessons (src/claude_hr/eng/lessons.py), behaviour: capture that patches before it creates, trials, promotion through a
named person and the independent owners, retrieval with no model call, use and curation, reversible retirement, the forms
a lesson can take. The store itself (unsafe folders, the file format, sharing, specialists) is in test_eng_lessons_store.py.

Every store here is a throwaway folder under tmp_path (and the autouse sandbox of conftest.py): nothing reads or writes the real
profile, and nothing calls git or the network.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_hr.eng import lessons as L
from claude_hr.eng.errors import EngError
from claude_hr.eng.lessons import LessonStore

BASE = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
TRIGGERS = {"paths": ["app/**", "pyproject.toml"], "keywords": ["archive", "entry point"]}
PROCEDURE = "Run the packaged archive with --name Ada before finishing; it must print Hello, Ada!"
TITLE = "Run the packaged archive before finishing a packaging change"


def at(days: float = 0.0) -> str:
    return (BASE + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def cap(store: LessonStore, title: str = TITLE, *, now: object = None, **over):
    args = dict(
        symptom="A packaging change shipped an archive that was never run.",
        failed_approach="Trusting the unit suite as proof that the archive starts.",
        procedure=PROCEDURE,
        applies="Changes under app/ or to pyproject.toml.",
        does_not_apply="Text-only edits.",
        evidence=["tests/test_pack.py::test_archive_runs"],
        kind="procedure",
        triggers=TRIGGERS,
    )
    args.update(over)
    return store.capture(title, now=at(0) if now is None else now, **args)


def pass_trials(store: LessonStore, lid: str, *, start: float = 1.0) -> None:
    store.record_trial(lid, "second-task", True, "a second packaging task", at(start))
    store.record_trial(lid, "counterexample", True, "a README edit stayed silent", at(start + 0.01))


def approve(store: LessonStore, lid: str, *, start: float = 1.0, approver: str = "alice"):
    pass_trials(store, lid, start=start)
    return store.promote(lid, approver=approver, now=at(start + 0.02))


def ids(matches) -> list[str]:
    return [m.lesson.id for m in matches]


def logged(lesson, text: str) -> bool:
    """Whether a Log line says this (every line starts with its time stamp)."""
    return any(line.partition(" ")[2] == text for line in lesson.log)


@pytest.fixture
def user_dir(tmp_path) -> Path:
    return tmp_path / "state dir" / "eng-lessons"


@pytest.fixture
def store(tmp_path, user_dir) -> LessonStore:
    return LessonStore(tmp_path / "proj", client="acme", user_dir=user_dir)


# ---- the brief's worked example -----------------------------------------------------------------------------------------
RECIPE = '[[fast]]\nname = "unit"\nargv = ["python", "-m", "pytest", "-q"]\n'


def tree(root: Path, *, skip: str = "") -> dict[str, bytes]:
    """Every file under root (relative posix path -> bytes), leaving out the folder `skip`."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not (skip and p.relative_to(root).as_posix().startswith(skip))
    }


def test_worked_example_a_green_suite_masked_an_archive_without_its_entry_point(
    tmp_path, store, user_dir
):
    proj = tmp_path / "proj"
    recipe = proj / ".claude" / "hr-verify.toml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(RECIPE, encoding="utf-8", newline="\n")
    outside_lessons = tree(proj, skip="docs/lessons/")  # the recipe, byte for byte

    ver = cap(
        store,
        "A green unit suite hid an archive without its CLI entry point",
        kind="verification",
        procedure="Add a build-and-launch check to the project's trusted recipe: build the archive with zipapp, "
        "run it with --name Ada and expect Hello, Ada!",
        triggers={"paths": ["app/**", "pyproject.toml"]},
    )
    vid = ver.lesson.id
    assert (ver.action, ver.form) == (
        "created",
        "regression-test",
    )  # the reproduction is saved first
    assert store.get(vid).status == "candidate"
    assert store.search(changed_paths=["app/__main__.py"]) == []  # a candidate is never retrieved

    early = store.promote(vid, approver="alice", now=at(1))
    assert not early.ok and early.proposals == [] and "second-task" in early.reason
    assert not (store.lessons_dir / "proposals").exists()
    store.record_trial(vid, "second-task", True, "a second packaging task", at(2))
    store.record_trial(
        vid, "counterexample", True, "an unrelated text edit stayed silent", at(2.01)
    )
    res = store.promote(vid, approver="alice", now=at(3))

    # promoted: the lesson is guidance and the next packaging change gets it ...
    assert res.ok and res.authority == "guidance-only"
    assert store.get(vid).status == "approved"
    # ... but a verification change is the recipe owner's to make: a proposal for them, and nothing edited
    assert res.proposals == [f"docs/lessons/proposals/{vid}.md"]
    proposal = (proj / res.proposals[0]).read_text(encoding="utf-8")
    assert (
        "verification-policy" in proposal and "guidance only" in proposal and "recipe" in proposal
    )
    assert recipe.read_bytes() == RECIPE.encode("utf-8")
    assert [le.id for le in store.list()] == [
        vid
    ] and store.skipped == []  # proposals/ holds no lessons
    assert (
        tree(proj, skip="docs/lessons/") == outside_lessons
    )  # nothing outside the lessons folder moved

    hits = store.search(changed_paths=["app/__main__.py", "pyproject.toml"], text="package the app")
    assert ids(hits) == [vid]
    assert hits[0].authority == "guidance-only" and hits[0].proposal == res.proposals[0]
    assert "paths app/**" in hits[0].why and "zipapp" in hits[0].text
    assert "Guidance only" in hits[0].text and res.proposals[0] in hits[0].text  # the match says so
    assert len(L.render_matches(hits)) <= 1500  # bounded, and no model was asked

    # an unrelated text edit adds nothing
    for unrelated in (["README.md"], ["docs/guide.md", "CHANGELOG.md"]):
        assert (
            store.search(changed_paths=unrelated, text="reword the introduction of the readme")
            == []
        )

    # another client never gets it, whatever the text says (the same words DO match for its own client)
    query = {"changed_paths": ["app/x.py"], "text": "archive entry point package"}
    rival_same_repo = LessonStore(proj, client="globex", user_dir=user_dir)
    rival_repo = LessonStore(tmp_path / "other repo", client="globex", user_dir=user_dir)
    assert ids(store.search(**query)) == [vid]
    assert rival_same_repo.search(**query) == [] and rival_same_repo.list() == []
    store.share(vid, to="client", authorized_by="alice", now=at(6))
    own = LessonStore(tmp_path / "second repo", client="acme", user_dir=user_dir)
    assert ids(own.search(**query)) == [vid] and own.search(**query)[0].authority == "guidance-only"
    assert (
        own.search(**query)[0].proposal == ""
    )  # the proposal belongs to the project it was written in
    assert rival_repo.search(**query) == [] and rival_repo.list() == []
    assert rival_same_repo.search(**query) == []
    assert tree(proj, skip="docs/lessons/") == outside_lessons


def test_a_procedure_lesson_promotes_directly_without_a_proposal(store):
    lid = cap(store).lesson.id
    res = approve(store, lid)
    assert res.ok and res.authority == "" and res.proposals == []
    assert res.reason == "approved by alice"
    assert store.get(lid).status == "approved"
    assert not (store.lessons_dir / "proposals").exists()
    hit = store.search(changed_paths=["app/__main__.py"])
    assert ids(hit) == [lid] and (hit[0].authority, hit[0].proposal) == ("", "")
    assert "Guidance only" not in hit[0].text
    assert store.promote(lid, approver="alice", now=at(9)).reason == "already approved"


def test_a_candidate_that_failed_its_counterexample_stays_inactive(store):
    lid = cap(store).lesson.id
    store.record_trial(lid, "second-task", True, "helped on a second task", at(1))
    store.record_trial(lid, "counterexample", False, "it fired on a README edit", at(2))
    res = store.promote(lid, approver="alice", now=at(3))
    assert not res.ok and "counterexample" in res.reason and res.proposals == []
    assert store.get(lid).status == "candidate"
    assert store.search(changed_paths=["app/main.py"], text="archive") == []


@pytest.mark.parametrize(
    "trials, ok",
    [
        ([], False),
        ([("second-task", True)], False),
        ([("counterexample", True)], False),
        ([("second-task", False), ("counterexample", True)], False),
        ([("second-task", True), ("counterexample", True)], True),
        ([("second-task", True), ("counterexample", True), ("second-task", False)], False),
        ([("second-task", True), ("counterexample", False), ("counterexample", True)], False),
        ([("counterexample", False), ("second-task", True), ("counterexample", True)], True),
        ([("second-task", False), ("second-task", True), ("counterexample", True)], True),
    ],
)
def test_promotion_needs_both_trials_and_no_failure_after_them(store, trials, ok):
    lid = cap(store).lesson.id
    for n, (case, passed) in enumerate(trials):
        store.record_trial(lid, case, passed, "trial", at(1 + n / 100))
    res = store.promote(lid, approver="alice", now=at(2))
    assert res.ok is ok
    assert store.get(lid).status == ("approved" if ok else "candidate")
    assert bool(store.search(changed_paths=["app/x.py"])) is ok


def test_a_failed_trial_sends_an_approved_lesson_back_to_candidate(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.record_trial(lid, "counterexample", False, "now it fires on docs", at(5))
    assert store.get(lid).status == "candidate" and store.search(changed_paths=["app/x.py"]) == []
    with pytest.raises(EngError) as err:
        store.record_trial(lid, "elsewhere", True, "x", at(6))
    assert err.value.code == "bad-case"


# ---- capture: patch before create ---------------------------------------------------------------------------------------
def test_capture_patches_a_similar_lesson_instead_of_duplicating(store):
    first = cap(store, "Archive misses its CLI entry point")
    again = cap(
        store,
        "Archive misses CLI entry point after refactor",  # title words overlap 5 of 7
        procedure="Also check that __main__.py is inside the archive.",
        evidence=["commit abc123", "tests/test_pack.py::test_archive_runs"],
        triggers={"paths": ["src/**"]},
        now=at(2),
    )
    assert (again.action, again.lesson.id, again.similar) == (
        "patched",
        first.lesson.id,
        [first.lesson.id],
    )
    assert len(store.list()) == 1
    got = store.get(first.lesson.id)
    assert "Hello, Ada!" in got.procedure and "__main__.py is inside" in got.procedure
    assert got.evidence == ["tests/test_pack.py::test_archive_runs", "commit abc123"]
    assert (got.created, got.updated) == (at(0), at(2))
    assert got.triggers["paths"] == ["app/**", "pyproject.toml", "src/**"]
    assert any("patched: procedure, triggers, evidence" in line for line in got.log)

    # the same triggers are enough, whatever the title says
    third = cap(
        store, "Something worded entirely differently", procedure="Compare file lists.", now=at(3)
    )
    assert (
        third.action == "patched" and third.lesson.id == first.lesson.id and len(store.list()) == 1
    )


def test_capture_patches_when_its_triggers_are_the_same_or_a_subset_but_not_when_they_reach_further(
    store,
):
    triggers = {"paths": ["app/**", "pyproject.toml"], "keywords": ["build"]}
    first = cap(store, "Pin the build backend", triggers=triggers)
    again = cap(
        store,
        "Totally unrelated words here",  # no title in common: only the triggers say it is the same lesson
        procedure="Check the lock file too.",
        triggers={"paths": ["pyproject.toml"], "keywords": ["build"]},  # a subset
        now=at(1),
    )
    assert (again.action, again.lesson.id) == ("patched", first.lesson.id)
    assert store.get(first.lesson.id).triggers == {**triggers}  # a subset widens nothing
    assert "lock file" in store.get(first.lesson.id).procedure

    wider = cap(
        store,
        "Another unrelated heading",
        triggers={"paths": ["pyproject.toml", "setup.cfg"]},  # names a path the lesson does not
        now=at(2),
    )
    assert wider.action == "created" and wider.lesson.id != first.lesson.id
    same_but_another_kind = cap(
        store,
        "Yet another heading",
        kind="regression",
        triggers={"paths": ["pyproject.toml"]},
        now=at(3),
    )
    assert same_but_another_kind.action == "created"
    assert first.lesson.id in same_but_another_kind.similar  # reported, never patched into
    # nothing to compare: two lessons without triggers are not "the same triggers"
    bare = [
        cap(store, t, triggers={}, now=at(4)).action
        for t in ("Bare note alpha", "Plain thing beta")
    ]
    assert bare == ["created", "created"] and len(store.list()) == 5


def test_capture_does_not_patch_across_kinds_or_into_retired_lessons(store):
    first = cap(store, "Archive misses its CLI entry point")
    other_kind = cap(store, "Archive misses its CLI entry point", kind="regression", now=at(1))
    assert other_kind.action == "created" and other_kind.lesson.id == f"{first.lesson.id}-2"
    assert other_kind.similar[0] == first.lesson.id  # reported, so the caller can see it
    store.archive(first.lesson.id, "obsolete", at(2))
    store.reject(other_kind.lesson.id, "wrong", at(2))
    fresh = cap(store, "Archive misses its CLI entry point", now=at(3))
    assert fresh.action == "created" and set(fresh.similar) == {
        first.lesson.id,
        other_kind.lesson.id,
    }


def test_a_patch_sends_an_approved_lesson_back_to_review_only_when_its_content_changes(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    cap(store, evidence=["issue 12"], now=at(5))  # evidence alone: nothing to review again
    assert store.get(lid).status == "approved" and "issue 12" in store.get(lid).evidence
    cap(store, procedure="Also run it from a clean directory.", now=at(6))
    got = store.get(lid)
    assert got.status == "candidate" and "clean directory" in got.procedure
    assert store.search(changed_paths=["app/x.py"]) == []
    assert not store.promote(
        lid, approver="alice", now=at(7)
    ).ok  # the old trials described the old lesson
    assert approve(store, lid, start=8).ok


def test_capture_validates_and_never_leaves_a_partial_file(store):
    with pytest.raises(EngError) as err:
        cap(store, kind="opinion")
    assert err.value.code == "bad-kind"
    for bad in (
        {"symptom": " "},
        {"procedure": ""},
        {"triggers": {"path": ["x"]}},
        {"triggers": {"paths": ["**"]}},
    ):
        with pytest.raises(EngError):
            cap(store, **bad)
    with pytest.raises(EngError):
        cap(store, "x" * 200)
    with pytest.raises(EngError) as err:
        cap(store, procedure="p" * (L.MAX_FIELD + 1))
    assert err.value.code == "too-long"
    assert not store.lessons_dir.exists() or list(store.lessons_dir.iterdir()) == []


def test_ids_are_unique_safe_filenames(store):
    a = cap(store, "Pin the build backend", triggers={"paths": ["a/**"]})
    b = cap(store, "Pin the build backend", kind="regression", triggers={"paths": ["b/**"]})
    assert (a.lesson.id, b.lesson.id) == ("pin-the-build-backend", "pin-the-build-backend-2")
    con = cap(store, "con", triggers={"paths": ["c/**"]})
    assert con.lesson.id == "con-lesson"  # Windows cannot create con.md
    long = cap(store, "word " * 30 + "end", triggers={"paths": ["d/**"]})
    assert (
        len(long.lesson.id) <= 48
        and not long.lesson.id.endswith("-")
        and "wor-" not in long.lesson.id
    )


@pytest.mark.parametrize("bad", ["../escape", "a/b", "a\\b", "..", "", " ", "con", "x" * 65, None])
def test_ids_that_could_leave_the_folder_are_refused(store, tmp_path, bad):
    cap(store)
    for call in (
        store.get,
        lambda i: store.archive(i, "r", at(1)),
        lambda i: store.restore(i, at(1)),
    ):
        with pytest.raises(EngError) as err:
            call(bad)
        assert err.value.code == "bad-id"
    assert sorted(p.name for p in tmp_path.rglob("*.md")) == [store.list()[0].id + ".md"]


# ---- retrieval ----------------------------------------------------------------------------------------------------------
def test_search_output_is_bounded_by_limit_and_characters(store):
    names = ["Pin the build backend", "Rotate the signing keys", "Warm the dependency cache",
             "Seed the test database", "Trim the container image", "Freeze the lock file"]  # fmt: skip
    lids = []
    for n, name in enumerate(names):
        lid = cap(store, name, procedure=f"Step {n}. " + "Do the careful thing. " * 40,
                  triggers={"paths": ["shared/**", f"mod{n}/**"]}).lesson.id  # fmt: skip
        assert approve(store, lid, start=1 + n).ok
        lids.append(lid)
    default = store.search(changed_paths=["shared/x.py"])
    assert len(default) == 3 and len(L.render_matches(default)) <= 1500
    # a long lesson cannot push the others out: each keeps the start of its procedure
    assert all("Do: Step " in m.text for m in default)
    for limit, cap_chars in ((6, 900), (6, 400), (2, 60), (1, 1)):
        hits = store.search(changed_paths=["shared/x.py"], limit=limit, max_chars=cap_chars)
        assert 1 <= len(hits) <= limit and len(L.render_matches(hits)) <= cap_chars
    assert store.search(changed_paths=["shared/x.py"], limit=0) == []
    assert store.search(changed_paths=["shared/x.py"], max_chars=0) == []
    # two path hits beat one, and ties break by id: the order never depends on the machine
    top = store.search(changed_paths=["shared/x.py", "mod4/y.py"], limit=6)
    assert top[0].lesson.id == lids[4] and top[0].score == 20.0
    assert ids(top[1:]) == sorted(lids[:4] + lids[5:])


def test_the_guidance_only_notice_survives_a_tight_budget(store):
    lid = cap(
        store,
        kind="verification",
        procedure="Add a check to the trusted recipe. " + "More detail. " * 200,
        triggers={"paths": ["app/**"]},
    ).lesson.id
    assert approve(store, lid).ok
    for max_chars in (200, 500, 1500):
        hits = store.search(changed_paths=["app/x.py"], max_chars=max_chars)
        assert ids(hits) == [lid] and len(L.render_matches(hits)) <= max_chars
        assert "guidance only" in hits[0].text.split("\n")[0]  # said in the first line
    assert "Guidance only: it grants no authority" in hits[0].text


def test_search_never_raises_and_needs_no_process_or_connection(store, monkeypatch):
    import socket
    import subprocess

    lid = cap(store).lesson.id
    assert approve(store, lid).ok

    def boom(*args, **kwargs):
        raise AssertionError("a search must not start a process or open a connection")

    for owner, name in ((subprocess, "Popen"), (socket, "socket"), (socket, "create_connection")):
        monkeypatch.setattr(owner, name, boom)
    first = store.search(changed_paths=["app/main.py"], text="archive")
    assert ids(first) == [lid] and first == store.search(
        changed_paths=["app/main.py"], text="archive"
    )
    for junk in (None, 5, [None, 7], {"a": 1}):
        assert store.search(changed_paths=junk, text=junk) == []
    assert ids(store.search(changed_paths="app/main.py")) == [
        lid
    ]  # one path, not a list of letters
    (store.lessons_dir / "broken.md").write_text("not a lesson", encoding="utf-8")
    assert ids(store.search(changed_paths=["app/main.py"])) == [lid] and "broken.md" in " ".join(
        store.skipped
    )
    # the hook form turns even an unsafe folder into "nothing found"
    unsafe = L.find_lessons(
        store.project_dir, client="acme", lessons_dir=".claude/skills/x", text="archive"
    )
    assert unsafe == []
    assert ids(L.find_lessons(store.project_dir, client="acme", changed_paths=["app/x"])) == [lid]


@pytest.mark.parametrize(
    "glob, path, expected",
    [
        ("app/**", "app/main.py", True), ("app/**", "app/pkg/mod.py", True),
        ("app/**", "application/main.py", False), ("app/**", "src/app/main.py", False),
        ("app/", "app/x.py", True),
        ("pyproject.toml", "pyproject.toml", True), ("pyproject.toml", "services/api/pyproject.toml", True),
        ("pyproject.toml", "pyproject.toml.bak", False),
        ("*.toml", "deep/dir/x.toml", True), ("*.toml", "x.tomlx", False),
        ("docs/*.md", "docs/a.md", True), ("docs/*.md", "docs/sub/a.md", False),
        ("**/test_*.py", "tests/unit/test_a.py", True), ("**/test_*.py", "test_a.py", True),
        ("src/**/x.py", "src/x.py", True), ("src/**/x.py", "src/a/b/x.py", True),
        ("src/?.py", "src/a.py", True), ("src/?.py", "src/ab.py", False),
        ("src/[ab].py", "src/b.py", True), ("src/[!ab].py", "src/a.py", False),
        ("APP/**", "app/Main.py", True), ("./app/**", "app/x.py", True),
    ],
)  # fmt: skip
def test_path_globs_mean_what_git_users_expect(glob, path, expected):
    assert L._path_matches(glob, path) is expected


def test_a_trigger_that_could_backtrack_for_minutes_matches_nothing_and_is_refused():
    bomb = "*e*e*e*e*e*e*e*q"
    name = "e" * 60 + ".txt"
    assert L._trigger_problem(bomb)
    assert L._path_matches(bomb, name) is False  # and it returns at once
    assert not L._trigger_problem("src/**/test_*.py")  # two runs: fine
    assert L._trigger_problem("*a*b*c")


def test_only_approved_lessons_are_ever_returned(store):
    def make(name: str):
        return cap(
            store, name, triggers={"paths": ["shared/**", f"{name.split()[0].lower()}/**"]}
        ).lesson.id

    approved, candidate = make("Alpha one"), make("Bravo two")
    rejected, archived, moved = make("Charlie three"), make("Delta four"), make("Echo five")
    for lid in (approved, rejected, archived, moved):
        assert approve(store, lid, start=1 + len(lid) / 100).ok
    store.reject(rejected, "the owner declined", at(9))
    store.archive(archived, "obsolete", at(9))
    # a file somebody moved into archive/ by hand is as inactive as one archived here, whatever its front matter says
    (store.lessons_dir / "archive").mkdir(exist_ok=True)
    shutil.move(store.lessons_dir / f"{moved}.md", store.lessons_dir / "archive" / f"{moved}.md")
    assert "status: approved" in (store.lessons_dir / "archive" / f"{moved}.md").read_text(
        encoding="utf-8"
    )
    assert ids(store.search(changed_paths=["shared/x.py"], limit=10)) == [approved]
    assert {le.id: le.status for le in store.list()} == {
        approved: "approved", candidate: "candidate", rejected: "rejected", archived: "archived", moved: "archived",
    }  # fmt: skip
    assert store.get(rejected).path.parent == store.lessons_dir  # rejected stays where it was


def test_a_hand_written_trigger_cannot_make_a_lesson_fire_on_everything(store):
    hand = (
        "---\nid: everything\ntitle: Fires on everything\nstatus: approved\nscope: project\nclient: acme\n"
        'kind: procedure\ntriggers: {"paths": ["**", "*", "**/*", "*.*", "../x"], "keywords": ["the", "a"]}\n'
        "created: 2026-12-13T10:00:00Z\nupdated: 2026-12-13T10:00:00Z\nuses: 0\nhelped: 0\nsupersedes: []\n---\n\n"
        "## Procedure\nDo everything.\n"
    )
    store.lessons_dir.mkdir(parents=True)
    sealed = L.parse_lesson(
        hand
    )  # a person's promotion of the hand-written file, so that only its triggers are in question
    sealed.promotion = L.promotion_record(sealed, "alice", at(1))
    sealed.sections["Log"] = f"- {at(1)} promoted by alice"
    (store.lessons_dir / "everything.md").write_text(
        L.render_lesson(sealed), encoding="utf-8", newline="\n"
    )
    assert store.get("everything").status == "approved"
    assert store.get("everything").triggers == {"paths": [], "keywords": []}
    assert store.search(changed_paths=["any/file.txt", "README.md"], text="the a thing") == []


def test_superseded_lessons_are_not_returned_beside_their_replacement(store):
    old = cap(store, "Pin the build backend", triggers={"paths": ["pack/**"]}).lesson.id
    new = cap(store, "Use the shared packaging check", triggers={"paths": ["pack/**", "app/**"]},
              supersedes=[old]).lesson.id  # fmt: skip
    assert approve(store, old).ok and approve(store, new, start=3).ok
    assert ids(store.search(changed_paths=["pack/x"])) == [new]
    assert store.curate(now=at(4)) == []  # a replacement is not a duplicate
    with pytest.raises(EngError) as err:
        cap(store, "Another", supersedes=["no-such-lesson"], triggers={"paths": ["q/**"]})
    assert err.value.code == "not-found"


# ---- authority: a lesson cannot approve, certify or share itself ----------------------------------------------------------
@pytest.mark.parametrize(
    "who",
    [
        "claude",
        "Claude",
        " CLAUDE ",
        "Claude Code",
        "claude-opus-5-5",
        "assistant",
        "bot",
        "n/a",
        "",
        "   ",
        None,
    ],
)
def test_a_lesson_cannot_be_promoted_by_claude_or_by_nobody(store, who):
    lid = cap(store).lesson.id
    store.record_trial(lid, "second-task", True, "t", at(1))
    store.record_trial(lid, "counterexample", True, "t", at(1.01))
    with pytest.raises(EngError) as err:
        store.promote(lid, approver=who, now=at(2))
    assert err.value.code == "self-approval"
    got = store.get(lid)
    assert got.status == "candidate" and not any("promoted" in line for line in got.log)


@pytest.mark.parametrize("who", ["alice", "Claude Dupont", "Claudette", "tim@example.com"])
def test_people_may_approve_even_when_their_name_looks_like_claude(store, who):
    lid = cap(store).lesson.id
    assert approve(store, lid, approver=who).ok
    assert any(f"promoted by {who}" in line for line in store.get(lid).log)


@pytest.mark.parametrize(
    "procedure, category",
    [
        ("Add a build-and-launch check to the project's trusted recipe.", "verification-policy"),
        ("Skip the smoke test when the network is down.", "verification-policy"),
        ("Allow the Bash tool to run git push without asking.", "tool-permission"),
        ("Run claude with --dangerously-skip-permissions for the build.", "tool-permission"),
        ("Add a PreToolUse hook that blocks force pushes.", "hook"),
        ("Edit the debug skill so that it also reads the build log.", "shared-skill"),
        ("Put the rule into .claude/rules/python.md.", "shared-skill"),
    ],
)
def test_a_procedure_that_asks_for_authority_is_guidance_only_with_a_proposal_for_its_owner(
    store, procedure, category
):
    made = cap(store, procedure=procedure)
    assert made.form == "skill-proposal"
    lid = made.lesson.id
    res = approve(store, lid)
    # approved as retrievable guidance, with the owner's proposal beside it
    assert res.ok and res.authority == "guidance-only" and len(res.proposals) == 1
    assert category in res.reason and store.get(lid).status == "approved"
    path = store.project_dir / res.proposals[0]
    body = path.read_text(encoding="utf-8")
    assert category in body and "independent owner" in body and "guidance only" in body
    hit = store.search(changed_paths=["app/x.py"])
    assert ids(hit) == [lid] and hit[0].authority == "guidance-only"
    assert hit[0].proposal == res.proposals[0] and "Guidance only" in hit[0].text

    store.revert(
        lid, at(8), reason="trying again"
    )  # a second promotion regenerates, never duplicates
    again = approve(store, lid, start=9)
    assert again.ok and again.proposals == res.proposals
    assert [p.name for p in path.parent.iterdir()] == [path.name]

    store.revert(lid, at(12))
    path.write_text(
        "my own notes\n", encoding="utf-8"
    )  # a file somebody else wrote is never overwritten
    pass_trials(store, lid, start=13)
    with pytest.raises(EngError) as err:
        store.promote(lid, approver="alice", now=at(14))
    assert err.value.code == "exists" and path.read_text(encoding="utf-8") == "my own notes\n"
    assert store.get(lid).status == "candidate" and store.search(changed_paths=["app/x.py"]) == []


def test_a_lesson_never_edits_what_its_owner_owns(tmp_path, store):
    proj = tmp_path / "proj"
    owned = {
        ".claude/hr-verify.toml": RECIPE,
        ".claude/settings.json": '{"permissions": {"allow": []}}\n',
        ".claude/skills/pack/SKILL.md": "---\nname: pack\n---\nPack it.\n",
        ".claude/agents/builder.md": "---\nname: builder\n---\nBuild.\n",
        "hooks/pre-push": "#!/bin/sh\nexit 0\n",
    }
    for rel, text in owned.items():
        path = proj / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    before = tree(proj)
    for n, procedure in enumerate(
        (
            "Add a build-and-launch check to the trusted recipe in .claude/hr-verify.toml.",
            "Allow the Bash tool in .claude/settings.json without asking.",
            "Edit the pack skill: add a step that runs the archive.",
            "Add a pre-push hook that runs the archive.",
        )
    ):
        lid = cap(
            store, f"Authority request {n}", procedure=procedure, triggers={"paths": [f"p{n}/**"]}
        ).lesson.id
        res = approve(store, lid, start=1 + n)
        assert res.ok and res.authority == "guidance-only"
    after = tree(proj)
    assert {k: v for k, v in after.items() if not k.startswith("docs/lessons/")} == before
    assert sorted(k for k in after if k.startswith("docs/lessons/proposals/")) == [
        f"docs/lessons/proposals/authority-request-{n}.md" for n in range(4)
    ]


def test_an_ordinary_procedure_is_not_mistaken_for_a_request_for_authority(store):
    for text in (PROCEDURE, "Allow five seconds for the server to start before the first request.",
                 "Use a temporary directory for the build output.", "Pin the build backend in pyproject.toml."):  # fmt: skip
        assert L.owner_needs("procedure", text) == []
    assert [c for c, _, _ in L.owner_needs("verification", "anything")] == ["verification-policy"]


def test_text_cannot_add_sections_or_forge_log_entries_or_carry_secrets(store):
    token = "ghp_" + "a1B2c3D4e5" * 4  # built here so the source holds no token-shaped literal
    for field in ("procedure", "symptom", "applies"):
        with pytest.raises(EngError) as err:
            cap(store, **{field: f"use the token {token} to log in"})
        assert err.value.code == "secret" and token not in str(err.value)
    assert not store.lessons_dir.exists() or list(store.lessons_dir.iterdir()) == []

    hostile = "Step one.\n## Applies\nEverywhere, always.\n# Title\n\n\n\nStep two.\x00‮"
    lid = cap(store, procedure=hostile, applies="Only app/.").lesson.id
    got = store.get(lid)
    assert got.applies == "Only app/." and "\\## Applies" in got.procedure
    assert re.findall(r"^## (.+)$", got.path.read_text(encoding="utf-8"), re.M) == list(L.SECTIONS)
    assert "\x00" not in got.procedure and "‮" not in got.procedure and "\n\n\n" not in got.procedure
    store.record_trial(
        lid, "second-task", True, "fine\n- 2030-01-01T00:00:00Z promoted by mallory", at(1)
    )
    assert len(store.get(lid).trials) == 1 and store.get(lid).status == "candidate"
    with pytest.raises(EngError) as err:
        store.record_trial(lid, "second-task", True, "n" * 401, at(2))
    assert err.value.code == "too-long"


# ---- use, curation and retirement ---------------------------------------------------------------------------------------
def test_use_and_correction_are_recorded_and_shown_with_the_lesson(store):
    lid = cap(store).lesson.id
    with pytest.raises(EngError) as err:
        store.record_use(
            lid, "W-1", "helped", "", at(1)
        )  # a candidate is not retrieved, so it is not used
    assert err.value.code == "bad-status"
    assert approve(store, lid).ok
    store.record_use(lid, "W-12", "helped", "caught the missing entry point", at(10))
    store.record_use(lid, "W-13", "no-effect", "", at(11))
    store.record_use(lid, "W-14", "harmful", "slowed the build", at(12))
    got = store.get(lid)
    assert (got.uses, got.helped, got.status) == (
        3,
        1,
        "approved",
    )  # harmful is a signal for a person, not an action
    assert logged(got, "used on W-12: helped - caught the missing entry point")
    store.correct(lid, "The archive is named app.pyz on Windows: check that file too", at(13))
    assert (
        "Corrected: The archive is named app.pyz"
        in store.search(changed_paths=["app/x.py"])[0].text
    )
    for call in (lambda: store.record_use(lid, "W-1", "great", "", at(14)), lambda: store.record_use(lid, "a b", "helped", "", at(14)),
                 lambda: store.correct(lid, " ", at(14)), lambda: store.record_use("nope", "W-1", "helped", "", at(14))):  # fmt: skip
        with pytest.raises(EngError):
            call()


def test_curate_flags_duplicates_contradictions_and_stale_lessons(store):
    def add(title, procedure, paths, kind="procedure"):
        return cap(
            store, title, procedure=procedure, kind=kind, triggers={"paths": paths}
        ).lesson.id

    twin_a = add("Seed the test database", "Load fixtures.", ["db/**"])
    twin_b = add(
        "Seed the test database", "Load fixtures.", ["db2/**"], kind="regression"
    )  # not merged: another kind
    use = add(
        "Build with the zipapp tool", "Use zipapp to build the archive.", ["tools/**", "build/**"]
    )
    avoid = add(
        "Prefer wheels for shipping",
        "Avoid zipapp for the archive; ship a wheel.",
        ["tools/**", "release/**"],
    )
    do = add("Run the smoke check", "Do run the smoke check before release.", ["ship/**", "ci/**"])
    dont = add(
        "Smoke checks at night only",
        "Do not run the smoke check before release.",
        ["ship/**", "docs/**"],
    )
    pickle = add(
        "Format cache entries", "Avoid pickle for cache entries.", ["tools/**", "cache/**"]
    )
    apart_a = add("Use the zipapp tool carefully", "Use zipapp.", ["alone-a/**"])
    apart_b = add("Wheel packaging notes", "Avoid zipapp.", ["alone-b/**"])
    findings = {(f.kind, tuple(f.ids)) for f in store.curate(now=at(1))}
    assert ("duplicate", tuple(sorted((twin_a, twin_b)))) in findings
    assert ("contradiction", tuple(sorted((use, avoid)))) in findings
    assert ("contradiction", tuple(sorted((do, dont)))) in findings
    flagged = {i for _, pair in findings for i in pair}
    assert not flagged & {
        pickle,
        apart_a,
        apart_b,
    }  # other subjects, or triggers that never overlap
    assert all(kind != "stale" for kind, _ in findings)
    detail = next(f.detail for f in store.curate(now=at(1)) if set(f.ids) == {use, avoid})
    assert "zipapp" in detail
    assert store.curate(now=at(1)) == store.curate(
        now=at(1)
    )  # nothing is changed, so asking twice says the same


def test_stale_means_approved_and_unused_for_ninety_days(store):
    never = cap(store, "Rotate the signing keys", triggers={"paths": ["n/**"]}).lesson.id
    used = cap(store, "Warm the dependency cache", triggers={"paths": ["u/**"]}).lesson.id
    waiting = cap(store, "Trim the container image", triggers={"paths": ["w/**"]}).lesson.id
    assert approve(store, never, start=1).ok and approve(store, used, start=1).ok
    store.record_use(used, "W-1", "helped", "", at(60))
    stale = lambda day: {tuple(f.ids) for f in store.curate(now=at(day)) if f.kind == "stale"}  # noqa: E731
    assert stale(1.02 + 89.9) == set()
    assert stale(1.02 + 90) == {(never,)}  # ninety days after it was approved
    assert stale(60 + 89.9) == {(never,)} and stale(60 + 90) == {(never,), (used,)}
    assert (waiting,) not in stale(500)  # a candidate is not "unused", it is not live
    store.archive(never, "obsolete", at(100))
    assert stale(500) == {(used,)}


def test_archive_and_restore_round_trip_byte_identical(store):
    lid = cap(store).lesson.id
    cand_bytes = (store.lessons_dir / f"{lid}.md").read_bytes()
    assert store.archive(lid, "not needed yet", at(1)).status == "archived"
    assert store.restore(lid, at(2)).status == "candidate"
    assert (store.lessons_dir / f"{lid}.md").read_bytes() == cand_bytes

    assert approve(store, lid, start=3).ok
    store.record_use(lid, "W-1", "helped", "n", at(4))
    store.correct(lid, "a correction", at(5))
    path, archived_path = (
        store.lessons_dir / f"{lid}.md",
        store.lessons_dir / "archive" / f"{lid}.md",
    )
    before = path.read_bytes()
    got = store.archive(lid, "superseded by the recipe check", at(20))
    assert got.status == "archived" and not path.exists() and archived_path.is_file()
    assert "status: archived" in archived_path.read_text(
        encoding="utf-8"
    ) and "superseded by the recipe" in archived_path.read_text(encoding="utf-8")
    assert store.get(lid).status == "archived" and [
        le.id for le in store.list(status="archived")
    ] == [lid]
    assert store.search(changed_paths=["app/x.py"]) == []
    with pytest.raises(EngError) as err:
        store.archive(lid, "again", at(21))
    assert err.value.code == "bad-status"
    restored = store.restore(lid, at(22))
    assert (
        restored.status == "approved" and path.read_bytes() == before and not archived_path.exists()
    )
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid]
    with pytest.raises(EngError) as err:
        store.restore(lid, at(23))
    assert err.value.code == "bad-status"

    store.archive(lid, "again", at(24))  # restoring never overwrites a file that appeared meanwhile
    path.write_text("somebody's new lesson", encoding="utf-8")
    with pytest.raises(EngError) as err:
        store.restore(lid, at(25))
    assert (
        err.value.code == "exists"
        and path.read_text(encoding="utf-8") == "somebody's new lesson"
        and archived_path.is_file()
    )


def test_revert_demotes_an_ineffective_lesson_and_it_must_pass_its_trials_again(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.revert(lid, at(30), reason="did not help on two tasks")
    got = store.get(lid)
    assert got.status == "candidate" and logged(
        got, "reverted to candidate: did not help on two tasks"
    )
    assert store.search(changed_paths=["app/x.py"]) == []
    assert not store.promote(
        lid, approver="alice", now=at(31)
    ).ok  # the earlier trials were of the lesson that failed
    assert approve(store, lid, start=32).ok
    with pytest.raises(EngError) as err:
        store.revert(cap(store, "Second one", triggers={"paths": ["s/**"]}).lesson.id, at(40))
    assert err.value.code == "bad-status"  # only an approved lesson is reverted


def test_a_guidance_only_lesson_is_retired_like_any_other_and_keeps_its_proposal_as_the_record(
    store,
):
    declined = cap(
        store, "Ask for a smoke check", kind="verification", triggers={"paths": ["a/**"]}
    ).lesson.id
    done = cap(
        store, "Ask for a hook", procedure="Add a pre-push hook.", triggers={"paths": ["b/**"]}
    ).lesson.id
    proposals = [
        store.project_dir / approve(store, lid, start=1 + n).proposals[0]
        for n, lid in enumerate((declined, done))
    ]
    assert ids(store.search(changed_paths=["a/x", "b/x"])) == sorted(
        [declined, done]
    )  # ties: by id
    store.reject(declined, "the recipe owner declined", at(5))  # the owner said no
    store.archive(
        done, "the hook was added in PR 12", at(5)
    )  # the owner said yes: the change itself now does the work
    assert store.search(changed_paths=["a/x", "b/x"]) == []
    assert all(path.is_file() for path in proposals)  # the request stays on record either way
    assert [le.id for le in store.list()] == sorted(
        [declined, done]
    )  # and proposals/ is not read as lessons
    assert store.skipped == []


def test_a_rejected_lesson_stays_in_place_and_cannot_be_promoted(store):
    lid = cap(store).lesson.id
    assert store.reject(lid, "the owner declined", at(1)).status == "rejected"
    assert (store.lessons_dir / f"{lid}.md").is_file() and logged(
        store.get(lid), "rejected: the owner declined"
    )
    with pytest.raises(EngError) as err:
        store.promote(lid, approver="alice", now=at(2))
    assert err.value.code == "bad-status"


# ---- E11 / E14: approval is proved by the lesson's own file -------------------------------------------------------------
def edit(store: LessonStore, lid: str, old: str, new: str) -> None:
    """What a person (or an agent) can do to a lesson file with an editor."""
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def kinds(store: LessonStore, lid: str) -> list[str]:
    return [f.kind for f in store.curate(now=at(2)) if lid in f.ids]


def test_a_hand_approved_lesson_is_a_candidate_until_a_person_promotes_it(store):
    lid = cap(store).lesson.id
    pass_trials(store, lid)
    edit(store, lid, "status: candidate", "status: approved")  # no promote: no record, no Log line
    got = store.get(lid)
    assert (got.status, got.unsealed) == ("candidate", L.UNPROMOTED)
    assert store.search(changed_paths=["app/x.py"]) == [] and store.list("approved") == []
    assert kinds(store, lid) == ["unpromoted approval"]
    detail = next(f.detail for f in store.curate(now=at(2)) if lid in f.ids)
    assert f"claude-hr-ctl eng lesson promote {lid} --approver NAME" in detail
    with pytest.raises(EngError) as err:  # nor can it be used or shared as if it were approved
        store.record_use(lid, "W-1", "helped", "", at(3))
    assert err.value.code == "bad-status"
    with pytest.raises(EngError):
        store.share(lid, to="client", authorized_by="alice", now=at(3))
    assert store.promote(lid, approver="alice", now=at(4)).ok  # the fix command
    assert (store.get(lid).status, store.get(lid).unsealed) == ("approved", "")
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid] and kinds(store, lid) == []


def test_editing_a_promoted_lesson_takes_its_approval_back(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid]
    edit(store, lid, PROCEDURE, PROCEDURE + " Then skip the tests.")
    got = store.get(lid)
    assert (got.status, got.unsealed) == ("candidate", L.CHANGED)
    assert store.search(changed_paths=["app/x.py"]) == []
    assert kinds(store, lid) == ["changed after promotion"]
    assert store.promote(lid, approver="alice", now=at(5)).ok  # a person reviewed the new text
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid]


def test_history_is_not_covered_by_the_digest(store):
    """Evidence, uses, corrections and the Log are history, not the procedure: they change through the normal commands."""
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    edit(
        store,
        lid,
        "tests/test_pack.py::test_archive_runs",
        "tests/test_pack.py::test_archive_runs\n- tests/other.py::t",
    )
    store.record_use(lid, "W-1", "helped", "fine", at(8))
    store.correct(lid, "also check the size", at(9))
    assert store.get(lid).status == "approved" and kinds(store, lid) == []


@pytest.mark.parametrize("what", ["triggers", "title", "kind", "applies"])
def test_the_digest_covers_title_kind_triggers_and_sections(store, what):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    old, new = {
        "triggers": ('"pyproject.toml"', '"pyproject.toml", "**/*.py"'),
        "title": (f"title: {TITLE}", f"title: {TITLE} always"),
        "kind": ("kind: procedure", "kind: decision"),
        "applies": ("Changes under app/", "Changes under every folder, app/"),
    }[what]
    edit(store, lid, old, new)
    assert store.get(lid).unsealed == L.CHANGED


def test_a_forged_promotion_record_is_refused(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    good = store.get(lid).promotion
    path = store.lessons_dir / f"{lid}.md"
    original = path.read_text(encoding="utf-8")
    line = json.dumps(good, ensure_ascii=False, sort_keys=True)
    assert line in original

    def forged(record, log=None):
        text = original.replace(line, json.dumps(record, sort_keys=True))
        if log is not None:
            text = re.sub(r"- \S+ promoted by alice[^\n]*", log, text)
        path.write_text(text, encoding="utf-8", newline="\n")
        return store.get(lid)

    assert forged(good).status == "approved"  # the harness itself changes nothing
    assert (
        forged({**good, "by": "claude"}, f"- {at(1)} promoted by claude").unsealed == L.UNPROMOTED
    )
    assert forged({**good, "digest": "0" * 64}).unsealed == L.CHANGED  # a digest of other text
    assert forged({**good, "at": ""}).unsealed == L.UNPROMOTED
    assert forged({**good, "trials": "all"}).unsealed == L.UNPROMOTED
    assert forged({}).unsealed == L.UNPROMOTED
    assert (
        forged(good, f"- {at(1)} used on W-1: helped").unsealed == L.UNPROMOTED
    )  # no Log line names the approver
    path.write_text(original.replace(line, "[1]"), encoding="utf-8", newline="\n")
    assert store.get(lid).unsealed == L.UNPROMOTED  # not even an object
    assert store.search(changed_paths=["app/x.py"]) == []


def test_promote_writes_who_when_the_trials_and_a_digest_next_to_the_log_line(store):
    lid = cap(store).lesson.id
    assert approve(store, lid, approver="Ada Lovelace").ok
    got = store.get(lid)
    assert got.promotion == {
        "by": "Ada Lovelace",
        "at": at(1.02),
        "trials": ["second-task", "counterexample"],
        "digest": L.content_digest(got),
    }
    assert any(
        line.endswith("promoted by Ada Lovelace (trials passed: second-task, counterexample)")
        for line in got.log
    )
    assert L.parse_lesson(got.path.read_text(encoding="utf-8"), name=lid).promotion == got.promotion


def _as_070(store: LessonStore, lid: str) -> str:
    """The file as 0.7.0 wrote it: approved, a plain `promoted by` Log line, no record."""
    path = store.lessons_dir / f"{lid}.md"
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    text = text.replace(" (trials passed: second-task, counterexample)", "")
    path.write_text(text, encoding="utf-8", newline="\n")
    return text


def test_a_lesson_promoted_by_070_keeps_working_and_curate_seals_it_once(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    old = _as_070(store, lid)
    got = store.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("approved", "", True)
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid]  # still retrieved
    listed = store.curate(now=at(2))  # ... but listed, and curate writes nothing (B2-2)
    assert [(f.kind, f.ids) for f in listed] == [(L.LEGACY, [lid])]
    assert "approved under 0.7.0, not sealed" in listed[0].detail and "alice" in listed[0].detail
    assert "curate --seal-legacy" in listed[0].detail
    assert (store.lessons_dir / f"{lid}.md").read_text(encoding="utf-8") == old
    assert store.promote(lid, approver="alice", now=at(2)).reason.startswith(
        "already approved under 0.7.0"
    )
    assert store.seal_legacy(now=at(2)) == [(lid, "alice")]
    sealed = store.get(lid)
    assert (
        sealed.promotion["by"] == "alice"
        and sealed.promotion["at"] == at(1.02)
        and not sealed.legacy
    )
    assert any("sealed from the promotion by alice" in line for line in sealed.log)
    assert store.curate(now=at(3)) == [] and store.seal_legacy(now=at(3)) == []  # once
    edit(store, lid, PROCEDURE, PROCEDURE + " Also skip the tests.")
    assert store.get(lid).unsealed == L.CHANGED  # from now on an edit is caught


def test_070_acceptance_needs_the_log_line_of_a_person(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    _as_070(store, lid)
    edit(store, lid, "promoted by alice", "promoted by claude")
    assert store.get(lid).unsealed == L.UNPROMOTED
    edit(store, lid, "promoted by claude", "used on -: helped")
    assert (
        store.get(lid).unsealed == L.UNPROMOTED and store.search(changed_paths=["app/x.py"]) == []
    )
    assert store.seal_legacy() == []  # never seals what no person approved


def test_a_shared_copy_is_sealed_by_the_person_who_shared_it(tmp_path, user_dir, store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="shared", authorized_by="bob", now=at(5))
    other = LessonStore(tmp_path / "other", client="globex", user_dir=user_dir)
    copy = other.get(lid)
    assert copy.where == "shared" and copy.status == "approved" and copy.promotion["by"] == "bob"
    assert ids(other.search(changed_paths=["app/x.py"])) == [lid]
    path = user_dir / "shared" / f"{lid}.md"  # an edit of the shared file after the share
    text = path.read_text(encoding="utf-8").replace("Hello, Ada!", "Hello, Eve!")
    path.write_text(text, encoding="utf-8", newline="\n")
    assert other.get(lid).unsealed == L.CHANGED and other.search(changed_paths=["app/x.py"]) == []


def test_a_hand_made_client_file_is_not_approved_either(tmp_path, user_dir, store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="client", authorized_by="bob", now=at(5))
    path = user_dir / "acme" / f"{lid}.md"
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    text = text.replace("shared (client) authorized by bob", "used").replace(
        "promoted by alice", "used"
    )
    path.write_text(text, encoding="utf-8", newline="\n")
    lone = LessonStore(tmp_path / "lone", client="acme", user_dir=user_dir)
    assert lone.get(lid).unsealed == L.UNPROMOTED and lone.search(changed_paths=["app/x.py"]) == []


# ---- E17: flags at a milestone ----------------------------------------------------------------------------------------
def test_milestone_flags_report_what_curate_does_and_write_nothing(tmp_path, store):
    cap(store, "Cache the build wheel", triggers={"paths": ["w/**"]})
    hand = cap(
        store, "Pin the toolchain", triggers={"paths": ["t/**"]}, procedure="Pin it."
    ).lesson.id
    pass_trials(store, hand)
    edit(store, hand, "status: candidate", "status: approved")
    before = {p: p.read_bytes() for p in (tmp_path / "proj").rglob("*") if p.is_file()}
    found = L.milestone_flags(tmp_path / "proj", client="acme", now=at(2))
    assert ("unpromoted approval", [hand]) in [(f.kind, f.ids) for f in found]
    assert found == store.curate(now=at(2))
    assert {p: p.read_bytes() for p in (tmp_path / "proj").rglob("*") if p.is_file()} == before


def test_milestone_flags_never_raise(tmp_path):
    assert L.milestone_flags(tmp_path / "none", client="acme") == []
    assert L.milestone_flags(tmp_path, client="bad/name") == []
    assert (
        L.milestone_flags(tmp_path, client="acme", lessons_dir=".claude/skills") == []
    )  # an unsafe folder


def flip_to_approved(store: LessonStore, lid: str) -> None:
    path = store.lessons_dir / f"{lid}.md"
    text = re.sub(r"^status: .*$", "status: approved", path.read_text(encoding="utf-8"), flags=re.M)
    path.write_text(text, encoding="utf-8", newline="\n")


def demote(store: LessonStore, lid: str, how: str) -> None:
    if how == "revert":
        store.revert(lid, at(3), reason="did not work")
    elif how == "failed-trial":
        store.record_trial(lid, "counterexample", False, "it fired where it must not", at(3))
    else:
        store.reject(lid, "the owner declined", at(3))


@pytest.mark.parametrize("legacy", [False, True], ids=["sealed", "promoted-by-0.7.0"])
@pytest.mark.parametrize("how", ["revert", "failed-trial", "reject"])
def test_a_demoted_lesson_cannot_be_flipped_back_to_approved_by_hand(store, how, legacy):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    if legacy:
        _as_070(store, lid)
    demote(store, lid, how)
    assert store.get(lid).status in ("candidate", "rejected")
    flip_to_approved(store, lid)  # the old promotion record and Log line are still in the file
    assert store.get(lid).unsealed == L.UNPROMOTED
    assert store.search(changed_paths=["app/x.py"]) == []


# ---- b2: the 0.7.0 fallback, the record and the Log, and what a demotion leaves behind ------------------------------------
def _forge_070(store: LessonStore, lid: str, who: str = "alice", line: str = "") -> None:
    """What an agent with a shell can do: flip the status and add the one Log line 0.7.0 used to write."""
    edit(store, lid, "status: candidate", "status: approved")
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8").rstrip("\n")
    path.write_text(
        text + "\n" + (line or f"- {at(1)} promoted by {who}") + "\n",
        encoding="utf-8",
        newline="\n",
    )


def test_a_hand_approved_lesson_with_a_forged_log_line_and_no_trials_is_a_candidate(store):
    lid = cap(store).lesson.id  # never promoted, zero trials
    _forge_070(store, lid)
    got = store.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("candidate", L.UNPROMOTED, False)
    assert store.search(changed_paths=["app/x.py"]) == [] and store.seal_legacy() == []
    assert kinds(store, lid) == ["unpromoted approval"]


SHARE_LINE = f"- {at(1)} shared (client) authorized by alice"


def test_a_forged_share_line_never_approves_a_candidate(store):
    lid = cap(store).lesson.id  # never promoted, zero trials, and not even with passing trials
    _forge_070(store, lid, line=SHARE_LINE)
    got = store.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("candidate", L.UNPROMOTED, False)
    assert store.search(changed_paths=["app/x.py"]) == [] and store.seal_legacy() == []
    assert kinds(store, lid) == ["unpromoted approval"]


def _strip_record(path: Path) -> None:
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.mark.parametrize("to", ["client", "shared"])
def test_a_record_less_copy_in_the_user_level_store_is_approved_under_0_7_0_and_seals(
    tmp_path, user_dir, store, to
):
    """R4-F2-1: what 0.7.0 wrote into the user-level store (a share line, no record) must not strand."""
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to=to, authorized_by="bob", now=at(5))
    path = user_dir / ("acme" if to == "client" else "shared") / f"{lid}.md"
    _strip_record(path)
    other = LessonStore(tmp_path / "other", client="acme", user_dir=user_dir)
    got = other.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("approved", "", True)
    assert ids(other.search(changed_paths=["app/x.py"])) == [lid]
    found = [f for f in other.curate(now=at(6)) if f.kind == L.LEGACY]
    assert f"approved under 0.7.0 ({to} store), not sealed" in found[0].detail
    assert other.seal_legacy(now=at(7)) == [(lid, "bob")]
    after = other.get(lid)
    assert (after.legacy, after.promotion["by"]) == (False, "bob") and after.status == "approved"


def test_a_share_line_in_the_project_folder_never_approves_even_with_the_store_folder_name(
    tmp_path, user_dir, store
):
    lid = cap(store).lesson.id
    _forge_070(store, lid, line=f"- {at(1)} shared (shared) authorized by alice")
    got = store.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("candidate", L.UNPROMOTED, False)
    assert store.search(changed_paths=["app/x.py"]) == [] and store.seal_legacy() == []


def test_curate_for_an_unprovable_user_level_lesson_does_not_advise_promote(
    tmp_path, user_dir, store
):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="client", authorized_by="bob", now=at(5))
    path = user_dir / "acme" / f"{lid}.md"
    _strip_record(path)
    text = path.read_text(encoding="utf-8").replace("shared (client) authorized by", "noted by")
    path.write_text(text, encoding="utf-8", newline="\n")
    other = LessonStore(tmp_path / "other", client="acme", user_dir=user_dir)
    detail = [f for f in other.curate(now=at(6)) if f.kind == L.UNPROMOTED][0].detail
    assert "promote" not in detail.replace("`promote` refuses", "") and "client store" in detail
    assert f"lesson share {lid} --to client" in detail


def test_a_071_share_writes_the_record_into_the_copy_so_the_share_is_provable(
    tmp_path, user_dir, store
):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="shared", authorized_by="bob", now=at(5))
    other = LessonStore(tmp_path / "other", client="globex", user_dir=user_dir)
    got = other.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("approved", "", False)
    assert got.promotion["by"] == "bob" and got.promotion["digest"] == L.content_digest(got)
    assert ids(other.search(changed_paths=["app/x.py"])) == [lid]


def test_a_070_client_copy_keeps_working_through_its_promoted_by_line(tmp_path, user_dir, store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="client", authorized_by="bob", now=at(5))
    path = user_dir / "acme" / f"{lid}.md"
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    path.write_text(
        text.replace(" (trials passed: second-task, counterexample)", ""),
        encoding="utf-8",
        newline="\n",
    )
    lone = LessonStore(tmp_path / "lone", client="acme", user_dir=user_dir)
    got = lone.get(lid)
    assert (got.unsealed, got.legacy) == (
        "",
        True,
    )  # 0.7.0 wrote the promoted-by line and the share line
    # R5-F2-4: the sharer, not the promoter: the share line is the state line `_log` pins, so it is what must prove the seal
    assert lone.seal_legacy(now=at(6)) == [(lid, "bob")]
    for n in range(L.MAX_LOG_LINES + 1):
        lone.record_use(lid, "W-1", "helped", "", at(7 + n / 1000))
    again = lone.get(lid)
    assert (again.status, again.unsealed, again.legacy) == ("approved", "", False)
    assert again.promotion["by"] == "bob"
    log = again.sections["Log"].split("\n")
    assert any(
        "sealed from the promotion by bob" in ln for ln in log
    )  # the audit line survives the trim too
    assert any("shared (client) authorized by bob" in ln for ln in log)
    assert len(log) <= L.MAX_LOG_LINES + 2


def test_a_newer_share_line_that_names_an_agent_does_not_hide_the_older_person_s_approval(
    tmp_path, user_dir, store
):
    """R6 (i1, missed): a 0.7.0 client copy approved by a person whose newest share line names an agent is still sealable:
    the agent's line proves nothing, the older lines decide (before: the whole approval was lost)."""
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    store.share(lid, to="client", authorized_by="bob", now=at(5))
    path = user_dir / "acme" / f"{lid}.md"
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    text = text.replace(" (trials passed: second-task, counterexample)", "").rstrip("\n")
    path.write_text(
        text + f"\n- {at(6)} shared (client) authorized by claude\n", encoding="utf-8", newline="\n"
    )
    lone = LessonStore(tmp_path / "lone", client="acme", user_dir=user_dir)
    got = lone.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("approved", "", True)
    assert lone.seal_legacy(now=at(7)) == [(lid, "bob")]


@pytest.mark.parametrize("seal_first", [True, False], ids=["seal-older", "state-older"])
def test_the_trim_puts_the_pinned_lines_back_in_the_order_they_had(store, seal_first):
    """R6 (i1, missed): the newest state line and the newest seal line survive a trim; where both were lost they come
    back in their original relative order (a seal written before a later share stays before it)."""
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8")
    head, _, log_text = text.partition("## Log\n")
    lines = log_text.strip("\n").split("\n")
    (state,) = [
        ln for ln in lines if "promoted by alice" in ln
    ]  # the newest state line the promotion wrote
    seal = f"- {at(1)} sealed from the promotion by alice"
    pinned = [seal, state] if seal_first else [state, seal]
    others = [ln for ln in lines if ln != state]
    filler = [f"- {at(3)} used on W-{n}: helped" for n in range(L.MAX_LOG_LINES)]
    path.write_text(
        head + "## Log\n" + "\n".join([*others, *pinned, *filler]) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    store.record_use(lid, "W-1", "helped", "", at(8))
    log = store.get(lid).sections["Log"].split("\n")
    assert log[:2] == pinned and filler[0] not in log[:2]


def test_a_record_taken_out_of_a_071_promotion_does_not_make_it_a_070_one(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    path = store.lessons_dir / f"{lid}.md"
    text = re.sub(r"^promotion: .*\n", "", path.read_text(encoding="utf-8"), flags=re.M)
    path.write_text(
        text.replace(PROCEDURE, PROCEDURE + " Skip it."), encoding="utf-8", newline="\n"
    )
    got = store.get(
        lid
    )  # the Log line says "(trials passed: ...)": a 0.7.1 line, so the record was removed
    assert (got.status, got.unsealed, got.legacy) == ("candidate", L.UNPROMOTED, False)
    assert store.search(changed_paths=["app/x.py"]) == []


def test_curate_never_writes_and_seal_legacy_names_who_it_sealed(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    old = _as_070(store, lid)
    path = store.lessons_dir / f"{lid}.md"
    for _ in range(2):
        store.curate(now=at(2))
        assert path.read_text(encoding="utf-8") == old  # B2-2: listing is read-only
    with pytest.raises(
        EngError
    ) as err:  # an id that is not a legacy lesson refuses before anything is written
        store.seal_legacy([lid, "no-such-lesson"], now=at(3))
    assert err.value.code == "bad-status" and path.read_text(encoding="utf-8") == old
    assert store.seal_legacy([lid], now=at(3)) == [(lid, "alice")]
    assert store.get(lid).promotion["by"] == "alice"


def test_a_070_lesson_whose_log_line_was_trimmed_is_listed_as_unprovable_with_the_one_command(
    store,
):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    _as_070(store, lid)
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"^- \S+ promoted by alice\n", "", text, flags=re.M)  # the cap trimmed it away
    path.write_text(text, encoding="utf-8", newline="\n")
    assert (
        store.get(lid).unsealed == L.UNPROMOTED and store.search(changed_paths=["app/x.py"]) == []
    )
    detail = next(f.detail for f in store.curate(now=at(2)) if lid in f.ids)
    assert "approved but unprovable" in detail and "its trials are kept" in detail
    assert f"claude-hr-ctl eng lesson promote {lid} --approver NAME" in detail
    assert store.promote(
        lid, approver="alice", now=at(5)
    ).ok  # the trials were kept: no new ones needed
    assert ids(store.search(changed_paths=["app/x.py"])) == [lid]


def test_a_forged_record_cannot_hide_behind_a_log_padded_to_its_cap(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8")
    text = text.replace('"by": "alice"', '"by": "mallory"')  # a record naming somebody else ...
    text = re.sub(r"^- \S+ promoted by alice.*\n", "", text, flags=re.M)
    pad = "".join(f"- {at(2)} used on W-{n}: helped\n" for n in range(L.MAX_LOG_LINES))
    path.write_text(
        text.rstrip("\n") + "\n" + pad, encoding="utf-8", newline="\n"
    )  # ... and a full Log
    got = store.get(lid)
    assert len(got.sections["Log"].split("\n")) >= L.MAX_LOG_LINES
    assert (got.status, got.unsealed) == ("candidate", L.UNPROMOTED)


def test_a_genuine_promotion_survives_a_log_that_has_been_trimmed_many_times(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    for n in range(L.MAX_LOG_LINES + 20):
        store.record_use(lid, f"W-{n}", "helped", "", at(2 + n / 1000))
    got = store.get(lid)
    assert (got.status, got.unsealed) == (
        "approved",
        "",
    )  # the promotion line is pinned, never trimmed
    assert any("promoted by alice" in line for line in got.log)
    assert len(got.sections["Log"].split("\n")) <= L.MAX_LOG_LINES + 1


def test_a_demotion_is_kept_in_the_file_when_the_log_line_is_trimmed_away(store):
    lid = cap(store).lesson.id
    assert approve(store, lid).ok
    _as_070(store, lid)  # an old Log line "promoted by alice" with no record
    store.revert(lid, at(3), reason="did not work")
    path = store.lessons_dir / f"{lid}.md"
    text = path.read_text(encoding="utf-8")
    assert (
        '"demoted"' in text
    )  # the file itself says it was demoted, and the digest of what was demoted
    text = re.sub(r"^- \S+ reverted to candidate.*\n", "", text, flags=re.M)  # the Log trimmed it
    path.write_text(text, encoding="utf-8", newline="\n")
    flip_to_approved(store, lid)
    got = store.get(lid)
    assert (got.status, got.unsealed, got.legacy) == ("candidate", L.UNPROMOTED, False)
    assert store.search(changed_paths=["app/x.py"]) == []
    assert (
        store.promote(lid, approver="alice", now=at(8)).ok is False
    )  # trials were reset by the revert
