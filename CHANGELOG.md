# Changelog

## 0.7.2 (2026-12-31)
**For security work: a session that Claude Code moved to a fallback model because a message was flagged comes back to your model by itself, and one session can sign in with another account.**

**What changes for you**
- **Back to your model after a flagged message.** Claude Code answers a flagged message on a fallback model (Opus 5.6: Opus 4.8) and then stays there. The new plugin `hr-return` switches back when that turn ends. If the conversation is flagged again at once, the next return waits 2, 4 and at most 8 turns; `/clear` and `/compact` return at once. Your saved default model and a model you pick yourself are never changed. The daily update installs the plugin; off with `claude plugin disable hr-return@claude-hr`.
- **No question first.** The managed settings now hold `switchModelsOnFlag: true` (Claude Code's own default without its one-time question). "Ask each time" in `/config` stays if you chose it.
- **`claude-hr --hr-account NAME`** signs one session in with the account that `ant auth login --profile NAME` stored, for example a Console organization that has access your plan does not. It refuses to start when that account is missing or signed out, or when another stored login would win, because Claude Code would use that one without saying so.
- The rules that keep credentials out of a session also cover the sign-ins `ant auth login` stores and `ant auth print-credentials`.
- OPERATIONS has a new section, "Security work: flagged messages and several accounts", with Anthropic's Cyber Verification Program, the real way to fewer flags.

**Limits**
- Tested with real interactive Claude Code 2.1.358 sessions against a fake API that flags on command, also through Headroom 0.46.0; not with a message that Anthropic's own checks flagged.
- A flagged request is never sent to another account, key or provider. If the fallback model declines too, it stays declined.
- A session started with a `--model` other than your saved default does not return by itself; it prints the command.
- Claude Code does not say why it switched. A switch within the same model family because a model is unavailable looks the same, so it is also tried again, at most every 8 turns.

## 0.7.1 (2026-12-25)
**A patch release that closes the gaps an audit of 0.7.0 found against the v9 plan: private plans can move to a new machine, a review or an approval can no longer be claimed without an observed cause, every delegated agent is counted and bounded, an urgent request opens its own work item, and the completion, handoff and GitHub states say what they know.** An enrolled engineering project becomes stricter in several places, and the managed `ask` rules grow: read "What changes for you" first. A machine that does not use the engineering workflow sees only the new `ask` rules and the migrate and pilot changes.

**What changes for you**

*Private plans and migrate*
- **`migrate export` now carries the private plans.** For every work tree that claude-hr enrolled privately on this machine (it must still exist, still have claude-hr's exclude block, and have `.claude/hr/` or `.claude/hr-eng.toml`) the regular text files go into the export under `state/engineering/<slug>/`, with a `state/engineering/index.json`. This is **on by default and client clones are included**: the export summary lists each work tree (name, cleaned origin, file count) before you confirm, and `--no-engineering` leaves the plans out. Every work tree gets its own slug (12 hex digits of a hash of the normalized `owner/name` of `origin` and the folder name, then `-` and its registry id in hex, always, so a clone that appears later changes no slug), so none is skipped for sharing an origin. The same secret scan, per-file and total size limits and withholding apply as for the other text. `migrate import` (a plan unless `--apply`) lists each exported work tree and the local clone it would go to: the one registered clone with the same origin (an export without an origin: the one registered tree of the same folder name that has no origin either, never a clone that has one), or the folder you name with the repeatable `--engineering-map SLUG=PATH`; several clones for one export, or several exports for one clone, are never guessed. When none is found it prints `no local clone found for NAME: clone it and enroll it (run claude-hr once in it; with auto-enrollment off run claude-hr-ctl eng enroll --private --apply in it), then import again, or name the folder with --engineering-map SLUG=PATH` and skips only that tree. It writes only into a git work tree, only after git confirms that the private paths are ignored, creates new files exclusively (a file that appeared after the plan is kept), never overwrites an existing file (a differing file stays, the incoming copy goes to the review folder under `incoming/engineering/`) except an unedited enrollment stub (an empty `CURRENT.md`, the README templates), which the incoming file replaces, looked at again just before the replace (a file that changed meanwhile is kept: `changed while importing`; the summary says `replaced a stub` or `kept your file`). **`.claude/hr-eng.toml` is never written by an import, in any state** (not over a file you edited, not over an unedited stub, not when none exists): it is the project's boundary, so the incoming copy always goes to the review folder. The import prints a `cp` (Windows `copy`) command only when the clone has no such file or only the unedited stub; for a file you edited it prints a compare command (`diff`, Windows `fc.exe`) and you merge by hand; for a folder, a link or a path with any character outside printable ASCII it prints none. It never touches tracked files, and refuses a malformed index or an unsafe path before it writes anything. The summary ends with one line per clone saying whether to enrol it first (copy the reviewed file or `eng enroll --private --apply`) and then run `claude-hr-ctl eng recover` there; a new session rebuilds the ledger from `state.json` by itself only while the ledger has no work items at all. Do not run `eng handoff write` first: since 0.7.1 it loads an empty ledger from `state.json` and refuses (exit 2) when `state.json` lists work IDs the ledger lacks, saying to run `eng recover`, or, when the file cannot be read into the ledger, to repair it (or upgrade claude-hr for a newer schema); deleting `state.json` is never the remedy. A refused work tree makes `import --apply` end with exit 1 after the rest was applied. The new machine needs claude-hr 0.7.1 or newer: an older importer drops `state/engineering/` without a word. This closes the first "Still open" item of 0.7.0.
- **A new state file, `state/eng-worktrees.json`** in claude-hr's state folder: the registry of the work trees enrolled privately on this machine (path, first seen, an integer `id`, `origin` with credentials, query and fragment removed; at most 500 entries, entries whose folder is gone drop out). Every private enrollment, `eng enroll --private --repair` and an import that wrote a file into the clone write it, and `eng unenroll --apply` removes the entry; a failure to write it never breaks an enrollment. A work tree that 0.7.0 enrolled enters it at its next session start under 0.7.1 (one small file read; nothing is written when it is registered) or with `eng enroll --private --repair`; its `id` is given at the first export at the latest.
- The private handoff `README.md` and the enrollment note no longer send you to the `claude-migrate` skill for something it did not do: they name `migrate export` and `migrate import`, and they say that owner proposals (`eng lesson promote` writes them under `lessons/proposals/`) are untracked local files in a private project, with no review path.

*Review, approval and delegation*
- **A review has to be observed before it clears a blocker.** `eng review record ... --verdict approved` clears a blocker only when a `reviewer`, `plan-reviewer` or `architect` dispatch of the item itself or of one of its ancestors was seen after the item's last open, revise or resume (a dispatch the hook asked about counts only once it is seen to have run). Otherwise the record is stored as `self_approved`, clears nothing and the command says so. For a review done outside Claude Code, `--independent-evidence TEXT` (one line, at most 300 characters, no secret or machine path) counts as the observation and is stored and shown. A rejection or a request for changes always records. `conflicting-evidence` and `failed-hypotheses` are no longer answered by `--subject milestone`. An asked dispatch that failed or was interrupted counts as no reviewer. New trigger `plan-review-due`, which follows plan changes and applies to a plan the item itself links. Only an approving, independent, not imported `plan` review of that plan **covers** a revision (also recorded under the names `plan-review-due`, `scope-change` or `requirements-intake`), and it covers the revision its reviewer read: the review stores the plan and that revision, taken from the newest `plan-reviewer` dispatch for this plan, or the current revision with `--independent-evidence`. A `plan-reviewer` dispatch alone never clears it. The plan a reviewer was sent to is the plan file its **prompt names** (an absolute path works, a different spelling does not): that evidence counts from any session or item of this work tree, at any age, bound by plan path, revision number and work tree. An approval is independent when you give `--independent-evidence`, when a plan reviewer read the plan, or when a reviewer, plan-reviewer or architect was dispatched after the item's last change; one that is independent only because a plan reviewer read an older revision does not answer a `scope-change` that fired at a later revision. The trigger is due when the newest plan review rejected the plan or asked for changes (until a newer approval covers it), when the plan has three or more requirements that no covering review has read (whatever the plan's age), or when the revisions since changed two or more requirement IDs. One independent review of a plan covers every work item of this work tree that links that plan. Events hydrated from `state.json` are shown and never counted. It is answered with `--subject plan` and is not a standing condition of a read, unchanged plan.
- **Every Agent or Task dispatch is judged, not only the plugin's eight roles.** The Fable authorization applies to any agent. `max_parallel`, `max_escalations`, `[providers] allow` and `[tools] deny` apply to an agent outside the plugin (Explore, general-purpose, another plugin's agent) **only when the project set them itself**, that is to a value other than the packaged default: enrollment writes every key, so a value equal to the default counts as not set (set another number to bound ordinary agents). The plugin's own roles are always bounded. Such an agent counts as a parallel worker, a request for `opus` or `fable` counts as an escalation (per work item; a session with no item counts its own paid dispatches of the last 20 minutes), and any `[tools] deny` entry refuses every such agent whose tools are unknown, except the read-only `hr-core` agents `explorer`, `log-triage` and `security-reviewer`. `eng route` and the hook share one counting function. When `[providers] allow` was changed by the project and the session's provider class is not in it, a dispatch **asks** (it never denies). A dispatch the hook asked about stops counting as in flight after 60 seconds unless it is seen to have run, so a declined ask does not lock delegation. An `architect` dispatch asks you to record failed hypotheses first when the item has none and no scope-change trigger is open.
- **Binding.** SessionStart adds one line `claude-hr binding MISMATCH (...)` when the origin or the working directory does not match `.claude/hr-eng.toml`, or, only when the project changed `[providers] allow`, the provider class; it does not compare the worktree (`eng bind check --work ID` does); it reads `.git/config` directly (no git process, no network) and only reports. `eng status` shows the binding the same way (the packaged `[providers]` list is left out unless the project set it); `eng bind check` still compares with it. The GitHub account is pinned by GitHub **writes** only (`sync push`, `replay`, `resolve`, `discover`): the first write that can read the account pins it (trust on first use) and prints one line on stderr; with a pin, a write refuses with `BINDING_MISMATCH` when `gh` is signed in as another account and with `ACCOUNT_UNREADABLE` when `gh` cannot say which (nothing is written or queued, also offline). `sync status`, `pull` and `ci` never pin or check. A plain `eng bind check` only reads the pin; `eng bind check --pin-account` pins or re-pins. `eng bind check` and `eng status` print what claude-hr enforces, what it asks about and what is advice only (ENGINEERING section 6).
- **New managed `ask` rules:** Edit and Write of `**/.claude/hr-eng.toml` and `**/.claude/hr/lessons/**`, and, in both the `claude-hr-ctl` and the `claude-hr ctl` spelling, `eng lesson trial` (next to `lesson promote`), `eng lesson specialist qualify`, `eng lesson curate ... --seal-legacy` and `eng bind check ... --pin-account` (the last two match in any flag order; a plain `lesson curate` is read-only and has no rule). The rules match the command line as typed and the `eng` parsers accept no abbreviated flag (`bind check --pin` and `lesson curate --seal` are usage errors), so an abbreviation cannot slip past a rule. There is no rule for `docs/lessons/` of a tracked project: the baseline applies to every project on the machine, and a pull request reviews those files. `claude-hr-ctl setup` writes the rules.
- **Lessons prove their approval.** `eng lesson promote` writes a `promotion` record into the lesson file (who, when, the trials, and a SHA-256 of the title, kind, triggers and the five content sections). A file that says `status: approved` without a consistent record by a person, or whose covered text changed after the promotion, is read as a candidate: `lesson search` does not return it, SessionStart does not name it, `lesson use` and `share` refuse it. `eng lesson curate` (read-only) lists it as `unpromoted approval` or `changed after promotion`, and `eng doctor` warns. A lesson promoted by 0.7.0 has no digest: it is still retrieved and listed as `approved under 0.7.0, not sealed` (by `curate`, `eng doctor` and one extra line of the SessionStart brief) until a person runs `eng lesson curate --seal-legacy [ID ...]`, which writes the record from the Log line and names whom it records; it is accepted only while its Log line has the 0.7.0 form (`promoted by NAME`) and its trials pass (a record-less `promoted by` approval needs that Trials history). A `shared ... authorized by` Log line never approves in the project's lessons folder; in the user-level client or shared store, which repository content cannot write, it approves a record-less copy that 0.7.0 shared there (listed as `approved under 0.7.0 (shared store), not sealed`, and `--seal-legacy` records the sharer). `eng lesson share` writes the promotion record into the copy, so a 0.7.1 share is provable. A demotion (failed trial, patch, revert, reject) leaves a record that is not an approval, and the newest promotion or demotion Log line is never trimmed. The digest is a consistency check, not a signature (see "Limits and not done").
- **Specialists need a stored qualification.** `eng lesson specialist qualify ... --by NAME --case-note T --counter-note T` stores `specialists/<name>.qualification.json`, `specialist list` shows the state of every draft, and `specialist activate --name N --to DIR --by PERSON` copies a qualified, unchanged draft into a folder named `agents` inside the project (a file in the work tree: in a privately enrolled clone it refuses unless git ignores the target) and refuses anything else (exit 2). Activation validates the whole file: only `name`, `description`, `model` and `tools` may be in the front matter, one line each, `You are the X specialist.` must be the first body line, and tools beyond Read, Grep, Glob and LSP need `--allow-tools NAMES`. `specialist list` shows `active, draft changed since activation` when the draft moved on. New `eng lesson propose ID [--form ...]` prints a proposal and writes nothing; for a skill proposal it first looks for an existing skill or agent that closely matches and drafts a patch for it.
- **Lessons reach the lead sooner.** `eng work new` (text output) prints up to three approved lessons that fit the objective and the next step. `eng work finish --milestone X` and `eng review trigger` print up to five lesson flags (duplicate, contradiction, stale, unpromoted approval, changed after promotion) and never block.
- **The `requirements-analyst` returns six parts** (Requirements, Overlooked, Assumptions, Dependencies, Checks, Questions) and the `eng-plan` skill tells the lead to record the IDs and the assumptions in the plan.

*Interruptions and sessions*
- **An explicit urgent request opens its own work item.** Only a prompt that starts, at its very start, with one of these phrases (a strict rule; ENGINEERING section 8 has the exact list): `urgent` followed by `!`, a spaced dash, a full stop or `fix`, `issue`, `bug`, `outage`, `incident`, `please`, or `urgent:` / `urgent,` followed by a request of at least three more words that is no enumeration, no `name = value` and has no list or `key:` line after it; `hotfix` or `emergency` as a bare word followed by a mark or a word such as `needed`, `please`, `now`, or ending the prompt (`Hotfix.py` does not count); `drop everything now` or `drop everything:` (`drop everything and ...` is not strict); `production is down`; `switch to ... now` only with `right now` or `now` ending the clause (not `now that`); or `stop what you are doing`, which also counts at the start of any sentence. It must not be a question, a slash command, a list item (`- Hotfix: ...`) or fenced code, and not a paste (at most 3 lines and 2000 characters). In a session whose item is active it opens a linked child `AUTO-<8 hex>` (at most one per session every 10 minutes), where the 8 hex digits are a keyed hash (the key is a random secret in the ledger, never exported, so an ID cannot confirm a guessed prompt): one generic criterion, the parent paused with its next action kept, the session moved to the child. The child's objective is the fixed label `auto-opened: priority switch`, never the text you typed, so the prompt reaches neither `state.json`, `CURRENT.md` nor the GitHub issue. When the child is finished or cancelled its sessions go back to the parent: a parent that only the auto-opened child paused is resumed automatically with its kept next action, after the commit of the finish or cancel (the injected line says so and does not name `eng resume`; when the automatic resume fails, the finish or cancel still stands and the parent stays paused), and a parent that a person paused with `eng work interrupt` stays paused (`finish` and `cancel` print `eng resume P --note T --next T`). No child is opened below three ancestors, when the item is not active, or when the hook has no session id. Every other match of the keyword detector ("switch to the feature branch", an unquoted "incident") keeps the 0.7.0 checkpoint and one line and opens nothing. **New switch `CLAUDE_HR_ENGINEERING__AUTO_CHILD`** (config key `engineering.auto_child`, default on, `0` turns it off; the hooks read the environment only). `CLAUDE_HR_ENGINEERING__NUDGE=0` now also turns off everything a typed priority switch does (checkpoint, line and child).
- `eng work interrupt` and `eng resume` take a repeatable `--assumption T`; assumptions show in `eng work reconcile`, in the resume output and in the SessionStart brief. `eng work reconcile` (and the resume report) also lists dependencies, plan decisions added or removed since the last checkpoint, changed paths and invalidated checks. `eng work interrupt` and `eng resume ID` leave a **pending attach**, a small note `eng-pending/<hash>.json` in claude-hr's state folder (30 minutes), which the first hook of that work tree takes to attach its session; the hook claims the note by renaming it to a name of its own, deletes it after the attach was committed and gives it back when the attach fails, so two hooks cannot both take it and a busy ledger loses nothing; a claim that a crashed hook left for more than a minute is deleted when the ledger shows it was used (the last 20 used claims are kept in the ledger meta row `pending.used`) and put back otherwise; a state folder that cannot be written does not fail the command.
- **SessionStart names more.** A paused item whose child is settled and was never resumed is named at every start with the exact `reconcile` and `resume` commands, a dead previous session is named, and in a list of several items one whose last session ended without `SessionEnd` is marked.
- **The substantial-work line is stricter** (at least 25 words, or 8 with implement, refactor, build, migrate, redesign, "add a feature" or "fix all", or 15 with a work verb; never a question or a slash command; once per session). An ordinary prompt starts no git process: the hook reads the ledger file directly (7 ms instead of about 140 ms per prompt in one in-process measurement on Windows), and with no ledger the once-per-session mark is a small marker file in claude-hr's state folder; the "no active work item" line comes only when the ledger is proven absent (the git directory read without git and no ledger file). In a submodule or a worktree with a relative path (a layout only git can read) a substantial or correcting prompt asks git once per two minutes per session at most, and a plain prompt runs no git.
- **Capture nudges.** After a correction phrase ("no," at a sentence start, "wrong", "that's not what", "you forgot", "still failing") in a session with an open item, and at a Stop after which a check of the item went from failing to passing, one line offers `/hr-engineering:eng-lesson` with the evidence reference. No model call, at most once an hour per session, off with `CLAUDE_HR_ENGINEERING__NUDGE=0`.

*Completion, plan and handoff*
- **`eng work finish` is stricter.** New blockers: `PLAN_DONE_WITH_OPEN_REQUIREMENTS` (plan status `done` or `complete` while a requirement is open or in progress), `REQUIREMENT_WITHOUT_CRITERION` (a root item that links a plan with `--plan`, while an open or in-progress requirement of that plan has no criterion on any work item of that plan that is not cancelled; judged per plan file, so another plan's `R2` does not cover it; an item that links no plan counts for the plan of its nearest ancestor that links one, so a child made with `--parent` and no `--plan` covers its parent's requirements) and `REVIEW_EVIDENCE_NOT_DONE` and `REVIEW_NO_NEXT_ACTION`, which block only when the item links its plan **and** the plan was materially revised (a quarter of the requirement IDs changed, or three revisions) since the item's last recorded plan review, else since its first check; otherwise they are printed as warnings. Recording a plan review (with an observed reviewer, a plan reviewer that read the plan, or `--independent-evidence`) clears them for the plan as it is then; the `scope-change` trigger counts the same way. `REVIEW_UNCLAIMED_FILES` is advice only and never blocks (no requirement has a Files list). The Stop hook applies the plan, coverage and criteria blockers but not the review triggers or findings, and says that `eng work finish` may block for more. `eng plan check` prints `REQUIREMENT_WITHOUT_CRITERION` as a finding without blocking. These codes are not in `model.BLOCKER_CODES`; they are defined in `plan.py` and `checks.py`.
- **A build that nothing checks is said aloud.** `RECIPE_BUILD_NOT_CHECKED` (a build or package check with no `produces`, or that no other check lists in `needs`) is a warning of `eng doctor` and `eng work finish`. A root item in a tree with no `.claude/hr-verify.toml`, or whose trusted recipe has no test, build or package check (lint only), still finishes but prints `locally_checked on criteria only: no trusted verification recipe covers build, test or package, so a broken build is not detected`, which is also written to the ledger and to CURRENT.md.
- **New `eng plan refresh [PATH]`** writes the plan's Work items table and a generated Latest evidence block from the ledger (state, the requirements each item's criteria cover, PR and issue URLs, never CI). Only those two parts change and a second refresh changes nothing. The ledger's text is escaped (backticks become quotes, `[ ]` become `( )`, `<` becomes `&lt;`, a token in an objective or next action that is a requirement, deliverable, added or deferred ID of that plan becomes `R-1` style, while words such as `EC2`, `UTF8` and work IDs such as `W12` stay as written) so a refresh cannot break a plan check, and a secret shape or machine path becomes `[withheld]` and is counted in the output. Evidence rows now record the revision of the project's authoritative plan when the item links none.
- **CI is no longer stored in tracked files.** `state.json` and CURRENT.md carry no CI fact; CURRENT.md says `Delivery: CI state is not stored: look it up on the PR (or run claude-hr-ctl eng ci)`. PR and issue URLs are listed under Open work. Failed hypotheses (the last 20 per item) now travel in `state.json`; a fresh clone shows them as context, never as evidence, for open items and for items finished or cancelled in the last 14 days (newest first, at most 8; the brief shows 2, CURRENT.md 3). A `state.json` written by 0.7.0 is not reported as behind.
- **A stale handoff is reported.** `eng handoff check` exits 1 with `stale: ...` when its Next action names (as a whole token; an ID that is a plain lowercase word such as `release` is ignored; a heuristic) a work item that is already `locally_checked` or cancelled, or when CURRENT.md is more than 7 days older than the newest code commit; SessionStart shows the work-item case; `eng handoff write` rewrites a handoff older than 7 days.

*GitHub*
- **Required checks reach the CI state.** `[github] required_checks = ["build", "test"]` in `.claude/hr-eng.toml` (new key, at most 64 names); when it is empty, `eng ci` and `eng sync` read the required checks of the base branch's protection and rulesets through `gh api`. A required check that is missing, queued or running is `pending`; one that failed, was cancelled, timed out, was skipped or ended neutral is `failure` (`eng ci` exits 1); with no known list the state is `unknown` (with a hint to list the checks), or `success` with the detail `no required checks configured` only when everything that reported succeeded. A skipped or neutral required check is a failure on purpose, stricter than GitHub's merge rule. A configured check name is as 0.7.0 allowed it (a letter, digit or `_` first, any text up to 200 characters, so `Lint & Test` loads) except control and invisible characters; the names read from branch protection and rulesets are never dropped: they are compared exactly and only what is shown (`eng ci` text and JSON, the CI detail) is escaped as `\uXXXX`, stripped of control characters and cut (`required_dropped` in `eng ci --json` is always 0). An `unknown` CI of another commit replaces the CI fact stored for an older commit.
- **Release and deploy are recorded** (absent when unknown), and only through the work item's own pull request: its merge commit, else its head. `tagged` means a git tag on that commit that the pull request's base branch contains, `published` or `draft` means GitHub also has a release for that tag; the deploy state is the newest deployment status of that commit. An item with no pull request has no release or deploy fact. `eng ci` reads HEAD and stores its candidate and CI only for an item whose own pull request is at HEAD or that has none. An item's pull request is, in this order, its sync link; the pull request of the checked-out branch when the item recorded that branch or you name it with `--work ID` (an active, paused or finished item of this work tree, else the one-line refusal `bad-work`); that pull request when the item is the sole one, which is the one active or paused item or, with none, the newest finished root item that has no branch, pull request or link (a plain `eng ci` after `eng work finish` and `gh pr create` stores it and records the branch). An item on another branch, an item `eng ci` did not choose and an item whose linked pull request cannot be read now print `ID: not this commit, ... (reason)` and keep their facts (nothing is stored for them; a finished item that was not chosen is not listed; a chosen item on a detached HEAD keeps its stored merge, release and deploy); one whose own pull request is at another commit still gets merge, release and deploy read from it. The JSON has `not_this_commit` and `branch_only`. After a sync the candidate commit is the pull request's head. **New `eng delivery show [--work ID] [--json]`** prints the five stages from the ledger without a GitHub call.
- **The record is found beyond 1000 issues, with one label:** every record carries the one repository label `claude-hr-work` (created once; dropped silently when the token may not create labels; the work ID is only in the body marker). The lookup order is the label list (to the end), the search API, then the plain list of 10 pages; a 429 or 5xx of the label list or the search falls through, and a failure after the first page of the plain list queues the write instead of opening a second record (see "Limits and not done"). A record made by 0.7.0 has no label and gets it with its next update.
- **`--milestone NAME`** on `eng sync push`, `replay`, `resolve` and `discover` records which milestone a GitHub write was authorized for (shown as `- Milestone: NAME`); `replay` records one `github-write` event per work item with only that item's actions. **`[github] write = false`** (new key, default true) makes those four commands refuse with `sync-write-off`; reading keeps working.

*Models and qualification*
- `eng model qualify --records FILE` prints recorded runs per task with quality columns (correct, missed, extra edits) before the token columns. `eng model report` lists every role: `never observed` for a role without runs and `UNAVAILABLE: reason` for one the policy would refuse now. No measured quality or token result exists yet.

*Worker pilot*
- **The pilot package is exercised in CI** (new job `pilot-e2e`, see "For maintainers").
- `pilot health` has two new items. **`routing`** compares with the newest snapshot the names (never values) of `settings.json` env keys that hold BASE_URL, GATEWAY, OMNI or PROXY, the hashes of `omni` launcher files in a few fixed folders only (the uv tool bin folder, `~/.local/bin`, `~/.claude-hr/bin` and the user systemd unit folders, never the rest of `PATH`), and the names of user unit files named proxy or omni (never their content). **`installed copy`** requires every source file of the package to be present and unchanged in `~/.claude-hr/repo` (a worker installed by an older package passes with a note). `pilot apply` over an installed copy that was edited since the last apply exits 2 with `installed-modified` and changes nothing; **`--force-replace`** goes on (the snapshot keeps the edit), and `preview` lists the edited files.
- **`preview` and `rollback` say what they touch.** `preview` says that apply re-applies the managed `settings.json` keys, the CLAUDE.md block, the plugins, Headroom, the scheduled jobs and `config.toml` (rewritten, with its comments lost, only when a lite Headroom footprint is chosen and not saved in it yet), which rollback does not undo. A successful `rollback` ends with `left as it is (rollback restores the code only)` and the commands that undo the rest by hand (`claude plugin uninstall`, `headroom install --version`, `schedule remove`, or `claude-hr-ctl uninstall` for everything); there is no `setup --skip` line, because a later setup or the update job applies the managed settings, the block and the plugins again.

*Defaults, reviewed before the rollout to more machines*
- **Repeated tool output is no longer replaced by a pointer.** Headroom's coding profile turned a second identical output into `[41L same as msg 2: ...]`, which the model cannot open (headroom issue 5064). The proxy now starts with `HEADROOM_DEDUPE=0`; a value you set in the environment that starts it wins. `doctor` says when a running proxy still has the old setting.
- **Serena is off by default** (`headroom.code_memory = "none"`). On one busy PC it was called 2 times in 34,000 tool calls, its start exceeded Claude Code's 30 s limit on some days, and versions before 2.0.0 can run code from a repository you open (GHSA-pp6p-xvxf-8hhx). `claude-hr-ctl setup --only mcp` removes the entry claude-hr registered (never one you changed or added) and `doctor` warns until then; the daily update does not touch MCP servers. If you turn it on, a stored pin from before 2.0.0 is resolved again.
- **`headroom-snip` is opt-in** (`headroom.install_plugins = false`): it is a Claude Code mod, code that runs unsandboxed with your permissions, from a repository that is not pinned to a commit. The other seven plugins still install by themselves, and the status line still shows the savings. A machine that has it keeps it: `claude plugin uninstall headroom-snip@headroom-marketplace`.
- `doctor` warns when Ponytail is on and `node` is not on PATH (its hooks need it).

*Documentation*
- ENGINEERING section 12.1 maps every v8 skill, agent, hook, command and script to its v9 counterpart or to a recorded decision to drop it; `docs/decisions/` has records 0002 to 0006; `docs/QUALIFICATION.md` holds the per-release record from 0.5.0 to 0.7.1 and the live items nobody could check here.

**Fixes**
- The daily update no longer tries to update the plugins built into Claude Code (`...@builtin`) and no longer reports them as failed.
- Headroom's data folder (plaintext copies of tool output) is made owner-only on Linux and macOS; a new machine used to show a `doctor` warning about it.
- `usage` knows the prices of Opus 5.6, Sonnet 5.6 and Fable 5.2 (they were counted at the higher price of older models).
- The proxy log is set aside when the proxy starts and the file is over 50 MB (it had no limit: 331 MB in ten weeks on a busy PC). A proxy that runs for months still writes one growing file.
- The v8 test map in ENGINEERING no longer names tests that do not cover the v8 assertion (the exact sender, add-on pinning, duplicate IDs).
- A skipped or neutral required check no longer counts as passed in the synchronized CI state (it did in 0.7.0).
- Sentences that the new behaviour made false are corrected in README, OPERATIONS, SECURITY and ENGINEERING (the old claims that `migrate` does not carry `.claude/hr/`, that required checks are only linked, that release and deployment are set by hand, and the descriptions of the nudge, `lesson curate` and the pilot rollback).
- A sentinel in the payload text of `Interrupt`, `PreCompact`, `SessionEnd` and `Stop` never reaches the ledger bytes (a test pins it). A test pins the repository's brief copy to the sha256 its plan records.

**Limits and not done**
- **Plan-reviewer evidence is bound to the plan path, the revision number and the work tree, not to the plan's content**, and an unasked plan-reviewer dispatch counts as recorded even if the call was then declined. A plan re-created at the same path with the same revision number, or an in-place edit of a plan body without `plan revise`, is not told apart; a content hash was left out because `eng plan refresh` rewrites the plan and would void every approval. The `review record` command sits behind a managed `ask` rule. Any approving review recorded after the item's last change still answers a `scope-change` trigger, except one that rests only on a reviewer who read an older revision.
- **The lesson digest is not a signature.** Someone who can edit a lesson and also recompute its digest can forge a record. What stands in the way is the permission prompt on `lesson promote`, `trial`, `share`, `specialist qualify` and `activate`, `curate --seal-legacy` and on edits to the private lesson folder. A tracked `docs/lessons/` has no such rule (the baseline applies to every project on the machine; a pull request reviews those files), and a relocated lessons folder (a project `[layout]`) is not covered either. The qualification of a specialist is reported by the person who ran the cases and is not a signature. A lesson approved under 0.7.0 has no digest to check: until a person seals it, its approval is only as strong as its Log line and trials, and someone who writes passing trials and a 0.7.0-form Log line is accepted as legacy until sealed. The trials gate stops accidental or naive hand approval, not an editor who also forges the plain-text Trials lines of the same file; the prompt does not cover Bash writes or the tracked store. The share-line fallback also reads a 0.7.1 store copy whose record was removed by hand as approved under 0.7.0 until a person seals it (the user-level store is not writable by repository content). Not checked: whether Claude Code ignores extra front-matter keys in an agent file (activation refuses them).
- **Private proposals have no review path** (E34): in a private project they stay untracked local files; `migrate` carries them as transport, which is not a review.
- **Advice, not enforcement:** the client label (it scopes lessons and the handoff; nothing in a session can be compared with it) and four deployment matters that claude-hr does not enforce and did not build: the launcher, per-client credentials, OS isolation and CI policy (branch protection belongs to the repository host). `[tools] deny` binds every delegated agent, not the lead's own tools, which stay under Claude Code's permission rules; the hook cannot see an agent's tools, so any entry refuses every agent outside the plugin except three read-only `hr-core` agents, and a committed `hr-eng.toml` with an entry switches ordinary subagents off (review that file like code). The exemption trusts the `subagent_type` name `hr-core:explorer` (and `log-triage`, `security-reviewer`): whether a project agent file or another marketplace's plugin can register an agent under such a name was not settled without a live Claude Code. File claims (`eng work claim`) stay advisory: two subagents under the same owner name do not conflict and no hook stops an edit outside a claim.
- **`eng sync push`, `replay`, `discover` and `resolve` have no managed Bash `ask` rule**: a broad `Bash(claude-hr-ctl *)` allow rule or bypass mode can pre-approve GitHub writes. `[github] write = false` is the switch that exists. The rule precedence (deny, then ask, then allow) was not run against a live Claude Code in this work.
- **The `ask` rules match the command line as typed.** The `eng` parsers accept no abbreviated flag, so `--pin` and `--seal` cannot slip past a rule that names `--pin-account` or `--seal-legacy`, but another spelling of the same command (an absolute path to the executable, a doubled space, an option before `eng`) is not matched by any rule (the reason is that a rule is literal command text; a hygiene test now keeps the rule names of `baseline.py` in SECURITY.md).
- **Not built:** a lesson lookup on every PreToolUse or prompt (a file scan or a process per call); lessons surface at SessionStart, at `eng work new` and by `lesson search`. Whether a model acts differently on a later task because of a lesson cannot be shown offline, and the `helped` counter is self-reported. Whether a captured plan means what the request meant is judged by the plan reviewer or the owner; the tool checks hashes and coverage only. Urgent detection is keyword based, and a substantial unrelated request typed while an item is open is still mixed into that item. A pending attach can be taken by another session's hook in the same work tree within 30 minutes (the CLI has no session id; `eng resume ID` again fixes it). In a submodule or a relative worktree a plain prompt starts no git, so a pick is attached by the next priority switch, substantial request or correction, or by the next session start. If two hooks restore the same stale claim within microseconds while a third takes the note, one pick can attach two sessions (the claims live in claude-hr's own `0o700` state folder, so only the same user's hooks can race; closing it by renaming first would open a crash window that loses the pick). A file system without hard links cannot put a stale claim back (the pick is lost after 30 minutes). Reconcile before resume is advice: `eng resume` accepts `--next` in the same call.
- **Private plans:** only work trees that claude-hr enrolled on this machine are exported (a hand-made `.claude/hr` is not); a work tree moved on disk drops out of the registry until it is enrolled, repaired or started in again; two sessions that start in two repositories at the same instant can lose one registry entry; the ledger (`.git/claude-hr-eng`) is not carried, and `eng recover` rebuilds it from the carried `state.json`.
- **Private plans leave by default, client clones included.** An opt-in default was not adopted (the design keeps the export on, so a new machine gets its plans back); instead the summary lists each work tree before you confirm and `--no-engineering` leaves all of them out. There is no per-tree choice, and no rule skips client clones. `migrate` runs `git rev-parse` (export) and `rev-parse`, `check-ignore` and `ls-files` (import) inside the work trees, so git can read that clone's own configuration; none of it fetches. The export also writes the registry file once when a 0.7.0 row has no `id`, also on `--dry-run`; the registry still stats every entry when it adds one (pruning, at most 500).
- **Delegation bounds** reach an agent outside the plugin only when the project set them itself, so a value equal to the packaged default (`max_parallel` 3, `max_escalations` 2, the default `[providers] allow`) cannot bound ordinary agents: set another number (the enrollment file cannot tell a default from a choice). Whether Claude Code reports a background agent when it is launched was not verified, so `max_parallel` counts foreground delegates until they report back. An item-less session that is attached to no item still counts toward an independent review of any item, because the CLI has no session id. `eng review trigger` (the display) judges a root item by its parent link, while `eng work finish` uses the open-parent gate. A plan reviewer's evidence is bound to the plan path, the revision number and the work tree, not to the plan's content: a plan re-created at the same path with the same revision number, or a branch switch inside one work tree, is not told apart (the `review record` command is behind an `ask` rule); a reviewer whose prompt names no plan is recorded against the item's plan or the authoritative plan (no content hash). A `scope-change` trigger is answered by any approving review recorded after the item's last change except the one that is independent only through an older read revision (it is not revision-aware otherwise; `plan-review-due` is). Events hydrated from `state.json` by an earlier 0.7.1 build carry no marker, so an imported item's own unmarked reviews still count for that item. A pinned clone that is offline, or whose `gh` cannot say who it is, refuses GitHub writes with `ACCOUNT_UNREADABLE` instead of queueing them.
- **Auto child:** its objective is the fixed label `auto-opened: priority switch`, so you cannot name it after your request (a local label would have to live outside the objective, which reaches `state.json`, `CURRENT.md` and the GitHub issue). A prompt that starts with `Urgent bug ...`, `Urgent fix ...` or `Hotfix needed ...` in ordinary prose, or with `Urgent:` and a sentence of three words or more, can still match; the cooldown, the question rule and the paste rule limit the harm, and `eng work cancel CHILD` resumes the parent. `Urgent the login is broken` (no separator) and `urgent: fix login` (fewer than three words after the colon: type `Urgent - ...` or a longer sentence) are not strict requests and only get the checkpoint line, as does `drop everything and ...`; `Urgent: a, b, c are down` (a three-item comma list) is read as an enumeration and opens no child. The strict rule does not need the older detector, so `OK. stop what you are doing, ...` opens a child (the other phrases count only at the very start). The automatic resume of the parent runs a git snapshot inside `finish` and `cancel` (never in a hook). A typed switch that is not an explicit urgent request still opens the ledger with git (it needs the fingerprint to checkpoint). The ledger-less nudge marker files (0 bytes, `state/eng-nudge/`) are never pruned.
- **Completion and handoff:** the exported time of a failed hypothesis is not kept on import (the ledger stamps the current time). A plan review recorded before 0.7.1 carries no plan revision: it covers the revisions dated on or before the day it was recorded (every revision so far only when the plan's revision log cannot be read), never a later one. The review findings count plan changes from the first executed check of the item, not from a revision stored when it was opened. The stale-handoff check is a heuristic: a sentence that names finished work in passing is still reported. `eng plan refresh` is manual: no hook and not `handoff write` calls it, because that would write a tracked plan file as a side effect. Requirement coverage judges only a root item that links its plan with `--plan`.
- **Pilot:** the repository cannot show that every pilot VM runs the same package digest. `pilot health` prints the version, not the digest: compare the digest in `~/.claude-hr/pilot/installed.json` on each VM, or run `pilot preview --sha256 DIGEST`, which says `already installed`. Rollback restores code only; `config.toml` is copied into the snapshot and never restored, and its hand-undo list has no line for it (restoring it from the snapshot would be a separate decision). The `routing` item compares with the newest snapshot, so a legitimate routing change after an apply turns health red until the next apply. The Windows scripts under `tests/windows` and `tests/pilot/sandbox-install.ps1` stay manual and were not extended.
- **GitHub:** the CI state, required checks, release and deploy stages, the label and the search were tested against a fake `gh` only. Evidence written as a GitHub check run needs a live repository (a GitHub App or a token with `checks:write`; not built). A repository of more than 1000 issues, with search unavailable, holding a 0.7.0 record that is older than the newest 1000, still does not find it; the release stage needs the tag to be local (`git fetch --tags`). An item with no pull request has no release or deploy fact (the ledger has no base commit to show that the item changed one), and a fact that an earlier build stored wrongly is not cleared (a known fact is never replaced by a missing one). When the label lookup or the search answers 429 or 5xx the lookup falls through to the plain list, which reads at most 1000 issues (10 pages of 100): in a repository of more than 1000 issues a retry after a lost create response, while both fail, can open a second record (making the label lookup queue the write would queue every write whenever it is rate limited). The account pin is written before the first GitHub write runs, not after the write succeeded; the label is made only when the token may create labels. The search API allows 30 calls a minute and indexes with a delay (the lookup then falls back to the label list and the plain list). `eng ci` exits 0 while required checks are pending (CI state is the signal, there is no gate for a release). A finished item that a plain `eng ci` served keeps its recorded branch, so a later run on another branch prints `its branch is X, not Y` for it. A pinned clone that is offline refuses writes instead of queueing them (an offline write queue for pinned clones is not built).
- **Live checks nobody could do** (what each would need is in `docs/QUALIFICATION.md`): the token and latency pilot (L3), a second native worker (L7), the routed worker (L4), a live Fable run (L5), a live GitHub pilot (L2), whether Claude Code delivers the `Interrupt` event and what a live model does with the new injected lines (L1), isolation and branch protection on a real repository (L6).
- **Not run anywhere:** the POSIX-only migrate tests (a link to the stub text and a link to a FIFO at the boundary file) skip on Windows and run only on Linux CI; macOS and a Windows account with link rights were not tried either (QUALIFICATION.md).
- **The v8 suite** (16 tests) cannot be reproduced from this repository and no transcript of its run is stored; "16 of 16" is the owner's statement.
- Unchanged from 0.7.0: the other "Still open" items and a VM that needs a new pilot package for each release.

**For maintainers**
- CI has an eighth job, `pilot-e2e` (Ubuntu, at most 45 minutes). `tests/pilot/sandbox-install.sh` builds the pilot package from the checked-out commit twice (identical bytes), verifies it with `sha256sum`, unpacks it, and runs preview, apply with the real installer in a sandbox, health, a second apply, rollback, an apply crashed at each of the six steps and the edited-copy refusal; any failure fails the job. It takes about 12 minutes in WSL; its time on a hosted runner is not measured.
- New test files: `test_eng_registry.py`, `test_eng_lessons_private.py`, `test_eng_completion_gates.py`, `test_eng_delivery.py`, `test_eng_interrupt.py`, `test_eng_oversight_gates.py`. `tests/migrate_helpers.py` and `tests/v9_exercise.py` were extended (the exercise runs step 2 with `CLAUDE_HR_ENGINEERING__AUTO_CHILD=0` and expects no CI fact in `state.json`). A symlink case in `test_eng_pilot.py` runs only where the account may create links.
- The suite counts of the release are in `docs/QUALIFICATION.md` once the release is made; the version is not bumped on this branch.

## 0.7.0
**A minor release: one setup instead of eight plugin profiles, a daily update that adds the plugins a machine is missing, and an engineering workspace that enrolls a git work tree by itself, privately, so it cannot reach a client's repository.** Several things change on a machine that is simply updated: read "What changes for you" first.

**What changes for you**
- **One setup, no profiles.** `plugins.toml` is one list of eight plugins: `hr-core`, `hr-gates`, `claude-md-management`, `security-guidance`, `context7`, `headroom-snip`, `hr-engineering` and `ponytail`. The profiles `minimal`, `standard`, `process`, `audit`, `full`, `lean-output`, `engineering` and `complete` are gone. A machine that was on `standard` gets `hr-engineering` and `ponytail` from the first update after the upgrade, with their costs: about 400 always-on tokens for the eight roles and about 1,600 for Ponytail (earlier measurements; `claude-hr-ctl footprint` measures your machine). Ponytail stays pinned to commit 84740e3 = v5.2.0, the last version before its in-process Claude Code "mod"; the pin is deliberate and `docs/ADDONS.md` says why it is not moved. It is the maintainer's own choice, not a recommendation for others.
- **`--profile` still parses, and does nothing.** `setup --profile X`, `plugins sync --profile X`, `install.sh --profile X`, `install.ps1 -Profile X`, `pilot.py apply --profile X` and `rollback --profile-only` are accepted with any value, so old runbooks and scripts keep working. Each prints `note: --profile is ignored; claude-hr has one setup since 0.7.0` and ignores the value (an unknown profile name is no longer an error either). `rollback --profile-only` is a real no-op: it prints the note on stderr and `nothing to do: --profile-only is ignored since 0.7.0`, takes no lock, touches no snapshot or journal and exits 0, so the old "remove only the engineering plugin" command can never roll the code back. The config key `plugins.profile` and `CLAUDE_HR_PLUGINS__PROFILE` are no longer read; an old `config.toml` that still has the key loads without a message. `state/install.json` no longer records a profile.
- **Superpowers, feature-dev, claude-security and skill-creator are no longer installable by claude-hr.** A machine that has them keeps them. `setup --prune` and `plugins sync --prune` now remove every user-scope plugin outside the list, so they remove these too. To add one yourself: `claude plugin install NAME@claude-plugins-official --scope user`. `docs/ADDONS.md` says why each was moved out.
- **The daily update now installs missing plugins. This relaxes the rule in SECURITY.md row 19** ("Third-party plugin code"), which said an unattended update never installs a plugin. After a claude-hr self-update the unattended baseline step re-applies the settings and the CLAUDE.md block as before and also ADDS the plugins of the list that are missing, under these limits: only from marketplaces that `setup` already registered, never with `-y`, never a marketplace add, never a prune or an uninstall, stdin closed, 120 s per plugin, and only when the claude-hr version changed and `setup` recorded the plugins step (a machine set up with `--skip plugins`, or before 0.2.0, is not touched; `doctor` says so when a plugin is missing). A plugin that needs a person is reported as PENDING in the update report, never as installed, and tried again at the next update; so is `skipped: claude not installed`. A marketplace is reported as not registered only when a plugin of the list that is missing belongs to it, so a marketplace removed by hand whose plugins are all installed keeps nothing pending; the step is recorded as done when nothing is missing, and the row says `(changed)` only after a plugin was really installed. Every unattended `claude plugin` call runs with claude-hr's state folder as its working directory, so `claude-hr-ctl update` started inside a cloned repository does not make claude read that repository's `.claude/settings.json`. A plugin you uninstall by hand stays uninstalled until the next release changes the version. Tested for real with Claude Code 2.1.347 on Windows (a throwaway config folder, stdin closed): `claude plugin install <id> --scope user` without `-y` installs all eight plugins without a prompt, in 1.5 to 2.2 s each. The new wording is in SECURITY.md row 19, the rules and the retry cost are in OPERATIONS ("Plugins after an update", "Keeping a plugin off").
- **The engineering workflow's SessionStart hook now starts Python once in each git work tree it has not seen**, to enroll it or to decline it (about 0.5 s measured on one Windows 11 PC: about 0.25 s for the enrollment itself and about 0.22 s to load it). A folder that is not a git work tree still costs only the small shell check. In an ordinary clone a repository that was declined for good gets a `no-auto` marker, and with `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` the shell check stops before Python starts (only the literal `0` is tested in the shell; the other false spellings are handled in Python, and an enrolled project still runs). Later sessions then do not start Python again.
- **Worker pilot.** `pilot health` always requires `hr-engineering@claude-hr` to be enabled in `settings.json`. `pilot rollback` is code only (the repo folder and the tool reinstalled through uv) and leaves plugins and `config.toml` alone; `rollback --profile-only` does nothing at all (see above). **Breaking for scripts:** the `--json` output of `preview` and `rollback` lost the `profile` and `profile_only` fields. Snapshots and interrupted journals written by 0.4 to 0.6 are still read, and the profile in them is ignored. `PILOT.md` and `qualification.md` in the package are updated.
- **`footprint.budget_standard_tokens` keeps its name** and now applies to the whole setup whenever it is above 0 (the default 0 still means no cap). The gate offer is no longer withheld for a "minimal profile".
- **`uninstall` now removes all four plugins of the `claude-hr` marketplace** (`hr-core`, `hr-gates`, `hr-engineering`, `ponytail`) and the marketplace; before, the last two stayed behind. Plugins from other marketplaces stay, as before.
- **`doctor`'s plugins check compares with the one list** ("N of the plugin list installed") and names a set-up machine whose record has no plugins entry.

**New: private enrollment of the engineering workflow**
- **A git work tree enrolls itself at its first session, privately.** The hook creates an untracked folder `.claude/hr/` (`plans/`, `decisions/`, `handoff/`, `lessons/`) and `.claude/hr-eng.toml`, and lists both in that clone's own git exclude file (a marked block in `info/exclude`, shared by linked worktrees). Nothing is written into `CLAUDE.md`, `AGENTS.md` or any tracked file, and no CODEOWNERS or "commit and push" note is printed. The first session adds one line saying what was created; later sessions add one line naming the private handoff.
- **It fails closed.** It writes the exclude block first, asks git (`check-ignore`) to confirm that both paths are ignored, and creates a file only then. It refuses and writes nothing when git does not confirm it: a `!` rule of the repository's own `.gitignore` that un-ignores the folder, a read-only `.git`, tracked files at those paths, a half-present block, a git directory of the other operating system, a symbolic link at `.git` or `.claude`, or a `.git` entry that names a repository folder it cannot verify as this work tree's own (see "Hardening from the release review"). A block it added is taken out again on a refusal. The `no-auto` marker is written only when the refusal is permanent (tracked files at the private paths, git does not ignore them, a condition of the next bullet, an unsafe path); when it may pass (git slow or missing from the hook's PATH, an exclude file that is locked, read-only or half-present, a configuration file that cannot be written) no marker is written, the session gets the usual frame plus one fixed line saying that the workspace could not be created this time and that the next session tries again, and every later session repeats that line while the cause lasts. Every later session in a private project asks git again and says how to repair it (`eng enroll --private --repair`) when the folder has become visible; `eng doctor` does the same.
- **When it enrolls.** Inside a git work tree; not the home folder, a file system root, a folder under `~/.claude` or claude-hr's folders, the temp folder or a folder that holds several repositories; no existing `.claude/hr-eng.toml`; no `docs/handoff/CURRENT.md` (a repository with its own handoff convention keeps it and can use the explicit tracked `eng enroll`, which is unchanged and stays for the owner's own repositories); no `no-auto` marker; `CLAUDE_HR_ENGINEERING__AUTO_ENROLL` not `0`. New config key `engineering.auto_enroll` (default true; the hooks read it from the environment only, like the other `engineering.*` keys).
- **New commands.** `claude-hr-ctl eng enroll --private [--apply] [--repair]` and `claude-hr-ctl eng unenroll [--apply] [--purge] [--yes] [--no-auto] [--json]` (a dry run unless `--apply`). `unenroll --apply` deletes `.claude/hr-eng.toml` and keeps `.claude/hr/`, reducing the exclude block to one line so the kept notes stay out of `git add -A`; `--purge` deletes the folder and the block; `--purge --yes` also deletes the files of this clone's ledger and keeps its `no-auto` marker. It refuses, dry run included, to delete the configuration or (with `--purge`) the folder when git tracks files there or cannot say, and it leaves the exclude block as it is while another work tree of the clone still has a private workspace. A plain `unenroll` lets the next session enroll again; `--no-auto` prevents that. A tracked project is left with `git rm`.
- **A new private project is quiet.** With no plan and no work item, Stop adds nothing and never blocks, there is no `PLAN_MISSING`, and a substantial-work prompt gets the usual single nudge line.
- **Fix: `verify init --write` keeps `.claude/hr-verify.toml` out of `git status`** through the clone's `info/exclude`, as the gate offer and `verify enable` already did, unless the project was enrolled the tracked way (where the recipe may be committed). All three find the exclude file through the same strict finder as the private enrollment, so none of them can edit another repository's exclude file.
- **Honest limits (also in README, OPERATIONS and ENGINEERING section 1.1).** The private folder belongs to one work tree (a linked worktree enrolls itself; the ledger in `.git` is shared). The exclude file is a seat belt, not a lock: `git add -f` still adds the folder, `git clean -fdx` deletes it, a fresh clone does not have it (the ledger in `.git` survives `git clean`, not a clone). Windows git and WSL git cannot read each other's worktree git directory paths: enrollment then refuses and writes nothing. A repository made with `git init --separate-git-dir` has no back-pointer to its work tree and is refused the same way. **Private plans are not backed up by claude-hr and `migrate export` does not carry `.claude/hr/`** (it reads `~/.claude`, claude-hr's config and notes about the machine; its `REPOS.md` comes from `git status`, which does not list excluded files), so they live only in that machine's clone.

**Hardening from the release review** (a security review and a correctness review of the branch, before release)
- **The git directory is verified, and an unverifiable one is refused.** `gitexclude.locate` refuses a `.git` folder that holds a `commondir` file; a `.git` file whose target holds a `commondir` but is not a verified linked worktree (it must sit in `<common>/worktrees/<name>` and its `gitdir` file must point back at this work tree's `.git`); and a git directory that is not `<top>/.git` unless its config names this folder as `core.worktree` (submodules have it). A repository made with `git init --separate-git-dir` has no such back-pointer and is refused, as is a subfolder of a repository that has no `.git` of its own. Nothing is written in any of these cases, so a planted `.git` entry cannot make claude-hr edit another repository's exclude file. A linked worktree whose back-pointer is a relative path is refused too (see "Still open"). `verify enable`, `verify init --write` and the gate offer use the same finder.
- **A private project keeps its layout under `.claude/hr/`.** In `[layout]`, `plans`, `decisions`, `handoff` and `lessons` must be `.claude/hr` or below it (exact case); anything else is a bad-config error that names the key, because only that folder is kept out of git. `entry` is not constrained: a private project never writes it.
- **`eng unenroll` is careful with what is not its own.** It refuses to delete `.claude/hr-eng.toml`, or with `--purge` the folder `.claude/hr/`, when git tracks files there or cannot answer, or when `.claude` (or a folder below it) is a symbolic link or junction, so a committed link cannot point the delete at a file outside the repository (a dry run too). The exclude block is shared by every linked work tree of the clone, so it is left as it is while another work tree still has `.claude/hr-eng.toml` or `.claude/hr`, or when git cannot list the work trees. `--purge --yes` deletes the ledger files but keeps the `no-auto` marker, so an earlier opt-out is not lost. On POSIX the recursive delete never changes the mode of what a link points at.
- **The `no-auto` marker means a permanent refusal.** A slow git, a git missing from the hook's PATH or a locked exclude file no longer marks a repository as declined for good: the session says so in one fixed line and the next session tries again.
- **The tracked-files check ignores case.** It uses case-insensitive pathspecs, so a tracked `.claude/HR/...` or `.Claude/hr-eng.toml` (the same folder on Windows and macOS) counts as a conflict.
- **The unattended plugin step runs in claude-hr's state folder, reports only what is missing, and says `(changed)` only after an install.** See "What changes for you".
- **`rollback --profile-only` is a no-op, and `uninstall` removes all four plugins of the `claude-hr` marketplace.** See "What changes for you".

**Tests and evidence** (per area, as the builders ran them; the full-suite counts are added at release)
- One setup and convergence: the profile tests were rewritten as single-list tests, with new tests for the ignored `--profile`, an old config, and the unattended step (it adds the missing plugin without `-y`, a marketplace or a prune; reports an unregistered marketplace and a plugin that needs a person as pending and retries; is version-gated, so a plugin removed by hand stays removed; the dry run names the step). Against the 0.6.0 code the new tests fail. The existing updater tests that asserted that an unattended update installs no plugin now hold only for a machine whose setup skipped the plugins step; a second fixture covers a machine that recorded it.
- Pilot and installers: the new and rewritten pilot tests fail against the 0.6.0 `pilot.py`, apart from a few regression guards that old snapshots and journals keep working; one test checks that `rollback --profile-only` leaves the installed version, the snapshots and the journal as they were. A Windows-only test binds `-Profile minimal`, `complete` and an unknown value through the real `install.ps1` parameter block with the PowerShell parser. `bash -n` on `install.sh` and the Linux e2e script, and `install.sh --profile minimal --help`, were run; the Windows verify scripts, the Docker e2e and WSL runs of `install.sh` were not.
- Private enrollment: new `tests/test_gitexclude.py` and `tests/test_eng_private.py` run real git, the hooks in process and through the real entry point, and the CLI through `python -m claude_hr.ctl`. They ran on Windows and in WSL (Ubuntu, git 2.34), where the symbolic-link and read-only-file tests, which skip on a Windows account without the privilege, also ran. Removing each of three guards (the exclude block, the git confirmation, the `CURRENT.md` condition) makes its test fail. Not run: macOS, a Windows account with symbolic-link rights, a real Claude Code delivering the hook.

**Still open**
- **Private plans have no migrate path.** `migrate` does not carry `.claude/hr/`, claude-hr does not back it up, and a fresh clone or `git clean -fdx` loses it. Until a path exists, copy the folder by hand when you move a repository.
- **Consolidate the two exclude helpers.** Both now find a clone's exclude file through `gitexclude.locate`, but `gate_offer.exclude_locally` (the recipe line) still has its own code for editing it, next to `gitexclude`'s atomic block writer.
- **A pilot package per release is still built and installed by hand**; a VM does not follow tags.
- **The retry cost of a plugin that needs a person.** A plugin the update cannot install unattended is tried again at every daily update: cheap when claude refuses at once, up to 120 s per plugin on a timeout. Recording the step when only install failures are pending would stop that, at the price of not retrying; this was left as is.
- **A plain `eng unenroll --apply` lets the next session enroll again** (as specified); whether it should place the `no-auto` marker by default is undecided. The auto-enrollment step has no overall deadline: its git calls (5 s each; two in an ordinary clone, more for a submodule layout) can pass the hook's 10 s timeout on a wedged machine (the result is an exclude block without a configuration file, which the next session completes). Generic "commit" wording remains in some templates that are copied into `.claude/hr/`.
- **The ignore check is not repeated for every prompt.** Whether git still ignores the private paths is checked at SessionStart and by `eng doctor`, not per prompt. A `!` rule that arrives in the repository's `.gitignore` during a session (a `git pull`, say) makes the folder visible to `git add -A` until the next session starts and warns.
- **The line for a transient refusal repeats every session.** While its cause lasts (a permanently read-only exclude file, a half-present block, a git that is never on the hook's PATH) each session starts Python, tries again and adds the same fixed line. There is no once-only memory, because writing a marker is what was avoided; a log line only is the alternative.
- **A refused git directory is not marked.** When `gitexclude.locate` refuses a layout (a planted `.git` entry, `--separate-git-dir`, a relative worktree back-pointer), there is no folder it trusts to put the marker in, so every session in that repository starts Python, finds the refusal again and says nothing. A linked worktree whose `gitdir` back-pointer is a relative path (git 2.48 and newer write it with `worktree.useRelativePaths`) is refused; this was checked by editing that file, not with such a git.
- **On Windows a plugin install can outlive its 120 s limit.** `procutil.run` kills the `claude` process on a timeout, but on Windows it then waits for the pipes to close, and a child process of `claude` that keeps them open (a `git` or `node` helper) can keep the call, and the daily update with it, waiting. This follows from how CPython's `subprocess.run` ends a timed-out call on Windows and was not reproduced. Not fixed; the fix is to run the call in a job object or to redirect its output to files.
- **A Windows self-update can leave the claude-hr tool environment half-deleted when a claude-hr session starts during its reinstall.** The helper waits for running sessions and refuses to reinstall while one runs, but a session that starts after that check can still hold files uv is deleting. Until a session-proof reinstall exists (build the new environment aside and swap it in): close every claude-hr session before `claude-hr update`, and do not start one right after it until `logs/self-update.log` shows a `post phase exit code` line. The repair is in OPERATIONS, Troubleshooting.
- Unchanged from 0.6.0: the Headroom start-up stall, the live-worker items L1 to L7, and the model choice being fixed roles plus a rule, not an automatic router.

## 0.6.0
**A minor release: a `complete` plugin profile, an effort level on every delegated role, a delegation rule in the managed CLAUDE.md, and lingering for headless Linux machines.** `standard` stays the default; nothing changes for a machine unless it picks `complete`.
- **New plugin profile `complete`** = `standard` + the engineering workflow (`hr-engineering`) + the vendored Ponytail. Pick it with `claude-hr-ctl setup --profile complete`, `install.sh --profile complete`, `install.ps1 -Profile complete` or `plugins.profile = "complete"`. Ponytail stays pinned to the last version before its in-process Claude Code "mod" (84740e3 = v5.2.0): from v5.3.0 on the plugin ships a mod that runs unsandboxed and can skip permission rules and hooks, so the pin is deliberately not moved (docs/ADDONS.md has the evidence and the numbers).
- **Fix: a worker on the `complete` profile was judged like one without hr-engineering.** `pilot.py` health did not ask for the plugin and a rollback to `complete` uninstalled it. Both now treat `complete` like `engineering`.
- **Roles carry an effort level.** `security-reviewer`, `planner`, `plan-reviewer`, `reviewer` and `architect` run at `high`; `requirements-analyst`, `builder` and `tester` at `medium`. A delegated role no longer inherits the session's own effort (a session started at `ultracode` made every subagent expensive; subagents and workflows are most of the measured token cost). The three Haiku roles set none: the docs list effort levels for Haiku 5.5 only, and the `haiku` alias is Haiku 4.5 on some providers. Claude Code does not validate the field, so `tests/test_roles_effort.py` pins every role's model and effort.
- **One delegation line in the managed CLAUDE.md** (about 60 tokens): when delegating, name the cheapest model and effort that can do the job. It is a request to the model, not an enforced router, and the baseline still never writes a model or effort setting into `settings.json`.
- **Linux: setup turns lingering on** for your own user on a headless machine (no `DISPLAY` or `WAYLAND_DISPLAY`) with `loginctl enable-linger` (no root on most systems, never a prompt, one place starts it, every failure is only a line of advice and never fails setup; undo with `loginctl disable-linger`), so the systemd user timers (daily update, monitor and proxy self-heal, maintain) keep running when nobody is logged in. A desktop is left alone. `doctor` has a `linger` line (WARN headless and off, INFO on a desktop, OK when on).
- **`doctor` says when plain `claude` bypasses claude-hr** (INFO `plain claude`): the shim is off by default, so editor extensions and scripts that start `claude` skip the proxy, limits and gate.
- **Still open:** model choice is fixed roles plus a rule, not an automatic router (research found no evidence that a prompt-only router beats fixed roles for coding agents); the Headroom start-up stall; the live-worker items L1 to L7; a VM needs a new pilot package for each release.

## 0.5.2
**A patch release that makes the Bash guard hook fast on any command, so the 10 s hook limit (after which Claude Code runs the command anyway) can no longer be used up by padding.** No new feature to switch on.
- **Fix: a long run of `env` words in front of `git` made the guard run past its limit (a defect of 0.5.1).** `env env env ... git push --tags` took 9.5 s at 24 KB and was killed at 32 KB, so nothing was asked. The `env -S` check
  read the words after every `env` again; it now makes one pass and still reads every `env -S` command line. 64 KB of `env ` now takes about 0.2 s.
- **Fix: the credential rules and the `--no-verify` check are linear.** The rules for reading credential files, `printenv`, `echo $SECRET`, `gh auth`, `op read` and `security find-*-password` had open-ended gaps that were read again from every
  start: a reader word repeated 4000 times before a credential file took 15 s at 16 KB and 20 s at 20 KB, and the `--no-verify` pattern took 30 s on 16 000 line breaks. They are rewritten so each stretch of a command is read once. What they ask about
  and block is unchanged: 876 000 generated commands and 16 million short word sequences gave no difference from the 0.5.1 rules. The worst padded input of 200 KB now takes about 0.4 s in the whole hook.
- **The `--no-verify` check reads the whole command (up to 64 KiB).** It was held to the first and last 4 KiB of a command over 8 KiB because it was slow, so a `--no-verify` in the middle of a long command typed into the PowerShell tool, or into a command
  that does not parse, was not seen.
- **Docs: the handoff (`docs/handoff/CURRENT.md`) no longer describes the 0.4.0 pull request.** It states the current objective and the next step, which resolves itself once the tag exists.
- **Still open:** the Headroom start-up stall (0.5.1 reports the stage that failed, the cause is not known), the live-worker items L1 to L7, and the VM, which needs a new pilot package for each release. The guard is a seat belt for a slip, not a gate for an adversary (SECURITY.md).

## 0.5.1
**A patch release: the nightly Headroom upgrade can pass again, the Bash guard asks before more outward actions, and the docs say who chooses the model and the effort.**
No new feature to switch on.
- **Fix: the Headroom upgrade test no longer fails for a proxy that runs with `--lossless`.** The smoke test (`update`, and `claude-hr-ctl headroom bench`) required the compression test to save tokens.
  A proxy started with `--lossless` (`headroom.extra_proxy_args = ["--lossless"]`, or `HEADROOM_LOSSLESS`) compresses without retrieval markers and saves nothing on the test payload, so every upgrade was rolled back, and the check of the restored,
  known-good release failed the same way (`rollback could not be verified`). The test now looks at how the proxy was started: a lossless proxy passes with HTTP 200, a well-formed answer that still holds every message sent, and the right version;
  any other proxy still has to save tokens, and the version check stays in both cases.
- **The real reason is recorded.** The report row and `logs/update.jsonl` now say which stage failed (`install`, `version`, `start`, `health` or `compress`) and why, in one short line without paths outside `~/.claude-hr`
  (before, only the last 160 characters of uv's output were kept, so the cause was never logged). `claude-hr-ctl headroom bench` prints the stage, the reason and which rule applied (lossless or not).
- **The Bash guard hook asks before more outward actions.** Pushing a tag (by name, `--tags` or `--follow-tags`), a force-push to any branch, deleting a remote branch or tag, `git push --mirror` / `--prune`, `git branch -D`, `git tag -d`,
  `gh release create|delete`, `gh repo delete`, `migrate export|import` however it is spelled (`python -m claude_hr.ctl`, `uv run`, a program with a path) and the worker pilot's `apply` / `rollback` get the same answer as the
  git confirmations that were already there: an ask, and a refusal under `security.profile = "strict"`. The older asks (`reset --hard`, `clean -f`, `checkout .`, `restore .`) are now read on words as well, so a long command no longer hides them,
  and `sudo -u x git ...`, `env -i git ...` or `timeout 60 git ...` are judged by the program behind the prefix. It looks only where a command starts, so a commit message or an `echo` that merely contains the words does not trigger it;
  `git branch -d`, `git tag -l` and a plain `git push origin main` are not asked. It is a check of the command text, not a security boundary.
- **`claude.default_flags` is documented and tested.** The list of flags put in front of every interactive and headless `claude-hr` launch has existed since 0.1.0 and was documented only by a comment in `defaults.toml`. README and OPERATIONS now show
  `claude-hr-ctl config set claude.default_flags "['--effort','ultracode']"`, where the flags apply (a session and a `-p` run; not `update`, `ctl`, passthrough subcommands, `agents`, `--bg` or a `claude` started inside a session)
  and the traps: headless runs pay for them too, `config set` rewrites `config.toml` without its comments, there is no `config unset`, and Windows PowerShell 5.1 strips the double quotes of a JSON-style list, so the
  documented spelling uses TOML single quotes. **Fix:** a value that is not a list (what PowerShell 5.1 stored) was split into single characters and handed to `claude` as about twenty junk flags; the launcher now
  ignores it, says so in one line and starts `claude` without it. New tests in `tests/test_launcher.py` pin the order (defaults first, typed flags after), the kinds that get them, nothing added when the key is unset and the bad value.
- **Docs: pooled-subscription proxies.** OPERATIONS ("Using your own gateway or router") now says why CLIProxyAPI, 9Router and similar projects are not an option for a Claude login (Anthropic's terms, imitation of the Claude Code client,
  reported account suspensions, open defaults), and that a base URL without a gateway credential leaves the saved claude.ai login in use.
- **Docs: who chooses the model and the effort.** A new section in OPERATIONS and a corrected README row: the main conversation is yours (flags, `/model`, `/effort`, your own `settings.json`, `claude.default_flags`; claude-hr writes none of them),
  a sub-agent runs on the `model:` of its own definition (`hr-core`: Haiku, Haiku, Opus; `hr-engineering`, only in the `engineering` profile and an enrolled project: see the table), the shipped Workflows name no model or effort, and no agent or skill sets an effort.
  `eng route` is a lookup, not an automatic router. `--effort ultracode` is `xhigh` plus the separate `ultracode` switch, and `ultracode` is not a valid `effortLevel` or `CLAUDE_CODE_EFFORT_LEVEL`.
- **Not fixed: the Headroom start-up stall.** On some nights a new Headroom release does not become ready within the 150 s start-up wait (it may still be loading its models) and the upgrade is rolled back for that reason.
  That is a separate problem with no proven cause: the wait was not changed. The report now says `start` and the last lines of the proxy log, so the next occurrence can be diagnosed. Until it is understood, the stop-gap is to pin the installed
  version (`headroom.version`, see Troubleshooting in OPERATIONS).

## 0.5.0
**`claude-hr-ctl migrate` and the `claude-migrate` skill move the Claude text state of one machine to a new one through a temporary private GitHub
repository that you name.** It is opt-in and adds nothing to a machine that does not run it: no hook, timer, network call or always-on token
(the skill is manual-only and pre-approves no command; `claude-hr-ctl --help` does not load the new code). The one change on disk: the managed
`settings.json` gains four `ask` rules (`claude-hr-ctl migrate export*` and `migrate import*`, in both launcher spellings), so a broad `Bash(claude-hr-ctl *)` allow
rule cannot pre-approve a push of your notes to GitHub or a write into `~/.claude`; the dry run and the plan ask as well.
- **`migrate export OWNER/NAME [--dry-run] [--yes] [--allow-owner OWNER] [--include-file PATH]`.** Collects text files only, every one scanned
  (a file that matches a secret pattern is withheld and listed by pattern name, never by value): `CLAUDE.md`, `settings.json`, `keybindings.json`, `agents`,
  `commands`, `skills`, `rules`, `output-styles`, `hooks`, `plans`, `agent-memory`, the plugin lists, the auto-memory of every project, claude-hr's `config.toml`,
  a sanitized copy of `~/.claude.json` (MCP servers and project trust, secrets masked), plus a machine inventory, a list of the git clones with their unpushed branches and stashes, and a
  manifest. Never session transcripts, `~/.claude/jobs`, credentials, logs, caches, symlinks, binary files or files over `migrate.max_file_kb`. It prints a summary before it pushes and
  asks (`--yes` skips the question; without a terminal it refuses). Pushing a second time with nothing changed is a normal "nothing changed".
- **Seven refusals before anything is pushed.** Not a plain GitHub `OWNER/NAME`; `gh` not logged in; owner is not the logged-in account or an allowed owner (or the repository is in
  `migrate.deny_repos`); the repository is not private (an unknown answer counts as not private), is archived, a fork or not writable; it is the remote of any git clone found on this machine
  (a client repository can never be chosen by mistake); it is not empty and was not made by claude-migrate (a repository written by the older private backup tool is refused as well); no confirmation. An export over
  `migrate.max_total_mb` is refused too.
- **How git is run.** In the tool's own temporary folder, never in the folder you started the command in (so the `.git/config` of whatever repository that is, or of a home folder kept in git, is not read), with only HTTPS to
  the named repository allowed, the certificate checked (the environment variables that could switch that off, `GIT_SSL_*`, `GIT_ASKPASS` and similar, are removed: that strip list is what protects it), and `gh` as the credential helper by its absolute path. The read-only questions about the git clones found on the machine
  (`REPOS.md`, also on `--dry-run`) run with every transport and lazy fetching switched off (`GIT_ALLOW_PROTOCOL=none`, `GIT_NO_LAZY_FETCH=1`, `-c protocol.*.allow=never`), so an unpacked archive that declares itself a partial clone with an `ext::` promisor remote cannot run a program; on Windows no path on a network share is opened in any spelling (`/\host\share` included), and git is not run in a clone whose own configuration names one (on Windows also not when it has an `include`, a `config.worktree`, a line ending in a backslash, or alternates of alternates).
  Of two files that differ only by case or accents, or a file and a folder that do, the export keeps the first and lists the other, so that the repository it writes does not hold a pair of names that `import` refuses.
- **`migrate import OWNER/NAME [--apply] [--expect-commit FULL_SHA] [--overwrite] [--map OLD=NEW] [--allow-owner OWNER]`.** Without `--apply` it prints the plan and changes nothing. It refuses a public repository and checks
  every file against the sha256 recorded in the repository's marker (an unlisted file, a symlink, an absolute or `..` path, a drive letter, a device name, a `.git` folder under any name such as the Windows `GIT~1`, two names that are one on a disk that ignores case, a folder that would become a bare git repository under another name (`HEAD` with `objects`, `refs`, `config`, `commondir` or `config.worktree`) or an oversized file refuses the whole import). The plan prints the commit it read and names every file it would restore
  with what is there now and marks the ones whose front matter names tools, permissions, hooks or MCP servers in any YAML spelling, or is not closed within its first 256 KB (it flags too much rather than too little). `--apply --expect-commit FULL_SHA` (the whole commit id the plan printed, 40 hex digits; a prefix is refused, because a pusher could grind a commit that starts with 7 digits) refuses when the repository changed after you read the plan, so a push in between cannot make `--apply` restore something you did not read; the skill always passes it. With
  `--apply` it restores `agents`, `commands`, `skills`, `rules`, `output-styles`, `hooks`, `plans`, `agent-memory` and each project's memory, renames project folders when the home path differs (`--map` adds rules)
  and keeps any file that exists here with other content (`--overwrite` replaces it after saving the old one). Restored files are owner-only (600, or 700 for a script), and so are the folders the restore creates (700). The marker fields and MCP server names it prints contain no blank, so a sentence of the repository cannot be read as an instruction. Settings, keybindings, `CLAUDE.md`, the plugin lists, the sanitized MCP list and claude-hr's own files are
  **never applied**: they are copied to a review folder under `~/.claude-hr/state/migrate/`, because claude-hr manages them (`claude-hr-ctl setup`). A repository of the older private backup tool is accepted and said to be
  not hash-verified.
- **`claude-migrate` skill (hr-core, manual-only).** `/hr-core:claude-migrate OWNER/NAME`: dry run, a plain-words report, your confirmation, then the push; on the new machine the plan, your confirmation, then `--apply` and the next steps.
  hr-core now has eight skills, seven of them manual-only. New `[migrate]` section in `defaults.toml`: `allowed_owners`, `deny_repos`, `repo_scan_roots`, `repo_scan_depth`, `max_file_kb`, `max_total_mb`, `extra_files`.
- **Limits, stated.** Text state only: conversations, logins, jobs, MCP secrets and withheld files are not moved. The scanner knows common secret shapes, not private text in notes. The hash check compares files with a marker stored in
  the same repository, so it catches damage, not someone who can rewrite the repository. `--expect-commit` guards the step between the plan and the apply, not a repository that was already bad when you read the plan. A download is bounded by its 10-minute timeout, not by a size, and on Windows a symbolic link to a network share is resolved by Windows before the check can refuse it. The temporary repository is never deleted by the tool: delete it yourself when the move is done. The tests use a local bare repository as the remote;
  **no live GitHub round trip was tested offline**. Procedure: [OPERATIONS.md](docs/OPERATIONS.md#moving-the-claude-text-state-with-migrate); threat model: [SECURITY.md](docs/SECURITY.md#moving-the-claude-text-state-migrate).
- **Fix: a gateway on localhost is no longer replaced by the Headroom proxy.** The launcher treated every loopback `ANTHROPIC_BASE_URL` as a
  leftover of its own and overwrote it, so a router or LiteLLM listening on `localhost:<port>` was silently bypassed for that launch. It now leaves a
  loopback URL alone when it is not Headroom's own port and something is listening on it (one TCP connect, 0.25 s at most, only in that case); a loopback
  URL on Headroom's port or one that nothing listens on is replaced as before. The branch for a gateway had no test at all: it has them now.
- **Docs: "Using your own gateway or router" in docs/OPERATIONS.md.** How the launcher treats a gateway, why a separate wrapper (like `claudehr-omni`) is the
  place for one, that a Claude subscription login must not be routed through third-party services, what a gateway costs (prompt cache, unsupported
  non-Claude models, client data), and the checked way to run exploration on Haiku (a project or user `Explore` agent; a plugin cannot replace the built-in one).

## 0.4.0
**The engineering workflow (opt-in): an enrolled project can always say what was asked, what is missing, what actually passed, what
changed during an interruption and what to do next.** It replaces the v8 worker add-on: its ledger,
routing, model evidence, hooks, agents and skills are ported (module map and "what happened to the v8 worker" in
[ENGINEERING.md](docs/ENGINEERING.md)), and the two things its own tests did not catch are fixed and tested by name: a green unit
test no longer hides a failed archive build, and a second clone recovers the first clone's objective and next action. A machine
that does not install the plugin and does not enroll a project gets no new plugin, hook, agent, skill, timer, network call or per-prompt
cost, and its existing commands behave as before; the one change on disk is that the managed `settings.json` gains 14 `ask` rules for the
new `claude-hr-ctl eng` verbs (a backup is taken first).
- **`hr-engineering` (new plugin, profile `engineering` only).** Eight role agents (scout, requirements-analyst, planner, plan-reviewer,
  reviewer, architect, builder, tester; only the last two may edit or run commands), nine manual skills, nine hooks. About 400
  always-on tokens for the roles when installed (`footprint` shows about 990 because it also counts the up-to-600-token session-start brief that
  only an enrolled project pays); in a project that is not enrolled a hook is one small shell and prints nothing.
- **`claude-hr-ctl eng` (new).** `enroll`, `status`, `resume`, `recover`, `work`, `check`, `plan`, `handoff`, `doctor`, `tidy`, `sync`, `ci`,
  `review`, `route`, `model`, `bind`, `lesson`, `pilot`; `--json` everywhere; exit 0 done, 1 blocked, 2 refused. `claude-hr-hook eng ...`
  is what the plugin's hooks run.
- **Evidence tied to content.** A check counts only when it passed, on the same content fingerprint (not the commit id), for the same
  criterion text and recipe, was run in this clone, and its artifact is unchanged. Evidence from another clone is shown, never counted.
- **A missing build blocks completion.** The recipe `.claude/hr-verify.toml` gains `kind` (lint, test, build, package, smoke, acceptance), `produces`,
  `paths`, `needs` and `expect_stdout` (a literal `{out}` in a recipe command is now replaced by the check's output folder);
  `eng work finish` refuses while a required check failed, never ran here, is stale, or its
  artifact changed; deleting the recipe after a check ran is the same refusal. Older claude-hr refuses a recipe that uses the new keys (it fails
  closed): see the rollback caveat in [OPERATIONS.md](docs/OPERATIONS.md#the-worker-pilot-package).
- **One plan, a handoff, and a hotfix that does not lose the goal.** `docs/plans/<date>-<initiative>.md` with stable IDs, the original
  deliverables captured by checksum and revision reasons; `docs/handoff/CURRENT.md` and `state.json` (sanitized: no transcript, no secrets,
  no absolute paths) regenerated on every change; `eng resume` in a fresh clone prints the original objective, what the hotfix changed, which
  earlier result is no longer valid and the exact next command. A linked hotfix of an open parent in the same worktree finishes on its own criteria and the parent's finish later gates
  the combined tree; a hotfix in another worktree must pass the build, package and smoke checks itself.
- **Folder tidy, GitHub reconciliation, lessons, governance.** `tidy` proposes a move map and applies only a hash-approved one, rolling back
  when the trusted build fails; `sync`/`ci` reconcile work items with one issue and one pull request each, only for the repository a person
  names in `[github] repo` (empty by default); lessons are procedural memory that is tested and approved by a named person; routing, model
  pins, independent-review triggers and budgets are in `.claude/hr-eng.toml`. OmniRoute stays Planned: nothing here sets a provider or
  edits a launcher.
- **Pilot package.** `python3 -I src/claude_hr/eng/pilot.py build . --out dist --number N` builds `claude-hr-worker-v9-pilot-N.tar.gz` and its
  `.sha256` from a clean commit; the standalone `pilot.py` inside it does `preview`, `apply --sha256 <digest>`, `health` and `rollback` with a
  lock, a journal, a snapshot and crash recovery (commands and caveats in [OPERATIONS.md](docs/OPERATIONS.md#the-worker-pilot-package)).
  Check the digest (sent to you out of band) with `sha256sum -c` or `Get-FileHash` BEFORE unpacking. The commands, as `tests/pilot/sandbox-install.sh`
  and `.ps1` run them in a sandbox (`N` is the package number, `<digest>` the sha256 you were sent; run them from the unpacked package folder):

  ```text
  python3 -I pilot.py preview ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>      changes nothing
  python3 -I pilot.py apply   ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>      [--profile engineering]
  python3 -I pilot.py health                                                                exit 1 when any item fails
  python3 -I pilot.py rollback                                                              the newest snapshot back
  python3 -I pilot.py rollback --profile-only                                               only the plugin profile back
  ```

  Rollback caveat: claude-hr older than 0.4.0 refuses a `.claude/hr-verify.toml` that uses `kind`, `produces`, `paths`, `needs` or `expect_stdout`;
  remove those keys from the recipe of each project that uses them and trust it again.
- **`init-repo --only eng`, `setup --profile engineering`** (installers accept the profile too), the `[engineering]` hook settings in
  `defaults.toml`, and the baseline's `ask` rules for `eng lesson promote|share`, `tidy apply`, `review record`, `pilot apply|rollback` and
  `check record`, so a broad `Bash(claude-hr-ctl *)` allow rule cannot approve for the agent what a person approves.
- **Hardening from four rounds of security review** ([SECURITY.md](docs/SECURITY.md#the-engineering-workflow), residual risks stated):
  one path check for every write, no links or Windows name aliases, bounded and non-backtracking globs, a hostile `state.json` or `.git` file
  cannot redirect a write or a ledger, GitHub text is adopted only from the logged-in user or a collaborator, secrets are scanned before text is
  cut, the pilot is built from committed blobs and unpacked with member and size limits.
- **Fixed by the independent review before this release:** the finish gate can no longer be passed by deleting the recipe, by opening an item under a
  cancelled parent, by a hotfix in another worktree, by changing 200 or more paths, by an unlinked item in a project that has a plan, or with smoke
  evidence for a build that was replaced; `finish` enforces the review triggers; a delegation that fails frees its slot; completion claims inside a
  negation no longer block a stop; secrets and invisible characters in work items do not reach the session brief; a session that died is reconciled
  on the next start; approved lessons are offered at session start; a brief checked out with CRLF is the same brief; an unchanged handoff makes no
  diff in a CRLF checkout; `.claude/hr-eng.toml` may start with a byte-order mark; `eng enroll` says `added` when it appended to an existing
  `CLAUDE.md`; `eng status` lists finished items whose evidence may have gone stale; a recovered clone shows the recorded issue and PR as unverified.
- **Not proven offline** (needs a live worker): real Claude Code hook delivery, a GitHub round trip, the token and latency comparison with the
  old setup, Fable entitlement, the routed `claudehr-omni` worker ([ENGINEERING.md](docs/ENGINEERING.md) section 11).

## 0.3.7
**Windows: claude-hr works where Windows refuses its launcher programs.** Fifth report from the PC that blocks `astral.sh` and
`claude.ai`, and now `claude-hr-ctl.exe` itself: Windows PowerShell stopped at the setup step with `Program 'claude-hr-ctl.exe'
failed to run: Access is denied`, and an Administrator PowerShell 7 with `... failed to run: StandardOutputEncoding is only
supported when standard output is redirected`. Those are one refusal: PowerShell 7 starts a program a second way when the first
fails, and that second start is what throws, which hides Windows' reason. The cause on that PC is unknown (ThreatLocker had been
removed; Defender attack-surface rules, AppLocker or an endpoint product are the usual suspects, and a refused new file next to
an allowed `uv.exe` and `python.exe` fits any of them). What claude-hr did wrong was to depend on files Windows may refuse.
- **`claude-hr-ctl launchers` (new) and a first `launchers` step in `setup`** (Windows). `uv tool install` writes `claude-hr.exe`,
  `claude-hr-ctl.exe` and `claude-hr-hook.exe`: new files, different on every PC. Each is started once with an argument that
  only prints something; one that Windows refuses (Windows error 5, 225, 1260, 1261 or 4551, believed only after three more
  looks over twelve seconds, since a scanner may still hold a fresh file) is moved aside as `<name>.exe.refused`, and two
  stand-ins are written next to it: `<name>.cmd` for PowerShell and cmd.exe and a shell script `<name>` for Git Bash (where the
  hooks and skills run). Both start the same entry point with `python -I -m claude_hr.<module>` (`-I`: `-m` would put the current
  directory first on the import path, and a launcher runs in whatever repository you are in). Every later look (setup, the post
  phase of an update, `launchers ensure`) probes again, so a launcher that starts again gets its name back and the stand-ins
  go, and a reinstall that writes a new refused launcher gets stand-ins again. Files that are not ours are never overwritten or
  deleted. `launchers.fallback = false` switches it off.
- **The cost is stated where it is incurred.** A `.cmd` hands its arguments to cmd.exe, which acts on `& | < >` and `% ^ !` in them
  and drops everything after a line break: never pass `claude-hr` text from an untrusted source that way (a script calls Python
  directly). `launchers.cmd = false` writes only the Git Bash scripts. The setup output, the installer's closing text, `doctor`
  and the docs all say so, and that this runs claude-hr through Python where the PC refuses the launcher programs (a policy of
  the organisation may be behind that: ask). Plain `claude` gets no such stand-in (`shim install` refuses): every IDE and script
  calls it with prompts.
- **Not covered, stated:** the end-of-turn gates of the `hr-gates` plugin start `claude-hr-hook` without a shell (exec form); whether
  Claude Code can start a `.cmd` that way was not verified, so on a PC with stand-ins assume the gates do not run.
- **Hardening (from the security reviews of this change):** the PowerShell tool is not let call a `.cmd` stand-in when anything
  after the call contains `& | < > ^ % !`, a line break (cmd.exe drops the rest of the arguments there), or a character with
  which PowerShell builds text at run time (`` ` $ @ ( ) { } ``;
  `Start-Process` is read whole, it takes arguments before the program). A permission rule or an approval prompt had judged
  the PowerShell text, and cmd.exe reads it again. The rule reads no PowerShell quoting on purpose: the first two versions did,
  and automated reviews found ways round each (backtick escapes, here-strings, a call inside `cmd /c "..."`). Strict (a pipe
  after the call is refused too); the message gives the Python command and the Bash tool, which have no such limit; best
  effort like the other guards, not a boundary. Stand-ins are only written by the Python of a `uv tool` environment
  (`uv-receipt.toml`): a development checkout or a venv under review never becomes claude-hr for every command and hook (a test
  run from a shell that exports `UV_TOOL_BIN_DIR` or `XDG_BIN_HOME` could not reach the real launchers either: the sandbox of the
  tests clears them, the guard that watches the real profile watches the stand-ins, and a relative value is ignored); a
  launcher that was already waited for is refused once, not four times
  (each refused start is an event for whoever watches the PC); the status line runs `"<python>" -I -m claude_hr.hooks statusline`
  by absolute path instead of the bare name `claude-hr-hook` (cmd.exe looks in the current folder first); a Python path with `!`
  gets no `.cmd`; `remove` takes the lock; the installer's evidence says to read it before pasting, and its copy-paste commands
  escape every single-quote character PowerShell knows.
- **Around it:** the status line runs the hook through Python when its launcher is replaced; Headroom is not downloaded where
  launchers are refused (`headroom.exe` comes from the same tool; the download is large) and a refused `headroom.exe` is
  reported instead of raising out of setup; `claude-hr-hook` runs with `python -m` (it had no `__main__` guard); `doctor`
  reports the state; `uninstall --purge` removes the stand-ins.
- **install.ps1:** the reason a program was refused now comes from Windows (a .NET start reports the Win32 error), so every
  PowerShell says `Access is denied (Windows error 5)`. A refused `claude-hr-ctl` no longer stops the install: setup runs through
  the tool's Python and the `launchers` step does the rest; if Python is refused too the install stops with the reason and both
  folders to allow. The installer prints what the PC recorded about the refused file (a Deny rule on it or its folder, security
  software that is present, a ThreatLocker that is still installed, and the Defender, code-integrity and AppLocker events of the
  last day that name it), tries `claude-hr-ctl` and `claude-hr` after setup, and ends with one of three texts. The running check
  also sees programs that run from the tool environment. The evidence is read even when Windows PowerShell inherits PowerShell 7's module path (it cannot load `Get-Acl` then; the CI runners hit it): the modules of the running PowerShell are loaded by their own path.
- **Tests:** real programs again (an execute-deny rule on a copy of `curl.exe` is the same "Access is denied"), in Windows
  PowerShell 5.1 and PowerShell 7; the stand-ins are run for real from PowerShell, cmd.exe and Git Bash, with arguments that
  contain spaces, `&`, `%` and `^`, with stdin, and with their exit code. `tests/windows/verify-windows-launchers.ps1` runs the
  real installer against a folder where every new file is refused (an inheritable deny rule) and lifts the block afterwards.

**Windows installer (`install.ps1`): found is not the same as working.** Second report from the same PC, after the fallbacks
below worked: `claude.ai` is blocked there too, winget installed Claude Code (a portable `claude.exe`, downloaded from
`downloads.claude.ai`, a different host), PowerShell found it on the PATH, and the last line of the installer, `claude --version`,
then died with `iex : Program 'claude.exe' failed to run: Access is denied` (Windows refused to start the program: security
software or application control on that PC). Three faults of the installer, none of them the cause of the block:
- A route counted as a success when the tool was on the PATH. Now the tool is started once (`--version`) after every route; one that
  will not start makes the route fail, and the next route is tried. A program that cannot be started is tried four times over
  15 s (a virus scanner may still hold a file written a moment ago); one that starts and fails is reported at once.
- When no route gives a working tool the message names the route, the path, Windows' own reason (without PowerShell's "At line"
  trace) and the command that shows it, and says that someone who manages the PC has to allow the file (and that a restart may
  be needed after a product such as ThreatLocker is removed).
- **A failing git or uv now says why.** Fourth report, from an Administrator PowerShell on that PC: `git could not fetch the
  claude-hr repository (check the URL and credentials)`. The installer had thrown git's output away and printed a guess, so
  nobody could see the cause (a first guess is git's "dubious ownership" check, which an elevated window can trigger on a
  folder another token created; not confirmed). The fetch, clone, checkout and `uv tool install` steps now show the last
  six lines the program printed, then a hint (for git: use a normal, not Administrator, window; git's message names the
  `git config --global --add safe.directory` command). Run the installer in a normal window: nothing in it needs Administrator.
- **claude-hr's own commands get the same check** (third report, after ThreatLocker had been removed and `claude.exe` ran:
  `iex : Program 'claude-hr-ctl.exe' failed to run: Access is denied` at the setup step). `claude-hr-ctl` is started once right
  after `uv tool install`; if Windows refuses it the install stops there with the path, the reason and the two folders to
  allow (`%USERPROFILE%\.local\bin`, `%APPDATA%\uv\tools`) instead of crashing in setup. What blocks it on that PC is not known.
- The last line crashed the script on any program that would not start. It is now a warning for a Claude Code that was there
  before (claude-hr installs anyway) and part of the install check for one that was just installed.
- Tests start real programs: a copy of `curl.exe` whose execute right is denied reproduces the exact error, and one that is denied
  at first and allowed on the second try stands for a scanner finishing. A Claude Code installed through winget is updated by
  winget, not by `claude-hr update` (stated in the README).

**Windows installer (`install.ps1`): a blocked download no longer ends the install.** The installer is fetched from `main`, so this
takes effect without a claude-hr release. Reported from a Windows PC where `irm .../install.ps1 | iex` stopped at the first
download with `Invoke-RestMethod : Unable to connect to the remote server` (PowerShell's message for a failed TCP connection to
`astral.sh`, so not TLS, DNS or a proxy login; most likely a firewall or web filter on that network) while GitHub, and so the
installer itself, was reachable.
- **uv has three routes**: Astral's installer, then uv's GitHub release (the zip is verified against the release's `.sha256`
  file before anything is unpacked, with .NET and not `Get-FileHash` / `Expand-Archive`: those are script functions that
  Windows PowerShell loads on first use, and on the CI runners that load failed; only `uv.exe`, `uvx.exe` and `uvw.exe` are
  taken out of the zip, by name; the folder is put on the PATH with `uv tool update-shell`, as Astral's installer does), then
  `winget install astral-sh.uv`. A route fails by throwing and the next one is tried; an installer that downloads but then fails
  while running (it could not fetch the program from its second host, `releases.astral.sh`) falls back too. **Downloaded
  installers run in a PowerShell of their own**: the real ones of uv and Claude Code end with `exit 1` when they fail, and
  run with `Invoke-Expression` (as `irm | iex` does) that `exit` closes the person's whole PowerShell window, error message
  and fallbacks included. Their output is shown, a failure keeps its exit code and last lines.
- **Claude Code has two**: the claude.ai installer, then `winget install Anthropic.ClaudeCode`.
- **When every route fails** the error lists each route with its reason (the URL is part of the message), then which of
  `astral.sh`, `releases.astral.sh`, `github.com`, `release-assets.githubusercontent.com`, `pypi.org`, `files.pythonhosted.org`
  and `claude.ai` this PC can reach (an error page counts as reachable), and how to install by hand.
- Downloads add TLS 1.2 where the .NET default lacks it (a system that decides for itself is left alone), wait at most 60 s and
  try twice; the progress bar is off (it makes Windows PowerShell 5.1 downloads many times slower). They are staged in a new
  folder under `%LOCALAPPDATA%\Temp` (not a `TEMP` that may be shared), checked there, run from there and deleted. The PATH of
  the running session is refreshed from the registry after each route instead of only gaining `~\.local\bin`. The signed-in
  user's credentials are deliberately not offered to a proxy: a rogue WPAD proxy could harvest them.
- **Tests** (`tests/test_installer_ps1.py`, Windows): the download block is cut out of `install.ps1` and run under the real
  PowerShell with the network, winget and uv replaced, so every route, the checksum refusal, an installer that ends with
  `exit 1`, the cleanup of the staging folder and each failure message are exercised; two tests use a real local server for the
  "error page is reachable, refused connection is not" rule. A security review of the first version found the proxy-credentials
  and shared-TEMP weaknesses (both removed); checking the real installers found the `exit` problem.

## 0.3.6
`claude-hr update` shows what it is doing, a run that ends early no longer locks out its own retry, and the background reinstall no
longer risks a half-deleted installation. From a Windows PC where `claude-hr update` moved the checkout to the new release and
then ended before launching the reinstall (cause not found: no crash, no stale lock, nothing in the event log): the installed tool
stayed on the old version, a retry answered "a reinstall was started in the last 15 minutes; waiting for it", and the command had
printed nothing for the whole minute, so it looked as if it had done nothing.
- **Progress lines.** At a terminal, `update` lists each component on stderr as it starts (`updating Claude Code (a new version
  takes about a minute) ...`). The report still comes at the end. The scheduled job and pipes get no progress lines.
- **The retry mark is written when the reinstall helper is launched, not when the checkout moves.** `state/self-update.json` made
  the next run wait 15 minutes for a reinstall; it was written before anything was launched, so a run that ended in between left a
  mark for a reinstall that never started. Now a run that ends early can be retried at once, a launch that fails or is interrupted
  (Ctrl-C, a closed console) clears the mark, and a reinstall that was launched still makes a second run wait. A mark that cannot
  be written (an antivirus scanner holding the file) no longer stops the launch. `logs/update.jsonl` gets a `self` row with action
  `launched` (and how: task scheduler, systemd unit or detached process) when the helper was started, so a missing launch shows.
- **The Windows helper does not reinstall over a tool environment that is in use.** It waits up to 2 minutes for the updater to
  exit and up to 2 more for every running `claude-hr` program. If one still runs from the tool environment when the wait ends (a
  session started right after `update`), the attempt used to go ahead, fail with `Access is denied` and could leave the
  environment half-deleted until a retry worked. It now logs `NOT reinstalling` and leaves claude-hr as it is; the checkout is
  already on the new release, so the next `claude-hr update` finishes the job once no claude-hr session runs (while one does, a
  plain `update` answers `deferred`). On Windows a reinstall that did not happen (this, or three failed attempts) clears the retry
  mark; on Linux and macOS a failed reinstall leaves it until its 15 minutes pass.
- **`update --force` under a running session says what will happen.** On Windows it queues the reinstall as before, but the helper
  skips it while a session runs; the report now says so (an `INFO:` line), and the `--force` help and the deferral hint no
  longer promise otherwise.
- **Tests.** Two updater tests and the helper tests no longer depend on whether a `claude-hr` session is running on the machine
  (they failed whenever one was); the sandboxed Windows self-update test waits long enough for a helper that has to wait for another
  session. New tests pin the order of the progress lines against the component runs, the mark on the Windows routes, the systemd
  route, a mark that cannot be written, an interrupted launch, and the helper's path comparison (case, a sibling folder) under
  real PowerShell.
- **Found by an independent review of this change** (fixed before release): a mark-write failure aborting the launch, the
  `--force` silence above, documentation that promised more than the code, and the test gaps in the previous bullet.
- **Documented** (OPERATIONS.md, Updates): the progress lines, "do not open `claude-hr` again until `claude-hr-ctl --version`
  shows the new version", how to tell whether the helper was launched, and the last-resort command.

## 0.3.5
The caps on Claude's background sessions now follow the machine as it grows, and `doctor` and the monitor show what the kernel really
gave them. From a Linux VM that froze twice while three background (`claude agents`) sessions ran an unbounded `jest` suite: the wrapper
that caps those sessions had been written for the VM's old size (7.6 GB RAM, so a 4 GB soft limit for the whole group) and nothing
re-checked it after the VM was resized, doctor printed a freshly computed per-session number instead of the cap the running scope
had, and the monitor (every 15 minutes) looked at RAM, disk, `~/.claude` and the proxy, not at the scope. The exact stall mechanism
could not be confirmed (the kernel logs were gone); the stale cap, the shared scope and the blind spots could, from the code and the
machine's own files.
- **The wrapper is kept right for the machine.** It records what it was sized for (`# sized for:` line), and the scheduled monitor
  re-writes it when RAM, CPUs or `resources.*` change by more than 5% (`monitor.heal_resource_caps`, on by default; `doctor` shows
  `agent caps` with both sizes while it is stale). A wrapper from before 0.3.5 whose limits are still right is re-written once to add
  the record, without a warning.
- **The scope that is already running is raised too.** The background service keeps its scope, and its caps, for days, so a new wrapper
  alone changes nothing. The monitor raises a running `claude-hr-*.scope` with `systemctl --user set-property --runtime` (verified on
  systemd 249): never given a cap it did not have, no restart, and a soft limit the config no longer wants (`memory_high_gb = 0`) is
  lifted. A LOWER number (the VM shrank) is not applied to a running scope: `doctor` flags it as larger than the machine allows and
  `claude-hr-ctl daemon restart` replaces it once no session is running.
- **`doctor` reads the running scope** (`agent scopes`): what it holds without reclaimable page cache and with it, hard cap and soft
  limit, tasks, how often it went over the soft limit and reached the hard cap, with a warning near the ceiling or when the scope does
  not match this machine. `agent caps` is only shown when the caps can really be applied (a systemd user bus). It also says when
  `resources.cpu_quota_pct` is set but a running scope has no CPU limit, and why: the cpu controller is not delegated to the user
  manager (systemd accepts `CPUQuota` and does nothing), or the scope was started before the setting.
- **The monitor watches the scope and the kernel's pressure stall information.** New alerts `scope-full` (the working set, not
  `memory.current`: a long-lived scope keeps clean page cache up to its soft limit, which a test showed reads as "full" with pressure
  0.00), `scope-capped` (reached the hard cap), `scope-oom` (lost a process to the OOM killer; both counted since the previous tick,
  including everything a scope that appeared in between has counted so far) and `pressure` (memory or I/O stalled tasks for 20% of the
  time since the previous tick, from the cumulative stall counters, so a stall in the middle of the 15 minutes is not missed;
  thresholds `monitor.scope_warn_pct` and `monitor.psi_warn_pct`). A damaged `state/health.json` no longer stops the monitor.
- **The wrapper now honours the config it ignored:** `resources.cpu_quota_pct` (per session, times the up to four the shared scope
  holds, at most all cores) and `resources.memory_high_gb = 0` (no soft limit: the kernel kills at the hard cap instead of
  throttling the allocating tasks above it).
- **Not changed, on purpose:** the soft limit stays at 75% of the hard cap. It was an unexplained default since 0.1.0; measured now
  on real cgroups (a 2 GB scope, swap off, 3 sessions of 350 MB timing small allocations, 15 workers growing towards 3.3 GB): at 75%
  the workers were slowed to a crawl, nothing was killed and the sessions' allocations took 2 ms at most; at 90% the workers broke
  through to the hard cap after 16 s and the OOM killer killed a session twice (it takes the largest process, not the runaway); with
  no soft limit it killed a session after 1.5 s. A narrower band, or `memory_high_gb = 0`, trades a slow test run for a dead session.
  The test was anonymous memory only, so it does not explain the VM freeze; that cause is still open. Also unchanged:
  sessions hosted by the background service are still not counted by admission control (they are bounded by their shared scope; the
  docs now say so); the monitor still runs every `monitor.interval_minutes` (15; `schedule install` applies a changed value), so an
  alert follows an event rather than predicting it; and sessions do not get a scope each (a scope created inside another is a sibling
  and would escape the shared cap). Bounding the test runner remains the real prevention: `jest --maxWorkers=2`, `pytest -n 2`,
  `cargo test -- --test-threads=2`.

## 0.3.4
The managed CLAUDE.md block now nudges security-sensitive changes to the security reviewer that `hr-core` already ships.
- **One new baseline line** (Security section): if the change touches authentication, file paths built from untrusted input,
  subprocesses, SQL, deserialization, secrets or crypto, call `hr-core:security-reviewer` before the final answer and fix what
  it confirms; a trivial edit, docs or a test-only change needs none of it; it applies only if that agent is listed. The reviewer
  is read-only and pinned to Opus, so a trigger costs more on that step. Run `claude-hr update` to re-apply the baseline.
- **Measured** (headless, Sonnet at medium effort, own login, rule delivered with `--append-system-prompt`): on a path-traversal
  hardening task the reviewer ran in 3 of 3 runs with the rule and in 0 of 1 without it (run cost $0.22-0.24 with the review
  against $0.14 without; all runs passed the hidden checks, 18 of 18). On controls it ran in 0 of 4 runs (a trivial fix twice, a
  feature task twice). Small n, one task of this kind, Sonnet medium rather than a long Opus session: a rule is a nudge, not a
  guarantee. A rule of the same kind for a planner and a code reviewer (vendored ECC agents, an earlier experiment) routed
  poorly (planner 0 of 8 qualifying runs, code reviewer about 1 of 8), so only the security line ships and no ECC code is included.

## 0.3.3
No token cap by default, and ECC, Ponytail and Chisle were tested head to head instead of judged on paper.
- **`footprint.budget_standard_tokens` is now 0 = no cap.** It was 1500 and made `doctor` warn and `footprint --strict` fail above
  it (standard profile only). A cap limits what the setup can do without making the model any smarter, so `footprint` and
  `doctor` now measure and show the always-on estimate for every profile and refuse nothing. A number above 0 still turns the
  warning and `--strict` on. docs/ADDONS.md admission rule 5 says the same: measure the cost and justify it, no fixed cap.
- **Measured, not estimated** (docs/ADDONS.md): each add-on loaded for one headless session with `--plugin-dir`, nothing
  installed, own login, Sonnet at medium effort, five small Python tasks with hidden checks (47 runs, about $4.60 in total).
  ECC adds 13,635 tokens to the first request, doubles the cost of a run ($0.137 against $0.069) and adds about 13 s, was never
  asked to invoke a skill or agent, and its hooks write a log of every Bash command into `~/.claude`; hidden checks passed
  9 of 9 against 8 of 9 without it, and the one miss did not recur in four repeats. Ponytail adds 1,591 tokens, cuts output by
  about 27% and costs the same per run. Chisle adds 1,920 tokens, cuts output by about 21% and costs 5% more per run; its tool-output
  trimming removed the decisive line from the middle of a long log in 3 of 3 runs, and the model found it again only because it
  noticed the marker. None of the three is enabled by default. Small samples: they say what the extra listing bought on small
  tasks, not what it would do on a long planning task.

## 0.3.2
Cost visibility: the plan meter is shown as cash, and the usage ledger's prices are corrected. From an audit of where tokens and
money go: a full 7-day window quietly turns further use into extra-usage charges, and nothing here said so.
- **`status`, `doctor` and the status line show the plan meter.** Once the 7-day window is full, extra usage is billed at API
  prices. Headroom already polled the meter; nothing showed it. `claude-hr-ctl status` now prints the extra-usage dollars and a
  warning when the window is full and extra usage is on (or at 80% of its monthly limit); `doctor` has a `plan meter` check
  (WARN in those cases, INFO when the window is nearly full); the status line adds `7d` from 80% and the extra dollars when the
  window is full. No network: it reads the poll Headroom keeps in `headroom/subscription_state.json`, and a poll older than 30
  minutes is shown with its time.
- **`usage` prices are corrected.** Sonnet 5.5 cache hits were priced at $0.20 per million tokens; the pricing page lists $0.10
  (0.05x the input price, as for Opus 5.5), which inflated the weekly estimate by about 28%. Fast mode was ignored: a message
  whose usage says speed `fast` on Opus 5.5, 5 or 4.8 now costs twice the price in every class. The report footnote says what is
  and is not modelled.
- **The `~/.claude is large` alert is honest.** It says "at least N GB" when the size scan ran out of time, and that finished
  workflow scratch under `~/.claude/jobs` is only removed after `maintenance.jobs_retention_days`, so `cleanup` may free little
  today (it used to ask for a cleanup that could reclaim nothing).
- **The managed CLAUDE.md gets one line:** before a workflow or a fan-out of more than ~10 agents, check the plan meter; with the
  7-day window above 90% or extra usage being spent, use fewer agents, Sonnet for mechanical stages, or defer.

## 0.3.1
The git guard now asks about more ways of skipping hooks, and Everything Claude Code (ECC) was reviewed and rejected.
- **The bash guard reads git commands as words, and keeps the old pattern as a backstop.** It now asks before `git commit -n`
  (also inside a cluster such as `-an`), abbreviations of `--no-verify` from `--no-veri` on, and `git -c core.hooksPath=` (also
  `--config-env`), and it follows `$(...)`, backticks, `sh -c '...'` and `eval`, line continuations, `if`/`then`/`exec`/`env`
  in front of git, and quoted separators. It no longer asks when a quoted commit message only mentions `--no-verify`. The old
  pattern still runs (with quoted `-m` / `--message` values cut out), so nothing it asked about before is lost except such
  messages. Measured on the test commands (tests/test_hooks.py): of 51 that skip or redirect hooks the old pattern asked on 9
  and the new guard asks on all 51; of 25 harmless ones (commit messages that mention the flag, `git push -n`, `--no-verbose`...)
  the old pattern asked wrongly on 6 and the new guard on none. The decision is still an ask (a refusal under
  `security.profile = "strict"`), an error falls back to the old pattern, and no hook, process or token is added. The PowerShell
  tool, commands over 64 KiB and unbalanced quotes use the old pattern alone (documented in SECURITY.md). The test inputs are
  short command strings taken from ECC's `block-no-verify` tests (MIT, credited in tests/test_hooks.py); no ECC code is copied.
- **`plugins audit` flags ECC** (`ecc`, `everything-claude-code`) if it is installed, and a test keeps it out of every profile
  and the marketplace.
- **Docs:** the ECC review in `docs/ADDONS.md` (what was found, which figures are measured and which inferred, why it was not
  adopted, when to revisit) and a vetting checklist for third-party code (admission rule 6); the e2e scripts check the new
  guard cases.

## 0.3.0
`claude-hr update` now updates everything, and the token ledger sees the subagent work that is most of the volume.
- **`claude-hr update` (and `claude-hr-ctl update`, and the daily job) updates the whole setup:** claude-hr itself, Claude Code,
  Headroom, user-scope plugins and their marketplaces, then re-applies the settings baseline and CLAUDE.md block, restarts the
  Headroom proxy only when no session runs and it was started with older settings, and prints one report (component, before ->
  after, result; `Everything is up to date.` or what is pending/failed and why) with a health verdict. Until 0.2.3 `claude-hr update`
  only ran Claude Code's own `claude update`; that is now `claude-hr update --claude-only`. Flags: `--check` (a preview of current ->
  target per component, still runs `git fetch`; plugins cannot be previewed), `--only` (now also `baseline`, `proxy`; always the
  fixed order), `--no-restart`, `--force`, `--allow-downgrade`. Exit codes: 0 ok, 1 a component failed or could not be checked,
  2 usage error, 75 deferred because sessions run or another update is running (the scheduled job counts 75 as success). A
  cross-process lock (`state/update.lock`) keeps two updates from running at once.
- **The part that needs the new code runs after claude-hr itself was reinstalled:** the detached helper (Windows scheduled task
  through `conhost --headless`, systemd unit, detached spawn) chains `python -I -m claude_hr.ctl update --post` in the state folder
  after a reinstall that exited 0; the result is in `state/update-last.json` and `claude-hr-ctl status`. The session guard is asked
  again right before the reinstall. Under systemd a stale proxy is stopped and the monitor job or the next launch starts it (a proxy
  started inside the transient unit would die with it).
- **Claude Code was frozen on this kind of machine:** `claude.channel` defaulted to `stable` while the user's own
  `autoUpdatesChannel` said `latest`, and the built-in auto-updater is off, so nothing ever moved. `claude.channel` is now `auto`
  (the user's `autoUpdatesChannel` when it is stable/latest, else stable); the report shows the channel in force and what it offers
  instead of a bare "not downgrading"; `doctor` shows it and warns when an explicit setting disagrees.
- **`doctor`/`update` say it when Claude Code runs outside claude-hr:** plain `claude` sessions are not routed through Headroom and
  not counted by the session guard (an INFO line says how many, and whether they use the proxy through `ANTHROPIC_BASE_URL`, in
  which case they also block a proxy restart or a Headroom upgrade).
- **With the `claude` shim,** `claude update` typed in a terminal means update-everything; scripts, IDEs and CI still get Claude's own
  updater. The POSIX shim script now passes `--hr-shim`: run `claude-hr-ctl shim install` again to refresh an old shim.
- **`usage` counts subagent and workflow transcripts.** The ledger, `usage --tools`, `plugins audit` and `status` read only
  `projects/*/*.jsonl` before; on the author's machine subagents are about 67% of the prompt volume and 78% of the output, and the
  numbers were understated about three times. The report adds an estimated API list-price cost (`est.cost`, `n/a` for an unpriced model;
  tiered/long-context/batch pricing ignored; an estimate, not a bill), a main-vs-subagent split and a note when subagents are more
  than half. `--no-subagents` gives the old numbers. Messages are de-duplicated by (message id, request id) across files; scans are
  capped (120 s, `status` 15 s) and say so when cut short; unreadable files are counted; on Windows long transcript paths are opened in
  the extended-length form. The weekly snapshot stores seven whole days from complete scans only, labelled `main+subagents`.
- **The credentials scan finds what it missed:** `doctor` said "MCP literal secrets: none" while `~/.claude.json` held plain-text
  (temporary) AWS credentials in a project-scoped MCP server. It now scans project-scoped servers, settings files and project
  `.mcp.json` files (regular files only, bounded, per-file error isolation), recognises passwords in connection strings and opaque
  Authorization headers, ignores references and file paths, sanitises every printed name, and says what a cap left unscanned.
  `creds scan` reads main sessions before subagent transcripts so the 400 MB budget covers the sessions that matter.
- **Review:** an adversarial review (5 reviewers, a reproducer and a refuter per finding) confirmed 49 issues; all that mattered are
  fixed, among them `--no-restart` being ignored by the Headroom upgrade, a stale proxy record that could make the updater stop a
  proxy it did not start, an exception during the Headroom upgrade leaving the proxy down, `python -m claude_hr.ctl` importing from the
  user's current folder, untrusted project files read without limits, and report text that said "up to date" next to a failure.
- **Not done, on purpose:** Ponytail and Chisle stay off (Ponytail is vendored and opt-in; Chisle is not in the project: its terse,
  "lazy first" rules conflict with ultracode and its output trimming can drop errors); the Serena pin changes only with a claude-hr
  release; uv, git and Python are not updated by anything.

## 0.2.3
- **Fixed: false "Headroom proxy down" alarms.** A proxy nobody has asked for a while answers its first request slowly (0.4-0.8 s
  measured on Windows, the first `/health` after 15 idle minutes), while the quick probe gives up after 0.6 s; the next request
  takes a millisecond. The monitor job (every 15 minutes) therefore raised "Headroom proxy down" and "proxy restart requested" at
  most of its ticks for a proxy that was running fine, `doctor` and `status` could print "not serving" right after a quiet spell,
  and the launcher printed "waiting for the Headroom proxy (up to 90s ...)" for a healthy one. New `Headroom.health_patient()`:
  when something is listening but the quick probe got no answer, it asks once more with a longer timeout (nothing listening is
  still "down" at once). Used by the monitor (check and restart decision), `doctor`, `status`, `headroom status`, the updater's
  "was it running" check and, with a short 1.5 s patience, the launcher.

## 0.2.2
- **Fixed: an empty terminal window titled with the path of `headroom.exe` kept popping up on Windows, and closing it killed the
  Headroom proxy.** Every proxy start (the launcher's cold start, and the monitor job restarting a dead proxy) was made with
  `DETACHED_PROCESS`, which overrides `CREATE_NO_WINDOW`: uv's `headroom.exe` trampoline then had no console, and the
  `python.exe` it starts got a new visible one (a window, or a Windows Terminal tab). Closing that tab ended the proxy (exit code
  `0xC000013A`); the monitor restarted it 15 minutes later and the window came back. The proxy is now started with
  `CREATE_NO_WINDOW` only, so it owns a hidden console that its own child inherits and no window can appear. The self-update
  helper's fallback start had the same flag and got the same fix. One shared definition, `procutil.windows_background_flags()`.
- **Tests:** unit tests for the flags of both spawn sites, a real-window test (starts a console program from a console program
  with the flags claude-hr uses and looks at the desktop session's windows; `CLAUDE_HR_TEST_WINDOW_CONTROL=1` adds the control
  that the old flags do open one), and `tests/windows/proxy_window_probe.py`, which starts the real proxy through
  `Headroom.start()` and reports any new console window.
- **The self-update helper and the monitor's alert command no longer open a window either.** The helper's one-shot scheduled
  task ran `powershell.exe` directly; Task Scheduler gives it no console, so Windows Terminal opened a window that stayed
  (minimised) for the whole reinstall, and closing it killed the reinstall. The task now runs it through `conhost.exe
  --headless` (checked once that this Windows supports it, else as before). `monitor.alert_command` is started with
  `CREATE_NO_WINDOW` and no stdin (the monitor job runs under `pythonw.exe`).
- **Fixed: `pytest tests` failed on Linux and macOS with a collection error.** 0.2.1 added a Windows-only script
  (`tests/windows/console_offer_test.py`) whose name pytest collects and which uses `ctypes.WinDLL` at import time. It is
  now `tests/windows/offer_console_check.py`, and `tests/conftest.py` keeps pytest out of `tests/windows/*.py` altogether.
- If you are on 0.2.1 and see the window: update (`claude-hr-ctl update`, or `install.ps1` again) and, once no Claude session is
  running, `claude-hr-ctl headroom restart`.

## 0.2.1
The end-of-turn test gate is now offered, once per folder, instead of waiting for you to find three commands. The model of trust
is unchanged: the checks still run only after a person approved the exact file, and an agent still cannot approve it.
- **One-time offer at launch.** The first time you start an interactive `claude-hr` session in a git repository in a normal
  terminal, it asks `Turn it on? [Y/n]` in plain words and lists the commands it found. Yes runs each check once while you watch,
  keeps only the ones that pass today, writes `.claude/hr-verify.toml`, hides it from `git status` (`.git/info/exclude`, local) and
  trusts the exact bytes it wrote. No is remembered for that folder; Ctrl-C is "not now". The default answer is No, with the findings
  printed first, when the audit preflight finds anything high or medium. A recipe that ships with a repository is shown in full
  (both tiers, escaped, SHA-256) and asked about with No as the default. Never asked in `-p`, `agents`, subcommands, a Claude Code
  shell, with piped input, in a home directory or a bare repository; nothing answers for you (no flag, no variable). New config key
  `verify.offer` (`"ask"`, or `"off"`).
- **New commands:** `claude-hr-ctl verify enable` (the same thing on request, a person at a terminal only, no `--yes`) and
  `verify disable` (untrust, remember the no, keep the file). `verify status` says when a folder was declined or never offered;
  `verify trust` by hand also stops the offer for that folder. The bash guard denies an agent that types `verify enable` /
  `disable` / `trust` / `untrust`; the settings baseline asks before `verify trust` and `verify enable`.
- **Cost:** about 3 ms on an interactive start in a folder that is already decided, and nothing on any other launch (`-p`, agents,
  subcommands, dry runs do not even import the module). The launcher stays fail-open: any error in the offer starts Claude.
- The manual way (`verify init --write`, `verify trust`) still works and is documented as such.
- **The offer waits for Claude Code's own trust.** It is made only in a folder Claude Code itself has already been told to trust
  (`hasTrustDialogAccepted` in its state file), so a freshly cloned repository is offered nothing on the first launch; a person who
  just pressed Enter can no longer run an untrusted clone's commands. `verify enable` works anywhere.
- **Two Headroom defaults changed, from measurements on a real install (2026-10-17):**
  - `headroom.memory` is now off. In `proxy_mode = "cache"` it injected 5 tools (about 2,460 tokens) into every request and ran a
    lookup (0.3-1.8 s) whose result was thrown away; no memory had ever been saved and no benefit is measured. Claude Code's own
    CLAUDE.md and MEMORY.md do the job. Set `headroom.memory = true` to bring it back.
  - `headroom.output_shaper` is now off. In Headroom 0.41.0 it only appends a short "be brief, do not restate code" instruction to
    the system prompt (it never changed model, effort or thinking; the README had said it steers effort, which was wrong), and its
    benefit was never measured on real traffic. Set `headroom.output_shaper = true` to bring it back. Run `claude-hr-ctl headroom
    restart` once for either change to reach the shared proxy.
  Together with disabling unused plugins this took a fresh session on one machine from 43,791 to 30,588 input tokens (-30%).
- **Found by an adversarial review of the offer, fixed before release:**
  - A stray Enter could answer the question: pending console input is now discarded right before it, the wait ends after five
    minutes as "not now", two unclear answers are "not now" (nothing recorded), and on Windows `NUL` no longer counts as a terminal.
  - The screen now shows what a task-runner check will run (`npm run` script text, Makefile or justfile recipe lines), says that
    the project's own scripts and the formatter's repo tools are part of the yes, names the repository folder when it differs from
    where Claude started, and the default turns to No when a shown script looks like fetching or sending data, decoding and
    running, reading credentials or deleting your home.
  - Only the repository's top folder counts as trusted by Claude Code (not a launch subfolder or a trusted parent).
  - The Stop hook ignores a state folder that lies inside the repository or the working folder, so a repository can no longer
    ship its own trust record through project settings (`CLAUDE_HR_HOME`). This closes a gap that existed in 0.2.0.
  - The bash guard's verify/trust patterns can no longer be made to time out with a padded command (bounded gaps, first and
    last 16 KiB, about 0.05 s per command; the secret and git patterns are unchanged and still unbounded).
  - Recipes are kept out of git in linked worktrees and submodules too; a check that edits tracked files while it is probed is
    left out; a folder turned on and then emptied is not asked again; a folder with nothing to propose is remembered until a
    project file changes (no repeated discovery cost); a broken `config.toml` no longer drops `verify.offer = "off"`; discovery
    proposes `python3` where only that exists; the end of `verify enable` says when the `hr-gates` plugin is not enabled.
  - `doctor` warns when the running Headroom proxy still has settings older than the current ones (`headroom restart` applies
    them; it now says how many sessions are running).
  - Known limits, documented in SECURITY.md: the approval covers the recipe's bytes, not the scripts it runs; a process that fakes
    a terminal can still answer the question (as with `verify trust` in 0.2.0); the guard's secret and git patterns can be padded
    past the hook time limit (fails open); a check that starts failing for reasons outside Claude's edits blocks twice per turn.
- **Second review round (the fixes themselves), fixed before release:**
  - A hostile `rm -r -r ...` line in a script could freeze the launcher for minutes before the question appeared: the
    suspicious-script scan is now linear, bounded (2,000 characters per line, 0.25 s per scan, over that the default is No).
  - The Makefile view shows the last rule that defines the target and its prerequisites, and says (default No) when it cannot
    show what make would run (defined twice, `include`, unreadable prerequisite, cut short). A script the screen cannot read
    (`--prefix`, `-C`, workspaces) says so and defaults to No. Ordinary scripts no longer trip the pattern list (`.env.example`,
    `localhost`, `jest tests/base64.test.js`, comments).
  - "Later" instead of a permanent no: Enter on a default-No screen asks again after 7 days, a yes where nothing passes yet
    (a clone before `npm install`) after 3 days, an unanswered question after 1 day; `n`/`no`/`nope`/`no thanks` still decline for good.
  - The edit probe compares file content, so a check that only touches a file is not "editing tracked files".
  - The hooks write nothing into a state folder the repository chose (config read, crash log, status line cache), never write
    through a link, and `doctor` / `verify status` / the offer say when the gate cannot run for that reason.
- Tests no longer depend on the machine: the sandbox hides git's global and system configuration and `XDG_CONFIG_HOME`, the
  CLAUDE.md tests read only files inside their own folder, the Headroom footprint tests set the footprint they need, and the
  "never asked" tests fail when an unscripted question is asked (they used to pass vacuously because the launcher swallowed
  the test's own error).

## 0.2.0 (2026-10-16)
A verified development loop with no always-on token cost, for sessions run at Ultracode effort on `opusplan` (claude-hr still sets
no model, effort or thinking setting; Headroom's own output shaper stays a separate switch). Plan: `docs/plans/2026-10-16-dev-workflow.md`; reasons: `docs/DESIGN.md` section 13.
- **New plugin `hr-gates`** (in the `standard` profile): one `Stop` hook, `claude-hr-hook stop`, once per turn. It formats the files
  git reports as changed in the working tree with the formatter the repo already configures (ruff/black, prettier/biome, gofmt, rustfmt), runs the repo's trusted
  fast checks and returns a failure to Claude, and appends a metadata-only audit trail. It adds no context unless a trusted check
  failed, skips plan mode and subagents, and fails open on every error.
- **New commands:** `fmt`, `verify init|status|trust|untrust|run`, `audit`, `init-repo`, `footprint`, `trail`. `verify` runs only a
  recipe (`.claude/hr-verify.toml`) whose exact bytes a person trusted; `audit` is a read-only, zero-token audit of a repository's
  agent surface, workflows and secrets; `init-repo` scaffolds CI (job `verify`), Dependabot, issue forms, a PR template,
  CODEOWNERS, `docs/plans`, `docs/decisions`, `REVIEW.md`, `.editorconfig` and `.gitattributes` (dry run by default, never overwrites); `footprint` estimates each
  plugin's always-on tokens including the costs `claude plugin details` does not count.
- **New skills in `hr-core`, all manual-only (no always-on tokens):** `hr-plan`, `hr-done`, `hr-gh` (the `gh` CLI, no MCP server),
  `hr-audit`. New opt-in workflow `hr-plan-execute` (independent plan steps in parallel git worktrees, merged one by one).
- **Leaner `standard` profile.** It now holds `hr-core`, `hr-gates`, claude-md-management, security-guidance, context7 and
  headroom-snip. Superpowers and feature-dev moved to the new `process` profile, code-simplifier is listed as redundant with the
  bundled `/simplify`; new profiles `process` and `audit`; `full` extends `process`. Existing machines keep what they have until you
  run `claude-hr-ctl plugins sync --prune`.
- **security-guidance's per-turn Opus review is off by default** (`env.ENABLE_STOP_REVIEW=0` in the managed baseline; its regex layer
  and commit review stay on). `security.stop_review = "plugin-default"` restores it. Audit on demand with `/security-review` or
  `claude-hr-ctl audit`.
- **Git safety:** the bash guard asks before `--no-verify`, force-push of a protected branch, `reset --hard`, `clean -f` and
  `checkout .` (`security.profile = "strict"` refuses); `gh auth status --show-token` is blocked next to `gh auth token`. The managed
  baseline pre-approves read-only `gh` calls, asks before Claude edits `.claude/hr-verify.toml` or `.claude/settings*.json`, and
  denies edits of `~/.claude-hr/state`.
- **Hardened trust path:** `verify trust` has no `--yes` and refuses a Claude Code shell or a non-terminal; `verify run` of an untrusted
  recipe is refused for an agent; the bash guard denies an agent running `verify trust` / `untrust` or touching the trust record.
- **The formatter step never runs repository-supplied code on its own:** a formatter that lives inside the repository (`.venv`,
  `node_modules/.bin`) and prettier (its configuration can load code, and no check on it survived review) need a trusted
  repository (an approved verify recipe) or `format.repo_tools = "always"`; `claude-hr-ctl fmt` marks such a formatter `NOT USED`.
- `doctor` now reports a foreign `ANTHROPIC_BASE_URL` proxy and Headroom Desktop (they override claude-hr's per-launch routing; it
  used to say OK), a missing `claude-hr-hook` on PATH, the current repository's verify recipe state, and security-guidance reviews that
  were skipped for lack of API credentials.
- New config sections `[gates]`, `[format]`, `[verify]`, `[audit]`, `[github]`, `[footprint]` and key `security.stop_review`
  (see `src/claude_hr/data/defaults.toml`). The weekly `maintain` job prunes the audit trail.
- `hr-status`'s description is now a safe YAML scalar. The repo itself is formatted with `ruff format` (line endings LF,
  `.git-blame-ignore-revs`), `.editorconfig` added.
- Tests: every test now runs sandboxed by default (a hook test had written a crash log into the real `~/.claude-hr`); integration
  tests drive the real stop gate, formatter and verify runner in a git repository.
- Found by independent adversarial reviews of this release (a 97-finding multi-agent review with reproduction and refutation, plus per-commit
  security reviews), all fixed unless noted:
  - **Trust path:** `verify trust` shows both tiers in full (a `[[full]]` check that shares a name with a `[[fast]]` one is no longer hidden), escapes terminal and
    bidi characters, and hashes exactly the bytes it showed; `verify untrust` works on an invalid or missing recipe; `hr-status` no longer pre-approves every
    `claude-hr-ctl` subcommand (an explicit read-only list, enforced by a test).
  - **Planted binaries:** a `git.exe` committed to a cloned repository ran when `init-repo`, `audit`, `fmt` or the stop gate called git on Windows. Bare commands
    are now resolved through absolute PATH entries only (`procutil.resolve_exe`), `taskkill` by absolute path.
  - **Formatter:** in-repo formatter binaries and prettier (its configuration can load code) need a trusted repository; writes are atomic; config reads are bounded; the clean
    gate follows renames and compares line endings like with like; wider environment scrub.
  - **Gate:** the block cap holds when a failing check writes files; one 150 s budget for the whole hook (the plugin's 170 s kill dropped blocks silently); the untracked-file
    fingerprint cap is gone; leftover children of a check are ended; after the cap the user is told the failure is still there (`systemMessage`) and the trail records why a
    gate skipped or errored; hooks read stdin as UTF-8 and tolerate a BOM (a Windows PowerShell 5.1 pipe made the secret guard silently allow everything).
  - **Audit:** case-insensitive on every OS, per-file isolation (one hostile JSON no longer hides the rest), agent-surface files are never lost to the 50,000-file cap,
    linear regexes, tag-character and hidden-Unicode coverage, exit code 2 when it could not run, file names no longer echoed, many more settings keys and hook patterns.
  - **init-repo / workflows:** generated CI installs what it runs and no longer fails on a fresh repo; `.gitattributes` / `.editorconfig` respect CRLF scripts and tabs;
    existing issue templates win; `dryRun` is fail-safe; a crashed integrator is reported as needing inspection; wildcard file lists make groups conflict.
  - **Wiring:** after a self-update the next update job re-applies the managed settings and plugins (and `doctor` says when they are stale); the state-directory deny rule
    follows `CLAUDE_HR_HOME` and `config.toml` asks; `uninstall`, `doctor` and `footprint` no longer crash or mislead on corrupt files; the audit trail append is locked on Windows.
  - **Second review round** (49 more findings in the fixes themselves and the gaps they left; fixed unless noted):
    - the unattended post-upgrade re-apply is scoped down to the settings baseline and the CLAUDE.md block (no plugin installs, no `-y`), keyed per step in `state/applied-version.json`
      and bound to the Claude config directory setup applied it to; `uninstall` removes the markers so an uninstalled baseline is not resurrected;
    - `verify init --write` no longer follows a symlink committed in the repository; recipe and manifests are read only if they are regular files; the checks' environment keeps
      `PWD`, `AWS_REGION`, `GOPRIVATE` and non-secret npm settings (`verify.env_allow` for the rest); a hang that equals its own `timeout_s` is a failure, and a run cut short by
      the shared budget tells the user instead of passing silently; a second session no longer runs the suite concurrently; a missing tool no longer disables the checks behind it;
    - the audit: a symlink to an ancestor (`.claude -> .`) cannot hide the agent surface, the hidden-Unicode scan has no 20,000-character budget a decoy can exhaust, hooks are judged by
      their arguments, unlistable directories and incomplete scans are findings, `.gitignore` matching is linear, and ordinary repositories no longer fail `--strict` on documented sample
      credentials, stock workflow expressions or ordinary CLAUDE.md rules;
    - the launcher resolves `claude`, `op`, the limiter prefix and `headroom wrap` through absolute PATH entries only (a planted `op.exe` ran on Windows); an untrusted repository
      falls back to the formatter on PATH instead of being shadowed by a refused in-repo copy; Windows atomic replace retries when a file is briefly in use;
    - init-repo works on a git top level only, skips the CI skeleton when another workflow already runs tests, installs corepack for pnpm/yarn, and runs pytest only when tests exist;
      the workflows validate their arguments, label unverified findings, and report a crashed integrator as needing inspection;
    - the Windows schedule script escapes apostrophes in paths, the statusline never fails on odd payloads, the audit-trail lock costs nothing where the OS cannot grant one, and
      `tests/test_schedule.py` no longer executes the scripts it only meant to parse (it could register or remove real Task Scheduler tasks on a Windows machine).
  - Accepted and documented: the formatter formats every file git reports as changed (your own uncommitted work included); an edit made by someone else while the checks run
    is verified on the next change; `config set` and the `CLAUDE_HR_*` switches are protected by Claude Code's permission prompts only (the audit flags them in project settings).
- Rejected after research, with reasons in `docs/ADDONS.md`: Headroom Desktop (mutually exclusive with claude-hr), `bun fmt` as a
  dependency, spec-driven frameworks, a GitHub MCP server by default, an LLM review Action on untrusted PRs, per-edit hooks,
  model-judged Stop hooks. Deferred: unattended LLM routines.

## 0.1.3 (2026-10-16)
- License is now MIT.
- **Windows self-update fixed.** `update` running `self` and then `plugins` in one process left the tool environment without
  site-packages (every `claude-hr-ctl` call failed with `ModuleNotFoundError`), and the detached reinstall helper was killed with
  uv's `claude-hr-ctl.exe` trampoline job. The reinstall now starts last, from a one-shot Task Scheduler task (outside that job) that
  waits for the updater to exit, recreates the `UV_*` environment, logs to `logs/self-update.log` and removes itself.
  Regression test: `tests/windows/verify-windows-selfupdate.ps1`.
- `setup --profile` (and the installers' `--profile` / `-Profile`) is now saved to `~/.claude-hr/config.toml`; before, the next
  `doctor`, `plugins sync` or `setup` silently went back to `standard`.
- `uninstall` no longer prints `schedule: FAILED` on Windows when no scheduled jobs exist.
- `doctor` warns when Linux per-session memory caps are inactive (no systemd user session bus / `dbus-user-session`).
- `install.sh` now adds `~/.local/bin` to your shell startup files when it is missing from PATH (as uv's own installer does; opt out
  with `--no-modify-path`), and says to log in on first run.
- The `headroom` MCP tool uses the same workspace as the proxy (`~/.claude-hr/headroom`) instead of `~/.headroom`.
- `security-reviewer` is limited to Read/Grep/Glob (Claude Code ignores `Bash(git diff *)` filters in a subagent `tools` list, so
  it had full Bash); `hr-parallel-worktrees` is manual-only (`disable-model-invocation`). New tests check that skill and agent
  names match their files and that agents do not grant Bash.
- README rewritten after executing it on Windows and Linux: first-run login, PATH, `--shim`, `--dry-run`, `--no-headroom-install`,
  install sizes (about 4 GB on Linux x86_64), uninstall, profiles, fork-based team extension, corrected command table.
- Tests can no longer register a scheduled task or start a reinstall on the machine running them.
- Found by an independent review of this release, all fixed:
  - a self-update whose reinstall failed or was killed was never retried (the checkout had already moved); it now is, `uv` is
    resolved before the checkout moves, and `doctor` warns about it;
  - on Linux the scheduled update job killed its own reinstall (systemd `KillMode=control-group`): the reinstall is now a
    transient systemd user unit, the units use `KillMode=process`, and launchd jobs set `AbandonProcessGroup`;
  - the Windows helper script no longer copies credentials from `UV_*` variables to disk (only `PATH` and non-secret `UV_*`), deletes
    itself, logs in one encoding and quotes typographic apostrophes safely;
  - re-running the installer kept a stale local `main` instead of `origin/main`, ignored an explicit `--repo`, and failed after a
    `--local` install; `install.ps1` no longer closes your PowerShell window on error or shadows `$PROFILE`;
  - `claude-hr-ctl uninstall` removed every claude-hr scheduled task on the machine; it now removes only this install's tasks,
    the self-update helper and orphans, and scheduler failures are reported as errors;
  - `config.toml` writes are valid TOML for any value (emoji), keep comments when nothing changes, tolerate a UTF-8 BOM, and
    report errors; `config set` without a value is rejected; an install-time `FOOTPRINT=lite` is saved;
  - `wt rm --delete-branch` says whether the branch was deleted or kept (unmerged);
  - README corrections: install sizes (download vs disk), `--dry-run`, macOS first login, the Updates row, savings wording.

## 0.1.2 (2026-10-15)
- An install upgraded from 0.1.0 now becomes owner-only on the first `claude-hr` or `claude-hr-ctl` command (found by testing the real
  v0.1.0 -> v0.1.1 self-update on a fresh user): `paths.tighten_existing()` runs on every entry point and creates nothing.

## 0.1.1 (2026-10-15)
Security hardening from the post-release commit review:
- `~/.claude-hr` and its `state/`, `logs/`, `backups/`, `cache/` folders are now owner-only (0700) on Linux/macOS; they hold the
  proxy log, the transcript-derived `headroom learn` report, usage data and copies of `settings.json`. `install.sh` creates the home
  folder 0700 from the start, and the proxy log is created 0600.
- Files claude-hr owns (learn report, Serena pin, proxy state file, proxy log) are never written or opened through a symlink; a symlink
  planted at such a path is replaced or refused instead of followed. Managed edits to your own `settings.json` still follow a dotfiles symlink.
- The proxy log handle is closed in the launcher after the proxy is spawned.

## 0.1.0 (2026-10-15)
Hardened after an independent review and real-OS testing (Windows 11 incl. PowerShell 5.1 and Task Scheduler, Ubuntu 22.04 with systemd/cgroups):
- Launcher: `claude --help`-derived subcommand/flag classification, best-effort bookkeeping, nesting guard, gateway detection,
  negative cache for a broken proxy, lazy imports (0.78 s -> 0.24 s on Windows), no-login launches direct.
- Windows: real `claude.exe` shim (no `.cmd`), scheduled jobs under `pythonw`, no console flashing, Job Object tests, installer fixes for PS 5.1.
- Updater: forward-only self-update, release tags only, defers while sessions or daemon workers run, rollback restores with the same
  dependency cutoff and is re-verified, 5-day cooldown.
- Guard hook: ~0.16 s per call via `claude-hr-hook`, far fewer false positives, PowerShell tool covered.
- Safety: Headroom stop never signals foreign processes; crontab never overwritten when unreadable; MCP servers only removed if claude-hr added them;
  CLAUDE.md block repair never eats user text; atomic writes follow symlinks and keep modes; cleanup fails closed.

- Initial release: `claude-hr` launcher, `claude-hr-ctl` control CLI, Headroom persistent proxy management, ownership-tracked
  settings merge, CLAUDE.md baseline + linter, plugin profiles + audit, secret-leak guard, resource governor
  (admission, cgroup / Job Object caps), scheduled monitor/update/maintain jobs, staged updater with rollback,
  Windows / Linux (systemd + cron) / macOS (launchd) installers.
