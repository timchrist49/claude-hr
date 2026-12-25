---
status: accepted
date: 2026-12-17
---
# What was taken from outside projects, and what was left

## Context and problem statement
The v8 package listed integrations to try (INTEGRATIONS.md). The v9 plan adapted ideas from two outside projects and left
others alone. Only some of those decisions were recorded (`docs/ADDONS.md` covers Headroom, Serena, context7, the language-server
plugins, native memory, claude-mem, Git and `gh`, gitleaks). The audit found no record for ICM Architect, Oh-My-OpenAgent, ast-grep,
Understand Anything, Claude Octopus, Playwright, actionlint and Semgrep.

## Decision outcome

**ICM Architect** (RinDig/icm-architect, MIT licence according to GitHub's repository data on 2026-12-17). Its idea is used: a short
entry file, two more reads to reach the active work, and a reviewable move map before files move. `eng tidy` implements that
method in claude-hr's own code (the entry block, `docs/handoff/CURRENT.md`, the plan, and a hash-approved move map). No text or code
of the upstream skill was copied, and no comparison with its current SKILL.md was made, so "faithful to the upstream method" is
not claimed; the behaviour is described by ENGINEERING section 1 and by row R4 of the master plan. Credit: the idea of navigating by
a short index and restructuring by a reviewed map comes from that project. `eng tidy` rewrites markdown links, images and reference definitions
when a file moves. `@imports`, HTML `src` and `href`, and plain path mentions are only listed for a person to check, and code imports
are never rewritten, because tidy moves plan documents and not source.

**Oh-My-OpenAgent** (code-yeongyu/oh-my-openagent). Two of the plugin's agents, the `requirements-analyst` and the `plan-reviewer`,
take the two responsibilities of the upstream plan consultant and plan reviewer (the earlier names were Metis and Momus). The build
brief recorded, before writing them, that the upstream project publishes Sustainable Use License terms and that this design calls for
an independent implementation. The two agent files are written in original wording from the plan's own table; no upstream code or
prompt text was copied. GitHub's licence data reports the upstream licence as "Other" (not an open-source licence it can identify),
and the licence text was not read for this record. Because nothing was copied, no licence is invoked and none is granted; the
credit is for the idea of the two roles. The two agent files were not compared with the upstream files (no network access during the build),
so independence is a statement of how they were written, not a measured result. Anyone who copies text from the upstream project into these agents has to read
its licence first.

**Left alone, on purpose.** The v8 table already ranked these as "use what the project has", "evaluate per project" or "later
experiment", and the admission rules of `docs/ADDONS.md` (no new component where Claude Code or an existing tool does the job; a
cost has to be paid for by a measured gain) give the same answer:
- *Native language servers*: adopted. The LSP tool is on every role (`routing.json`); a language-server plugin is added per project.
- *ast-grep*: not installed or called by claude-hr; the roles use the language server and `grep`. A person who has ast-grep can use it.
- *Understand Anything*: not adopted. It would be a per-project index with generated files, and no project has evaluated it. `eng tidy audit` and the handoff are the navigation aids claude-hr ships.
- *Claude Octopus and further orchestration frameworks*: not adopted. They add model calls and duplicate the routing, and the eight roles already cover exploration, building, testing and independent review.
- *Playwright, actionlint, Semgrep*: not shipped. A project that wants one puts it in its own `.claude/hr-verify.toml`. `audit` has deterministic findings for workflows, and `gitleaks` and `osv-scanner` run through `audit` when they are installed.
- *Superpowers, feature-dev, claude-security, skill-creator*: moved out of the setup in 0.7.0 (`docs/ADDONS.md`).

### Consequences
- Good: the origin and the licence position of the two borrowed ideas are in the repository.
- Bad: nobody has compared the two agents or `eng tidy` with their upstream sources; that is stated, not hidden.
- Watch: if an upstream licence or a plugin's behaviour changes, this record is the place to add the new decision.
