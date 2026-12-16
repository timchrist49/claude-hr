---
status: accepted
date: 2026-12-17
---
# Six parts of the v8 worker are not carried into v9

## Context and problem statement
The v9 build ported the v8 worker module by module (decision [0001](0001-engineering-workflow-architecture.md)). An audit of
0.7.0 found that six parts were left out without a record, so a reader of the v8-to-v9 test map could not tell a gap from a
choice. This record writes the choices down, with the reason the repository supports for each. It was written after the fact,
for release 0.7.1; the code it describes did not change.

## Considered options
- Port each part as it was.
- Replace each by what claude-hr already has.
- Drop it and say so.

## Decision outcome
Chosen: drop each of the six, for the reasons below. The map of every v8 part is ENGINEERING section 12.1.

| Dropped | Reason |
|---|---|
| The live strict sender (`eng exact`: one tool-free brief from stdin, run in a temporary folder, a mismatched answer withheld) | No `claude-hr-ctl eng` command calls a model; a sender would be the only one, and it would spend plan quota on a command that looks free. `eng model exact EXPECTED RESULT` still checks a saved result, and `qualification.md` shows the one `claude -p` call to make by hand |
| The add-on loader (`eng start --addon PATH@SHA`, a clean checkout, duplicate namespaces refused) and `eng addons` | Pinning moved to the marketplace: Ponytail is vendored at one commit in `.claude-plugin/marketplace.json` and a test pins it. Anything else is admitted by the rules of `docs/ADDONS.md`, not loaded from an arbitrary folder at a session start |
| The session presets and `eng start` (`work`, `plan`, `explore`, `build`, `test` and the others, `--print-command`, `--work`) | The claude-hr launcher starts sessions, and the model and effort of the main conversation stay the person's choice (README, "Models, effort and routing"). Nothing reads the `sessions` block of `routing.json`; it is kept as documentation. A session finds its work item by repository and worktree, so `--work` is not needed. Nothing tests that `opusplan` stays a default or that a plan preset starts in Plan Mode, because no preset exists |
| `eng routes` | It listed the session presets |
| `eng project-rules` and the two path-scoped rule files it installed (CI hygiene for workflow files: triggers, permissions, action pins, credentials in untrusted jobs, required checks for the target branch and the candidate commit; and test-writing guidance) | The rules were copied into a client's `.claude/rules`, which is a file written into the repository: claude-hr's private enrollment writes nothing tracked. The deterministic half of the CI rule exists as audit findings (`workflow-unpinned-action`, `workflow-missing-permissions`, `pull_request_target`, in `audit.py`). The advice that required checks must run for the target branch and the candidate commit is now part of what `eng ci` computes (`[github] required_checks`, 0.7.1). The test-writing guidance has no counterpart |
| Installed-package tamper detection of the v8 installer | Replaced by the pilot's manifest check before unpacking and, since 0.7.1, by the health item `installed copy` and the refusal of `pilot apply` over an edited copy |

### Consequences
- Good: no command of `claude-hr-ctl eng` spends model quota, and no file is written into a repository by the engineering workflow
  outside the private folder.
- Bad: a person following `qualification.md` sees a model's answer before anything checks it; the check comes after, on the saved
  result.
- Bad: the test-writing guidance of v8 is gone. If it is wanted, it belongs in a project's own `CLAUDE.md`, not in the setup.
- Watch: the pilot has no add-on loader, so a pilot worker cannot try an unpinned plugin through claude-hr.
