"""Choose a role for a piece of work without a model call, and say whether a delegation may go ahead (V9-GOV, R7).

The v8 rules (`lib/routing.py`) extended with the two roles the engineering workflow adds and with the project's policy:

  * a one-line edit stays with the lead: kind "tiny" never delegates and is never blocked;
  * Fable (the architect) is used only when it is available and authorized. `[models] fable` is "unavailable" (never),
    "authorized" (the owner says it is served and approved) or "auto" (only when the list of families served on this profile
    includes it: with no list there is no evidence, so it is not authorized). When it cannot be used the route is `blocked`
    unless `[models] fallback` names an approved substitute, in which case the substitute family is the route, and says so;
  * an exhausted budget (failed hypotheses, escalations, delegates in flight) is a hard stop: `blocked` with no role and no
    substitute route, whatever else is allowed;
  * a role whose tools include a tool the project denies is `blocked`;
  * there is never a route to a provider outside `providers_allow`: every route is one of the plugin's own roles on a Claude
    family, a substitute is validated to be another Claude family when the policy is built, and nothing here reads or sets a
    provider variable.

The roles, their families and their default tools live in data/eng/routing.json (docs/ENGINEERING.md section 6). The session
presets of v8 are kept in that file for documentation only: nothing reads them.

Public entry points: KINDS, ACTIONS, Route, choose, Dispatch, check_dispatch, roles, role_family, plugin_name, default_tools.
`check_dispatch` is the pure half of the PreToolUse hook: the hook passes the Agent call and the ledger's counts, and
gets allow or deny with the reason to show.

Not here: the model a role really ran on (models.py records and compares it), and anything that needs a live worker.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import EngError
from .models import FAMILIES, family_of
from .policy import Policy, budget_state, role_tools_ok

KINDS = (
    "tiny",
    "lookup",
    "requirements",
    "plan",
    "plan-review",
    "build",
    "test",
    "review",
    "debug",
    "architecture",
    "drift",
)
# v8 also had "investigate" (debug by the builder); the workflow's contract has "delegate" for it
ACTIONS = ("continue", "delegate", "plan", "implement", "verify", "review", "consult", "blocked")
BLOCKED_BY = (
    "",
    "fable-unavailable",
    "fable-not-authorized",
    "budget-hypotheses",
    "budget-escalations",
    "budget-parallel",
    "tool-denied",
)
_BUDGET_CODE = {
    "failed_hypotheses": "budget-hypotheses",
    "escalations": "budget-escalations",
    "parallel": "budget-parallel",
}
_SUBSTITUTES = ("haiku", "sonnet", "opus")
# the roles a debugging retry runs on: the failed-hypotheses budget stops them
_RETRY_ROLES = ("builder", "architect")
_DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "eng" / "routing.json"

_TINY = "The current lead can finish the bounded task without paying for a second context."
_CONSULT = {
    "architecture": "A cross-component decision or materially unresolved cause merits a focused Fable consult.",
    "drift": "Material disagreement between the approved plan, implementation and evidence warrants an independent Fable review.",
    "debug": "A cross-component decision or materially unresolved cause merits a focused Fable consult.",
}
# kind -> (role, action, why)
_RULES = {
    "lookup": ("scout", "delegate", "The question is bounded discovery with no edits."),
    "requirements": (
        "requirements-analyst",
        "delegate",
        "Before a material plan or after a scope change, map the request to requirement IDs with a read-only analysis.",
    ),
    "plan": (
        "planner",
        "plan",
        "Use native Plan Mode in the lead, or this role for an independent plan.",
    ),
    "plan-review": (
        "plan-reviewer",
        "review",
        "A consequential plan gets an independent read-only review in a fresh context before implementation.",
    ),
    "build": (
        "builder",
        "implement",
        "Routine changes belong with the Sonnet lead or one bounded builder.",
    ),
    "test": ("tester", "verify", "The work is a scoped regression test or a repository test run."),
    "review": ("reviewer", "review", "A fresh read-only review is justified for this change."),
    "debug": (
        "builder",
        "delegate",
        "Start with one reproducible symptom and a targeted local experiment.",
    ),
}


# ---- the data file ------------------------------------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def _load() -> Mapping[str, Any]:
    import json  # imported here: only a call that needs a role table pays for it

    def broken(why: str) -> EngError:
        return EngError(f"routing.json {why}", code="data", hint="reinstall claude-hr")

    try:
        data = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise broken("is missing or unreadable") from exc
    table = data.get("roles") if isinstance(data, dict) else None
    needed = {role for role, _, _ in _RULES.values()} | {"architect"}
    if (
        not isinstance(table, dict)
        or not needed <= set(table)
        or any(f not in FAMILIES for f in table.values())
    ):
        raise broken("does not map every role to a Claude family")
    tools = data.get("tools")
    if not isinstance(tools, dict) or any(not isinstance(tools.get(role), list) for role in table):
        raise broken("does not list the tools of every role")
    if not isinstance(data.get("plugin"), str) or not data["plugin"]:
        raise broken("does not name the plugin")
    return data


def roles() -> dict[str, str]:
    """Role name to family, in the order of the roles table."""
    return dict(_load()["roles"])


def role_family(role: str) -> str:
    return roles().get(role, "")


def plugin_name() -> str:
    return str(_load()["plugin"])


def default_tools(role: str) -> tuple[str, ...]:
    """The tools the plugin gives a role (what its agent file lists), for when the caller does not pass them."""
    return tuple(str(tool) for tool in _load()["tools"].get(role, ()))


def _qualified(role: str) -> str:
    return f"{plugin_name()}:{role}"


# ---- a route ------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Route:
    action: str  # one of ACTIONS
    role: str  # "" when the lead keeps the work or the route is blocked
    plugin_role: str  # "hr-engineering:scout", or ""
    requested_family: str  # what to ask for: a family, or "current" when the lead keeps the work
    available: bool  # the family is not known to be unserved here
    authorized: bool  # the project's policy lets this delegation go ahead now
    reason: str
    blocked_by: str = ""  # one of BLOCKED_BY
    substitute_for: str = ""  # "fable" when requested_family is the approved fallback for it

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "role": self.role,
            "plugin_role": self.plugin_role,
            "requested_family": self.requested_family,
            "available": self.available,
            "authorized": self.authorized,
            "reason": self.reason,
            "blocked_by": self.blocked_by,
            "substitute_for": self.substitute_for,
        }


@dataclass(frozen=True)
class _Gate:
    blocked_by: str = ""
    reason: str = ""  # why it is blocked, or the note on a substitute
    family: str = ""  # the family to request
    substitute_for: str = ""
    available: bool = True
    authorized: bool = True


def _n(counts: Mapping[str, Any], key: str) -> int:
    value = counts.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _budget_message(key: str, counts: Mapping[str, Any], policy: Policy) -> str:
    used, limit = _n(counts, key), policy.budget.limits()[key]
    if key == "failed_hypotheses":
        return (
            f"{used} failed hypotheses are recorded and the budget allows {limit}: stop delegating retries, summarize the "
            "evidence for the owner, or have the owner raise [budget] max_failed_hypotheses in .claude/hr-eng.toml"
        )
    if key == "escalations":
        return (
            f"{used} escalations are used and the budget allows {limit}: decide with the evidence in hand, or have the owner "
            "raise [budget] max_escalations in .claude/hr-eng.toml"
        )
    return (
        f"{used} delegates are in flight and the project allows {limit} at once: wait for one to report back "
        "(its observe event clears it) before dispatching another"
    )


def _fable_state(policy: Policy, families: Sequence[str] | str | None) -> tuple[str, str]:
    """("", why it may be used) or (blocked_by, why it may not)."""
    if policy.fable == "unavailable":
        return (
            "fable-unavailable",
            'the project marks Fable unavailable ([models] fable = "unavailable")',
        )
    if policy.fable == "authorized":
        return (
            "",
            "the project authorizes Fable; the model Claude Code reports after the call is the proof it was served",
        )
    if families is None:
        return (
            "fable-not-authorized",
            'no model list shows that this profile serves Fable and the project has not authorized it ([models] fable = "auto")',
        )
    listed = {family_of(item) for item in ([families] if isinstance(families, str) else families)}
    if "fable" in listed:
        return "", "the model list for this profile includes fable"
    return "fable-unavailable", "the model list for this profile does not include fable"


def _tools_for(role: str, role_tools: Any) -> Any:
    if role_tools is None:
        return default_tools(role)
    if isinstance(role_tools, Mapping):
        return role_tools[role] if role in role_tools else default_tools(role)
    return role_tools  # one list: the tools of the role in question


def _binds(key: str, role: str, retry: bool) -> bool:
    """Whether an exhausted counter stops this role: parallelism stops every delegation, escalations the architect, and the
    failed-hypotheses budget the roles a retry runs on."""
    if key == "parallel":
        return True
    if key == "escalations":
        return role == "architect"
    return retry


def _gate(
    role: str,
    family: str,
    policy: Policy | None,
    counts: Mapping[str, Any],
    families: Sequence[str] | str | None,
    role_tools: Any,
    *,
    retry: bool,
    constrained: bool,
) -> _Gate:
    if not constrained:  # no project policy and no evidence: the v8 rules as they were
        return _Gate(family=family)
    pol = policy if policy is not None else Policy()
    state = budget_state(counts, pol)
    due = [key for key in state.exhausted if _binds(key, role, retry)]
    if due:  # a hard stop: no role and no substitute route
        message = "; ".join(_budget_message(key, counts, pol) for key in due)
        return _Gate(
            blocked_by=_BUDGET_CODE[due[0]],
            reason=f"Blocked: {message}.",
            family=family,
            authorized=False,
        )
    requested, replaced, note = family, "", ""
    if family == "fable":
        code, why = _fable_state(pol, families)
        if code:
            substitute = pol.fallback.get("fable", "")
            if substitute not in _SUBSTITUTES:
                return _Gate(
                    blocked_by=code,
                    reason=(
                        f"Blocked: {why}, and [models] fallback names no substitute. Decide without the architect, or have "
                        "the owner set [models] fable or a fallback in .claude/hr-eng.toml (reviewed like code)."
                    ),
                    family=family,
                    available=code != "fable-unavailable",
                    authorized=False,
                )
            requested, replaced = substitute, "fable"
            note = (
                f"Fable cannot be used ({why}); [models] fallback approves {substitute}, so the consult runs on "
                f'{substitute}: pass model "{substitute}" on the call.'
            )
    ok, denied = role_tools_ok(_tools_for(role, role_tools), pol)
    if not ok:
        return _Gate(
            blocked_by="tool-denied",
            reason=(
                f"Blocked: the {role} role carries {', '.join(denied)}, which the project denies ([tools] deny). Do this in "
                "the lead, or have the owner change the policy in .claude/hr-eng.toml (reviewed like code)."
            ),
            family=requested,
            authorized=False,
        )
    return _Gate(family=requested, reason=note, substitute_for=replaced)


def _failed(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EngError("failed hypotheses must be a whole number, zero or greater", code="route")
    return value


def choose(
    kind: str,
    *,
    cross_component: bool = False,
    failed_hypotheses: int = 0,
    policy: Policy | None = None,
    counts: Mapping[str, Any] | None = None,
    available_families: Sequence[str] | str | None = None,
    role_tools: Mapping[str, Any] | Sequence[str] | str | None = None,
) -> Route:
    """The route for a kind of work. No model call, no keyword guessing: the kind and the counts decide.

    With no policy, counts, families or tools the v8 rules apply unchanged. With any of them the project's policy applies
    (a missing policy means the conservative default). `counts` has the keys of policy.BUDGET_KEYS; its failed_hypotheses
    adds to the argument of the same name (the larger counts). `available_families` is what this profile is known to serve
    (aliases or full IDs); `role_tools` is a mapping of role to tools, or the tools of the role in question; without it the
    plugin's default tools (routing.json) are checked against `[tools] deny`.
    """
    if kind not in KINDS:
        raise EngError(
            f"unknown kind {str(kind)[:40]!r}", code="route", hint="one of: " + ", ".join(KINDS)
        )
    given = dict(counts) if isinstance(counts, Mapping) else {}
    failed = max(_failed(failed_hypotheses), _n(given, "failed_hypotheses"))
    # the budget reads the same number the rule does, so a caller that passes only the argument is still stopped
    given["failed_hypotheses"] = failed
    if kind == "tiny":
        return Route("continue", "", "", "current", True, True, _TINY)
    if kind in ("architecture", "drift") or (kind == "debug" and (cross_component or failed >= 2)):
        role, action, why = "architect", "consult", _CONSULT[kind]
    else:
        role, action, why = _RULES[kind]
    family = roles()[role]
    constrained = any(item is not None for item in (policy, counts, available_families, role_tools))
    gate = _gate(
        role,
        family,
        policy,
        given,
        available_families,
        role_tools,
        retry=kind == "debug",
        constrained=constrained,
    )
    if gate.blocked_by:
        return Route(
            "blocked",
            "",
            "",
            family,
            gate.available,
            False,
            f"{why} {gate.reason}",
            gate.blocked_by,
        )
    return Route(
        action,
        role,
        _qualified(role),
        gate.family,
        True,
        True,
        f"{why} {gate.reason}".strip(),
        "",
        gate.substitute_for,
    )


# ---- the dispatch policy of the PreToolUse hook (v8 hooks/events.py, extended) -------------------------------------------
@dataclass(frozen=True)
class Dispatch:
    allowed: bool
    code: str = ""  # "" when allowed; a BLOCKED_BY code, "model-override" or "model-forced"
    reason: str = ""  # what to show the model when denied: what was found and what to do instead
    role: str = ""
    # the family this call may use ("" when the call is not one of the plugin's roles)
    family: str = ""


def _shown(text: str) -> str:
    return text[:60] if text.isprintable() else "(unprintable)"


def check_dispatch(
    subagent_type: Any,
    *,
    override_model: Any = "",
    env: Mapping[str, str] | None = None,
    policy: Policy | None = None,
    counts: Mapping[str, Any] | None = None,
    available_families: Sequence[str] | str | None = None,
    role_tools: Mapping[str, Any] | Sequence[str] | str | None = None,
) -> Dispatch:
    """Whether one Agent call may go ahead. Calls that are not one of the plugin's roles are not judged (allowed).

    Denied: the project's policy (exhausted budget, Fable not usable, a denied tool: the same gate as `choose`), a `model`
    override of another family than the role's (or than the approved substitute), a missing override when only the
    substitute is allowed, and a CLAUDE_CODE_SUBAGENT_MODEL (or a forced one) of another family, because Claude Code
    resolves that variable before the role's own definition. `counts["parallel"]` is the number in flight now (policy.inflight_count).
    """
    prefix = plugin_name() + ":"
    if not isinstance(subagent_type, str) or not subagent_type.startswith(prefix):
        return Dispatch(True)
    role = subagent_type[len(prefix) :]
    table = roles()
    if role not in table:
        return Dispatch(True)
    family = table[role]
    given = counts if isinstance(counts, Mapping) else {}
    constrained = any(item is not None for item in (policy, counts, available_families, role_tools))
    gate = _gate(
        role,
        family,
        policy,
        given,
        available_families,
        role_tools,
        retry=role in _RETRY_ROLES,
        constrained=constrained,
    )
    if gate.blocked_by:
        return Dispatch(False, gate.blocked_by, f"{subagent_type}: {gate.reason}", role, family)
    allowed = gate.family
    asked = override_model.strip() if isinstance(override_model, str) else ""
    if asked and family_of(asked) != allowed:
        return Dispatch(
            False,
            "model-override",
            f"The {subagent_type} definition selects {allowed}, but this call asks for {_shown(asked)}. "
            f"Omit the model parameter, or pass {allowed}.",
            role,
            allowed,
        )
    if gate.substitute_for and not asked:
        return Dispatch(
            False,
            "model-override",
            f'Fable cannot be used here and [models] fallback approves {allowed}: pass model "{allowed}" on this call, '
            "or the role would run on Fable.",
            role,
            allowed,
        )
    environment = env if isinstance(env, Mapping) else {}
    forced = str(environment.get("CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "")).strip() == "1"
    global_model = str(environment.get("CLAUDE_CODE_SUBAGENT_MODEL", "")).strip()
    if (forced or global_model) and family_of(global_model) != allowed:
        return Dispatch(
            False,
            "model-forced",
            f"The {subagent_type} definition selects {allowed}, but CLAUDE_CODE_SUBAGENT_MODEL "
            f"({_shown(global_model) or 'forced, no model named'}) overrides every subagent and names another family. "
            "Unset it for this session, or set it to the role's family.",
            role,
            allowed,
        )
    return Dispatch(True, "", "", role, allowed)
