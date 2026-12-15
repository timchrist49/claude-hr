"""The model and the effort of every agent the repository ships (docs/OPERATIONS.md, "Who chooses the model and the effort").

A delegated agent with no `effort:` runs at the effort of the session that started it, and an `ultracode` session runs at
`xhigh`: every search, edit and test run would be paid at that level. The roles that execute therefore set `medium` and the roles
that plan, review or check security set `high`. The table below is the single source: a change to a role is a change here first.

Levels per model are from Claude Code's model-config and sub-agents documentation (checked 2026-12-15): Fable, Opus 5.5 and
Sonnet 5.5 accept low, medium, high, xhigh and max; Opus 4.6 and Sonnet 4.6 have no xhigh, and a level above the supported ones runs
at the highest supported level at or below it. Haiku 5.5 is listed, Haiku 4.5 (what the `haiku` alias is on Bedrock, Google Cloud's
Agent Platform and Foundry) is not, and the page does not say what an unlisted model does with a level: the Haiku roles set none.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_FILES = sorted((ROOT / "plugins").glob("*/agents/*.md"))

LEVELS = ("low", "medium", "high", "xhigh", "max")
# model alias -> the levels an agent may name for it; () = none (no level the documentation lists for every model behind the alias)
SUPPORTED = {
    "haiku": (),
    "sonnet": LEVELS,
    "opus": LEVELS,
    "fable": LEVELS,
}

# "plugin/agent" -> (model, effort or None)
TABLE = {
    "hr-core/explorer": ("haiku", None),
    "hr-core/log-triage": ("haiku", None),
    "hr-core/security-reviewer": ("opus", "high"),
    "hr-engineering/scout": ("haiku", None),
    "hr-engineering/requirements-analyst": ("sonnet", "medium"),
    "hr-engineering/builder": ("sonnet", "medium"),
    "hr-engineering/tester": ("sonnet", "medium"),
    "hr-engineering/planner": ("opus", "high"),
    "hr-engineering/plan-reviewer": ("opus", "high"),
    "hr-engineering/reviewer": ("opus", "high"),
    "hr-engineering/architect": ("fable", "high"),
}


def fields(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "no front matter"
    front = text.split("---\n", 2)[1]
    return dict(re.findall(r"(?m)^([A-Za-z][A-Za-z-]*):[ ]*(.*)$", front))


def problems(text: str) -> list[str]:
    """What is wrong with the model and the effort of one agent file (an empty list: nothing)."""
    f = fields(text)
    found = []
    model = f.get("model", "")
    if not model:
        return ["no model: the agent would run on whatever model its caller has"]
    if model not in SUPPORTED:
        return [f"model {model!r} is not one of {sorted(SUPPORTED)}"]
    effort = f.get("effort")
    if effort is None:
        return found
    if effort not in LEVELS:
        found.append(f"effort {effort!r} is not one of {LEVELS}")
    elif effort not in SUPPORTED[model]:
        found.append(f"effort {effort!r} is not one the documentation lists for {model}")
    return found


def key(path: Path) -> str:
    return f"{path.parents[1].name}/{path.stem}"


def test_the_table_names_exactly_the_agent_files_of_the_repository():
    assert {key(p) for p in AGENT_FILES} == set(TABLE)


@pytest.mark.parametrize("path", AGENT_FILES, ids=key)
def test_every_agent_has_a_valid_model_and_where_the_model_supports_it_a_valid_effort(path):
    assert problems(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("path", AGENT_FILES, ids=key)
def test_the_model_and_the_effort_of_an_agent_are_the_ones_of_the_table(path):
    f = fields(path.read_text(encoding="utf-8"))
    assert (f.get("model"), f.get("effort")) == TABLE[key(path)], key(path)


def test_the_roles_that_execute_run_at_medium_and_those_that_judge_at_high():
    for role in ("builder", "tester", "requirements-analyst"):
        assert TABLE[f"hr-engineering/{role}"][1] == "medium"
    for role in ("planner", "plan-reviewer", "reviewer", "architect"):
        assert TABLE[f"hr-engineering/{role}"][1] == "high"
    assert TABLE["hr-core/security-reviewer"][1] == "high"
    # nothing ships at the session's own xhigh or at max by default
    assert not [k for k, (_, e) in TABLE.items() if e in ("xhigh", "max")]


def test_a_model_less_agent_fails():
    text = "---\nname: x\ndescription: d\neffort: high\ntools: Read\n---\nbody\n"
    assert problems(text) and "no model" in problems(text)[0]


def test_an_agent_with_an_unknown_model_fails():
    assert problems("---\nname: x\nmodel: gpt\n---\nbody\n")


def test_an_agent_with_an_invalid_effort_fails():
    for bad in ("ultracode", "HIGH", "extreme", ""):
        assert problems(f"---\nname: x\nmodel: sonnet\neffort: {bad}\n---\nbody\n"), bad


def test_an_effort_on_a_model_with_no_documented_level_fails():
    assert problems("---\nname: x\nmodel: haiku\neffort: low\n---\nbody\n")
    assert problems("---\nname: x\nmodel: haiku\n---\nbody\n") == []


def test_a_valid_effort_on_a_supporting_model_passes():
    for model in ("sonnet", "opus", "fable"):
        for level in LEVELS:
            assert problems(f"---\nname: x\nmodel: {model}\neffort: {level}\n---\nbody\n") == []


def test_the_docs_say_what_the_agent_files_do_and_that_routing_is_roles_plus_a_rule():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    ops = (ROOT / "docs" / "OPERATIONS.md").read_text(encoding="utf-8")
    design = (ROOT / "docs" / "ENGINEERING.md").read_text(encoding="utf-8")
    assert "no agent or skill of ours sets an effort" not in readme
    assert "Nobody: none that claude-hr ships sets an `effort`" not in ops
    for text in (readme, ops):
        assert "`complete`" in text
        assert "not an automatic router" in text or "no automatic router" in text
    assert "ultracode" in ops and "multiplies" in ops and "**Effort per role.**" in ops
    assert "haiku, `low`" in ops or "`haiku`, `low`" in ops
    # one setup since 0.7.0: the old --profile flag is accepted and ignored, and no profile list is offered
    assert "`--profile NAME` / `-Profile NAME`: accepted and ignored since 0.7.0" in readme
    assert "--profile minimal|standard|process|audit|full" not in readme
    assert "**Effort.**" in design and "`scout` (Haiku) sets none" in design
