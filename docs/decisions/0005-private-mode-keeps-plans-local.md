---
status: accepted
date: 2026-12-17
---
# Private mode keeps plans local, and migrate is the only way they travel

## Context and problem statement
Release 0.7.0 made private enrollment the default: the first session in a git work tree creates an untracked `.claude/hr/` and
`.claude/hr-eng.toml`, lists both in the clone's own git exclude file and writes nothing into `CLAUDE.md`, `AGENTS.md` or any
tracked file. The owner chose this so that claude-hr cannot reach a client's repository. The cost is two requirements of the
v9 plan that no longer hold by default: a version-controlled plan per initiative (A10), and a sanitized plan and handoff in
Git that another authorized clone can recover (A22). Navigation by the entry file plus two reads (C12) does not exist either,
because the entry file is untouched; the SessionStart hook names the private handoff instead.

## Considered options
- Track the plans by default (the 0.4.0 behaviour of `eng enroll --apply`).
- Keep plans private and local, with no way to move them.
- Keep plans private and local, and let `migrate` move them to a machine the person names.

## Decision outcome
Chosen: the third. In a private project the plans, decisions, handoff and lessons are untracked text under `.claude/hr/`, and
they are never committed by claude-hr. Release 0.7.1 adds the transport: `migrate export` carries them into the private
repository the person names, by default and for every registered work tree, client clones included (the summary lists each one
before the confirmation, and `--no-engineering` leaves them out), and `migrate import` puts them into a clone of the same
repository, found by the registry of work trees (`state/eng-worktrees.json`) or named with `--engineering-map`; an existing file is
kept, except an unedited enrollment stub. The tracked mode
stays for a repository whose plans are meant to be committed (`claude-hr-ctl eng enroll --apply`); it meets A10 and A22 and
still passes through `docs/handoff/state.json`.

### Consequences
- Good: nothing in a client repository changes, and a plan with a client's name in it is never one `git add` away from a push.
- Good: a person who changes machines can carry the plans, with the usual secret scan and with every file under a size cap.
- Bad: a second clone of the repository starts with no plan and no handoff, and `git clean -fdx` deletes the folder. Migrate is
  a move, not a backup, and it runs when a person starts it.
- Bad: owner proposals (`eng lesson promote` writes them under `lessons/proposals/`) are untracked local files with no review
  path. Migrate carries them, which is transport and not review. Only a tracked project has a review path.
- Bad: only work trees that claude-hr enrolled on the machine are exported, and a work tree that was moved on disk drops out of
  the registry until it is enrolled or repaired again.
- Watch: the ledger in `.git/claude-hr-eng` (work items, evidence) is not carried; `eng recover` rebuilds it from the carried
  `state.json`, with the evidence marked `imported`.
