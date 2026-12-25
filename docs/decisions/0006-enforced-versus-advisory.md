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
| repository and worktree | reported at session start | SessionStart names an origin, working-directory or provider mismatch in one line (the provider only when `[providers] allow` was changed; it does not compare the worktree: `eng bind check --work ID` does); nothing stops the session |
| provider | asked at agent dispatch | when `[providers] allow` differs from the default (anthropic, headroom), an Agent or Task call on a provider class outside it asks a person first; the lead's own requests are not gated |
| tools deny | only for delegated agents | any `[tools] deny` entry refuses every delegated agent whose tools are unknown (every agent that is not an hr-engineering role or a read-only hr-core agent); the lead's own tools stay under Claude Code's permission rules |
| GitHub destination and account | enforced for GitHub writes | `eng sync` refuses a write when `[github] repo`, `origin` or the pinned `gh` account disagree, or the account cannot be read while one is pinned; `[github] write = false` refuses every `eng sync` write; reads (status, pull, ci) neither pin nor check the account |
| credentials, OS isolation, CI policy | not enforced by claude-hr | deployment matters of the machine, the launcher and the repository host |

The `[budget]` limits, `[providers] allow` and `[tools] deny` reach an agent that is not a role of the plugin only when the project set
them itself (a value equal to the packaged default counts as not set, because enrollment writes every key); the plugin's own roles are
always bounded.

The managed `ask` rules (edits of `.claude/hr-eng.toml` and of the private lesson folder `.claude/hr/lessons/`, `eng lesson promote`,
`trial`, `share`, `specialist qualify`, `specialist activate`, `lesson curate ... --seal-legacy`, `bind check ... --pin-account`,
`tidy apply`, `review record`, `pilot apply`, `pilot rollback`, `check record`, `migrate export` and `import`) put a person in front of
the approvals that a broad allow rule would otherwise pass. A tracked `docs/lessons/` has no rule: the baseline applies to every project
on the machine, and a pull request reviews those files.

### Consequences
- Good: the claim and the code agree, and a reader can see what a worker's safety rests on.
- Bad: a worker that needs per-client credentials or OS-level isolation has to get them from its deployment; claude-hr will not
  say it provides them. A launcher, per-client credential and isolation layer was considered and not built in this package.
- Bad: the GitHub account is pinned on the first GitHub write that can read it (trust on first use); the first account seen is the
  one that is protected. `bind check --pin-account` re-pins and asks first; a plain `bind check` only reads the pin.
- Bad: a pinned clone that cannot read the account (`gh` missing, signed out, offline) refuses a GitHub write with `ACCOUNT_UNREADABLE`
  and queues nothing, also offline; making the write queue instead was not built.
- Bad: the `ask` rules match the command line as typed. The `eng` parsers accept no abbreviated flag (`bind check --pin` and `lesson curate
  --seal` are usage errors), but another spelling of the same command, such as an absolute path to the executable, a doubled space or an
  option before `eng`, is not matched by any rule. A hygiene test checks that SECURITY.md names every Bash rule of `baseline.TAMPER_ASK`.
- Bad: file claims (`eng work claim`) are advisory. Two subagents that claim under one owner name do not conflict, and no hook
  stops an edit outside a claim.
- Watch: `eng sync push`, `replay`, `discover` and `resolve` have no managed Bash `ask` rule, so a broad `Bash(claude-hr-ctl *)` allow rule or
  bypass mode can pre-approve a GitHub write. Adding the four verbs to `TAMPER_ASK` is one line if a prompt on every sync write is wanted.
