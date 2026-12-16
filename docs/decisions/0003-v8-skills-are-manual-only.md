---
status: accepted
date: 2026-12-17
---
# All nine engineering skills are manual-only

## Context and problem statement
In v8 five of the seven skills (`engineering`, `debug`, `project-context`, `review`, `verify`) could be started by the model;
only `checkpoint` and `github` set `disable-model-invocation`. v9 has nine skills, and all nine set it. The audit found no
record of the change. It matters: Claude can no longer start the debug, verify or review procedure by itself, and the lesson
capture can never be offered by a skill (a nudge of the hook does it instead).

## Considered options
- Keep the v8 split: five model-invocable skills, two manual.
- Make all nine manual-only.
- Make some model-invocable by an opt-in.

## Decision outcome
Chosen: all nine are manual-only (`disable-model-invocation: true`). A model-invocable skill puts its name and description in
every session's context, which breaks the admission rule of `docs/ADDONS.md` (zero always-on tokens for a skill with a side
effect, and a measured cost for anything else; the engineering skills write plans, records and GitHub text). The guidance a
session needs is injected once by the SessionStart hook, at most 2400 characters, and only in an enrolled project. `tests/test_eng_plugin.py` pins the setting and forbids one skill from naming another (a manual-only skill cannot be started by the model, so the sentence would be dead text).

| v8 skill | v8 invocation | v9 skill (manual) |
|---|---|---|
| `engineering` | model | `eng-plan`, plus the SessionStart guidance |
| `debug` | model | `eng-debug` |
| `project-context` | model | `eng-handoff` |
| `review` | model | `eng-review` |
| `verify` | model | `eng-verify` |
| `checkpoint` | manual | `eng-checkpoint` |
| `github` | manual | `eng-github` |
| none | | `eng-tidy`, `eng-lesson` |

### Consequences
- Good: no description of the nine skills is in the context of a session that does not use them.
- Bad: the model does not start `eng-debug`, `eng-verify` or `eng-review` on its own. What replaces it is the injected guidance,
  the hooks (a Stop with a failing completion claim is blocked with the exact blocker and command) and the capture and plan nudges of the
  prompt hook, which name the command to run.
- Watch: if live use shows that the guidance is not enough, make one skill model-invocable and measure its cost with
  `claude-hr-ctl footprint` before keeping it. Live behaviour of the nudges is not observed (docs/QUALIFICATION.md).
