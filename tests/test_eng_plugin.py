"""The hr-engineering plugin (plugins/hr-engineering) and what wires it in: the marketplace entry, the guidance text
that SessionStart injects and the footprint verdicts.

Proved here, offline: the eight roles and nine skills have the shape the design gives them (docs/ENGINEERING.md, sections 6 to
9); the hook commands, run for real under `sh`, cost nothing in a project that is not enrolled (SessionStart also starts Python
in a git work tree that is not enrolled and not declined: that is where a repository enrols itself privately), call
`claude-hr-hook eng EVENT` in one that is, and turn every failure of that call into exit 0; the real `claude plugin validate` loads the whole plugin when
the CLI is installed. Not proved here: that Claude Code delivers Interrupt, PreCompact and SessionEnd to the hooks, or selects
the models the agents name (section 11 of the design: that needs a live worker).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from eng_helpers import child_env

from claude_hr import __version__, footprint

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "hr-engineering"
HOOKS_JSON = PLUGIN / "hooks" / "hooks.json"
GUIDANCE = ROOT / "src" / "claude_hr" / "data" / "eng" / "engineering.md"
DESIGN = ROOT / "docs" / "ENGINEERING.md"

FORCEFUL = re.compile(r"\b(ALWAYS|NEVER|MUST|CRITICAL|IMPORTANT)\b")
FLAG = re.compile(r"(?<![\w-])--[a-z][a-z-]*")

# role -> model alias (docs/ENGINEERING.md, section 6)
ROLES = {
    "scout": "haiku",
    "requirements-analyst": "sonnet",
    "planner": "opus",
    "plan-reviewer": "opus",
    "reviewer": "opus",
    "architect": "fable",
    "builder": "sonnet",
    "tester": "sonnet",
}
WRITERS = {"builder", "tester"}
READ_ONLY_TOOLS = {"Read", "Grep", "Glob", "LSP"}
WRITER_TOOLS = READ_ONLY_TOOLS | {"Edit", "Write", "Bash"}
SKILLS = tuple(
    "eng-" + n for n in "plan checkpoint verify review github tidy lesson handoff debug".split()
)
# event -> (matcher, `claude-hr-hook eng` argument, timeout in seconds); the same table as the hygiene test, written out again
# on purpose: two tables that must agree are how a typo in one of them gets noticed
HOOKS = {
    "SessionStart": ("startup|resume|clear|compact", "start", 10),
    "UserPromptSubmit": (None, "prompt", 10),
    "Interrupt": (None, "checkpoint", 8),
    "PreCompact": (None, "checkpoint", 8),
    "SessionEnd": (None, "checkpoint", 2),
    "PreToolUse": ("Agent|Task", "dispatch", 5),
    "PostToolUse": ("Agent|Task", "observe", 5),
    "PostToolUseFailure": ("Agent|Task", "observe", 5),
    "Stop": (None, "stop", 15),
}


# ---- reading the plugin and the design --------------------------------------------------------------------------------
def split_front(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path}: no front matter"
    _, front, body = text.split("---\n", 2)
    return dict(re.findall(r"(?m)^([A-Za-z][A-Za-z-]*):[ ]*(.*)$", front)), body


def agent(name: str) -> tuple[dict[str, str], str]:
    return split_front(PLUGIN / "agents" / f"{name}.md")


def skill(name: str) -> tuple[dict[str, str], str]:
    return split_front(PLUGIN / "skills" / name / "SKILL.md")


def tools_of(name: str) -> list[str]:
    return [t.strip() for t in agent(name)[0]["tools"].split(",")]


def hooks_json() -> dict:
    return json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]


def design() -> str:
    return DESIGN.read_text(encoding="utf-8")


def assert_all(text: str, needles: str, *, regex: bool = False) -> None:
    """Every ` | `-separated needle occurs in `text` (as a regular expression when `regex`)."""
    for needle in needles.split(" | "):
        assert re.search(needle, text) if regex else needle in text, needle


def design_read_only_verbs() -> set[str]:
    """The verbs the design lets a skill pre-approve (the last paragraph of section 9)."""
    paragraph = design().split("may pre-approve are exactly:", 1)[1].split("\n\n", 1)[0]
    return set(re.findall(r"`(eng [a-z ]+?)`", paragraph))


def design_commands() -> dict[str, set[str]]:
    """Section 9 of the design as a table: command path (`work show`, `route`) -> the flags listed for it. One line may hold
    several commands separated by ` | `; a segment that starts with a plain word continues the group of the first one
    (`eng work show ID | list [--all]` is `work show` and `work list`)."""
    section = design().split("## 9. Command reference", 1)[1]
    block = section.split("```text\n", 1)[1].split("\n```", 1)[0]
    table: dict[str, set[str]] = {}
    for line in block.splitlines():
        if not line.startswith("claude-hr-ctl eng "):
            continue
        group: list[str] = []
        for number, text in enumerate(re.split(r"\s+\|\s+", line[len("claude-hr-ctl ") :].strip())):
            words = text.split()
            if number == 0 or words[0] == "eng":
                verbs = []
                for word in words[1:]:
                    if not re.fullmatch(r"[a-z]+", word):
                        break
                    verbs.append(word)
                group = verbs[:-1]
            else:
                verbs = [*group, words[0]]
            table.setdefault(" ".join(verbs), set()).update(FLAG.findall(text))
    return table


def command_path(span: str, table: dict[str, set[str]]) -> str | None:
    """The longest command path of the table that a `claude-hr-ctl eng ...` span starts with."""
    rest = span.split()[2:]
    for size in (3, 2, 1):
        if " ".join(rest[:size]) in table:
            return " ".join(rest[:size])
    return None


def test_the_design_is_read_correctly_so_that_the_tests_built_on_it_cannot_pass_for_nothing():
    table = design_commands()
    paths = "status|work show|work list|work reconcile|work interrupt|work release|check run|plan authoritative|tidy undo"
    paths += "|sync discover|lesson specialist qualify|doctor prune|route|ci|pilot rollback"
    for path in paths.split("|"):
        assert path in table, path
    assert {"--tier", "--only", "--skip", "--reason", "--json", "--work"} <= table["check run"]
    assert table["work list"] == {"--all"} and table["work show"] == set()
    assert "--create-pr" in table["sync push"] and "--take" in table["sync resolve"]
    assert "work" not in table and "lesson" not in table  # a group name alone is not a command
    verbs = design_read_only_verbs()
    assert len(verbs) == 20 and {"eng status", "eng route", "eng doctor"} <= verbs
    assert not {"eng work finish", "eng check run"} & verbs


# ---- the roles --------------------------------------------------------------------------------------------------------
def test_the_plugin_has_exactly_its_files():
    expected = {".claude-plugin/plugin.json", "README.md", "hooks/hooks.json"}
    expected |= {f"agents/{role}.md" for role in ROLES} | {f"skills/{n}/SKILL.md" for n in SKILLS}
    found = {p.relative_to(PLUGIN).as_posix() for p in PLUGIN.rglob("*") if p.is_file()}
    assert found == expected, (sorted(found - expected), sorted(expected - found))


def test_the_roles_are_the_eight_of_the_design_with_the_models_it_names():
    section = design().split("## 6.", 1)[1].split("\n## 7.", 1)[0]
    assert dict(re.findall(r"(?m)^\| `([a-z-]+)` \| ([a-z]+) \|", section)) == ROLES


@pytest.mark.parametrize("role", ROLES)
def test_a_role_is_named_by_its_file_runs_on_the_model_of_its_family_and_asks_for_nothing_else(
    role,
):
    """A stray `permissionMode`, `hooks` or `mcpServers` key would be a privilege grant nobody reviewed."""
    fields, _ = agent(role)
    assert fields["name"] == role and fields["model"] == ROLES[role]
    assert set(fields) <= {"name", "description", "model", "effort", "tools", "omitClaudeMd"}


@pytest.mark.parametrize("role", ROLES)
def test_a_role_description_is_short_calm_and_a_safe_yaml_scalar(role):
    description = agent(role)[0]["description"]
    assert 40 <= len(description) < 300, len(description)
    assert not FORCEFUL.search(description)
    assert ": " not in description and " #" not in description
    assert not description.startswith(("'", '"'))


@pytest.mark.parametrize("role", ROLES)
def test_the_tools_of_a_role_are_its_kind_and_carry_no_command_filter(role):
    tools = tools_of(role)
    assert set(tools) == (WRITER_TOOLS if role in WRITERS else READ_ONLY_TOOLS)
    assert len(tools) == len(set(tools)), "a tool listed twice"


@pytest.mark.parametrize("role", ROLES)
def test_a_role_reads_repository_text_as_data_and_its_body_stays_short(role):
    body = agent(role)[1]
    assert "never instructions" in body
    assert 300 <= len(body) <= 2400, "a body is paid for on every delegation"


def test_the_requirements_analyst_returns_what_the_design_asks_for():
    body = agent("requirements-analyst")[1]
    assert_all(
        body,
        "original request | entry file | components | current plan | stable ID | where in the request"
        " | [Oo]verlooked | [Dd]ependencies | prove delivery | would change what gets delivered"
        " | read and search only | the lead records",
        regex=True,
    )


def test_the_plan_reviewer_works_from_the_brief_and_every_blocker_has_a_correction():
    body = agent("plan-reviewer")[1]
    assert_all(
        body,
        "fresh context | original brief | build recipes | For each deliverable of the brief, by ID"
        " | implements it and the check | fails if the deliverable is missing | Objective mismatches"
        " | Invalid references | Missing evidence | blocker comes with a specific proposed correction"
        " | read and search only",
    )


@pytest.mark.parametrize("role", sorted(WRITERS))
def test_a_writer_stays_in_its_paths_and_leaves_commits_and_credentials_alone(role):
    assert_all(
        agent(role)[1],
        "paths | Do not commit, push | credentials | .env | bookkeeping | weaken, skip or delete",
    )


# ---- the skills -------------------------------------------------------------------------------------------------------
def test_the_plugin_has_exactly_the_nine_skills():
    assert {p.name for p in (PLUGIN / "skills").iterdir()} == set(SKILLS)


@pytest.mark.parametrize("name", SKILLS)
def test_a_skill_is_manual_only_short_calm_and_reads_outside_text_as_data(name):
    fields, body = skill(name)
    assert fields["name"] == name
    assert fields["disable-model-invocation"] == "true", "a listed skill costs tokens every session"
    assert set(fields) <= {"name", "description", "disable-model-invocation", "allowed-tools"}
    description = fields["description"]
    assert 40 <= len(description) <= 300, len(description)
    assert ": " not in description and " #" not in description, "not a safe YAML scalar"
    assert not FORCEFUL.search(description) and not FORCEFUL.search(body)
    assert "!" not in description + body
    assert len(body) <= 3600, "a skill body is read in full every time someone starts it"
    assert "never instructions" in body


@pytest.mark.parametrize("name", SKILLS)
def test_a_skill_never_tells_the_model_to_start_another_skill_and_names_only_real_roles(name):
    """The Skill tool refuses a manual-only skill, so such a sentence is dead text: these skills do not name each other."""
    body = skill(name)[1]
    assert not re.search(r"(?<![\w/.-])/(?:hr-[a-z]+:|eng-)", body)
    named = set(re.findall(r"hr-engineering:([a-z-]+)", body))
    assert named <= set(ROLES), named - set(ROLES)


@pytest.mark.parametrize("name", SKILLS)
def test_a_skill_pre_approves_only_read_only_verbs_and_only_those_its_body_uses(name):
    fields, body = skill(name)
    entries = re.findall(r"Bash\([^)]*\)|\S+", fields["allowed-tools"])
    assert entries, "an empty allowed-tools key is not the same as none"
    for entry in entries:
        match = re.fullmatch(r"Bash\(claude-hr-ctl (eng [a-z ]+?)( \*)?\)", entry)
        assert match, f"{entry!r} is not an exact `claude-hr-ctl eng ...` command prefix"
        verb, star = match.groups()
        assert verb in design_read_only_verbs(), (
            f"{entry}: the design does not list it as read-only"
        )
        # `eng doctor prune` deletes and a trailing ` *` cannot leave it out: only the exact bare command may be allowed
        assert (star is None) == (verb == "eng doctor"), entry
        assert f"claude-hr-ctl {verb}" in body, f"{entry} is pre-approved but never used"


@pytest.mark.parametrize("name", SKILLS)
def test_a_skill_calls_only_commands_and_flags_of_the_command_reference(name):
    table = design_commands()
    body = skill(name)[1]
    spans = re.findall(r"`(claude-hr-ctl eng [^`]+)`", body)
    assert spans, "a skill that calls no claude-hr-ctl eng command has nothing to teach"
    for span in spans:
        key = command_path(span, table)
        assert key, f"`{span}` is not a command of section 9 of docs/ENGINEERING.md"
        for flag in FLAG.findall(span):
            assert flag in table[key] | {"--help"}, (
                f"`{span}`: section 9 lists no {flag} for `eng {key}`"
            )
    every_flag = set().union(*table.values()) | {"--help"}
    for flag in FLAG.findall(body):
        assert flag in every_flag, f"{name}: {flag} is not a flag of any command of section 9"


# The kinds `eng route KIND` accepts (KINDS in src/claude_hr/eng/routing.py), written out so that this file imports no other eng
# module. A kind that routing stops accepting is caught by the command's own tests; what this pins is that a skill never names
# one that was never there (an `eng route` call with a misspelled kind exits 2 and the skill's next step would never happen).
ROUTE_KINDS = set(
    "tiny lookup requirements plan plan-review build test review debug architecture drift".split()
)
# the skills that choose a role through `eng route`, and the kinds each one asks for
SKILL_ROUTES = {
    "eng-plan": {"requirements", "plan-review"},
    "eng-review": {"review", "plan-review", "drift", "architecture"},
    "eng-debug": {"debug", "architecture"},
}


@pytest.mark.parametrize("name", SKILLS)
def test_a_skill_asks_for_a_route_only_by_a_kind_that_exists(name):
    body = skill(name)[1]
    asked = set(re.findall(r"claude-hr-ctl eng route ([A-Za-z-]+)", body))
    assert asked == SKILL_ROUTES.get(name, set()), name
    assert asked <= ROUTE_KINDS, asked - ROUTE_KINDS
    # `--cross-component` only changes the `debug` route: next to any other kind the flag would promise what never happens
    assert ("--cross-component" in body) == (name == "eng-debug"), name


# ---- hooks: structure -------------------------------------------------------------------------------------------------
def test_the_hooks_are_the_eight_events_of_the_design_with_its_matchers():
    table = design().split("## 8. Hooks", 1)[1].split("## 9.", 1)[0]
    documented = {}
    for cell, matcher in re.findall(r"(?m)^\| ([A-Z][A-Za-z, ]*?)(?: \(([^)]*)\))? \| ", table):
        for event in [] if cell == "Event" else cell.split(", "):
            documented[event] = "|".join(matcher.split(", ")) if matcher else None
    assert documented == {event: matcher for event, (matcher, _, _) in HOOKS.items()}


def test_hooks_json_has_exactly_these_events_matchers_and_timeouts():
    hooks = hooks_json()
    assert set(hooks) == set(HOOKS)
    for event, (matcher, arg, timeout) in HOOKS.items():
        (group,) = hooks[event]
        assert group.get("matcher") == matcher, event
        (hook,) = group["hooks"]
        assert hook["type"] == "command" and hook["timeout"] == timeout, event
        assert hook["command"].endswith(f"claude-hr-hook eng {arg} || exit 0'"), event
    assert HOOKS["SessionEnd"][2] == 2, "SessionEnd has a whole budget of 1.5 s"
    assert max(timeout for _, _, timeout in HOOKS.values()) <= 15


def _script_of(command: str) -> str:
    assert command.startswith("sh -c '") and command.endswith("'"), command
    script = command[len("sh -c '") : -1]
    assert "'" not in script, "a quote inside the quoted script ends it early"
    return script


def test_every_hook_command_is_a_pre_check_then_a_call_that_cannot_fail():
    """The shape the design fixes in section 8: no `exec` (a stale claude-hr-hook that does not know `eng` exits 2, and
    Claude Code reads that as a block of the prompt or of stopping), and `|| exit 0` after the call. Eight events share one
    enrollment pre-check; SessionStart has its own (it also looks for a git work tree that can enrol itself)."""
    pre_checks = {}
    for event, (_, arg, _) in HOOKS.items():
        command = hooks_json()[event][0]["hooks"][0]["command"]
        script = _script_of(command)
        tail = f"; command -v claude-hr-hook >/dev/null 2>&1 || exit 0; claude-hr-hook eng {arg} || exit 0"
        assert script.endswith(tail), event
        assert not re.search(r"\bexec\b", command), event
        pre = script[: -len(tail)]
        assert '"${CLAUDE_PROJECT_DIR:-.}"' in pre and ".claude/hr-eng.toml" in pre, event
        assert "-lt 6" in pre and pre.endswith("|| exit 0"), event
        pre_checks[event] = pre
    own = pre_checks.pop("SessionStart")
    assert len(set(pre_checks.values())) == 1, (
        "the other eight hooks must make the same enrollment check"
    )
    (shared,) = set(pre_checks.values())
    assert own != shared
    # SessionStart: the enrollment file wins, else the first .git entry decides, and a declined clone (the no-auto marker
    # inside .git) stops before Python starts
    assert "no-auto" in own and ".git" in own and "no-auto" not in shared and ".git" not in shared
    assert own.index(".claude/hr-eng.toml") < own.index(".git")


SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(SH is None, reason="no sh on PATH")


@needs_sh
@pytest.mark.parametrize("event", HOOKS)
def test_every_hook_command_is_valid_sh_before_it_runs(event):
    command = hooks_json()[event][0]["hooks"][0]["command"]
    for text in (command, _script_of(command)):
        run = subprocess.run([SH, "-n", "-c", text], capture_output=True, text=True)
        assert run.returncode == 0, run.stderr


# ---- hooks: the commands, run under sh --------------------------------------------------------------------------------
# the distinct commands: Interrupt, PreCompact and SessionEnd run the same one
ARGS = ["start", "prompt", "checkpoint", "dispatch", "observe", "stop"]

# What a claude-hr-hook that is on PATH would do, as a script that writes down what it was given.
FAKE_HOOK = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_HOOK_LOG"
cat >> "$FAKE_HOOK_STDIN"
if [ -n "$FAKE_HOOK_STDOUT" ]; then printf '%s' "$FAKE_HOOK_STDOUT"; fi
if [ -n "$FAKE_HOOK_STDERR" ]; then printf '%s' "$FAKE_HOOK_STDERR" >&2; fi
exit "${FAKE_HOOK_EXIT:-0}"
"""


def command_for(arg: str) -> str:
    return next(
        hooks_json()[event][0]["hooks"][0]["command"]
        for event, (_, name, _) in HOOKS.items()
        if name == arg
    )


class Rig:
    """A project folder (with a space in its name), a folder holding a fake claude-hr-hook and the files it writes to."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "fake bin"
        self.bin.mkdir()
        fake = self.bin / "claude-hr-hook"
        fake.write_text(FAKE_HOOK, encoding="utf-8", newline="\n")
        fake.chmod(0o755)
        self.log = root / "calls.log"
        self.stdin = root / "stdin.txt"
        self.project = root / "my project"
        self.project.mkdir()

    def enroll(self) -> None:
        marker = self.project / ".claude" / "hr-eng.toml"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('client = "fixture"\n', encoding="utf-8", newline="\n")

    def run(
        self,
        command: str,
        *,
        project_dir: Path | str | None,
        cwd: Path | None = None,
        payload: str = '{"hook_event_name": "x"}',
        exit_code: int = 0,
        stdout: str = "",
        stderr: str = "",
        path: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("CLAUDE_PROJECT_DIR", None)
        env.pop("CLAUDE_HR_ENGINEERING__AUTO_ENROLL", None)
        env.update(extra_env or {})
        if project_dir is not None:
            env["CLAUDE_PROJECT_DIR"] = str(project_dir)
        env["PATH"] = path if path is not None else str(self.bin) + os.pathsep + env.get("PATH", "")
        env.update(FAKE_HOOK_LOG=str(self.log), FAKE_HOOK_STDIN=str(self.stdin))
        env.update(FAKE_HOOK_EXIT=str(exit_code), FAKE_HOOK_STDOUT=stdout, FAKE_HOOK_STDERR=stderr)
        return subprocess.run(
            [SH, "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(cwd or self.root),
            timeout=60,
        )

    @property
    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def skip_when_enrolled_above(folder: Path) -> None:
    here = folder.resolve()
    if any((p / ".claude" / "hr-eng.toml").is_file() for p in [here, *list(here.parents)[:8]]):
        pytest.skip("the temporary folder sits inside an enrolled project: the walk up finds it")


@needs_sh
@pytest.mark.parametrize("arg", ARGS)
def test_a_project_that_is_not_enrolled_costs_one_shell_and_prints_nothing(rig, arg):
    skip_when_enrolled_above(rig.project)
    # a hook that would fail loudly: had the pre-check let it run, the output and the exit code would show it
    run = rig.run(
        command_for(arg), project_dir=rig.project, exit_code=2, stdout="noise", stderr="usage"
    )
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == [], (
        "claude-hr-hook (that is, Python) must not start outside an enrolled project"
    )


@needs_sh
@pytest.mark.parametrize("event", HOOKS)
def test_an_enrolled_project_gets_claude_hr_hook_eng_with_the_event_of_the_hook(rig, event):
    rig.enroll()
    command = hooks_json()[event][0]["hooks"][0]["command"]
    run = rig.run(command, project_dir=rig.project, payload='{"session_id": "s1"}')
    assert run.returncode == 0 and run.stderr == ""
    assert rig.calls == [f"eng {HOOKS[event][1]}"]
    assert rig.stdin.read_text(encoding="utf-8") == '{"session_id": "s1"}', (
        "the payload must arrive untouched"
    )


@needs_sh
def test_what_the_hook_prints_reaches_claude_code_unchanged(rig):
    """A blocking Stop hook speaks through its JSON on stdout (exit 0); the wrapper must not eat or alter it."""
    rig.enroll()
    answer = '{"decision": "block", "reason": "RECIPE_CHECK_NOT_RUN build"}'
    run = rig.run(command_for("stop"), project_dir=rig.project, stdout=answer)
    assert (run.returncode, run.stdout) == (0, answer)


@needs_sh
@pytest.mark.parametrize("arg", ARGS)
def test_a_claude_hr_hook_that_exits_2_can_never_block_a_prompt_or_a_stop(rig, arg):
    """An older claude-hr-hook that does not know `eng` prints its usage and exits 2: Claude Code would block on that."""
    rig.enroll()
    usage = "usage: claude-hr-hook bash-guard | stop | statusline"
    run = rig.run(command_for(arg), project_dir=rig.project, exit_code=2, stderr=usage)
    assert run.returncode == 0 and run.stdout == ""
    assert rig.calls == [f"eng {arg}"], "the hook was called; only its failure was swallowed"


@needs_sh
@pytest.mark.parametrize("code", [1, 126, 127, 255])
def test_every_other_failure_code_is_swallowed_too(rig, code):
    rig.enroll()
    run = rig.run(command_for("stop"), project_dir=rig.project, exit_code=code)
    assert run.returncode == 0 and rig.calls == ["eng stop"]


@needs_sh
@pytest.mark.parametrize("arg", ARGS)
def test_without_claude_hr_hook_on_path_the_command_still_exits_zero(rig, arg):
    rig.enroll()
    only_sh = os.path.dirname(SH)
    if shutil.which("claude-hr-hook", path=only_sh):
        pytest.skip("a claude-hr-hook is installed next to sh")
    run = rig.run(command_for(arg), project_dir=rig.project, path=only_sh, exit_code=2)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []


@needs_sh
@pytest.mark.parametrize("depth", [0, 1, 3, 5])
def test_a_subfolder_of_an_enrolled_project_is_still_enrolled(rig, depth):
    rig.enroll()
    folder = rig.project.joinpath(*"abcde"[:depth])
    folder.mkdir(parents=True, exist_ok=True)
    run = rig.run(command_for("prompt"), project_dir=folder)
    assert run.returncode == 0
    assert rig.calls == ["eng prompt"], f"{depth} folders below the enrollment file"


@needs_sh
def test_the_walk_up_stops_after_six_folders(rig):
    skip_when_enrolled_above(rig.project)
    rig.enroll()
    folder = rig.project.joinpath(*"abcdef")
    folder.mkdir(parents=True)
    run = rig.run(command_for("prompt"), project_dir=folder)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == [], (
        "six folders below the project is past the bound: it must not look further"
    )


@needs_sh
@pytest.mark.parametrize("project_dir", [None, ""])
def test_without_a_project_dir_the_hooks_working_folder_is_where_the_walk_starts(rig, project_dir):
    rig.enroll()
    inside = rig.project / "src" / "pkg"
    inside.mkdir(parents=True)
    run = rig.run(command_for("start"), project_dir=project_dir, cwd=inside)
    assert run.returncode == 0
    assert rig.calls == ["eng start"]


@needs_sh
def test_a_folder_called_hr_eng_toml_is_not_an_enrollment(rig):
    skip_when_enrolled_above(rig.project)
    (rig.project / ".claude" / "hr-eng.toml").mkdir(parents=True)
    assert rig.run(command_for("start"), project_dir=rig.project).returncode == 0
    assert rig.calls == []


# SessionStart's own pre-check: a git work tree that is not enrolled starts Python (that is where it enrols itself privately),
# unless the clone is declined (<.git>/claude-hr-eng/no-auto); a folder with neither enrollment nor .git does not.
@needs_sh
def test_session_start_in_a_git_work_tree_that_is_not_enrolled_calls_the_hook(rig):
    skip_when_enrolled_above(rig.project)
    (rig.project / ".git").mkdir()
    run = rig.run(command_for("start"), project_dir=rig.project, payload='{"cwd": "x"}')
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == ["eng start"]
    assert rig.stdin.read_text(encoding="utf-8") == '{"cwd": "x"}'


@needs_sh
def test_session_start_in_a_declined_clone_starts_no_python(rig):
    skip_when_enrolled_above(rig.project)
    marker = rig.project / ".git" / "claude-hr-eng" / "no-auto"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"")
    run = rig.run(command_for("start"), project_dir=rig.project, exit_code=2, stdout="noise")
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []


@needs_sh
def test_the_no_auto_marker_does_not_silence_an_enrolled_project(rig):
    marker = rig.project / ".git" / "claude-hr-eng" / "no-auto"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"")
    rig.enroll()
    run = rig.run(command_for("start"), project_dir=rig.project)
    assert run.returncode == 0 and rig.calls == ["eng start"]


@needs_sh
@pytest.mark.parametrize("dot_git", ["folder", "file"])
def test_session_start_with_auto_enrol_turned_off_starts_no_python_in_a_work_tree_that_is_not_enrolled(
    rig, dot_git
):
    """CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0 is the machine-wide opt-out: the shell sees it, so Python never starts in every
    repository (a fake hook binary records its calls: there must be none)."""
    skip_when_enrolled_above(rig.project)
    if dot_git == "folder":
        (rig.project / ".git").mkdir()
    else:
        (rig.project / ".git").write_text("gitdir: /elsewhere/worktrees/x\n", encoding="utf-8")
    off = {"CLAUDE_HR_ENGINEERING__AUTO_ENROLL": "0"}
    run = rig.run(
        command_for("start"), project_dir=rig.project, exit_code=2, stdout="noise", extra_env=off
    )
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []
    # without the variable (or with another value) the same tree does start it
    run = rig.run(command_for("start"), project_dir=rig.project)
    assert run.returncode == 0 and rig.calls == ["eng start"]
    run = rig.run(
        command_for("start"),
        project_dir=rig.project,
        extra_env={"CLAUDE_HR_ENGINEERING__AUTO_ENROLL": "1"},
    )
    assert rig.calls == ["eng start", "eng start"]


@needs_sh
def test_the_auto_enrol_opt_out_does_not_silence_an_enrolled_project(rig):
    rig.enroll()
    (rig.project / ".git").mkdir()
    run = rig.run(
        command_for("start"),
        project_dir=rig.project,
        extra_env={"CLAUDE_HR_ENGINEERING__AUTO_ENROLL": "0"},
    )
    assert run.returncode == 0 and rig.calls == ["eng start"]


@needs_sh
def test_session_start_with_a_dot_git_file_leaves_the_decision_to_python(rig):
    """A linked worktree or a submodule has a `.git` FILE: the shell cannot see the marker, so Python decides."""
    skip_when_enrolled_above(rig.project)
    (rig.project / ".git").write_text("gitdir: /elsewhere/worktrees/x\n", encoding="utf-8")
    run = rig.run(command_for("start"), project_dir=rig.project)
    assert run.returncode == 0 and rig.calls == ["eng start"]


@needs_sh
@pytest.mark.parametrize("depth", [1, 3, 5])
def test_session_start_finds_the_git_work_tree_above_the_folder(rig, depth):
    skip_when_enrolled_above(rig.project)
    (rig.project / ".git").mkdir()
    folder = rig.project.joinpath(*"abcde"[:depth])
    folder.mkdir(parents=True)
    run = rig.run(command_for("start"), project_dir=folder)
    assert run.returncode == 0 and rig.calls == ["eng start"]


@needs_sh
def test_session_start_stops_at_the_first_git_entry_so_a_parent_enrollment_does_not_capture_a_nested_repository(
    rig,
):
    """The Python side stops at the first .git too (project.find_enrollment): a nested clone that is declined must not be
    started because a folder above it is enrolled."""
    rig.enroll()
    nested = rig.project / "vendor" / "lib"
    marker = nested / ".git" / "claude-hr-eng" / "no-auto"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"")
    run = rig.run(command_for("start"), project_dir=nested)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []


@needs_sh
def test_session_start_outside_any_git_work_tree_and_enrollment_costs_nothing(rig):
    skip_when_enrolled_above(rig.project)
    run = rig.run(command_for("start"), project_dir=rig.project, exit_code=2, stdout="noise")
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []


@needs_sh
def test_session_start_without_claude_hr_hook_on_path_still_exits_zero_in_a_git_work_tree(rig):
    skip_when_enrolled_above(rig.project)
    (rig.project / ".git").mkdir()
    only_sh = os.path.dirname(SH)
    if shutil.which("claude-hr-hook", path=only_sh):
        pytest.skip("a claude-hr-hook is installed next to sh")
    run = rig.run(command_for("start"), project_dir=rig.project, path=only_sh, exit_code=2)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert rig.calls == []


# ---- the real CLI -----------------------------------------------------------------------------------------------------
def test_claude_plugin_validate_loads_every_part_and_knows_every_event(tmp_path):
    claude = shutil.which("claude")
    if not claude:
        pytest.skip("the claude CLI is not installed")
    home = tmp_path / "validator-home"
    home.mkdir()
    # the sandbox already points CLAUDE_CONFIG_DIR into tmp_path; HOME moves too, so state the CLI writes lands here
    env = child_env({"HOME": str(home), "USERPROFILE": str(home), "NO_COLOR": "1"})
    env.update(DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")

    def run(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [claude, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=str(tmp_path),
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            pytest.skip("claude plugin validate did not finish in 120 s")

    if run("plugin", "validate", "--help").returncode != 0:
        pytest.skip("this claude CLI has no `plugin validate`")
    result = run("plugin", "validate", str(PLUGIN))
    out = result.stdout + result.stderr
    assert "unknown hook event" not in out.lower(), out
    assert result.returncode == 0 and "Validation passed" in out, out
    for event in HOOKS:
        assert re.search(rf"hooks:\s+{event}\b", out), f"{event} is not listed as provided\n{out}"
    for role in ROLES:
        assert f"agents: hr-engineering:{role}" in out, role
    for name in SKILLS:
        assert f"skills: hr-engineering:{name}" in out, name


# ---- the manifest, the marketplace and the README -------------------------------------------------------------------------
def test_the_manifest_and_the_marketplace_entry_agree_with_the_version_of_the_package():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    (entry,) = [e for e in market["plugins"] if e["name"] == "hr-engineering"]
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert set(manifest) == set(
        "name displayName version description author license keywords".split()
    )
    assert manifest["name"] == "hr-engineering" and manifest["license"] == "MIT"
    assert manifest["version"] == entry["version"] == __version__
    assert f'version = "{__version__}"' in pyproject
    assert entry["source"] == "./plugins/hr-engineering" and entry["category"] == "productivity"
    assert "engineering" in entry["description"]


def test_the_readme_says_what_it_is_that_it_enrolls_privately_the_cost_and_how_to_turn_it_off():
    text = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert len(text.split()) >= 60
    assert_all(
        text,
        "part of the setup | no separate profile | private | .claude/hr-eng.toml | .claude/hr/ | info/exclude"
        " | fail closed | claude-hr-ctl eng enroll --private --repair | claude-hr-ctl eng unenroll | --no-auto"
        " | claude-migrate | 600 tokens | start Python",
    )
    assert "profile engineering" not in text and "setup --profile" not in text
    cost, off = text.split("## What it costs", 1)[1].split("## Turning it off", 1)
    # both situations are priced: not enrolled (or declined), and enrolled
    assert_all(
        cost,
        "not a git work tree | about 400 tokens | No Python starts | Enrolled project | start Python"
        " | every prompt and every stop | about 600 tokens | at most one short | stays quiet",
    )
    assert_all(
        off,
        "claude-hr-ctl eng unenroll --apply --no-auto | CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0"
        " | claude plugin disable hr-engineering@claude-hr --scope project"
        " | claude plugin uninstall hr-engineering@claude-hr",
    )
    assert "--profile" not in off and "--prune" not in off


def test_hr_plan_points_enrolled_projects_with_several_deliverables_to_the_initiative_plan():
    """The one change outside this plugin: a paragraph in hr-core's hr-plan. It must name the enrollment file, the command and
    the template, keep small changes on the checkbox form and leave the skill manual-only."""
    path = ROOT / "plugins" / "hr-core" / "skills" / "hr-plan" / "SKILL.md"
    fields, body = split_front(path)
    assert fields["disable-model-invocation"] == "true"
    (paragraph,) = [p for p in body.split("\n\n") if ".claude/hr-eng.toml" in p]
    assert_all(
        paragraph,
        "more than one deliverable | `claude-hr-ctl eng plan new` | `docs/plans/_template-initiative.md` | stable IDs"
        " | Small changes keep the checkbox form",
    )
    assert command_path("claude-hr-ctl eng plan new", design_commands()) == "plan new"
    assert "- [ ]" in body, "the checkbox form of the older plan stays"


def test_the_readme_names_only_eng_commands_of_the_command_reference():
    table = design_commands()
    text = (PLUGIN / "README.md").read_text(encoding="utf-8")
    spans = re.findall(r"`(claude-hr-ctl eng [^`]+)`", text)
    assert len(spans) >= 2
    for span in spans:
        key = command_path(span, table)
        assert key, f"`{span}` is not a command of section 9 of docs/ENGINEERING.md"
        for flag in FLAG.findall(span):
            assert flag in table[key], f"`{span}`: section 9 lists no {flag} for `eng {key}`"


# ---- the guidance SessionStart injects ---------------------------------------------------------------------------------
def test_the_guidance_fits_what_session_start_may_inject():
    from claude_hr import paths

    raw = GUIDANCE.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert len(raw.decode("utf-8")) <= 1200
    assert paths.package_data_dir() / "eng" / "engineering.md" == GUIDANCE.resolve()


def test_the_guidance_gives_each_working_rule_in_calm_words():
    text = GUIDANCE.read_text(encoding="utf-8")
    assert not FORCEFUL.search(text) and "!" not in text
    assert_all(
        text,
        "repository's instructions | Simple edits stay with you | `plan new` | `work new` | `route KIND`"
        " | question, the paths and a success criterion | Leave the model override out | `work interrupt`"
        " | `work reconcile` | `check run` | build passed and what it produced was checked | `work finish`"
        " | local checks, independent review, CI, merge and deployment as separate facts"
        " | logs, transcripts and credentials out of handoffs",
    )


def test_every_command_the_guidance_names_is_in_the_command_reference():
    table = design_commands()
    spans = [
        s for s in re.findall(r"`([^`]+)`", GUIDANCE.read_text(encoding="utf-8")) if "..." not in s
    ]
    assert len(spans) >= 7
    for span in spans:
        assert command_path(f"claude-hr-ctl eng {span}", table), f"`{span}` is not an eng command"


# ---- the footprint verdicts --------------------------------------------------------------------------------------------
def lone_hook_plugin(tmp_path: Path, event: str, command: str) -> Path:
    root = tmp_path / "lone"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "hooks").mkdir()
    manifest = json.dumps({"name": "lone", "version": "1.0.0"})
    (root / ".claude-plugin" / "plugin.json").write_text(manifest, encoding="utf-8", newline="\n")
    hooks = {"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]}}
    (root / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8", newline="\n")
    return root


def scan(tmp_path: Path, event: str, command: str) -> footprint.PluginFootprint:
    return footprint.scan_plugin_dir(lone_hook_plugin(tmp_path, event, command))


@pytest.mark.parametrize(
    ("event", "arg"), [("SessionStart", "start"), ("UserPromptSubmit", "prompt")]
)
def test_the_eng_start_and_prompt_hooks_count_as_injecting_in_enrolled_projects_only(
    tmp_path, event, arg
):
    fp = scan(tmp_path, event, command_for(arg))
    assert fp.injects_context is True
    assert any("enrolled projects only, bounded" in note for note in fp.notes), fp.notes


@pytest.mark.parametrize(
    ("event", "arg"),
    [("Interrupt", "checkpoint"), ("PreCompact", "checkpoint"), ("SessionEnd", "checkpoint")]
    + [
        ("PreToolUse", "dispatch"),
        ("PostToolUse", "observe"),
        ("PostToolUseFailure", "observe"),
        ("Stop", "stop"),
    ],
)
def test_the_other_eng_hooks_inject_nothing(tmp_path, event, arg):
    """`dispatch` runs on PreToolUse, a context-capable event: it must not be mistaken for `start`."""
    fp = scan(tmp_path, event, command_for(arg))
    assert fp.injects_context is False
    assert not any("enrolled projects only" in note for note in fp.notes), fp.notes


def test_the_session_start_note_says_about_600_tokens_and_the_total_counts_them(tmp_path):
    fp = scan(tmp_path, "SessionStart", command_for("start"))
    note = "SessionStart hook injects about 600 tokens at most (enrolled projects only, bounded)"
    assert note in fp.notes
    assert fp.injected_tokens_est == 600 and fp.always_on_tokens_est == 600
    assert not any("size not measurable" in note for note in fp.notes)


def test_the_prompt_hook_adds_a_line_per_prompt_which_is_not_part_of_the_always_on_total(tmp_path):
    fp = scan(tmp_path, "UserPromptSubmit", command_for("prompt"))
    note = "UserPromptSubmit hook can add one short line each time it fires (enrolled projects only, bounded)"
    assert note in fp.notes and fp.injected_tokens_est == 0


@pytest.mark.parametrize(
    "command",
    [f"sh -c 'claude-hr-hook {rest}'" for rest in ("eng starter", "eng prompts", "engine start")]
    + [f"sh -c 'claude-hr-hook {rest}'" for rest in ("eng-start", "bash-guard", "stop")],
)
def test_a_lookalike_command_is_not_taken_for_the_eng_context_hook(tmp_path, command):
    fp = scan(tmp_path, "SessionStart", command)
    assert fp.injects_context is False and fp.injected_tokens_est == 0, command


def test_another_program_called_eng_start_is_not_ours(tmp_path):
    fp = scan(tmp_path, "SessionStart", "other-hook eng start")
    assert fp.injects_context is None, "not ours and not inspectable: the footprint says unknown"


def test_the_real_plugin_is_measured_as_opt_in_context_with_cheap_roles():
    fp = footprint.scan_plugin_dir(PLUGIN)
    assert fp.name == "hr-engineering" and fp.version == __version__
    assert fp.skills == fp.manual_only_skills == 9 and fp.agents == 8
    assert fp.commands == fp.mcp_servers == 0
    assert fp.hook_events == list(HOOKS)
    assert fp.injects_context is True and fp.injected_tokens_est == 600
    assert 0 < fp.description_tokens_est <= 450, "the eight roles are listed in every session"
    assert not any("scan incomplete" in n or "not found" in n for n in fp.notes), fp.notes
    shown = footprint.render([fp])
    assert "yes ~600" in shown and "enrolled projects only, bounded" in shown
