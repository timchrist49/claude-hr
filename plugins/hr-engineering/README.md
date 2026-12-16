# hr-engineering

The engineering workflow of claude-hr. In a project that has it, a session can always answer five questions from the
repository itself: what was asked, what is still missing, what actually passed, what changed during an interruption and what to do
next. The plan lives next to the code with stable requirement IDs, evidence is tied to the exact content that was tested, and a
generated handoff lets the next session pick up where the last one stopped. The design is in `docs/ENGINEERING.md` of the claude-hr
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

## It is part of the setup, and private by default

The plugin is part of the one claude-hr setup (`claude-hr-ctl setup`, and the daily update adds it to a machine that lacks it); there
is no separate profile and no enrollment step to run. A git work tree enrolls itself at its first session, PRIVATELY, so nothing is
written to a tracked file of a client's repository:

- The plans, decisions, handoff and lessons live in one untracked folder, `.claude/hr/`, and the project configuration in
  `.claude/hr-eng.toml`. Both are listed in the clone's `info/exclude` (inside `.git`), so `git status`, `git add -A`, `git commit -a`
  and `git push` never see them. Nothing is added to `CLAUDE.md`, `AGENTS.md` or any tracked file, and the repository's own `docs/`
  folders are never reused.
- It is fail closed: the exclude entry is written first, git has to confirm that both paths are ignored, and only then is a file
  created. If git cannot confirm it (a read-only `.git`, a `!` rule in the repository's own `.gitignore`, tracked files at those
  paths, or a `.git` entry that claude-hr cannot tie to this work tree, such as a `git init --separate-git-dir` repository), nothing is
  written. Every session in a private project asks git again, and says how to repair it when the folder has become visible:
  `claude-hr-ctl eng enroll --private --repair`. When the refusal may pass (git slow or missing, a locked exclude file), the session says
  so in one line and the next one tries again; only a permanent refusal marks the repository as declined.
- It does not enroll a folder that is not clearly one project: the home folder, a file system root, the temporary folder, a folder of
  several repositories, or a repository that has its own `docs/handoff/CURRENT.md` (an owner's repository with tracked plans keeps
  working, and can join explicitly with `claude-hr-ctl eng enroll --apply`, which commits nothing by itself).
- The private plans live in that clone on that machine. claude-hr does not back them up on its own: `migrate export` (the
  `claude-migrate` skill) carries `.claude/hr/` into the private repository you name, and `migrate import` puts it back into a clone
  of the same repository. `git clean -fdx` and a fresh clone lose the folder; `git add -f` can still add it, because the exclude file is a seat
  belt and not a lock. The folder belongs to one work tree: a linked worktree enrolls itself (the ledger in `.git` is shared). Windows
  git and WSL git cannot read each other's worktree git directories: enrollment then refuses and writes nothing.

To enroll by hand, `claude-hr-ctl eng enroll --private --apply` does what the hook does. To leave a repository,
`claude-hr-ctl eng unenroll` shows what it would remove, and `claude-hr-ctl eng unenroll --apply` deletes `.claude/hr-eng.toml`, keeps
`.claude/hr/` and reduces the exclude block to the one line `/.claude/hr/` (so the kept notes stay out of `git add -A`); `--purge`
deletes the folder too. It refuses to delete anything git tracks, and it leaves the exclude block alone while another work tree of the
clone still has a private workspace. A plain `unenroll` lets the next session enroll the repository again: add `--no-auto` to stop that.

## What it costs

A folder that is not a git work tree, a repository you declined (`--no-auto`), or any repository that is not enrolled while
`CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` is set:

- The eight roles are listed in every session of every project: about 400 tokens (`claude-hr-ctl footprint` shows the current
  figure). The skills are manual-only and add nothing until someone starts one.
- Each hook runs one small shell that looks for `.claude/hr-eng.toml` (in the project folder and the five folders above it), finds
  nothing, prints nothing and stops. No Python starts. That shell takes about 0.1 s on Windows (Git's `sh`, measured) and a few
  milliseconds on Linux, once per prompt and per stop, and around each delegated agent. SessionStart looks for a `.git` entry too,
  for `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` (then it stops, with no Python) and for the declined marker `.git/claude-hr-eng/no-auto`,
  and only then starts Python.

Enrolled project:

- The hooks then start Python on every prompt and every stop, and around each delegated agent, session start, interrupt,
  compaction and session end. Cost, measured on one Windows 11 PC, median of five runs with a warm byte-code cache: a prompt with nothing to say 0.2 s; session end 0.4 s; delegation gate or observe 0.7 s; stop with a claim and blockers 1.1 s; a checkpoint (interrupt, compaction, typed priority switch) 0.9 to 1.2 s; session start 1.3 s, up to about 2.5 s with a cold cache. Python itself starts in 0.06 s here; the rest is git and the tree fingerprint. Not measured on Linux or macOS.
- SessionStart adds at most about 600 tokens when a session starts, resumes, clears or compacts (the first session of a new private
  project adds one line saying what was created). A prompt adds at most one short
  line, and only when it switches priorities or looks like substantial work with no work item open. Stop blocks at most once per
  state of the tree, and only when the last message claims completion while `eng work finish` would still refuse. A project with no
  plan and no work item stays quiet.
- A missing or older `claude-hr-hook` costs nothing and breaks nothing: every hook command ends in `|| exit 0`.

## Turning it off

- One repository: `claude-hr-ctl eng unenroll --apply --no-auto` (see above). Deleting `.claude/hr-eng.toml` makes the hooks go
  quiet at once, but the next session would enroll the repository again unless it carries the `--no-auto` marker.
- Every repository: set `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` in the shell or in Claude Code's settings `env` (the hooks read
  the environment only, not `config.toml`); repositories that are already enrolled keep working.
- One project's plugin: `claude plugin disable hr-engineering@claude-hr --scope project`.
- Everywhere: `claude plugin disable hr-engineering@claude-hr`, or `claude plugin uninstall hr-engineering@claude-hr`.
  claude-hr adds an uninstalled plugin back with the next release that changes its version (see `docs/OPERATIONS.md`,
  "Keeping a plugin off").
