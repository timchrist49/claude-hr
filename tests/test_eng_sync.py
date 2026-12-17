"""GitHub reconciliation (eng/remote.py, eng/sync.py; docs/ENGINEERING.md section 5): one record per work item, human
edits preserved, conflicts visible, offline replay with no duplicate write, delivery stages kept apart, and the `gh`
transport built from argv lists with the body on stdin. Everything runs against FixtureRemote or a fake runner: no test
starts `gh` or reaches the network."""

from __future__ import annotations

import json
import subprocess

import pytest

from claude_hr.eng.errors import EngError
from claude_hr.eng.remote import (
    Conflict,
    FixtureRemote,
    GhRemote,
    Offline,
    RemoteCheck,
    RemoteError,
    valid_repo,
)
from claude_hr.eng.sync import (
    BEGIN,
    END,
    LABEL_OUT_OF_SCOPE,
    MARKER,
    RECORD_LIMIT,
    MemoryStore,
    discover,
    render_record,
    replace_managed,
    replay,
    resolve_conflict,
    split_managed,
    sync_work,
)

REPO = "acme/widgets"
SHA = "a" * 40


def _work(objective: str = "Ship the greeting CLI", **extra) -> dict:
    work = {"id": "W1", "objective": objective, "state": "active", "next_step": "run the build"}
    work.update(extra)
    return work


PLAN = {
    "path": "docs/plans/2026-12-12-greeting.md",
    "revision": 2,
    "requirements": [{"id": "R1", "disposition": "done"}, {"id": "R2", "disposition": "open"}],
}
CHECKS = [
    {"criterion": "C1", "name": "", "argv": ["pytest", "-q"], "outcome": "failed", "finished": 10},
    {"criterion": "C1", "name": "", "argv": ["pytest", "-q"], "outcome": "passed", "finished": 20},
    {"criterion": "", "name": "build", "argv": ["python", "-m", "zipapp"], "outcome": "passed"},
]


def _sync(remote, store, *, revision=1, work=None, **kw):
    args = dict(
        plan=PLAN,
        checks=CHECKS,
        delivery={},
        revision=revision,
        binding_repo=REPO,
        origin_repo=REPO,
        create_pr=True,
        head="feat/greeting",
        now=1_700_000_000,
    )
    args.update(kw)
    return sync_work(remote, store, work or _work(), **args)


def _replay(remote, store):
    return replay(remote, store, binding_repo=REPO, origin_repo=REPO, now=1)


# ---- the managed section ----------------------------------------------------------------------------------------------


def test_replace_managed_appends_once_and_is_idempotent():
    body = "Human intro\r\nwith CRLF and trailing space  "
    once = replace_managed(body, "W1", "record v1")
    assert once.startswith(body)
    assert once.count(BEGIN.format(id="W1")) == 1
    assert replace_managed(once, "W1", "record v1") == once
    twice = replace_managed(once, "W1", "record v2")
    before, managed, after = split_managed(twice, "W1")
    assert before == split_managed(once, "W1")[0]
    assert after == split_managed(once, "W1")[2]
    assert managed is not None and "record v2" in managed and "record v1" not in managed


def test_split_managed_without_section_and_damaged_section():
    assert split_managed("plain", "W1") == ("plain", None, "")
    damaged = "x\n" + BEGIN.format(id="W1") + "\nno end here"
    assert split_managed(damaged, "W1")[1] is None
    with pytest.raises(EngError) as err:
        replace_managed(damaged, "W1", "text")
    assert err.value.code == "SYNC_SECTION_DAMAGED"
    with pytest.raises(EngError):
        replace_managed("", "W1", "smuggled " + END)


# ---- render_record ----------------------------------------------------------------------------------------------------


def test_render_record_content_and_latest_check_only():
    text = render_record(_work(), PLAN, CHECKS, {"ci": {"state": "pending", "ref": SHA}}, 7)
    assert "Last synchronized revision: 7" in text
    assert "| R1 | done |" in text and "| R2 | open |" in text
    assert "| C1 | pytest | passed |" in text
    assert "failed" not in text  # the older C1 run is not the latest
    assert "-q" not in text and "zipapp" not in text  # the command name only, never its arguments
    assert "| recipe | build | passed |" in text
    assert "| ci | pending |" in text


def test_render_record_is_bounded():
    plan = {
        "path": "p.md",
        "requirements": [{"id": f"R{i}", "disposition": "open"} for i in range(500)],
    }
    checks = [
        {"criterion": f"C{i}", "name": "x" * 200, "outcome": "passed", "finished": i}
        for i in range(400)
    ]
    text = render_record(_work("o" * 5000), plan, checks, {}, 1)
    assert len(text) <= RECORD_LIMIT
    assert "more in the plan" in text


def test_render_record_neutralizes_forged_markers_and_pipes():
    text = render_record(_work("a | b <!-- claude-hr-eng:end --> c"), None, [], {}, 1)
    assert END not in text
    assert "a \\| b" in text


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "A" * 36,
        "sk-ant-" + "b" * 40,
        "AKIA" + "Q" * 16,
        "-----BEGIN RSA PRIVATE KEY-----",
        "https://user:hunter2@example.com/repo",
        "Bearer abc123def456ghi789jkl012",
    ],
)
def test_secrets_are_refused_before_anything_is_written(secret):
    remote, store = FixtureRemote(REPO), MemoryStore()
    with pytest.raises(EngError) as err:
        _sync(remote, store, work=_work(f"leak {secret} here"))
    assert err.value.code == "SECRET_IN_RECORD"
    assert secret not in str(err.value)
    assert remote.creates == 0 and remote.updates == 0
    assert store.queue == {}
    with pytest.raises(EngError):
        discover(
            remote, store, "W1", "found", f"body {secret}", binding_repo=REPO, origin_repo=REPO
        )
    assert remote.issues() == []


def test_prose_is_not_mistaken_for_a_secret():
    text = render_record(
        _work("Add basic authentication-and-authorization handling"), None, [], {}, 1
    )
    assert "authentication-and-authorization" in text


# ---- one record per work item -----------------------------------------------------------------------------------------


def test_replaying_a_checkpoint_three_times_leaves_one_issue_and_one_pr():
    remote, store = FixtureRemote(REPO), MemoryStore()
    first = _sync(remote, store)
    assert first.actions == ["issue:create #1", "pr:create #2"]
    for _ in range(2):
        again = _sync(remote, store)
        assert again.issue.number == 1 and again.pr.number == 2
    assert len(remote.issues()) == 1 and len(remote.prs()) == 1
    assert remote.creates == 2 and remote.updates == 0
    issue = remote.issues()[0]
    assert MARKER.format(id="W1") in issue.body
    assert remote.prs()[0].draft is True


def test_a_second_clone_with_an_empty_store_finds_the_record_instead_of_duplicating():
    remote = FixtureRemote(REPO)
    _sync(remote, MemoryStore())
    fresh = _sync(remote, MemoryStore(), revision=2)
    assert fresh.issue.number == 1 and fresh.pr.number == 2
    assert fresh.conflicts == []
    assert len(remote.issues()) == 1 and len(remote.prs()) == 1
    assert "Last synchronized revision: 2" in remote.get_issue(1).body


def test_lost_response_on_create_is_recovered_by_marker_lookup():
    remote, store = FixtureRemote(REPO), MemoryStore()
    remote.drop_next_response()
    lost = _sync(remote, store, create_pr=False, head="")
    assert lost.queued and lost.actions == ["issue:queued"]
    assert len(remote.issues()) == 1  # the server stored it; the client never saw the number
    recovered = _replay(remote, store)
    assert recovered.issue.number == 1
    assert len(remote.issues()) == 1 and remote.creates == 1 and remote.updates == 0
    assert store.get_link("W1")["issue"] == 1 and recovered.queued == []


def test_lost_response_on_pr_create_is_recovered_by_head_lookup():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store, create_pr=False, head="")
    remote.drop_next_response()
    lost = _sync(remote, store, revision=2)
    assert lost.queued
    result = _replay(remote, store)
    assert result.pr.number == 2 and len(remote.prs()) == 1
    assert store.get_link("W1")["pr"] == 2


def test_lost_response_on_update_is_not_mistaken_for_a_human_edit():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    remote.drop_next_response()
    assert _sync(remote, store, revision=2).queued
    assert remote.updates == 1  # the issue update was stored, its response lost; the PR never ran
    result = _replay(remote, store)
    assert result.conflicts == []
    # the stored issue write is recognised as ours and not repeated; the PR is written once
    assert result.actions == ["issue:unchanged #1", "pr:update #2"]
    assert remote.updates == 2


def test_offline_queues_and_replay_writes_once():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    remote.set_offline(True)
    r2 = _sync(remote, store, revision=2)
    r3 = _sync(remote, store, revision=3)
    assert len(r2.queued) == 2 and len(r3.queued) == 2
    assert not set(r2.queued) & set(r3.queued)  # revision 3 superseded revision 2 in the queue
    assert [store.state_of(k) for k in r2.queued] == ["superseded", "superseded"]
    assert remote.updates == 0
    still = _replay(remote, store)  # still offline: stops at the first failure, loses nothing
    assert len(still.queued) == 2 and remote.updates == 0
    remote.set_offline(False)
    done = _replay(remote, store)
    assert done.queued == [] and store.pending() == []
    assert remote.updates == 2  # one per record: revision 2 was superseded by revision 3
    assert "Last synchronized revision: 3" in remote.get_issue(1).body
    assert len(remote.issues()) == 1 and len(remote.prs()) == 1
    assert _replay(remote, store).actions == [] and remote.updates == 2


def test_replay_never_writes_a_queued_operation_to_another_repository():
    store = MemoryStore()
    offline = FixtureRemote(REPO)
    offline.set_offline(True)
    _sync(offline, store)
    other = FixtureRemote("acme/other")
    result = replay(other, store, binding_repo="acme/other", origin_repo=None)
    assert other.creates == 0
    assert result.errors and "another repository" in result.errors[0]


# ---- human edits -------------------------------------------------------------------------------------------------------


def test_a_human_edit_outside_the_section_is_preserved_byte_for_byte():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    body = remote.get_issue(1).body
    before, _, after = split_managed(body, "W1")
    prefix = "## Notes from Dana\r\nKeep  the  spacing.\t\r\n\r\n"
    suffix = "\r\n> quoted reply ✓\r\n"
    remote.human_edit_issue(1, prefix + body.rstrip("\n") + suffix)
    result = _sync(remote, store, revision=2)
    assert result.conflicts == [] and "issue:update #1" in result.actions
    new = remote.get_issue(1).body
    new_before, managed, new_after = split_managed(new, "W1")
    assert new_before == prefix + before
    assert new_after == suffix
    assert "Last synchronized revision: 2" in managed


def _edit_inside(remote, number, getter):
    body = getter(number).body
    edited = body.replace("| R2 | open |", "| R2 | done (said Dana) |")
    assert edited != body
    return edited


def test_a_human_edit_inside_the_section_is_a_conflict_not_an_overwrite():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    edited = _edit_inside(remote, 1, remote.get_issue)
    remote.human_edit_issue(1, edited)
    result = _sync(remote, store, revision=2)
    assert [c["target"] for c in result.conflicts] == ["issue"]
    assert "edited on GitHub" in result.conflicts[0]["detail"]
    assert remote.get_issue(1).body == edited
    assert remote.updates == 1  # only the PR was updated
    # the conflict stays visible on the next run and still writes nothing
    again = _sync(remote, store, revision=2)
    assert again.conflicts and remote.get_issue(1).body == edited


def test_resolve_take_remote_keeps_the_human_section_until_a_later_revision():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    edited = _edit_inside(remote, 1, remote.get_issue)
    remote.human_edit_issue(1, edited)
    _sync(remote, store, revision=2)
    res = resolve_conflict(remote, store, "W1", take="remote", binding_repo=REPO, origin_repo=REPO)
    assert res.actions == ["issue:kept-remote #1"]
    assert store.get_link("W1")["issue_conflict"] == ""
    same = _sync(remote, store, revision=2, checks=CHECKS[:1])  # new content, same revision
    assert same.conflicts == [] and remote.get_issue(1).body == edited
    later = _sync(remote, store, revision=3)
    assert later.conflicts == []
    assert "Last synchronized revision: 3" in remote.get_issue(1).body


def test_resolve_take_local_overwrites_only_the_section():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    edited = "Intro by a person\n\n" + _edit_inside(remote, 1, remote.get_issue)
    remote.human_edit_issue(1, edited)
    _sync(remote, store, revision=2)
    record = render_record(_work(), PLAN, CHECKS, {}, 2)
    res = resolve_conflict(
        remote,
        store,
        "W1",
        take="local",
        binding_repo=REPO,
        origin_repo=REPO,
        record=record,
        revision=2,
    )
    assert res.actions == ["issue:overwrite #1"]
    body = remote.get_issue(1).body
    assert body.startswith("Intro by a person\n\n")
    assert "said Dana" not in body and "| R2 | open |" in body
    follow = _sync(remote, store, revision=3)
    assert follow.conflicts == []
    with pytest.raises(EngError) as err:
        resolve_conflict(remote, store, "W1", take="remote", binding_repo=REPO, origin_repo=REPO)
    assert err.value.code == "SYNC_NO_CONFLICT"


def test_resolve_take_local_refuses_a_record_holding_a_secret():
    """MUT-2: the overwrite path scans the record like every other write to GitHub."""
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    edited = _edit_inside(remote, 1, remote.get_issue)
    remote.human_edit_issue(1, edited)
    _sync(remote, store, revision=2)
    secret = "ghp_" + "A" * 36
    record = render_record(_work(), PLAN, CHECKS, {}, 2) + f"\nleak {secret}\n"
    with pytest.raises(EngError) as err:
        resolve_conflict(
            remote,
            store,
            "W1",
            take="local",
            binding_repo=REPO,
            origin_repo=REPO,
            record=record,
            revision=2,
        )
    assert err.value.code == "SECRET_IN_RECORD" and secret not in str(err.value)
    assert remote.get_issue(1).body == edited  # nothing was written
    assert store.get_link("W1")["issue_conflict"]  # the conflict is still open


def test_resolve_take_local_needs_the_record():
    remote, store = FixtureRemote(REPO), MemoryStore()
    with pytest.raises(EngError) as err:
        resolve_conflict(remote, store, "W1", take="local", binding_repo=REPO, origin_repo=REPO)
    assert err.value.code == "SYNC_BAD_TAKE"


def test_a_human_edit_of_the_pr_section_is_a_conflict_too():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    edited = _edit_inside(remote, 2, remote.get_pr)
    remote.human_edit_pr(2, edited)
    result = _sync(remote, store, revision=2)
    assert [c["target"] for c in result.conflicts] == ["pr"]
    assert remote.get_pr(2).body == edited
    assert "Last synchronized revision: 2" in remote.get_issue(1).body


def test_removing_the_section_is_a_conflict():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store)
    remote.human_edit_issue(1, "a person replaced everything")
    result = _sync(remote, store, revision=2)
    assert "removed" in result.conflicts[0]["detail"]
    assert remote.get_issue(1).body == "a person replaced everything"


def test_an_edit_between_read_and_write_is_a_conflict_not_an_overwrite():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store, create_pr=False, head="")
    racing = "a person typed this while sync was running"
    remote.interleave(lambda: remote.human_edit_issue(1, racing))
    result = _sync(remote, store, revision=2, create_pr=False, head="")
    assert "between the read and the write" in result.conflicts[0]["detail"]
    assert remote.get_issue(1).body == racing
    assert remote.updates == 0


def test_an_older_clone_does_not_regress_a_newer_record():
    remote = FixtureRemote(REPO)
    old_store = MemoryStore()
    _sync(remote, old_store)
    _sync(remote, MemoryStore(), revision=5)  # another clone moved on
    result = _sync(remote, old_store, revision=2)
    assert "newer" in result.conflicts[0]["detail"]
    assert "Last synchronized revision: 5" in remote.get_issue(1).body


# ---- binding ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remote_repo", "binding", "origin"),
    [
        ("acme/other", REPO, REPO),  # the remote is not the bound repository
        (REPO, REPO, "mallory/widgets"),  # origin disagrees
        (REPO, "", REPO),  # nothing bound: GitHub stays off
        (REPO, None, None),
    ],
)
def test_binding_mismatch_is_refused_before_any_call(remote_repo, binding, origin):
    remote, store = FixtureRemote(remote_repo), MemoryStore()
    remote.set_offline(
        True
    )  # any remote call would surface as a queued action instead of a refusal
    for call in (
        lambda: _sync(remote, store, binding_repo=binding, origin_repo=origin),
        lambda: discover(remote, store, "W1", "t", "b", binding_repo=binding, origin_repo=origin),
        lambda: replay(remote, store, binding_repo=binding, origin_repo=origin),
    ):
        with pytest.raises(EngError) as err:
            call()
        assert err.value.code == "BINDING_MISMATCH"
    assert store.queue == {}


def test_origin_unknown_is_accepted_when_the_remote_matches():
    remote = FixtureRemote(REPO)
    assert _sync(remote, MemoryStore(), origin_repo=None, binding_repo="ACME/Widgets").issue


def test_the_real_github_transport_refuses_an_unknown_origin_before_any_call():
    """EX-4: through gh, a missing or non-GitHub origin is BINDING_MISMATCH (what `eng bind check` reports)."""
    runner = FakeRunner()
    gh = GhRemote(REPO, runner=runner)
    store = MemoryStore()
    for call in (
        lambda: _sync(gh, store, origin_repo=None),
        lambda: discover(gh, store, "W1", "t", "b", binding_repo=REPO, origin_repo=None),
        lambda: replay(gh, store, binding_repo=REPO, origin_repo=None),
    ):
        with pytest.raises(EngError) as err:
            call()
        assert err.value.code == "BINDING_MISMATCH" and "not a GitHub URL" in str(err.value)
    assert runner.calls == [] and store.queue == {}


# ---- discovery ----------------------------------------------------------------------------------------------------------


def test_discovery_is_a_separate_labelled_issue_and_deduplicated():
    remote, store = FixtureRemote(REPO), MemoryStore()
    _sync(remote, store, create_pr=False, head="")
    kw = dict(binding_repo=REPO, origin_repo=REPO, now=5)
    first = discover(remote, store, "W1", "Flaky clock in tests", "seen in CI run 42", **kw)
    second = discover(remote, store, "W1", "Flaky clock in tests", "seen in CI run 42", **kw)
    fresh = discover(remote, MemoryStore(), "W1", "Flaky clock in tests", "seen in CI run 42", **kw)
    assert first.number == second.number == fresh.number == 2
    assert first.labels == (LABEL_OUT_OF_SCOPE,)
    assert "`W1`" in first.body and "(#1)" in first.body
    assert MARKER.format(id="W1") not in first.body  # never mistaken for the work item's own record
    assert len(remote.issues()) == 2 and remote.creates == 2
    other = discover(remote, store, "W1", "Another thing", "different", **kw)
    assert other.number == 3
    assert store.get_link("W1")["discovered"] == [2, 3]
    # the work item's record is still issue 1
    assert _sync(remote, store, revision=2, create_pr=False, head="").issue.number == 1


def test_discovery_offline_is_queued_and_replayed_once():
    remote, store = FixtureRemote(REPO), MemoryStore()
    remote.set_offline(True)
    kw = dict(binding_repo=REPO, origin_repo=REPO)
    assert discover(remote, store, "W1", "Leaky temp files", "x", **kw) is None
    assert discover(remote, store, "W1", "Leaky temp files", "x", **kw) is None
    assert len(store.pending()) == 1
    remote.set_offline(False)
    result = _replay(remote, store)
    assert result.actions == ["discover:create #1"]
    assert remote.creates == 1 and remote.issues()[0].labels == (LABEL_OUT_OF_SCOPE,)


# ---- delivery -----------------------------------------------------------------------------------------------------------


def _pr_head(remote, store):
    result = _sync(remote, store)
    return result.pr.head_sha


def test_the_delivery_stages_stay_distinct_green_ci_on_an_open_pr():
    remote, store = FixtureRemote(REPO), MemoryStore()
    sha = _pr_head(remote, store)
    remote.set_checks(sha, [RemoteCheck("test", "success", required=True)])
    result = _sync(remote, store, revision=2)
    d = result.delivery
    assert d["candidate"]["state"] == "recorded" and d["candidate"]["ref"] == sha
    assert d["ci"]["state"] == "success"
    assert d["merge"]["state"] == "open" and d["merge"]["ref"] == "#2"
    assert "release" not in d and "deploy" not in d  # nothing invented
    remote.merge_pr(2)
    given = {"release": {"state": "published", "ref": "v1.0.0"}}
    merged = _sync(remote, store, revision=3, delivery=given)
    assert merged.delivery["merge"]["state"] == "merged"
    assert merged.delivery["release"] == {"state": "published", "ref": "v1.0.0", "detail": ""}
    assert "deploy" not in merged.delivery


@pytest.mark.parametrize(
    ("rows", "required", "expected"),
    [
        (
            [
                RemoteCheck("test", "success", required=True),
                RemoteCheck("build", "queued", required=True),
            ],
            (),
            "pending",
        ),
        ([RemoteCheck("test", "in_progress", required=True)], (), "pending"),
        ([RemoteCheck("test", "success")], ("test", "build"), "pending"),  # build never reported
        ([RemoteCheck("test", "success"), RemoteCheck("lint", "failure")], ("test",), "success"),
        ([RemoteCheck("test", "failure", required=True)], (), "failure"),
        # no required list known: a skipped check keeps CI from being plain success
        ([RemoteCheck("test", "success"), RemoteCheck("docs", "skipped")], (), "unknown"),
        ([RemoteCheck("test", "success"), RemoteCheck("docs", "neutral")], (), "unknown"),
        ([RemoteCheck("test", "success"), RemoteCheck("docs", "skipped")], ("test",), "success"),
        # a required check that was skipped or is neutral leaves the release open: failure
        (
            [RemoteCheck("test", "success"), RemoteCheck("build", "skipped")],
            ("test", "build"),
            "failure",
        ),
        ([RemoteCheck("build", "neutral", required=True)], (), "failure"),
        ([RemoteCheck("build", "cancelled")], ("build",), "failure"),
        ([RemoteCheck("test", "success", required=True)], (), "success"),
        ([RemoteCheck("test", "success"), RemoteCheck("lint", "success")], (), "success"),
        ([RemoteCheck("test", "queued")], (), "pending"),
        ([], (), "unknown"),
    ],
)
def test_ci_state_follows_the_required_checks(rows, required, expected):
    remote, store = FixtureRemote(REPO), MemoryStore()
    sha = _pr_head(remote, store)
    remote.set_checks(sha, rows)
    result = _sync(remote, store, revision=2, required_checks=required)
    assert result.delivery["ci"]["state"] == expected
    if expected == "pending" and required == ("test", "build"):
        assert "build" in result.delivery["ci"]["detail"]


def test_ci_is_unknown_offline_and_without_a_candidate():
    remote, store = FixtureRemote(REPO), MemoryStore()
    no_pr = _sync(remote, store, create_pr=False, head="")
    assert no_pr.delivery["candidate"]["state"] == "none"
    assert no_pr.delivery["ci"]["state"] == "unknown"
    assert no_pr.delivery["merge"]["state"] == "none"
    remote.set_offline(True)
    off = _sync(
        remote, store, revision=2, delivery={"candidate": {"state": "recorded", "ref": SHA}}
    )
    assert off.delivery["ci"]["state"] == "unknown"
    assert "could not be reached" in off.delivery["ci"]["detail"]


# ---- FixtureRemote ------------------------------------------------------------------------------------------------------


def test_two_fixture_handles_on_one_file_see_each_others_writes(tmp_path):
    path = tmp_path / "shared gh" / "remote.json"
    one, two = FixtureRemote(REPO, path), FixtureRemote(REPO, path)
    _sync(one, MemoryStore())
    assert [i.number for i in two.issues()] == [1] and two.creates == 2
    two.human_edit_issue(1, two.get_issue(1).body + "\nfrom clone two\n")
    assert one.get_issue(1).body.endswith("from clone two\n")
    result = _sync(two, MemoryStore(), revision=2)
    assert result.issue.number == 1 and len(one.issues()) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["updates"] == 2
    assert b"\r\n" not in path.read_bytes()


def test_fixture_etag_and_offline_behaviour():
    remote = FixtureRemote(REPO)
    issue = remote.create_issue("t", "b")
    with pytest.raises(Conflict) as err:
        remote.update_issue(1, "x", expect_etag='"stale"')
    assert err.value.body == "b" and err.value.etag == issue.etag
    remote.set_offline(True)
    with pytest.raises(Offline):
        remote.get_issue(1)
    remote.set_offline(False)
    with pytest.raises(RemoteError) as missing:
        remote.get_issue(99)
    assert missing.value.status == 404


# ---- GhRemote with a fake runner ----------------------------------------------------------------------------------------

TOKEN = "ghp_" + "Z" * 36


class FakeRunner:
    """Stands in for procutil.run: records every call and answers from a list of (rc, stdout, stderr)."""

    def __init__(self, *answers: tuple[int, str, str]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, timeout=None, env=None, cwd=None, input_text=None):
        self.calls.append((list(cmd), {"timeout": timeout, "env": env, "input_text": input_text}))
        rc, out, err = self.answers.pop(0) if self.answers else (0, "{}", "")
        return subprocess.CompletedProcess(cmd, rc, out, err)


def _issue_json(number=7, body="hello", state="open"):
    return json.dumps(
        {
            "number": number,
            "title": "T",
            "body": body,
            "state": state,
            "html_url": "u",
            "labels": [{"name": "x"}],
        }
    )


def test_gh_remote_builds_argv_and_puts_the_body_on_stdin(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    runner = FakeRunner((0, _issue_json(), ""))
    gh = GhRemote(REPO, runner=runner, timeout=12)
    secret_body = 'body with `$(rm -rf /)` and "quotes" and ; | & characters'
    issue = gh.create_issue("Title; echo pwned", secret_body, labels=["out-of-scope"])
    assert issue.number == 7 and issue.labels == ("x",)
    argv, kw = runner.calls[0]
    assert argv[:4] == ["gh", "api", "-X", "POST"]
    assert "repos/acme/widgets/issues" in argv and argv[-2:] == ["--input", "-"]
    assert kw["timeout"] == 12
    sent = json.loads(kw["input_text"])
    assert sent == {"title": "Title; echo pwned", "body": secret_body, "labels": ["out-of-scope"]}
    assert all(secret_body not in a and "Title" not in a for a in argv)
    assert all(TOKEN not in a for a in argv) and TOKEN not in (kw["input_text"] or "")
    assert kw["env"] is None or TOKEN not in json.dumps(kw["env"])


def test_gh_remote_update_checks_the_etag_first():
    current = GhRemote._issue(json.loads(_issue_json(body="v1")))
    runner = FakeRunner((0, _issue_json(body="v1"), ""), (0, _issue_json(body="v2"), ""))
    gh = GhRemote(REPO, runner=runner)
    assert gh.update_issue(7, "v2", expect_etag=current.etag).body == "v2"
    assert runner.calls[1][0][3] == "PATCH" and json.loads(runner.calls[1][1]["input_text"]) == {
        "body": "v2"
    }
    racing = FakeRunner((0, _issue_json(body="edited by a person"), ""))
    with pytest.raises(Conflict) as err:
        GhRemote(REPO, runner=racing).update_issue(7, "v3", expect_etag=current.etag)
    assert err.value.body == "edited by a person"
    assert len(racing.calls) == 1  # no PATCH was sent


def test_gh_remote_find_issue_scans_pages_and_skips_pull_requests():
    marker = MARKER.format(id="W1")
    page1 = [{"number": n, "title": "", "body": "", "state": "open"} for n in range(1, 100)]
    page1.append({"number": 100, "title": "", "body": marker, "pull_request": {}, "state": "open"})
    page2 = [
        {
            "number": 101,
            "title": "t",
            "body": "x " + marker,
            "state": "open",
            "author_association": "OWNER",
        }
    ]
    # the search API (which finds nothing here) comes first; the list scan is the last way of finding the record
    nothing = (0, json.dumps({"items": []}), "")
    runner = FakeRunner(nothing, (0, json.dumps(page1), ""), (0, json.dumps(page2), ""))
    found = GhRemote(REPO, runner=runner).find_issue(marker)
    assert found.number == 101
    argv = runner.calls[2][0]
    assert ["-f", "page=2"] == argv[argv.index("page=2") - 1 : argv.index("page=2") + 1]
    assert "-f" in argv and "state=all" in argv


def test_gh_remote_pr_and_checks_parsing():
    pr = {
        "number": 3,
        "title": "t",
        "body": "b",
        "state": "closed",
        "merged_at": "2026-12-01T00:00:00Z",
        "draft": False,
        "head": {"ref": "feat/x", "sha": SHA},
        "base": {"ref": "main"},
        "html_url": "u",
        "author_association": "MEMBER",
    }
    runs = {
        "check_runs": [
            {"id": 1, "name": "test", "status": "completed", "conclusion": "failure"},
            {"id": 2, "name": "test", "status": "completed", "conclusion": "success"},
            {"id": 3, "name": "build", "status": "in_progress"},
            {"id": 4, "name": "lint", "status": "completed", "conclusion": "timed_out"},
        ]
    }
    status = {
        "statuses": [
            {"context": "legacy/ci", "state": "pending"},
            {"context": "test", "state": "failure"},
        ]
    }
    runner = FakeRunner(
        (0, json.dumps([pr]), ""), (0, json.dumps(runs), ""), (0, json.dumps(status), "")
    )
    gh = GhRemote(REPO, runner=runner, required=["test"])
    found = gh.find_pr("feat/x")
    assert found.state == "merged" and found.merged and found.head_sha == SHA
    assert "head=acme:feat/x" in runner.calls[0][0]
    checks = {c.name: c for c in gh.checks(SHA)}
    assert checks["test"].state == "success" and checks["test"].required  # the re-run wins
    assert checks["build"].state == "in_progress" and not checks["build"].required
    assert checks["lint"].state == "failure"
    assert checks["legacy/ci"].state == "in_progress"


@pytest.mark.parametrize(
    ("rc", "stderr", "exc", "status"),
    [
        (1, "gh: Not Found (HTTP 404)", RemoteError, 404),
        (1, "gh: Forbidden (HTTP 403)", RemoteError, 403),
        (1, "gh: Conflict (HTTP 409)", Conflict, None),
        (1, "gh: Precondition Failed (HTTP 412)", Conflict, None),
        (1, "gh: Server Error (HTTP 502)", Offline, None),
        (1, "error connecting to api.github.com", Offline, None),
        (1, "dial tcp: lookup api.github.com: no such host", Offline, None),
        (124, "timeout after 30s", Offline, None),
        (127, "gh: not found on PATH", RemoteError, 0),
        (1, "something odd", RemoteError, 0),
    ],
)
def test_gh_remote_error_mapping_never_leaks_the_token_or_raw_output(rc, stderr, exc, status):
    noisy = f"{stderr}\nAuthorization: token {TOKEN}\n"
    gh = GhRemote(REPO, runner=FakeRunner((rc, "", noisy)))
    with pytest.raises(exc) as err:
        gh.get_issue(1)
    assert TOKEN not in str(err.value) and "Authorization" not in str(err.value)
    if status is not None:
        assert err.value.status == status
        assert len(str(err.value)) < 60


@pytest.mark.parametrize(
    "repo",
    [
        "acme",
        "acme/widgets/extra",
        "../etc",
        "./..",
        "acme/..",
        "acme/wid gets",
        "acme/w\n",
        "-x/y",
        "",
    ],
)
def test_repo_validation(repo):
    if (
        repo == "-x/y"
    ):  # dashes are legal GitHub characters; it is argv, so it cannot become an option
        assert valid_repo(repo)
        return
    assert not valid_repo(repo)
    with pytest.raises(ValueError):
        GhRemote(repo, runner=FakeRunner())
    with pytest.raises(ValueError):
        FixtureRemote(repo)


def test_gh_remote_rejects_bad_branch_and_sha_without_calling_gh():
    runner = FakeRunner()
    gh = GhRemote(REPO, runner=runner)
    with pytest.raises(ValueError):
        gh.find_pr("--upload-pack=evil")
    with pytest.raises(ValueError):
        gh.create_pr("t", "b", "feat/../x", "main")
    with pytest.raises(ValueError):
        gh.checks("not-a-sha;")
    assert runner.calls == []


def test_sync_through_gh_remote_end_to_end_with_a_fake_runner():
    created = json.loads(_issue_json(number=1, body="placeholder"))
    runner = FakeRunner((0, "[]", ""))  # find_issue: no issues yet

    def answer_create(cmd, timeout=None, env=None, cwd=None, input_text=None):
        runner.calls.append((list(cmd), {"input_text": input_text}))
        if "POST" in cmd and f"repos/{REPO}/labels" in cmd:  # the work label is made first
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        if "POST" in cmd:
            created["body"] = json.loads(input_text)["body"]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(created), "")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    gh = GhRemote(REPO, runner=answer_create)
    store = MemoryStore()
    result = sync_work(
        gh,
        store,
        _work(),
        plan=PLAN,
        checks=CHECKS,
        delivery={},
        revision=1,
        binding_repo=REPO,
        origin_repo=REPO,
    )
    assert result.actions == ["issue:create #1"]
    post = [c for c in runner.calls if "POST" in c[0] and f"repos/{REPO}/issues" in c[0]][0]
    sent = json.loads(post[1]["input_text"])
    assert MARKER.format(id="W1") in sent["body"] and sent["labels"] == ["claude-hr-work"]
    assert all("Ship the greeting" not in a for c in runner.calls for a in c[0])


# ---- security review fixes (G1-G5) ----------------------------------------------------------------------------------------


def test_a_strangers_issue_holding_our_marker_is_never_adopted():
    """G1: anyone can open an issue carrying the guessable marker before the first sync; it is reported, not edited."""
    remote, store = FixtureRemote(REPO), MemoryStore()
    forged = "<!-- claude-hr-eng:begin work=W1 -->\nLast synchronized revision: 999999\n<!-- claude-hr-eng:end -->"
    planted = remote.foreign_issue(
        "[W1] Ship the greeting CLI", MARKER.format(id="W1") + "\n" + forged
    )
    result = _sync(remote, store, create_pr=False, head="")
    assert remote.get_issue(planted.number).body == planted.body  # never edited
    assert result.issue.number != planted.number and remote.creates == 1
    assert store.get_link("W1")["issue"] == result.issue.number
    assert result.actions[0] == f"issue:ignored #{planted.number}"
    found = [c for c in result.conflicts if c.get("untrusted")]
    assert found and found[0]["ref"] == f"#{planted.number}" and "not adopted" in found[0]["detail"]
    # a maintainer's issue (association OWNER) with the marker is adopted as before
    other, other_store = FixtureRemote(REPO), MemoryStore()
    mine = other.foreign_issue("t", MARKER.format(id="W1"), author="maint", association="MEMBER")
    assert _sync(other, other_store, create_pr=False, head="").issue.number == mine.number
    assert other.creates == 0


def test_a_strangers_issue_holding_a_discovery_marker_is_never_adopted():
    from claude_hr.eng import sync as S

    remote, store = FixtureRemote(REPO), MemoryStore()
    title, body = "Flaky clock in tests", "seen in CI run 42"
    marker = S.DISCOVER_MARKER.format(sha=S._sha(S._norm(title) + "\n" + S._norm(body))[:16])
    planted = remote.foreign_issue(title, marker)
    issue = discover(remote, store, "W1", title, body, binding_repo=REPO, origin_repo=REPO)
    assert issue.number != planted.number and remote.creates == 1
    assert remote.get_issue(planted.number).body == marker


def _row(number, body, **extra):
    row = {"number": number, "title": "t", "body": body, "state": "open"}
    row.update(extra)
    return row


def test_gh_remote_adopts_only_a_maintainers_or_its_own_issue():
    marker = MARKER.format(id="W1")
    stranger = _row(1, marker, author_association="NONE", user={"login": "mallory"})
    own = _row(2, marker, author_association="NONE", user={"login": "Me-Bot"})
    runner = FakeRunner(
        (0, json.dumps({"items": [stranger, own]}), ""), (0, json.dumps({"login": "me-bot"}), "")
    )
    gh = GhRemote(REPO, runner=runner)
    assert gh.find_issue(marker).number == 2 and gh.untrusted == [1]
    assert runner.calls[1][0][-1] == "user"  # the login is read once, through gh api user
    # OWNER / MEMBER / COLLABORATOR vouch by themselves; the login is cached, not read again
    row3 = _row(3, marker, author_association="COLLABORATOR")
    runner.answers = [(0, json.dumps({"items": [row3]}), "")]
    assert gh.find_issue(marker).number == 3 and gh.untrusted == []
    runner.answers = [(0, json.dumps({"items": [stranger]}), "")]
    assert gh.find_issue(marker) is None and gh.untrusted == [1]
    assert sum(1 for c in runner.calls if c[0][-1] == "user") == 1
    # when the login cannot be read (an app token), only the association counts: fail closed
    failing = FakeRunner((0, json.dumps({"items": [own]}), ""), (1, "", "gh: Forbidden (HTTP 403)"))
    assert GhRemote(REPO, runner=failing).find_issue(marker) is None


def test_gh_remote_find_pr_skips_a_strangers_pull_request():
    pr = {
        "number": 4,
        "title": "t",
        "body": "b",
        "state": "open",
        "head": {"ref": "feat/x", "sha": SHA},
        "base": {"ref": "main"},
        "author_association": "CONTRIBUTOR",
        "user": {"login": "mallory"},
    }
    runner = FakeRunner((0, json.dumps([pr]), ""), (0, json.dumps({"login": "me"}), ""))
    gh = GhRemote(REPO, runner=runner)
    assert gh.find_pr("feat/x") is None and gh.untrusted == [4]


def test_gh_remote_pins_the_host_and_drops_redirecting_variables(monkeypatch):
    """G5: a stray GH_HOST / GH_REPO / enterprise token must not send the request (and the token) elsewhere."""
    for name in ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    runner = FakeRunner((0, _issue_json(), ""))
    GhRemote(REPO, runner=runner).get_issue(7)
    argv, kw = runner.calls[0]
    assert argv[argv.index("--hostname") + 1] == "github.com" and kw["env"] is None
    monkeypatch.setenv("GH_HOST", "evil.example")
    monkeypatch.setenv("GH_REPO", "evil/repo")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "x")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "y")
    monkeypatch.setenv("GH_CONFIG_DIR", "kept-config")
    runner = FakeRunner((0, _issue_json(), ""))
    GhRemote(REPO, runner=runner).get_issue(7)
    argv, kw = runner.calls[0]
    assert argv[argv.index("--hostname") + 1] == "github.com"
    env = {k.upper(): v for k, v in kw["env"].items()}
    for name in ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        assert name not in env
    assert env["GH_CONFIG_DIR"] == "kept-config"


def test_short_drops_terminal_control_characters():
    from claude_hr.eng.model import short

    assert (
        short("ok\x1b]0;pwned\x07 \x1b[31mred\x9b2J\x00end\x7f", 200)
        == "ok ]0;pwned [31mred 2J end"
    )
    assert short("a\tb\nc", 10) == "a b c" and short("x" * 10, 5) == "xxxx…"


@pytest.mark.parametrize(
    ("secret", "label"),
    [
        ("postgres://admin:" + "pw4db@db.internal/app", "credentials in a URL"),
        ("eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig", "JWT"),
        ("glpat-" + "a" * 20, "GitLab token"),
        ("npm_" + "b" * 36, "npm token"),
        ("AIza" + "c" * 35, "Google API key"),
        ("sk_live_" + "d" * 24, "Stripe live key"),
        ("rk_live_" + "d" * 24, "Stripe live key"),
        ("ASIA" + "E" * 16, "AWS access key id"),
        ("gho_" + "F" * 36, "GitHub token"),
        ("ghs_" + "F" * 36, "GitHub token"),
        ("github_pat_" + "G" * 22, "GitHub fine-grained token"),
        ("xoxs-" + "1" * 12, "Slack token"),
        ("-----BEGIN PGP PRIVATE KEY BLOCK-----", "private key"),
        ("DB_PASSWORD=" + "hunter22", "password or token assignment"),
        ("AWS_SECRET_ACCESS_KEY=" + "abcdef", "password or token assignment"),
        ("MYSQL_PWD=" + "letmein", "password or token assignment"),
        ('"api_key": "' + "k3y" * 4 + '"', "password or token assignment"),
    ],
)
def test_one_secret_list_covers_state_and_the_github_record(secret, label):
    """G2: state.scan_secrets is the single superset; render_record refuses the same shapes."""
    from claude_hr.eng import state

    assert label in state.scan_secrets(f"run with {secret} please")
    with pytest.raises(EngError) as err:
        render_record(_work(f"deploy with {secret}"), None, [], {}, 1)
    assert err.value.code == "SECRET_IN_RECORD" and secret not in str(err.value)
    with pytest.raises(EngError) as err:
        state.sanitize({"next_step": f"use {secret}"})
    assert err.value.code == "secret-in-state"


@pytest.mark.parametrize(
    "prose",
    [
        "the password must be hashed with argon2",
        "Secret: rotate weekly",
        "password=${PASSWORD} from the vault",
        "token: <your token>",
        "max_tokens=4096 for the reviewer",
        "Bearer authentication-and-authorization for every endpoint",
        "clone git@github.com:acme/widgets.git and https://github.com/acme/widgets",
        "ssh://git@example.com:22/acme/widgets",
        "risk-assessment of sk-short keys",
    ],
)
def test_the_shared_secret_list_leaves_prose_alone(prose):
    from claude_hr.eng import state

    assert state.scan_secrets(prose) == []


@pytest.mark.parametrize(
    "where",
    [
        {"objective": "fix C:\\Users\\alice\\proj\\app.py"},
        {"next_step": "look at /home/alice/proj/app.py"},
        {"next_step": "compare with \\\\fileserver\\share\\x"},
    ],
)
def test_render_record_refuses_a_machine_path(where):
    """G3: a path on this machine names a person; state.json refuses it and so does the GitHub record."""
    remote, store = FixtureRemote(REPO), MemoryStore()
    with pytest.raises(EngError) as err:
        _sync(remote, store, work=_work(**where))
    assert err.value.code == "PATH_IN_RECORD"
    assert remote.creates == 0 and store.queue == {}


def test_render_record_refuses_a_machine_path_in_the_plan_and_keeps_repo_paths():
    plan = dict(PLAN, path="/Users/alice/work/docs/plans/x.md")
    with pytest.raises(EngError) as err:
        render_record(_work(), plan, [], {}, 1)
    assert err.value.code == "PATH_IN_RECORD"
    fine = render_record(
        _work("call GET /api/v1/users; see https://github.com/acme/widgets"), PLAN, CHECKS, {}, 1
    )
    assert "docs/plans/2026-12-12-greeting.md" in fine


def _hydrate_base(**over):
    item = {
        "id": "W9",
        "objective": "goal",
        "state": "active",
        "revision": 1,
        "criteria": [{"text": "x"}],
    }
    item.update(over)
    return {"schema": 1, "work": [item]}


@pytest.mark.parametrize(
    ("over", "field_name"),
    [
        ({"revision": "x"}, "revision"),
        ({"revision": float("inf")}, "revision"),
        ({"created": float("nan")}, "created"),
        ({"checkpoint": [1]}, "checkpoint"),
        ({"checkpoint": "x"}, "checkpoint"),
        ({"checkpoint": {"at": "soon"}}, "checkpoint.at"),
        ({"revisions": [[1, 2]]}, "revisions[0]"),
        ({"events": [{"kind": "note", "at": "soon"}]}, "events[0].at"),
        ({"criteria": 5}, "W9"),
    ],
)
def test_hydrate_refuses_hostile_types_as_state_invalid(tmp_path, over, field_name):
    """G4: a hostile state.json is refused as state-invalid naming the item and field, never a raw TypeError."""
    from eng_helpers import make_repo

    from claude_hr.eng import state
    from claude_hr.eng.ledger import Ledger

    repo = make_repo(tmp_path / "proj", {"a.py": "x = 1\n"})
    with Ledger.open(repo, create=True) as led:
        with pytest.raises(EngError) as err:
            state.hydrate(led, _hydrate_base(**over))
        assert err.value.code == "state-invalid"
        assert "W9" in str(err.value) and field_name in str(err.value)
        assert led.list_work(here_only=False) == []  # nothing half imported
        # an item that exists locally, compared with a hostile revision, is refused the same way
        assert state.hydrate(led, _hydrate_base()).created == ["W9"]
        with pytest.raises(EngError) as err:
            state.hydrate(led, _hydrate_base(revision="x"))
        assert err.value.code == "state-invalid"
        with pytest.raises(EngError) as err:
            state.hydrate(
                led,
                {"schema": 1, "work": [], "models": [{"role": "r", "input_tokens": float("inf")}]},
            )
        assert err.value.code == "state-invalid"


# ---- fix round 3 (f3): a required check is never dropped from the judged list ----------------------------------------------

UNUSUAL = [
    "Build & test",
    "Build \U0001f680 test",
    "build – linux",
    "m" + "x" * 150,
    "a#b=c",
    "it's",
]


def test_required_checks_from_protection_keep_every_name():
    from claude_hr.eng.sync import required_checks_for

    remote = FixtureRemote(REPO)
    remote.set_required("main", ["lint", *UNUSUAL, "x\x1b[2J"])
    names, source, dropped = required_checks_for(remote)
    assert source == "protection" and dropped == 0
    assert set(names) == {"lint", *UNUSUAL, "x\x1b[2J"}
    assert required_checks_for(remote, ("only this",))[:2] == (("only this",), "configured")


@pytest.mark.parametrize("bad", UNUSUAL)
def test_an_unusual_required_name_that_fails_or_is_missing_never_gives_success(bad):
    remote, store = FixtureRemote(REPO), MemoryStore()
    sha = _pr_head(remote, store)
    remote.set_checks(sha, [RemoteCheck("lint", "success")])
    missing = _sync(remote, store, revision=2, required_checks=("lint", bad))
    assert missing.delivery["ci"]["state"] == "pending"
    remote.set_checks(sha, [RemoteCheck("lint", "success"), RemoteCheck(bad, "failure")])
    failed = _sync(remote, store, revision=3, required_checks=("lint", bad))
    assert failed.delivery["ci"]["state"] == "failure"
    assert all(
        ord(c) < 128 for c in failed.delivery["ci"]["detail"]
    )  # shown escaped, compared exactly
    remote.set_checks(sha, [RemoteCheck("lint", "success"), RemoteCheck(bad, "success")])
    assert (
        _sync(remote, store, revision=4, required_checks=("lint", bad)).delivery["ci"]["state"]
        == "success"
    )
