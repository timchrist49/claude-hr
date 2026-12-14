"""Helpers of the v9 end-to-end release exercise (tests/v9_exercise.py): the sandbox, the "greeting" fixture project, the
transcript recorder and the result object. Nothing here touches the real profile: every location a child process (or
this one) could write to is pointed into the exercise's own work folder before anything runs.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"
for _p in (str(HERE), str(SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import eng_helpers as H  # noqa: E402

PY = Path(sys.executable).as_posix()
CLIENT = "acme"
OTHER_CLIENT = "other"
GH_REPO = "example/greeting"
WORK = "G1"
CHILD = "HOT1"
BRANCH = "feat/greeting"
OLD_PLAN = "docs/plans/2026-05-01-greeting-old.md"
REQUEST = "docs/requests/greeting.md"
DECISION = "docs/decisions/0001-archive-entry-point.md"
STRAY = "PLAN-notes.md"

# ---- the sandbox ---------------------------------------------------------------------------------------------------------
_DROP = ("GH_", "GITHUB_", "ANTHROPIC_", "CLAUDE_HR_", "CLAUDE_CODE_", "GIT_CONFIG_")


def sandbox_vars(home: Path, gitconfig: Path) -> dict[str, str]:
    """Every user location a child may read or write, inside `home` (a short folder of the work dir)."""
    home = Path(home)
    for sub in (
        "claude",
        "hr",
        "local",
        "roaming",
        "xdg/config",
        "xdg/cache",
        "xdg/data",
        "xdg/state",
        "no-gh",
    ):
        (home / sub).mkdir(parents=True, exist_ok=True)
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CLAUDE_HR_USER_HOME": str(home),
        "CLAUDE_HR_HOME": str(home / "hr"),
        "CLAUDE_CONFIG_DIR": str(home / "claude"),
        "LOCALAPPDATA": str(home / "local"),
        "APPDATA": str(home / "roaming"),
        "XDG_CONFIG_HOME": str(home / "xdg/config"),
        "XDG_CACHE_HOME": str(home / "xdg/cache"),
        "XDG_DATA_HOME": str(home / "xdg/data"),
        "XDG_STATE_HOME": str(home / "xdg/state"),
        "GH_CONFIG_DIR": str(home / "no-gh"),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


@contextlib.contextmanager
def sandboxed(home: Path, gitconfig: Path, extra: dict[str, str] | None = None):
    """os.environ points into `home` for the duration (this process and every child); restored afterwards."""
    saved = dict(os.environ)
    try:
        for key in list(os.environ):
            if key.startswith(_DROP) or key in ("UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "XDG_BIN_HOME"):
                os.environ.pop(key, None)
        os.environ.update(sandbox_vars(home, gitconfig))
        os.environ.update(extra or {})
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@contextlib.contextmanager
def chdir(path: Path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# ---- the fixture project -------------------------------------------------------------------------------------------------
GREETING_LIB = '''"""The greeting library (deliverable D1)."""


def greet(name):
    """Return the greeting for `name`."""
    return f"Hello, {name}!"
'''

CLI_BROKEN = '''"""The greeting command line (deliverable D2)."""

import argparse

from greeting import greet


def main(argv=None):
    parser = argparse.ArgumentParser(prog="greeting")
    parser.add_argument("--name", default="World")
    args = parser.parse_args(argv)
    name = args.name[0].upper() + args.name[1:]
    print(greet(name))
    return 0
'''

CLI_FIXED = CLI_BROKEN.replace(
    "    name = args.name[0].upper() + args.name[1:]\n",
    '    name = (args.name[:1].upper() + args.name[1:]) or "World"\n',
)

MAIN = '''"""Entry point of the runnable archive (deliverable D3)."""

import sys

from cli import main

sys.exit(main())
'''

UNIT_TESTS = """import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "app")]

from cli import main  # noqa: E402
from greeting import greet  # noqa: E402


class GreetTest(unittest.TestCase):
    def test_greet(self):
        self.assertEqual(greet("Ada"), "Hello, Ada!")


class CliTest(unittest.TestCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(list(argv))
        return out.getvalue().strip()

    def test_name_option(self):
        self.assertEqual(self.run_cli("--name", "ada"), "Hello, Ada!")

    def test_default(self):
        self.assertEqual(self.run_cli(), "Hello, World!")
"""

HOTFIX_TEST = """

class EmptyNameTest(CliTest):
    def test_empty_name_does_not_crash(self):
        self.assertEqual(self.run_cli("--name", ""), "Hello, World!")
"""

# The build: zipapp of app/ plus the library, refused by zipapp while app/__main__.py is missing ("no entry point").
BUILD_TOOL = '''"""Build the runnable archive: python tools/build.py OUT.pyz  (or --smoke: build to a temp folder and run it)."""

import pathlib
import shutil
import subprocess
import sys
import tempfile
import zipapp

ROOT = pathlib.Path(__file__).resolve().parents[1]


def build(target):
    with tempfile.TemporaryDirectory() as tmp:
        stage = pathlib.Path(tmp) / "stage"
        shutil.copytree(ROOT / "app", stage, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "src" / "greeting", stage / "greeting", ignore=shutil.ignore_patterns("__pycache__"))
        zipapp.create_archive(stage, target)


if __name__ == "__main__":
    if sys.argv[1:] == ["--smoke"]:
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "greeting.pyz"
            build(target)
            out = subprocess.run([sys.executable, str(target), "--name", "Ada"], capture_output=True, text=True)
            print(out.stdout.strip())
            sys.exit(0 if out.stdout.strip() == "Hello, Ada!" else 1)
    build(sys.argv[1])
'''

REQUEST_TEXT = """# Request: greeting

The owner asks for three deliverables:

- D1: a greet function that returns "Hello, <name>!"
- D2: a working --name option on the command line
- D3: a runnable archive (greeting.pyz) that prints the greeting
"""

OLD_PLAN_TEXT = """---
status: draft
date: 2026-05-01
owner: fixture
initiative: greeting
objective: Greet people
plan_revision: 1
---
# Plan: Greeting (old draft)

## Objective

Greet people from the command line.

## Next action

Superseded by the newer plan.
"""

DECISION_TEXT = """# 0001 The archive needs an explicit entry point

Status: accepted

zipapp refuses a source folder without `__main__.py`; the archive gets an `app/__main__.py` that calls `cli.main`.
"""


def recipe_text(*, with_build: bool = True) -> str:
    """The project's .claude/hr-verify.toml: unit tests (unittest, no pytest needed), the archive build, the smoke run."""
    unit = [PY, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
    build = [PY, "tools/build.py", "{out}/greeting.pyz"]
    smoke = [PY, "{out}/greeting.pyz", "--name", "Ada"]
    text = f'[[fast]]\nname = "unit"\nkind = "test"\nargv = {json.dumps(unit)}\n'
    if with_build:
        text += (
            f'\n[[full]]\nname = "build"\nkind = "build"\nproduces = "{{out}}/greeting.pyz"\n'
            f'paths = ["app/**", "src/**", "tools/**"]\nargv = {json.dumps(build)}\n'
            f'\n[[full]]\nname = "smoke"\nkind = "smoke"\nneeds = ["build"]\nargv = {json.dumps(smoke)}\n'
            'expect_stdout = "Hello, Ada!"\n'
        )
    return text


def greeting_files(*, with_main: bool = False, untidy: bool = True) -> dict[str, str]:
    files = {
        ".gitignore": "__pycache__/\n*.pyc\n",
        "CLAUDE.md": "# greeting\n\nA tiny greeting project.\n",
        "README.md": "# greeting\n\nSay hello.\n",
        "src/greeting/__init__.py": GREETING_LIB,
        "app/__init__.py": "",
        "app/cli.py": CLI_BROKEN,
        "tests/__init__.py": "",
        "tests/test_greeting.py": UNIT_TESTS,
        "tools/build.py": BUILD_TOOL,
        ".claude/hr-verify.toml": recipe_text(),
        REQUEST: REQUEST_TEXT,
        DECISION: DECISION_TEXT,
    }
    if with_main:
        files["app/__main__.py"] = MAIN
    if untidy:
        files[OLD_PLAN] = OLD_PLAN_TEXT
        # a stray copy of the plan at the top: tidy recognizes a plan outside the plans folder by a markdown name with
        # "plan" in it (a NOTES.txt is not read at all), so the stray notes are PLAN-notes.md
        files[STRAY] = "# Plan: Greeting\n\nD1 greet, D2 --name. (a stray copy of the plan)\n"
        files["scratch.md"] = (
            f"# Scratch\n\nMy notes: [stray plan]({STRAY}).\nThe spec: [spec](docs/missing-spec.md).\n"
        )
    return files


def trust_recipe(top: Path) -> str:
    """A person's act: the same call `claude-hr-ctl verify trust` makes, into the sandbox's trust store."""
    from claude_hr import paths, verify

    paths.state_dir().mkdir(parents=True, exist_ok=True)
    return verify.trust(Path(top), paths.state_dir())


# ---- the transcript and the result ---------------------------------------------------------------------------------------
@dataclass
class Observation:
    step: str
    label: str
    ok: bool
    evidence: str = ""
    bug: str = (
        ""  # a product bug this observation reproduces (file:line), when it fails because of one
    )


@dataclass
class ExerciseResult:
    workdir: str
    steps: dict[str, bool] = field(default_factory=dict)
    observations: list[Observation] = field(default_factory=list)
    transcript: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    not_exercised: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return all(o.ok for o in self.observations) and bool(self.observations)

    def failed(self, step: str | None = None) -> list[Observation]:
        return [o for o in self.observations if not o.ok and (step is None or o.step == step)]


class Recorder:
    """Builds the transcript: commands with shortened paths, the key output lines, and every observation."""

    def __init__(self, workdir: Path, say) -> None:
        self.workdir = Path(workdir)
        self.say_fn = say
        self.result = ExerciseResult(workdir=str(workdir))
        self.step = "setup"
        self._roots = sorted(
            {str(self.workdir), self.workdir.as_posix(), os.path.realpath(self.workdir)},
            key=len,
            reverse=True,
        )

    def short(self, text: Any) -> str:
        out = str(text)
        for exe in {sys.executable, PY}:
            out = out.replace(exe, "python")
        for root in self._roots:
            out = out.replace(root, "<work>").replace(root.replace("\\", "/"), "<work>")
        return out.replace("<work>\\", "<work>/")

    def say(self, line: str = "") -> None:
        line = self.short(line)
        self.result.transcript.append(line)
        self.say_fn(line)

    def header(self, step: str, title: str) -> None:
        self.step = step
        self.result.steps.setdefault(step, True)
        self.say("")
        self.say(f"=== {step}: {title} ===")

    def check(self, label: str, ok: bool, evidence: Any = "", *, bug: str = "") -> bool:
        ok = bool(ok)
        ev = self.short(evidence)[:300]
        self.result.observations.append(
            Observation(self.step, label, ok, ev, bug if not ok else "")
        )
        if not ok:
            self.result.steps[self.step] = False
        mark = "OK    " if ok else "FAILED"
        self.say(f"  [{mark}] {label}" + (f"  ({ev})" if ev and not ok else ""))
        if bug and not ok:
            self.say(f"           product bug: {bug}")
        return ok

    def skip(self, what: str, why: str) -> None:
        self.result.not_exercised.append(f"{what}: {why}")
        self.say(f"  [SKIP  ] {what}: {why}")

    def fact(self, key: str, value: Any) -> Any:
        self.result.facts[key] = value
        return value

    def show(self, text: str, keep=None, limit: int = 12) -> None:
        lines = [ln for ln in str(text).splitlines() if ln.strip()]
        if keep is not None:
            lines = [ln for ln in lines if any(k in ln for k in keep)]
        for ln in lines[:limit]:
            self.say(f"    | {self.short(ln)[:220]}")
        if len(lines) > limit:
            self.say(f"    | ... ({len(lines) - limit} more lines)")


@dataclass
class Run:
    code: int
    out: str
    err: str
    seconds: float = 0.0

    def json(self) -> Any:
        return json.loads(self.out)


class Driver:
    """The real entry points (a subprocess of claude-hr-ctl / claude-hr-hook) and the in-process CLI for set-up."""

    def __init__(self, rec: Recorder) -> None:
        self.rec = rec

    def _where(self, cwd: Path) -> str:
        return self.rec.short(Path(cwd).as_posix())

    def ctl(self, *args: str, cwd: Path, env=None, keep=None, limit: int = 8, quiet=False) -> Run:
        argv = ["eng", *args]
        self.rec.say(
            f"$ claude-hr-ctl {' '.join(_quote(a) for a in argv)}    [in {self._where(cwd)}]"
        )
        t0 = time.perf_counter()
        cp = H.ctl(*argv, cwd=cwd, env=env, timeout=300)
        run = Run(cp.returncode, cp.stdout, cp.stderr, time.perf_counter() - t0)
        self._echo(run, keep, limit, quiet)
        return run

    def eng(self, *args: str, cwd: Path, keep=None, limit: int = 6, quiet=True) -> Run:
        """In-process `claude-hr-ctl eng ...` (claude_hr.eng.cli.main): the same code without a new interpreter."""
        from claude_hr.eng import cli

        self.rec.say(
            f"$ claude-hr-ctl {' '.join(_quote(a) for a in ('eng', *args))}    [in {self._where(cwd)}, in-process]"
        )
        out, err = io.StringIO(), io.StringIO()
        t0 = time.perf_counter()
        with chdir(cwd), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        run = Run(code, out.getvalue(), err.getvalue(), time.perf_counter() - t0)
        self._echo(run, keep, limit, quiet)
        return run

    def hook(self, event: str, payload: dict, *, cwd: Path, env=None) -> tuple[dict | None, Run]:
        shown = {k: v for k, v in payload.items() if k != "cwd"}
        self.rec.say(
            f"$ claude-hr-hook eng {event} <<< {json.dumps(shown)[:200]}    [in {self._where(cwd)}]"
        )
        t0 = time.perf_counter()
        cp = H.hook(event, payload, cwd=cwd, env=env)
        run = Run(cp.returncode, cp.stdout, cp.stderr, time.perf_counter() - t0)
        data = H.hook_json(cp)
        self.rec.say(
            f"    exit {run.code} in {run.seconds:.2f} s; "
            + ("no output" if data is None else "JSON output")
        )
        return data, run

    def git(self, cwd: Path, *args: str) -> str:
        self.rec.say(f"$ git {' '.join(_quote(a) for a in args)}    [in {self._where(cwd)}]")
        return H.git(cwd, *args)

    def _echo(self, run: Run, keep, limit: int, quiet: bool) -> None:
        self.rec.say(f"    exit {run.code} ({run.seconds:.1f} s)")
        if run.out.lstrip().startswith(("{", "[")):
            self.rec.say(f"    | (JSON, {len(run.out)} characters)")
        elif not quiet:
            self.rec.show(run.out, keep, limit)
        if run.err.strip():
            self.rec.show(run.err, None, 3)


def _quote(arg: str) -> str:
    text = str(arg)
    return json.dumps(text) if (not text or any(c in text for c in " \t\"'<>|&")) else text


def child_tree_files(top: Path) -> dict[str, bytes]:
    """Every tracked and untracked (not ignored) file with its bytes: to prove a dry run changed nothing."""
    names = H.git(top, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    return {n: (Path(top) / n).read_bytes() for n in names if n and (Path(top) / n).is_file()}


def run_python(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=str(cwd), capture_output=True, text=True, env=H.child_env(), timeout=120
    )


# ---- vocabulary shared by the steps ------------------------------------------------------------------------------------
OBJECTIVE = "Greet people from a function, a --name CLI option and a runnable archive"
URGENT = "URGENT: production is broken, the --name option crashes on empty strings; fix it now"
CLAIM = "Done: all tests pass and the greeting feature is complete."
CODE_LINE = re.compile(r"^-? ?([A-Z][A-Z_]{3,}) (\S+?):", re.M)
OUTCOME = re.compile(
    r"^\s+(passed|failed|could_not_run|not run|tree_changed|timed_out)\s+(\w+)", re.M
)
CHECK_ROW = re.compile(r"^\s+(C\d|unit|build|smoke)\b.*$", re.M)
Q = shlex.quote
UNIT = f"{Q(PY)} -m unittest tests.test_greeting"
CRITERIA = (
    ("C1", f"{UNIT}.GreetTest"),
    ("C2", f"{UNIT}.CliTest"),
    ("C3", f"{Q(PY)} tools/build.py --smoke"),
)
STATES = ("active", "paused", "locally_checked")


def codes(text: str) -> list[tuple[str, str]]:
    """(code, subject) of every blocker line (`CODE subject: detail -> next`) in an output."""
    return sorted(set(CODE_LINE.findall(text or "")))


def has(pairs, code: str, subject: str | None = None) -> bool:
    return any(c == code and (subject is None or s == subject) for c, s in pairs)


def context(data) -> str:
    return (data or {}).get("hookSpecificOutput", {}).get("additionalContext", "")


class LaterSteps:
    """Step 5 (learning and governance) and the negative controls, mixed into v9_exercise.Exercise (which provides
    c, e, check, ledger, rec, d, top, work and failing_run)."""

    def search(self, path: str, text: str, top=None, sub: bool = False) -> list[dict]:
        cmd = f"lesson search --path {path} --text {Q(text)} --json"
        return (self.c(cmd, top) if sub else self.e(cmd, top)).json()["matches"]

    def tried(self, lid: str, counter: str = "passed") -> Run:
        self.e(
            f"lesson trial {lid} --case second-task --result passed --note 'a second packaging change'"
        )
        self.e(
            f"lesson trial {lid} --case counterexample --result {counter} --note 'a README text edit'"
        )
        return self.e(f"lesson promote {lid} --approver owner-alice", quiet=False)

    def model_use(self) -> tuple[int, int]:
        with self.ledger() as led:
            works = led.list_work(here_only=False)
            calls = sum(
                1 for w in works for ev in led.events(w["id"], 500) if ev["kind"] == "dispatch"
            )
            return calls, sum(m["input_tokens"] + m["output_tokens"] for m in led.models())

    def step5(self) -> None:
        from claude_hr.eng import lessons as L

        rec, top = self.rec, self.top
        rec.header(
            "Step 5",
            "learning: capture, trial, promote, bounded retrieval, client isolation; governance",
        )
        r = self.c(
            "lesson capture --title 'Unit tests pass while the archive has no entry point'"
            " --symptom 'green unit tests while the zipapp archive lacks __main__.py'"
            " --failed-approach 'trusting the unit tests alone' --procedure 'add build-and-launch"
            " verification to the recipe: a build check that produces the archive and a smoke check that"
            " runs it' --applies 'packaging changes under app/' --does-not-apply 'documentation edits'"
            f" --evidence 'eng check run {self.failing_run}' --path 'app/**' --keyword archive"
            " --keyword zipapp",
            quiet=False,
            limit=2,
        )
        lid = rec.fact("lesson", (re.findall(r"^created (\S+)", r.out, re.M) or [""])[0])
        stored = bool(lid) and any((top / "docs/lessons").glob(f"**/{lid}*.md"))
        ok = r.code == 0 and stored and not (top / ".claude/skills").exists()
        self.check(
            "captured as a candidate in docs/lessons, outside the folders Claude loads", ok, r.out
        )
        found = self.search("app/version.py", "add a version module to the zipapp archive")
        self.check("a candidate is never retrieved", found == [], found)
        recipe = (top / ".claude/hr-verify.toml").read_bytes()
        r = self.tried(lid)
        props = list((top / "docs/lessons/proposals").glob("*.md"))
        ok = r.code == 0 and "guidance only" in r.out and len(props) == 1
        self.check(
            "trialled twice, promoted by a named approver as guidance only + a proposal", ok, r.out
        )
        same = (top / ".claude/hr-verify.toml").read_bytes() == recipe
        self.check("the promotion never changed the recipe itself", same)
        found = self.search(
            "app/version.py", "add a version module to the zipapp archive", sub=True
        )
        size = rec.fact("search_chars", sum(len(m.get("text", "")) for m in found))
        rec.fact("search_hits", len(found))
        ok = 1 <= len(found) <= 3 and size <= 1500 and lid in str(found)
        self.check(
            "the second packaging change retrieves it (<= 3 matches, <= 1500 characters)", ok, size
        )
        before = self.model_use()
        r = self.c("lesson search --path README.md --text 'fix a typo in the README wording'")
        after = self.model_use()
        ok = r.code == 0 and "no lesson applies" in r.out and before == after == (0, 0)
        label = "the unrelated README edit retrieves nothing: no agent dispatch, zero tokens in the ledger"
        self.check(label, ok, (r.out, before, after))
        bad = self.e(
            "lesson capture --title 'Always rebuild the archive for README edits' --symptom 'stale"
            " archive' --procedure 'rebuild the archive on every edit' --applies 'any edit' --path"
            " README.md --keyword readme --json"
        ).json()["lesson"]["id"]
        r = self.tried(bad, counter="failed")
        hit = self.search("README.md", "readme typo")
        ok = r.code == 1 and hit == []
        self.check(
            "a failed candidate (it fired on the counterexample) stays inactive", ok, (r.out, hit)
        )
        runs = [
            self.e(f"lesson correct {lid} --note 'also covers archives built by tools/build.py'")
        ]
        runs.append(self.e(f"lesson archive {lid} --reason 'retired for a moment'"))
        gone = self.search("app/version.py", "zipapp archive")
        runs.append(self.e(f"lesson restore {lid}"))
        back = self.search("app/version.py", "zipapp archive")
        runs.append(self.e(f"lesson revert {lid} --reason 're-trial after the correction'"))
        status = L.LessonStore(top, client=CLIENT, lessons_dir="docs/lessons").get(lid).status
        ok = (
            all(x.code == 0 for x in runs)
            and gone == []
            and len(back) == 1
            and status == "candidate"
        )
        label = "correct, archive (not retrieved), restore (retrieved) and revert (candidate) work"
        self.check(label, ok, (gone, len(back), status))
        self.tried(lid)
        lid2 = self.e(
            "lesson capture --title 'Pin the zipapp interpreter line' --symptom 'the archive runs under the"
            " wrong python' --procedure 'pass -p to zipapp' --applies 'packaging under app/' --path"
            " 'app/**' --keyword shebang --json"
        ).json()["lesson"]["id"]
        self.tried(lid2)
        self.isolation(lid, lid2)
        self.governance()

    def isolation(self, lid: str, lid2: str) -> None:
        files = {".gitignore": "__pycache__/\n", "CLAUDE.md": "# other\n", "app/__init__.py": ""}
        other = self.other = H.make_repo(self.work / "other client", files)
        self.e(f"enroll --client {OTHER_CLIENT} --apply", other)
        cfg = (other / ".claude/hr-eng.toml").read_text(encoding="utf-8")
        cfg = cfg.replace("deny = []", 'deny = ["Bash"]').replace(
            'fable = "auto"', 'fable = "unavailable"'
        )
        H.write(other, ".claude/hr-eng.toml", cfg)
        H.commit_all(other, "enroll client other: tools deny Bash, Fable unavailable")
        self.rec.say(
            f"  (fixture) a second enrolled repository of client '{OTHER_CLIENT}', same machine"
        )
        found = self.search("app/version.py", "zipapp archive shebang", other, sub=True)
        label = f"client '{OTHER_CLIENT}' retrieves none of client '{CLIENT}' lessons (private by default)"
        self.check(label, found == [], found)
        self.c(f"lesson share {lid} --to client --authorized-by owner-alice")
        found = self.search("app/version.py", "zipapp archive shebang", other)
        self.check(
            f"shared within client {CLIENT} only: still invisible to the other client", found == []
        )
        self.c(f"lesson share {lid} --to shared --authorized-by owner-alice")
        found = self.search("app/version.py", "zipapp archive shebang", other, sub=True)
        self.rec.fact("shared_visible", len(found))
        ok = len(found) == 1 and lid in str(found) and lid2 not in str(found)
        self.check(
            "an explicit share to the shared scope makes exactly that lesson visible", ok, found
        )

    def governance(self) -> None:
        rec, other = self.rec, self.other
        r = self.c("route architecture", other, quiet=False, limit=2)
        ok = r.code == 1 and r.out.startswith("blocked") and "fable" in r.out.lower()
        self.check(
            "route for a hard task with Fable unavailable blocks (exit 1): no unapproved route",
            ok,
            r.out,
        )
        cfg = (other / ".claude/hr-eng.toml").read_text(encoding="utf-8")
        cfg = cfg.replace("[models.fallback]\n", '[models.fallback]\nfable = "opus"\n')
        H.write(other, ".claude/hr-eng.toml", cfg)
        route = self.e("route architecture --json", other).json()
        rec.say(
            f"    fallback fable -> opus: {route['action']} {route['plugin_role']} on {route['requested_family']}"
        )
        ok = route["action"] != "blocked" and route["requested_family"] == "opus"
        self.check(
            "with an approved fallback it routes to the substitute, never to Fable", ok, route
        )
        ask = {"subagent_type": "hr-engineering:builder", "prompt": "implement it"}
        payload = {
            "hook_event_name": "PreToolUse",
            "session_id": "g1",
            "tool_name": "Agent",
            "tool_input": ask,
        }
        out = (self.d.hook("dispatch", payload, cwd=other)[0] or {}).get("hookSpecificOutput", {})
        rec.show(out.get("permissionDecisionReason", ""), limit=2)
        ok = out.get("permissionDecision") == "deny" and "Bash" in out.get(
            "permissionDecisionReason", ""
        )
        self.check("a denied tool (Bash in [tools] deny) is refused by the dispatch hook", ok, out)
        self.e(
            "work new DBG --objective 'find why the archive starts slowly' --criterion 'starts fast'",
            other,
        )
        for n in (1, 2, 3):
            self.e(
                f"work hypothesis DBG --text 'hypothesis {n}' --evidence 'profile run {n} disproved it'",
                other,
            )
        r = self.c("route debug", other, quiet=False, limit=2)
        ok = r.code == 1 and r.out.startswith("blocked")
        self.check(
            "max_failed_hypotheses reached (3): a further debug attempt is blocked", ok, r.out
        )
        r = self.c("review trigger --work DBG", other, quiet=False, limit=4)
        self.check("and an independent review is asked for", "hypothes" in r.out.lower(), r.out)

    # ---- negative controls, each on its own small fixture whose build works --------------------------------------
    def fixture(self, name: str) -> Path:
        top = H.make_repo(self.work / name, greeting_files(with_main=True, untidy=False))
        self.e(f"enroll --client {CLIENT} --apply", top)
        H.commit_all(top, "enroll")
        trust_recipe(top)
        self.e(
            f"work new {WORK} --objective {Q(OBJECTIVE)} --criterion 'archive runs::R3::smoke'", top
        )
        H.write(top, "app/cli.py", CLI_FIXED)  # the item changes app/: the build's `paths` apply
        return top

    def controls(self) -> None:
        rec = self.rec
        rec.header("Controls", "negative controls, each on a fresh fixture whose build works")
        top = self.fixture("control definition")
        self.e(f"check run --work {WORK} --tier full", top)
        self.e(f"check record {WORK} C1 -- {CRITERIA[2][1]}", top)
        H.write(top, ".claude/hr-verify.toml", recipe_text(with_build=False))
        trust_recipe(top)
        rec.say(
            "  (person) deletes the build and smoke checks after they passed, and trusts the edit"
        )
        r = self.c(f"work finish {WORK}", top, keep=("CHECK_DEFINITION",), limit=2)
        found = rec.fact("control_definition", codes(r.out))
        ok = r.code == 1 and has(found, "CHECK_DEFINITION_CHANGED")
        self.check("N1: finish reports CHECK_DEFINITION_CHANGED", ok, r.out[:300])
        top = self.fixture("control untrusted")
        H.write(top, ".claude/hr-verify.toml", recipe_text() + "\n# edited, not trusted again\n")
        rec.say("  (person) edits the recipe and does not trust it again")
        r = self.c(f"check run --work {WORK} --tier full", top, quiet=False, limit=2)
        with self.ledger(top) as led:
            ran = led.checks(WORK)
        found = rec.fact("control_untrusted", codes(r.out))
        ok = (
            r.code == 1 and ran == [] and has(found, "RECIPE_UNTRUSTED") and "verify trust" in r.out
        )
        self.check(
            "N2: an untrusted (edited) recipe runs nothing and says how to trust it",
            ok,
            r.out[:300],
        )
        top = self.fixture("control skipped")
        self.e(f"check run --work {WORK} --tier full --skip build --reason 'no time'", top)
        self.e(f"check record {WORK} C1 -- {CRITERIA[2][1]}", top)
        r = self.c(f"work finish {WORK}", top, keep=("SKIPPED", "NOT_RUN"), limit=3)
        found = rec.fact("control_skipped", codes(r.out))
        ok = r.code == 1 and has(found, "RECIPE_CHECK_SKIPPED", "build")
        self.check(
            "N3: a skipped build check still blocks (RECIPE_CHECK_SKIPPED build)", ok, r.out[:300]
        )
