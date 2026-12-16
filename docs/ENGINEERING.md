# Engineering workflow (`hr-engineering`, 0.4.0)

A workflow for substantial engineering work. At any milestone it answers five questions from the project itself: what
the user asked for, what is still missing, what actually passed, what changed during an interruption, and what the next session
should do. In a tracked project a developer on a second machine recovers those answers from Git after the first clone's checkpoint
was shared; a private project (0.7.0) keeps them on one machine.

Since 0.7.0 the plugin is part of the one claude-hr setup (there are no plugin profiles), and a project joins in one of two ways.
**Private enrollment** needs nothing from anyone: the first session in a git work tree creates the untracked folder `.claude/hr/`
and `.claude/hr-eng.toml`, both listed in the clone's own git exclude file, and nothing in the repository can be committed by
accident (section 1.1). **Tracked enrollment**, `claude-hr-ctl eng enroll --apply`, is the explicit way for a repository whose
plans, decisions and handoff are meant to be committed, such as the owner's own; a repository that already has
`docs/handoff/CURRENT.md` is never enrolled privately by itself. Outside an enrolled project every hook of the plugin except
SessionStart ends after a shell pre-check and prints nothing (the pre-check costs about 0.1 s on Windows, where starting `sh` is
about as dear as starting Python; it is not measured on Linux). SessionStart also starts Python once in a git work tree it has not
seen, to enroll or decline it (section 8).
The master plan for this build is [docs/plans/2026-12-12-v9-engineering-workflow.md](plans/2026-12-12-v9-engineering-workflow.md);
the decision behind the design is [0001](decisions/0001-engineering-workflow-architecture.md).

## 1. What an enrolled project contains

| Path | Written by | Purpose |
|---|---|---|
| `CLAUDE.md` or `AGENTS.md` (existing) | `eng enroll` adds one marked block of at most 4 lines | the entry point: links to the handoff |
| `.claude/hr-eng.toml` | `eng enroll`, reviewed like code (CODEOWNERS) | client id, layout, GitHub destination, providers, tools, model policy, budgets |
| `.claude/hr-verify.toml` (existing) | people, trusted by hash | the build, test, package and smoke recipe, with the optional keys of section 2 |
| `docs/plans/YYYY-MM-DD-slug.md` | `eng plan new`, edited by people and the lead | one master plan per substantial initiative |
| `docs/plans/_template-initiative.md` | `eng enroll`, only when absent | the plan format of section 3 (the older checkbox `_template.md` stays valid for small plans) |
| `docs/decisions/NNNN-slug.md` | people and the lead (existing convention) | lasting decisions, one file each |
| `docs/handoff/CURRENT.md` | `eng handoff write` (generated) | objective, active plan, open items, next action, last synchronized revision |
| `docs/handoff/state.json` | `eng handoff write` (generated, sorted keys) | sanitized machine-readable checkpoint a fresh clone can load |
| `docs/lessons/*.md` | `eng lesson ...` | project-scoped lesson candidates and approved lessons (never under `.claude/skills`) |
| `<git-common-dir>/claude-hr-eng/ledger.sqlite3` | every `eng work ...` | local execution details: this clone only, never shared |
| `<git-common-dir>/claude-hr-eng/out/` | `eng check run` | per-run output folders for build artifacts, outside the work tree |

Reading order for a fresh agent: entry file, then `docs/handoff/CURRENT.md` (objective, next action, the plan's path), then the plan
(deliverables, evidence, blockers): the entry file plus two reads. `eng plan check` and `eng tidy audit` verify that.

One durable home per kind of record:

| Record | Home |
|---|---|
| The original request and its deliverables | the plan's capture block, plus the brief it references |
| Material decisions | `docs/decisions/NNNN-slug.md`, one file each |
| Failed approaches | the ledger's failed hypotheses (`eng work hypothesis`; exported to `state.json`, shown in `CURRENT.md`, never counted as evidence), the Failed approach section of a lesson in `docs/lessons/`, or Rejected options in a decision record |
| Unresolved bugs and out-of-scope discoveries | an open work item (listed in the handoff; work items have no kind, so a bug is told by its objective) plus the GitHub issue linked from it (`eng sync discover`), listed under Blockers of the plan |
| Handoffs | `docs/handoff/CURRENT.md` and `state.json`, regenerated, never hand-edited |

Existing layouts win: `eng enroll` looks for the plans, decisions and entry files the project already has (`docs/plan/`, `adr/`,
`doc/decisions/`, `AGENTS.md`) and records them in `[layout]`. It never overwrites a file and a second run changes nothing.
Committing and pushing `docs/handoff/` is the developer's act: a fresh clone sees only what was pushed. The table above is the
tracked project; the private variant follows.

### 1.1 A private project (0.7.0)

| Path | Written by | Purpose |
|---|---|---|
| `.claude/hr-eng.toml` | the first session, or `eng enroll --private --apply` | the same configuration as above with `[project] mode = "private"` (a file without `mode` is tracked) |
| `.claude/hr/plans/`, `decisions/`, `handoff/`, `lessons/` | `eng plan new`, `eng handoff write`, `eng lesson ...` | the same records as the tracked layout, in one untracked folder; the repository's own `docs/` folders are never reused |
| `<git-dir>/info/exclude`, between `# claude-hr:begin private-engineering` and `# claude-hr:end private-engineering` | enrollment | the lines `/.claude/hr-eng.toml` and `/.claude/hr/`; a clone's exclude file is local to it and shared by its linked worktrees |
| `<git-common-dir>/claude-hr-eng/ledger.sqlite3` | every `eng work ...` | as above |
| `<git-common-dir>/claude-hr-eng/no-auto` | a repository declined for good (see below), or `eng unenroll --no-auto` | an empty file: the SessionStart hook does not enroll this clone on its own again |

Nothing is written into `CLAUDE.md`, `AGENTS.md` or any tracked file, no CODEOWNERS item is wanted and no "commit and push" note is
printed. The layout check allows `.claude/hr` and anything below it and still refuses every other path under `.claude`. In a private
project the `[layout]` keys `plans`, `decisions`, `handoff` and `lessons` must be `.claude/hr` or below it (exact case, because the
exclude entry is case-sensitive on Linux); any other value, such as `docs/handoff`, is a bad-config error that names the key. `entry`
is not constrained: a private project never writes it.

**It fails closed.** Enrollment first checks that no link sits on the way and that `git ls-files` shows no tracked file at
`.claude/hr` or `.claude/hr-eng.toml`, then writes the exclude block, then runs `git check-ignore` on `.claude/hr-eng.toml` and
`.claude/hr/handoff/CURRENT.md`. Only when git lists both is any file created. A refusal writes nothing, and a block this call
added is taken out again. Reasons for a refusal: a read-only `.git` or exclude file, an exclude file over 1 MB, a rule of the
repository's own `.gitignore` that un-ignores the folder (a `!` line), tracked files at those paths, a half-present block (one
marker only, or duplicated or reversed markers), git missing or too slow (5 s per call), a git directory that belongs to the other operating
system (Windows git and WSL git cannot read each other's worktree paths), and a symbolic link or junction at `.git`, `info`,
`info/exclude` or `.claude`. A repository that commits `.claude/hr-eng.toml` itself is treated as tracked. The tracked check matches
case-insensitively, so a tracked `.claude/HR/...` counts too.

The git directory is verified, not trusted (`gitexclude.locate`; it never writes into a folder it cannot tie to this work tree). It refuses
a `.git` folder that holds a `commondir` file; a `.git` file whose target holds a `commondir` but is not a verified linked worktree (the
target must be `<common>/worktrees/<name>` and its `gitdir` file must point back at this work tree's `.git`); and a git directory that is
not `<top>/.git` unless its config names this folder as `core.worktree` (a submodule has that). A repository made with
`git init --separate-git-dir` has no such back-pointer and is refused, and so is a subfolder of a repository (no `.git` of its own).
A linked worktree whose `gitdir` back-pointer is a relative path (git 2.48 and newer write one with `worktree.useRelativePaths`) is
refused as well; that was checked by editing the file, not with such a git. `verify enable`, `verify init --write` and the gate offer
find their exclude file through the same function, so they cannot edit another repository's exclude file either.

**What decides an automatic enrollment** (all of these, checked by the SessionStart hook): the setting `engineering.auto_enroll`
is on (default true; `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0`, also `false`, `no` or `off`, turns it off everywhere; hooks read the
environment only); the start folder is inside a git work tree with no `.claude/hr-eng.toml` and no `no-auto` marker; its top is not
a file system root, the home folder (or a folder that contains it), anything under Claude's config folder, claude-hr's home or
state folder, or the temp folder; it is not a folder with more than three immediate child folders that hold a `.git` entry (200
entries scanned); `.claude` is not a link; the folder is writable; no `docs/handoff/CURRENT.md` exists at the top; and the
fail-closed steps above succeed. When a refusal is permanent (tracked files at the private paths, git does not ignore the paths, one of
the repository-specific conditions above such as the repository's own `docs/handoff/CURRENT.md` or a `.claude` that is a link, an unsafe
path), the hook places the `no-auto` marker where it can, so an ordinary clone costs one Python start and no more. A refusal that may
pass by itself (git slow or missing from the hook's PATH, an exclude file that is locked, read-only or half-present, a configuration file
that cannot be written) writes no marker: the session gets the frame plus one fixed line saying that the workspace could not be created
this time and that the next session tries again, and every later session repeats that line while the cause lasts (the line names no text
from git or the repository). A layout that `locate` refuses has no trusted folder for a marker either, so such a repository starts Python
at every session and says nothing. It writes only excluded files, so it is safe in `-p` and headless runs.

**Commands.** `eng enroll --private` shows what it would create and the exclude file it would edit; `--apply` does it.
`eng enroll --private --repair` acts at once: it puts the exclude block of an existing private project back and verifies it with git
(it creates no file and refuses a project that is not private). `eng unenroll` is a dry run; `--apply` deletes
`.claude/hr-eng.toml`, keeps `.claude/hr/` and reduces the exclude block to the one line `/.claude/hr/`, so the kept notes stay
invisible to `git add -A`. `--purge` also deletes `.claude/hr/` (and an emptied `.claude/`) and the whole block; only
`--purge --yes` also deletes the files of the local ledger of this clone (`--yes` alone is refused), and it keeps the `no-auto` marker.
A plain `unenroll` lets the next session enroll again (the output says so); `--no-auto` places the marker, and on a repository that was
never enrolled it only places the marker. `unenroll` refuses a tracked project (use `git rm`) and a folder with no enrollment. It also
refuses, dry run included, to delete `.claude/hr-eng.toml` or (with `--purge`) `.claude/hr/` when `git ls-files` shows tracked files there
or git cannot answer: those files belong to the repository. It refuses the same way when `.claude` or a folder below it is a
symbolic link or junction (a committed link could point the delete at a file outside the repository). The exclude block is shared by every linked work tree of the clone, so
`unenroll` leaves it exactly as it is (neither shortened nor removed) while another work tree still has `.claude/hr-eng.toml` or
`.claude/hr`, or when `git worktree list` cannot answer, and says so in its plan and result; the last work tree out removes it. On POSIX
the recursive delete never changes the mode of anything a link points at. `eng enroll` on a private project
refuses and points to `unenroll`, and `eng enroll --private` on a tracked one refuses.

**Seen in a session.** The first session that enrolls adds one line after the frame: "claude-hr created a private engineering
workspace for this repository: `.claude/hr/` and `.claude/hr-eng.toml`, both listed in .git/info/exclude (nothing to commit)" and how
to remove it. Later sessions add one line naming the handoff to read, and say not to commit or reference the folder. When git no
longer ignores the folder the line is a warning that says to write no further files there and to run `eng enroll --private
--repair`. `eng doctor` asks git every time and fails with that command when the folder is visible. When a refusal may pass by itself (see above),
the session gets the frame and the one fixed line instead of a brief. `eng status` prints
`mode: private`, `eng handoff write` says "private: nothing to commit", and `eng handoff check` compares the handoff on disk with the
ledger. A new private project with no plan and no work item is quiet: Stop never blocks and adds nothing, there is no
`PLAN_MISSING`, and a substantial-work prompt gets the usual one-line nudge once per session.

**Limits, stated.** The exclude file is a seat belt, not a lock: `git add -f` still adds the folder, `git clean -fdx` deletes it and
a fresh clone does not have it (the ledger in `.git` survives `git clean`, not a clone). Whether git still ignores the folder is checked
at SessionStart and by `eng doctor`, not per prompt: a `!` rule that reaches the repository's `.gitignore` during a session (a `git pull`)
makes the folder visible to `git add -A` until the next session starts and warns. The folder belongs to one work tree: a
linked worktree enrolls itself, while the ledger and the marker are shared through the common git directory. The plans exist only on
that machine: claude-hr does not back them up, and `migrate export` does not carry `.claude/hr/` (open item: a way to move
private plans to a new machine). The recipe `.claude/hr-verify.toml` is a separate file, not part of the private folder: `verify enable` and
`verify init --write` list it in the clone's `info/exclude` (shared by its linked worktrees; a layout that `locate` cannot verify is
skipped and nothing is written) unless the project was enrolled the tracked way.

## 2. Evidence: what "it passed" means

* **Fingerprint.** `fingerprint.snapshot()` hashes the content of every non-ignored path of the work tree, as git would store it
  (the index blob id for an unmodified file, `git hash-object` for a modified or untracked one), sorted, plus mode. It does not
  contain the commit id, and staging or committing the same content does not change it. Paths matching `[evidence] ignore`
  (default: the handoff, plans, lessons and decisions folders of the layout; a folder name means the Markdown files and `state.json`
  under it, never code) are left out: writing the handoff must not invalidate the evidence it describes. One list (`fingerprint.ignore_for`) serves the ledger, the checks and
  the hooks, so they always agree, and a broken `hr-eng.toml` falls back to the default. The recipe
  (`.claude/hr-verify.toml`) and the dependency manifests are part of the tree, so editing them changes the fingerprint.
* **A check record** (`model.CheckRecord`) holds the command (argv), the exit status, the outcome, the fingerprint, the plan
  revision it was produced under (information, not a validity condition), the sha256 of the criterion text, the sha256 of the
  recipe file for a recipe check, and the identity (path, sha256) of the artifact it produced or ran against.
* **Current** means: outcome `passed`, the same fingerprint as the tree now, the same criterion text, the same recipe file, the
  artifact still on disk with the same sha256, and not explicitly invalidated. Anything else is **stale** and is reported as such.
  Editing the Evidence, Disposition or Next action cells of the plan is state, not scope, and never makes evidence stale. A work
  item revision or a resume with `--invalidate C2 --because TEXT` marks the named criteria's checks invalid with the reason
  (the parent's assumption changed); they stay in the ledger.
* **Recipe keys.** A check in `.claude/hr-verify.toml` (`[[fast]]` and `[[full]]`) may carry, besides `name`, `argv`, `timeout_s`
  and `cwd`: `kind` (`lint`, `test`, `build`, `package`, `smoke`, `acceptance`), `produces` (the artifact path the check creates),
  `paths` (globs: the check applies only when a path the work item changed matches; default always), `needs` (names of checks of
  the same run whose artifacts this check consumes) and `expect_stdout` (the trimmed standard output must equal it). The only
  placeholder is `{out}` (in `argv` elements and `produces`): the run's own output folder under the git common directory, created
  fresh for every `eng check run`, so an artifact left by an earlier run can never satisfy a later check and the build output
  never changes the fingerprint. A repo-relative `produces` is allowed too (`eng doctor` warns when that path is neither ignored
  nor in `[evidence] ignore`). The extra keys are part of the file, so they are covered by the existing trust-by-hash, and the
  approval screen (`verify trust`, the launcher's offer) shows every one of them, escaped. A claude-hr older than 0.4.0 refuses a
  recipe that uses them (fail closed): see the rollback notes in section 10. Exact rules: `{out}` is replaced wherever the five
  characters occur in an `argv` item (`{outer}`, `{ out }` and `{OUT}` stay literal); in `produces` it may only be the whole value
  or the `{out}/` prefix; it is refused in `paths` and `expect_stdout` and stays literal in `name` and `cwd`. `produces` and
  `paths` use forward slashes, are at most 1024 characters, hold no control character and do not name the repository root.
  `needs` names earlier checks of the same tier (never a later one, never itself, no repeats). `expect_stdout` compares both sides
  after turning CRLF into LF and trimming; more than 64 KB of output is a mismatch; the empty string means "prints nothing"; a
  mismatch makes the check fail with the note `stdout did not match`. A check with no `kind` is classed by its name (smoke,
  package, build, acceptance, otherwise test), never lint, so an older recipe keeps every check required for a root item.
* **Artifact identity.** A `build` or `package` check records the sha256 of what `produces` names. A check with `needs` runs only
  when each needed artifact exists in this run with the recorded sha256 (`ARTIFACT_MISSING`, `ARTIFACT_CHANGED` otherwise) and
  the artifact is hashed again after it ran. A smoke check therefore proves the file that the build made, not another one: a check with `needs` counts only against the
  latest row of each check it needs, so a build that ran again in another run and made different bytes leaves the smoke check
  `ARTIFACT_CHANGED` until both ran again together (the blocker prints the `--only` command).
* **Finish** (`eng work finish ID`) computes blockers (`model.BLOCKER_CODES`) and succeeds only with none. It combines the work
  item's own criteria with every applicable recipe check of the kinds test, build, package and smoke in the `full` tier: all
  must have run here, on this fingerprint, and passed. Only an item with no parent claims that the whole deliverable works, so
  the build, package and smoke checks gate the root item; a linked child (a hotfix opened by an interruption) of an OPEN
  (active or paused) parent in the SAME worktree finishes on its own criteria and the applicable lint and test checks, because
  closing an unrelated fix must not wait for a build that is still broken. The parent's finish later gates the combined tree,
  children included. A child in another worktree (`interrupt --child-tree`) must pass test, build, package and smoke itself,
  because the parent's finish cannot see its tree, and an item whose parent is cancelled, finished or imported as not open is
  judged as a root, plan blockers included. `eng work new --parent ID` therefore requires an active or paused parent
  (`bad-state` otherwise). When the item changed more paths than the list holds (over 200 names, or the 2000-entry manifest
  was capped), every check scoped by `paths` applies: the cut fails closed. A recipe nobody trusted is never run for the user: `RECIPE_UNTRUSTED`
  names the command that starts the trust prompt. A skipped required check (`--skip NAME --reason TEXT`) is recorded (as
  `could_not_run` with the reason `skipped: TEXT`) and still blocks (`RECIPE_CHECK_SKIPPED`). A recipe edited since the work
  item first ran it is `CHECK_DEFINITION_CHANGED` until a review of that recipe version with the verdict `approved` is
  recorded (`eng review record --subject check-definition` stores the recipe's sha256, so a later edit needs another review; any other
  verdict clears nothing, and the newest review of a subject decides; a review event that carries no recipe sha, or is dated
  more than five minutes ahead, approves nothing). A recipe that was deleted after the item ran it is the same blocker; it clears when the
  recipe is restored, or when an approving `eng review record ID --subject check-definition` is recorded while the recipe is
  absent and after the item last ran it (an approval from before the deletion does not cover it).
  `--only NAME` runs the named check even when its `paths` match nothing the item changed, but does not add its `needs`: name
  them too, as the blocker prints. Running `finish` again on a `locally_checked` item whose evidence went stale reports
  `not_verified`. Warnings that do not block: misplaced artifacts or stale links in added or moved files (`eng tidy audit
  --changed`). Plan blockers (a captured deliverable missing from the plan) gate the root item, not a hotfix child; a root item
  without a plan link in an enrolled project is gated by the authoritative plan (`eng plan authoritative`), and without any plan,
  or in a project that is not enrolled, nothing is added (no `PLAN_MISSING`). `finish` also enforces the independent-review triggers
  that `eng review trigger` computes (conflicting evidence, a scope change recorded after the item first ran a check, repeated
  failed hypotheses, and with `--milestone M` a milestone) as `REVIEW_REQUIRED`; the plan triggers (scope change,
  requirements intake) gate root items only.
* **Imported evidence** (loaded from `state.json` in another clone) is shown with its source and is never counted by `finish`.
* **Delivery is separate.** `finish` only reaches `locally_checked`. The candidate commit, CI, merge, release and deployment are
  five facts in the ledger, set from remote facts by `eng sync` and `eng ci` (or by hand with a URL). CI is read for the commit
  from GitHub, never written into a tracked file (a commit cannot contain its own hash).
* **Regression tests for the v8 gaps.** `tests/test_eng_checks.py` keeps the cases v8 handled (a missing build criterion blocks,
  an entry point added makes the archive pass, an edit makes evidence stale) and adds the two it missed: `finish` must not
  accept a green unit test while the required archive build failed (even when nobody registered the build as a criterion), and a
  second clone must recover the first clone's work from the shared handoff.

## 3. The plan file

Markdown with a small front matter. The tool reads exactly these parts and leaves everything else to people.

```text
---
status: in-progress          draft, approved, in-progress, done or abandoned
date: 2026-12-12
owner: github-handle
initiative: v9-engineering-workflow     stable slug
objective: one line, or a link to the project objective
brief: docs/plans/briefs/x.md@sha256:<64 hex>      the original request, or a durable reference to its exact revision
plan_revision: 3
scope_sha256: <64 hex>       written by `eng plan new` and `eng plan revise`; optional until the first of them runs
---
# Plan: title
## Objective
## Scope           lines starting "In:" and "Out:" (the accepted exclusions)
## Original deliverables
<!-- eng:capture sha256=<64 hex> -->
table: ID, Original deliverable, Source          captured once; never edited, only superseded in the requirements
<!-- /eng:capture -->
## Requirements    table: ID, Requirement, Deliverable, Owner, Acceptance, Disposition, Evidence
## Work items      table: Work ID, Objective, State, Parent, Next action
## Blockers        bullets
## Decisions       links to docs/decisions
## Latest evidence bullets or links
## Next action     one paragraph
## Open questions  bullets; "[material]" marks one that blocks
## Revision log    table: Rev, Date, Change, Reason, Added, Superseded, Deferred
```

* IDs are one to three capitals and a number (`D1`, `R4`). The Deliverable cell of a requirement may list several IDs (comma or
  space). Dispositions: `open`, `in-progress`, `done`, `deferred` (the revision log must say who authorized it), `superseded`
  (names the successor), `dropped` (a reason). A revision keeps every earlier ID.
* **Capture checksum.** sha256 over the UTF-8 text of the lines `ID<TAB>text`, one per row of the capture table in order, joined by
  LF, where text is the second cell with every whitespace run collapsed to one space and trimmed. The Source cell is not hashed.
  Editing a captured row without re-capturing is `PLAN_CAPTURE_TAMPERED`.
* **What is a revision.** A change of scope: a requirement's text, deliverable mapping or acceptance, an ID added, superseded,
  deferred or dropped. `scope_sha256` is sha256 over the lines `ID<TAB>text<TAB>deliverables<TAB>acceptance` of the Requirements
  table sorted by ID (same whitespace rule). When the front matter has one and it no longer matches the table, the plan was
  edited without a revision: `PLAN_REVISION_UNLOGGED`. Evidence, Disposition, Owner, Work items, Blockers, Latest evidence and Next
  action are state, change freely and need no revision.
* **Checks.** `eng plan check` reports, each with a specific next action: a captured deliverable no requirement references
  (`PLAN_DELIVERABLE_MISSING`), an ID that disappeared without a disposition (`PLAN_ID_DROPPED`), a markdown link or a backticked
  repository path that does not exist (`PLAN_REF_BROKEN`; rows that are open, in-progress or deferred may name what they have yet
  to create and are not checked), a requirement with no acceptance (`PLAN_UNMAPPED`), an invalid disposition
  (`PLAN_DISPOSITION_INVALID`), an unresolved `[material]` question (`PLAN_AMBIGUITY_OPEN`), a revision count that disagrees with
  the log or a scope hash mismatch (`PLAN_REVISION_UNLOGGED`), a tampered capture (`PLAN_CAPTURE_TAMPERED`). Whether the natural
  language request means what the capture says needs independent judgment: the plan reviewer reads both, and an unresolved
  question stays visible.
* **One plan format.** The existing `hr-plan` skill and the checkbox `_template.md` stay valid for small changes. An initiative
  with more than one deliverable uses this format (`_template-initiative.md`); the checkbox steps of the older format live in the
  work items and the Next action. `eng tidy audit` reports two plans for the same initiative as a duplicate.

## 4. Sharing across clones

`docs/handoff/state.json` (schema 1) holds only metadata: work items (id, parent, objective, state, revision, next step, worktree
label, links), criteria, the revision history, the last 20 events with notes cut to 400 characters, the latest check record per
criterion or recipe check (no output text), delivery states (never CI), failed hypotheses, pending synchronizations, observed models per role, and the last
checkpoint's compact file manifest (names, no content). It never holds a transcript, an environment variable, an absolute path, a
token or an output log; `state.export_state` scans every string for secret shapes and refuses to write when one is found. A fresh
clone runs `eng recover` (or just opens a session: the SessionStart hook does it, and so does `eng resume` when there is no ledger yet): the ledger is rebuilt from `state.json`,
imported evidence is marked `imported`. Neither `eng recover` nor the session start talks to GitHub: `state.json` never holds a CI
fact (it belongs to one commit and would read as current at the next one), so the recovered ledger has none, and `eng ci` or
`eng sync pull` reads the actual CI state of the current commit when GitHub is reachable. Files
that were never pushed, and the ledger of a lost machine, need a separate backup: the handoff states its last synchronized
revision, and `eng handoff check` reports a committed handoff that is behind the ledger.

A private project (section 1.1) shares nothing this way: its `state.json` stays under `.claude/hr/handoff/`, untracked, so a
fresh clone starts without the plans and the handoff and has only the ledger of its own clone. The ledger in `.git` of the first
clone survives `git clean`, not a new clone.

The exact shape (the contract between the ledger export in `state.py`, the handoff and brief writers in `handoff.py`, and sync):

```text
{ "schema": 1, "generated_by": "claude-hr",
  "work": [ { "id", "parent" (id; absent for a root item), "objective", "state", "revision", "next_step", "tree_label", "plan" (path or ""),
              "issue" ("" or "#12"), "pr", "branch", "created", "updated" (epoch seconds),
              "criteria": [ {"key", "text", "req", "kind"} ],
              "revisions": [ {"revision", "at", "reason", "criteria": [...]} ],
              "events": [ {"seq", "kind", "note", "at", "data" (small object)} ]           the last 20
              "checks": [ {"criterion", "name", "kind", "argv", "outcome", "exit_code", "started", "finished", "fingerprint",
                           "plan_revision", "criterion_sha", "recipe_sha256", "artifact_path", "artifact_sha256", "source",
                           "invalidated", "current" (bool), "why_stale"} ],
              "delivery": { "candidate"|"ci"|"merge"|"release"|"deploy": {"state", "ref", "detail"} },
              "checkpoint": {"head", "fingerprint", "files" (path to blob id), "note", "at"} } ],
  "sync": { "last_synced_revision", "pending": [ {"key", "work", "op", "state"} ], "conflicts": [ {"work", "detail"} ] },
  "models": [ {"role", "requested", "resolved", "input_tokens", "output_tokens", "cache_read", "cache_write", "source"} ],
  "ids_seen": [ plan IDs ever recorded, sorted ] }
```

Keys are sorted, the file is LF with a final newline, and there are no absolute paths. The objective, the requirement
dispositions and the plan's next action are not in `state.json`: they live in the plan, which a fresh clone reads from its own
files (`resume_brief` takes both).

## 5. GitHub reconciliation

`eng sync` links a work item to its issue, branch, PR and required checks. It only writes to the repository named in
`[github] repo`, and only when `origin` agrees: through the real `gh` transport every `eng sync` and `eng ci` command refuses with
`BINDING_MISMATCH` when `origin` is missing or not a GitHub URL, as `eng bind check` reports it. In a recovered clone the sync link
is empty (links are never imported from `state.json`, so a hostile file cannot choose which issue or PR gets written);
`sync status` and `sync pull` show the issue and PR the work item records as `recorded, unverified`, and `sync push` finds the
record by its marker and links it. Enrollment never fills `[github] repo` from `origin`: it stays empty, and with it
empty nothing here talks to GitHub (`eng sync` refuses and says how to enable it, `--github OWNER/REPO` at enroll time or an
edit reviewed like code). `eng bind check` still compares `origin` with whatever is configured. Every record it writes carries a hidden marker
(`<!-- claude-hr-eng work=<id> -->`) and one managed section; text outside the section is never touched. Before retrying a
failed write it looks the record up by marker, so replaying a checkpoint updates at most one issue and one PR. A human edit
inside the managed section since the last synchronization is a visible conflict, not an overwrite. Out-of-scope discoveries
become separate issues labelled `out-of-scope` (deduplicated by a content hash). Offline, operations queue in the ledger with an
idempotency key built from the base revision, the work ID and the intended operation. The managed section ends with a digest
comment (`<!-- claude-hr-eng:digest=... -->`, 16 hex characters of what was written): a section whose text no longer matches its
digest was edited by a person. Milestone evidence goes into the managed
section of the PR (a GitHub check run needs a GitHub App or an Actions job, which is a live item); CI state is read from the
checks of the PR head. Automated tests use `FixtureRemote`; a live GitHub result is a separate pilot item.

## 6. Roles, models and governance

| Role (agent) | Family | Used for | Tools |
|---|---|---|---|
| `scout` | haiku | bounded read-only exploration | Read, Grep, Glob, LSP |
| `requirements-analyst` | sonnet | requirement IDs against the request, before a material plan or a scope change | read-only |
| `planner` | opus | material plans | read-only |
| `plan-reviewer` | opus | independent plan review, fresh context | read-only |
| `builder` | sonnet | one bounded implementation, one writer per file set | plus Edit, Write, Bash |
| `tester` | sonnet | regression tests | plus Edit, Write, Bash |
| `reviewer` | opus | independent post-change review | read-only |
| `architect` | fable | difficult architecture or material drift, when available and authorized | read-only |

* **Effort.** The agent files also carry `effort:` so that a delegated role does not inherit the session's own effort (an
  `ultracode` session runs at `xhigh`): `planner`, `plan-reviewer`, `reviewer` and `architect` at `high`;
  `requirements-analyst`, `builder` and `tester` at `medium`. `scout` (Haiku) sets none: the `haiku` alias is a model that
  accepts effort on the Anthropic API (Haiku 5.5) and one that the docs list no level for elsewhere (Haiku 4.5). A level the
  model does not support runs at the highest supported level below it. `eng route` and the delegation hook do not read the
  effort; they decide by role and model family only. `tests/test_roles_effort.py` holds the table.
* Simple edits stay with the lead (`eng route tiny` never delegates). `eng route <kind>` picks a role without a model call and
  never routes to anything the project did not approve: Fable that is unavailable or not authorized gives `blocked` unless
  `[models] fallback` names an approved substitute; an exhausted retry, escalation or parallelism budget gives `blocked` too.
  `[tools] deny` stops a role whose tools include a denied one.
* **Bind.** `eng bind check` compares the real session (repository root, worktree, `origin`, provider variables, GitHub account)
  with the binding in `.claude/hr-eng.toml`. Launcher, credential and OS-level isolation are deployment facts that only the
  worker can show (live items); CI policy is advice: `eng doctor` reports whether CODEOWNERS covers `.claude/hr-eng.toml` and
  `.claude/hr-verify.toml`.
* **Models.** `eng model observe` records the model Claude Code reports for each delegated role (PostToolUse). `[models] pins`
  maps a family to a full model id; a pin is evidence to compare against (`pin_mismatch` in `eng model report`), never written
  into a settings file or an environment variable. The upstream a routed worker really uses is gateway evidence and is reported
  as `unknown-upstream`, separately from the model Claude Code reports. `eng model qualify` prints the procedure and the cases
  for a live qualification run, and `eng model compare BEFORE AFTER` prints the token counters of two fresh Claude Code results and their difference (quality is
  judged from the qualification cases, not ordered by the command).
  External providers (OmniRoute and others) stay **Planned**: nothing here sets a provider variable or edits a launcher; the pilot only
  hashes the `claudehr-omni` launcher (read-only) so that its health check can tell if it changed.
* **Oversight.** Triggers for an independent check are deterministic (`eng review trigger`): a material milestone, conflicting
  evidence, a substantial scope change (a quarter of the requirement IDs or three revisions), repeated failed hypotheses, and
  before a material plan with three or more deliverables or after a scope change the requirements analyst.
  `eng review packet` builds the bounded comparison (objective, changed file names, evidence, remaining work) after the
  deterministic mismatch findings; a model reviews only when judgment adds value. `eng review record` stores the reviewer, the
  subject, the verdict and per-ID findings (`--finding ID:blocker:TEXT`), which is also how a changed required check is cleared.
* **Failed hypotheses and file ownership.** `eng work hypothesis ID --text T --evidence E` records a failed hypothesis with its
  evidence before any escalation; the count feeds the budget and the architect trigger. `eng work claim ID --owner ROLE --path
  GLOB` records which role writes which paths; an overlapping claim by another owner of an open item is refused, so one writer
  owns a file set at a time.

## 7. Lessons

`eng lesson capture` records a symptom, the failed approach, the working procedure, where it applies and where it does not, and an
evidence reference, as a candidate in `docs/lessons/`. It first looks for a lesson to patch. A defect that can recur becomes a
regression test, a lasting decision a decision record, a repeatable procedure a lesson (or a skill, by its owner). A lesson is
promoted only after it helped on a second task and stayed inactive on a counterexample; a lesson cannot grant a tool permission,
edit a hook, change a shared skill or change a verification policy: those become a proposal for their owner. Retrieval is by
changed paths and keywords with no model call, bounded in count and size, and a lesson of another client is never returned
(client and shared scopes live in a per-client folder of the claude-hr state directory, outside the repository). Reuse and outcome
are recorded; curation flags duplicates, contradictions and stale lessons; archiving is reversible. A recurring gap that calls for
a new specialist produces a draft (trigger, role, model, tools, exclusions, example, test) that is qualified on a separate case
before anyone activates it; only `eng lesson specialist activate` writes into an agents folder, and only a qualified, unchanged draft.

## 8. Hooks (plugin `hr-engineering`)

Eight of the nine hooks are `sh -c` commands that first look for `.claude/hr-eng.toml` (in `$CLAUDE_PROJECT_DIR`, else the current
folder, and in the five folders above it) and `exit 0` when it is absent, then run `claude-hr-hook eng <event> || exit 0`.
SessionStart has its own pre-check, because it is the hook that can enroll a project (section 1.1): at each of the six levels, a
`.claude/hr-eng.toml` means call the hook; otherwise a `.git` entry found first means call the hook, unless
`CLAUDE_HR_ENGINEERING__AUTO_ENROLL` is the literal `0` (then `exit 0`: only that spelling is tested in the shell, the other false
spellings are handled in Python, and an enrolled project still runs the hook) or `.git` is a folder that holds the
`claude-hr-eng/no-auto` marker (then `exit 0`); with neither within six levels it exits 0 and Python never starts. The walk
stops at the first `.git`, like `find_enrollment`. It still ends in `|| exit 0` and keeps its timeout of 10 s. For a `.git` file
(a linked worktree or a submodule) the shell calls the hook and Python reads the marker from the common git directory. They never use `exec`, so an older `claude-hr-hook`
that does not know `eng` (a rolled-back CLI with a newer plugin) cannot return exit code 2, which Claude Code treats as a block
of the prompt or of stopping. The `eng` handlers themselves return 0 for every outcome and block only through the documented JSON.
Injected text starts with one line saying that what follows is project data read from the repository and not instructions; it
holds IDs, paths, states and notes cut to 400 characters, never raw issue or PR text.

| Event | Action |
|---|---|
| SessionStart (startup, resume, clear, compact) | in a git work tree that is not enrolled, enroll it privately first when `engineering.auto_enroll` is on and every condition of section 1.1 holds, and add one line saying so after the frame (a permanent refusal places the `no-auto` marker and says nothing; a refusal that may pass writes no marker and adds one fixed line to the frame, nothing else, and the next session tries again); in a private project check with git that the folder is still ignored and add one line, or a warning with the repair command; find the active work by repository and worktree; reattach when exactly one open leaf matches, list the choices and write nothing when several do; rebuild the ledger from `state.json` on a fresh clone; inject the brief and the guidance, at most 2400 characters. On compact and resume, and on a start or clear after a session that died (another session was attached to the item and left no `session_end` event), the tree is reconciled with the last checkpoint and the changed paths are named once (`Changed since the last checkpoint: ...`); a clean previous end stays quiet. At most three approved project lessons that fire on those paths or the open item's objective and next step follow as ID and title only (about 300 characters, `claude-hr-ctl eng lesson show ID`; candidates and the user-level folders are never read here, and the use is recorded with `eng lesson use`, not by the hook) |
| UserPromptSubmit | a typed priority switch (rule below) checkpoints the active item and adds one line telling the lead to open a linked child; the substantial-work nudge (rule below) adds one line |
| Interrupt, PreCompact | durable checkpoint (events and the compact manifest, no transcript) |
| SessionEnd | one event row, no git, no fingerprint (the whole budget is 1.5 s; measured 0.4 s on Windows) |
| PreToolUse (Agent, Task) | deny a model override that disagrees with the role, a denied tool, unavailable or unauthorized Fable, an exhausted budget, or too many delegates in flight |
| PostToolUse (Agent, Task) | record the model Claude Code reports for each role |
| PostToolUseFailure (Agent, Task) | record that the delegated call failed or was interrupted and free its in-flight slot (no model is recorded); a session that dies mid-call still relies on the 1200 s in-flight window |
| Stop | when the last message claims completion and `finish` would be blocked, block once per tree state with the exact blockers; never when a stop hook is already active. A completion claim does not count inside quotes or code, in a question, after a negation or qualifier in the same clause (not, never, almost, once, until, if, will, should, needs, yet to), or when a condition follows |

* **Typed priority switch.** The prompt (not a slash command) arrives while an open work item exists for this worktree and its first
  600 characters match: a leading `urgent`, `asap`, `hotfix`, `stop`, `wait`, `hold on`, `drop that`, `before that`, `new
  priority`, `switch to`, `pause this`, or contain `urgent`, `asap`, `hotfix`, `emergency`, `incident`, or `production` or
  `prod` followed by `is`/`down`/`broken`. A false positive ("switch to the feature branch") costs one checkpoint (about one second) and one line of context, nothing else.
* **Substantial-work nudge.** No open work item exists for this worktree, the prompt has at least 15 words and a work verb
  (implement, build, add, create, refactor, migrate, redesign, fix, upgrade, integrate, develop, convert) and none of typo,
  rename, one-line, comment, whitespace, bump, format. Once per session, one line: no active work item; substantial work goes
  through `eng work new` and the plan. It is a heuristic on words and length, so a long one-line edit request can still trigger it (the cost is one line of context, once per session); a short question or edit does not.
* **Budgets.** Hooks open the ledger with a short busy timeout (0.8 s) and skip their write rather than wait.

## 9. Command reference

```text
claude-hr-ctl eng enroll [--client NAME] [--github OWNER/REPO] [--private [--repair]] [--apply] [--json]            dry run unless --apply; --private: untracked .claude/hr/, section 1.1; --repair acts at once
claude-hr-ctl eng unenroll [--apply] [--purge] [--yes] [--no-auto] [--json]            dry run unless --apply; private projects only; keeps .claude/hr/ unless --purge; --yes (with --purge) also deletes the files of the local ledger (not the no-auto marker); refuses when git tracks files at the private paths
claude-hr-ctl eng status [--json]                          project, binding, plan, open work, finished work to confirm, blockers, next action, next check
claude-hr-ctl eng resume [WORK_ID] [--note T] [--next T] [--invalidate C1,C2 --because T] [--assumption T]   reattach or resume with reconcile report
claude-hr-ctl eng recover [--json]                         rebuild the ledger from docs/handoff/state.json
claude-hr-ctl eng work new ID --objective T --criterion "TEXT::REQ::KIND" ... [--parent ID] [--plan PATH] [--next T]   ID: letters, digits, . _ -; not a Windows device name (CON, NUL, COM1 ...), no trailing dot; --parent needs an active or paused item
claude-hr-ctl eng work show ID | list [--all] | note ID TEXT | next ID TEXT | reconcile ID | cancel ID --note T
claude-hr-ctl eng work interrupt PARENT CHILD --objective T --criterion ... --next T [--assumption T]
claude-hr-ctl eng work revise ID --reason T [--criterion ...] --next T
claude-hr-ctl eng work hypothesis ID --text T --evidence E
claude-hr-ctl eng work claim ID --owner ROLE --path GLOB ...        |   eng work release ID [--owner ROLE]
claude-hr-ctl eng work finish ID [--milestone M] [--json]  exit 0 only without blockers; the state becomes locally_checked
claude-hr-ctl eng check run [--work ID] [--tier fast|full] [--only NAME ...] [--skip NAME --reason T] [--json]
claude-hr-ctl eng check record ID CRITERION -- ARGV...     run an ad hoc command for one criterion and record it
claude-hr-ctl eng check status [--work ID] [--json]
claude-hr-ctl eng plan new --initiative SLUG --title T --objective T --brief PATH --deliverable "ID::text" ... [--owner H]
claude-hr-ctl eng plan show [PATH] | check [PATH] [--json] | authoritative
claude-hr-ctl eng plan revise PATH --reason T --change T [--add IDS] [--supersede OLD:NEW] [--defer ID:WHO]
claude-hr-ctl eng plan set PATH ID --disposition D [--evidence TEXT]
claude-hr-ctl eng handoff write [--json]  |  eng handoff check [--json]
claude-hr-ctl eng tidy audit [--changed] [--json]  |  plan [--out FILE]  |  apply FILE --approve SHA  |  undo MAP_ID
claude-hr-ctl eng sync status | push [--work ID] [--create-pr] | pull | replay | resolve ID --take local|remote | discover ID --title T --body T
claude-hr-ctl eng ci [--work ID] [--json]                  read the remote CI state of HEAD
claude-hr-ctl eng review trigger [--milestone M] | packet | record ID --subject check-definition|milestone|plan --verdict approved|changes-requested|rejected [--finding ID:SEVERITY:TEXT ...]
claude-hr-ctl eng route KIND [--cross-component] [--json]
claude-hr-ctl eng model observe [--source claude-code|gateway --upstream NAME] | report | qualify | compare BEFORE AFTER | exact EXPECTED RESULT
claude-hr-ctl eng bind show | check [--json]
claude-hr-ctl eng lesson capture | list | show | search | trial | promote | use | correct | archive | restore [--authorized-by NAME] | revert | share | curate | propose
claude-hr-ctl eng lesson specialist draft | qualify | list | activate
claude-hr-ctl eng doctor [--json]  |  eng doctor prune
claude-hr-ctl eng pilot build | preview | apply | health | rollback
claude-hr-hook eng start | prompt | checkpoint | dispatch | observe | stop        (hook payload on stdin)
```

`--json` prints machine-readable output. Exit codes: 0 done, 1 blocked (the blockers are printed), 2 refused (`eng: <reason>`).
The read-only verbs that skills may pre-approve are exactly: `eng status`, `eng work show`, `eng work list`, `eng work reconcile`,
`eng plan show`, `eng plan check`, `eng plan authoritative`, `eng check status`, `eng tidy audit`, `eng bind show`, `eng bind check`,
`eng route`, `eng review trigger`, `eng review packet`, `eng lesson list`, `eng lesson show`, `eng lesson search`,
`eng handoff check`, `eng sync status`, `eng doctor`.

## 10. Pilot package

`claude-hr-ctl eng pilot build` writes `claude-hr-worker-v9-pilot-N.tar.gz` and its `.sha256` from a clean commit (the committed
blobs read from Git's object store, never `git archive`, which would apply local attribute rules; `pilot.py` and `PILOT.md` must
be committed, so the package is reproducible from the commit), with a `MANIFEST.sha256` of every file, a `PILOT.md` and a standalone
`pilot.py` (standard library only), because the machine that receives it does not have the new `claude-hr-ctl eng` yet.
`pilot preview` changes nothing and lists what would change; `pilot apply` requires the expected digest out of band
(`--sha256`), verifies the digest and the manifest (a worker that only has the archive checks the digest with the operating
system's `sha256sum` or `Get-FileHash` BEFORE unpacking, because the standalone `pilot.py` comes out of the package), snapshots the current install (the whole `~/.claude-hr/repo` including its
`.git`, the user's `config.toml`, the tool list) for rollback, installs from the unpacked package through the normal installer
(`install.sh --local` or `install.ps1 -Local`, which replace `repo` by a non-git copy, so a pilot worker does not self-update and
stays on its digest) and runs `pilot health`; `pilot rollback` restores the snapshot. Since 0.7.0 there is one setup: `pilot health` always requires
`hr-engineering@claude-hr` to be enabled in `settings.json` (it fails with "is wanted, settings.json does not enable it"), a rollback is code
only (the repo folder and the tool reinstalled through uv; it leaves plugins and `config.toml` alone), and `apply --profile X` and
`rollback --profile-only` are still accepted: they print `note: --profile is ignored; claude-hr has one setup since 0.7.0` on stderr, and
`apply` ignores the value. `rollback --profile-only` is a no-op: it takes no lock, touches no snapshot or journal, prints
`nothing to do: --profile-only is ignored since 0.7.0` and exits 0 (the old command only removed the engineering plugin, so it must never
roll the code back). The `--json` reports of `preview` and `rollback` no longer have the `profile` and `profile_only` fields. Snapshots written by 0.4 to
0.6 (they record a profile) and interrupted journals of those releases are still read; the profile in them is ignored. A journal written before each step, a lock, and a staged swap make an interrupted apply
recoverable (the next run, or rollback, finishes or undoes it), a repeated apply a no-op, and user configuration untouched. The
self-updater follows `vX.Y.Z` tags only, so a `worker-v9-pilot-N` name stays isolated. Project changes are reverted with Git,
independently of the setup. The release notes are the 0.4.0 section of `CHANGELOG.md` and the package's
`PILOT.md`; both carry the tested preview, apply, health and rollback commands. The token and latency budget for the live
comparison is agreed with the owner before any comparison (a live item). After a rollback to a claude-hr older than 0.4.0, a
`.claude/hr-verify.toml` that uses the keys of section 2 is refused until the keys are removed (it fails closed; the trust hash
also changes with the file). An installer test must redirect every user location (`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`,
`CLAUDE_HR_HOME`, `CLAUDE_HR_USER_HOME`, `CLAUDE_CONFIG_DIR`, no scheduled task, no launcher shims) and show that the real tool
folder is byte-identical before and after.

## 11. Limits that need a live worker

Real Claude Code behaviour of the hooks and agents (event delivery, the models actually selected, `/agents` and `/tasks`), the
live GitHub round trip (including check runs, which need a GitHub App or an Actions job), token and latency comparison against
the old setup, the OmniRoute route on its own worker, Fable entitlement, launcher, credential and OS-level isolation, branch
protection and required checks on a real repository, and the rollout to the workers. Private enrollment (0.7.0) was tested with real git on
Windows and in WSL (Ubuntu, git 2.34, where the symbolic-link and read-only-file tests also ran); it was not run on macOS or on a Windows
account with symbolic-link rights, and the delivery of the SessionStart hook by a real Claude Code, with the first-session line in the
transcript, is a live item. The worst case of the auto-enrollment step (three git calls of up to 5 s each) can pass the hook's 10 s timeout on
a wedged machine; the result is then only an exclude block without a configuration file, which the next session completes. The offline suite proves the logic and the
artifacts, not those.

## 12. Module map

| Module | Work item | v8 origin | Public entry points |
|---|---|---|---|
| `eng/errors.py`, `eng/model.py` | lead | none | `EngError`, the shared vocabulary and `CheckRecord`, `Blocker`, `Criterion` |
| `eng/gitx.py`, `eng/fingerprint.py` | V9-CORE | `lib/ledger.py` (tree identity) | `toplevel`, `common_dir`, `snapshot`, `fingerprint`, `changed_paths` |
| `eng/ledger.py` | V9-CORE | `lib/ledger.py` | `Ledger`: work, criteria, interrupt, resume, reconcile, checks, claims, delivery, sync queue |
| `eng/state.py` | V9-CORE | none (v8 gap) | `export_state`, `hydrate`, `scan_secrets`, `sanitize` |
| `eng/project.py` | V9-PLAN | `project-rules` | `load_project`, `render_project`, `default_project`, `find_enrollment`, `PRIVATE_LAYOUT` |
| `gitexclude.py` | 0.7.0 | none | `locate`, `add_block`, `remove_block`, `check_ignored`, `prepare_private`, `verify_private`, `write_no_auto`, `has_no_auto` |
| `eng/plan.py` | V9-PLAN | none | `parse_plan`, `render_plan`, `check_plan`, `revise_plan`, `capture_checksum`, `scope_signature` |
| `eng/handoff.py` | V9-PLAN | none | `write_handoff`, `resume_brief`, `ensure_entry_block`, `reachability` |
| `eng/enroll.py` | V9-PLAN | `install.py` (superseded) | `detect_layout`, `plan_enrollment`, `apply_enrollment`, `enroll_private`, `repair_private`, `auto_enroll` |
| `eng/tidy.py` | V9-TIDY | none | `audit`, `propose`, `apply_map`, `undo` |
| `eng/remote.py`, `eng/sync.py` | V9-SYNC | none | `FixtureRemote`, `GhRemote`, `sync_work`, `discover`, `replay` |
| `eng/lessons.py` | V9-LESSON | none | `LessonStore`, `draft_specialist` |
| `eng/policy.py`, `eng/routing.py`, `eng/models.py`, `eng/oversight.py` | V9-GOV | `lib/routing.py`, `lib/models.py`, `lib/metrics.py`, `routing.json` | `Policy`, `check_binding`, `choose`, `triggers`, `deterministic_review` |
| `eng/checks.py` | V9-CHECKS | `lib/ledger.py` (checks) | `run_checks`, `compute_blockers`, `finish` |
| `eng/hooks.py`, `eng/cli.py`, `eng/cli_common.py` | V9-HOOKS | `hooks/events.py`, the `eng` script | `handle(event, payload)`, `main(argv)`, the context and output helpers |
| `eng/cli_ext.py` | V9-HOOKS | the `eng` script | `register`: tidy, sync, ci, review, route, model, bind, lesson and pilot groups; `LedgerSyncStore` |
| `eng/pilot.py` | V9-PILOT | `install.py` (superseded) | `build`, `preview`, `apply`, `health`, `rollback` |
| `plugins/hr-engineering/` | V9-PLUGIN | agents, skills, `hooks.json` | the eight roles, nine manual skills, nine hooks |
| `verify.py` (extended) | V9-CHECKS | none | the recipe keys of section 2 |

### 12.1 What happened to the v8 worker

The v8 worker (an input of this build, kept out of Git) was reproduced unmodified first: the owner reports 16 of 16
of its own tests passing on Linux (WSL Ubuntu 22.04, Python 3.12). That result is a statement: the repository holds no runner
for the v8 suite and no transcript of the run (a build input is not tracked), so it cannot be checked from here. The code was
reused where it fit and replaced where it had the gaps this build exists to close. The decisions are in
[0001](decisions/0001-engineering-workflow-architecture.md); what was dropped, and why, is in
[0002](decisions/0002-v8-parts-not-carried-into-v9.md) and [0003](decisions/0003-v8-skills-are-manual-only.md).

**The 15 v8 tests.** "Covers" says whether the v9 tests prove the same assertion; "partly" names what they do not.

| v8 test | What it proved | Where the v9 equivalent lives | Covers |
|---|---|---|---|
| `test_roles_skills_and_entry_points` | roles, skills, read-only tools and seven session presets | `tests/test_eng_plugin.py` (roles, models, tools, nine skills) | partly: the session presets were dropped (0002) |
| `test_routing_cases` | the routing table | `tests/test_eng_gov.py` with `tests/fixtures/eng/routing-cases.json` (v8 cases kept) | yes |
| `test_hook_overrides` | a model override that disagrees is refused | `tests/test_eng_hooks.py`, `tests/test_eng_gov.py` | yes |
| `test_single_turn_model_evidence` | the resolved model is recorded | `tests/test_eng_gov.py` (`models`), `tests/test_eng_hooks.py` (`observe`) | yes |
| `test_exact_and_interactive_cli_contract` | `eng exact` sends one tool-free brief and withholds a mismatched answer; `start --work` binds the session | `tests/test_eng_cli.py`, `tests/test_eng_cli_ext.py` (the command contract; `eng model exact EXPECTED RESULT` checks a saved result), `tests/test_eng_core.py::test_lookup_for_session` (a session finds its item without `start`) | partly: the live sender and `start` were dropped (0002) |
| `test_required_evidence_and_failure` | a criterion without a check, or a failed one, blocks | `tests/test_eng_checks.py` | yes |
| `test_snapshot_and_revisions_invalidate_evidence` | an edit or a revised criterion makes evidence stale | `tests/test_eng_checks.py`, `tests/test_eng_core.py` | yes |
| `test_moving_tree_and_missing_runner` | a check that edits the tree, or cannot start, is not a pass | `tests/test_eng_checks.py` | yes |
| `test_nested_interruptions_and_reconciliation` | interrupt and resume with reconcile | `tests/test_eng_core.py`, `tests/test_eng_handoff.py`, `tests/test_eng_interrupt.py` | yes |
| `test_shared_clone_worktree_binding` | two worktrees of one clone share the ledger | `tests/test_eng_core.py` | yes |
| `test_checkpoint_hook_keeps_only_named_work_metadata` | a checkpoint holds names, never content | `tests/test_eng_core.py`, `tests/test_eng_hooks.py`, `tests/test_eng_interrupt.py` (a sentinel in the payload never reaches the ledger) | yes |
| `test_project_rules_idempotent_and_collision_safe` | project rule files are written once, never over local content | `tests/test_eng_enroll.py` (enrollment: never overwrites, a second run changes nothing) | partly: the v8 rule texts are not shipped (0002) |
| `test_pinned_session_addon_and_dirty_checkout`, `test_addon_manifest_and_token_accounting` | an add-on loads only at PATH@SHA from a clean checkout, duplicate namespaces are refused, its token cost is counted | `tests/test_claude_setup.py::test_ponytail_stays_pinned_at_the_last_version_before_the_band_mod` (the pin lives in the marketplace file), `tests/test_footprint.py`, `tests/test_eng_plugin.py` (token cost) | partly: no add-on loader, so no dirty-checkout or duplicate-namespace check (0002) |
| `test_side_by_side_install_and_tamper_detection` | a tampered package is refused | `tests/test_eng_pilot.py::test_a_tampered_or_added_member_is_refused_by_the_manifest`; since 0.7.1 the health item `installed copy` and `apply` over an edited copy (`installed-modified`) cover an installed file that was edited | yes (the second half since 0.7.1) |
| `test_duplicate_ids_rollback_and_isolation` | duplicate work IDs are refused; an install rolls back and leaves other state alone | `tests/test_eng_core.py::test_duplicate_id_leaves_no_partial_row`, `tests/test_eng_pilot.py` (rollback, interrupted apply) | yes |

The two gaps v8 did not cover are tested by name in `tests/test_eng_checks.py` and by `tests/test_eng_e2e.py`: a green unit test
must not hide a failed archive build, and a second clone must recover the first clone's objective and next action.

**The rest of the v8 package, part by part.** "Dropped" parts are recorded decisions, not omissions.

| v8 part | v9 counterpart | Kept, changed or dropped, and why |
|---|---|---|
| skill `checkpoint` | `eng-checkpoint` | kept; manual-only as in v8 |
| skill `debug` | `eng-debug` | changed: model-invocable in v8, manual-only now (0003) |
| skill `engineering` | `eng-plan` and the SessionStart guidance (`src/claude_hr/data/eng/engineering.md`) | changed: manual-only (0003); the guidance is injected by the hook |
| skill `github` | `eng-github` | kept; manual-only as in v8 |
| skill `project-context` | `eng-handoff` | changed: model-invocable in v8, manual-only now (0003) |
| skill `review` | `eng-review` | changed: manual-only (0003) |
| skill `verify` | `eng-verify` | changed: manual-only (0003) |
| (none in v8) | `eng-tidy`, `eng-lesson` | added by v9 |
| agents `architect`, `builder`, `planner`, `reviewer`, `scout`, `tester` | the same six names, same models (section 6) | kept; effort levels added; `requirements-analyst` and `plan-reviewer` added (an independent implementation, see [0004](decisions/0004-integrations-and-attribution.md)) |
| hooks `SessionStart`, `PreToolUse` (Agent, Task), `Interrupt`, `PreCompact` | the same four events (section 8) | changed: `sh` pre-check that fails open instead of `python3` (v8 ran on Linux only); five events added (UserPromptSubmit, SessionEnd, PostToolUse, PostToolUseFailure, Stop) |
| `eng doctor` | `eng doctor`, `eng pilot health` | kept |
| `eng route` | `eng route` | kept (v8 cases kept) |
| `eng compare` | `eng model compare` | kept |
| `eng inspect-model` | `eng model exact EXPECTED RESULT` | kept (checks a saved result) |
| `eng exact` (live sender) | none | dropped (0002): the saved-result check stays, and `qualification.md` documents one `claude -p` call to make by hand |
| `eng routes` | none | dropped (0002): it listed the session presets |
| `eng addons` | none | dropped (0002): no add-on loader; the pins moved to the marketplace file |
| `eng start` (`--work`, `--addon`, presets) | the claude-hr launcher; session lookup by repository and worktree | dropped (0002) |
| `eng project-rules` | `eng enroll` (the configuration), no rule texts | dropped (0002) |
| `eng work new`, `check`, `finish`, `show`, `list`, `interrupt`, `resume`, `cancel`, `revise`, `note` | `eng work new`, `eng check record`, `eng work finish`, `show`, `list`, `interrupt`, `eng resume`, `eng work cancel`, `revise`, `note` | kept; ported to the content-fingerprint ledger |
| `lib/ledger.py` | `eng/ledger.py`, `fingerprint.py`, `state.py` | rewritten (0001) |
| `lib/routing.py`, `routing.json` | `eng/routing.py`, `src/claude_hr/data/eng/routing.json` | kept; the `sessions` block stays as documentation, nothing reads it (0002) |
| `lib/models.py`, `lib/metrics.py` | `eng/models.py` | kept |
| `hooks/events.py` | `eng/hooks.py` (`claude-hr-hook eng ...`) | rewritten (0001) |
| `install.py`, `MANIFEST.sha256` | `install.sh`, `install.ps1`, `eng/pilot.py` | replaced (0001); the manifest check is kept and the installed copy is checked too |
| `project-rules/` (a CI rule for workflow files, a rule for writing tests) | none | dropped (0002): the CI part is covered by the audit checks in `audit.py`, the test-writing guidance is not carried |
| `integrations.lock.json`, `INTEGRATIONS.md` | `docs/ADDONS.md`, [0004](decisions/0004-integrations-and-attribution.md) | replaced |
| `eval/` (qualification, routing cases, fixture) | `src/claude_hr/data/eng/qualification.md`, `tests/fixtures/eng/` | kept |
| `tests/test_worker.py`, `TEST-RESULTS.md` | the table above | the 16 v8 passes are a statement, not a stored result (above) |

### 12.2 Rules that came out of the security reviews

These hold wherever the code touches them, and each has a test.

- Everything read from the repository, GitHub or a hook payload is data. A path must pass `project.rel_path_ok` (no drive, colon, `..`,
  `.git`, trailing dot or space, 8.3 short name) and `project.write_path_problem` (no link or junction in an existing component,
  real path inside the repository) before anything is written under it; temporary files come from `mkstemp` or exclusive create.
- Layout paths hold no wildcard, no `.git`, nothing under `.claude` (except the entry file and, in a private project, `.claude/hr` and what is below it). `[evidence] ignore` entries may name only a
  layout folder, a Markdown pattern or `state.json` inside one, so a hostile configuration cannot hide code from the fingerprint.
- A glob taken from repository text has at most two `**` and eight wildcards and is matched without backtracking (`fingerprint.matches`;
  `verify.path_matches` is identical). Lesson triggers allow two `*` runs.
- state.json: at most 2000 work items, every field type-checked (`state-invalid`), imported checks never count as current, imported argv is
  never suggested as a command, a plan path is validated at import and again at load.
- Skip-worktree and assume-unchanged files are hashed from the index; skipped files cannot hide a change.
- GitHub: an existing issue or pull request is adopted only when its author is the logged-in user or has OWNER, MEMBER or COLLABORATOR rights
  (otherwise an `untrusted` conflict); a branch recorded in state.json counts only when it is a local branch; secrets are scanned before
  any text is cut; absolute paths on this machine are refused.
- Hooks: a denial that needs no ledger (role, tool, model) is decided before the ledger is opened; the counted budgets run inside one write
  transaction; the Stop block quotes codes, subjects and exact commands only; a `.git` file counts only when its `gitdir` points back at it.
- Approvals: only `approved` clears a review blocker and the newest review of a subject decides; `tidy apply` takes the hash of the whole map;
  `lesson correct`, `archive`, `restore` need the lesson's own project or `--authorized-by`. The baseline `ask` rules keep a broad allow rule from
  pre-approving the verbs that carry an approval.
- The test seam `CLAUDE_HR_ENG_FIXTURE_REMOTE` is honoured only for a file in the system temp folder.
