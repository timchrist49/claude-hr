---
status: accepted
date: 2026-12-17
---
# The engineering binding says what it enforces and what it only advises

## Context and problem statement
The v9 plan binds a session to a client, a repository, a worktree, providers, tools and a GitHub destination (R6). The audit
found three kinds of gap: a setting that nothing compared with the session (the client label), a limit that applied to the plugin's
own roles but not to other agents (`[tools] deny`, the parallel and escalation budgets), and boundaries that cannot be code in
this package (credentials, OS isolation, CI policy, the launcher). A reader of `eng bind check` could not tell which was which.

## Considered options
- Say nothing and let the documentation imply enforcement.
- Enforce every dimension: build a launcher, a credential broker and an isolation layer.
- Enforce what a hook or a command can enforce, ask where a person should decide, and print the rest as advice.

## Decision outcome
Chosen: the third. The table lives in `policy.ENFORCEMENT`, is printed by `eng bind check` and `eng status` (and is in their JSON
as `enforcement`), and a test pins it so that the product cannot claim more than it does.

| Dimension | Level | How |
|---|---|---|
| client label | advisory | a label for lesson scoping and the handoff; nothing compares it with the session |
| repository and worktree | reported at session start | SessionStart names a mismatch in one line; nothing stops the session |
| provider | asked at agent dispatch | an Agent or Task call on a provider class outside `[providers] allow` asks a person first; the lead's own requests are not gated |
| tools deny | only for delegated agents | `[tools] deny` refuses a delegated agent that carries a denied tool, and every agent that is not one of the eight roles when the list is not empty; the lead's own tools stay under Claude Code's permission rules |
| GitHub destination and account | enforced for GitHub writes | `eng sync` refuses a write when `[github] repo`, `origin` or the pinned `gh` account disagree; `[github] write = false` refuses every `eng sync` write |
| credentials, OS isolation, CI policy | not enforced by claude-hr | deployment matters of the machine, the launcher and the repository host |

The managed `ask` rules (edits of `.claude/hr-eng.toml` and of the lesson folders, `eng lesson promote`, `trial`, `share`,
`specialist activate`, `tidy apply`, `review record`, `pilot apply`, `pilot rollback`, `check record`, `migrate export`
and `import`) put a person in front of the approvals that a broad allow rule would otherwise pass.

### Consequences
- Good: the claim and the code agree, and a reader can see what a worker's safety rests on.
- Bad: a worker that needs per-client credentials or OS-level isolation has to get them from its deployment; claude-hr will not
  say it provides them. A launcher, per-client credential and isolation layer was considered and not built in this package.
- Bad: the GitHub account is pinned on first use (trust on first use); the first account seen is the one that is protected.
- Bad: file claims (`eng work claim`) are advisory. Two subagents that claim under one owner name do not conflict, and no hook
  stops an edit outside a claim.
- Watch: `eng sync push`, `replay`, `discover` and `resolve` have no managed Bash `ask` rule, so a broad `Bash(claude-hr-ctl *)` allow rule or
  bypass mode can pre-approve a GitHub write. Adding the four verbs to `TAMPER_ASK` is one line if a prompt on every sync write is wanted.
