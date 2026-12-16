"""The end-to-end release exercise of the engineering workflow (docs/plans/briefs/2026-12-12-v9-build-plan.md,
"End-to-end release exercise", steps 1 to 5), through the real entry points on real temporary git repositories.

    python tests/v9_exercise.py --workdir DIR   prints the transcript (also written to DIR/transcript.txt);
                                                exit 0 only when every observation held
    run(workdir, say=print) -> ExerciseResult   the same, importable (tests/test_eng_e2e.py)

Test doubles: GitHub is the JSON-file FixtureRemote (CLAUDE_HR_ENG_FIXTURE_REMOTE; taken offline in-process, the only
place its offline switch exists) and Claude Code is played by calling the hooks with the payloads it sends. Everything
else is the product: `claude-hr-ctl eng ...` and `claude-hr-hook eng ...` as subprocesses for the observations that
matter, claude_hr.eng.cli.main in-process for bulk set-up. Every user location points into DIR (see v9_fixture).
Steps 1 to 4 are here; step 5 and the negative controls are v9_fixture.LaterSteps.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import shlex
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import v9_fixture as F  # noqa: E402
from v9_fixture import (  # noqa: E402
    CHILD,
    CLAIM,
    CLIENT,
    CRITERIA,
    GH_REPO,
    OBJECTIVE,
    OUTCOME,
    PY,
    STATES,
    UNIT,
    URGENT,
    WORK,
    H,
    Q,
    codes,
    context,
    has,
)


class Exercise(F.LaterSteps):
    def __init__(self, workdir: Path, say) -> None:
        self.work = Path(workdir)
        self.rec = F.Recorder(self.work, say)
        self.d = F.Driver(self.rec)
        self.gitconfig = self.work / "gitconfig"
        self.remote_file = self.work / "remote.json"
        self.top = self.work / "greeting app"
        self.bare = self.work / "origin.git"
        self.clone2 = self.work / "clone two"
        self.plan_rel = self.failing_run = ""

    # ---- helpers --------------------------------------------------------------------------------
    def c(self, cmd: str, top: Path | None = None, **kw) -> F.Run:
        """`claude-hr-ctl eng <cmd>` as a subprocess (the real entry point); cmd is shell text."""
        return self.d.ctl(*shlex.split(cmd), cwd=top or self.top, **kw)

    def plan_review(self, top: Path | None = None) -> None:
        """The independent plan review a plan of three requirements is due for (the exercise has no live Claude Code to
        dispatch the plan-reviewer, so it records the review with the documented evidence for a review held elsewhere)."""
        note = "plan-reviewer read the plan in a fresh context"
        self.c(
            f"review record {WORK} --subject plan --verdict approved --independent-evidence '{note}'",
            top,
        )

    def e(self, cmd: str, top: Path | None = None, **kw) -> F.Run:
        """The same command in-process (claude_hr.eng.cli.main), for set-up."""
        return self.d.eng(*shlex.split(cmd), cwd=top or self.top, **kw)

    def check(self, label, ok, evidence="", bug=""):
        return self.rec.check(label, ok, evidence, bug=bug)

    def write(self, rel: str, text: str, top: Path | None = None) -> None:
        self.rec.say(f"  (edit) {rel}")
        H.write(top or self.top, rel, text)

    def ledger(self, top: Path | None = None):
        from claude_hr.eng.ledger import Ledger

        return Ledger.open(top or self.top)

    def plan(self):
        from claude_hr.eng import plan as P

        return P.load_plan(self.top, self.plan_rel)

    def save_plan(self, p) -> None:
        from claude_hr.eng import plan as P

        H.write(self.top, self.plan_rel, P.render_plan(p))

    def remote(self):
        from claude_hr.eng.remote import FixtureRemote

        return FixtureRemote(GH_REPO, path=self.remote_file)

    def counts(self) -> tuple[int, int, int, int]:
        r = self.remote()
        return len(r.issues()), len(r.prs()), r.creates, r.updates

    def record_criteria(self, top: Path | None = None) -> bool:
        runs = [self.e(f"check record {WORK} {key} -- {argv}", top) for key, argv in CRITERIA]
        return all(r.code == 0 for r in runs)

    def rows(self, out: str) -> list[str]:
        return [m.group(0).strip() for m in F.CHECK_ROW.finditer(out)]

    def stop(self):
        payload = {"hook_event_name": "Stop", "session_id": "s2", "stop_hook_active": False}
        payload["last_assistant_message"] = CLAIM
        data, _ = self.d.hook("stop", payload, cwd=self.top)
        return data or {}

    @contextlib.contextmanager
    def offline(self):
        """The fixture remote unreachable for in-process commands (its switch lives in memory)."""
        from claude_hr.eng import cli_common

        shared = self.remote()
        shared.set_offline(True)
        saved = cli_common.fixture_remote_from_env
        cli_common.fixture_remote_from_env = lambda: shared
        self.rec.say(
            "  (fixture) GitHub goes OFFLINE: every call of the fixture remote raises Offline"
        )
        try:
            yield shared
        finally:
            cli_common.fixture_remote_from_env = saved
            self.rec.say("  (fixture) GitHub is back ONLINE")

    # ---- step 1 ---------------------------------------------------------------------------------
    def step1(self) -> None:
        from claude_hr.eng import handoff, project, tidy
        from claude_hr.eng import plan as P

        rec, top, tree = self.rec, self.top, F.child_tree_files
        rec.header(
            "Step 1", "adopt the repository: enroll, plan, tidy, a fresh clone finds the objective"
        )
        H.make_repo(top, F.greeting_files())
        H.bare_remote(self.bare)
        H.git(top, "remote", "add", "origin", str(self.bare))
        H.git(top, "push", "-q", "-u", "origin", "main")
        rec.say(
            "  (fixture) greeting committed on main: green unit tests, app/ has no __main__.py,"
        )
        rec.say(
            f"            an old duplicate plan, a stray plan copy {F.STRAY}, scratch.md linking"
        )
        rec.say("            a missing file")
        rec.say(f"  (person) trusts .claude/hr-verify.toml: sha256 {F.trust_recipe(top)[:16]}...")
        before = tree(top)
        r = self.c(f"enroll --client {CLIENT}", keep=("would create", "dry run"))
        self.check("enroll dry run exits 0 and writes nothing", r.code == 0 and tree(top) == before)
        r = self.c(f"enroll --client {CLIENT} --apply", keep=("created", "enrolled"))
        entry = (top / "CLAUDE.md").read_text(encoding="utf-8")
        made = (top / project.CONFIG_REL).is_file() and handoff.BLOCK_BEGIN in entry
        label = "enroll --apply creates hr-eng.toml, the handoff and the CLAUDE.md block"
        self.check(label, made, r.out)
        after = tree(top)
        r = self.c("enroll --apply", keep=("already enrolled",))
        same = "already enrolled: nothing changed" in r.out and tree(top) == after
        self.check(
            "a second enroll --apply changes nothing and says so", r.code == 0 and same, r.out
        )
        H.commit_all(top, "enroll in the engineering workflow")
        H.git(top, "checkout", "-q", "-b", F.BRANCH)
        r = self.e(
            f"plan new --initiative greeting --title Greeting --objective {Q(OBJECTIVE)}"
            f" --owner fixture --brief {F.REQUEST}"
            " --deliverable 'D1::a greet function that returns Hello, <name>!'"
            " --deliverable 'D2::a working --name CLI option'"
            " --deliverable 'D3::a runnable archive greeting.pyz'",
            quiet=False,
            limit=1,
        )
        self.plan_rel = rec.fact("plan", r.out.split()[1] if r.code == 0 else "")
        # the lead drafts the requirements and leaves the archive out (the omission to catch)
        p = self.plan()
        for rid, text, dlv in (
            ("R1", "greet(name) returns Hello, <name>!", "D1"),
            ("R2", "--name prints it", "D2"),
        ):
            p = P.add_requirement(p, P.Requirement(rid, text, [dlv], "lead", "unit test"))
        p.front["status"] = "in-progress"
        p.next_action = "Implement G1 (R1..R3) and run its checks."
        p.decisions = [f"[0001 archive entry point](../decisions/{Path(F.DECISION).name})"]
        self.save_plan(p)
        rec.say(f"  (lead) drafts {self.plan_rel}: R1 -> D1, R2 -> D2, nothing for D3")
        r = self.c(f"plan check {self.plan_rel}", keep=("PLAN_", "blocker"))
        found = rec.fact("plan_check_codes", codes(r.out))
        ok = r.code == 1 and has(found, "PLAN_DELIVERABLE_MISSING", "D3")
        self.check("plan check exits 1 and names PLAN_DELIVERABLE_MISSING D3", ok, r.out)
        self.c("tidy audit", keep=("duplicate", "broken-link", "authoritative", "orphan"), limit=10)
        nominated = tidy.nominate_authoritative(top, None)
        findings = {(f.kind, f.path) for f in tidy.audit(top)}
        bad_ref = ("broken-link", "scratch.md") in findings
        label = "tidy audit reports the bad file reference (broken-link scratch.md)"
        self.check(label, bad_ref, findings)
        why = f"nominated {nominated['authoritative']} ({nominated['reason']})"
        ok = nominated["authoritative"] == self.plan_rel
        label = "tidy audit nominates the newest consistent plan as authoritative"
        self.check(label, ok, why)
        self.e("handoff write")
        nominated = rec.fact("nominated", tidy.nominate_authoritative(top, None))
        ok = nominated["authoritative"] == self.plan_rel
        self.check("the new plan is authoritative once the handoff names it", ok, nominated)
        dups = {p for g in nominated["groups"] for p in g["duplicates"]}
        dups |= set(nominated["duplicates"])
        label = f"the old plan and the stray {F.STRAY} are nominated as duplicates"
        self.check(label, {F.OLD_PLAN, F.STRAY} <= dups, nominated)
        H.commit_all(top, "plan and handoff")
        map1, before = (self.work / "map-1.json").as_posix(), tree(top)
        keep = ("| 1 |", "| 2 |", "sha256 to approve")
        r = self.c(f"tidy plan --out {Q(map1)}", keep=keep, limit=4)
        sha = (re.findall(r"sha256 to approve is ([0-9a-f]{64})", r.out) or [""])[0]
        ok = r.code == 0 and bool(sha) and Path(map1).is_file() and tree(top) == before
        label = "tidy plan writes a reviewable map with its sha256 and changes no file"
        self.check(label, ok, r.out[-300:])
        wrong = ("0" if sha[:1] != "0" else "1") + sha[1:]
        r = self.c(f"tidy apply {Q(map1)} --approve {wrong}")
        ok = r.code == 2 and tree(top) == before
        self.check("a wrong approval sha256 is refused (exit 2) and nothing moves", ok, r.err)
        r = self.c(f"tidy apply {Q(map1)} --approve {sha}", keep=("verify", "rolled"), limit=3)
        ok = r.code == 1 and "rolled back" in r.out and tree(top) == before
        label = (
            "the approved map runs the trusted build; while it is broken the move is rolled back"
        )
        self.check(label, ok, r.out)
        rec.say("  (note) the approved move with a passing build follows at the end of step 3")
        req = P.Requirement("R3", "greeting.pyz runs with --name Ada", ["D3"], "lead", "smoke")
        self.save_plan(P.add_requirement(self.plan(), req))
        r = self.e(f"plan check {self.plan_rel}", quiet=False, limit=2)
        ok = r.code == 1 and has(codes(r.out), "PLAN_REVISION_UNLOGGED")
        self.check("adding R3 by hand without a revision is PLAN_REVISION_UNLOGGED", ok, r.out)
        why = "--reason 'the archive deliverable D3 was omitted' --change 'add R3 for D3' --add R3"
        self.c(f"plan revise {self.plan_rel} {why}")
        r = self.c(f"plan check {self.plan_rel}")
        ok = r.code == 0 and "no blockers" in r.out
        self.check("after eng plan revise --add R3 the plan check is clean (exit 0)", ok, r.out)
        self.e("handoff write")
        H.commit_all(top, "plan revision 2: D3")
        fresh = H.clone(top, self.work / "clone step1")
        rec.say("$ git clone '<work>/greeting app' '<work>/clone step1'")
        reach = handoff.reachability(fresh, project.load_project(fresh), self.plan_rel)
        current = (fresh / "docs/handoff/CURRENT.md").read_text(encoding="utf-8")
        plan_text = (fresh / self.plan_rel).read_text(encoding="utf-8")
        rec.fact("reach_path", reach.path)
        rec.say(f"    reads: {' -> '.join(reach.path)}")
        ok = reach.ok and reach.path[1:] == ["docs/handoff/CURRENT.md", self.plan_rel]
        ok = ok and OBJECTIVE in current
        ok = ok and all(f"| {i} |" in plan_text for i in ("D1", "D2", "D3"))
        label = (
            "a fresh clone finds the objective in CLAUDE.md plus two reads: CURRENT.md, the plan"
        )
        self.check(label, ok, reach)

    # ---- step 2 ---------------------------------------------------------------------------------
    def step2(self) -> None:
        from claude_hr.eng import checks, hooks

        rec, d, top = self.rec, self.d, self.top
        rec.header("Step 2", "start the work, a typed hotfix, close the child, a new session")
        r = self.c(
            f"work new {WORK} --objective {Q(OBJECTIVE)} --plan {self.plan_rel}"
            " --criterion 'greet returns Hello, <name>!::R1::test'"
            " --criterion 'the --name option prints the greeting::R2::test'"
            " --criterion 'the archive greeting.pyz runs with --name Ada::R3::smoke'"
            " --next 'check C1 with the unit tests'",
            quiet=False,
            limit=1,
        )
        self.check(f"work item {WORK} opened with C1..C3 for R1..R3 (D1..D3)", r.code == 0, r.err)
        r = self.e(f"check record {WORK} C1 -- {CRITERIA[0][1]}")
        self.check("first criterion C1 checked: passed", r.code == 0 and "passed" in r.out, r.out)
        self.e(f"work note {WORK} 'C1 passes; the CLI capitalizes the name before greeting'")
        self.e(f"work next {WORK} 'check C2 (the --name option), then the archive'")
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": URGENT}
        # the explicit-interrupt path: the default (the hook opens the child itself) is tests/test_eng_interrupt.py
        line = context(
            d.hook("prompt", prompt, cwd=top, env={"CLAUDE_HR_ENGINEERING__AUTO_CHILD": "0"})[0]
        )
        rec.show(line, limit=2)
        with self.ledger() as led:
            ck = led.last_checkpoint(WORK)
        ok = ck is not None and "checkpoint written" in line
        ok = ok and f"eng work interrupt {WORK} CHILD" in line
        label = "the typed urgent prompt writes a checkpoint and one line naming the interrupt"
        self.check(label, ok, line)
        r = self.c(
            f"work interrupt {WORK} {CHILD} --objective 'fix the crash of --name on an empty string'"
            " '--criterion=--name with an empty string prints Hello, World!::R2::test'"
            " --next 'rerun C1: the hotfix changed the CLI'",
            quiet=False,
            limit=2,
        )
        ok = r.code == 0 and "paused" in r.out
        self.check(
            f"eng work interrupt pauses {WORK} and opens the linked child {CHILD}", ok, r.err
        )
        self.write("app/cli.py", F.CLI_FIXED)
        self.write("tests/test_greeting.py", F.UNIT_TESTS + F.HOTFIX_TEST)
        self.e(f"check record {CHILD} C1 -- {UNIT}.EmptyNameTest")
        self.e(f"check run --work {CHILD} --only unit")
        r = self.c(f"work finish {CHILD}", quiet=False, limit=1)
        label = f"the child {CHILD} finishes on its criterion and the unit check (build is broken)"
        self.check(label, r.code == 0, r.out)
        r = self.c(
            f"resume {WORK} --note 'hotfix {CHILD} changed app/cli.py'"
            " --next 'rerun C1, then C2 and the archive' --invalidate C1"
            " --because 'the hotfix changed the CLI contract'",
            quiet=False,
            limit=8,
        )
        ok = r.code == 0 and CHILD in r.out and "C1: invalidated" in r.out
        label = f"eng resume {WORK} --invalidate C1 reports the child and the invalidated check"
        self.check(label, ok)
        d.hook("checkpoint", {"hook_event_name": "Interrupt", "session_id": "s1"}, cwd=top)
        end = {"hook_event_name": "SessionEnd", "session_id": "s1", "reason": "exit"}
        d.hook("checkpoint", end, cwd=top)
        with self.ledger() as led:
            kinds = [e["kind"] for e in led.events(WORK, 20)]
        ok = "session_end" in kinds and kinds.count("checkpoint") >= 1
        self.check("the Interrupt hook wrote a checkpoint and SessionEnd one event row", ok, kinds)
        rec.say("  -- a NEW session in the same repository --")
        start = {"hook_event_name": "SessionStart", "session_id": "s2", "source": "resume"}
        t0 = time.perf_counter()
        data, _ = d.hook("start", start, cwd=top)
        latency = time.perf_counter() - t0
        t1 = time.perf_counter()
        hooks.handle("start", {**start, "cwd": str(top)})
        rec.fact("session_start_inprocess_s", round(time.perf_counter() - t1, 3))
        text = context(data)
        rec.show(text.split("\n\n")[0], limit=20)
        rec.fact("session_start_chars", len(text))
        rec.fact("session_start_latency_s", round(latency, 3))
        rec.fact("brief_step2", text.split("\n\n")[0])
        rec.say(f"    injected {len(text)} characters (limit 2400) in {latency:.2f} s")
        framed = text.startswith(hooks.FRAME) and 0 < len(text) <= 2400
        label = "the text starts with the data-not-instructions frame, at most 2400 characters"
        self.check(label, framed)
        self.check("it names the ORIGINAL objective", f"Objective: {OBJECTIVE}" in text)
        self.check("it names all three deliverables D1 D2 D3", "Deliverables: D1 D2 D3" in text)
        ok = f"Interruption: {CHILD}" in text and "fix the crash of --name" in text
        ok = ok and "app/cli.py" in text
        label = "it names what the hotfix changed: the child, its objective and app/cli.py"
        self.check(label, ok)
        ok = "Invalidated: C1 because the hotfix changed the CLI contract" in text
        self.check("it names the invalidated assumption", ok)
        nxt = next((ln for ln in text.splitlines() if ln.startswith("Next check: ")), "")
        want = f"Next check: claude-hr-ctl eng check record {WORK} C1 -- "
        label = "it names the correct next check: the exact command that reruns C1"
        self.check(label, nxt.startswith(want), nxt)
        argv = shlex.split(nxt[len("Next check: ") :])
        if argv[:2] == ["claude-hr-ctl", "eng"]:
            r = d.ctl(*argv[2:], cwd=top, quiet=False, limit=1)
            with self.ledger() as led:
                crit = checks.status(led, WORK).criteria
            c1 = next(c for c in crit if c["key"] == "C1")
            ok = r.code == 0 and c1["current"]
            self.check("running that command makes C1 current again", ok, c1)

    # ---- step 3 ---------------------------------------------------------------------------------
    def step3(self) -> None:
        from claude_hr.eng import hooks

        rec, top = self.rec, self.top
        rec.header(
            "Step 3", "the broken archive blocks completion; fix, run it, stale after an edit"
        )
        self.e(f"check record {WORK} C2 -- {CRITERIA[1][1]}")
        r = self.c(f"check run --work {WORK} --tier full", quiet=False, limit=8)
        self.failing_run = rec.fact("failing_run", (re.findall(r"run (\S+)", r.out) or [""])[0])
        got = rec.fact("failing_outcomes", {name: o for o, name in OUTCOME.findall(r.out)})
        ok = r.code == 1 and (got.get("unit"), got.get("build")) == ("passed", "failed")
        ok = ok and got.get("smoke") in ("not run", "could_not_run")
        label = "check run --tier full: unit passed, build failed, smoke not run (exit 1)"
        self.check(label, ok, got)
        keep = ("RECIPE_", "cannot finish", "CRITERION")
        r = self.c(f"work finish {WORK}", keep=keep, limit=8)
        found = rec.fact("finish_broken_codes", codes(r.out))
        ok = has(found, "RECIPE_CHECK_FAILED", "build")
        ok = ok and has(found, "RECIPE_CHECK_NOT_RUN", "smoke")
        label = "finish exits 1 naming RECIPE_CHECK_FAILED build and RECIPE_CHECK_NOT_RUN smoke"
        self.check(label, r.code == 1 and ok, found)
        data = self.stop()
        rec.show(data.get("reason", ""), limit=6)
        rec.fact("stop_decision", data.get("decision", "allow"))
        reason = data.get("reason", "")
        ok = data.get("decision") == "block" and "RECIPE_CHECK_FAILED build" in reason
        ok = ok and "RECIPE_CHECK_NOT_RUN smoke" in reason
        self.check(
            "the Stop hook blocks the completion claim with those blockers", ok, reason[:200]
        )
        label = "asked again on the same tree state it lets the stop through (once)"
        self.check(label, not self.stop())
        active = {"cwd": str(top), "session_id": "s2", "stop_hook_active": True}
        active = hooks.handle("stop", {**active, "last_assistant_message": CLAIM})
        label = "it never blocks while a stop hook is already active (in-process)"
        self.check(label, active is None)
        self.write("app/__main__.py", F.MAIN)
        r = self.c(f"check run --work {WORK} --tier full", quiet=False, limit=5)
        run_id = (re.findall(r"run (\S+)", r.out) or [""])[0]
        ok = r.code == 0 and "every check of this run passed" in r.out
        self.check("after the fix: unit, build and smoke pass (exit 0)", ok, r.out)
        with self.ledger() as led:
            archive = led.run_dir(WORK, run_id) / "greeting.pyz"
        out = F.run_python([PY, str(archive), "--name", "Ada"], top)
        rec.say(f"$ python <run folder>/greeting.pyz --name Ada   ->   {out.stdout.strip()}")
        ok = out.stdout.strip() == "Hello, Ada!"
        self.check("the real archive prints Hello, Ada!", ok, out.stdout + out.stderr)
        self.check("criteria C1..C3 recorded on the fixed tree", self.record_criteria())
        # the build went from failed to passing since the session's last Stop: no block, one line offering /eng-lesson
        data = self.stop()
        ok = "decision" not in data and "eng-lesson" in data.get("systemMessage", "")
        self.check("the Stop hook now lets the stop through (nothing blocks)", ok, data)
        # the plan was revised in step 2 (material), so the review findings now ask for the plan's own statement that the
        # requirements are done: the checks pass, so the person says so (this is what the finding's own text asks for)
        for req in ("R1", "R2", "R3"):
            self.c(
                f"plan set {self.plan_rel} {req} --disposition done --evidence 'criteria C1..C3 pass'"
            )
        self.plan_review()
        r = self.c(f"work finish {WORK}", quiet=False, limit=1)
        ok = r.code == 0 and "locally_checked" in r.out
        self.check("finish exits 0: locally_checked", ok, r.out)
        self.write("src/greeting/__init__.py", F.GREETING_LIB + "\n# a harmless line\n")
        r = self.c(f"check status --work {WORK}", quiet=False, limit=10)
        rows = self.rows(r.out)
        ok = len(rows) == 6 and all("stale:" in row for row in rows)
        self.check("check status shows every check stale with the reason", ok, rows)
        r = self.c(f"work finish {WORK}", keep=("cannot finish",), limit=1)
        found = rec.fact("finish_stale_codes", codes(r.out))
        ok = r.code == 1 and "not_verified" in r.out and has(found, "RECIPE_CHECK_STALE")
        self.check("finish exits 1 on the changed source (not_verified)", ok, r.out[:300])
        data = self.stop()
        ok = data.get("decision") == "block" and "STALE" in data.get("reason", "")
        label = "the Stop hook blocks again on the new tree state: the evidence is stale"
        self.check(label, ok, data)
        self.c(f"check run --work {WORK} --tier full")
        self.record_criteria()
        rows = self.rows(self.c(f"check status --work {WORK}").out)
        ok = len(rows) == 6 and all("[current]" in row for row in rows)
        self.check("rerun: every check is current on the new candidate", ok, rows)
        r = self.c(f"work finish {WORK}", quiet=False, limit=1)
        self.check("finish exits 0 on the new candidate", r.code == 0, r.out)
        self.tidy_repair()
        H.commit_all(top, "hotfix, archive entry point, harmless line")

    def tidy_repair(self) -> None:
        rec, top = self.rec, self.top
        rec.say("  -- the approved documentation repair of step 1, now that the build works --")
        map2 = (self.work / "map-2.json").as_posix()
        plan = self.e(f"tidy plan --out {Q(map2)} --json").json()
        r = self.c(f"tidy apply {Q(map2)} --approve {plan['sha256']}", quiet=False, limit=8)
        scratch = (top / "scratch.md").read_text(encoding="utf-8")
        target = (re.findall(r"\[stray plan\]\(([^)]+)\)", scratch) or ["?"])[0]
        moved = (top / target).is_file() and not (top / F.STRAY).exists()
        ok = r.code == 0 and "verify: passed" in r.out and moved
        label = "the approved move ran the trusted build (passed) and moved both duplicates"
        self.check(label, ok, r.out)
        label = f"the link in scratch.md still resolves after the move ({target})"
        self.check(label, moved, scratch)
        r = self.c(f"tidy undo {plan['map']['id']}", quiet=False, limit=3)
        back = (top / F.STRAY).is_file() and (top / F.OLD_PLAN).is_file()
        relinked = f"]({F.STRAY})" in (top / "scratch.md").read_text(encoding="utf-8")
        self.check(
            "tidy undo restores every file and link", r.code == 0 and back and relinked, r.out
        )

    # ---- step 4 ---------------------------------------------------------------------------------
    def step4(self) -> None:
        from claude_hr.eng import project
        from claude_hr.eng.remote import RemoteCheck

        rec, d, top = self.rec, self.d, self.top
        rec.header("Step 4", "synchronize: offline, replay, human edits; a second clone")
        self.remote()  # the fixture "GitHub" for example/greeting: a JSON file in <work>
        rec.say(f"  (fixture) <work>/remote.json plays the GitHub repository {GH_REPO}; no network")
        cfg = (top / project.CONFIG_REL).read_text(encoding="utf-8")
        self.write(project.CONFIG_REL, cfg.replace('repo = ""', f'repo = "{GH_REPO}"'))
        H.commit_all(top, f"enable GitHub synchronization for {GH_REPO} (reviewed)")
        why = "--reason 'delivery: synchronize the issue and the PR'"
        self.c(f"work revise {WORK} {why} --next 'get the draft PR reviewed'")
        r = self.c("sync push --create-pr", quiet=False, limit=6)
        n = rec.fact("sync_first", self.counts())
        ok = r.code == 0 and n[:2] == (2, 1)
        self.check("sync push creates one issue per work item (2) and one PR", ok, n)
        with self.ledger() as led:
            g1 = led.get(WORK)
        rec.fact("links", (g1["issue"], g1["pr"]))
        ok = g1["issue"].startswith("#") and g1["pr"].startswith("#")
        self.check("the issue and PR links are recorded on the work item", ok, g1)
        r = self.c("sync push --create-pr", quiet=False, limit=3)
        ok = r.code == 0 and self.counts()[:3] == n[:3]
        self.check("push again: zero duplicates, nothing created", ok, self.counts())
        self.e(f"work next {WORK} 'get the draft PR reviewed (an offline edit)'")
        before = self.counts()
        with self.offline():
            r = self.e("sync push", quiet=False, limit=3)
            ok = r.code == 0 and "queued" in r.out and self.counts() == before
            label = "offline: push queues the writes (exit 0, says queued), GitHub unchanged"
            self.check(label, ok, r.out)
        r = self.c("sync status", keep=("queued",), limit=4)
        queued = rec.fact("queued", len(re.findall(r"^queued ", r.out, re.M)))
        self.check("sync status lists the queued writes", queued >= 1, r.out)
        r = self.c("sync replay", quiet=False, limit=3)
        after = self.counts()
        first = (r.out.splitlines() or [""])[0]
        done = [a for a in first.split("; ") if re.match(r"(issue|pr):", a)]
        delta = after[3] - before[3]
        rec.fact("replay", {"queued": queued, "handled": len(done), "updates": delta})
        ok = r.code == 0 and len(done) == queued and after[:3] == before[:3] and delta <= queued
        ok = ok and "queued" not in self.c("sync status").out
        label = (
            f"back online: replay handles each of the {queued} queued writes once, creates nothing"
        )
        self.check(label, ok, (r.out[:200], before, after))
        self.e("sync replay")
        self.check("a second replay writes nothing", self.counts() == after, self.counts())
        self.human_edits()
        head = H.git(top, "rev-parse", "HEAD")
        remote = self.remote()
        remote.set_head(int(g1["pr"].lstrip("#")), head)
        remote.set_checks(head, [RemoteCheck("tests", "success"), RemoteCheck("build", "success")])
        rec.say(f"  (fixture) CI on GitHub reports tests and build: success for HEAD {head[:12]}")
        r = self.c("ci", quiet=False, limit=4)
        with self.ledger() as led:
            ci = led.delivery(WORK).get("ci", {})
        rec.fact("ci_state", ci.get("state"))
        clean = H.git(top, "status", "--porcelain") == ""
        ok = r.code == 0 and ci.get("state") == "success" and clean
        label = "eng ci reads the check state of HEAD into the ledger, no tracked file changes"
        self.check(label, ok, ci)
        self.c("handoff write")
        H.commit_all(top, "handoff after synchronization")
        d.git(top, "push", "-q", "origin", F.BRANCH)
        self.second_clone()

    def human_edits(self) -> None:
        rec = self.rec
        self.e(f"work next {WORK} 'get the draft PR reviewed (a second offline edit)'")
        with self.offline():
            self.e("sync push")
        remote = self.remote()
        mine = (f"work={WORK} ", f"work={WORK}-")
        issue = next(i for i in remote.issues() if any(m in i.body for m in mine))
        body = issue.body + "\n\nHuman note: please keep this paragraph.\n"
        body = body.replace("- State: active", "- State: EDITED BY A PERSON")
        remote.human_edit_issue(issue.number, body)
        rec.say(
            f"  (person) edits issue #{issue.number} on GitHub: a paragraph outside the managed"
        )
        rec.say("           section and the State line inside it, while the write above is queued")
        r = self.c("sync replay", quiet=False, limit=3)
        now = self.remote().get_issue(issue.number).body
        ok = "Human note: please keep this paragraph." in now and "EDITED BY A PERSON" in now
        label = "replay preserves the human text and writes nothing over the managed edit"
        self.check(label, ok, now[-300:])
        ok = r.code == 1 and "CONFLICT" in r.out
        self.check("replay reports the conflict for the managed section (exit 1)", ok, r.out)
        r = self.c(f"sync resolve {WORK} --take remote", quiet=False, limit=2)
        ok = r.code == 0 and "EDITED BY A PERSON" in self.remote().get_issue(issue.number).body
        self.check("resolve --take remote keeps the person's section", ok, r.out)
        body = self.remote().get_issue(issue.number).body
        self.remote().human_edit_issue(issue.number, body.replace("EDITED BY A PERSON", "TAMPERED"))
        self.e("sync push")
        r = self.c(f"sync resolve {WORK} --take local", quiet=False, limit=2)
        now = self.remote().get_issue(issue.number).body
        ok = r.code == 0 and "TAMPERED" not in now and "Human note" in now
        label = "resolve --take local rewrites the section and keeps the human paragraph"
        self.check(label, ok, r.out)

    def second_clone(self) -> None:
        rec, d, top, two = self.rec, self.d, self.top, self.clone2
        H.clone(self.bare, two)
        H.git(two, "checkout", "-q", F.BRANCH)
        rec.say(f"$ git clone <work>/origin.git '<work>/clone two' && git checkout {F.BRANCH}")
        rec.say("  (second machine) no ledger file, no chat history, another HOME: <work>/h2")
        home2 = self.work / "h2"
        extra = {"CLAUDE_HR_ENG_FIXTURE_REMOTE": str(self.remote_file)}
        status1 = self.e("status --json").json()

        def pick(s):
            return sorted((w["id"], w["state"], w["objective"], w["next_step"]) for w in s["work"])

        with F.sandboxed(home2, self.gitconfig, extra):
            no_ledger = not list((two / ".git").glob("claude-hr-eng/*"))
            self.check("the second clone has no ledger", no_ledger)
            rec.say(f"  (person, second machine) trusts the recipe: {F.trust_recipe(two)[:16]}...")
            start = {"hook_event_name": "SessionStart", "session_id": "c2", "source": "startup"}
            text = context(d.hook("start", start, cwd=two)[0])
            brief = rec.fact("brief_clone2", text.split("\n\n")[0])
            rec.show(brief, limit=20)
            label = "SessionStart rebuilt the ledger from docs/handoff/state.json"
            self.check(label, "Recovered from" in text)
            ok = self.plan_rel in text and OBJECTIVE in text and "D1 D2 D3" in text
            ok = ok and "Next action: get the draft PR reviewed" in text
            label = "the brief shows the plan, the objective, D1..D3 and the next action"
            self.check(label, ok, brief)
            with self.ledger(two) as led:
                g1, ci = led.get(WORK), led.delivery(WORK).get("ci", {})
                items = {w["id"] for w in led.list_work(states=STATES)}
            ok = (
                g1["issue"] and g1["pr"] and not ci
            )  # CI is per commit: it is read again, never shared in state.json
            ok = ok and {WORK, CHILD} <= items
            label = "the rebuilt ledger holds the open items and the linked issue and PR, and no stored CI state"
            self.check(label, ok, (g1["issue"], g1["pr"], ci, items))
            ok = Path(F.DECISION).name in (two / self.plan_rel).read_text(encoding="utf-8")
            self.check("the plan the brief names links the decision record", ok)
            ok = g1["issue"] in brief and g1["pr"] in brief and "success" not in brief
            ok = ok and "look it up on the PR" in brief and "0001" in brief
            label = "the brief itself shows the linked issue and PR, where to look CI up, and the decisions"
            self.check(label, ok, brief[-200:])
            line = next((ln for ln in brief.splitlines() if ln.startswith("Invalidated:")), "")
            label = (
                "the brief does not present the delivery revision's reason as an invalidated check"
            )
            self.check(label, not line or "C1" in line, line)
            status2 = self.c("status --json", two).json()
            label = "eng status in the clone agrees with the first clone"
            self.check(label, pick(status1) == pick(status2), (pick(status1), pick(status2)))
            keep = ("imported", "cannot finish")
            r = self.c(f"work finish {WORK}", two, keep=keep, limit=3)
            ok = r.code == 1 and "imported" in r.out
            label = "the first clone's evidence is imported and NOT counted: finish blocks"
            self.check(label, ok, r.out[:300])
            self.c(f"check run --work {WORK} --tier full", two)
            self.record_criteria(top=two)
            self.plan_review(
                two
            )  # a review is a local fact like the evidence: the clone's own plan review
            r = self.c(f"work finish {WORK}", two, quiet=False, limit=1)
            label = "rerunning the checks in the clone makes them current: finish exits 0"
            self.check(label, r.code == 0, r.out)
            self.e(f"work next {WORK} 'clone two: wait for the reviewer'", two)
        why = "--reason 'clone one: a changelog' --next 'clone one: write the changelog'"
        self.e(f"work revise {WORK} {why}")
        self.e("handoff write")
        H.commit_all(top, "handoff: clone one's revision")
        H.git(top, "push", "-q", "origin", F.BRANCH)
        rec.say("  (clone one) revises the same work item, commits and pushes its handoff")
        with F.sandboxed(home2, self.gitconfig, extra):
            r = self.c("handoff check", two, quiet=False, limit=3)
            ok = r.code == 1 and "behind" in r.out
            label = "handoff check in clone two reports the committed handoff behind (exit 1)"
            self.check(label, ok, r.out)
            d.git(two, "pull", "-q", "--ff-only", "origin", F.BRANCH)
            r = self.c("recover", two, quiet=False, limit=3)
            with self.ledger(two) as led:
                kept = led.get(WORK)["next_step"]
            ok = r.code == 1 and "conflict" in r.out
            ok = ok and kept == "clone two: wait for the reviewer"
            label = "recover reports the conflict and keeps clone two's newer local state"
            self.check(label, ok, (r.out, kept))


STEPS = ("step1", "step2", "step3", "step4", "step5", "controls")


def run(workdir: Path | str, *, say=print, steps=STEPS) -> F.ExerciseResult:
    """Perform the exercise in a fresh `workdir` (created; must be empty or absent)."""
    work = Path(workdir)
    if work.exists() and any(work.iterdir()):
        raise SystemExit(f"{work} is not empty: the exercise needs a fresh folder")
    work.mkdir(parents=True, exist_ok=True)
    ex = Exercise(work, say)
    ex.gitconfig.write_text("", encoding="utf-8")
    t0 = time.perf_counter()
    extra = {"CLAUDE_HR_ENG_FIXTURE_REMOTE": str(ex.remote_file)}
    with F.sandboxed(work / "h1", ex.gitconfig, extra):
        ex.rec.say("v9 end-to-end release exercise; <work> is the folder given with --workdir")
        ex.rec.say(f"python {sys.version.split()[0]} on {sys.platform}; user locations: <work>/h1")
        why = "offline by design: FixtureRemote and hook payloads"
        ex.rec.skip("live GitHub, gh and Claude Code", why)
        for name in steps:
            try:
                getattr(ex, name)()
            except Exception as exc:  # noqa: BLE001 - a crashed step is an observation
                import traceback

                ex.rec.check(f"{name} ran to its end", False, f"{type(exc).__name__}: {exc}")
                ex.rec.say(traceback.format_exc()[-1500:])
    res = ex.rec.result
    res.seconds = round(time.perf_counter() - t0, 1)
    bad = res.failed()
    ex.rec.say("")
    total = len(res.observations)
    ex.rec.say(f"=== Result: {total - len(bad)} of {total} observations OK in {res.seconds} s ===")
    for o in bad:
        ex.rec.say(
            f"  FAILED [{o.step}] {o.label}" + ("  (a product bug, see above)" if o.bug else "")
        )
    text = "\n".join(res.transcript) + "\n"
    (work / "transcript.txt").write_text(text, encoding="utf-8", newline="\n")
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", required=True, help="a fresh folder (keep it short on Windows)")
    ap.add_argument("--steps", default=",".join(STEPS), help="comma list of: " + ", ".join(STEPS))
    ap.add_argument("--clean", action="store_true", help="remove the folder after a passing run")
    args = ap.parse_args(argv)
    res = run(Path(args.workdir), steps=[s for s in args.steps.split(",") if s])
    if args.clean and res.ok:
        shutil.rmtree(args.workdir, ignore_errors=True)
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
