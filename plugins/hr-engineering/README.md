# hr-engineering

An opt-in engineering workflow for claude-hr. In a project that joined it, a session can always answer five questions from the
repository itself: what was asked, what is still missing, what actually passed, what changed during an interruption and what to do
next. The plan lives in the repository with stable requirement IDs, evidence is tied to the exact content that was tested, and a
generated handoff lets a second clone pick up where the first stopped. The design is in `docs/ENGINEERING.md` of the claude-hr
repository.

## What the plugin contains

- Eight role agents: `scout` (haiku), `requirements-analyst` (sonnet), `planner` (opus), `plan-reviewer` (opus), `reviewer` (opus),
  `architect` (fable) and the two writers `builder` and `tester` (sonnet). The other six are read-only. Only `builder` and `tester`
  may edit files and run commands, and one of them writes a given file set at a time.
- Nine skills, all manual-only: `eng-plan`, `eng-checkpoint`, `eng-verify`, `eng-review`, `eng-github`, `eng-tidy`, `eng-lesson`,
  `eng-handoff` and `eng-debug`. Each is a short procedure around `claude-hr-ctl eng` commands. They pre-approve only read-only
  commands; everything that writes asks first.
- Nine hooks: SessionStart, UserPromptSubmit, Interrupt, PreCompact, SessionEnd, PreToolUse, PostToolUse and PostToolUseFailure for
  Agent and Task (a delegation that fails or is interrupted stops counting as in flight at once), and Stop.

## It is opt-in

No profile installs it except `engineering` and `complete` (which extends it), and it is not part of `minimal`, `standard`, `process`, `audit`, `full` or
`lean-output`. A project is only affected once it has been enrolled.

1. Install the plugin: `claude-hr-ctl setup --profile engineering`, or for one project only
   `claude plugin install hr-engineering@claude-hr --scope project`.
2. Enroll a project: `claude-hr-ctl eng enroll` shows what would change, and `claude-hr-ctl eng enroll --apply` writes
   `.claude/hr-eng.toml`, the initiative plan template when it is absent, and a short marked block in the entry file (`CLAUDE.md` or
   `AGENTS.md`). It never overwrites a file. Review `.claude/hr-eng.toml` like code.

## What it costs

Installed, but the project is not enrolled:

- The eight roles are listed in every session of every project: about 400 tokens (`claude-hr-ctl footprint` shows the current
  figure). The skills are manual-only and add nothing until someone starts one.
- Each hook runs one small shell that looks for `.claude/hr-eng.toml` (in the project folder and the five folders above it), finds
  nothing, prints nothing and stops. No Python starts. That shell takes about 0.1 s on Windows (Git's `sh`, measured) and a few
  milliseconds on Linux, once per prompt and per stop, and around each delegated agent.

Enrolled project:

- The hooks then start Python on every prompt and every stop, and around each delegated agent, session start, interrupt,
  compaction and session end. Cost, measured on one Windows 11 PC, median of five runs with a warm byte-code cache: a prompt with nothing to say 0.2 s; session end 0.4 s; delegation gate or observe 0.7 s; stop with a claim and blockers 1.1 s; a checkpoint (interrupt, compaction, typed priority switch) 0.9 to 1.2 s; session start 1.3 s, up to about 2.5 s with a cold cache. Python itself starts in 0.06 s here; the rest is git and the tree fingerprint. Not measured on Linux or macOS.
- SessionStart adds at most about 600 tokens when a session starts, resumes, clears or compacts. A prompt adds at most one short
  line, and only when it switches priorities or looks like substantial work with no work item open. Stop blocks at most once per
  state of the tree, and only when the last message claims completion while `eng work finish` would still refuse.
- A missing or older `claude-hr-hook` costs nothing and breaks nothing: every hook command ends in `|| exit 0`.

## Turning it off

- One project: delete `.claude/hr-eng.toml`. The hooks go quiet at once. The marked block in the entry file and the files under
  `docs/` stay; remove them with Git if you want them gone.
- One project's plugin: `claude plugin disable hr-engineering@claude-hr --scope project`.
- Everywhere: `claude-hr-ctl setup --profile standard --prune` (the profile is saved, and `--prune` uninstalls user-scope plugins
  that are not in it), or `claude plugin uninstall hr-engineering@claude-hr`.
