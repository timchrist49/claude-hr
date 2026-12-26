# Qualification record, 0.5.0 to 0.7.1

What each release was checked with, as far as the repository and GitHub's public data can show it. Where a fact was kept
only outside the repository (the owner's notes, a pilot machine), it is marked, and where it is not known the cell says
`not recorded`. Nothing here is guessed. The plan row G9 asked for commands and check outcomes in a tracked file; this is that
file, and it is only as complete as the table below.

## Per release

| Release | Date | Pull request (head), merge commit | Tag, points at | Commits since the previous tag | CI | Tests | Pilot package digest (first 8 hex) |
|---|---|---|---|---|---|---|---|
| 0.5.0 | 2026-12-14 | #15 (645f6c8) merge 9e7d523; #16 (58aa590) merge 262a08c | `v0.5.0` (annotated), 262a08c | 7 | 7 of 7 jobs, on both pull requests | not recorded | not recorded |
| 0.5.1 | 2026-12-15 | #17 (e09fe80) merge 06f1170 | `v0.5.1` (annotated), 06f1170 | 10 | 7 of 7 jobs | not recorded | not recorded |
| 0.5.2 | 2026-12-15 | #18 (3e0716e) merge aca5280 | `v0.5.2` (annotated), aca5280 | 4 | 7 of 7 jobs | not recorded | 25a52ccd |
| 0.6.0 | 2026-12-15 | #19 (0c99380) merge 663fe6a | `v0.6.0` (annotated), 663fe6a | 6 | 7 of 7 jobs | not recorded | 7a2d8510 |
| 0.7.0 | 2026-12-16 | #20 (8edeaaa) merge 76f8a6f | `v0.7.0` (annotated), 76f8a6f | 4 | 7 of 7 jobs | Windows, full suite: 6129 passed, 87 skipped. WSL: 5941 passed, 3 failed (WSL only: 2 are identical on 0.6.0, 1 is a timing flake) | 9b251f5e |
| 0.7.1 | 2026-12-26 | #21 (0d1ec47) merge f86559b | `v0.7.1` (annotated), f86559b | 111 | 8 of 8 jobs, on the pull request and on the merge commit (there the two macOS jobs found no free runner at first and passed on the rerun) | On the frozen code head b1d4aee, Windows, full suite: 7656 passed, 112 skipped, 0 failed (2 h 25 min). WSL, same head: 7498 passed, 268 skipped, 2 failed (WSL only: the same 2 tests fail on 0.7.0). Commits after that head (documentation, three small security-review fixes, CI and test-helper fixes): the files they touch were run again (448 passed on the five affected files) and CI runs the whole suite on each push. The changes made before the rollout (2026-12-25: safer defaults, prices, log rotation) had their own full Windows run: 7673 passed, 112 skipped, 0 failed (50 min, 8 workers); the small fixes after its review were covered by the four files they touch (291 passed). After the tag, the public installer in a clean Linux home (WSL, no scheduled jobs, no login): exit 0 in 163 s, 7 of 7 plugins, Headroom 0.46.0 healthy, `doctor` exit 0 | ad3e1574 (built from the tag, not applied to a VM yet) |

How to read it.
- **Commits** are `git rev-list --count PREVIOUS_TAG..TAG`, merge commits included.
- **CI** is the result of the seven jobs of the workflow at the head of each pull request, read from GitHub on 2026-12-17 (0.7.1: 2026-12-26)
  (`gh pr view N --json statusCheckRollup`): `unit` on Ubuntu, Windows and macOS with Python 3.11 and 3.13, and `linux-e2e`
  (the fresh-VM test in Docker). The tag points at the merge commit of the last pull request of the release. From 0.7.1 the
  workflow has an eighth job, `pilot-e2e`, which builds the pilot package and installs it into a sandbox with the real
  installer (CHANGELOG, "For maintainers").
- **Tests** are the counts recorded for the release outside the repository (they were in no tracked file before this one). The command is the repository's own
  (`uv run --with pytest pytest -q`, CLAUDE.md); the exact command lines of the earlier releases were not recorded.
  The WSL failures of 0.7.0 were not fixed in that release: two fail the same way on 0.6.0, and the third is a timing test that
  passes alone.
- **Pilot package digest**: the first 8 hex digits of the SHA-256 of the pilot package built for the release and applied to
  pilot VM A, as recorded out of band. The repository stores no full digest (plan row P1: the digest is reported out of band and
  never written into a tracked file), and `pilot health` prints the version, not the digest. To compare machines, read
  `~/.claude-hr/pilot/installed.json` on each, or run `pilot preview --sha256 DIGEST`, which says `already installed`.
- **0.5.0** is two pull requests: #15 (the launcher no longer overwrites a loopback `ANTHROPIC_BASE_URL`) and #16
  (`claude-migrate`).

## What 0.7.1 had before this record

The release is built on branch `release/0.7.1`: seven work packages (migrate and private plans, boundaries and independent review,
lessons, completion and handoff, GitHub delivery, interruptions and sessions, pilot and CI proof) merged one by one, each after its
builder ran the test files of its area green (most also showed, by undoing the fix in a copy, that the new tests fail without it). The
full suite on the merged branch is in the row above (Windows and WSL, on the frozen code head). The pull request, the eight CI jobs,
the tag and the digest of the pilot package were filled in after the tag, from the commands in the next section.

## Commands that make a row

```text
git log --oneline PREVIOUS_TAG..TAG               # the commits
git tag -n TAG ; git rev-parse TAG^{commit}      # the tag and what it points at
gh pr view N --json headRefOid,mergeCommit,statusCheckRollup
uv run --with pytest pytest -q                    # the full suite (Windows, and Linux or WSL); record passed, skipped, failed
uv run --with ruff ruff check src
tests/docker/run-linux-e2e.sh                     # the fresh Linux VM (the CI job linux-e2e)
claude-hr-ctl eng pilot build                     # the package; record its digest out of band, never in a tracked file
```

## Live items nobody could check here

Offline tests prove the logic. These need a real Claude Code, a real repository, a worker or the owner's accounts, and none has a
result stored in this repository. The numbering is the plan's (`docs/plans/2026-12-12-v9-engineering-workflow.md`).

| Item | What it needs | What would count as done |
|---|---|---|
| L3 token and latency pilot | a native worker, an agreed token and latency budget, the procedure of `src/claude_hr/data/eng/qualification.md`: one fresh `claude -p` result per run for the old setup and the new, then `eng model compare BEFORE AFTER` | the token counters and a quality judgment of the same tasks, side by side, with the run conditions. Until then no savings or quality claim is made |
| Second native worker (L7) | the same pilot package, checked against its digest out of band, applied to a second native worker | `pilot health` green on both, with the same digest in each `installed.json` |
| Routed worker (L4) | the worker that starts Claude Code through the routed `claudehr-omni` launcher; claude-hr only hashes that launcher | a fresh request through it with the expected upstream verified, before and after enrollment, and the engineering session qualified separately |
| Live Fable (L5) | an account with Fable entitlement | `eng model report` on a worker showing the models selected per role, including the architect |
| Live GitHub pilot (L2) | a repository the owner authorizes, a token that can write issues and pull requests (and checks, for a check run) and read branch protection | one issue and one pull request updated twice with human edits preserved; the CI, required checks, release and deploy stages read from GitHub (0.7.1 tested them against a fake `gh` only) |
| Hooks and agents in a session (L1) | a worker session | a transcript showing the SessionStart brief, a checkpointed interruption (and whether the `Interrupt` event arrives), the auto-opened child, the nudges and a blocked Stop |
| Isolation, credentials, branch protection (L6) | the deployed worker and the repository settings | evidence from both; claude-hr does not provide these (decision [0006](decisions/0006-enforced-versus-advisory.md)) |

Also not run for 0.7.1: macOS, a Windows account with symbolic-link rights (a symlink test of the pilot skips there), a real Claude
Code evaluating the new managed `ask` rules (the precedence deny, ask, allow is the baseline's assumption), and the v8 suite (the
16-of-16 result is a statement, ENGINEERING section 12.1).
