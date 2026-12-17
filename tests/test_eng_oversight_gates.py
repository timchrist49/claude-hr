"""V9 boundaries, protection and independent oversight (package B1 of 0.7.1).

The managed ask rules for the boundary file and the lessons, the session-binding line and the dispatch asks of the hooks, the
bounds that apply to every delegate, the enforced/advisory table, the GitHub account pin, independent review, the plan-review
trigger, `eng model qualify|report` and the requirements analyst's assumptions. Everything runs in-process under the autouse
sandbox of conftest.py; `gh` is never started (its answer is monkeypatched).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import io
import json
import subprocess
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from eng_helpers import commit_all, git, make_repo, write

from claude_hr import config
from claude_hr.eng import checks, cli, cli_ext, oversight, policy
from claude_hr.eng import hooks as H
from claude_hr.eng import project as PR
from claude_hr.eng.errors import EngError
from claude_hr.eng.ledger import Ledger

REVIEWER = "hr-engineering:reviewer"
GATEWAY = {"ANTHROPIC_BASE_URL": "https://gateway.example.com/v1"}


def enrolled(path, **changes):
    top = make_repo(path)
    cfg = PR.default_project(top, client="fixture")
    if changes:
        cfg = dataclasses.replace(cfg, **changes)
    write(top, PR.CONFIG_REL, PR.render_project(cfg))
    commit_all(top, "enroll")
    return top


@dataclass
class Run:
    code: int
    out: str
    err: str


@pytest.fixture
def eng(monkeypatch):
    def run(top, *argv) -> Run:
        monkeypatch.chdir(top)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return Run(code, out.getvalue(), err.getvalue())

    return run


def hook(event, top, env=None, **payload):
    return H.handle(event, {"cwd": str(top), **payload}, env={} if env is None else env)


def dispatch(top, subagent, model=None, call="t1", session="s1", env=None, prompt="look"):
    params = {"subagent_type": subagent, "prompt": prompt}
    if model is not None:
        params["model"] = model
    return hook(
        "dispatch",
        top,
        env,
        session_id=session,
        tool_name="Agent",
        tool_use_id=call,
        tool_input=params,
    )


def decision(out):
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    return spec["permissionDecision"], spec["permissionDecisionReason"]


def open_item(top, work_id="W1"):
    with Ledger.open(top, create=True) as led:
        led.new_work(work_id, "ship the widget", ["it ships"])


# ---- 1. the managed ask rules --------------------------------------------------------------------------------------------------
PROTECTED = (
    "**/.claude/hr-eng.toml",
    "**/.claude/hr/lessons/**",
)


def test_the_boundary_file_the_lessons_and_lesson_trial_ask_first(sandbox):
    from claude_hr import baseline

    doc, _ = baseline.build(config.load())
    ask = doc["permissions"]["ask"]
    for target in PROTECTED:
        assert f"Edit({target})" in ask and f"Write({target})" in ask, target
    for prefix in ("claude-hr-ctl", "claude-hr ctl"):
        assert (
            f"Bash({prefix} eng lesson trial*)" in ask
            and f"Bash({prefix} eng lesson promote*)" in ask
        )
        # the commands that self-report a qualification, seal old approvals or re-pin the GitHub account ask too (any flag order)
        for verb in (
            "lesson specialist qualify",
            "lesson curate*--seal-legacy",
            "bind check*--pin-account",
        ):
            assert f"Bash({prefix} eng {verb}*)" in ask, verb
    # a tracked docs/lessons folder is reviewed as a diff in a pull request: this baseline reaches every project on the machine,
    # so no Edit/Write rule may match it
    assert not [r for r in ask if "docs/lessons" in r]
    assert len(ask) == len(set(ask))  # no duplicates
    # the rules are asks, never allows or denies: Claude Code evaluates deny, then ask, then allow, so an ask beats the broad
    # `Bash(claude-hr-ctl *)` allow rule a user may add (the same mechanism the existing verify/lesson rules rely on)
    assert not [r for r in doc["permissions"].get("allow", []) if "hr-eng" in r or "lesson" in r]
    assert not [r for r in doc["permissions"]["deny"] if "hr-eng.toml" in r]


def test_the_new_rules_merge_once_and_revert_exactly(sandbox):
    from claude_hr import baseline
    from claude_hr.settings_merge import apply_baseline, revert

    doc, atomic = baseline.build(config.load())
    mine = [
        r
        for r in doc["permissions"]["ask"]
        if "hr-eng.toml" in r or "lessons" in r or "lesson trial" in r
    ]
    assert (
        len(mine) == 4 + 2
    )  # Edit and Write of two targets, and the two spellings of `lesson trial`
    user = {
        "permissions": {"ask": ["Bash(rm *)", "Edit(**/.claude/hr-eng.toml)"]},
        "model": "opusplan",
    }
    merged, state, _ = apply_baseline(json.loads(json.dumps(user)), doc, None, atomic=atomic)
    ask = merged["permissions"]["ask"]
    assert all(r in ask for r in mine) and ask.count("Edit(**/.claude/hr-eng.toml)") == 1
    again, _, report = apply_baseline(merged, doc, state, atomic=atomic)
    assert again == merged and not report.set
    restored, _ = revert(merged, state)
    assert restored["permissions"]["ask"] == user["permissions"]["ask"]
    assert restored["model"] == "opusplan"


# ---- 2. the session binding at SessionStart and the provider ask at dispatch -----------------------------------------------------
def test_session_start_names_a_binding_mismatch_in_one_line(tmp_path, monkeypatch):
    from claude_hr.eng import gitx

    top = enrolled(tmp_path / "repo", github_repo="acme/widgets", providers_allow=("anthropic",))
    git(top, "remote", "add", "origin", "https://github.com/other/thing.git")

    def forbidden(*a, **k):
        raise AssertionError("the binding line must read the git config file, not run `git remote`")

    monkeypatch.setattr(gitx, "remote_url", forbidden)
    out = hook("start", top, GATEWAY, session_id="s1", source="startup")
    text = out["hookSpecificOutput"]["additionalContext"]
    lines = [ln for ln in text.splitlines() if "binding MISMATCH" in ln]
    assert len(lines) == 1
    assert "origin" in lines[0] and "provider" in lines[0] and "eng bind check" in lines[0]
    assert "other/thing" in lines[0]  # what was found, so the line is checkable


def test_session_start_is_silent_when_the_binding_agrees_or_the_policy_is_broken(tmp_path):
    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")
    git(top, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    text = hook("start", top, {}, session_id="s1", source="startup")["hookSpecificOutput"][
        "additionalContext"
    ]
    assert "binding MISMATCH" not in text
    # an unusable policy says nothing here (the brief still comes): the line is a safeguard, never a failure
    cfg = SimpleNamespace(policy_dict=lambda: {"providers": {"allow": ["no-such-kind"]}})
    assert H._binding_line(top, cfg, {"cwd": str(top)}, GATEWAY) == ""


def test_a_default_project_neither_asks_nor_reports_a_provider_mismatch(tmp_path):
    # a Bedrock, Vertex or gateway user has not chosen the packaged allow list: no prompt per agent, no line per session
    top = enrolled(tmp_path / "repo")
    for call, agent in (("t1", "hr-engineering:scout"), ("t2", "general-purpose")):
        assert dispatch(top, agent, call=call, env=GATEWAY) is None
        assert dispatch(top, agent, call=call + "b", env={"CLAUDE_CODE_USE_BEDROCK": "1"}) is None
    text = hook("start", top, GATEWAY, session_id="s1", source="startup")["hookSpecificOutput"][
        "additionalContext"
    ]
    assert "binding MISMATCH" not in text
    # `eng bind check` is the explicit command: it still compares with the packaged list
    facts = policy.SessionFacts("", "", "", "", GATEWAY)
    assert [b.subject for b in policy.check_binding(policy.Policy(), facts)] == ["provider"]


def test_dispatch_asks_when_the_provider_class_is_not_allowed(tmp_path):
    top = enrolled(tmp_path / "repo", providers_allow=("anthropic",))
    out = dispatch(top, "hr-engineering:scout", env=GATEWAY)
    kind, why = decision(out)
    assert kind == "ask" and "'custom'" in why and "[providers] allow" in why
    # the same for an agent that is not one of the plugin's roles
    assert decision(dispatch(top, "general-purpose", call="t2", env=GATEWAY))[0] == "ask"
    assert dispatch(top, "hr-engineering:scout", call="t3", env={}) is None
    allowed = enrolled(tmp_path / "ok", providers_allow=("anthropic", "headroom", "custom"))
    assert dispatch(allowed, "hr-engineering:scout", env=GATEWAY) is None
    # an owner who listed the route chose it: no ask, and no MISMATCH line either


def test_an_asked_dispatch_is_recorded_as_asked_and_counts_only_once_observed(tmp_path):
    top = enrolled(tmp_path / "repo", providers_allow=("anthropic",), max_escalations=5)
    open_item(top)
    assert decision(dispatch(top, "hr-engineering:reviewer", call="r1", env=GATEWAY))[0] == "ask"
    with Ledger.open(top) as led:
        ev = [e for e in led.events("W1", 100) if e["kind"] == "dispatch"][-1]
        assert ev["data"]["asked"] is True
        # a declined ask never observes: it is no independent reviewer
        assert checks.independent_dispatch_seen(led, "W1") is False
    hook(
        "observe", top, session_id="s1", tool_use_id="r1",
        tool_input={"subagent_type": "hr-engineering:reviewer"}, tool_response={},
    )  # fmt: skip
    with Ledger.open(top) as led:
        assert checks.independent_dispatch_seen(led, "W1") is True


def test_a_declined_architect_ask_uses_no_escalation_and_leaves_flight_after_the_cutoff(tmp_path):
    top = enrolled(tmp_path / "repo", fable="authorized")
    open_item(top)
    assert (
        decision(dispatch(top, "hr-engineering:architect", call="a1"))[0] == "ask"
    )  # no hypotheses
    with Ledger.open(top) as led:
        counts = H.dispatch_counts(led, item=led.get("W1"), session_id="s1")
        assert counts["escalations"] == 0 and counts["parallel"] == 1  # inside the cutoff
        assert checks.independent_dispatch_seen(led, "W1") is False
        sql = "UPDATE events SET at = at - 120 WHERE kind = 'dispatch'"
        led._x(sql)
        led._conn.commit()
        assert H.dispatch_counts(led, item=led.get("W1"), session_id="s1")["parallel"] == 0


def test_the_provider_ask_fails_open_on_a_broken_policy(tmp_path):
    top = enrolled(tmp_path / "repo")
    (top / PR.CONFIG_REL).write_text('[providers]\nallow = ["nonsense"]\n', encoding="utf-8")
    assert (
        dispatch(top, "hr-engineering:scout", env=GATEWAY) is None
    )  # handle() swallows the error: no decision


# ---- 7. the architect asks for the failed hypotheses first -----------------------------------------------------------------------
def test_an_architect_dispatch_asks_for_the_failed_hypotheses_first(tmp_path):
    top = enrolled(tmp_path / "repo", fable="authorized")
    open_item(top)
    kind, why = decision(dispatch(top, "hr-engineering:architect"))
    assert kind == "ask"
    assert "record the failed hypotheses first: claude-hr-ctl eng work hypothesis" in why
    with Ledger.open(top) as led:
        led.hypothesis("W1", "the cache is stale", "clearing it changed nothing")
    assert dispatch(top, "hr-engineering:architect", call="t2") is None
    assert dispatch(top, "hr-engineering:scout", call="t3") is None  # other roles are not asked


def test_an_architect_dispatch_proceeds_when_a_scope_change_trigger_is_open(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo", fable="authorized")
    open_item(top)
    revisions = [{"rev": str(n), "added": f"R{n}"} for n in (1, 2, 3)]
    plan = SimpleNamespace(revisions=revisions, revision=3, requirements=[], deliverables=[])
    monkeypatch.setattr(H, "_load_plan", lambda *a, **k: plan)
    assert dispatch(top, "hr-engineering:architect") is None
    monkeypatch.setattr(H, "_load_plan", lambda *a, **k: None)
    assert decision(dispatch(top, "hr-engineering:architect", call="t2"))[0] == "ask"


# ---- 8. the bounds apply to every delegate ----------------------------------------------------------------------------------------
def test_any_agent_counts_as_a_parallel_worker(tmp_path):
    top = enrolled(tmp_path / "repo", max_parallel=2)
    assert dispatch(top, "general-purpose", call="a") is None
    assert dispatch(top, "other-plugin:planner", call="b") is None
    kind, why = decision(dispatch(top, "general-purpose", call="c"))
    assert kind == "deny" and "in flight" in why
    # the observe hook clears an agent that is not one of the plugin's roles, and a failure clears it too
    hook(
        "observe",
        top,
        session_id="s1",
        tool_use_id="a",
        tool_input={"subagent_type": "general-purpose"},
        tool_response={},
    )
    assert dispatch(top, "general-purpose", call="d") is None
    hook(
        "observe", top, session_id="s1", tool_use_id="b", hook_event_name="PostToolUseFailure",
        tool_input={"subagent_type": "other-plugin:planner"},
    )  # fmt: skip
    assert dispatch(top, "hr-engineering:scout", call="e") is None


def test_another_agent_asking_for_opus_or_fable_is_a_paid_escalation(tmp_path):
    top = enrolled(tmp_path / "repo", max_escalations=1, max_parallel=20, fable="authorized")
    assert dispatch(top, "general-purpose", "haiku", call="a") is None  # not paid: never counted
    assert dispatch(top, "general-purpose", "opus", call="b") is None
    kind, why = decision(dispatch(top, "general-purpose", "opus", call="c"))
    assert kind == "deny" and "escalations" in why
    assert decision(dispatch(top, "other-plugin:x", "fable", call="d"))[0] == "deny"
    assert dispatch(top, "general-purpose", "sonnet", call="e") is None
    # the architect counts against the same budget
    assert "escalations" in decision(dispatch(top, "hr-engineering:architect", call="f"))[1]


def test_an_item_less_session_has_its_own_escalation_counter_that_expires(tmp_path):
    top = enrolled(tmp_path / "repo", max_escalations=1, max_parallel=20)
    assert dispatch(top, "general-purpose", "opus", call="a", session="s1") is None
    assert decision(dispatch(top, "general-purpose", "opus", call="b", session="s1"))[0] == "deny"
    assert (
        dispatch(top, "general-purpose", "opus", call="d", session="s2") is None
    )  # another session: its own count
    with Ledger.open(top) as led:
        assert H.dispatch_counts(led, session_id="s1")["escalations"] == 1
        assert H.dispatch_counts(led, session_id="s2")["escalations"] == 1
        assert (
            H.dispatch_counts(led)["escalations"] == 2
        )  # `eng route` has no session: every counter
        # the window: an escalation older than ESCALATION_WINDOW no longer counts (nothing reset it before)
        kept = json.loads(led.get_meta(H.FLIGHT_META))
        for entry in kept:
            entry["ts"] -= H.ESCALATION_WINDOW + 5
        led.set_meta(H.FLIGHT_META, json.dumps(kept))
        assert H.dispatch_counts(led, session_id="s1")["escalations"] == 0
    assert dispatch(top, "general-purpose", "opus", call="e", session="s1") is None


def test_a_stale_open_item_does_not_use_up_the_escalations_of_another_item(tmp_path):
    top = enrolled(tmp_path / "repo", max_escalations=1, max_parallel=20, fable="authorized")
    with Ledger.open(top, create=True) as led:
        led.new_work("W1", "stale", ["c"])
        led.event("W1", "dispatch", "architect", {"role": "architect", "id": "x"})
        led.event("W1", "dispatch", "architect", {"role": "architect", "id": "y"})
        led.new_work("W2", "other", ["c"], tree=None)
        led.attach_session("s2", "W2", "test")
        assert H.dispatch_counts(led, item=led.get("W2"), session_id="s2")["escalations"] == 0
        assert H.dispatch_counts(led, item=led.get("W1"), session_id="s1")["escalations"] == 2
    # a session on W2 may still ask opus and the architect: W1's consults are W1's
    assert dispatch(top, "general-purpose", "opus", call="o1", session="s2") is None


def test_every_open_item_is_summed_only_for_eng_route(tmp_path):
    top = enrolled(tmp_path / "repo", max_escalations=1)
    with Ledger.open(top, create=True) as led:
        led.new_work("W1", "one", ["c"])
        led.new_work("W2", "two", ["c"])
        for work in ("W1", "W2"):
            led.event(work, "dispatch", "architect", {"role": "architect", "id": work})
        assert H.dispatch_counts(led)["escalations"] == 2


def test_a_default_project_never_refuses_asks_or_counts_an_ordinary_agent(tmp_path):
    top = enrolled(
        tmp_path / "repo"
    )  # the packaged limits: max_parallel 3, max_escalations 2, allow anthropic+headroom
    bedrock = {"CLAUDE_CODE_USE_BEDROCK": "1"}
    for n in range(5):
        assert dispatch(top, "Explore", call=f"e{n}", env=bedrock) is None
    for n in range(4):
        assert dispatch(top, "general-purpose", "opus", call=f"o{n}", env=bedrock) is None
    with pytest.raises(EngError):
        Ledger.open(top)  # nothing was recorded, not even a ledger made: no counting at all
    # the plugin's own roles are not blocked by those agents either
    assert dispatch(top, "hr-engineering:scout", call="s1", env=bedrock) is None
    # nothing is written when they report back
    hook("observe", top, session_id="s1", tool_use_id="e0", tool_input={"subagent_type": "Explore"})
    with Ledger.open(top) as led:
        assert "e0" not in led.get_meta(H.FLIGHT_META)
        counts = H.dispatch_counts(led, session_id="s1")
        assert (counts["parallel"], counts["escalations"]) == (1, 0)  # only the scout


def test_an_explicit_policy_is_enforced_on_the_other_agents(tmp_path):
    top = enrolled(tmp_path / "repo", max_parallel=4, max_escalations=1)
    for n in range(4):
        assert dispatch(top, "Explore", call=f"e{n}") is None
    assert decision(dispatch(top, "Explore", call="e5"))[0] == "deny"
    explicit = enrolled(tmp_path / "x", max_escalations=1, providers_allow=("anthropic",))
    assert (
        dispatch(explicit, "Explore", call="p1") is None
    )  # not paid, parallel not set: nothing counted
    assert decision(dispatch(explicit, "Explore", call="p2", env=GATEWAY))[0] == "ask"
    assert dispatch(explicit, "general-purpose", "opus", call="o1") is None
    assert decision(dispatch(explicit, "general-purpose", "opus", call="o2"))[0] == "deny"
    with Ledger.open(explicit) as led:
        # recorded for the escalation count only: not a worker, so no parallel limit is in play
        assert H.dispatch_counts(led, session_id="s1")["parallel"] == 0


def test_the_policy_knows_which_bounds_the_project_set_itself():
    assert policy.Policy().explicit_bounds() == frozenset()
    pol = policy.Policy(
        budget=policy.Budget(max_parallel=1, max_escalations=0),
        providers_allow=("anthropic",),
        tools_deny=("WebFetch",),
    )
    assert pol.explicit_bounds() == {"parallel", "escalations", "providers", "tools"}
    assert policy.Policy(budget=policy.Budget(max_failed_hypotheses=1)).explicit_bounds() == set()


def test_two_agents_that_report_together_both_leave_flight(tmp_path):
    top = enrolled(tmp_path / "repo", max_parallel=5)
    for n in range(3):
        assert dispatch(top, "Explore", call=f"e{n}") is None
    with Ledger.open(top) as a, Ledger.open(top) as b:
        # interleave two read-modify-write cycles: the transaction makes the second wait for the first, so neither is lost
        H._record_flight(a, None, "observe", "x", {"id": "e0"})
        H._record_flight(b, None, "observe", "y", {"id": "e1"})
    with Ledger.open(top) as led:
        ids = [e["id"] for e in json.loads(led.get_meta(H.FLIGHT_META)) if e["kind"] == "observe"]
        assert ids == ["e0", "e1"]
        assert H.dispatch_counts(led, session_id="s1")["parallel"] == 1


def test_record_flight_reads_and_writes_inside_one_transaction(tmp_path):
    top = enrolled(tmp_path / "repo")
    with Ledger.open(top, create=True) as led:
        seen = []
        real = led.get_meta
        led.get_meta = lambda k, d="": seen.append(led._depth) or real(k, d)
        H._record_flight(led, None, "observe", "x", {"id": "z"})
        assert seen and all(
            depth >= 1 for depth in seen
        )  # the read happened under the write transaction


def test_eng_route_and_the_hook_call_the_same_function(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo")
    seen = []
    monkeypatch.setattr(H, "dispatch_counts", lambda led, **kw: seen.append(kw) or {"parallel": 7})
    with Ledger.open(top, create=True) as led:
        assert cli_ext._route_counts(led) == {"parallel": 7}
    assert seen == [{}]
    # and the hook reaches the same function by name (a refactor that forks the counting would break this)
    src = H._handle_dispatch.__code__.co_names + H._dispatch_other.__code__.co_names
    assert src.count("dispatch_counts") == 2


def test_tools_deny_and_fable_apply_to_other_agents(tmp_path):
    top = enrolled(tmp_path / "repo", tools_deny=("Bash",))
    kind, why = decision(dispatch(top, "general-purpose"))
    assert kind == "deny" and "[tools] deny" in why
    assert dispatch(top, "hr-engineering:scout") is None  # the plugin's own roles list their tools
    plain = enrolled(tmp_path / "plain")
    assert "fable" in decision(dispatch(plain, "general-purpose", "fable"))[1].lower()
    ok = enrolled(tmp_path / "ok", fable="authorized")
    assert dispatch(ok, "general-purpose", "fable") is None


def test_check_agent_dispatch_is_pure_and_fails_closed_on_the_budget():
    pol = policy.Policy(budget=policy.Budget(max_parallel=0))
    code, _ = policy.check_agent_dispatch(pol, counts={})
    assert code == "budget-parallel"  # a limit of 0 forbids the thing altogether
    assert policy.check_agent_dispatch(policy.Policy(), counts={"parallel": 1}) == ("", "")
    assert policy.is_escalation_model("claude-opus-4-5") and not policy.is_escalation_model("haiku")


def test_a_tools_deny_entry_spares_the_read_only_hr_core_agents_it_does_not_touch(tmp_path):
    # the baseline security-review gate needs hr-core:security-reviewer (tools: Read, Grep, Glob) in every project
    top = enrolled(tmp_path / "repo", tools_deny=("WebFetch",))
    assert dispatch(top, "hr-core:security-reviewer", call="s") is None
    assert decision(dispatch(top, "Explore", call="x"))[0] == "deny"  # unknown tools: refused
    assert decision(dispatch(top, "other-plugin:agent", call="y"))[0] == "deny"
    reads = enrolled(tmp_path / "reads", tools_deny=("Grep",))
    assert decision(dispatch(reads, "hr-core:security-reviewer", call="s"))[0] == "deny"
    pol = policy.Policy(tools_deny=("WebFetch",))
    assert policy.check_agent_dispatch(pol, agent="hr-core:explorer") == ("", "")
    assert policy.check_agent_dispatch(pol)[0] == "tool-denied"


def test_an_unnormalised_verdict_cannot_skip_the_self_approved_rule(tmp_path, eng):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    for word in ("Approved", " APPROVED ", "approved"):
        run = record(eng, top, "milestone", word)
        assert run.code == 0 and last_review(top)["verdict"] == "self_approved", word
    assert blockers(top) == ["milestone"]
    assert record(eng, top, "milestone", "LGTM").code != 0  # not a verdict at all


def test_the_table_and_the_skill_say_what_the_code_does():
    from pathlib import Path

    rows = {r["dimension"]: r["how"] for r in policy.enforcement_rows()}
    # SessionStart reports origin, working directory and (only when the project changed it) provider; the worktree of an item is `eng bind check --work`
    assert "origin, working-directory or provider" in rows["repository and worktree"]
    assert "bind check --work" in rows["repository and worktree"]
    assert "any [tools] deny entry refuses every delegated agent" in rows["tools deny"]
    assert "neither pinned nor checked by reads" in rows["GitHub destination and account"]
    skill = (
        Path(__file__).resolve().parents[1] / "plugins/hr-engineering/skills/eng-review/SKILL.md"
    )
    text = skill.read_text(encoding="utf-8")
    for word in (
        "failed-hypotheses",
        "conflicting-evidence",
        "self_approved",
        "--independent-evidence",
    ):
        assert word in text, word


# ---- 4. enforced or advice ----------------------------------------------------------------------------------------------------------
TABLE = [
    ("client label", "advisory"),
    ("repository and worktree", "reported at session start"),
    ("provider", "asked at agent dispatch"),
    ("tools deny", "only for delegated agents"),
    ("GitHub destination and account", "enforced for GitHub writes"),
    ("credentials, OS isolation, CI policy", "not enforced by claude-hr"),
]


def test_the_enforcement_table_is_pinned_and_printed_by_bind_check_and_status(tmp_path, eng):
    assert [(r["dimension"], r["level"]) for r in policy.enforcement_rows()] == TABLE
    top = enrolled(tmp_path / "repo")
    for argv in (("bind", "check"), ("status",)):
        out = eng(top, *argv).out
        for dimension, level in TABLE:
            assert any(dimension in ln and level in ln for ln in out.splitlines()), (
                argv,
                dimension,
            )
    data = json.loads(eng(top, "bind", "check", "--json").out)
    assert [(r["dimension"], r["level"]) for r in data["enforcement"]] == TABLE
    assert [
        (r["dimension"], r["level"])
        for r in json.loads(eng(top, "status", "--json").out)["enforcement"]
    ] == TABLE


def test_bind_check_prints_the_table_next_to_a_mismatch(tmp_path, eng):
    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")  # no origin remote: a mismatch
    run = eng(top, "bind", "check")
    assert (
        run.code == 1 and "BINDING_MISMATCH" in run.out and "not enforced by claude-hr" in run.out
    )


# ---- 3. the GitHub account ----------------------------------------------------------------------------------------------------------
def fake_gh(monkeypatch, answers):
    """procutil.run stand-in for `gh api user`: records argv and timeout, returns the next answer (stdout, returncode)."""
    from claude_hr import procutil

    calls = []

    def run(cmd, timeout=60, env=None, cwd=None, input_text=None):
        calls.append((list(cmd), timeout))
        out, rc = answers.pop(0) if len(answers) > 1 else answers[0]
        return subprocess.CompletedProcess(cmd, rc, out, "")

    monkeypatch.setattr(procutil, "run", run)
    return calls


def test_gh_account_reads_the_login_with_a_short_timeout_and_fails_to_unknown(monkeypatch):
    calls = fake_gh(monkeypatch, [("alice\n", 0)])
    assert cli_ext.gh_account() == "alice"
    argv, timeout = calls[0]
    assert argv[:2] == ["gh", "api"] and argv[-3:] == ["user", "--jq", ".login"] and timeout == 10
    for bad in (("", 1), ("ghp_" + "a" * 36 + "\n", 0), ("two words\n", 0), ("a\nb\n", 0)):
        fake_gh(monkeypatch, [bad])
        assert cli_ext.gh_account() == ""
    from claude_hr import procutil

    def boom(*a, **k):
        raise OSError("no gh")

    monkeypatch.setattr(procutil, "run", boom)
    assert cli_ext.gh_account() == ""


def test_bind_check_only_reads_the_pin_until_told_to_pin(tmp_path, eng, monkeypatch):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
    first = eng(top, "bind", "check")
    # nothing is pinned yet: it must not claim a pin, and it must not write one
    assert first.code == 0 and "alice is active, none pinned yet" in first.out
    assert "is the pinned one" not in first.out
    with Ledger.open(top) as led:
        assert led.get_meta(cli_ext.ACCOUNT_META) == ""
    assert json.loads(eng(top, "bind", "check", "--json").out)["gh_account"] == {
        "pinned": "",
        "active": "alice",
    }
    pin = eng(top, "bind", "check", "--pin-account")
    assert pin.code == 0 and "pinned this clone's GitHub writes to account alice" in pin.out
    assert "alice is the pinned one" in eng(top, "bind", "check").out
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "bob")
    other = eng(top, "bind", "check")
    assert (
        other.code == 1 and "gh_account" in other.out and "gh auth switch --user alice" in other.out
    )
    assert json.loads(eng(top, "bind", "check", "--json").out)["gh_account"] == {
        "pinned": "alice",
        "active": "bob",
    }
    assert (
        eng(top, "bind", "check", "--pin-account").code == 0
    )  # re-pinning is a deliberate command
    assert eng(top, "bind", "check").code == 0
    monkeypatch.setattr(
        cli_ext, "gh_account", lambda: ""
    )  # unknown: bind check reports it, no mismatch
    unknown = eng(top, "bind", "check")
    assert unknown.code == 0 and "pinned to bob" in unknown.out
    refused = eng(top, "bind", "check", "--pin-account")  # nothing to pin
    assert refused.code != 0 and "gh does not say" in (refused.out + refused.err)


def test_bind_check_without_a_ledger_claims_no_pin_and_makes_none(tmp_path, eng, monkeypatch):
    top = enrolled(tmp_path / "repo")  # no work item, no ledger
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
    run = eng(top, "bind", "check")
    assert run.code == 0 and "is the pinned one" not in run.out and "none pinned yet" in run.out
    with pytest.raises(EngError):
        Ledger.open(top)  # still no ledger: the read-only check created none


def sync_ctx(top, monkeypatch):
    cli.build_parser()  # registers cli_ext with the common module (its `_C`), as `main` does
    monkeypatch.chdir(top)
    return cli_ext._ctx(SimpleNamespace(json=False, cwd=None))


def test_a_github_write_pins_the_first_account_then_refuses_another(tmp_path, monkeypatch, capsys):
    from claude_hr.eng.remote import FixtureRemote, GhRemote

    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")
    open_item(top)
    ctx = sync_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
    cli_ext.check_account(ctx, GhRemote("acme/widgets"))  # the first write pins alice
    assert "pinned this clone's GitHub writes to account alice" in capsys.readouterr().err
    cli_ext.check_account(ctx, GhRemote("acme/widgets"))  # same account: fine, and silent
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "bob")
    with pytest.raises(EngError) as err:
        cli_ext.check_account(ctx, GhRemote("acme/widgets"))
    assert err.value.code == "BINDING_MISMATCH" and "alice" in str(err.value)
    cli_ext.check_account(
        ctx, FixtureRemote.__new__(FixtureRemote)
    )  # the in-memory fixture has no account


def test_a_github_write_refuses_when_the_pinned_account_cannot_be_read(tmp_path, monkeypatch):
    from claude_hr.eng.remote import GhRemote

    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")
    open_item(top)
    ctx = sync_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
    cli_ext.check_account(ctx, GhRemote("acme/widgets"))
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "")  # an app token, no user scope, a slow gh
    with pytest.raises(EngError) as err:
        cli_ext.check_account(ctx, GhRemote("acme/widgets"))
    # its own code (not a mismatch: nothing is known), a message that says the account could not be read and that nothing was
    # written, and how to go on
    assert err.value.code == "ACCOUNT_UNREADABLE" and "bind check --pin-account" in err.value.hint
    assert "could not be read" in str(err.value) and "Nothing was written" in str(err.value)
    assert "gh auth status" in err.value.hint and "retry" in err.value.hint
    # nothing pinned and nothing readable: nothing to compare, the write goes on
    fresh = enrolled(tmp_path / "fresh", github_repo="acme/widgets")
    open_item(fresh)
    ctx = sync_ctx(fresh, monkeypatch)
    cli_ext.check_account(ctx, GhRemote("acme/widgets"))


def test_a_gh_that_times_out_is_account_unreadable_not_a_mismatch(tmp_path, monkeypatch):
    from claude_hr import procutil
    from claude_hr.eng.remote import GhRemote

    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")
    open_item(top)
    ctx = sync_ctx(top, monkeypatch)
    real = cli_ext.gh_account
    monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
    cli_ext.check_account(ctx, GhRemote("acme/widgets"))  # pins alice
    monkeypatch.setattr(
        cli_ext, "gh_account", real
    )  # the real one, with a gh that does not answer in time

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(["gh"], 10)

    monkeypatch.setattr(procutil, "run", slow)
    with pytest.raises(EngError) as err:
        cli_ext.check_account(ctx, GhRemote("acme/widgets"))
    assert err.value.code == "ACCOUNT_UNREADABLE"
    with Ledger.open(top) as led:
        assert led.get_meta(cli_ext.ACCOUNT_META) == "alice"  # nothing was re-pinned


def sync_args(top, monkeypatch):
    cli.build_parser()
    monkeypatch.chdir(top)
    git(top, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    return SimpleNamespace(json=False, cwd=None, work=None)


def test_reads_never_pin_or_check_the_account_and_writes_do(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo", github_repo="acme/widgets")
    open_item(top)
    args = sync_args(top, monkeypatch)
    calls = []
    monkeypatch.setattr(cli_ext, "gh_account", lambda: calls.append(1) or "bob")
    with Ledger.open(top) as led:
        led.set_meta(cli_ext.ACCOUNT_META, "alice")
    with contextlib.closing(
        cli_ext._sync_open(args)
    ) as s:  # sync status, pull and ci open like this
        assert s.led is not None
    assert calls == []  # the read never started gh and was not refused by the other account
    with Ledger.open(top) as led:
        assert led.get_meta(cli_ext.ACCOUNT_META) == "alice"
        led.set_meta(cli_ext.ACCOUNT_META, "")
    with contextlib.closing(cli_ext._sync_open(args)) as s:
        monkeypatch.setattr(cli_ext, "gh_account", lambda: "alice")
        cli_ext._need_write(s)  # the first write pins alice ...
        monkeypatch.setattr(cli_ext, "gh_account", lambda: "bob")
        with pytest.raises(EngError) as err:
            cli_ext._need_write(s)  # ... and the next one as bob is refused
    assert err.value.code == "BINDING_MISMATCH"


def test_a_switched_off_project_never_starts_gh_for_a_write(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo", github_repo="acme/widgets", github_write=False)
    open_item(top)
    args = sync_args(top, monkeypatch)
    monkeypatch.setattr(
        cli_ext, "gh_account", lambda: (_ for _ in ()).throw(AssertionError("gh was started"))
    )
    with contextlib.closing(cli_ext._sync_open(args)) as s:
        with pytest.raises(EngError) as err:
            cli_ext._need_write(s)
    assert err.value.code == "sync-write-off"


# ---- 5. independent review ---------------------------------------------------------------------------------------------------------------
def record(eng, top, subject="milestone", verdict="approved", *extra):
    return eng(top, "review", "record", "W1", "--subject", subject, "--verdict", verdict, *extra)


def blockers(top, name="milestone"):
    trig = oversight.Trigger(name, "why", REVIEWER, "review")
    with Ledger.open(top) as led:
        return [b.subject for b in checks._trigger_blockers(led, "W1", [trig])]


def last_review(top):
    with Ledger.open(top) as led:
        return [e for e in led.events("W1", 100) if e["kind"] == "review"][-1]["data"]


def test_an_approval_without_an_observed_reviewer_is_stored_as_self_approved(tmp_path, eng):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    run = record(eng, top)
    assert run.code == 0 and "self_approved" in run.out and "--independent-evidence TEXT" in run.out
    data = last_review(top)
    assert data["verdict"] == "self_approved" and data["claimed_verdict"] == "approved"
    assert blockers(top) == ["milestone"]  # it clears nothing


def test_a_dispatched_reviewer_makes_the_approval_count_and_only_after_the_last_change(
    tmp_path, eng
):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    with Ledger.open(top) as led:
        led.event("W1", "dispatch", "reviewer dispatched", {"role": "reviewer", "id": "t1"})
        led.event("W1", "revised", "scope moved", None)  # a material change after the review ran
    assert "self_approved" in record(eng, top).out
    with Ledger.open(top) as led:
        led.event("W1", "dispatch", "reviewer dispatched", {"role": "reviewer", "id": "t2"})
    assert "self_approved" not in record(eng, top).out and last_review(top)["verdict"] == "approved"
    assert blockers(top) == []


@pytest.mark.parametrize("role", ["reviewer", "plan-reviewer", "architect"])
def test_each_independent_role_counts_and_a_builder_does_not(tmp_path, eng, role):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    with Ledger.open(top) as led:
        led.event("W1", "dispatch", "builder dispatched", {"role": "builder", "id": "b"})
        led.event("W1", "dispatch", "agent", {"role": "", "id": "g"})
    assert "self_approved" in record(eng, top).out
    with Ledger.open(top) as led:
        led.event("W1", "dispatch", f"{role} dispatched", {"role": role, "id": "x"})
    assert last_review(top)["verdict"] == "self_approved"
    assert "self_approved" not in record(eng, top).out


def test_a_dispatch_made_while_no_item_was_open_counts_through_the_flight_meta(tmp_path, eng):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    open_item(
        top, "W2"
    )  # two open leaves: the session has no item of its own, the dispatch is kept in the ledger meta
    assert dispatch(top, "hr-engineering:reviewer", call="r1") is None
    with Ledger.open(top) as led:
        assert [e["role"] for e in json.loads(led.get_meta(H.FLIGHT_META))] == ["reviewer"]
        assert not [e for e in led.events("W1", 100) if e["kind"] == "dispatch"]
    assert "self_approved" not in record(eng, top).out


def test_person_evidence_makes_the_approval_count_and_is_recorded(tmp_path, eng):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    run = record(
        eng,
        top,
        "milestone",
        "approved",
        "--independent-evidence",
        "PR 12 reviewed by A. Smith on GitHub",
    )
    assert run.code == 0 and "independent evidence recorded" in run.out
    assert last_review(top)["independent_evidence"] == "PR 12 reviewed by A. Smith on GitHub"
    assert blockers(top) == []
    for bad in ("ghp_" + "a" * 36, "x" * 301, "see C:\\Users\\me\\review.txt"):
        refused = record(eng, top, "milestone", "approved", "--independent-evidence", bad)
        assert refused.code == 2 and "--independent-evidence" in refused.err


def test_rejections_always_record_and_a_self_approval_cancels_nothing(tmp_path, eng):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    assert record(eng, top, "milestone", "rejected").code == 0
    assert last_review(top)["verdict"] == "rejected"
    assert record(eng, top, "milestone", "changes-requested").code == 0
    assert last_review(top)["verdict"] == "changes-requested"
    record(
        eng, top, "milestone", "approved", "--independent-evidence", "reviewed outside Claude Code"
    )
    assert blockers(top) == []
    record(eng, top)  # a later self-approval is stored but neither clears nor cancels the real one
    assert last_review(top)["verdict"] == "self_approved" and blockers(top) == []


@pytest.mark.parametrize("trigger", ["failed-hypotheses", "conflicting-evidence"])
def test_a_milestone_approval_does_not_clear_the_debugging_or_conflict_triggers(
    tmp_path, eng, trigger
):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    evidence = ("--independent-evidence", "reviewed elsewhere")
    record(eng, top, "milestone", "approved", *evidence)
    assert blockers(top, trigger) == [trigger]
    record(eng, top, trigger, "approved", *evidence)
    assert blockers(top, trigger) == []
    assert checks.TRIGGER_SUBJECTS[trigger] == trigger


# ---- 6. the plan-review trigger -----------------------------------------------------------------------------------------------------------
def names(facts):
    return [t.name for t in oversight.triggers(facts)]


def test_plan_review_is_due_for_a_consequential_plan_or_a_wide_revision():
    assert "plan-review-due" not in names({"requirements_total": 2, "requirements_changed": 1})
    found = [
        t for t in oversight.triggers({"requirements_total": 3}) if t.name == "plan-review-due"
    ]
    assert (
        len(found) == 1
        and found[0].role == "hr-engineering:plan-reviewer"
        and found[0].severity == "review"
    )
    assert "3 requirements" in found[0].reason
    two = [
        t
        for t in oversight.triggers({"requirements_total": 2, "requirements_changed": 2})
        if t.name == "plan-review-due"
    ]
    assert len(two) == 1 and "2 requirement IDs changed" in two[0].reason
    # for root items only: a child is covered by its root's plan
    assert "plan-review-due" not in names({"requirements_total": 5, "root_item": False})
    assert checks.TRIGGER_SUBJECTS["plan-review-due"] == "plan"


TODAY = datetime.date.today().isoformat()
LONG_AGO = "2020-01-01"
PLAN_REL = "docs/plans/p.md"


def fake_plan(monkeypatch, *rows, requirements=4):
    """A plan with revision log `rows` ((rev, date, added) triples) and `requirements` requirements."""
    from claude_hr.eng import plan as planmod

    log = [{"rev": str(rev), "date": date, "added": added} for rev, date, added in rows]
    reqs = [
        SimpleNamespace(
            id=f"R{n}", text="t", disposition="open", acceptance="a", evidence="", files=()
        )
        for n in range(1, requirements + 1)
    ]
    plan = SimpleNamespace(
        revision=len(log),
        revisions=log,
        requirements=reqs,
        deliverables=[],
        path=PLAN_REL,
        objective="",
    )
    monkeypatch.setattr(planmod, "load_plan", lambda top, rel: plan)
    return plan


def plan_ctx(top, monkeypatch):
    cli.build_parser()  # registers cli_ext with the common module (its `_C`), as `main` does
    monkeypatch.chdir(top)
    return cli_ext._ctx(SimpleNamespace(json=False, cwd=None))


def plan_item(top, plan=PLAN_REL, work_id="W1"):
    with Ledger.open(top, create=True) as led:
        led.new_work(work_id, "ship the widget", ["it ships"], plan=plan)


def plan_reason(top, ctx, work_id="W1"):
    with Ledger.open(top) as led:
        return cli_ext._plan_review_reason(ctx, led, led.get(work_id))


def test_a_big_plan_that_no_review_read_is_due_whatever_its_age(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo")
    fake_plan(
        monkeypatch, (1, LONG_AGO, ""), requirements=8
    )  # the plan existed before the item was opened: nobody read it, so it is due all the same
    plan_item(top)
    assert "8 requirements and no plan review has read it" in plan_reason(
        top, plan_ctx(top, monkeypatch)
    )
    # the item's opening day limits only which requirement CHANGES count: one changed ID is no trigger by itself, and the
    # size rule is the one that answers
    fake_plan(monkeypatch, (1, LONG_AGO, ""), (2, TODAY, "R9"), requirements=8)
    assert "no plan review has read it" in plan_reason(top, plan_ctx(top, monkeypatch))
    fake_plan(monkeypatch, (1, LONG_AGO, ""), (2, LONG_AGO, "R8 R9"), requirements=2)
    assert plan_reason(top, plan_ctx(top, monkeypatch)) == ""  # small, and changed before the item
    # a plan the item does not link is no trigger of its own
    with Ledger.open(top) as led:
        led.new_work("W2", "no plan of its own", ["c"])
    fake_plan(
        monkeypatch, (1, TODAY, ""), requirements=8
    )  # even a new plan: not W2's (the authoritative fallback)
    assert plan_reason(top, plan_ctx(top, monkeypatch), "W2") == ""


def plan_dispatch(top, revision, call="p1", plan=PLAN_REL, work="W1"):
    """A plan-reviewer dispatch of `work` as the hook stores it: the plan it was sent to and that plan's revision."""
    with Ledger.open(top) as led:
        led.event(
            work,
            "dispatch",
            "plan-reviewer",
            {"role": "plan-reviewer", "id": call, "plan": plan, "plan_revision": revision},
        )


def test_a_plan_created_or_revised_while_the_item_runs_is_due_until_an_approving_review_covers_it(
    tmp_path, eng, monkeypatch
):
    top = enrolled(tmp_path / "repo")
    fake_plan(
        monkeypatch, (1, TODAY, ""), requirements=4
    )  # created during the item, nobody read it
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    assert "4 requirements" in plan_reason(top, ctx)
    # the plan reviewer was sent to revision 1 (the hook stores it with the dispatch): a dispatch alone answers nothing
    plan_dispatch(top, 1)
    assert "4 requirements" in plan_reason(top, ctx)
    # the approving review that follows it stores the plan and the revision the reviewer read
    assert record(eng, top, "plan", "approved").code == 0
    review = last_review(top)
    assert review["verdict"] == "approved" and review["plan"] == PLAN_REL
    assert review["plan_revision"] == 1
    assert plan_reason(top, ctx) == ""
    # revised after that review, two IDs changed: due again, naming the revision it must be reviewed against
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5 R6"), requirements=6)
    assert "2 requirement IDs changed after plan revision 1" in plan_reason(top, ctx)
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5"), requirements=5)
    assert plan_reason(top, ctx) == ""  # one ID is not a wide revision
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5 R6"), requirements=6)
    # a plan reviewer sent to revision 2 and an approval after it answer it
    plan_dispatch(top, 2, "p2")
    assert record(eng, top, "plan", "approved").code == 0
    assert last_review(top)["plan_revision"] == 2
    assert plan_reason(top, ctx) == ""


def test_an_approval_covers_the_revision_the_reviewer_read_not_the_one_written_after(
    tmp_path, eng, monkeypatch
):
    # FB1-R3: the eng-plan flow applies the findings after the reviewer ran, then records the approval
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), requirements=2)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    plan_dispatch(top, 2)  # the reviewer read revision 2
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), (3, TODAY, "R5 R6"), requirements=6)
    assert record(eng, top, "plan", "approved").code == 0
    assert last_review(top)["verdict"] == "approved" and last_review(top)["plan_revision"] == 2
    assert "2 requirement IDs changed after plan revision 2" in plan_reason(top, ctx)
    # the person who vouches for the plan as it is now covers it
    assert record(eng, top, "plan", "approved", "--independent-evidence", "read it").code == 0
    assert last_review(top)["plan_revision"] == 3
    assert plan_reason(top, ctx) == ""


def test_a_dispatch_for_another_plan_covers_nothing_and_neither_does_an_item_less_one(
    tmp_path, eng, monkeypatch
):
    # FB1-R2: revision numbers of different plans are never compared
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), (3, TODAY, "R2"), requirements=4)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    flight = [
        {  # an earlier session without an item sent a plan-reviewer while ANOTHER plan was at revision 5
            "kind": "dispatch", "id": "m1", "ts": int(time.time()), "role": "plan-reviewer",
            "session": "s0", "plan": "docs/plans/other.md", "plan_revision": 5,
        },
        {  # and one from before the plan was stored with it
            "kind": "dispatch", "id": "m2", "ts": int(time.time()), "role": "plan-reviewer",
            "session": "s0", "plan_revision": 5,
        },
    ]  # fmt: skip
    with Ledger.open(top) as led:
        led.set_meta(H.FLIGHT_META, json.dumps([{"tree": led.tree_label, **e} for e in flight]))
    assert "4 requirements" in plan_reason(top, ctx)
    run = record(eng, top, "plan", "approved")  # independent (a dispatch was seen) ...
    assert run.code == 0 and "no plan-reviewer dispatch for docs/plans/p.md was seen" in run.out
    assert last_review(top)["verdict"] == "approved" and last_review(top)["plan_revision"] == 0
    assert "4 requirements" in plan_reason(top, ctx)  # ... but it read none of THIS plan
    # an item-less dispatch for THIS plan at its revision 3 is what the next approval covers
    flight.append(dict(flight[0], id="m3", plan=PLAN_REL, plan_revision=3))
    with Ledger.open(top) as led:
        led.set_meta(H.FLIGHT_META, json.dumps([{"tree": led.tree_label, **e} for e in flight]))
    assert record(eng, top, "plan", "approved").code == 0
    assert last_review(top)["plan_revision"] == 3
    assert plan_reason(top, ctx) == ""


def test_a_rejecting_plan_review_keeps_plan_review_due_and_finish_blocked(
    tmp_path, eng, monkeypatch
):
    # FB1-R4: a dispatch and a rejection must not answer the trigger
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    plan_dispatch(top, 1)
    assert record(eng, top, "plan", "rejected").code == 0
    assert "says rejected" in plan_reason(top, ctx)
    with Ledger.open(top) as led:
        due = cli_ext.due_triggers(ctx, led, led.get("W1"), "", check_definition=False)
        assert "plan-review-due" in [t.name for t in due]
        assert [b.subject for b in checks._trigger_blockers(led, "W1", due)].count(
            "plan-review-due"
        ) == 1
    # the plan is small enough that the size rule alone would not fire: the rejection still does
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=2)
    assert "says rejected" in plan_reason(top, ctx)
    # a later approving review that covers the revision answers it
    plan_dispatch(top, 1, "p2")
    assert record(eng, top, "plan", "approved").code == 0
    assert plan_reason(top, ctx) == ""
    with Ledger.open(top) as led:
        due = cli_ext.due_triggers(ctx, led, led.get("W1"), "", check_definition=False)
        assert "plan-review-due" not in [t.name for t in due]


def test_one_independent_plan_review_covers_every_item_of_that_plan(tmp_path, eng, monkeypatch):
    """A plan review is about the plan: the second item of an already reviewed plan needs no review of its own, until the
    plan changes again or a review rejects it. A review of ANOTHER plan covers nothing."""
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    plan_item(top, work_id="W2")
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    assert "4 requirements" in plan_reason(top, ctx, "W2")
    plan_dispatch(top, 1)
    assert record(eng, top, "plan", "approved").code == 0  # recorded on W1
    assert plan_reason(top, ctx) == "" and plan_reason(top, ctx, "W2") == ""
    # the plan changes: both are due again
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R3 R4"), requirements=4)
    assert "changed after plan revision 1" in plan_reason(top, ctx, "W2")
    # a rejection recorded on W1 keeps W2 blocked too
    plan_dispatch(top, 2, "p2")
    assert record(eng, top, "plan", "rejected").code == 0
    assert "says rejected" in plan_reason(top, ctx, "W2")
    # an item of another plan is not covered by W1's review
    with Ledger.open(top) as led:
        led.new_work("W3", "another plan", ["c"], plan="docs/plans/other.md")
    assert "no plan review has read it" in plan_reason(
        top, ctx, "W3"
    )  # W1's review is about the other plan


def test_a_review_of_an_older_revision_does_not_clear_the_plan_review_blocker(
    tmp_path, eng, monkeypatch
):
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=2)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    plan_dispatch(top, 1)
    assert record(eng, top, "plan", "approved").code == 0
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R3 R4"), requirements=4)
    with Ledger.open(top) as led:
        due = cli_ext.due_triggers(ctx, led, led.get("W1"), "", check_definition=False)
        assert "plan-review-due" in [t.name for t in due]
        # the approval of revision 1 stays on record, and still clears nothing for revision 2
        assert "plan-review-due" in [b.subject for b in checks._trigger_blockers(led, "W1", due)]


def test_a_plan_review_before_this_release_covers_the_revisions_up_to_its_day(
    tmp_path, monkeypatch
):
    # FB1-R-c: no plan path and no revision (0.7.0 or an early 0.7.1): the revisions dated on or before the day of the event
    top = enrolled(tmp_path / "repo")
    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    fake_plan(
        monkeypatch, (1, LONG_AGO, ""), (2, TODAY, "R1"), (3, tomorrow, "R5 R6"), requirements=6
    )
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    with Ledger.open(top) as led:
        led.event(
            "W1",
            "review",
            "plan: approved",
            {"subject": "plan", "reviewer": "x", "verdict": "approved"},
        )
    assert "2 requirement IDs changed after plan revision 2" in plan_reason(
        top, ctx
    )  # not 'every revision'
    with Ledger.open(top) as led:
        assert (
            checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=3, revisions=plan_log())
            == 2
        )
        # an early 0.7.1 event with a revision but no plan path is read the same way (the revision it names was the current one)
        led.event(
            "W1", "review", "plan: approved",
            {"subject": "plan", "reviewer": "x", "verdict": "approved", "plan_revision": 3},
        )  # fmt: skip
        assert (
            checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=3, revisions=plan_log())
            == 2
        )


def plan_log():
    return [
        {"rev": "1", "date": LONG_AGO},
        {"rev": "2", "date": TODAY},
        {"rev": "3", "date": (datetime.date.today() + datetime.timedelta(days=1)).isoformat()},
    ]


def test_a_plan_review_recorded_by_the_command_stores_the_revision_it_covers(
    tmp_path, eng, monkeypatch
):
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5 R6"), requirements=6)
    plan_item(top)
    run = record(eng, top, "plan", "approved", "--independent-evidence", "plan reviewed outside")
    assert run.code == 0
    assert last_review(top)["plan_revision"] == 2 and last_review(top)["plan"] == PLAN_REL
    assert plan_reason(top, plan_ctx(top, monkeypatch)) == ""
    # a self-approved review (no reviewer observed) covers nothing
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5 R6"), (3, TODAY, "R7 R8"), requirements=8)
    record(eng, top, "plan", "approved")
    assert last_review(top)["verdict"] == "self_approved"
    assert "changed after plan revision 2" in plan_reason(top, plan_ctx(top, monkeypatch))
    with Ledger.open(top) as led:  # a raw reader of the event must not take it for coverage either
        assert checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=3) == 2


def test_every_plan_review_subject_stores_the_plan_and_the_revision_it_read(
    tmp_path, eng, monkeypatch
):
    # R2-FD-1 live path: `--subject scope-change` (the answer to a scope-change REVIEW_REQUIRED) had no plan_revision
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R5 R6"), requirements=6)
    plan_item(top)
    plan_dispatch(top, 1)
    for subject in checks._PLAN_REVIEW_SUBJECTS:
        assert record(eng, top, subject, "approved").code == 0
        data = last_review(top)
        assert (data["verdict"], data["plan"], data["plan_revision"]) == (
            "approved",
            PLAN_REL,
            1,
        ), subject
    with Ledger.open(top) as led:
        assert checks.review_baseline(led, "W1", PLAN_REL) == 1  # never the legacy 10**9


def test_plan_review_due_reaches_finish_only_for_a_root_item_of_a_changed_plan(
    tmp_path, monkeypatch
):
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    with Ledger.open(top) as led:
        led.new_work("W1-fix", "hotfix", ["c"], parent="W1", plan=PLAN_REL)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(
        cli_ext, "_review_facts", lambda *a, **k: {}
    )  # the fake plan has no brief to check
    assert (
        "plan-review-due" in cli._PLAN_TRIGGERS
    )  # the filter the finish path applies to a non-gate item
    with Ledger.open(top) as led:
        due, note = cli._finish_triggers(ctx, led, "W1", "")
        root = [t.name for t in due]
        child = [t.name for t in cli._finish_triggers(ctx, led, "W1-fix", "")[0]]
    assert "plan-review-due" in root and "plan-review-due" not in child, note


def test_the_triggers_follow_what_no_review_read(tmp_path, eng, monkeypatch):
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, LONG_AGO, ""), requirements=8)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})

    def due():
        with Ledger.open(top) as led:
            found = cli_ext.due_triggers(ctx, led, led.get("W1"), "", check_definition=False)
            return [t.name for t in found]

    assert "plan-review-due" in due()  # big and no review read it: due, however old the plan is
    fake_plan(monkeypatch, (1, LONG_AGO, ""), (2, TODAY, "R9 R10"), requirements=10)
    assert "plan-review-due" in due()  # revised during the item, two IDs
    plan_dispatch(top, 2)  # a plan reviewer read revision 2 ...
    assert "plan-review-due" in due()  # ... and a dispatch alone answers nothing
    assert record(eng, top, "plan", "approved").code == 0
    assert "plan-review-due" not in due()


def test_a_plan_reviewer_dispatch_stores_the_plan_revision_it_was_sent_to(tmp_path, monkeypatch):
    top = enrolled(tmp_path / "repo")
    open_item(top)
    monkeypatch.setattr(
        H, "_load_plan", lambda *a, **k: SimpleNamespace(revision=3, path="docs/plans/auth.md")
    )
    assert dispatch(top, "hr-engineering:plan-reviewer", call="p1") is None
    with Ledger.open(top) as led:
        ev = [e for e in led.events("W1", 100) if e["kind"] == "dispatch"][-1]
        assert ev["data"]["plan_revision"] == 3 and ev["data"]["plan"] == "docs/plans/auth.md"
        # the dispatch alone covers nothing; it is what a later approval reads (for that plan only)
        assert checks.plan_reviewed_revision(led, "W1", "docs/plans/auth.md", revision=3) == 0
        assert checks.plan_read_revision(led, "W1", "docs/plans/auth.md", 3) == 3
        assert checks.plan_read_revision(led, "W1", "docs/plans/other.md", 3) == 0
        assert checks.plan_read_revision(led, "W1", "docs/plans/auth.md", 2) == 2  # capped
    # without an item the plan and revision go to the flight meta, from where they serve a later item of the session
    top2 = enrolled(tmp_path / "repo2")
    assert dispatch(top2, "hr-engineering:plan-reviewer", call="p2") is None
    with Ledger.open(top2) as led:
        entry = json.loads(led.get_meta(H.FLIGHT_META))[0]
        assert entry["plan_revision"] == 3 and entry["plan"] == "docs/plans/auth.md"
    # an item's own plan wins over the authoritative one
    top3 = enrolled(tmp_path / "repo3")
    with Ledger.open(top3, create=True) as led:
        led.new_work("W1", "ship the widget", ["it ships"], plan="docs/plans/mine.md")
    assert dispatch(top3, "hr-engineering:plan-reviewer", call="p3") is None
    with Ledger.open(top3) as led:
        ev = [e for e in led.events("W1", 100) if e["kind"] == "dispatch"][-1]
        assert ev["data"]["plan"] == "docs/plans/mine.md"


def test_a_dispatch_of_a_sibling_item_or_another_sessions_item_is_not_this_items_reviewer(tmp_path):
    top = enrolled(tmp_path / "repo")
    with Ledger.open(top, create=True) as led:
        led.new_work("P", "parent", ["c"])
        led.new_work("A", "one child", ["c"], parent="P")
        led.new_work("B", "sibling", ["c"], parent="P")
        led.new_work("Z", "someone else's item", ["c"])
        led.attach_session("sz", "Z", "test")
        led.attach_session("sa", "A", "test")
        led.event("B", "dispatch", "reviewer", {"role": "reviewer", "id": "b1"})  # a sibling
        led.event("Z", "dispatch", "reviewer", {"role": "reviewer", "id": "z1"})  # another item
        assert checks.independent_dispatch_seen(led, "A") is False
        # the parent's own dispatch counts for the child, the child's does not count for a sibling
        led.event("P", "dispatch", "reviewer", {"role": "reviewer", "id": "p1"})
        assert checks.independent_dispatch_seen(led, "A") is True
        assert checks.independent_dispatch_seen(led, "B") is True
    # the flight meta: another session's item is not this one, an unattributed or own session's entry is
    flight = [{"kind": "dispatch", "id": "m1", "ts": 2**31, "role": "reviewer", "session": "sz"}]
    with Ledger.open(top) as led:
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.independent_dispatch_seen(led, "B") is True  # (the parent's dispatch above)
    top2 = enrolled(tmp_path / "repo2")
    with Ledger.open(top2, create=True) as led:
        led.new_work("A", "a", ["c"])
        led.new_work("Z", "z", ["c"])
        led.attach_session("sz", "Z", "test")
        led.attach_session("sa", "A", "test")
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.independent_dispatch_seen(led, "A") is False
        flight[0]["session"] = "sa"
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.independent_dispatch_seen(led, "A") is True
        flight[0]["session"] = "nobody"
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.independent_dispatch_seen(led, "A") is True


def test_plan_scope_facts_match_the_plan_log():
    plan = SimpleNamespace(
        revisions=[{"rev": "1"}, {"rev": "2", "added": "R1, R2"}, {"rev": "3", "superseded": "R2:R3"}],
        revision=3, requirements=[1, 2, 3], deliverables=[1],
    )  # fmt: skip
    facts = oversight.plan_scope_facts(plan)
    assert (
        facts["requirements_changed"],
        facts["requirements_total"],
        facts["plan_revisions"],
    ) == (3, 3, 3)
    assert oversight.plan_scope_facts(plan, since=2)["requirements_changed"] == 2


# ---- 9. model qualify and model report ---------------------------------------------------------------------------------------------------
def test_model_qualify_prints_the_records_with_quality_then_token_columns(tmp_path, eng):
    records = [
        {"label": "slow", "task": "pagination", "role": "builder", "arm": "pilot", "correct": True, "input_tokens": 900, "output_tokens": 100},
        {"label": "fast", "task": "pagination", "role": "builder", "arm": "pilot", "correct": True, "input_tokens": 400, "output_tokens": 100},
        {"label": "wrong", "task": "pagination", "role": "tester", "arm": "baseline", "correct": False, "input_tokens": 10},
    ]  # fmt: skip
    path = tmp_path / "runs.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    run = eng(tmp_path, "model", "qualify", "--records", str(path))
    assert run.code == 0
    rows = run.out.splitlines()
    head = rows[0]
    assert (
        head.index("correct") < head.index("missed") < head.index("tokens") < head.index("retries")
    )
    body = [r for r in rows if r.rstrip().endswith(("fast", "slow", "wrong"))]
    assert [r.split()[-1] for r in body] == [
        "fast",
        "slow",
        "wrong",
    ]  # correctness first, then fewer tokens
    assert "builder" in body[0] and "500" in body[0] and "not correct" in run.out
    data = json.loads(eng(tmp_path, "model", "qualify", "--records", str(path), "--json").out)
    assert [r["label"] for r in data["records"]] == ["fast", "slow", "wrong"] and data["records"][
        0
    ]["tokens"] == 500
    plain = eng(tmp_path, "model", "qualify")
    assert plain.code == 0 and "Live qualification" in plain.out and "--records" in plain.out
    bad = tmp_path / "bad.json"
    bad.write_text('{"nope": 1}', encoding="utf-8")
    assert eng(tmp_path, "model", "qualify", "--records", str(bad)).code == 2


def test_model_report_lists_every_role_and_marks_unavailable_and_never_observed_ones(tmp_path, eng):
    from claude_hr.eng import routing

    top = enrolled(tmp_path / "repo")  # [models] fable = "auto": the architect cannot be dispatched
    run = eng(top, "model", "report")
    assert run.code == 0
    for role in routing.roles():
        assert f"{role} (" in run.out, role
    assert run.out.count("never observed") == len(routing.roles())
    assert "architect (fable): never observed" in run.out and "UNAVAILABLE" in run.out
    data = json.loads(eng(top, "model", "report", "--json").out)["roles"]
    by_role = {r["role"]: r for r in data}
    assert list(by_role) == list(routing.roles())
    assert by_role["architect"]["unavailable"] and not by_role["scout"]["unavailable"]
    assert by_role["scout"]["runs"] == 0
    # one role ran: it is no longer "never observed", the others still are
    with Ledger.open(top, create=True) as led:
        led.record_model("scout", "haiku", "claude-haiku-4-5", input_tokens=5, source="hook")
    after = eng(top, "model", "report")
    assert (
        "scout (haiku): 1 run(s)" in after.out
        and after.out.count("never observed") == len(routing.roles()) - 1
    )
    unavailable = enrolled(tmp_path / "ok", fable="authorized")
    assert not [
        r
        for r in json.loads(eng(unavailable, "model", "report", "--json").out)["roles"]
        if r["unavailable"]
    ]


# ---- 10. the requirements analyst and the plan skill ----------------------------------------------------------------------------------------
def test_the_requirements_analyst_returns_assumptions_and_the_skill_records_the_ids():
    from eng_helpers import REPO_ROOT

    agent = (REPO_ROOT / "plugins/hr-engineering/agents/requirements-analyst.md").read_text(
        encoding="utf-8"
    )
    assert "Assumptions." in agent and "six parts" in agent
    assert agent.index("Assumptions.") < agent.index("Dependencies.") < agent.index("Questions.")
    skill = (REPO_ROOT / "plugins/hr-engineering/skills/eng-plan/SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "assumptions" in skill and "record the returned requirement IDs in the plan" in skill


# ---- 11. round 2 of the review fixes (plan-review semantics, abbreviations, asked dispatches, status binding) -----------------
def _walk_parsers(parser):
    import argparse

    yield parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                yield from _walk_parsers(sub)


def test_no_eng_parser_accepts_an_abbreviated_flag(tmp_path, eng):
    # the managed ask rules match the flag text as typed (`bind check*--pin-account*`): `--pin` must not mean `--pin-account`
    parsers = list(_walk_parsers(cli.build_parser()))
    assert len(parsers) > 40
    assert [p.prog for p in parsers if p.allow_abbrev] == []
    top = enrolled(tmp_path / "repo")
    open_item(top)
    for argv in (
        ("bind", "check", "--pin"),
        ("bind", "check", "--p"),
        ("lesson", "curate", "--seal"),
    ):
        assert eng(top, *argv).code == 2, argv
    with Ledger.open(top) as led:
        assert led.get_meta(cli_ext.ACCOUNT_META) == ""  # nothing was pinned


def finish_material(top, ctx):
    """The `material` flag that `eng work finish` computes for W1 (the plan changed since its last review or first check)."""
    found, flags = [], []
    with Ledger.open(top) as led:
        cli._finish_triggers(ctx, led, "W1", "", found, flags)
    return flags


def test_a_plan_review_before_this_release_never_makes_the_plan_material(tmp_path, monkeypatch):
    # R2-FD-1/SEC-R4: the legacy baseline (10**9) covers every revision so far, so nothing counts after it
    rows = [(n, TODAY, f"R{n}") for n in range(1, 5)]
    plan = SimpleNamespace(
        revisions=[{"rev": str(n), "added": a} for n, _d, a in rows],
        revision=4,
        requirements=[1],
        deliverables=[],
    )
    facts = oversight.plan_scope_facts(plan, 10**9)
    assert (facts["plan_revisions"], facts["requirements_changed"]) == (0, 0)
    assert (
        oversight.plan_scope_facts(plan, 4)["plan_revisions"] == 1
    )  # the revision the review stands for
    assert oversight.plan_scope_facts(plan, 5)["plan_revisions"] == 0
    assert oversight.plan_scope_facts(plan, 0)["plan_revisions"] == 4
    # through finish: the same item is material with no review, and not with an old approval that carries no revision
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, *rows, requirements=2)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    assert finish_material(top, ctx) == [True]
    with Ledger.open(top) as led:
        led.event(
            "W1", "review", "old", {"subject": "plan", "reviewer": "x", "verdict": "approved"}
        )
        assert checks.review_baseline(led, "W1") > 1000
    assert finish_material(top, ctx) == [False]


def test_a_rejecting_or_future_or_other_plan_review_does_not_move_the_baseline(
    tmp_path, monkeypatch
):
    # R2-FD-2/SEC-R3: only an approving review that no newer rejection cancels feeds the baseline
    rows = [(n, TODAY, f"R{n}") for n in range(1, 6)]
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, *rows, requirements=2)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})

    def event(subject, verdict, revision, **more):
        data = {"subject": subject, "reviewer": "x", "verdict": verdict, "plan": PLAN_REL}
        with Ledger.open(top) as led:
            return led.event(
                "W1", "review", f"{subject}: {verdict}", {**data, "plan_revision": revision, **more}
            )

    def base():
        with Ledger.open(top) as led:
            return checks.review_baseline(led, "W1", PLAN_REL)

    event("scope-change", "approved", 2)
    assert base() == 2
    event(
        "plan", "rejected", 5
    )  # under another subject name: the same plan, so it cancels the approval above
    assert base() == 0 and finish_material(top, ctx) == [True]
    event("plan", "changes-requested", 5)
    assert base() == 0 and finish_material(top, ctx) == [True]
    # a review dated in the future (imported or forged) feeds nothing
    seq = event("plan", "approved", 5)
    with Ledger.open(top) as led:
        led._x("UPDATE events SET at = at + 100000 WHERE seq = ?", (seq,))
        led._conn.commit()
    assert base() == 0
    # a review that names another plan feeds nothing for this one
    event("plan", "approved", 5, plan="docs/plans/other.md")
    assert base() == 0
    event("plan", "approved", 5)
    assert base() == 5 and finish_material(top, ctx) == [False]


def test_an_asked_dispatch_that_failed_counts_as_nothing(tmp_path):
    # FB1-R6: a failed or interrupted asked call produced no review and used no escalation
    top = enrolled(tmp_path / "repo", fable="authorized")
    open_item(top)
    assert (
        decision(dispatch(top, "hr-engineering:architect", call="a1"))[0] == "ask"
    )  # asked: no hypotheses
    hook(
        "observe", top, session_id="s1", tool_use_id="a1", hook_event_name="PostToolUseFailure",
        tool_input={"subagent_type": "hr-engineering:architect"}, is_interrupt=True,
    )  # fmt: skip
    with Ledger.open(top) as led:
        assert checks.independent_dispatch_seen(led, "W1") is False
        assert H.dispatch_counts(led, item=led.get("W1"), session_id="s1")["escalations"] == 0
    # the same call, reported: it ran
    assert decision(dispatch(top, "hr-engineering:architect", call="a2"))[0] == "ask"
    hook(
        "observe", top, session_id="s1", tool_use_id="a2",
        tool_input={"subagent_type": "hr-engineering:architect"}, tool_response={},
    )  # fmt: skip
    with Ledger.open(top) as led:
        assert checks.independent_dispatch_seen(led, "W1") is True
        assert H.dispatch_counts(led, item=led.get("W1"), session_id="s1")["escalations"] == 1


def test_a_failed_observe_in_the_flight_meta_keeps_its_flag_and_counts_nothing(tmp_path):
    top = enrolled(tmp_path / "repo", fable="authorized")
    with Ledger.open(top, create=True) as led:
        led.new_work(
            "W1", "ship", ["it ships"]
        )  # before the dispatch: a meta entry counts from the item's last change on
        asked = {"role": "architect", "id": "a1", "session": "s1", "asked": True}
        H._record_flight(led, None, "dispatch", "x", asked)
        H._record_flight(led, None, "observe", "y", {"id": "a1", "failed": True, "session": "s1"})
        assert json.loads(led.get_meta(H.FLIGHT_META))[-1]["failed"] is True
        assert H.dispatch_counts(led, session_id="s1")["escalations"] == 0
        assert (
            H.dispatch_counts(led, session_id="s1")["parallel"] == 0
        )  # a failed observe still ends the flight
        assert checks.independent_dispatch_seen(led, "W1") is False
        H._record_flight(
            led, None, "observe", "z", {"id": "a1", "session": "s1"}
        )  # a report: it ran
        assert checks.independent_dispatch_seen(led, "W1") is True
        assert H.dispatch_counts(led, session_id="s1")["escalations"] == 1


def test_only_a_dispatch_recorded_for_that_call_opens_an_observe(tmp_path):
    # FB1-R7/SEC-R9: providers alone records no dispatch, so no observe may fill the 40-entry flight meta
    top = enrolled(tmp_path / "repo", providers_allow=("anthropic",))
    assert (
        dispatch(top, "hr-engineering:plan-reviewer", call="pr1") is None
    )  # item-less: a meta entry
    for n in range(60):
        assert dispatch(top, "Explore", call=f"e{n}") is None
        hook(
            "observe", top, session_id="s1", tool_use_id=f"e{n}",
            tool_input={"subagent_type": "Explore"},
        )  # fmt: skip
    with Ledger.open(top) as led:
        kept = json.loads(led.get_meta(H.FLIGHT_META))
        assert [(e["kind"], e["id"]) for e in kept] == [("dispatch", "pr1")]
    # no ledger at all: the observe makes none
    bare = enrolled(tmp_path / "bare", providers_allow=("anthropic",))
    hook(
        "observe", bare, session_id="s1", tool_use_id="e1", tool_input={"subagent_type": "Explore"}
    )
    with pytest.raises(EngError):
        Ledger.open(bare)
    # escalations explicit and a model that is not paid: the dispatch records nothing, so its report records nothing
    esc = enrolled(tmp_path / "esc", max_escalations=1)
    assert dispatch(esc, "general-purpose", "haiku", call="h1") is None
    other = {"subagent_type": "general-purpose"}
    hook("observe", esc, session_id="s1", tool_use_id="h1", tool_input=other)
    with pytest.raises(EngError):
        Ledger.open(esc)
    # a recorded dispatch (paid) still gets its observe
    assert dispatch(esc, "general-purpose", "opus", call="o1") is None
    hook("observe", esc, session_id="s1", tool_use_id="o1", tool_input=other)
    with Ledger.open(esc) as led:
        assert [e["kind"] for e in json.loads(led.get_meta(H.FLIGHT_META))] == [
            "dispatch",
            "observe",
        ]


def test_eng_status_does_not_report_the_packaged_provider_list_as_a_mismatch(
    tmp_path, eng, monkeypatch
):
    # FB1-R10: SessionStart and the dispatch stay silent about it, so `eng status` must too
    top = enrolled(tmp_path / "repo")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    status = json.loads(eng(top, "status", "--json").out)
    assert status["binding"]["ok"] is True and status["binding"]["blockers"] == []
    explicit = enrolled(tmp_path / "x", providers_allow=("headroom",))
    status = json.loads(eng(explicit, "status", "--json").out)
    assert status["binding"]["ok"] is False
    assert status["binding"]["blockers"][0]["subject"] == "provider"


def test_the_known_agent_tools_are_what_the_agent_files_grant():
    from eng_helpers import REPO_ROOT

    for name, tools in policy._KNOWN_AGENT_TOOLS.items():
        path = REPO_ROOT / "plugins/hr-core/agents" / f"{name.split(':')[1]}.md"
        line = next(
            ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith("tools:")
        )
        assert [t.strip() for t in line[6:].split(",")] == [t.strip() for t in tools.split(",")], (
            name
        )


# ---- 12. round 4 (g1): the plan review before the item exists, trigger names, sibling items, imported reviews ----------------
def pre_item_dispatch(top, monkeypatch, plan=PLAN_REL, revision=2, call="pre1"):
    """A plan-reviewer sent by the REAL dispatch hook while no work item existed (the eng-plan flow), an hour before `work new`."""
    monkeypatch.setattr(
        H, "_load_plan", lambda *a, **k: SimpleNamespace(revision=revision, path=plan)
    )
    assert dispatch(top, "hr-engineering:plan-reviewer", call=call) is None
    with Ledger.open(top, create=True) as led:
        flight = json.loads(led.get_meta(H.FLIGHT_META))
        for entry in flight:
            entry["ts"] = int(time.time()) - 3600
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
    return flight


def test_a_plan_reviewer_sent_before_the_item_exists_covers_the_plan_it_read(
    tmp_path, eng, monkeypatch
):
    # R3-FF1-1: plan new -> plan-reviewer -> work new -> review record -> finish (documented in eng-plan step 6)
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), requirements=4)
    flight = pre_item_dispatch(top, monkeypatch)
    assert flight[0]["plan"] == PLAN_REL and flight[0]["plan_revision"] == 2
    plan_item(top)  # `work new --plan`: its opened event is later than the dispatch
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    assert "4 requirements" in plan_reason(top, ctx)  # the dispatch alone covers nothing
    run = record(eng, top, "plan", "approved")
    assert run.code == 0 and "self_approved" not in run.out and "covers no revision" not in run.out
    data = last_review(top)
    assert (data["verdict"], data["plan"], data["plan_revision"]) == ("approved", PLAN_REL, 2)
    assert plan_reason(top, ctx) == ""
    with Ledger.open(top) as led:
        due = cli_ext.due_triggers(ctx, led, led.get("W1"), "", check_definition=False)
        assert "plan-review-due" not in [t.name for t in due]
        assert checks._trigger_blockers(led, "W1", due) == []


def test_a_plan_reviewer_sent_before_the_item_for_another_plan_or_never_observed_covers_nothing(
    tmp_path, eng, monkeypatch
):
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), requirements=4)
    pre_item_dispatch(top, monkeypatch, plan="docs/plans/other.md")
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    run = record(eng, top, "plan", "approved")
    assert run.code == 0 and "self_approved" in run.out  # not a reviewer of THIS item or plan
    assert last_review(top)["verdict"] == "self_approved"
    assert "4 requirements" in plan_reason(top, ctx)
    # the same plan, but the hook asked and no observe shows the call ran: it counts for nothing
    with Ledger.open(top) as led:
        flight = json.loads(led.get_meta(H.FLIGHT_META))
        flight.append(
            dict(flight[0], id="asked1", plan=PLAN_REL, plan_revision=2, asked=True),
        )
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.plan_read_revision(led, "W1", PLAN_REL, 2) == 0
        flight.append({"kind": "observe", "id": "asked1", "ts": int(time.time()), "session": "s1"})
        led.set_meta(H.FLIGHT_META, json.dumps(flight))
        assert checks.plan_read_revision(led, "W1", PLAN_REL, 2) == 2


def test_an_approval_under_a_trigger_name_covers_the_plan_and_the_hint_says_so(
    tmp_path, eng, monkeypatch
):
    # R3-FF1-3: scope-change, plan-review-due and requirements-intake are the subject plan, for coverage as for rejections
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    plan_dispatch(top, 1)
    for subject in ("plan-review-due", "scope-change", "requirements-intake"):
        # each rejection cancels the approval before it: only the approval after it can cover the plan
        assert record(eng, top, subject, "rejected").code == 0
        assert "says rejected" in plan_reason(top, ctx), subject
        assert record(eng, top, subject, "approved").code == 0
        assert plan_reason(top, ctx) == "", subject
    bad = eng(top, "review", "record", "W1", "--subject", "Not A Subject", "--verdict", "approved")
    assert bad.code != 0
    assert "plan-review-due, scope-change and requirements-intake are the subject plan" in bad.err


def hostile_review(plan=PLAN_REL, verdict="approved", revision=999):
    return {
        "at": 1000,
        "kind": "review",
        "data": {
            "subject": "plan",
            "reviewer": "x",
            "verdict": verdict,
            "plan": plan,
            "plan_revision": revision,
        },
    }


def test_a_hydrated_review_is_shown_never_counted(tmp_path, eng, monkeypatch):
    # R4-SEC-1: a committed state.json that carries an approving (or rejecting) plan review of the same plan
    from claude_hr.eng import state

    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    with Ledger.open(top) as led:
        item = {"id": "X", "objective": "forged", "criteria": [{"text": "x"}], "plan": PLAN_REL}
        item["tree_label"] = led.tree_label  # the file claims this work tree
        item["events"] = [hostile_review(), hostile_review(verdict="rejected", revision=1)]
        state.hydrate(led, {"schema": 1, "work": [item]})
        shown = [e for e in led.events("X", 50) if e["kind"] == "review"]
        assert len(shown) == 2 and all(e["data"]["imported"] is True for e in shown)  # shown ...
        assert (
            checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=1) == 0
        )  # ... not counted
        assert checks.plan_review_verdict_open(led, "W1", PLAN_REL) == ""
        assert checks.review_baseline(led, "W1", PLAN_REL) == 0
        assert (
            checks.plan_reviewed_revision(led, "X", PLAN_REL, revision=1) == 0
        )  # not even for itself
        assert led.get("X")["origin"] == "imported"
    assert "4 requirements and no plan review has read it" in plan_reason(top, ctx)
    assert "4 requirements and no plan review has read it" in plan_reason(top, ctx, "X")
    # a state hydrated before events were marked: its item (origin imported) still lends no review to a sibling
    with Ledger.open(top) as led:
        with led.tx():
            led._x("UPDATE events SET data=json_remove(data, '$.imported') WHERE work='X'")
        assert checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=1) == 0
        assert checks.plan_review_verdict_open(led, "W1", PLAN_REL) == ""
    # a review recorded locally counts as before
    plan_dispatch(top, 1, work="W1")
    assert record(eng, top, "plan", "approved").code == 0
    assert plan_reason(top, ctx) == ""


def test_a_plan_reviewer_is_recorded_against_the_plan_its_prompt_names(tmp_path, eng, monkeypatch):
    # R4-FG1-1: the second initiative: an older plan is authoritative (approved), the new one is a draft; the reviewer is sent to
    # the NEW one, and that is the plan the dispatch must be stored against (not the authoritative one, not the item's)
    top = enrolled(tmp_path / "repo")
    for name in ("old.md", "new.md"):
        (top / "docs" / "plans").mkdir(parents=True, exist_ok=True)
        (top / "docs" / "plans" / name).write_text("# plan\n", encoding="utf-8")
    loaded: list[str] = []

    def load(top_dir, cfg, rel):
        loaded.append(rel)
        return SimpleNamespace(revision=5, path=rel or "docs/plans/old.md")

    monkeypatch.setattr(H, "_load_plan", load)
    prompt = "Review docs/plans/new.md: every requirement needs an implementing step."
    assert dispatch(top, "hr-engineering:plan-reviewer", call="n1", prompt=prompt) is None
    with Ledger.open(top, create=True) as led:
        entry = json.loads(led.get_meta(H.FLIGHT_META))[0]
        assert (entry["plan"], entry["plan_revision"], entry["tree"]) == (
            "docs/plans/new.md",
            5,
            led.tree_label,
        )
    assert loaded[-1] == "docs/plans/new.md"
    # the prompt names no plan: the authoritative one, as before; a name that is not a plan file of this project is ignored
    assert (
        dispatch(top, "hr-engineering:plan-reviewer", call="n2", prompt="look at docs/x.md") is None
    )
    with Ledger.open(top) as led:
        assert json.loads(led.get_meta(H.FLIGHT_META))[-1]["plan"] == "docs/plans/old.md"
    # a session whose only open item links the OLD plan: the dispatch is still stored against the plan it was sent to
    with Ledger.open(top, create=True) as led:
        led.new_work("W1", "ship the widget", ["it ships"], plan="docs/plans/old.md")
    assert (
        dispatch(top, "hr-engineering:plan-reviewer", call="n3", prompt=prompt, session="s9")
        is None
    )
    with Ledger.open(top) as led:
        sent = [e for e in led.events("W1", 50) if e["kind"] == "dispatch"]
        assert sent and sent[-1]["data"]["plan"] == "docs/plans/new.md"


def test_a_plan_path_of_another_work_tree_is_not_the_plan_the_prompt_names(tmp_path, monkeypatch):
    # the security review of 0.7.1: after a slash only this work tree's own path or a './' may precede the plan path
    top = enrolled(tmp_path / "repo")
    plans = top / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / "a.md").write_text("# plan\n", encoding="utf-8")

    def named(text):
        return H._plan_named(top, {"prompt": text})

    here = top.as_posix()
    assert named("review docs/plans/a.md") == "docs/plans/a.md"
    assert named("review ./docs/plans/a.md now") == "docs/plans/a.md"
    assert named(f"review {here}/docs/plans/a.md") == "docs/plans/a.md"
    assert named(f"review {str(top)}\\docs\\plans\\a.md") == "docs/plans/a.md"
    assert named("review /home/other/clone/docs/plans/a.md") == ""
    assert (
        named(f"review /mnt/x{here}/docs/plans/a.md") == ""
    )  # another path that merely ends with this one
    assert named(f"open ({here}/docs/plans/a.md)") == "docs/plans/a.md"
    assert named("review ../sibling/docs/plans/a.md") == ""
    assert named("review xdocs/plans/a.md") == ""
    # two plan files that differ only in case (a case-sensitive file system): the spelling of the prompt decides
    from claude_hr.eng import plan as P

    monkeypatch.setattr(P, "plan_files", lambda *a, **k: ["docs/plans/A.md", "docs/plans/a.md"])
    assert named("see docs/plans/a.md") == "docs/plans/a.md"
    assert named("see docs/plans/A.md") == "docs/plans/A.md"


def test_a_plan_reviewer_that_read_an_older_revision_does_not_clear_a_scope_change(
    tmp_path, eng, monkeypatch
):
    # R4-FG1-2 / F2-SCOPE-CHANGE-BYPASS / R5-LEAD-2: sent before the item existed, the reviewer is independent evidence and the
    # approval covers the revision it read; the scope change that came after it is not answered by it
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), requirements=4)
    pre_item_dispatch(top, monkeypatch, revision=2)
    plan_item(top)
    plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    # the plan is revised once more (one ID: a single finding applied) after the reviewer read it
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), (3, TODAY, "R3"), requirements=4)
    run = record(eng, top, "plan", "approved")
    assert run.code == 0 and "self_approved" not in run.out
    data = last_review(top)
    assert (data["verdict"], data["plan_revision"]) == ("approved", 2)  # it covers what it read
    assert (
        data["read_only"] is True
    )  # independent only because a reviewer read it, before the item existed
    scope3 = oversight.Trigger("scope-change", "why", REVIEWER, "review", 3)
    scope2 = oversight.Trigger("scope-change", "why", REVIEWER, "review", 2)
    with Ledger.open(top) as led:
        assert [b.subject for b in checks._trigger_blockers(led, "W1", [scope3])] == [
            "scope-change"
        ]
        assert checks._trigger_blockers(led, "W1", [scope2]) == []  # revision 2 is what it read
    # a reviewer sent to the plan AFTER the revision reads revision 3, and that approval answers the scope change
    plan_dispatch(top, 3, "late1")
    assert record(eng, top, "scope-change", "approved").code == 0
    assert last_review(top)["plan_revision"] == 3 and "read_only" not in last_review(top)
    with Ledger.open(top) as led:
        assert checks._trigger_blockers(led, "W1", [scope3]) == []


def test_the_scope_change_trigger_knows_the_plan_revision_it_fired_at(tmp_path, eng, monkeypatch):
    # R5-LEAD-3: the trigger carries the revision, so that an approval that rests only on a reviewer who read an older one
    # (read_only) can be told from one that read it (the other approvals answer as they always did)
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), (3, TODAY, "R3"), requirements=4)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    with Ledger.open(top) as led:
        due = cli_ext.due_triggers(
            ctx, led, led.get("W1"), "", check_definition=False, scope_since=2
        )
    scope = [t for t in due if t.name == "scope-change"]
    assert scope and scope[0].plan_revision == 3


def _second_initiative(tmp_path, monkeypatch, *, old_open: bool):
    """The repository already has the first initiative's item W0 (plan old.md); the new plan new.md is a draft. A session s1 was
    attached to W0 at its start. The plan reviewer is sent to new.md (named in the prompt) before any item for it exists."""
    top = enrolled(tmp_path / "repo")
    (top / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    for name in ("old.md", "new.md"):
        (top / "docs" / "plans" / name).write_text("# plan\n", encoding="utf-8")
    monkeypatch.setattr(
        H,
        "_load_plan",
        lambda top_dir, cfg, rel: SimpleNamespace(revision=2, path=rel or "docs/plans/old.md"),
    )
    with Ledger.open(top, create=True) as led:
        led.new_work("W0", "first initiative", ["done"], plan="docs/plans/old.md")
        led.attach_session("s1", "W0", "auto")
        if not old_open:
            led.mark_locally_checked("W0", "fp")
    prompt = "Review docs/plans/new.md: every requirement needs an implementing step."
    assert (
        dispatch(top, "hr-engineering:plan-reviewer", call="x1", prompt=prompt, session="s1")
        is None
    )
    return top


@pytest.mark.parametrize("old_open", [True, False])
def test_a_plan_reviewer_sent_while_another_item_was_attached_still_covers_the_new_plan(
    tmp_path, eng, monkeypatch, old_open
):
    # R5-LEAD-1: the documented flow for the SECOND initiative: the session is attached to the first initiative's item (open, or
    # finished in this session); the dispatch lands on that item or in the meta, and neither may hide it from the new item
    from claude_hr.eng import plan as planmod

    top = _second_initiative(tmp_path, monkeypatch, old_open=old_open)
    reqs = [
        SimpleNamespace(
            id=f"R{n}", text="t", disposition="open", acceptance="a", evidence="", files=()
        )
        for n in range(1, 5)
    ]
    log = [{"rev": "1", "date": TODAY, "added": ""}, {"rev": "2", "date": TODAY, "added": ""}]
    monkeypatch.setattr(
        planmod,
        "load_plan",
        lambda top_dir, rel: SimpleNamespace(
            revision=2, revisions=log, requirements=reqs, deliverables=[], path=rel, objective=""
        ),
    )
    with Ledger.open(top) as led:
        led.new_work("W1", "second initiative", ["it ships"], plan="docs/plans/new.md")
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    assert "4 requirements" in plan_reason(top, ctx, "W1")  # a dispatch alone covers nothing
    run = eng(top, "review", "record", "W1", "--subject", "plan", "--verdict", "approved")
    assert run.code == 0 and "self_approved" not in run.out, run.out
    with Ledger.open(top) as led:
        data = [e for e in led.events("W1", 50) if e["kind"] == "review"][-1]["data"]
    assert (data["verdict"], data["plan"], data["plan_revision"]) == (
        "approved",
        "docs/plans/new.md",
        2,
    )
    assert plan_reason(top, ctx, "W1") == ""


def test_a_hydrated_dispatch_and_observe_are_shown_never_counted(tmp_path, eng, monkeypatch):
    # R4-FG1-4 / F1-IMPORTED-DISPATCH: a committed state.json cannot supply the independent reviewer
    from claude_hr.eng import state

    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), (2, TODAY, "R1"), requirements=4)
    plan_ctx(top, monkeypatch)
    forged = [
        {
            "at": 4_000_000_000,
            "kind": "dispatch",
            "data": {"role": "plan-reviewer", "id": "f1", "plan": PLAN_REL, "plan_revision": 2},
        },
        {"at": 4_000_000_001, "kind": "observe", "data": {"id": "f1"}},
        {"at": 4_000_000_002, "kind": "dispatch", "data": {"role": "reviewer", "id": "f2"}},
    ]
    with Ledger.open(top, create=True) as led:
        item = {"id": "W1", "objective": "ship", "criteria": [{"text": "x"}], "plan": PLAN_REL}
        item["tree_label"] = led.tree_label
        item["events"] = forged
        state.hydrate(led, {"schema": 1, "work": [item]})
        shown = [e for e in led.events("W1", 50) if e["kind"] in ("dispatch", "observe")]
        assert len(shown) == 3 and all(e["data"]["imported"] is True for e in shown)
        assert checks.plan_read_revision(led, "W1", PLAN_REL, 2) == 0
        assert not checks.independent_dispatch_seen(led, "W1")
    run = record(eng, top, "plan", "approved")
    assert run.code == 0 and "self_approved" in run.out
    # a dispatch of this machine still counts
    plan_dispatch(top, 2, "own1")
    with Ledger.open(top) as led:
        assert checks.plan_read_revision(led, "W1", PLAN_REL, 2) == 2


def test_a_review_of_another_work_tree_neither_covers_nor_blocks(tmp_path, eng, monkeypatch):
    # R3-LEAD-1: the same plan path on another branch is another text
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    with Ledger.open(top) as led:
        led.new_work("W2", "other branch", ["c"], plan=PLAN_REL, tree="other-branch")
        led.event("W2", "dispatch", "plan-reviewer", {"role": "plan-reviewer", "id": "o1"})
        data = {"subject": "plan", "reviewer": "x", "verdict": "approved", "plan": PLAN_REL}
        led.event("W2", "review", "plan: approved", {**data, "plan_revision": 1})
        assert checks.plan_reviewed_revision(led, "W1", PLAN_REL, revision=1) == 0
        assert checks.plan_reviewed_revision(led, "W2", PLAN_REL, revision=1) == 1
        led.event("W2", "review", "plan: rejected", {**data, "verdict": "rejected"})
        assert checks.plan_review_verdict_open(led, "W1", PLAN_REL) == ""
        assert checks.plan_review_verdict_open(led, "W2", PLAN_REL) == "rejected"
    ctx = plan_ctx(top, monkeypatch)
    assert "4 requirements and no plan review has read it" in plan_reason(top, ctx)


def test_one_rejection_of_a_plan_cancels_the_approvals_of_every_sibling_item(
    tmp_path, eng, monkeypatch
):
    # s3-1 #2: coverage and cancellation read the same set of items
    top = enrolled(tmp_path / "repo")
    fake_plan(monkeypatch, (1, TODAY, ""), requirements=4)
    plan_item(top)
    plan_item(top, work_id="W2")
    ctx = plan_ctx(top, monkeypatch)
    plan_dispatch(top, 1)
    assert record(eng, top, "plan", "approved").code == 0  # on W1
    with Ledger.open(top) as led:
        assert checks.plan_reviewed_revision(led, "W2", PLAN_REL, revision=1) == 1
        assert (
            checks.review_baseline(led, "W2", PLAN_REL) == 1
        )  # the baseline reads the same set (r3-f1 #1)
    plan_dispatch(top, 1, "p2", work="W2")
    run = eng(top, "review", "record", "W2", "--subject", "plan", "--verdict", "rejected")
    assert run.code == 0
    with Ledger.open(top) as led:
        for item in ("W1", "W2"):
            assert checks.plan_reviewed_revision(led, item, PLAN_REL, revision=1) == 0, item
            assert checks.plan_review_verdict_open(led, item, PLAN_REL) == "rejected", item
            assert checks.review_baseline(led, item, PLAN_REL) == 0, item
    assert "says rejected" in plan_reason(top, ctx)
    plan_dispatch(top, 1, "p3")
    assert record(eng, top, "plan", "approved").code == 0  # a newer approval answers both
    assert plan_reason(top, ctx) == "" and plan_reason(top, ctx, "W2") == ""


def test_a_legacy_plan_approval_bounds_the_baseline_by_its_day(tmp_path, monkeypatch):
    # R3-FF1-4: an approval without plan_revision covered the revisions dated on or before its day, not every later one
    top = enrolled(tmp_path / "repo")
    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    rows = [(1, LONG_AGO, ""), (2, TODAY, "R1"), (3, tomorrow, "R5 R6"), (4, tomorrow, "R7 R8")]
    fake_plan(monkeypatch, *rows, requirements=2)
    plan_item(top)
    ctx = plan_ctx(top, monkeypatch)
    monkeypatch.setattr(cli_ext, "_review_facts", lambda *a, **k: {})
    with Ledger.open(top) as led:
        led.event(
            "W1", "review", "old", {"subject": "plan", "reviewer": "x", "verdict": "approved"}
        )
        log = [{"rev": str(n), "date": d} for n, d, _a in rows]
        assert checks.review_baseline(led, "W1", PLAN_REL, log) == 2
        assert checks.review_baseline(led, "W1", PLAN_REL) > 1000  # no readable log: as before
    assert finish_material(top, ctx) == [
        True
    ]  # revisions 3 and 4 changed four IDs after the day of the review
