---
status: accepted
date: 2026-12-12
---
# The engineering workflow is an opt-in package inside claude-hr, with Git as the shared memory

## Context and problem statement
The v8 worker (a standalone plugin with a per-clone SQLite ledger and an `eng` CLI) passed its own tests but let a green unit
test hide a failing archive build, lost its evidence when a second clone opened the project, kept hook code that only ran on
Linux, and had no plan, handoff, folder audit, GitHub reconciliation or lesson mechanism. claude-hr already owns the launcher,
the trusted verify recipe, the repository initializer, the plugin profiles and the updater. How should v9 be delivered?

## Considered options
- Ship the v8 plugin as it is, next to claude-hr.
- Rewrite the worker inside claude-hr as one opt-in package (`claude_hr.eng`), one opt-in plugin (`hr-engineering`) and the
  existing entry points (`claude-hr-ctl`, `claude-hr-hook`, `init-repo`, `verify`).
- Keep all state in a service or a database outside the repository.

## Decision outcome
Chosen option: the second, because it reuses the trusted recipe runner, the launcher stand-ins, the sandboxed test setup and the
updater isolation rules, and because Git is the only store a second machine is certain to share.

### Consequences
- Good: one install path; the same fail-open, stdlib-only, fast-start rules as the rest of claude-hr; plans, decisions and the
  sanitized handoff are reviewed like code; a fresh clone recovers from `docs/handoff/state.json`.
- Good: evidence is bound to a content fingerprint of the work tree, so committing already-tested work does not invalidate it
  and a source edit always does.
- Bad: the plugin deliberately changes three pins of the hygiene tests (a context-injecting hook, two writer agents that may
  use Bash, a larger skill set). They are changed explicitly and only for this plugin, which is outside `minimal` and `standard`.
- Bad: the sanitized state in Git is a second copy of facts the local ledger holds; `eng handoff check` and `eng ci` detect drift.
- Watch: hook cost in projects that are enrolled (one Python start per prompt and per stop), measured by `claude-hr-ctl footprint`.
