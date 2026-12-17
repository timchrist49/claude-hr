# Engineering workflow (`hr-engineering`, 0.4.0)

A workflow for substantial engineering work. At any milestone it answers five questions from the project itself: what
the user asked for, what is still missing, what actually passed, what changed during an interruption, and what the next session
should do. In a tracked project a developer on a second machine recovers those answers from Git after the first clone's checkpoint
was shared; a private project (0.7.0) keeps them on one machine, and since 0.7.1 `migrate export` can carry them to another.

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
| `.claude/hr-eng.toml` | `eng enroll`, reviewed like code (CODEOWNERS) | client id, layout, GitHub destination (`[github] repo`, and since 0.7.1 `required_checks` and `write`), providers, tools, model policy, budgets; an edit by Claude asks first (section 6) |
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
that machine: claude-hr does not back them up. Since 0.7.1 `migrate export` carries them (next paragraph), when a person runs it.
The recipe `.claude/hr-verify.toml` is a separate file, not part of the private folder: `verify enable` and
`verify init --write` list it in the clone's `info/exclude` (shared by its linked worktrees; a layout that `locate` cannot verify is
skipped and nothing is written) unless the project was enrolled the tracked way.

**Moving a private project (0.7.1).** claude-hr keeps a registry of the work trees it enrolled privately on this machine,
`state/eng-worktrees.json` in its state folder (schema 1; path, first seen, `origin` with credentials, query and fragment removed; at
most 500 entries; an entry whose folder is gone disappears when the file is read). It is written by every private enrollment and
`--repair`, by a successful `migrate import` into a work tree, and `eng unenroll --apply` removes the entry; a failure to write it never
breaks an enrollment and starts no git. `migrate export` (README, "Moving to a new machine") then collects, for every registered work tree that still
exists, still has claude-hr's exclude block and has `.claude/hr/` or `.claude/hr-eng.toml`, the regular text files below
`state/engineering/<slug>/` of the export, with an `index.json`. Every registered work tree gets its own slug: the first 12 hex digits of
a SHA-256 of the normalized `owner/name` of `origin` (any host, case-insensitive; none when there is no origin) and the folder name, then `-`
and the registry id of the work tree in hex (at least 4 digits). The id is always there, so a second clone that appears later changes
nobody's slug, and no work tree is left out for sharing an origin; an export of 0.7.0, whose slug is the 12 digits alone, still imports. Each row of the registry carries an integer
`id`, set at its first registration and kept when the row moves to the end; rows of 0.7.0 get theirs lazily, in file order, by the next
registry write or the first export (so an export writes the registry file once, also on `--dry-run`). The export summary lists each work tree
(name, cleaned origin, file count; the first 30) before you confirm, because plans that name a client leave the machine; `--no-engineering`
leaves all of it out. The same secret scan and size caps as for other text apply, and a file that looks like it holds a credential is
withheld and listed by pattern name. `migrate import` finds the target clone by origin among the registered work trees, or by
`--engineering-map SLUG=PATH`; an export without an origin goes to the one registered work tree with the same folder name **that has no
origin either** (or to the folder you name), never into a clone that has an origin. Several clones for one export, or several exported
trees for one clone, are never guessed, whatever their origins say: the problem line names the slugs and asks for the map. A tree with no clone is skipped with
`no local clone found for NAME: clone it and enroll it (run claude-hr once in it; with auto-enrollment off run claude-hr-ctl eng enroll
--private --apply in it), then import again, or name the folder with --engineering-map SLUG=PATH`. With `--apply` it writes only into a git
work tree, after `gitexclude.prepare_private` has written the exclude block and git has confirmed that both paths are ignored. A new file is
created exclusively (`O_EXCL`, mode 600, a half-written file is removed), so one that appeared after the plan is kept and its incoming copy
goes to `<review folder>/incoming/engineering/<slug>/`; an existing differing file stays the same way. **`.claude/hr-eng.toml` from an
archive is never written by an import, in any state** (not over a file you edited, not over an unedited stub, not when none exists): it is
the project's boundary (providers, denied tools, GitHub repository, budgets), so the incoming copy always goes to the review folder (the plan
marks a new one `new->review only`). The import prints a copy command (`cp`; Windows `copy`) only when the local file is missing or is the
unedited enrollment stub; for a file you edited it prints a compare command (`diff INCOMING LOCAL`; Windows `fc.exe "INCOMING" "LOCAL"`)
and says to merge by hand; for a folder, a link or a blocked path it prints no command and says to look at it by hand. No command is
printed for a path with any character outside printable ASCII (typographic quotes included) on any system, and on Windows not for one with
`$`, `%`, a backtick or a double quote: the line then says to copy by hand from the review folder. The one exception to "never overwrites"
is an unedited enrollment stub that is not that file (an empty `CURRENT.md`,
the README files of handoff, lessons, plans and decisions, the plan template), which the incoming file replaces atomically as a
compare-and-swap: the stub is looked at again just before the replace, and a file that changed meanwhile is kept (`changed while importing:
your file was kept`, the incoming copy goes to the review folder); the summary says `replaced a stub` or `kept your file`. The import
does not advise `eng handoff write` (that would write the handoff of a clone whose ledger has not seen `state.json`). Instead the summary
ends with **one line per clone that received plans**, saying what comes first: *not enrolled* (the clone has no `.claude/hr-eng.toml`: copy
the reviewed file, or run `eng enroll --private --apply`, then `eng recover`), *only the enrollment stub* (copy the reviewed file first,
then `eng recover`), *your own file* (`eng recover` there now), or a `.claude/hr-eng.toml` that is a link, a folder, a device or unreadable
(it is never opened: inspect it by hand, then enrol, then recover). The line says `(the command printed above)` only when a copy command
was printed, otherwise `copy the reviewed file by hand from the review folder`, and an archive with no boundary file for that clone gets
only the `eng recover` or `eng enroll --private --apply` step. A clone where one file failed after another was written is told so (`the
restore is partial`). Then run `claude-hr-ctl eng recover` in the clone and `eng status`; a new session rebuilds the ledger from the
restored `state.json` by itself only while the ledger has no work items at all. `eng handoff write` itself loads an empty ledger from
`state.json` first and refuses (exit 2) when `state.json` lists valid work IDs the ledger lacks, so it cannot overwrite them: when `eng
recover` can take the file the message says to run it first; when the file cannot be read into the ledger (a bad field, a bad ID next to
valid ones, a newer schema) it names the path and the reason and says to repair the file or, for a newer schema, to upgrade claude-hr;
**deleting `state.json` is never the remedy** (it drops those work items too). An entry whose id is not a valid work ID does not count as
a missing item. Links, unsafe paths and tracked files are refused or never
touched. A malformed index, a slug that is not 12 lowercase hex digits (or those and `-` and 4 to 8 hex digits), or a path that is absolute, has `..`, a drive letter or a backslash,
names `.git`, or is not `.claude/hr-eng.toml` or below `.claude/hr/` refuses the whole import before anything is written. A clone joins the
registry through an import only when a file was written or replaced there, or when it was registered already. The importing machine needs
claude-hr 0.7.1 or newer (an older importer drops `state/engineering/` without a word); with auto-enrollment off, enroll the new clone by hand
before importing. Limits: only work trees that claude-hr enrolled on this machine travel (a hand-made `.claude/hr` does not), a work tree that
was moved on disk leaves the registry until it is enrolled or repaired again (or its next session start registers it), a work tree that
0.7.0 enrolled enters it at its next session start under 0.7.1 (one small file read, nothing written when it is registered already) or with
`eng enroll --private --repair`, the ledger in `.git` is not carried (`eng recover` rebuilds it from the `state.json` that is), and the registry is
written without a lock, so two sessions that start in two repositories at the same instant can lose one entry. Owner proposals that `eng lesson promote` writes (`lessons/proposals/`) are untracked local files in a
private project and no review path carries them to the owner; migrate moves them, which is transport and not review (decision
[0005](decisions/0005-private-mode-keeps-plans-local.md)).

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
  requirements intake, plan-review-due) gate root items only. Which review clears it is in section 6 ("Oversight").
* **Completion codes that are not in `model.BLOCKER_CODES`** (0.7.1; that set is pinned by the plan tests). They come from the
  modules that compute them, and `finish` treats them as blockers where this list says so:
  `PLAN_DONE_WITH_OPEN_REQUIREMENTS` (`plan.py`: the plan's front matter says `done` or `complete`, in any case, while a requirement is
  open or in-progress; it flows through the plan blockers, so it gates root items); `REQUIREMENT_WITHOUT_CRITERION` (`checks.py`: a root
  item that links a plan with `--plan` is blocked while an open or in-progress requirement of that plan is named by no criterion
  (`TEXT::REQ::KIND`) of a work item **of that plan**, one that is not cancelled: it is judged per plan file, so another plan's `R2` does
  not cover this plan's `R2`; an item that links no plan counts for the plan of its nearest ancestor that links one (a child made with
  `eng work new --parent` and no `--plan` inherits it), and with no such ancestor for the authoritative plan, or for any plan when the
  project has none; a deferred, superseded or dropped requirement is exempt; an item without an explicit link is not judged by this rule, and `eng plan check`
  prints it as a non-blocking `finding` line, also in `--json`; the blocker's fix names the commands: `eng work new ID --objective T --plan
  PATH --criterion 'TEXT::R2::acceptance'`, or `eng work revise` on the item that delivers it, or a deferral by the owner); the review
  findings `REVIEW_EVIDENCE_NOT_DONE` and `REVIEW_NO_NEXT_ACTION` (`oversight.py` computes them, `checks.py` applies them): they block a
  root item only when it links its plan with `--plan` **and** that plan was materially revised, that is a quarter of the requirement IDs
  changed or three revisions counted, from the plan revision of the item's last recorded plan review (`eng review record ID --subject plan
  --verdict approved`, with an observed reviewer, a plan reviewer that read the plan, or `--independent-evidence`; only an approving review
  that is not `self_approved`, not imported, not dated in the future and about this plan counts (one recorded on another item of this work
  tree that links the same plan counts too), and it clears them for the plan as it is then; a review recorded before 0.7.1 carries no
  revision and covers the revisions dated on or before the day it was recorded, never a later one, or every revision so far when the
  plan's revision log cannot be read), else from the plan revision of the item's first executed check
  (the revision the item started from counts as one). Otherwise, and for an item with no plan link, they are printed as `warning:` lines. The
  scope-change review trigger counts revisions the same way. `REVIEW_UNCLAIMED_FILES` never blocks and is advice only: no requirement has a
  Files list, so on the finish path it does not fire. A recorded plan review also clears `REVIEW_REQUIRED` for the trigger; fix the plan
  with `eng plan set ... --disposition done --evidence TEXT` or write a next action. `REVIEW_REQUIRED` itself is in `model.BLOCKER_CODES`.
  The Stop hook applies the plan, coverage and criteria blockers but not the review triggers or findings, and its message says that `eng
  work finish` may block for more. `RECIPE_BUILD_NOT_CHECKED` (`checks.py`, a warning that never blocks: a build or package check with no
  `produces`, or that no other check lists in `needs`; shown by `eng doctor` as `warn` and as a `warning:` line of `finish`, with the exact
  fix: `produces = "{out}/ARTIFACT"` and a `[[full]]` smoke check with `needs = ["NAME"]`).
* **Finish without a recipe.** A root item in a tree with no `.claude/hr-verify.toml`, or whose trusted recipe has no `test`, `build` or
  `package` check (lint only), still finishes: no blocker is invented and no build is run. The result carries the notice `locally_checked on criteria only: no trusted verification recipe covers build, test or
  package, so a broken build is not detected` (`checks.CRITERIA_ONLY_NOTICE`; also `--json` key `notice`, a ledger event `criteria_only`, and a
  line under Blockers of CURRENT.md while the item stays `locally_checked`; a hotfix child gets none). The guarantee below that a green unit test
  cannot hide a failed build holds when the project has a trusted recipe with a build check; without one this notice is the only
  safeguard.
* **Imported evidence** (loaded from `state.json` in another clone) is shown with its source and is never counted by `finish`. An
  evidence row also records the revision of the plan the item links, else of the authoritative plan of an enrolled project, else 0.
* **Delivery is separate.** `finish` only reaches `locally_checked`. The candidate commit, CI, merge, release and deployment are
  five facts in the ledger, set from remote facts by `eng sync` and `eng ci` (or by hand with a URL), and `eng delivery show [--work
  ID] [--json]` prints them from the ledger without a GitHub call. CI is read for the commit from GitHub, never written into a
  tracked file (a commit cannot contain its own hash): since 0.7.1 `state.json` and CURRENT.md carry no CI fact at all, and CURRENT.md
  says where to look. How CI, required checks, release and deployment are read is section 5.
* **Regression tests for the v8 gaps.** `tests/test_eng_checks.py` keeps the cases v8 handled (a missing build criterion blocks,
  an entry point added makes the archive pass, an edit makes evidence stale) and adds the two it missed: `finish` must not
  accept a green unit test while the required archive build failed (even when nobody registered the build as a criterion, given a trusted
  recipe with a build check; see "Finish without a recipe"), and a second clone must recover the first clone's work from the shared handoff.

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
  the log or a scope hash mismatch (`PLAN_REVISION_UNLOGGED`), a tampered capture (`PLAN_CAPTURE_TAMPERED`), and (0.7.1) a plan whose
  status is `done` or `complete` while a requirement is open or in-progress (`PLAN_DONE_WITH_OPEN_REQUIREMENTS`, subject: the open IDs).
  It also prints, without changing the exit code, a `finding REQUIREMENT_WITHOUT_CRITERION ID: ...` line for each open or in-progress
  requirement that no criterion of any non-cancelled work item names (`--json`: a `findings` list). Whether the natural
  language request means what the capture says needs independent judgment: the plan reviewer reads both, and an unresolved
  question stays visible. Whether a captured plan means what the request meant is judged by the plan-reviewer agent or the owner; the
  tool checks only hashes and coverage.
* **`eng plan refresh [PATH]`** (0.7.1) writes the Work items table (Work ID, objective, state, parent, next action: the ledger's rows
  replace rows of the same ID, other rows stay) and the generated block of Latest evidence between `<!-- eng:evidence ... -->` and
  `<!-- /eng:evidence -->` from the ledger, for the items linked to the plan (or unlinked ones, when the plan is authoritative): per
  item the state, the requirements its criteria cover, how many criteria pass now, and the PR and issue URLs (an `https` URL as
  stored, or `#N` turned into `https://github.com/OWNER/NAME/pull|issues/N` when `[github] repo` is set). It never writes CI state and
  needs no plan revision. Only the Work items table and the Latest evidence block change; the rest of the file is written back byte for
  byte, and a second refresh changes nothing. The ledger's words are data and are made safe before they reach a tracked file: whitespace
  is collapsed to one line, a backtick becomes a quote, `[` and `]` become `(` and `)`, `<` becomes `&lt;`, and in an objective or next
  action a token that is a requirement, deliverable, added or deferred ID of this plan becomes `R-1` style (ordinary words such as `EC2`,
  `UTF8`, `SHA256` and work IDs such as `W12` stay as the ledger wrote them; the evidence lines keep `covers R1` on purpose), so a refresh can
  never make `PLAN_REF_BROKEN` or invent a requirement reference. A cell or an evidence line that holds a secret shape or a machine
  path (the scans of `state.json` and CURRENT.md) is replaced as a whole by `[withheld]` and counted: the count is printed, and `withheld` is in
  the `--json` output only when it is above 0. Without a ledger it exits 2 (`nothing written` with exit 0 when no item is linked). It runs only when someone calls
  it: no hook and not `eng handoff write` calls it, because that would write a tracked plan file as a side effect.
* **One plan format.** The existing `hr-plan` skill and the checkbox `_template.md` stay valid for small changes. An initiative
  with more than one deliverable uses this format (`_template-initiative.md`); the checkbox steps of the older format live in the
  work items and the Next action. `eng tidy audit` reports two plans for the same initiative as a duplicate.

## 4. Sharing across clones

`docs/handoff/state.json` (schema 1) holds only metadata: work items (id, parent, objective, state, revision, next step, worktree
label, links), criteria, the revision history, the last 20 events with notes cut to 400 characters, the latest check record per
criterion or recipe check (no output text), delivery states (never CI), failed hypotheses, pending synchronizations, observed models per role, and the last
checkpoint's compact file manifest (names, no content). It never holds a transcript, an environment variable, an absolute path, a
token or an output log; `state.export_state` scans every string for secret shapes and refuses to write when one is found. A fresh
clone runs `eng recover` (or just opens a session: the SessionStart hook does it, and so does `eng resume`, but only while the clone's ledger has no work items at all; otherwise run `eng recover`): the ledger is rebuilt from `state.json`,
imported evidence is marked `imported`. Neither `eng recover` nor the session start talks to GitHub: `state.json` never holds a CI
fact (it belongs to one commit and would read as current at the next one), so the recovered ledger has none, and `eng ci` or
`eng sync pull` reads the actual CI state of the current commit when GitHub is reachable. Files
that were never pushed, and the ledger of a lost machine, need a separate backup: the handoff states its last synchronized
revision, and `eng handoff check` reports a committed handoff that is behind the ledger.

**Failed hypotheses** travel since 0.7.1: `state.json` holds the last 20 per work item (the 20-event window would drop them), and a
fresh clone imports them through `ledger.hypothesis` (a hypothesis with the same text and evidence, compared after whitespace is collapsed,
is not imported twice, and one whose text or evidence is empty after that is skipped without stopping the import; the original timestamp
is not kept, the import stamps the current time); they are shown in CURRENT.md under "Failed approaches (shown for context, not
evidence)" and in the resume brief, and never count as a check. Only the hypotheses of open items and of items finished or cancelled in the
last 14 days are shown, newest first, at most 8, each capped; the session brief shows 2 of them and CURRENT.md 3.

**A stale handoff is reported.** `eng handoff check` exits 1 and prints `stale: ...` (JSON key `stale`, also without a ledger) when the
plan's Next action or the Next action section of CURRENT.md names a work ID whose item is `locally_checked` or cancelled (the whole token
must match; an ID that is a plain lowercase word, such as `release` or `docs`, is ignored; it is a heuristic, so a sentence that names
finished work in passing, such as `W1 is merged; continue with W2`, is still reported), or when CURRENT.md was generated more than 7 days (`STALE_DAYS`) before the newest of the last 200 commits that touched a
non-documentation file. A `state.json` that 0.7.0 wrote (no `hypotheses`, with a CI fact) is not reported as behind: nothing needs to be
rewritten after the upgrade. The SessionStart brief shows `Stale handoff: ...` for the work-ID case only (a hook runs no git; the line
ranks below the Work line), and `eng
handoff write` rewrites CURRENT.md when its Generated line is older than 7 days even if nothing else changed. CURRENT.md states no
CI result; it says `Delivery: CI state is not stored: look it up on the PR (or run claude-hr-ctl eng ci)`, and lists the PR and issue
URL of each open item.

A private project (section 1.1) does not share through Git: its `state.json` stays under `.claude/hr/handoff/`, untracked, so a
fresh clone starts without the plans and the handoff and has only the ledger of its own clone, unless a person moves them with
`migrate export` and `migrate import` (section 1.1, "Moving a private project"; the ledger itself is not carried, `eng recover` rebuilds it
from the `state.json` that is). The ledger in `.git` of the first clone survives `git clean`, not a new clone.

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
              "delivery": { "candidate"|"merge"|"release"|"deploy": {"state", "ref", "detail"} },       never "ci" (0.7.1)
              "hypotheses": [ {"text", "evidence", "at"} ]                                       the last 20 failed hypotheses
              "checkpoint": {"head", "fingerprint", "files" (path to blob id), "note", "at"} } ],
  "sync": { "last_synced_revision", "pending": [ {"key", "work", "op", "state"} ], "conflicts": [ {"work", "detail"} ] },
  "models": [ {"role", "requested", "resolved", "input_tokens", "output_tokens", "cache_read", "cache_write", "source"} ],
  "ids_seen": [ plan IDs ever recorded, sorted ] }
```

Keys are sorted, the file is LF with a final newline, and there are no absolute paths. The objective, the requirement
dispositions and the plan's next action are not in `state.json`: they live in the plan, which a fresh clone reads from its own
files (`resume_brief` takes both).

## 5. GitHub reconciliation

`eng sync` links a work item to its issue, branch and PR and reads the CI state of the commit against the required checks (below). It only writes to the repository named in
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
idempotency key built from the base revision, the work ID and the intended operation, except on a clone whose GitHub account is pinned
(section 6): there a write refuses with `ACCOUNT_UNREADABLE` while `gh` cannot say who it is, and nothing is queued (reads and local work
are unaffected; an offline write queue for pinned clones is not built). The managed section ends with a digest
comment (`<!-- claude-hr-eng:digest=... -->`, 16 hex characters of what was written): a section whose text no longer matches its
digest was edited by a person. Milestone evidence goes into the managed
section of the PR (a GitHub check run needs a GitHub App or an Actions job, which is a live item); CI state is read from the
checks of the PR head. Automated tests use `FixtureRemote` and a fake `gh`; a live GitHub result is a separate pilot item.

**Required checks and CI state (0.7.1).** Which checks are required comes from `[github] required_checks = ["build", "test"]` in
`.claude/hr-eng.toml` (at most 64 names; default empty). While that list is empty, `eng ci` and `eng sync` read the required status
checks of the base branch's protection and rulesets through `gh api` (the token has to be allowed to read them; any failure means no list
is known). The state is then: a required check missing, queued or running = `pending`; one that failed, was cancelled, timed out, was
skipped or ended neutral (a stale conclusion counts as neutral) = `failure` (`eng ci` exits 1; it exits 0 while pending); every
required check successful = `success`; with no required list known, `unknown` when nothing reported or a reported check was skipped or
neutral, and `success` with the detail `no required checks configured` only when everything that reported succeeded. A skipped or neutral
required check is a failure here on purpose (a skipped required build must not leave a release open), which is stricter than GitHub's own
merge rule that counts it as passing. `eng ci` prints `required checks: NAMES (configured|protection)` or `none known`, and with no list known
and an `unknown` state a hint to list `[github] required_checks` or to protect the branch; its `--json` has `required_checks`,
`required_source` and `required_dropped` (always 0: no name is left out); the latest re-run of a check wins. A configured check name
is 0.7.0's: it starts with a letter, digit or `_` and may hold any text up to 200 characters in all (`Lint & Test` and a name with an en
dash load) except control characters and invisible or bidirectional format characters, which the config file refuses at load. The names
from branch protection and rulesets are never dropped: they are compared exactly with what the checks reported, so a required check
that is not plain text can still hold CI pending; only what is shown (`eng ci` text and JSON, the CI detail) is made safe: control
characters are removed, non-ASCII characters appear as `\uXXXX` and a long name is cut. An `unknown` CI of another commit
replaces the CI fact stored for an older one; for the same commit (or none) an unknown never replaces a known state.

**Release and deployment (0.7.1).** `eng ci`, `eng sync push` and `eng sync pull` also record, in the ledger (source `github`), the
`release` stage and the `deploy` stage, each absent when unknown (an unreadable GitHub never erases a recorded stage). They are read **only
through the work item's own pull request**: its merge commit, else its head. `release` is `tagged` when a git tag points at that commit and
the pull request's base branch (`origin/<base>`, else the local branch of that name; no fallback to `main` or `master`) contains it, with the
tag as `ref`, and `published` or `draft` when GitHub also has a release for that tag (`ref`: the release URL); a tag on a commit that base
branch does not contain is not a release, and the tag has to be local (`git fetch --tags`). `deploy` is the latest status of the newest GitHub
deployment of that commit (`state`: the status, `ref`: the environment). An item with no pull request has no release or deploy fact (the
ledger has no base commit to prove that the item changed one), so a direct push to the default branch gets none until a pull request
exists; a value recorded earlier is kept, and one that an earlier build stored wrongly is not cleared. `eng ci` reads HEAD, and applies it
only to an item whose own pull request it can show is about HEAD. **Which pull request is an item's**, in this order: (1) its sync link;
(2) the pull request of the checked-out branch when the item's recorded branch is the checked-out one, or when you name the item with
`--work ID` (which lifts only rule 3, never a recorded branch: an item recorded on another branch is kept with `its branch is X, not Y`);
(3) that same pull request when the item is the sole one. The sole item is the one active or paused item here (not when another item
recorded this branch: a new open item never takes a branch another item recorded); with none active or paused, it is the
**newest-updated finished root item** (a child never counts, older finished items do not block it) that has no branch, no pull request and
no sync link, so a plain `eng ci` after `eng work finish` and `gh pr create` stores the pull request's delivery on that item and records
the branch on it, and the next plain run knows whose branch it is. A branch name that `gh` is not asked for (`issue#12`, `feat+x`, non-ASCII)
counts as no pull request, not an error; the required checks are those of the pull request's base. `--work ID` must name an active,
paused or finished item of this work tree: a cancelled item or one of another work tree is refused with one line (code `bad-work`) and
nothing is read or stored. `eng ci` stores HEAD's candidate and CI for an item whose pull request is at HEAD (or on HEAD's branch) and for
an item with no pull request that it chose; an item it did not choose (several open items here, not named, no link, not its branch)
stores nothing at all (no `merge none`, no candidate, no CI) and prints `ID: not this commit, candidate and ci kept (several open items
here: name one with --work ID)`, a hint that appears only with two or more open items; finished items that were not chosen are not listed.
An item whose own pull request is at another commit or branch keeps its candidate and CI but still gets merge, release and deploy read
from that pull request (`ID: not this commit, candidate and ci kept; merge, release stored from its pull request (why)`), and so does an
item whose linked pull request cannot be read now (GitHub unreachable): that is not recorded as `no pull request`. A chosen item on a
detached HEAD is kept (`detached HEAD: no pull request lookup`) and keeps its stored merge, release and deploy. The JSON has
`not_this_commit` and `branch_only` (true when every item was skipped: the CI, merge and release shown then describe the checked-out
branch only, and the text says so). An item with no pull request has `merge=none` and no release or deploy. After a sync the candidate
commit is the pull request's head, which wins over a stale candidate that `eng ci` stored. `eng delivery show
[--work ID] [--json]` prints the five stages (candidate, ci, merge, release, deploy), `-` for an absent one, from the ledger.

**Finding the record, milestones and the write switch (0.7.1).** To find the record of a work item that has no linked issue, `GhRemote.find_issue`
looks first at the issues that carry the one repository label `claude-hr-work` (every record gets it when it is created; the label is made
once per run and dropped silently when the token may not create labels; the work ID is only in the body marker), listed to the end (at most
100 pages of 100) with no index delay, then asks the search API for the marker, then reads the plain list (10 pages of 100). A record made by
0.7.0 has no label: it is found by search or the list and gets the label with its next update (one more write, action `issue:label #N`). Search
is limited to 30 calls a minute and indexed with a delay. A 429 or 5xx answer of the label lookup or of the search falls through to the next
way; no answer at all (no network, a timeout) stops the search and the write is queued. A failure after the first page of the plain list also
queues the write instead of falling through, because a second record would be made on a half-read list. **Limits:** the plain list
reads at most 1000 issues, so in a repository of more than 1000 issues a record is found only through the label or the search: a
retry after a lost create response, made while both of those fail (a rate limit or a server error), can open a second record, and
a record without a label that is older than the newest 1000 is not found when search is unavailable. Making a failed label lookup queue the write
would queue every write whenever the label lookup is rate limited, even in a small repository, which was judged worse. `--milestone NAME` (1 to 60 characters of letters,
digits, space and `. _ : / -`) on `eng sync push`, `replay`, `resolve` and `discover` is shown in the record as `- Milestone: NAME`
and stored on a ledger event `github-write` (on `discovery` for `discover`; `sync replay` records one event per work item, holding only that
item's actions, and none for an item that wrote nothing); a write without it records none and removes the line at the next write. `[github] write = false` (rendered only when false; default true) makes those four commands refuse with `sync-write-off` (exit
2) while `sync status`, `sync pull`, `eng ci` and `eng delivery show` keep reading. Editing `.claude/hr-eng.toml` is a managed `ask`
rule (section 6). All of this was tested against a fake `gh` only (section 11).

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
  `[tools] deny` stops a role whose tools include a denied one. What the offline tests show is that the selector maps a stated `tiny`
  kind to the lead (`tests/test_eng_gov.py::test_one_line_edit_stays_with_lead`, even under a denied tool, unavailable Fable or a spent
  budget); whether a live model classifies a one-line edit as tiny and does not delegate has not been observed (live items L1 and L5;
  `qualification.md` asks for zero delegates in `/tasks`).
* **Every delegated agent is bounded (0.7.1).** The hook judges every Agent or Task dispatch, not only the eight roles, but the bounds
  reach an agent outside the plugin (Explore, general-purpose, another plugin's agent) only where the project **set them itself**: the
  Fable authorization always applies; `[budget] max_parallel` and `max_escalations`, `[providers] allow` and `[tools] deny` apply to such an
  agent only when they differ from the packaged default (`max_parallel` 3, `max_escalations` 2, `allow` anthropic and headroom, an empty
  `deny`). Enrollment writes every key, so a value **equal** to the default counts as not set: set another number to bound ordinary
  agents (a documented limit). The plugin's own roles are always bounded. A bounded agent that is not a role counts as a parallel worker; a
  request for model `opus` or `fable` counts as a paid escalation (a `haiku` or `sonnet` request, or no request, never does); with a
  non-empty `[tools] deny` every such agent is refused because its tools are unknown, except the read-only `hr-core` agents `explorer`,
  `log-triage` and `security-reviewer` (tools Read, Grep, Glob), unless the deny list names one of those tools, so the baseline security
  review keeps working (the exemption trusts the `subagent_type` name `hr-core:explorer` and so on: whether a project agent file or
  another marketplace's plugin can register an agent under one of those names was not settled without a live Claude Code, and such an agent
  is outside what claude-hr checks); a committed `.claude/hr-eng.toml` with any `deny` entry therefore switches ordinary subagents off, which is the
  design (review that file like code). Counting: parallel workers are summed over every open work item of the tree and the hook's own flight
  record; paid escalations are those of the session's own work item (a session with no item: its own paid dispatches of the last 20
  minutes), so another item's consult does not use this one up; `eng route`, which has no item and no session, sums everything. The hook and
  `eng route` count with one function (`hooks.dispatch_counts`). A dispatch the hook asked about counts in flight for 60 seconds, and as an
  escalation or as an independent reviewer only after a later `PostToolUse` shows it ran, so a declined ask does not lock delegation. An
  agent whose `PostToolUse` never arrives stays in flight until the stale-dispatch cutoff; whether Claude Code reports a background agent
  (`run_in_background`) when it is launched is not verified, so `max_parallel` counts foreground delegates until they report back and a
  background agent may be counted only for that moment. When `[providers] allow` was changed by the project, is not empty and the session's
  provider class (read from the launcher environment) is not in it, the dispatch **asks** and never denies: the reason names the class and
  `[providers] allow in .claude/hr-eng.toml`; the lead's own model requests are not gated. An `architect` dispatch asks, with `record the
  failed hypotheses first: claude-hr-ctl eng work hypothesis`, when the session's item has no failed hypothesis and no scope-change trigger
  is open (conflicting evidence and milestones are not visible to the hook).
* **Bind.** `eng bind check [--work ID] [--pin-account]` compares the real session (repository root, `origin`, provider variables, GitHub
  account) with the binding in `.claude/hr-eng.toml`; `--work ID` also requires the work tree that item was opened in (SessionStart does not
  compare the worktree of an item). SessionStart does the part that needs no network and no git process: one line `claude-hr binding
  MISMATCH (...)` names an `origin` mismatch (read from `.git/config`, only when `[github] repo` is set), a working directory outside the
  work tree and, only when the project changed `[providers] allow` from the packaged default, a provider-class mismatch, with
  `claude-hr-ctl eng bind check`; it only reports. The GitHub account is compared by `gh api user --jq .login` (10 s timeout; empty means
  unknown; never run in a hook). **Only GitHub writes** pin and check it: `eng sync push`, `replay`, `resolve` and `discover` call it after the
  cheap `[github] write` check; the first write that can read the account pins it in the ledger (`bind.gh_account`, trust on first use) and
  prints one line on stderr, before the write runs; with a pin, a write through the real `gh` transport refuses with `BINDING_MISMATCH` when
  `gh` is signed in as another account, and with `ACCOUNT_UNREADABLE` when `gh` cannot say which account it is (fail closed: `gh` missing,
  not signed in, offline or too slow; nothing is written and, also offline, nothing is queued; the way out is `gh auth status` and a retry,
  or `bind check --pin-account`, which a person approves). With nothing pinned and nothing readable a write goes on. `sync status`, `pull` and `ci`
  never pin, never check and never start `gh` for this. A plain `eng bind check` only **reads** the pin (it writes none, and says `none
  pinned yet` when there is none); `--pin-account` pins, or re-pins, the account `gh` is signed in as now (it needs `gh` to know the account,
  else it refuses with `no-account`). The binding that `eng status` reports leaves out the packaged `[providers]` list unless the project
  set it (as SessionStart and the dispatch hook do); `eng bind check` still compares with it. `eng bind check` and `eng status` print (JSON key `enforcement`) what is enforced and what is advice
  (`policy.ENFORCEMENT`, pinned by a test; decision [0006](decisions/0006-enforced-versus-advisory.md)):

  | Dimension | Level | How |
  |---|---|---|
  | client label | advisory | a label for lesson scoping and the handoff; nothing compares it with the session |
  | repository and worktree | reported at session start | SessionStart names an origin, working-directory or provider mismatch in one line (the provider only when `[providers] allow` was changed; it does not compare the worktree: `eng bind check --work ID` does); nothing stops the session |
  | provider | asked at agent dispatch | when `[providers] allow` differs from the default (anthropic, headroom), an Agent/Task call on a route outside it asks a person first; the lead's own requests are not gated |
  | tools deny | only for delegated agents | any `[tools] deny` entry refuses every delegated agent whose tools are unknown (every agent that is not an hr-engineering role or a read-only hr-core agent); the lead's own tools are governed by Claude Code permission rules |
  | GitHub destination and account | enforced for GitHub writes | `eng sync` refuses a write when `[github] repo`, `origin` or the pinned gh account disagree, or the account cannot be read while one is pinned; the account is neither pinned nor checked by reads (status, pull, ci) |
  | credentials, OS isolation, CI policy | not enforced by claude-hr | deployment matters of the machine, the launcher and the repository host |

  Launcher, credential and OS-level isolation are deployment facts that only the worker can show (live items); CI policy is advice:
  `eng doctor` reports whether CODEOWNERS covers `.claude/hr-eng.toml` and `.claude/hr-verify.toml`. The managed `ask` rules (below,
  and section 12.2) put a person in front of an edit of `.claude/hr-eng.toml`, so a widened boundary is seen even when a private
  project has no diff to review. Permission rule precedence (deny, then ask, then allow) is the baseline's assumption and was not run
  against a live Claude Code.
* **Models.** `eng model observe` records the model Claude Code reports for each delegated role (PostToolUse). `[models] pins`
  maps a family to a full model id; a pin is evidence to compare against (`pin_mismatch` in `eng model report`), never written
  into a settings file or an environment variable. The upstream a routed worker really uses is gateway evidence and is reported
  as `unknown-upstream`, separately from the model Claude Code reports. `eng model qualify` prints the procedure and the cases
  for a live qualification run, and `eng model compare BEFORE AFTER` prints the token counters of two fresh Claude Code results and their difference (quality is
  judged from the qualification cases, not ordered by the command). `eng model qualify --records FILE` (0.7.1; a JSON list of run
  records, each with an optional `role`, or an object with `records`) prints the recorded runs per task: rank, role, arm, then the quality
  columns (correct, missed, extra edits) before the token columns, then retries, seconds, credits and caveats. `eng model report`
  lists every role of the plugin (an observed role is matched with or without the plugin prefix): a role that never ran prints `ROLE
  (family): never observed`, and one the project's policy would refuse now prints `UNAVAILABLE: reason` (the architect with `fable =
  "unavailable"`, for example). No measured quality or token result exists yet (section 11).
  External providers (OmniRoute and others) stay **Planned**: nothing here sets a provider variable or edits a launcher; the pilot only
  hashes the `claudehr-omni` launcher (read-only) so that its health check can tell if it changed.
* **Oversight.** Triggers for an independent check are deterministic (`eng review trigger`): a material milestone, conflicting
  evidence, a substantial scope change (a quarter of the requirement IDs or three revisions), repeated failed hypotheses, and
  before a material plan with three or more deliverables or after a scope change the requirements analyst.
  `eng review packet` builds the bounded comparison (objective, changed file names, evidence, remaining work) after the
  deterministic mismatch findings; a model reviews only when judgment adds value. `eng review record` stores the reviewer, the
  subject, the verdict and per-ID findings (`--finding ID:blocker:TEXT`), which is also how a changed required check is cleared.
  **An approval has to be observed (0.7.1).** `eng review record ID --verdict approved` clears a blocker only when a `reviewer`,
  `plan-reviewer` or `architect` dispatch was seen for the item after its last opened, revised or resumed event (the dispatch hook
  records them; `checks.independent_dispatch_seen` counts dispatches of the item itself and of its ancestors (not the whole family: never
  of a sibling or child item), and the hook's flight record of a session attached to the item, to an ancestor, or to no item at all; a
  dispatch the hook asked about counts only once an observe that did not fail shows it ran: a failed or interrupted call is no reviewer;
  events hydrated from `state.json` are shown and never counted). An item-less session of the same ledger that is attached to nothing still counts,
  because the CLI has no session id. For a plan review (below) a `plan-reviewer` that was sent to the plan also makes the approval
  independent, at any time. Otherwise the record is stored with the verdict `self_approved` (the claimed verdict is kept), clears
  nothing, cancels nothing, and the command says so. `--independent-evidence TEXT` (one line, at most 300 characters, no secret and no
  machine path) stands for the observation when the review was done outside Claude Code (what was reviewed, by whom, where); it is stored
  and shown. The verdict is trimmed and lower-cased and must be `approved`, `changes-requested` or `rejected`; `rejected` and
  `changes-requested` always record. The subjects are `check-definition`, `milestone`, `plan`, `conflicting-evidence` and
  `failed-hypotheses`: the last two are no longer answered by `--subject milestone` (the default reviewer for `failed-hypotheses`
  is `hr-engineering:architect`). **`plan-review-due`** follows plan changes and fires only for a plan the item itself links (not the
  authoritative plan), for a gated root item (items that are not gated and hotfix children do not inherit it). The **plan model:**
  * *What covers a revision.* A review **covers** a plan revision only when it is an approving, not `self_approved`, not imported `plan`
    review (also recorded under the trigger names `plan-review-due`, `scope-change` or `requirements-intake`: all four are the subject
    `plan`) that names the plan and the revision its reviewer read. A `plan-reviewer` dispatch alone never clears `plan-review-due`: it only
    makes a later approval independent. The review stores the plan path and that revision: the revision of the newest counted
    `plan-reviewer` dispatch **for this plan**, capped at the plan's current revision, or the current revision when `--independent-evidence`
    is given. An approval recorded after the plan was revised therefore covers only the revision the reviewer read (the command says so when
    it would store revision 0), so applying review findings that change two or more requirement IDs needs a second plan reviewer or
    `--independent-evidence TEXT`.
  * *Which plan a reviewer was sent to.* The plan its **prompt names**: a repository-relative path of one of the project's plan files
    (the earliest one in the text), else the plan of the attached item, else the authoritative plan. Name the plan file in the prompt of
    the `plan-reviewer`: an absolute path of THIS work tree or a `./` path works, a different spelling does not, and a path of another clone (`/other/clone/docs/plans/a.md`) names nothing; where two plan files differ only in case, the spelling of the prompt decides. That evidence counts from
    any session or item of this work tree and at any age (a reviewer sent before the item exists, or while another item was open, still
    read that plan), bound by plan path, revision number and work tree and by the asked-and-observed rule (an asked dispatch counts only
    after a non-failed observe). A dispatch of another work tree's clone of the plan, a future-dated one and an imported one count for nothing.
  * *Independence of an approval.* It is independent when a person gives `--independent-evidence`, when a plan reviewer read the plan, or
    when a `reviewer`, `plan-reviewer` or `architect` was dispatched after the item's last change (above). An approval that is independent
    **only** because a plan reviewer read an older revision is marked `read_only` and does not answer a `scope-change` trigger that fired
    at a later revision. Any other approving review recorded after the item's last change answers a `scope-change` trigger (it is not
    revision-aware otherwise; `plan-review-due` is).
  * *When it is due.* (a) The newest plan review of the plan is a rejection or a request for changes: it stays due (and `eng work finish`
    blocked with `REVIEW_REQUIRED`) until a newer approving review covers the revision. (b) The plan has three or more requirements and no
    covering review has read it, **whatever the plan's age** (the size rule). (c) The revisions after the covered revision (or after the
    revision the item started from, whichever is newer) changed two or more requirement IDs; the day the item was opened only limits which
    requirement changes count for (c) (revisions dated before it are the start; a date that cannot be read counts as before it). It is not
    a standing condition of an unchanged, read plan. A review recorded before 0.7.1 names no plan and covers the revisions dated on or
    before the day it was recorded.
  * *Sharing.* A plan review is about the plan, so one independent review covers every work item **of this work tree** that links the same
    plan (the item that records it still needs an observed dispatch, a plan reviewer that read the plan, or `--independent-evidence`); a
    newer rejection on any of them cancels earlier approvals of that plan for all of them until a newer approving one, and a review of
    another plan covers nothing. Another work tree's item (the same path on another branch) neither covers nor blocks. A rejection under
    any of the four subject names cancels earlier approvals under the others, and `review_baseline` (the finish findings) reads the same
    set: approving, not `self_approved`, not imported, not dated in the future reviews.
  * *Imported evidence.* Review, dispatch and observe events that came from a hydrated `state.json` (SessionStart, `eng recover`) are shown
    and never counted for plan coverage, the plan verdict or the baseline (other review subjects still read every review). **Limit:** events
    hydrated by an earlier 0.7.1 build carry no marker, so an imported item's own unmarked reviews still count for that item (they lend
    nothing to a sibling). A hydrated item's own plan review does not count in a new clone: the person records a new one.
  * *Limits.* A plan reviewer's evidence is bound to the plan path, the revision **number** and the work tree, not to the plan's content: a
    plan re-created at the same path with the same revision number, or a branch switch inside one work tree, is not told apart (the
    `review record` command itself sits behind a managed `ask` rule; a hash would also void every approval at each `eng plan refresh`). A
    plan-reviewer dispatch that was not asked about counts as soon as the hook recorded it, also when the call was then declined or
    denied by another hook (the PreToolUse hook runs before the permission step; an asked dispatch counts only after a non-failed
    observe). A reviewer dispatch with no named plan and no item is recorded
    against the authoritative plan (no content hash). A review without a stored revision (0.7.0, hand-written, imported) bounds the
    materiality baseline by the revisions dated on or before its day.
  Self-approval is not forbidden, it is not counted: a person can still record what they decided.
* **Failed hypotheses and file ownership.** `eng work hypothesis ID --text T --evidence E` records a failed hypothesis with its
  evidence before any escalation; the count feeds the budget and the architect trigger. `eng work claim ID --owner ROLE --path
  GLOB` records which role writes which paths; an overlapping claim by another owner of an open item is refused, so one writer
  owns a file set at a time. A claim is advice: two subagents that claim under the same owner name do not conflict, and no hook
  stops an Edit or Write outside a claim.

## 7. Lessons

`eng lesson capture` records a symptom, the failed approach, the working procedure, where it applies and where it does not, and an
evidence reference, as a candidate in `docs/lessons/`. It first looks for a lesson to patch. A defect that can recur becomes a
regression test, a lasting decision a decision record, a repeatable procedure a lesson (or a skill, by its owner). A lesson is
promoted only after it helped on a second task and stayed inactive on a counterexample; a lesson cannot grant a tool permission,
edit a hook, change a shared skill or change a verification policy: those become a proposal for their owner. Retrieval is by
changed paths and keywords with no model call, bounded in count and size, and a lesson of another client is never returned
(client and shared scopes live in a per-client folder of the claude-hr state directory, outside the repository). Reuse and outcome
are recorded; curation flags duplicates, contradictions and stale lessons (and, since 0.7.1, seals the approvals of 0.7.0, below);
archiving is reversible. A recurring gap that calls for
a new specialist produces a draft (trigger, role, model, tools, exclusions, example, test) that is qualified on a separate case
before anyone activates it; only `eng lesson specialist activate` writes into an agents folder, and only a qualified, unchanged draft.

**Approval is proved by the lesson file itself (0.7.1).** `eng lesson promote ID --approver NAME` writes, besides the Log line
`promoted by NAME (trials passed: ...)`, a `promotion` key in the front matter: `{"at", "by", "digest", "trials"}` as one-line JSON. The
digest is a SHA-256 of the title, kind, triggers and the sections Symptom, Failed approach, Procedure, Applies and Does not apply;
trials, evidence, corrections, uses and the Log are not covered, so `use`, `correct` and `trial` never un-approve a lesson. A file that
says `status: approved` without a consistent record by a person (never Claude), or whose covered text changed after the promotion, is
read as a **candidate**: `lesson search` does not return it, SessionStart does not name it, `lesson use` and `lesson share` refuse it,
`lesson list` shows it as `candidate` (`--json`: an `unsealed` key), and `eng lesson curate` lists it as `unpromoted approval` or
`changed after promotion` with the fix `claude-hr-ctl eng lesson promote ID --approver NAME`. `eng doctor` shows a `lessons` warning
that names them, and the milestone flags show them. Every way back to a candidate (revert, a failed trial on an approved lesson,
reject, a content patch, a restore of a hand-moved file) clears the record, so setting the status back by hand does not revive the lesson.
A lesson shared to the client or shared store gets its own record naming the person who ran `share`; editing the shared file afterwards
un-approves it for every project that reads it.

*0.7.0 lessons.* A lesson promoted by 0.7.0 has a `promoted by NAME` Log line and no record. It is accepted as approved only while its
Log line is in the 0.7.0 form (the 0.7.1 form of the line, `(trials passed`, without its record means the record was removed and reads as
a candidate) **and** its own Trials still pass the promotion gate (a never-tried candidate with a forged line is a candidate); every
record-less `promoted by` approval needs that Trials history. A `shared (client|shared) authorized by NAME` Log line **never approves in the
project's lessons folder** (anybody can type it there). It approves a record-less copy only in the user-level client or shared store
folders, which repository content cannot write: the decision is made by the folder the store reads, not by the file's content, and the line
needs no Trials history (0.7.0 cleared the trials of a copy it shared). 0.7.0 wrote no record into such a copy, so it keeps working as an
approval under 0.7.0 and is listed as `approved under 0.7.0 (shared store), not sealed` (or `(client store)`); a share line that names an
agent is skipped and the older line decides. 0.7.1 `lesson share` writes the promotion record (with its digest) into the copy, so such a
copy is provable, and a 0.7.1 store copy whose record was removed by hand reads as a 0.7.0 copy until a person seals it. A store copy that is
unprovable for another reason is told to be deleted by hand and shared again (`promote` refuses there). Such a lesson
keeps being retrieved and is listed everywhere as `approved under 0.7.0, not sealed` (`eng lesson curate`, `eng doctor` as the item
`lessons-legacy`, and one extra line of the SessionStart brief outside its 300-character budget, `(N approved under 0.7.0, not sealed:
claude-hr-ctl eng lesson curate --seal-legacy)`). **`eng lesson curate` is read-only** (it writes nothing); sealing is a person's act,
`eng lesson curate --seal-legacy [ID ...]` (all of them, or only the named IDs): it writes the record from the Log line (who and when from
the line, the digest of the content as it reads now; for a copy in the client or shared store the person named on the share line, the
sharer, not an earlier `promoted by` person), prints `sealed ID: its promotion record now names WHO` and adds the Log line `sealed
from the promotion by NAME logged on STAMP`, which the Log trimming keeps like the newest promotion line; an ID that is not such a lesson is refused before anything is written; `lesson promote` on one
answers with the same flag. Edits made before the seal are therefore trusted once and caught after it, and until a person seals it the
approval is only as strong as its Log line and trials: review it first. A forger who writes passing Trials lines and a 0.7.0-form Log line
is accepted as legacy until sealed (0.7.0 files carry no digest to check). A Log line followed by a demotion (back to candidate, reverted,
rejected, restored from the archive) is not accepted. A lesson whose 0.7.0 `promoted by` line was trimmed away (the Log keeps 150 lines) is
listed as `approved but unprovable`: promoting it again is enough, its trials are kept. Since 0.7.1 the newest promotion or demotion Log
line is never trimmed, and a demotion leaves `{demoted, digest}` in the file's `promotion` field (not an approval), so setting the status
back by hand does not revive the lesson. The `eng-lesson` skill does not pre-approve `curate`.

**The limit of the digest.** It is a consistency check, not a signature. Someone who can edit the file and also recompute the digest can
forge a record. What stands in the way is the permission prompt (the managed `ask` rules): `eng lesson promote`, `trial`, `share`,
`specialist qualify` and `specialist activate`, and `lesson curate ... --seal-legacy`, as Bash commands, and Edit and Write of
`**/.claude/hr/lessons/**` (the private lessons folder). There is no such rule for `docs/lessons/` of a tracked project: a tracked lesson is
reviewed as a diff in a pull request, and an ask on every `docs/lessons` file of every repository on the machine was judged too broad. A
project that relocated its lessons folder with `[layout]` is not covered by the Edit and Write rule either (the baseline does not know the
layout). Likewise `**/.claude/hr-eng.toml`, which holds the boundary of section 6, asks before an edit or a write. A plain `lesson curate`
is read-only and has no rule. The Trials gate and the digest stop accidental or naive hand approval of a lesson file; they are not a
defence against an editor who also forges Trials lines (trial lines are plain text in the same file). The control is the permission prompt
on edits of `.claude/hr/lessons/**`; Bash writes and the tracked `docs/lessons` store are not covered by it.

**Specialists.** `eng lesson specialist draft --save` stores a draft; `eng lesson specialist qualify ... --by NAME --case-note T
--counter-note T` (new flags; without `--by` the command only answers, as before) stores
`<lessons>/specialists/<name>.qualification.json` (name, case, counterexample, both results, `result` pass or fail, `by`, `at`, and the
digest of the saved draft) and needs the draft saved and identical to the one passed. The results are self-reported by the person who
ran the cases. `eng lesson specialist list` prints each draft as `not qualified`, `failed qualification`, `changed after qualification`,
`qualified` or `active` (with the path; `active, draft changed since activation` when the saved draft moved on after it was placed).
`eng lesson specialist activate --name N --to DIR --by PERSON [--allow-tools NAMES]` copies a qualified, unchanged draft (without its
draft comment line) to `DIR/N.md`; `DIR` must be a folder named `agents` inside the project (for example `.claude/agents`), not a link or
junction and not inside the lessons folder. The file is written **into the project's work tree**: in a project that is not private the
result line says it is a file there to commit if you want to share it; in a privately enrolled clone activation refuses (code
`not-ignored`) unless `git check-ignore` confirms the target, also when git cannot answer, so add `/.claude/agents/NAME.md` to the clone's
`.git/info/exclude` first. It re-validates the **whole file** and refuses a draft whose front matter holds anything but `name`,
`description`, `model` and `tools` (one line each; any other key such as `hooks`, `mcpServers` or `permissionMode`, a duplicate key in any
case, or a multi-line value is refused), whose line `You are the X specialist.` is not the first line of the body or appears twice, or whose
`tools` go beyond Read, Grep, Glob and LSP unless the person passes `--allow-tools NAMES` (comma separated, validated against known tools;
the choice is kept in the record). It also refuses a missing, failed or changed qualification, a non-person and an existing file (exit 2).
The qualification record keeps `allow_tools` in the activated entry and an `activations` list that is appended to, never overwritten.

**Proposals and surfacing.** `eng lesson propose ID [--form regression-test|decision-record|lesson|skill-proposal]` prints the proposal
for a lesson (default form: what capture advised) and writes nothing; for `skill-proposal` it searches the project's `.claude/skills`
and `.claude/agents` and those of the plugins enabled in the Claude config's `settings.json` (names and descriptions, read-only) and,
when one closely matches the lesson's title (a word-overlap heuristic that flags for the owner), drafts a patch proposal for that skill
or agent instead of a new one. `eng work new` (text output only) prints, after the next-step line, up to three approved lessons that
fire on the objective and next step (at most 1200 characters, no model call; nothing when none fit). `eng work finish ID --milestone X`
and `eng review trigger` print up to five lesson flags (duplicate, contradiction, stale, unpromoted approval, changed after promotion)
and never block. There is no lookup on `PreToolUse` or `UserPromptSubmit`: that would cost a file scan or a process on every call, so
lessons surface at SessionStart, at `work new` and by `lesson search`. A hook also nudges once an hour to capture a lesson (section 8).
`claude-hr` retrieves lessons and records their use; whether a model then acts differently on a later task needs a live model and is not
shown by any test, and the `helped` counter is self-reported. In a private project the lessons are under `.claude/hr/lessons/` and a
hand-edited approval is read as a candidate there too.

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
| SessionStart (startup, resume, clear, compact) | in a git work tree that is not enrolled, enroll it privately first when `engineering.auto_enroll` is on and every condition of section 1.1 holds, and add one line saying so after the frame (a permanent refusal places the `no-auto` marker and says nothing; a refusal that may pass writes no marker and adds one fixed line to the frame, nothing else, and the next session tries again); in a private project check with git that the folder is still ignored and add one line, or a warning with the repair command; find the active work by repository and worktree; reattach when exactly one open leaf matches, list the choices and write nothing when several do; rebuild the ledger from `state.json` when the clone's ledger has no work items at all (a ledger that has some needs `claude-hr-ctl eng recover`); inject the brief and the guidance, at most 2400 characters. On compact and resume, and on a start or clear after a session that died (another session was attached to the item and left no `session_end` event), the tree is reconciled with the last checkpoint and the changed paths are named once (`Changed since the last checkpoint: ...`); a clean previous end stays quiet. At most three approved project lessons that fire on those paths or the open item's objective and next step follow as ID and title only (about 300 characters, `claude-hr-ctl eng lesson show ID`; candidates and the user-level folders are never read here, and the use is recorded with `eng lesson use`, not by the hook). Also since 0.7.1: one line `claude-hr binding MISMATCH (...)` when the origin or the working directory does not match the binding, or, only when the project changed `[providers] allow`, the provider class (section 6); `Stale handoff: ...` when the handoff's Next action names a finished or cancelled item (a heuristic, ranked below the Work line: see section 4); the notice of a recipe-less project (section 2); the `Assumptions: ...` of the item; a paused leaf whose child is settled and was never resumed, named at every start with the exact `claude-hr-ctl eng work reconcile W` and `claude-hr-ctl eng resume W --note T --next T` commands and the paths changed since the checkpoint; a dead previous session (`run claude-hr-ctl eng work reconcile W before you continue`); and, in a list of several open items, a mark on the one whose last session ended without `SessionEnd` |
| UserPromptSubmit | a typed priority switch (rule below) checkpoints the active item and adds one line telling the lead to open a child, and only an explicit urgent request (strict rule below) opens a linked child itself (since 0.7.1); the substantial-work nudge (rule below) adds one line; the capture nudge (rule below) adds one line; the next hook after `eng work interrupt` or `eng resume` takes the pending attach. An ordinary prompt runs no git (a typed switch does: it needs the fingerprint for its checkpoint) |
| Interrupt, PreCompact | durable checkpoint (events and the compact manifest, no transcript); while an auto-opened child is open they act on the child |
| SessionEnd | one event row, no git, no fingerprint (the whole budget is 1.5 s; measured 0.4 s on Windows); a row written on a hotfix child counts for the session |
| PreToolUse (Agent, Task) | deny a model override that disagrees with the role, a denied tool, unavailable or unauthorized Fable, an exhausted budget, or too many delegates in flight (for any agent, since 0.7.1, but for agents outside the plugin only where the project set the bound itself: section 6); ask for a provider class outside a `[providers] allow` the project changed, and for an architect with no failed hypothesis recorded |
| PostToolUse (Agent, Task) | record the model Claude Code reports for each role |
| PostToolUseFailure (Agent, Task) | record that the delegated call failed or was interrupted and free its in-flight slot (no model is recorded); a session that dies mid-call still relies on the 1200 s in-flight window |
| Stop | when the last message claims completion and `finish` would be blocked, block once per tree state with the exact blockers (the plan, coverage and criteria blockers it can compute; not the review triggers or review findings, which only `eng work finish` applies, and the message says that finish may block for more); never when a stop hook is already active. A completion claim does not count inside quotes or code, in a question, after a negation or qualifier in the same clause (not, never, almost, once, until, if, will, should, needs, yet to), or when a condition follows |

* **Typed priority switch.** The prompt (not a slash command) arrives while an open work item exists for this worktree and its first
  600 characters match: a leading `urgent`, `asap`, `hotfix`, `stop`, `wait`, `hold on`, `drop that`, `before that`, `new
  priority`, `switch to`, `pause this`, `drop everything` (only before `and`, `now` or a colon), or contain `urgent`, `asap`, `hotfix`, `emergency`, `incident`, or `production` or
  `prod` followed by `is`/`down`/`broken`. The detector is keyword based: an urgent request without those words is neither
  checkpointed nor made a child, and a substantial unrelated request typed while an item is open is still mixed into that item. A false
  positive ("switch to the feature branch") costs one checkpoint (about one second) and one line of context; it opens no child, because only
  the strict rule below does. `CLAUDE_HR_ENGINEERING__NUDGE=0` turns off the whole reaction: the checkpoint, the line and the child, as well
  as the two nudges below.
* **The auto-opened child (0.7.1).** Only an **explicit urgent request** opens a child (the strict rule, `hooks.strict_priority_switch`),
  and only one of these phrases, outside quotes, at the **very start** of the prompt (after white space and markup such as `*`, `>` or `#`;
  a phrase after a first sentence such as `OK. switch to the billing bug now` does not count), except `stop what you are doing`, which also
  counts at the start of any sentence (after `.`, `!` or `;` and white space, or a new line; not after `e.g.` or `i.e.`): `urgent`
  followed by `!`, a spaced dash, a full stop and white space, or one of `fix`, `issue`, `bug`, `outage`, `incident`, `please`;
  `urgent:` or `urgent,` followed by a request of at least three more words that is not an enumeration (`Urgent, high/medium/low: ...`,
  `Urgent: a, b, c are down`, a single word, `a | b`), not an assignment or annotation (`name = value`, `name[i] = value`, `name # comment`;
  a glued `C#` is a word and `#4512` a ticket number), and has no later line that starts a list item or a `key:` (a URL or `...Error:` line
  is fine); `hotfix` as a bare word followed by `:`, `!`, `,`, a full stop and white space or a spaced dash, by `needed`, `required`,
  `please` or `now`, or ending the prompt (`Hotfix.py` and `Hotfix-branches` do not count); `emergency` the same without the words;
  `drop everything now` or `drop everything:` (`drop everything and ...` is **not** strict: it only checkpoints, as it is an ordinary
  database instruction too); `production is down` or `broken` (also `prod`); and `switch to ... now` only with `right now`, or with `now`
  ending the clause (not `now that`). So `Urgent: the login is broken` qualifies, while `Urgent the login is broken` (no separator),
  `urgent: fix login` (fewer than three words after the colon: type `Urgent - ...` or a longer sentence), `Urgent care is a field name.` and
  `switch to the feature branch` do not. The strict rule does not need the older detector to hold. It must not be a slash command or a
  question (the prompt does not end with `?`), hold no fenced code, start with a list marker (`- Hotfix: ...`, `* Emergency: ...` are
  data), or be a paste of more than 3 non-empty lines or 2000 characters, and the session
  gets at most one child every 10 minutes. It also needs a session id and an
  attached item that is **active**, fewer than three ancestors, and `CLAUDE_HR_ENGINEERING__AUTO_CHILD` not `0` (config key
  `engineering.auto_child`, default on; the hooks read the environment only). Then the hook opens a linked child instead of only asking
  for one: ID `AUTO-<8 hex>`, one generic criterion (`The urgent request is resolved and checked (opened from a typed priority
  switch)`), the parent paused with its next action kept and a checkpoint, and the session attached to the child in the same transaction.
  The child's **objective is the fixed label `auto-opened: priority switch`**, never the prompt text, so the prompt reaches neither
  `state.json`, CURRENT.md nor the GitHub issue; `eng work revise` changes the criteria, not the objective, so the label stays. The ID is
  `AUTO-` and 8 hex digits of a **keyed** hash of the first line of the prompt: the key is a random secret that the ledger keeps in its
  meta table (`auto_child_key`) and that no export, `state.json`, CURRENT.md or GitHub text ever carries, so a published ID cannot confirm
  a guessed prompt. The same text in one ledger gives the same child (the same request again finds it and opens nothing); another ledger
  gives another ID. The injected line names the child, says how to refine it (`eng work revise CHILD`) and says that the parent is
  resumed automatically with its next action kept when the child is finished or cancelled; it does not name `eng resume`. Every other match of the detector keeps the checkpoint and the one line
  that asks the lead to run `eng work interrupt ITEM CHILD`; with `AUTO_CHILD=0` every switch is handled that way. While the child is open,
  PreCompact, Interrupt and Stop act on the child. **Hand-back:** when the child is finished (`locally_checked`) or cancelled its sessions go
  back to the parent. When the child was auto-opened and only it paused the parent, the parent is resumed automatically with its kept next
  action (a `resumed` event and a revision; this runs in `eng work finish` and `eng work cancel` after the commit of the finish or cancel,
  never in a hook, with a git snapshot outside the write lock; when the automatic resume fails the finish or cancel still stands, the
  parent stays paused and the command prints the resume command). A parent that a person paused with `eng work interrupt` stays paused, and
  `eng work finish` and `eng work cancel` print `P is still paused: claude-hr-ctl eng resume P --note T --next T`. The single generic criterion has no check until the model runs
  `eng work revise CHILD`; a Stop claim on it is blocked with `CRITERION_NO_CHECK` (intended). A prompt that starts a sentence with
  `Urgent ...` or `Hotfix ...` in ordinary prose can still match (`Urgent bug reports are triaged weekly.`): the cooldown, the question rule and the
  paste rule limit the damage (also `Urgent fix ...` and `Hotfix needed ...` at the start of a prompt, and `Urgent:` plus a sentence of
  three words or more), and `eng work cancel CHILD` puts the parent back. The SessionStart `Assumptions:` line shows those of the
  newest interruption only until its parent is resumed; a resume without `--assumption` ends them.
  `eng work interrupt PARENT CHILD ... [--assumption T]` and `eng resume ID --note T --next T [--assumption T]` take a repeatable
  `--assumption`; the assumptions show in `eng work reconcile`, in the resume output and as one `Assumptions: ...` line of the brief.
  `eng work reconcile ID` (and the resume report, also in `--json`) lists `children`, `dependencies` (the children, with state and
  whether settled; text: `depends on ID (state, still open|settled)`), `decisions` (the plan's Decisions section against the last
  checkpoint: added decisions with their text, a count of removed or reworded ones; the checkpoint stores hashes, never decision text; text:
  `plan decision added|removed|reordered: ...`), `changed_paths`, `invalidated_checks`, `assumptions`, `next_step` and `next_check`.
* **The pending attach.** `eng work interrupt` and `eng resume ID` (the pick, on an open leaf of this worktree with no open child; with
  or without `--note`) leave a small JSON note, `eng-pending/<hash of clone and worktree>.json` in claude-hr's state folder (30
  minutes, one per clone and worktree, read with a 4096-byte cap, links refused); the next hook of that work tree attaches its session to
  the item. The hook claims the note first by renaming it to `<note>.claimed.<time>-<random>` (a name of its own, so only one hook can),
  deletes it after the attach was committed and gives it back when the attach fails (a busy ledger loses nothing); an unusable note, such
  as one that is stale, malformed or names a closed or foreign item, is deleted at once. A claim that a crashed hook left for more than 60
  seconds is deleted by the next hook that opens the ledger when the ledger shows the pick was already used (the claim's nonce is among the
  last 20 in the ledger meta row `pending.used`, written inside the attach transaction, so a later attach of the same session to the
  same item cannot hide it, or a `picked` session row at or after the claim time exists) and otherwise put back without ever
  overwriting a newer pick; a claim stamped in the future counts as fresh. On a file system without hard links a stale claim cannot be put
  back and stays until deleted (the pick is lost after the 30 minutes). If the state folder cannot be written the commands still
  succeed and the pick is simply not remembered. **Limits:** if two hooks restore the same stale claim within microseconds while a third
  takes the note, one pick can attach two sessions (the claims live in claude-hr's own `0o700` state folder, so only the same user's
  hooks can race); in a submodule or a relative worktree, where the hook cannot find the work tree's state folder without running git, a
  pick made with `eng resume ID` is attached by the next prompt that is a priority switch, a substantial request or a correction, or by
  the next session start, not by a plain prompt, because a plain prompt starts no git process. Also: the CLI has no session id, so the pick of `eng resume ID` (and the child of `eng
  work interrupt`) attaches the first session whose hook runs in that work tree within 30 minutes; if you work in the same tree from two
  sessions at once, the other session may take it, and `eng resume ID` run again fixes that. `eng resume ID` without `--note` therefore
  writes this one state file (the ledger is still not written). Reconcile before
  resume is advice: `resume` accepts `--next` in the same command. A session that died before it attached, because its own SessionStart missed,
  is not noticed. Whether Claude Code delivers the `Interrupt` event is not checkable here (L1; only `claude plugin validate` accepts it).
* **Substantial-work nudge.** No open work item exists for this worktree, and the prompt is not a slash command, none of typo,
  rename, one-line, comment, whitespace, bump, format appears, and it is not a question (it ends with `?` or looks like one, and has
  fewer than 25 words), and it has at least 25 words, or at least 8 words with implement, refactor, build, migrate, redesign, "add a
  feature" or "fix all", or at least 15 words with a work verb (implement, build, add, create, refactor, migrate, redesign, fix,
  upgrade, integrate, develop, convert). Once per session, one line: `claude-hr engineering: no active work item, and this request looks
  substantial: before editing, open a plan (claude-hr-ctl eng plan new) and a work item (claude-hr-ctl eng work new).` It is a
  heuristic on words and length, so a long one-line edit request can still trigger it (the cost is one line of context, once per session); a short question or edit does not.
  An ordinary prompt (a nudge, a correction, or neither) runs no git: the hook reads the ledger file directly and never creates one. In a
  work tree with no ledger the once-per-session mark of this line is a small marker file `eng-nudge/<hash of the session>` in claude-hr's
  state folder (0 bytes, never pruned); the correction line needs an open item, so it stays silent with no ledger. The "no active work
  item" line comes only when the ledger is **proven absent** (the git directory read without git and no ledger file there). In a layout
  that only git can read (a submodule, a worktree with a relative path) a substantial or correcting prompt asks git to open the ledger,
  at most once per two minutes per session (a marker file `eng-nudge/<hash>.git` in the state folder; fail open: when it cannot be
  made the hook asks git every time), and the once-per-session mark is used up only when the line was shown; it is never shown while an
  item is open. A plain prompt there runs no git.
* **Capture nudges (0.7.1).** One `systemMessage` line, no model call and no git, at most once an hour per session, suggesting
  `/hr-engineering:eng-lesson` with the evidence reference (`WORK revision N`, or `ID check #SEQ`): after a correction phrase in the
  first 600 characters of a prompt (`no,` at the start or after a sentence, `wrong`, `that's not what`, `you forgot`, `still failing` or
  `still fails`) in a session with an open item, and at a Stop that is not blocked when a check of the session's item went from failed
  to passing since that session's last Stop. `CLAUDE_HR_ENGINEERING__NUDGE=0` turns both off, and with them the substantial-work line and
  everything a typed priority switch does (the checkpoint, its line and the child); it is an environment setting, `config.toml` is not
  read by the hooks. Because the skills are manual-only (decision [0003](decisions/0003-v8-skills-are-manual-only.md)), this nudge is how a lesson
  gets offered.
* **Payload text is never stored.** `Interrupt`, `PreCompact`, `SessionEnd` and `Stop` keep no `last_assistant_message`, transcript,
  `transcript_path`, `custom_instructions` or free text from the payload. The SessionEnd reason is stored only when it is one of Claude
  Code's own (`clear`, `resume`, `logout`, `prompt_input_exit`, `bypass_permissions_disabled`, `other`, `exit`), else it is empty. A
  test puts a sentinel in every payload field and sends triggering prompts (a correction, a substantial request, an urgent switch that
  opens a child) and searches the ledger bytes, `export_state`, the handoff and `docs/` for it.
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
claude-hr-ctl eng plan refresh [PATH] [--json]              write the Work items table and Latest evidence from the ledger (never CI; ledger text is escaped, a secret or machine path becomes [withheld] and is counted)
claude-hr-ctl eng handoff write [--json]  |  eng handoff check [--json]                       check: exit 1 when behind the ledger or stale
claude-hr-ctl eng tidy audit [--changed] [--json]  |  plan [--out FILE]  |  apply FILE --approve SHA  |  undo MAP_ID
claude-hr-ctl eng sync status | push [--work ID] [--create-pr] [--milestone NAME] | pull | replay [--milestone NAME] | resolve ID --take local|remote [--milestone NAME] | discover ID --title T --body T [--milestone NAME]
claude-hr-ctl eng ci [--work ID] [--json]                  read the remote CI state of HEAD against the required checks; --work ID names an active, paused or finished item of this work tree (section 5)
claude-hr-ctl eng delivery show [--work ID] [--json]       the five delivery stages from the ledger, no GitHub call
claude-hr-ctl eng review trigger [--milestone M] | packet | record ID --subject check-definition|milestone|plan|conflicting-evidence|failed-hypotheses --verdict approved|changes-requested|rejected [--finding ID:SEVERITY:TEXT ...] [--independent-evidence TEXT]
claude-hr-ctl eng route KIND [--cross-component] [--json]
claude-hr-ctl eng model observe [--source claude-code|gateway --upstream NAME] | report | qualify [--records FILE] | compare BEFORE AFTER | exact EXPECTED RESULT
claude-hr-ctl eng bind show | check [--work ID] [--json] [--pin-account]   check reads the account pin; --pin-account pins or re-pins it (asks first); --work ID also requires that item's work tree
claude-hr-ctl eng lesson capture | list | show | search | trial | promote | use | correct | archive | restore [--authorized-by NAME] | revert | share | curate [--seal-legacy [ID ...]] | propose   curate writes nothing; --seal-legacy (asks first) seals lessons approved under 0.7.0
claude-hr-ctl eng lesson specialist draft | qualify [--by NAME --case-note T --counter-note T] | list | activate --name N --to DIR --by NAME [--allow-tools NAMES]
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
recoverable (the next run, or rollback, finishes or undoes it), a repeated apply a no-op, and `config.toml`, memory, projects and
credentials untouched (the installer does re-apply the managed settings, the CLAUDE.md block, plugins, Headroom and jobs: see below). The
self-updater follows `vX.Y.Z` tags only, so a `worker-v9-pilot-N` name stays isolated. Project changes are reverted with Git,
independently of the setup. The release notes are the section of `CHANGELOG.md` for the release the package is built from and the
package's `PILOT.md`. The commands are the ones of `PILOT.md`, run from the unpacked package after the digest was checked with the
operating system (the 0.4.0 section of `CHANGELOG.md` still names `--profile engineering` and `rollback --profile-only`, which 0.7.0 turned
into notes and a no-op):

```text
python3 -I pilot.py preview  ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 DIGEST    changes nothing
python3 -I pilot.py apply    ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 DIGEST [--force-replace]
python3 -I pilot.py health                                                            exit 1 when any item fails
python3 -I pilot.py rollback                                                          the newest snapshot back
```

"Tested" means: the functions behind the commands are tested with a fake installer (`tests/test_eng_pilot.py`), and since 0.7.1 CI
runs the whole sequence with the real installer, real `uv` and Claude Code in a sandbox: the CI job `pilot-e2e`
(`tests/pilot/sandbox-install.sh` on Ubuntu) builds the package from the checked-out commit twice (same digest), verifies it with
`sha256sum`, unpacks it and runs preview, apply, health, a second apply (a no-op), rollback, an apply crashed at each of the six steps
and recovered, and the edited-installed-copy refusal. The Windows scripts (`tests/windows/*.ps1`, `tests/pilot/sandbox-install.ps1`)
stay manual and are not in CI, and a live-VM rollback is an owner fact that the repository does not hold. 0.7.1 adds to `health` the
items `routing` (against the newest snapshot: the names, never the values, of the `settings.json` env keys that hold BASE_URL, GATEWAY,
OMNI or PROXY, the hashes of `omni` files in a few fixed folders (the uv tool bin folder, `~/.local/bin`, `~/.claude-hr/bin` and the
user systemd unit folders; never the rest of `PATH`, so a cron job or a non-login ssh with another `PATH` cannot turn it red, and a file
counts as gone or new only in a folder both runs looked in), and the names of user unit files with proxy or omni in them (a unit file is
never read; no `systemctl`, no scheduled tasks) and `installed copy`
(`MANIFEST.sha256` lists every source file; each must be present, unchanged and a regular file in `~/.claude-hr/repo`, else `installed
copy was modified: PATHS` and exit 1; a pilot install of an older release has no recorded list and passes with a note). `apply` over an
installed copy that differs from the last applied package exits 2 with `installed-modified` and no snapshot; `--force-replace` (also
`claude-hr-ctl eng pilot apply --force-replace`) goes on. `preview` lists the edited files under `apply would replace` and says what
the normal installer re-applies (`apply re-applies (the normal installer runs claude-hr setup):` the managed `settings.json` keys, the
CLAUDE.md block and the plugins in the Claude config folder, Headroom and the scheduled jobs, with your values kept, and `config.toml`,
which setup rewrites, with its comments lost, only when a lite Headroom footprint is chosen and not saved in it yet; the snapshot keeps a
copy; rollback does not undo any of it) and what apply never touches (project folders, memory, transcripts and credentials, and the
`claudehr-omni` launcher, which is only hashed). `rollback` ends with `left as it is (rollback restores the code only)`, the plugins the
newer setup added (by name, or `names not recorded: see claude plugin list`), the Headroom version before the apply, the scheduled jobs,
and the hand-undo commands: `claude plugin uninstall NAME --scope user`, `claude-hr-ctl headroom install --version VERSION` and
`claude-hr-ctl schedule remove`, or `claude-hr-ctl uninstall` to remove everything claude-hr set up (managed settings keys, CLAUDE.md
block, MCP entry, claude-hr plugins and jobs; it stops Headroom). There is no `setup --skip` line: a later `claude-hr-ctl setup` or the
update job applies the managed settings, the block and the plugins again. A worker installed by a pilot package has no `.git` in `~/.claude-hr/repo`, so `claude-hr-ctl update` skips claude-hr's own
update (`not a managed checkout (dev install?)`) and runs no git, network or `uv` command (a test pins it). The repository cannot show
that every pilot VM runs the same package digest: `health` prints the version, not the digest, so compare the digest each VM
recorded in `~/.claude-hr/pilot/installed.json` by hand, or run `pilot preview --sha256 DIGEST` on it, which says `already installed`.
The token and latency budget for the live comparison is agreed with the owner before any comparison (a live item). After a rollback to a claude-hr older than 0.4.0, a
`.claude/hr-verify.toml` that uses the keys of section 2 is refused until the keys are removed (it fails closed; the trust hash
also changes with the file). An installer test must redirect every user location (`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`,
`CLAUDE_HR_HOME`, `CLAUDE_HR_USER_HOME`, `CLAUDE_CONFIG_DIR`, no scheduled task, no launcher shims) and show that the real tool
folder is byte-identical before and after.

## 11. Limits that need a live worker

Real Claude Code behaviour of the hooks and agents (event delivery, the models actually selected, `/agents` and `/tasks`), the
live GitHub round trip (including check runs, which need a GitHub App or an Actions job), token and latency comparison against
the old setup, the OmniRoute route on its own worker, Fable entitlement, launcher, credential and OS-level isolation, branch
protection and required checks on a real repository, and the rollout to the workers. The 0.7.1 GitHub features (required checks from
protection and rulesets, the CI, release and deploy states, the label and search lookup of a record) were tested against a fake `gh`
only; the auto-opened child and the nudges were tested through the hooks, and what a live model does with the injected lines was not
observed; the managed `ask` rules and their precedence were not run against a live Claude Code. What each live item needs is in
[QUALIFICATION.md](QUALIFICATION.md). Private enrollment (0.7.0) was tested with real git on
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
| `eng/enroll.py` | V9-PLAN | `install.py` (superseded) | `detect_layout`, `plan_enrollment`, `apply_enrollment`, `enroll_private`, `repair_private`, `auto_enroll`, `registry_add` (section 1.1) |
| `eng/tidy.py` | V9-TIDY | none | `audit`, `propose`, `apply_map`, `undo` |
| `eng/remote.py`, `eng/sync.py` | V9-SYNC | none | `FixtureRemote`, `GhRemote`, `sync_work`, `discover`, `replay` |
| `eng/lessons.py` | V9-LESSON | none | `LessonStore` (with the promotion record, `record_qualification`, `activate_specialist`), `draft_specialist`, `milestone_flags` |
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
- Approvals: only `approved` clears a review blocker, only when an independent reviewer dispatch was observed or `--independent-evidence`
  says why not (otherwise `self_approved`), and the newest review of a subject decides; `tidy apply` takes the hash of the whole map;
  `lesson correct`, `archive`, `restore` need the lesson's own project or `--authorized-by`; a lesson counts as approved only with its own
  promotion record (section 7). The baseline `ask` rules keep a broad allow rule from pre-approving the verbs that carry an approval:
  Bash `claude-hr-ctl eng lesson promote`, `lesson trial`, `lesson share`, `lesson specialist activate`, `lesson specialist qualify`,
  `lesson curate ... --seal-legacy`, `bind check ... --pin-account` (the last two as globs, so the order of the flags does not matter),
  `tidy apply`, `review record`, `pilot apply`, `pilot rollback`, `check record` (each also as `claude-hr ctl`), and, since 0.7.1, Edit and
  Write of `**/.claude/hr-eng.toml` and `**/.claude/hr/lessons/**` (not `docs/lessons/` of a tracked project: a diff in a pull request
  reviews it). The rules match the command line as typed (`claude-hr-ctl eng ...` or `claude-hr ctl eng ...`), and the `eng` parsers
  accept no abbreviated flag (`bind check --pin` and `lesson curate --seal` are usage errors, exit 2, so an abbreviation cannot slip past a
  rule that names `--pin-account` or `--seal-legacy`); another spelling of the same command, such as an absolute path to the executable,
  a doubled space or a global option before `eng`, is not matched by any rule (a documented limit). A hygiene test checks that
  SECURITY.md names every Bash rule of `baseline.TAMPER_ASK`. `eng sync push`, `replay`, `discover` and `resolve` have no such rule: `[github] write = false` is the switch for them.
- The test seam `CLAUDE_HR_ENG_FIXTURE_REMOTE` is honoured only for a file in the system temp folder.
