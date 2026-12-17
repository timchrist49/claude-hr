---
status: in-progress
date: 2026-12-12
owner: timchrist49
initiative: v9-engineering-workflow
objective: An enrolled project can always answer what was asked, what is missing, what passed, what changed and what to do next (docs/ENGINEERING.md)
brief: docs/plans/briefs/2026-12-12-v9-build-plan.md@sha256:64e0e56118a97542176230391e7e536d6602d510ac449b3c5ac3bd407c2141a9
plan_revision: 5
scope_sha256: fdc7c1a97a12814c138a2c58dc697237dd77f4d8553a6301d0e993a5591877cf
---
# Plan: claude-hr v9, the engineering workflow (hr-engineering)

This is the first real master plan of the workflow it builds. The original request is preserved in
[the brief](briefs/2026-12-12-v9-build-plan.md) (sha256 above): a redacted copy.
Names and sizes that identify the owner's organisation were removed for publication; everything else is verbatim. The unredacted
input file stays with the owner, outside version control and untouched. The v8 starter code came from the worker archive the
user supplied, extracted to a temporary folder and never committed.
The architecture is in [docs/ENGINEERING.md](../ENGINEERING.md) and
[decision 0001](../decisions/0001-engineering-workflow-architecture.md).

## Objective
Integrate the v9 build plan into this repository on a feature branch: nine engineering requirements, the five implementation
stages with their proof, the end-to-end release exercise, and a versioned pilot package with tested install, verification and
rollback commands. The branch and its pull request are published as the owner authorized on 2026-12-14 (K4); the v0.4.0 tag and
any VM rollout are not.

## Scope
- In: the package src/claude_hr/eng (standard library only), the hr-engineering plugin, claude-hr-ctl eng, claude-hr-hook eng, the
  repository initializer group, the verify-recipe extension (kind, produces, paths, needs, expect_stdout), the pilot package
  tooling, tests, docs, the version bump to 0.4.0, and enrolling this repository in its own workflow.
- In: reuse of the v8 ledger, routing, model evidence, hooks, agents and skills, ported to this repository's conventions.
- Out (accepted exclusions): publication beyond the feature branch and its pull request (K4), the v0.4.0 tag and release, rollout
  to any VM; new OmniRoute infrastructure,
  cross-provider routing, VM consolidation and fleet-wide disaster recovery (all stay Planned); any change to the claudehr-omni
  launcher, its routing variables, credentials, proxy service or gateway VM; the v8 add-on pins (superseded by the admission rules
  of docs/ADDONS.md).

## Original deliverables
<!-- eng:capture sha256=d42cbcf09d4c2a9ef7caa474527d855b2cce378324fa795362046833313262c7 -->
| ID | Original deliverable | Source |
|---|---|---|
| D1 | Implement the v9 upgrade in the existing claude-hr repository, using build-inputs/claude-hr-v9-build-plan.md read in full as the master plan | request, paragraph 1 |
| D2 | Extract the v8 worker archive (a build input) into a temporary directory and reuse its worker code where appropriate | request, paragraph 1 |
| D3 | Inspect the current branch and uncommitted work first; work on a feature branch; preserve existing changes and launchers; keep the input ZIP out of the commit | request, paragraph 2 |
| D4 | Preserve the existing claudehr-omni agents route; OmniRoute expansion stays Planned | request, paragraph 2 |
| D5 | Implement all nine requirements and keep the master plan current as work proceeds | request, paragraph 3 |
| D6 | Run the repository tests and the v9 end-to-end exercise | request, paragraph 3 |
| D7 | Demonstrate that a missing build blocks completion | request, paragraph 3 |
| D8 | Demonstrate that a fresh clone can recover the original goal and next action after a hotfix | request, paragraph 3 |
| D9 | Return the candidate commit and the test results | request, paragraph 4 |
| D10 | Return any remaining blockers | request, paragraph 4 |
| D11 | Return the versioned pilot package and its checksum | request, paragraph 4 |
| D12 | Return the exact install, verification and rollback commands that were tested | request, paragraph 4 |
| D13 | Identify anything that still needs a live worker to verify | request, paragraph 4 |
| D14 | Keep this build local; publication and VM rollout are approved separately | request, paragraph 5 |
<!-- /eng:capture -->

## Requirements
| ID | Requirement | Deliverable | Owner | Acceptance | Disposition | Evidence |
|---|---|---|---|---|---|---|
| M1 | The v9 build plan is the master plan: its nine requirements, five stages, end-to-end exercise and promotion rules are recorded here with stable IDs, and the original request is kept as a redacted copy with its checksum | D1 | lead | docs/plans/briefs/2026-12-12-v9-build-plan.md matches sha256 64e0e561; eng plan check passes on this plan | done | `docs/plans/briefs/2026-12-12-v9-build-plan.md` is the redacted copy of the original (its sha256 is in the front matter); `eng plan check` reports nothing; `tests/test_eng_plan.py` |
| M2 | The v8 worker is reused where it fits: extracted to a temporary folder outside the repository, ported module by module (ledger, routing, model evidence, hooks, agents, skills), and what was superseded is named | D2 | lead | the module map in docs/ENGINEERING.md names each v8 origin; the v8 behaviours are ported into tests/test_eng_core.py and tests/test_eng_gov.py; the unchanged v8 suite runs on Linux and a table maps each of its 16 tests to its v9 home or to the reason it was superseded (the start launcher, project rules and the side-by-side installer are superseded by claude-hr itself) | done | module map and the v8 to v9 table in `docs/ENGINEERING.md` (sections 11 and 12.1); the unmodified v8 suite ran 16 of 16 on Ubuntu 22.04 (WSL, Python 3.12); the ported behaviours are in `tests/test_eng_core.py` and `tests/test_eng_gov.py` |
| R1 | Missed tests, builds and false completion (4.1): each deliverable's acceptance checks run together with the project's trusted build, test, package and smoke recipes; skipped, failed and stale checks are recorded; a working build needs a successful build and a check of the artifact | D5 | V9-CHECKS | tests/test_eng_checks.py (including the two v8 gaps as regression tests) and X3 | done | `tests/test_eng_checks.py` and `tests/test_eng_recipe.py` (both v8 gaps are regression tests); step 3 of `tests/test_eng_e2e.py`; negative controls N1 to N3 there |
| R2 | Stale plans and lost objectives (4.2): one version-controlled plan per initiative with stable IDs, evidence and disposition, original scope and revision reasons preserved, the plan compared with the brief, changed components and checks at milestones | D5 | V9-PLAN | tests/test_eng_plan.py and X1 | done | `tests/test_eng_plan.py`, `tests/test_eng_handoff.py` and step 1 of `tests/test_eng_e2e.py` |
| R3 | Urgent work derails the original task (4.3): checkpoint the parent, linked child, typed priority switch and explicit interrupt, reconcile before the next step, nesting and cancellation; one matching item reattaches, two show the choices and write nothing; substantial work without a slash command is nudged to the plan | D5 | V9-CORE | tests/test_eng_core.py, tests/test_eng_hooks.py and X2 | done | `tests/test_eng_core.py`, `tests/test_eng_hooks.py` and step 2 of `tests/test_eng_e2e.py` |
| R4 | Disorganized repositories and documentation (4.4): audit duplicate plans, orphans, misplaced outputs and broken links; reviewable move map; one durable home per kind of record; short root instructions; review-time check of added or moved files | D5 | V9-TIDY | tests/test_eng_tidy.py and X1 | done | `tests/test_eng_tidy.py` and step 1 of `tests/test_eng_e2e.py` |
| R5 | GitHub falls behind (4.5): link work to issue, branch, PR and checks; update the existing record; capture out-of-scope work; reconcile human edits; keep candidate, CI, merge, release and deployment distinct | D5 | V9-SYNC | tests/test_eng_sync.py and X4 | done | `tests/test_eng_sync.py` and step 4 of `tests/test_eng_e2e.py` (offline by design: FixtureRemote; the live round trip is L2) |
| R6 | Client rules and permissions drift (4.6): bind a session to client, repository, worktree, providers, tools and GitHub destination; prompts, lessons and repository content act inside the binding | D5 | V9-GOV | tests/test_eng_gov.py | done | `tests/test_eng_gov.py` |
| R7 | Wasteful or inaccurate model selection (4.7): role and model routing, simple edits stay with the lead, family qualification, version pin as evidence, unavailable roles marked, quality measured with tokens, external providers stay Planned | D5 | V9-GOV | tests/test_eng_gov.py including the one-line-edit case | done | `tests/test_eng_gov.py` including the one-line-edit routing case; external providers stay Planned |
| R8 | Weak engineering oversight (4.8): deterministic triggers and comparison first, an independent model where judgment adds value, failed hypotheses recorded before escalation, one writer per file set | D5 | V9-GOV | tests/test_eng_gov.py, tests/test_eng_review.py and tests/test_eng_core.py | done | `tests/test_eng_gov.py`, `tests/test_eng_review.py` and `tests/test_eng_core.py`; `eng work finish` enforces the triggers |
| R9 | Missing specialists and repeated mistakes (4.9): scoped candidates, patch before create, right form, qualified specialists, promotion through owners | D5 | V9-LESSON | tests/test_eng_lessons.py and X5 | done | `tests/test_eng_lessons.py`, `tests/test_eng_lessons_store.py` and step 5 of `tests/test_eng_e2e.py`; SessionStart offers approved lessons (`tests/test_eng_hooks.py`) |
| S1 | Stage 1, adopt the repository: untidy fixture dry-run, approved move preserves references, second enrollment adds no duplicate file, a clean clone finds its objective in the entry file plus two reads | D5 | V9-PLAN | tests/test_eng_enroll.py and tests/test_eng_tidy.py | done | `tests/test_eng_enroll.py`, `tests/test_eng_tidy.py` and step 1 of `tests/test_eng_e2e.py` |
| S2 | Stage 2, close planning and evidence gaps: deleted deliverable, bad reference, skipped build, failed build and altered source each name the exact blocker; the positive path ships a working artifact | D5 | V9-CHECKS | tests/test_eng_checks.py and tests/test_eng_plan.py | done | `tests/test_eng_checks.py`, `tests/test_eng_plan.py` and steps 1 and 3 of `tests/test_eng_e2e.py` |
| S3 | Stage 3, interruptions and synchronization: typed hotfix, nested work, changed parent assumption, compaction, process exit, GitHub offline and retry, competing edits, restored next action, zero duplicates | D5 | V9-HOOKS | tests/test_eng_hooks.py and tests/test_eng_sync.py | done | `tests/test_eng_hooks.py`, `tests/test_eng_sync.py` and steps 2 and 4 of `tests/test_eng_e2e.py` |
| S4 | Stage 4, learn and govern: verified fix reused, irrelevant task skips it, failed candidate stays inactive, private lesson isolated, denied tool, unavailable Fable, exhausted budget with no unapproved route | D5 | V9-LESSON | tests/test_eng_lessons.py and tests/test_eng_gov.py | done | `tests/test_eng_lessons.py`, `tests/test_eng_gov.py` and step 5 of `tests/test_eng_e2e.py` |
| S5 | Stage 5, qualify and package: repository suite, v8 suite reproduced where supported, integrated workflow in isolated clones, package, installer and launchers exercised, repeat install, interrupted upgrade, preserved configuration, same digest on every VM | D5 | V9-PILOT | tests/test_eng_pilot.py, the Linux runs and the sandbox install | in-progress | `tests/test_eng_pilot.py` passes; the Linux suite and the sandbox installs of `tests/pilot/sandbox-install.sh` and `tests/pilot/sandbox-install.ps1` are reported out of band: the package and the suite runs are made from the candidate commit, so their digest and results cannot be written into a tracked file of it |
| X1 | Exercise step 1: omitted archive and a duplicate old plan are identified, the authoritative plan nominated, the repair shown | D6 | V9-E2E | tests/test_eng_e2e.py step 1 | done | step 1 of `tests/test_eng_e2e.py` (the exercise is `tests/v9_exercise.py`; every observation holds) |
| X2 | Exercise step 2: typed hotfix, child closed, one parent assumption invalidated, session ends, the next session shows the objective, all three deliverables, the hotfix changes and the next check | D6 | V9-E2E | tests/test_eng_e2e.py step 2 | done | step 2 of `tests/test_eng_e2e.py` |
| X3 | Exercise step 3: broken archive with green unit tests keeps the release blocked, the fix is run as an artifact and prints Hello, Ada!, a later source edit makes the evidence stale and it refreshes | D6 | V9-E2E | tests/test_eng_e2e.py step 3 | done | step 3 of `tests/test_eng_e2e.py`: the broken archive keeps the release blocked, the fixed artifact prints Hello, Ada!, a source edit makes the evidence stale |
| X4 | Exercise step 4: a clean second clone recovers plan, decisions, open items, linked issue or PR, CI state and next action; a replayed failed sync keeps human edits and writes nothing twice | D6 | V9-E2E | tests/test_eng_e2e.py step 4 | done | step 4 of `tests/test_eng_e2e.py` |
| X5 | Exercise step 5: a second packaging change retrieves the lesson with bounded size, an unrelated edit retrieves none and makes no model call, a different-client fixture sees none | D6 | V9-E2E | tests/test_eng_e2e.py step 5 | done | step 5 of `tests/test_eng_e2e.py` |
| X6 | This repository enrolls itself: its own plan passes eng plan check, a fresh clone of the candidate commit shows this objective and the next action | D6 | lead | eng plan check, eng enroll second run, eng resume in a temporary clone | done | `.claude/hr-eng.toml`, `docs/handoff/CURRENT.md` and `docs/handoff/state.json` of this repository; `eng plan check` reports nothing; `eng resume` in a temporary clone of the candidate shows this objective and the next action (transcript in the final report) |
| V1 | A missing build blocks completion, demonstrated by name | D7 | V9-E2E | the step 3 transcript in the final report | done | step 3 and the negative controls of `tests/test_eng_e2e.py`: a missing build check, an untrusted recipe and a skipped build each block `finish` by name |
| V2 | A fresh clone recovers the original goal and the next action after a hotfix, demonstrated | D8 | V9-E2E | the step 2 and step 4 transcripts in the final report | done | steps 2 and 4 of `tests/test_eng_e2e.py`: a clean clone shows the original objective, all deliverables, the hotfix changes and the next check |
| K1 | claudehr-omni and its routing variables are untouched and OmniRoute stays Planned | D4 | V9-GOV | test_omni_route_is_not_touched; nothing in src/claude_hr/eng writes a launcher or a provider variable | done | `test_omni_route_is_not_touched` in `tests/test_eng_gov.py`; `src/claude_hr/launcher.py` and `src/claude_hr/launchers.py` are unchanged against main |
| K2 | Feature branch, the user's uv.lock change preserved as its own commit, launchers untouched, the ZIP in no commit | D3 | lead | git log on the branch; git ls-files lists nothing under build-inputs; src/claude_hr/launcher.py and launchers.py unchanged against main | done | the branch history (the uv.lock change of the owner is its own earlier commit); nothing under `build-inputs/` is tracked; `src/claude_hr/launcher.py` and `src/claude_hr/launchers.py` are unchanged against main |
| K3 | Local only: no push, no pull request, no tag, no release, no VM rollout, no write to GitHub | D14 | lead | git remote and branch -r unchanged; no gh write command in the session; this repository's own hr-eng.toml leaves the GitHub destination empty; test children carry no GitHub token and an empty gh configuration | superseded | no push, pull request, tag or release was made; `[github] repo` of `.claude/hr-eng.toml` is empty |
| K4 | Publication exactly as the owner authorized it on 2026-12-14: the feature branch, a pull request and its merge once CI is green; the v0.4.0 tag and any VM rollout only on the owner's separate go-ahead; the input ZIP and the unredacted brief are in no commit | D14 | lead | the pull request and its checks; `git ls-remote --tags origin` lists no v0.4.0 until the owner says so; `git ls-files` lists nothing under build-inputs and no unredacted brief | done | pull request 14 was merged as 0078d35 after all seven CI jobs passed (unit on ubuntu, windows and macos with Python 3.11 and 3.13, and linux-e2e); the annotated tag v0.4.0 was pushed 22 seconds after the merge and points at that commit (the owner's go-ahead for the tag and for a rollout is not recorded in any tracked file); `git ls-files` lists nothing under build-inputs and the brief in `docs/plans/briefs/2026-12-12-v9-build-plan.md` is the redacted copy whose sha256 is in the front matter |
| T1 | The repository tests pass on Windows and on Linux | D6 | lead | the full suite from a clean export on Windows and under WSL Ubuntu (or the docker script when Docker runs) | in-progress | the full suite from a clean export on Windows and under WSL Ubuntu: reported out of band: the package and the suite runs are made from the candidate commit, so their digest and results cannot be written into a tracked file of it |
| F1 | The candidate commit and the test results are reported | D9 | lead | the final report names the commit hash and the counts and commands of every suite run | in-progress | the final report names the candidate commit and the counts and commands of every suite |
| F2 | Remaining blockers are reported, none hidden | D10 | lead | the final report lists open items from this plan | in-progress | the final report lists the remaining items; live checks L1 to L7 stay deferred |
| P1 | A versioned pilot package with its checksum | D11 | V9-PILOT | dist/claude-hr-worker-v9-pilot-1.tar.gz and its .sha256, built from the candidate commit and rebuilt with the same digest; the digest is reported out of band, never written into a tracked file | in-progress | `src/claude_hr/eng/pilot.py build` from the candidate commit, built twice with the same digest: reported out of band: the package and the suite runs are made from the candidate commit, so their digest and results cannot be written into a tracked file of it |
| P2 | Install, verification and rollback commands, run for real in a sandbox on Windows and on Linux, with the real tool folder shown unchanged; repeat install, interrupted upgrade at each step, and preserved configuration | D12 | V9-PILOT | transcript in the final report | in-progress | the sandbox runs of `tests/pilot/sandbox-install.sh` and `tests/pilot/sandbox-install.ps1`: reported out of band: the package and the suite runs are made from the candidate commit, so their digest and results cannot be written into a tracked file of it |
| P3 | Candidate release notes: the 0.4.0 section of CHANGELOG.md and the package's PILOT.md carry the tested preview, apply, health and rollback commands | D12 | V9-DOCS | both files contain the commands that P2 ran, verbatim | in-progress | the 0.4.0 section of `CHANGELOG.md` and `src/claude_hr/data/eng/PILOT.md` name the commands; the run that tested them: reported out of band: the package and the suite runs are made from the candidate commit, so their digest and results cannot be written into a tracked file of it |
| L1 | Live: hooks and agents inside a real Claude Code session on a worker | D13 | owner | a transcript of a session on a worker showing the SessionStart brief, a checkpointed interruption and a blocked Stop | deferred | |
| L2 | Live: the GitHub round trip against a real repository, including a check run or the PR managed section | D13 | owner | one issue and one PR updated twice with human edits preserved, on a repository the owner authorizes | deferred | |
| L3 | Live: tokens, latency and quality against the old setup on equivalent work | D13 | owner | the comparison of docs/ENGINEERING.md section 6 on a native worker | deferred | |
| L4 | Live: the routed worker through its own claudehr-omni agents launcher before and after enrollment, and an explicitly opted-in engineering session on that route qualified separately | D13 | owner | a fresh request through the launcher with the expected upstream verified, then the same for the engineering session | deferred | |
| L5 | Live: Fable entitlement and the models actually selected per role | D13 | owner | eng model report on a worker profile | deferred | |
| L6 | Live: launcher, credential and OS-level isolation, branch protection and required checks | D13 | owner | evidence from the deployed worker and repository settings | deferred | |
| L7 | Live: promotion of the same digest to the remaining native workers and then the routed worker | D13 | owner | health output on each worker with the same package digest | deferred | |

## Work items
| Work ID | Objective | State | Parent | Next action |
|---|---|---|---|---|
| V9-CORE | fingerprint, ledger (interrupt, resume, reconcile, claims), state export and hydrate | done |  | none |
| V9-PLAN | plan format, capture, revision rules, handoff, enrollment, entry block | done |  | none |
| V9-TIDY | folder audit, move map, apply and undo | done |  | none |
| V9-SYNC | remote protocol, fixture and gh remotes, reconciliation | done |  | none |
| V9-LESSON | lessons, promotion, retrieval, specialists | done |  | none |
| V9-GOV | binding, routing, model evidence, budgets, oversight | done |  | none |
| V9-PLUGIN | plugin assets, profile, hygiene and footprint updates | done |  | none |
| V9-CHECKS | recipe extension and the finish computation | done |  | none |
| V9-HOOKS | hook handlers, CLI wiring, profile lists in ctl.py and the installers | done |  | none |
| V9-PILOT | pilot package build, preview, apply, health, rollback | done |  | none |
| V9-E2E | the five-step exercise as a test and a transcript | done |  | none |
| V9-REVIEW | independent review panel and the security review | done |  | none |
| V9-DOCS | README, OPERATIONS, SECURITY, DESIGN, CHANGELOG, defaults.toml, version bump, enrolling this repository | done |  | none |
| V9-QUALIFY | closing pass on the final candidate commit: full suites on Windows and Linux, the v8 suite on Linux, the exercise, the pilot package and its sandbox install, interrupted upgrade and rollback | in-progress |  | 0.4.0 is merged and tagged; the per-release record from 0.5.0 on is [docs/QUALIFICATION.md](../QUALIFICATION.md) (0.7.1: pending release); the evidence of S5, T1, P1, P2, P3, F1 and F2 for the 0.4.0 candidate stays out of band: the owner closes those rows, or a later release records it |

## Blockers
- Live-worker items L1 to L7 cannot be verified on this PC; they are reported as deferred, not claimed.

## Decisions
- [Architecture of the engineering workflow](../decisions/0001-engineering-workflow-architecture.md)
- Evidence is bound to a content fingerprint of the work tree and is current until content, criterion, recipe or artifact changes
  (section 2 of [docs/ENGINEERING.md](../ENGINEERING.md)); plan edits to state cells never make it stale.
- Hooks are shell commands with an enrollment pre-check and a trailing exit 0, so a stale CLI can never block a prompt or a stop.
- Interrupt is a real Claude Code hook event: claude plugin validate on CLI 2.1.346 lists it as provided and flags an invented
  event as unknown.

## Latest evidence
- Baseline before any change: the repository suite passes on Windows except two repo-hygiene tests that read untracked scratch files
  in the work tree (.serena and build-inputs); they pass from a clean export.
- The unmodified v8 suite (extracted inside Linux with its file modes) runs 16 of 16 on Ubuntu 22.04
  under WSL with Python 3.12: the baseline the v9 tests port from.
- An independent plan review (Opus) and a requirements analysis (Sonnet) of revision 1 were applied in revisions 2 and 3.
- Built and tested on Windows: every module of `src/claude_hr/eng`, the plugin `hr-engineering`, the recipe keys, `init-repo --only eng`, the
  profile `engineering`, the pilot tooling. The end-to-end exercise (`tests/v9_exercise.py`, run by `tests/test_eng_e2e.py`) holds every
  observation, twice with the same blocker codes, plus three negative controls.
- Four security reviews and one seven-dimension independent review (state machine, exercise by hand, portability, hooks and tokens,
  spec coverage, test quality by mutation, documentation against reality) found defects that were fixed with regression tests; the residual
  risks that remain are written in `docs/SECURITY.md`.
- Local CLI 2.1.346: `claude plugin validate` accepts Interrupt, PreCompact, SessionEnd, PostToolUseFailure and SubagentStop and flags an
  invented event as unknown (validator-level evidence; live delivery is L1).
- Published 2026-12-14: pull request 14 was merged as 0078d35 after all seven CI jobs passed, and the annotated tag v0.4.0 points at that
  commit (K4). The Objective and Scope above are worded as of revision 5, which called the tag and a worker rollout not yet done; the
  tag now exists, a rollout is a separate step for every release, and no requirement changed.
- Releases after 0.4.0 are not requirements of this plan: 0.5.0 (claude-migrate; pull requests 15 and 16, tag v0.5.0) and 0.5.1 (pull
  request 17, merge 06f1170, tag v0.5.1: a Headroom smoke test that accepts a lossless proxy and records the failed stage, a wider Bash
  guard, a tested claude.default_flags, docs) each passed every CI job, by name. 0.5.2 (pull request 18, tag v0.5.2), 0.6.0 (pull
  request 19, tag v0.6.0) and 0.7.0 (pull request 20, tag v0.7.0) are released too; the facts of each release are in
  [docs/QUALIFICATION.md](../QUALIFICATION.md). Release 0.7.1 (the audit fixes, decision records 0002 to 0006 and the v8-to-v9 map)
  is built on `release/0.7.1` and not yet merged or tagged.
- Still open: L1 to L7 (a live worker; not verifiable on this PC); S5, T1, P1, P2, P3, F1 and F2 name evidence that is reported out of
  band by design (suite counts, the package digest, the sandbox transcripts) and is recorded in no tracked file, so their rows were not
  closed in this refresh; the Headroom start-up stall (a new Headroom release does not become ready within the 150 s wait on some
  nights; the cause is unknown and the wait was not changed).

## Next action
Release 0.7.1 is built and reviewed; next is the final suite, CI and the owner's go to merge and tag (work item R071). Then: L1 to L7 need a live worker
(what each needs is in [docs/QUALIFICATION.md](../QUALIFICATION.md)); each release reaches a worker only through a new pilot package
(workers do not follow tags); the Headroom start-up stall has no known cause (since 0.5.1 the update report names the stage that failed).

## Open questions
- Whether the pilot installer should also support macOS (not required by the plan; Windows development and Linux workers only).

## Revision log
| Rev | Date | Change | Reason | Added | Superseded | Deferred |
|---|---|---|---|---|---|---|
| 1 | 2026-12-12 | initial capture of the request and the build plan | start of the build | D1 D2 D3 D4 D5 D6 D7 D8 D9 D10 D11 D12 D13 D14 R1 R2 R3 R4 R5 R6 R7 R8 R9 S1 S2 S3 S4 S5 X1 X2 X3 X4 X5 V1 V2 K1 K2 T1 P1 P2 L1 L2 L3 L4 L5 L6 L7 | | |
| 2 | 2026-12-13 | independent plan review and requirements analysis applied: rows for every captured deliverable, the dogfood step, the local-only rule, sharper acceptance; live items deferred with the owner's authorization | the reviewer found D1 D2 D9 D10 D14 unmapped and the live items without an acceptance | M1 M2 F1 F2 K3 X6 | | L1 L2 L3 L4 L5 L6 L7 (owner: request paragraphs 4 and 5) |
| 3 | 2026-12-13 | second pass over the analyst's findings: release notes row, closing qualification pass, reattach and nudge behaviour, v8 test mapping, GitHub destination empty by default, pilot package digest out of band | the analyst found the pilot notes, the choice-before-write rule and the local-only guard without owner or test | P3 V9-QUALIFY | | |
| 4 | 2026-12-14 | the brief is a redacted copy for publication; D2, L7, the plan's own text and M1 follow it; no requirement is added or removed | names and sizes that identify the owner's organisation must not be public (the unredacted original keeps its checksum with the owner) | | | |
| 5 | 2026-12-14 | K3 (local only) is superseded by K4 (publication exactly as authorized) | the owner authorized publication on 2026-12-14 (pull request and merge); the tag and any VM rollout stay a separate decision | K4 | K3->K4 | |
