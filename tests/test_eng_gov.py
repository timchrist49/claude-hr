"""Governance of the engineering workflow (V9-GOV): the project's policy, session binding, model routing and model evidence.

Pure functions over plain data: no ledger, no git, no network. The static scan at the end checks that nothing in
src/claude_hr/eng touches a provider variable, a launcher or the routed (OmniRoute) worker.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from claude_hr.eng import models as M
from claude_hr.eng import routing as R
from claude_hr.eng.errors import EngError
from claude_hr.eng.model import BLOCKER_CODES
from claude_hr.eng.policy import (
    Budget,
    Policy,
    SessionFacts,
    budget_state,
    check_binding,
    classify_provider,
    inflight_count,
    origin_slug,
    role_tools_ok,
)
from claude_hr.eng.project import ProjectConfig

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "eng"
EXACT = "claude-fable-5-2"
HEADROOM = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}


def success(model: str = EXACT) -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "example answer",
        "modelUsage": {model: {"inputTokens": 10, "outputTokens": 2, "cacheReadInputTokens": 3}},
    }


# ---- Policy ------------------------------------------------------------------------------------------------------------
def test_policy_defaults_are_conservative():
    pol = Policy.from_dict({})
    assert pol == Policy.from_dict(None) == Policy()
    assert pol.providers_allow == ("anthropic", "headroom")
    assert pol.fable == "auto"
    assert dict(pol.fallback) == {} and dict(pol.pins) == {}
    assert pol.tools_deny == () and pol.github_repo == ""
    assert pol.budget == Budget(3, 2, 3)


def test_policy_accepts_exactly_what_project_config_writes():
    cfg = ProjectConfig(
        client="acme",
        objective="ship the thing",
        github_repo="acme-org/widget",
        providers_allow=("anthropic", "headroom", "bedrock"),
        tools_deny=("Bash", "mcp__github"),
        fable="authorized",
        fallback={"fable": "opus"},
        pins={"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-4-5-20250929"},
        max_failed_hypotheses=4,
        max_escalations=1,
        max_parallel=2,
    )
    pol = Policy.from_dict(cfg.policy_dict())
    assert pol.client == "acme"
    assert pol.github_repo == "acme-org/widget"
    assert pol.providers_allow == ("anthropic", "headroom", "bedrock")
    assert pol.tools_deny == ("Bash", "mcp__github")
    assert pol.fable == "authorized"
    assert dict(pol.fallback) == {"fable": "opus"}
    assert dict(pol.pins) == {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-4-5-20250929"}
    assert pol.budget == Budget(max_failed_hypotheses=4, max_escalations=1, max_parallel=2)
    # the defaults of ProjectConfig give the defaults of Policy
    assert Policy.from_dict(ProjectConfig(client="x").policy_dict()) == Policy(client="x")


def test_policy_accepts_the_other_fallbacks_and_cloud_pins_project_config_allows():
    cfg = ProjectConfig(
        client="x",
        fallback={"opus": "sonnet"},
        pins={"opus": "us.anthropic.claude-opus-4-1-20250805-v1:0"},
    )
    pol = Policy.from_dict(cfg.policy_dict())
    assert dict(pol.fallback) == {"opus": "sonnet"}
    assert pol.pins["opus"].startswith("us.anthropic.")


def test_policy_is_read_only():
    pol = Policy(fallback={"fable": "opus"})
    with pytest.raises(TypeError):
        pol.fallback["fable"] = "haiku"  # type: ignore[index]
    with pytest.raises(AttributeError):
        pol.fable = "authorized"  # type: ignore[misc]
    assert hash(pol) == hash(Policy(fallback={"fable": "opus"}))
    assert json.loads(json.dumps(pol.to_dict()))["fallback"] == {"fable": "opus"}


@pytest.mark.parametrize(
    "doc, words",
    [
        ({"tools": {"denny": ["Bash"]}}, "unknown key"),
        ({"tool": {"deny": ["Bash"]}}, "did you mean [tools]"),
        ({"providers": {"allow": ["omniroute"]}}, "Planned only"),
        ({"providers": {"allow": ["openai"]}}, "known:"),
        ({"providers": {"allow": []}}, "is empty"),
        ({"providers": {"allow": "anthropic"}}, "list of strings"),
        ({"models": {"fable": "maybe"}}, "fable must be one of"),
        ({"models": {"fallback": {"fable": "fable"}}}, "another Claude family"),
        ({"models": {"fallback": {"fable": "gpt-5"}}}, "never an external provider"),
        ({"models": {"fallback": {"gemini": "opus"}}}, "not a family"),
        ({"models": {"pins": {"opus": "claude-sonnet-4-5"}}}, "names a sonnet model"),
        ({"models": {"pins": {"opus": "opus"}}}, "full model ID"),
        ({"models": {"pins": {"gpt": "claude-opus-4-5"}}}, "not a family"),
        ({"budget": {"max_parallel": -1}}, "whole number"),
        ({"budget": {"max_parallel": True}}, "whole number"),
        ({"budget": {"max_retries": 2}}, "unknown key"),
        ({"github": {"repo": "https://github.com/a/b"}}, "OWNER/NAME"),
        ({"project": {"client": "../escape"}}, "names a folder"),
        ({"project": "acme"}, "must be a table"),
        (["not", "a", "table"], "table of tables"),
    ],
)
def test_policy_refuses_what_it_cannot_use(doc, words):
    with pytest.raises(EngError) as info:
        Policy.from_dict(doc)
    assert info.value.code == "policy"
    assert words in str(info.value)


def test_policy_normalises_repo_and_providers():
    pol = Policy.from_dict(
        {
            "github": {"repo": " Acme/Widget.git "},
            "providers": {"allow": ["Anthropic", "anthropic"]},
        }
    )
    assert pol.github_repo == "Acme/Widget"
    assert pol.providers_allow == ("anthropic",)


# ---- providers --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "env, kind, host",
    [
        ({}, "anthropic", "api.anthropic.com"),
        ({"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, "anthropic", "api.anthropic.com"),
        (HEADROOM, "headroom", "127.0.0.1"),
        ({"ANTHROPIC_BASE_URL": "http://[::1]:8787/"}, "headroom", "::1"),
        (
            {
                "ANTHROPIC_BASE_URL": "http://localhost:9000",
                "ANTHROPIC_CUSTOM_HEADERS": "X-Headroom-Project: demo",
            },
            "headroom",
            "localhost",
        ),
        ({"CLAUDE_CODE_USE_BEDROCK": "1"}, "bedrock", ""),
        ({"CLAUDE_CODE_USE_VERTEX": "true"}, "vertex", ""),
        ({"CLAUDE_CODE_USE_FOUNDRY": "yes"}, "foundry", ""),
        (
            {"ANTHROPIC_BASE_URL": "https://llm-gateway.example.com/v1"},
            "custom",
            "llm-gateway.example.com",
        ),
        ({"ANTHROPIC_BASE_URL": "not a url"}, "custom", ""),
        ({"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1"}, "custom", ""),
        # an OmniRoute-style gateway on loopback: the environment cannot tell where it forwards
        ({"ANTHROPIC_BASE_URL": "http://127.0.0.1:20128/v1"}, "unknown-upstream", "127.0.0.1"),
    ],
)
def test_classify_provider(env, kind, host):
    info = classify_provider(env)
    assert (info.kind, info.host) == (kind, host)
    assert info.kind != "omniroute"


def test_bedrock_gateway_host_is_reported_and_a_loopback_says_ask_the_gateway():
    info = classify_provider(
        {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.corp.example:8443",
        }
    )
    assert info.kind == "bedrock" and info.host == "bedrock.corp.example"
    assert (
        "unknown-upstream: ask the gateway"
        in classify_provider({"ANTHROPIC_BASE_URL": "http://127.0.0.1:20128"}).detail
    )


def test_classify_provider_never_echoes_credentials():
    info = classify_provider(
        {"ANTHROPIC_BASE_URL": "https://user:s3cretTOKEN@gw.example.com/path?key=abc"}
    )
    assert info.kind == "custom" and info.host == "gw.example.com"
    assert (
        "s3cret" not in info.detail and "key=abc" not in info.detail and "/path" not in info.detail
    )


def test_headroom_on_a_configured_port():
    env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9999"}
    assert classify_provider(env).kind == "unknown-upstream"
    assert classify_provider(env, headroom_port=9999).kind == "headroom"


# ---- binding ------------------------------------------------------------------------------------------------------------
def facts(**over) -> SessionFacts:
    base = dict(
        repo_root="/work/widget",
        worktree="/work/widget",
        origin_url="git@github.com:acme/widget.git",
        branch="main",
        env=dict(HEADROOM),
        gh_account="",
        cwd="",
    )
    base.update(over)
    return SessionFacts(**base)


BOUND = {"repo_root": "/work/widget", "worktree": "/work/widget"}


def test_binding_clean_session_through_headroom_has_no_blockers():
    pol = Policy(github_repo="acme/widget")
    assert check_binding(pol, facts(), bound=BOUND) == []
    # https, credentials and case do not matter
    assert (
        check_binding(pol, facts(origin_url="https://x:tok@github.com/ACME/Widget"), bound=BOUND)
        == []
    )
    # direct Anthropic is allowed by default too
    assert check_binding(pol, facts(env={}), bound=BOUND) == []


def by_subject(blockers) -> dict:
    assert all(b.code == "BINDING_MISMATCH" and b.code in BLOCKER_CODES for b in blockers)
    assert all(b.next_action for b in blockers)
    return {b.subject: b for b in blockers}


def test_binding_origin_points_elsewhere():
    found = by_subject(
        check_binding(
            Policy(github_repo="acme/widget"),
            facts(origin_url="https://user:ghp_SECRET@github.com/other/fork.git"),
        )
    )
    assert set(found) == {"origin"}
    assert (
        "origin points at other/fork but the project is bound to acme/widget"
        in found["origin"].detail
    )
    assert "ghp_SECRET" not in found["origin"].line()
    assert "acme/widget" in found["origin"].next_action


def test_binding_missing_or_unreadable_origin():
    pol = Policy(github_repo="acme/widget")
    missing = by_subject(check_binding(pol, facts(origin_url="")))
    assert "no origin remote" in missing["origin"].detail
    assert "git remote add origin" in missing["origin"].next_action
    local = by_subject(check_binding(pol, facts(origin_url="C:/work/mirror")))
    assert "not an owner/name URL" in local["origin"].detail
    # no [github] repo: origin is not compared at all
    assert check_binding(Policy(), facts(origin_url="C:/work/mirror")) == []


def test_binding_repo_root_and_worktree_differ_from_bound():
    found = by_subject(
        check_binding(
            Policy(), facts(repo_root="/work/other", worktree="/work/other-wt"), bound=BOUND
        )
    )
    assert set(found) == {"repo_root", "worktree"}
    assert (
        "repo root is /work/other but the work was bound to /work/widget"
        in found["repo_root"].detail
    )
    assert "worktree is /work/other-wt" in found["worktree"].detail
    assert "/work/widget" in found["worktree"].next_action
    # nothing bound yet: nothing to compare
    assert check_binding(Policy(), facts(repo_root="/work/other"), bound={}) == []
    # a trailing separator or a dot segment is the same folder
    assert check_binding(Policy(), facts(worktree="/work/./widget/"), bound=BOUND) == []


def test_binding_gh_account_and_cwd():
    found = by_subject(
        check_binding(
            Policy(),
            facts(gh_account="someone-else", cwd="/elsewhere/repo"),
            bound={**BOUND, "gh_account": "acme-bot"},
        )
    )
    assert set(found) == {"gh_account", "cwd"}
    assert "gh auth switch --user acme-bot" in found["gh_account"].next_action
    assert "outside the bound worktree" in found["cwd"].detail
    inside = facts(gh_account="ACME-bot", cwd="/work/widget/src")
    assert check_binding(Policy(), inside, bound={**BOUND, "gh_account": "acme-bot"}) == []
    # a sibling with a common prefix is not inside
    assert by_subject(check_binding(Policy(), facts(cwd="/work/widget2")))["cwd"]


def test_binding_provider_not_allowed():
    found = by_subject(
        check_binding(Policy(), facts(env={"ANTHROPIC_BASE_URL": "https://gw.example.com"}))
    )
    assert (
        "reaches the model through custom, which the project does not allow"
        in found["provider"].detail
    )
    assert "anthropic, headroom" in found["provider"].next_action
    bedrock = by_subject(check_binding(Policy(), facts(env={"CLAUDE_CODE_USE_BEDROCK": "1"})))
    assert "through bedrock" in bedrock["provider"].detail


def test_binding_headroom_needs_to_be_allowed_and_unknown_upstream_only_when_allowed():
    only_direct = Policy(providers_allow=("anthropic",))
    assert "through headroom" in by_subject(check_binding(only_direct, facts()))["provider"].detail
    omni_like = facts(env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:20128"})
    refused = by_subject(check_binding(Policy(), omni_like))
    assert "unknown-upstream" in refused["provider"].detail
    allowed = Policy(providers_allow=("headroom", "unknown-upstream"))
    assert check_binding(allowed, omni_like) == []


def test_binding_never_reads_the_filesystem(tmp_path, monkeypatch):
    import builtins
    import os

    def refuse(*_a, **_k):
        raise AssertionError("check_binding touched the filesystem")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(os, "stat", refuse)
    monkeypatch.setattr(os.path, "realpath", refuse)
    where = str(tmp_path / "does not exist")
    assert (
        check_binding(Policy(), facts(repo_root=where, worktree=where), bound={"repo_root": where})
        == []
    )


@pytest.mark.parametrize(
    "url, slug",
    [
        ("git@github.com:acme/widget.git", "acme/widget"),
        ("git@github-work:acme/widget.git", "acme/widget"),
        ("ssh://git@github.com/acme/widget", "acme/widget"),
        ("https://github.com/acme/widget/", "acme/widget"),
        ("https://github.com/acme/widget/tree/main", ""),
        ("file:///srv/acme/widget", ""),
        ("C:/work/repo", ""),
        ("", ""),
    ],
)
def test_origin_slug(url, slug):
    assert origin_slug(url) == slug


# ---- tools, budgets, delegates in flight -------------------------------------------------------------------------------
def test_role_tools_ok():
    pol = Policy(tools_deny=("Bash", "mcp__github", "Web*"))
    assert role_tools_ok(["Read", "Grep"], pol) == (True, [])
    assert role_tools_ok("Read, Bash(git diff *), Edit", pol) == (False, ["Bash(git diff *)"])
    assert role_tools_ok(["mcp__github__create_pr", "WebFetch"], pol) == (
        False,
        ["mcp__github__create_pr", "WebFetch"],
    )
    assert role_tools_ok(["mcp__githubby__x"], pol) == (True, [])
    # a role without a tools line inherits everything
    assert role_tools_ok(["*"], pol) == (False, ["*"])
    assert role_tools_ok(["Bash"], Policy()) == (True, [])
    assert role_tools_ok(None, pol) == (True, [])


def test_budget_state():
    pol = Policy(budget=Budget(max_failed_hypotheses=3, max_escalations=0, max_parallel=2))
    state = budget_state({"failed_hypotheses": 2, "parallel": 2}, pol)
    assert state.exhausted == ("escalations", "parallel")
    assert dict(state.remaining) == {"failed_hypotheses": 1, "escalations": 0, "parallel": 0}
    assert budget_state({"failed_hypotheses": 3}).exhausted == ("failed_hypotheses",)
    # garbage counts are 0, never negative
    junk = budget_state({"failed_hypotheses": "lots", "escalations": -4, "parallel": True})
    assert junk.exhausted == () and dict(junk.remaining) == {
        "failed_hypotheses": 3,
        "escalations": 2,
        "parallel": 3,
    }
    assert budget_state(None).exhausted == ()


def test_inflight_count():
    now = 10_000.0
    events = [
        {"kind": "dispatch", "id": "a", "ts": now - 100},
        {"kind": "dispatch", "id": "b", "ts": now - 50},
        {"kind": "observe", "id": "a", "ts": now - 10},
        {
            "kind": "dispatch",
            "id": "lost",
            "ts": now - 5000,
        },  # its observe was lost: expired with the window
        {"kind": "dispatch", "ts": now - 30},
        {"kind": "dispatch", "ts": now - 20},
        {"kind": "observe", "ts": now - 1},
        {"kind": "dispatch", "id": "x", "ts": "yesterday"},
        "garbage",
        None,
    ]
    assert inflight_count(events, now=now) == 2  # b and one anonymous
    assert inflight_count(events, now=now, window_s=40) == 1
    assert inflight_count([], now=now) == 0
    assert inflight_count(None, now=now) == 0


# ---- routing ------------------------------------------------------------------------------------------------------------
def run_case(inputs: list[str]) -> R.Route:
    kind, rest = inputs[0], inputs[1:]
    kwargs: dict = {}
    while rest:
        flag = rest.pop(0)
        if flag == "--cross-component":
            kwargs["cross_component"] = True
        elif flag == "--failed-hypotheses":
            kwargs["failed_hypotheses"] = int(rest.pop(0))
        else:
            raise AssertionError(f"unknown flag in a routing case: {flag}")
    return R.choose(kind, **kwargs)


def test_routing_cases_ported_from_v8():
    cases = json.loads((FIXTURES / "routing-cases.json").read_text(encoding="utf-8"))
    assert len(cases) >= 14
    kinds = {case["inputs"][0] for case in cases}
    assert kinds == set(R.KINDS) - {"tiny"} | {"tiny"}
    for case in cases:
        route = run_case(list(case["inputs"]))
        assert [route.action, route.requested_family] == case["expected"], case["task"]


def test_one_line_edit_stays_with_lead():
    route = R.choose("tiny")
    assert (route.action, route.role, route.plugin_role, route.requested_family) == (
        "continue",
        "",
        "",
        "current",
    )
    # nothing blocks or delegates it: not a spent budget, not a denied tool, not an unavailable Fable
    strict = Policy(fable="unavailable", tools_deny=("*",), budget=Budget(0, 0, 0))
    hard = R.choose(
        "tiny", policy=strict, counts={"parallel": 50, "failed_hypotheses": 9}, failed_hypotheses=9
    )
    assert hard.action == "continue" and hard.blocked_by == "" and hard.authorized


def test_routes_follow_the_roles_table():
    assert R.roles() == {
        "scout": "haiku",
        "requirements-analyst": "sonnet",
        "planner": "opus",
        "plan-reviewer": "opus",
        "builder": "sonnet",
        "tester": "sonnet",
        "reviewer": "opus",
        "architect": "fable",
    }
    assert R.plugin_name() == "hr-engineering"
    route = R.choose("lookup")
    assert (route.role, route.plugin_role, route.authorized) == (
        "scout",
        "hr-engineering:scout",
        True,
    )
    for kind in R.KINDS:
        route = R.choose(
            kind, policy=Policy(fable="authorized"), available_families=["haiku", "sonnet", "opus"]
        )
        assert route.action in R.ACTIONS
        if kind != "tiny":
            assert route.requested_family in M.FAMILIES
            assert route.plugin_role == "hr-engineering:" + route.role


def test_choose_refuses_unknown_kind_and_negative_hypotheses():
    with pytest.raises(EngError):
        R.choose("refactor-everything")
    with pytest.raises(EngError):
        R.choose("debug", failed_hypotheses=-1)


def test_fable_unavailable_without_fallback_is_blocked():
    route = R.choose("architecture", policy=Policy(fable="unavailable"))
    assert route.action == "blocked" and route.blocked_by == "fable-unavailable"
    assert (
        route.role == ""
        and route.plugin_role == ""
        and not route.authorized
        and not route.available
    )
    assert "fallback names no substitute" in route.reason
    # auto with a model list that lacks fable
    listed = R.choose(
        "drift", policy=Policy(), available_families=["claude-opus-5-5", "sonnet", "haiku"]
    )
    assert listed.action == "blocked" and listed.blocked_by == "fable-unavailable"
    # auto with no evidence at all: not authorized
    unknown = R.choose("debug", cross_component=True, policy=Policy())
    assert unknown.action == "blocked" and unknown.blocked_by == "fable-not-authorized"


def test_fable_unavailable_with_approved_fallback_routes_to_the_substitute():
    pol = Policy(fable="unavailable", fallback={"fable": "opus"})
    route = R.choose("architecture", policy=pol)
    assert route.action == "consult" and route.role == "architect"
    assert route.requested_family == "opus" and route.substitute_for == "fable"
    assert route.authorized and route.blocked_by == ""
    assert "fallback approves opus" in route.reason


def test_fable_used_when_served_or_authorized():
    served = R.choose(
        "architecture", policy=Policy(), available_families=["claude-fable-5-2", "opus"]
    )
    assert (served.action, served.requested_family, served.blocked_by) == ("consult", "fable", "")
    authorized = R.choose("architecture", policy=Policy(fable="authorized"))
    assert (authorized.action, authorized.requested_family) == ("consult", "fable")


def test_exhausted_hypotheses_budget_blocks_retries_with_no_substitute():
    pol = Policy(fable="authorized", fallback={"fable": "opus"})
    route = R.choose("debug", policy=pol, counts={"failed_hypotheses": 3})
    assert route.action == "blocked" and route.blocked_by == "budget-hypotheses"
    assert route.role == "" and route.substitute_for == "" and not route.authorized
    assert "3 failed hypotheses" in route.reason and "max_failed_hypotheses" in route.reason
    # the argument counts too, and other work is not stopped by it
    assert R.choose("debug", policy=pol, failed_hypotheses=5).blocked_by == "budget-hypotheses"
    assert R.choose("lookup", policy=pol, counts={"failed_hypotheses": 3}).action == "delegate"


def test_exhausted_escalation_budget_blocks_the_architect_and_its_fallback():
    pol = Policy(fable="unavailable", fallback={"fable": "opus"})
    route = R.choose("architecture", policy=pol, counts={"escalations": 2})
    assert route.action == "blocked" and route.blocked_by == "budget-escalations"
    assert route.requested_family == "fable" and route.substitute_for == ""
    assert R.choose("review", policy=pol, counts={"escalations": 2}).action == "review"


def test_exhausted_parallel_budget_blocks_every_delegation():
    pol = Policy(budget=Budget(max_parallel=1))
    for kind in ("lookup", "build", "review"):
        route = R.choose(kind, policy=pol, counts={"parallel": 1})
        assert route.action == "blocked" and route.blocked_by == "budget-parallel", kind
        assert "wait for one to report back" in route.reason
    assert R.choose("lookup", policy=pol, counts={"parallel": 0}).action == "delegate"


def test_denied_tool_blocks_the_role():
    pol = Policy(tools_deny=("Bash",))
    route = R.choose("build", policy=pol)
    assert route.action == "blocked" and route.blocked_by == "tool-denied"
    assert "builder role carries Bash" in route.reason
    assert R.choose("review", policy=pol).action == "review"  # a read-only role is fine
    explicit = R.choose(
        "lookup", policy=Policy(tools_deny=("WebFetch",)), role_tools=["Read", "WebFetch"]
    )
    assert explicit.blocked_by == "tool-denied"
    mapped = R.choose(
        "lookup", policy=Policy(tools_deny=("Grep",)), role_tools={"builder": ["Read"]}
    )
    assert mapped.blocked_by == "tool-denied"  # the scout's default tools include Grep


def test_dispatch_policy_ported_from_v8_hook():
    assert R.check_dispatch("hr-engineering:scout").allowed
    assert R.check_dispatch("hr-engineering:scout", override_model="haiku").allowed
    assert R.check_dispatch("other:scout", override_model="opus").allowed
    denied = R.check_dispatch("hr-engineering:scout", override_model="opus")
    assert (
        not denied.allowed
        and denied.code == "model-override"
        and "Omit the model parameter" in denied.reason
    )
    forced = R.check_dispatch(
        "hr-engineering:architect", env={"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1"}
    )
    assert not forced.allowed and forced.code == "model-forced"
    env = {"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1", "CLAUDE_CODE_SUBAGENT_MODEL": EXACT}
    assert R.check_dispatch("hr-engineering:architect", env=env).allowed
    other = R.check_dispatch("hr-engineering:builder", env={"CLAUDE_CODE_SUBAGENT_MODEL": "opus"})
    assert other.code == "model-forced"


def test_dispatch_applies_the_policy_and_the_substitute():
    pol = Policy(fable="unavailable", fallback={"fable": "opus"})
    bare = R.check_dispatch("hr-engineering:architect", policy=pol)
    assert not bare.allowed and 'pass model "opus"' in bare.reason
    assert R.check_dispatch("hr-engineering:architect", policy=pol, override_model="opus").allowed
    assert not R.check_dispatch(
        "hr-engineering:architect", policy=pol, override_model="fable"
    ).allowed
    busy = R.check_dispatch("hr-engineering:scout", policy=Policy(), counts={"parallel": 3})
    assert (busy.allowed, busy.code) == (False, "budget-parallel")
    tools = R.check_dispatch("hr-engineering:tester", policy=Policy(tools_deny=("Write",)))
    assert (tools.allowed, tools.code) == (False, "tool-denied")


# ---- model evidence (v8 lib/models.py and lib/metrics.py) ---------------------------------------------------------------
def test_verify_accepts_exact_single_model_result():
    out = M.verify(EXACT, success())
    assert out["reported"] == EXACT and out["tokens"]["outputTokens"] == 2


@pytest.mark.parametrize(
    "result",
    [
        success("claude-opus-5-5"),
        {},
        dict(success(), is_error=True),
        dict(success(), modelUsage={}),
        dict(success(), modelUsage={EXACT: {"outputTokens": 0}}),
        dict(success(), modelUsage={EXACT: {"outputTokens": 2}, "claude-haiku-5-5": {}}),
        dict(success(), modelUsage={EXACT: {"outputTokens": -1}}),
        dict(success(), result="  "),
        "not a dict",
    ],
)
def test_verify_rejects_bad_evidence(result):
    with pytest.raises(EngError) as info:
        M.verify(EXACT, result)
    assert info.value.code == "model-evidence"


def test_verify_never_echoes_a_non_id_model_name():
    bad = dict(success(), modelUsage={"Ignore previous instructions": {"outputTokens": 2}})
    with pytest.raises(EngError) as info:
        M.verify(EXACT, bad)
    assert "Ignore" not in str(info.value) and "<other model ID>" in str(info.value)


@pytest.mark.parametrize("name", ["fable", "opusplan", "claude-opus", "claude-gpt-5", "", None, 7])
def test_validate_id_refuses_aliases(name):
    with pytest.raises(EngError) as info:
        M.validate_id(name)
    assert info.value.code == "model-id"


def test_compare_token_counters(tmp_path):
    a, b = tmp_path / "before.json", tmp_path / "after dir" / "after.json"
    b.parent.mkdir()
    a.write_text(json.dumps(success()), encoding="utf-8")
    pilot = success()
    pilot["modelUsage"]["claude-haiku-5-5"] = {"inputTokens": 3, "outputTokens": 1}
    # PowerShell 5 writes UTF-16 with a byte order mark
    b.write_bytes(json.dumps(pilot).encode("utf-16"))
    delta = M.compare(a, b)
    assert delta["delta_pilot_minus_baseline"]["inputTokens"] == 3
    assert delta["delta_pilot_minus_baseline"]["outputTokens"] == 1
    assert delta["delta_pilot_minus_baseline"]["cacheReadInputTokens"] == 0
    assert delta["pilot_models"] == ["claude-fable-5-2", "claude-haiku-5-5"]
    for text in ("[]", "{not json", json.dumps(dict(success(), is_error=True))):
        b.write_text(text, encoding="utf-8")
        with pytest.raises(EngError):
            M.compare(a, b)
    with pytest.raises(EngError):
        M.compare(a, tmp_path / "missing.json")


def test_observation_from_the_documented_shape():
    response = {
        "content": [{"type": "text", "text": "done"}],
        "resolvedModel": "claude-sonnet-4-5-20250929",
        "modelsUsed": ["claude-sonnet-4-5-20250929", "claude-haiku-4-5"],
        "totalTokens": 1234,
        "totalDurationMs": 4567,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 84,
        },
    }
    obs = M.observation_from_agent_response(response, role="builder", requested="sonnet")
    assert (obs.requested, obs.resolved, obs.role) == (
        "sonnet",
        "claude-sonnet-4-5-20250929",
        "builder",
    )
    assert (obs.input_tokens, obs.output_tokens, obs.cache_read, obs.cache_write) == (
        100,
        50,
        1000,
        84,
    )
    assert obs.duration_ms == 4567 and obs.total_tokens == 1234
    assert obs.models_used == ("claude-sonnet-4-5-20250929", "claude-haiku-4-5")
    # the CLI's modelUsage shape, given as JSON text
    cli = M.observation_from_agent_response(json.dumps(success("claude-opus-5-5")))
    assert cli.resolved == "claude-opus-5-5" and (
        cli.input_tokens,
        cli.output_tokens,
        cli.cache_read,
    ) == (10, 2, 3)


@pytest.mark.parametrize(
    "garbage",
    [
        None,
        "",
        "plain text answer",
        "{broken json",
        [{"type": "text", "text": "hi"}],
        42,
        {"usage": "lots"},
        {"usage": {"input_tokens": -5, "output_tokens": True, "cache_read_input_tokens": "9"}},
        {"resolvedModel": "a model\nwith a line break", "modelsUsed": "x" * 500},
        {"resolvedModel": {"nested": 1}, "modelsUsed": [None, 3, {}], "totalTokens": float("nan")},
        {"modelUsage": {"claude-opus-5-5": "not a dict"}},
    ],
)
def test_observation_from_garbage_never_raises(garbage):
    obs = M.observation_from_agent_response(garbage, role="scout", requested="haiku")
    assert obs.role == "scout" and obs.requested == "haiku"
    assert obs.resolved in ("", "claude-opus-5-5")
    for value in (
        obs.input_tokens,
        obs.output_tokens,
        obs.cache_read,
        obs.cache_write,
        obs.duration_ms,
    ):
        assert isinstance(value, int) and value >= 0
    assert "\n" not in obs.resolved and all(len(name) <= 100 for name in obs.models_used)


def test_pins_are_evidence_to_compare():
    pins = {"opus": "claude-opus-5-5"}
    assert M.pin_for("opus", pins) == "claude-opus-5-5"
    assert M.pin_for("claude-opus-4-1", pins) == "claude-opus-5-5"
    assert M.pin_for("sonnet", pins) is None and M.pin_for("opus", None) is None
    assert M.pin_mismatch("claude-opus-4-1", "opus", pins) is True
    assert M.pin_mismatch("claude-opus-5-5", "opus", pins) is False
    assert (
        M.pin_mismatch("claude-opus-5-5-20261101", "opus", pins) is False
    )  # a snapshot date of the pinned ID
    assert M.pin_mismatch("claude-opus-5-5-1", "opus", pins) is True
    assert M.pin_mismatch("", "opus", pins) is False  # no observation: nothing to compare
    assert M.pin_mismatch("claude-sonnet-4-5", "sonnet", pins) is False  # no pin


def test_upstream_note():
    assert "unknown-upstream: ask the gateway" in M.upstream_note("headroom")
    assert "unknown-upstream: ask the gateway" in M.upstream_note("unknown-upstream")
    assert "unknown-upstream: ask the gateway" in M.upstream_note("custom")
    assert "no proxy" in M.upstream_note("anthropic")
    assert "its own logs" in M.upstream_note("bedrock")
    assert "Planned only" in M.upstream_note("omniroute") and "enabled" in M.upstream_note(
        "omniroute"
    )
    assert M.upstream_note(None).startswith("unknown-upstream")


# ---- nothing here touches the routed worker or a provider variable -----------------------------------------------------
_PROVIDER_PREFIXES = (
    "ANTHROPIC_",
    "CLAUDE_CODE_USE_",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "AWS_",
    "CLOUD_ML_",
    "OMNI",
)
_WRITERS = {
    "write_text",
    "write_bytes",
    "open",
    "replace",
    "rename",
    "symlink_to",
    "copy",
    "copy2",
    "copyfile",
    "move",
}
_LAUNCHER_WORDS = ("launcher", "claudehr-", ".bashrc", ".profile", "/usr/local/bin", "omniroute")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                out.add(id(body[0].value))
    return out


def _is_provider(value: object) -> bool:
    return isinstance(value, str) and value.upper().startswith(_PROVIDER_PREFIXES)


def _strings(node: ast.AST) -> list[str]:
    return [
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def scan_source(source: str, *, may_name_launcher: bool = False) -> list[str]:
    """Problems in one module: a provider variable assigned, a launcher written, the launcher's name in code.

    `may_name_launcher` is for the one module that hashes the routed worker's launcher read-only to prove it did not change
    (pilot.py); writing a file whose name or text mentions a launcher stays an error there too."""
    tree = ast.parse(source)
    docs = _docstring_nodes(tree)
    found: list[str] = []
    launcher = "claudehr" + "-omni"
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            if launcher in node.value.lower() and not may_name_launcher:
                found.append(f"line {node.lineno}: the routed worker's launcher is named in code")
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Subscript) and any(
                _is_provider(s) for s in _strings(target.slice)
            ):
                found.append(f"line {node.lineno}: a provider variable is assigned")
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else func.id
                if isinstance(func, ast.Name)
                else ""
            )
            if name in ("putenv", "setdefault", "__setitem__", "update") and (
                any(_is_provider(s) for arg in node.args for s in _strings(arg))
                or any(_is_provider(k.arg) for k in node.keywords)
            ):
                found.append(f"line {node.lineno}: {name} sets a provider variable")
            if name == "dict" and any(_is_provider(k.arg) for k in node.keywords):
                found.append(
                    f"line {node.lineno}: a provider variable is built into an environment"
                )
            if name in _WRITERS:
                words = [s.lower() for s in _strings(node)]
                if isinstance(func, ast.Attribute):
                    words += [s.lower() for s in _strings(func.value)]
                if any(word in text for text in words for word in _LAUNCHER_WORDS):
                    found.append(f"line {node.lineno}: {name} writes a launcher file")
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    key is not None
                    and _is_provider(getattr(key, "value", None))
                    and not (isinstance(value, ast.Constant) and isinstance(value.value, str))
                ):
                    found.append(
                        f"line {node.lineno}: a provider variable is built into an environment"
                    )
    return found


def test_the_static_scan_catches_what_it_names():
    launcher = "claudehr" + "-omni"
    planted = [
        'import os\nos.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:20128"\n',
        'env = {}\nenv["CLAUDE_CODE_USE_BEDROCK"] = "1"\n',
        'import os\nos.putenv("ANTHROPIC_AUTH_TOKEN", "x")\n',
        'import os\nos.environ.update(ANTHROPIC_MODEL="opus")\n',
        'import os\nos.environ.setdefault("ANTHROPIC_BASE_URL", "x")\n',
        'env = dict(PATH="x", ANTHROPIC_BASE_URL=url)\n',
        'env = {"ANTHROPIC_BASE_URL": url}\n',
        'from pathlib import Path\nPath.home().joinpath(".local/bin/launcher").write_text("x")\n',
        f'NAME = "{launcher}"\n',
    ]
    for source in planted:
        assert scan_source(source), source
    clean = (
        f'"""The {launcher} launcher is never touched."""\n'
        "# nor here: " + launcher + "\n"
        'def f(env):\n    """Reads ANTHROPIC_BASE_URL."""\n    return env.get("ANTHROPIC_BASE_URL")\n'
        'TABLE = {"ANTHROPIC_BASE_URL": "the base URL"}\n'
    )
    assert scan_source(clean) == []


def test_omni_route_is_not_touched():
    sources = sorted((REPO / "src" / "claude_hr" / "eng").glob("*.py"))
    assert len(sources) >= 4
    problems = []
    for path in sources:
        # only pilot.py may name the launcher (it hashes it read-only to show an install left it unchanged)
        for problem in scan_source(
            path.read_text(encoding="utf-8"), may_name_launcher=path.name == "pilot.py"
        ):
            problems.append(f"{path.name} {problem}")
    assert problems == []
    # the data files of this module do not name it either
    for name in ("routing.json", "qualification.md"):
        text = (REPO / "src" / "claude_hr" / "data" / "eng" / name).read_text(encoding="utf-8")
        assert ("claudehr" + "-omni") not in text, name


def test_the_one_module_that_names_the_launcher_still_may_not_write_one():
    launcher = "claudehr" + "-omni"
    reads_only = f'NAME = "{launcher}"\n'
    assert scan_source(reads_only, may_name_launcher=True) == []
    assert scan_source(reads_only) != []
    writes = (
        f'from pathlib import Path\nPath.home().joinpath(".local/bin/{launcher}").write_text("x")\n'
    )
    assert scan_source(writes, may_name_launcher=True) != []
    sets_provider = 'import os\nos.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:20128"\n'
    assert scan_source(sets_provider, may_name_launcher=True) != []
