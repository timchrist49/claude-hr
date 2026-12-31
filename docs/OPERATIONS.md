# Operations runbook

## Daily checks
```
claude-hr-ctl status            # proxy, savings, plan usage, extra-usage dollars, sessions, RAM, last-24h tokens, CLAUDE.md size
claude-hr-ctl doctor            # every check with the exact fix; exit 1 if anything is FAIL
claude-hr-ctl doctor --deep     # also measures ~/.claude size (time-boxed)
```

## Turning things off (in order of blast radius)
| Need | Do |
|---|---|
| One session without Headroom | `claude-hr --hr-direct …` (or `CLAUDE_HR_DIRECT=1`) |
| Everything without Headroom | `claude-hr-ctl config set headroom.enabled false` |
| Reinstall while sessions are open (Windows) | blocked on purpose: replacing the tool env under a running launcher breaks it. Close sessions, or `$env:CLAUDE_HR_FORCE_INSTALL=1` |
| Run without Headroom routing | use `claude` (claude-hr never edits its binary; only the optional `shim` shadows it: `claude-hr-ctl shim remove`). Plain `claude` still reads the managed `settings.json`, the CLAUDE.md block, the plugins and the MCP servers: only the Headroom routing is skipped. To remove those too, run `claude-hr-ctl uninstall`. |
| Stop scheduled jobs | `claude-hr-ctl schedule remove` |
| Undo all managed config | `claude-hr-ctl uninstall` (removes the five plugins of the `claude-hr` marketplace, `hr-core`, `hr-gates`, `hr-engineering`, `hr-return` and `ponytail`, and that marketplace; plugins from other marketplaces, your own settings and CLAUDE.md content stay; an unparsable `settings.json` or `~/.claude.json` is reported and that step skipped, everything else still runs, the exit status is 1 and the output says the uninstall is INCOMPLETE; with `--purge` the claude-hr home is kept in that case because it holds the ownership record: fix the file and run it again) |
| Also delete Headroom and `~/.claude-hr` | `claude-hr-ctl uninstall --purge` |

## The development loop (`hr-gates`, `verify`, `audit`, `init-repo`, `footprint`)
```
claude-hr-ctl verify status            # is this repository's recipe trusted? was the folder offered, declined? what would the gate run?
claude-hr-ctl verify enable            # turn the gate on here (what the launcher offers once per folder): runs the checks once, keeps the passing ones, asks you
claude-hr-ctl verify disable           # turn it off here, keep the file, stop the launcher asking
claude-hr-ctl verify init --write      # the manual way: propose .claude/hr-verify.toml from what the repo declares; then read it
claude-hr-ctl verify trust             # in a normal terminal, never inside Claude Code (enable does this for you)
claude-hr-ctl trail --tail 20          # what the end-of-turn gate did (metadata only)
claude-hr-ctl audit [--strict]         # read-only repository audit, zero tokens
claude-hr-ctl init-repo [--apply]      # scaffold CI, Dependabot, issue/PR templates, docs/plans + decisions, REVIEW.md, .editorconfig, .gitattributes
claude-hr-ctl footprint                # always-on token cost of the plugins (measured; no cap unless footprint.budget_standard_tokens is set)
```
The gate runs once per turn, only for a git repository, and not at all in plan mode or for subagents. It skips a working
tree that did not change since it last passed. A failing trusted check blocks the turn's end at most `verify.gate_max_blocks`
(2) times for the same tree, then lets Claude stop and names the failure (Claude Code itself gives up after 8 consecutive
blocks). Turn it off: `CLAUDE_HR_GATES=off` for one session, `gates.enabled = false` everywhere, `format.enabled` or
`verify.gate` for one step, `claude-hr-ctl verify disable` for one repository (`verify untrust` revokes the approval but the launcher then offers the file again next time).

**The one-time offer.** The first time you start an interactive `claude-hr` session in a git repository, in a normal terminal, in a folder Claude Code itself already trusts (its own "do you trust this folder?" answer, recorded for the repository's top folder), the launcher asks once whether to turn the gate on (`Turn it on? [Y/n]`; keys typed before the question appears are discarded and five minutes without an answer count as "not now"). It is never asked in `-p`, `agents`, subcommands, a Claude Code shell, with piped input or a redirected stderr (the question is written there), in a home directory, in a bare repository, for a folder that is trusted, invalid, or already answered, or when nothing in the folder tells claude-hr what to run. A yes runs each discovered fast check once (a check gets at most 60 s, the step 120 s, with a scrubbed environment and no shell), keeps only those that exit 0 today, writes them to `.claude/hr-verify.toml`, adds that path to `.git/info/exclude` (only when `.git` is a directory; local to the clone) and trusts the file's exact bytes. A check that edits tracked files while it runs once is left out. A no is remembered in `state/verify-offer.json` (200 folders at most), and so is "nothing to propose here" (until a project file changes); Ctrl-C, EOF or two unclear answers are "not now" and record nothing; a bare Enter on a default-No screen, a yes where no check passes today and an unanswered question are remembered as "later" (7, 3 and 1 days: `verify status` says when it asks again; `verify enable` ignores it). A recipe that ships with the repository is shown in full and asked about with No as the default; if it changes after a no, you are asked again. The question adds about 3 ms to an interactive start in a folder that is already trusted or answered and nothing to any other launch. `verify.offer = "off"` (or `CLAUDE_HR_VERIFY__OFFER=off`) never asks; `claude-hr-ctl verify enable` still works.

`hr-plan-execute` runs the independent steps of an approved plan in parallel git worktrees. Commit the plan first (worktrees
start from the last commit; the run stops when tracked files are dirty). Run `claude-hr-ctl workflows install`, then ask Claude to
run the `hr-plan-execute` workflow with args `{plan: 'docs/plans/<file>.md', dryRun: true}` to see the groups, and again
without `dryRun`. It uses up to about 25 agents (`maxParallel` 4 by default, 8 at most). Passing groups are merged one by
one on the current branch; failed or conflicting groups are reported and left on their `hr/<planslug>-<group>` branches
(clean up with `claude-hr-ctl wt rm` or `git branch -d`). Its LLM review findings are advisory; CI is the gate. Statuses: `checks-unverified` (merged, but the full checks were not confirmed: an empty or missing check list or a dead checks agent), `checks-failed` also covers a reported pass that lists a failing command; the branch state comes from `git symbolic-ref -q HEAD`. `dryRun` defaults to a real run only when omitted: only `false` / `'false'` opts in to a real run, any other value is a dry run and the report says so; the dry run prints the plan's whole-change checks and follow-ups. A detached HEAD stops the run before any merge (status `detached-head`); a crashed or partial integrator is reported as `needsInspection` (merges may already be on your branch: look at it before anything else).

`init-repo` writes the CI job `verify` (use that name in a branch-protection rule). Its actions are referenced by tag with a
comment to pin them to a commit SHA; the Dependabot file it also writes keeps them updated. Review it before committing.
A token that lacks the `workflow` scope cannot push `.github/workflows/*`.

### Configuration reference for the development loop
All keys live in `~/.claude-hr/config.toml` (or `/etc/claude-hr/config.toml`, or `CLAUDE_HR_<SECTION>__<KEY>` in the environment); defaults and comments are in `src/claude_hr/data/defaults.toml`.

| Key | Default | What it does |
|---|---|---|
| `gates.enabled` | true | the Stop hook runs at all (also `CLAUDE_HR_GATES=off`) |
| `gates.protect_config` | true | the settings baseline asks before Claude edits `.claude/hr-verify.toml`, `.claude/settings*.json` and claude-hr's `config.toml`, and denies edits of its `state/`; off removes those rules |
| `gates.trail`, `gates.trail_days` | true, 90 | the metadata-only audit trail; month files older than this are pruned by `trail --prune` and the weekly job |
| `format.enabled` | true | the formatter step |
| `format.timeout_s` | 30 | cap for the formatter inside the hook's 150 s budget (it gets at most half of what is left) |
| `format.max_files`, `format.max_file_kb` | 40, 512 | files formatted per turn, largest file formatted |
| `format.skip_globs`, `format.allow` | [], [] | paths never formatted, formatter names allowed (empty = any detected) |
| `format.clean_gate` | true | rewrite a tracked file only if its committed version was already formatted |
| `format.repo_tools` | "trusted" | in-repo formatter binaries and prettier need a trusted repository; "always" lifts that |
| `verify.gate` | true | run the trusted recipe at the end of the turn |
| `verify.offer` | "ask" | ask once per git folder, at the start of an interactive `claude-hr` session in a normal terminal, whether to turn the gate on; `off` never asks (`verify enable` still works). Needs `gates.enabled` and `verify.gate`. Nothing answers the question for you |
| `verify.tier` | "fast" | which tier runs unattended (`full` runs the whole list on every turn) |
| `verify.gate_max_blocks` | 2 | blocks per unchanged tree before the gate lets Claude stop and tells you |
| `verify.gate_timeout_s` | 120 | cap for all checks together inside the 150 s budget (`format.timeout_s` + this above about 150 s buys nothing) |
| `verify.env_allow` | [] | names (case-insensitive) kept in the checks' environment although the credential deny-list would drop them, e.g. `DATABASE_URL`, `AWS_PROFILE`, `DJANGO_SECRET_KEY`; set by you, never by a repository |
| `verify.test_guard` | true | mention removed asserts and new skip markers in a failing gate's message |
| `audit.tools`, `audit.timeout_s` | true, 60 | `audit --tools` may run installed scanners, per-scanner limit |
| `github.readonly_allow` | true | the baseline pre-approves read-only `gh` calls |
| `security.stop_review` | "off" | `off` (also false, 0, no, disabled) sets `ENABLE_STOP_REVIEW=0`; `plugin-default` (also on, true, 1, yes, enabled) leaves security-guidance's per-turn Opus review on |
| `footprint.budget_standard_tokens` | 0 | 0 = no cap (the default): `footprint` and `doctor` show the always-on estimate and nothing is refused or warned about. A number above 0 makes `doctor` warn, and `footprint --strict` exit 1, above it. The key keeps its old name; since 0.7.0 it applies to the whole setup (there are no profiles) |
| `engineering.auto_enroll` | true | a git work tree is enrolled privately (untracked `.claude/hr/` and `.claude/hr-eng.toml`, listed in the clone's own git exclude file, nothing to commit) at its first session. Read by the hooks from the environment only (`CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` turns it off everywhere, and in a git work tree that is not enrolled the SessionStart shell check then stops before Python starts; only the literal `0` is tested there), like `engineering.nudge`, `auto_child`, `stop_block` and `inject_chars`; `config.toml` is not read for it. Projects that are already enrolled keep working |
| `engineering.auto_child` | true | an explicit urgent request ("Urgent: ...", "Hotfix: ...", "Emergency ...", "drop everything now", "production is down", "switch to ... now") at the very start of a short prompt (at most 3 lines and 2000 characters), or "stop what you are doing" at the start of any sentence, that is not a question, a slash command, fenced code or a list item, in a session whose work item is active, opens a linked child item (since 0.7.1; a strict rule: `urgent` only with a following `!`, spaced dash, full stop or `fix`, `issue`, `bug`, `outage`, `incident`, `please`, or `urgent:` / `urgent,` plus a request of at least three more words that is no list, enumeration or `name = value`; `drop everything` only before `now` or a colon, never `and`; objective `auto-opened: priority switch`, never your text; ID `AUTO-` and a keyed hash; at most one per session every 10 minutes; ENGINEERING section 8 has every phrase), pauses the item with its next action kept and moves the session to the child; when the child is finished or cancelled the parent is resumed automatically; any other priority switch, and `CLAUDE_HR_ENGINEERING__AUTO_CHILD=0`, only checkpoint and ask the model to run `eng work interrupt`. Environment only, like the other `engineering.*` keys (`CLAUDE_HR_ENGINEERING__NUDGE=0` switches off the whole reaction to a typed priority switch as well as the nudges) |
| `skills.max_description_chars` | 400 | `skills` and `plugins audit` flag longer listed descriptions |

`doctor` also prints an INFO line, `plain claude`, when `claude` on PATH is the real Claude Code and not the claude-hr shim: editor
extensions and scripts that start plain `claude` then skip claude-hr (proxy, limits, gate). Start `claude-hr`, or run
`claude-hr-ctl shim install` and put `~/.claude-hr/bin` first on PATH. It reads PATH and the filesystem only.

`doctor` reports, among the existing checks: the recipe state of the current repository (from any subdirectory), a missing `claude-hr-hook` on PATH, a foreign proxy or Headroom
Desktop, `security-guidance` reviews that were skipped for lack of API credentials, `managed settings` (WARN when the baseline was applied by another claude-hr version or
`setup --only settings` would still change something; FAIL on an unparsable `state/settings-merge.json`), `footprint` (the always-on token estimate of the installed plugins; a WARN only if a cap is set with
`footprint.budget_standard_tokens`), an unparsable `~/.claude.json` and an unrecognised `security.stop_review` value.

## Updates
```
claude-hr update                             # update EVERYTHING now (same as claude-hr-ctl update; the daily job runs it too)
claude-hr update --check                     # preview: current -> target per component, changes nothing (still runs git fetch)
claude-hr update --only headroom plugins     # just these (self, claude, headroom, plugins, baseline, proxy; always in that order)
claude-hr update --no-restart                # never restart the Headroom proxy (a Headroom upgrade is then deferred)
claude-hr update --force                     # update even while claude-hr sessions run (Windows: not claude-hr itself, see "While it runs")
claude-hr update --claude-only [args]        # Claude Code's own `claude update`, untouched by claude-hr
```
A full run does, in order: claude-hr itself (a newer release tag: checked out now, reinstalled in the background), Claude Code
(staged, smoke-tested, rolled back on failure), Headroom (5-day cooldown, smoke test, rollback), user-scope plugins and their
marketplaces (this step only updates plugins that are already installed: never `-y`, never `marketplace add`), then the post steps: re-apply the settings
baseline and CLAUDE.md block, add the plugins of the list that are missing (see below), restart the proxy only when no session runs and it was started with older settings, and a doctor
verdict. When claude-hr itself updates, the post steps run in the background helper right after its reinstall (`update --post`,
internal) and the result lands in `state/update-last.json` and `claude-hr-ctl status`; the helper's log is `logs/self-update.log`.
The report ends with `Everything is up to date.` or the list of what is pending/failed and why. **Exit codes:** 0 ok or current,
1 a component failed (also a failed check), 2 usage error, 75 deferred because claude-hr sessions or Claude background sessions
run, or another update is running (nothing is broken: close them, or `--force`; on Windows `--force` cannot replace claude-hr
itself under a running session). The scheduled job counts 75 as success.
With the `claude` shim installed (`claude-hr-ctl shim install`; run it again after upgrading to 0.3.0), `claude update` typed in a
terminal means the same as `claude-hr update`; scripts, IDEs and CI that call `claude update` still get Claude Code's own updater.
`update --check` cannot preview plugin updates (the update asks Claude Code for each plugin): it lists the installed versions.
**Not updated by any command:** uv, git, Python, the Hugging Face model cache, other uv tools, the Serena pin (resolved once by `setup`; one from
before 2.0.0 is resolved again by `setup --only mcp`) and project-scope plugins.
Daily job: 03:17 local (`updates.at`). Log: `~/.claude-hr/logs/update.jsonl`. Pin instead of tracking:
`claude-hr-ctl config set claude.pin 2.1.292` / `headroom.version 0.40.0`. Release channel for Claude: `claude.channel`
(`auto` by default = your own `autoUpdatesChannel` from `~/.claude/settings.json`, else `stable`; `stable` ≈ a week behind `latest`; the updater never downgrades you off a newer build unless `--allow-downgrade`).
claude-hr itself updates to the newest `vX.Y.Z` tag (`self.update_ref`); cut a release with `git tag vX.Y.Z && git push --tags`.

**After a self-update:** the post steps (the daily `update` job and a full `claude-hr update`, not `--check` or `--only`) bring the machine in line with the new release, once per release. They re-apply the managed settings baseline and the CLAUDE.md block (reversible, ownership-tracked merges) and, since 0.7.0, add the plugins of the one list in `plugins.toml` that are missing (the next section). They never pass `-y`, never add a marketplace and never prune. Each step is re-applied only if `setup` recorded it in `state/applied-version.json` (`{settings, claude-md, plugins, config_dir, ts}`) for an older claude-hr version than the one that runs: a step you skipped with `--skip` or `--only` stays skipped (a later `setup --skip plugins` keeps an earlier `plugins` entry, so it does not switch the convergence off), and the step runs only when the job resolves the same Claude config directory that setup applied it to, because a scheduled job does not inherit the `CLAUDE_CONFIG_DIR` of your shell; otherwise it logs one `deferred` `baseline` row a day in `logs/update.jsonl` / `job-update.log`, and `doctor` says to run `claude-hr-ctl setup`. A machine set up before 0.2.0 has no per-step record yet, so run `claude-hr-ctl setup` once. `uninstall` removes `state/install.json` and the applied-version record.

### Plugins after an update (convergence, 0.7.0)
The list in `src/claude_hr/data/plugins.toml` is the same on every machine: `hr-core`, `hr-gates`, `claude-md-management`, `security-guidance`, `context7`, `headroom-snip` (only when `headroom.install_plugins` is true; off since 0.7.1), `hr-engineering`, `hr-return` (since 0.7.2) and `ponytail`. Before 0.7.0 an unattended update never installed a plugin, so a plugin a release added waited for a person to run `plugins sync`. Now the baseline step also installs what is missing, under these rules:
- **What it runs.** For each plugin of the list that is not installed at user scope (by name, from any marketplace) it runs `claude plugin install <id> --scope user`, with no `-y`, stdin closed and a limit of 120 s per plugin, after refreshing the local `claude-hr` marketplace. Every one of these `claude plugin` calls runs with claude-hr's state folder (`~/.claude-hr/state`) as its working directory, so `claude-hr-ctl update` started inside a cloned repository does not make claude read that repository's `.claude/settings.json`; claude's own environment is passed on unchanged. Tested for real with Claude Code 2.1.347 on Windows (a throwaway config folder, stdin from `/dev/null`): all eight plugins install without `-y` and without a prompt, in 1.5 to 2.2 s each (adding the official marketplace took 13 s). Claude Code asks for `-y` only for a plugin installed by a command that its marketplace declares; none of the eight is, and for such a plugin claude refuses instead of asking.
- **What it never does.** It never adds a marketplace (a plugin whose marketplace `setup` did not register is reported as `pending: marketplace X not registered, run setup`; a marketplace counts as pending only when a plugin of the list that is missing belongs to it, so one removed by hand whose plugins are all installed holds nothing up), never passes `-y`, never prunes and never uninstalls.
- **When.** Only when the claude-hr version changed since `setup` recorded the `plugins` step, and only on a machine that has that record. A machine set up before 0.2.0, with `setup --skip plugins` or with `--only` steps that left out `plugins` has no record and is not touched: `doctor` says `the applied-version record has no plugins entry (set up before 0.7.0, or with --skip plugins/--only), so the daily update does not add them` when a plugin is missing. `claude-hr-ctl plugins sync` installs everything at once, and `claude-hr-ctl setup --only plugins` also records the step. Machines set up by 0.2.0 or later with the plugins step (every machine set up the normal way) converge at the first update to 0.7.0.
- **What you see.** The `baseline` row of the update report says `plugins ok` (the step is then recorded as done; `(changed)` follows only after a plugin was really installed), or `plugins PENDING` with the reason (for example `ponytail@claude-hr was not installed unattended (<last line of claude's error>): run claude-hr-ctl plugins sync yourself`, `marketplace X not registered, run claude-hr-ctl setup`, `claude is not installed`, or claude could not list its plugins). Nothing pending is ever shown as installed.
- **Retry cost.** A step with anything pending is not recorded, so the next daily update tries it again. A plugin that cannot be installed without a person therefore costs one failed `claude plugin install` every day: cheap when claude refuses at once, up to 120 s per such plugin when it runs into the timeout (the update job's time, not a session's). `claude-hr-ctl plugins sync` (or the missing `setup`) ends the retries once the plugin is there. **Known limit, Windows:** the 120 s is not a hard bound there. After a timeout Python kills `claude` but then waits for its output pipes to close, so a child process of `claude` that keeps them open (a `git` or `node` helper) can hold the call, and the daily update, up to its own end. This follows from how Python ends a timed-out call on Windows and was not reproduced.
- **Missing `claude`.** `skipped: claude not installed` is also tried again at the next update.

### Keeping a plugin off
There are no profiles to choose from since 0.7.0 (`minimal`, `standard`, `process`, `audit`, `full`, `lean-output`, `engineering` and `complete` are gone; `setup --profile X` and `plugins sync --profile X` still parse, print `note: --profile is ignored; claude-hr has one setup since 0.7.0` and change nothing, and the config key `plugins.profile` is no longer read), so the list cannot be shortened by configuration. What does and does not stay off:
- A plugin you uninstall by hand (`claude plugin uninstall <id> --scope user`) stays uninstalled until a claude-hr release changes the version; the first update after that adds it again.
- A plugin you disable (`claude plugin disable <id>`) is still installed, and the check only asks whether it is installed, so it is not added back. This follows from the code and was not tried against a real Claude Code here.
- `setup --prune` and `plugins sync --prune` remove user-scope plugins that are not in the list; they never remove one that is.
- Superpowers, feature-dev, claude-security and skill-creator are no longer in the list. A machine that has them keeps them, and `setup --prune` now removes them.
- A fork can ship its own list (README, "Extending it for your team").

**Rollback by hand:** `claude install <version> --force`; `uv tool install --python 3.13 "headroom-ai[all]==<ver>"`;
`git -C ~/.claude-hr/repo checkout <tag> && uv tool install --force --reinstall ~/.claude-hr/repo`.

**The Headroom smoke test** is the gate of every Headroom upgrade, and `claude-hr-ctl headroom bench` runs it on its own. The proxy must become ready (up to 150 s), report the version being tested, and answer a compression request. A normal proxy must also save tokens on the test payload (`tokens_saved > 0`). A proxy that runs with `--lossless` (`headroom.extra_proxy_args = ["--lossless"]`, or `HEADROOM_LOSSLESS` in its environment) compresses without retrieval markers (Headroom's "no-CCR lossless mode") and saves nothing on the test payload, so for it the answer must be HTTP 200 with a well-formed body that still holds every message sent, and no tokens need to be saved; the version check stays in both cases. `bench` prints PASS or FAIL, the stage it reached (`install`, `version`, `start`, `health` or `compress`), the reason and which of the two rules applied. The same `stage: reason` is the detail of the `headroom` row in the report and in `logs/update.jsonl`: one line, about 300 characters at most, with no path outside `~/.claude-hr`. After a failed upgrade the previous release is reinstalled and run through the same test; `rollback could not be verified` is said only when that test fails too. Before 0.5.1 a lossless proxy could never pass (see Troubleshooting).

**While it runs:** at a terminal, `update` lists each component on stderr as it starts (`updating Claude Code (a new version
takes about a minute) ...`); the one report still comes at the end. The scheduled job and pipes get no progress lines, only the
report and the log. When the report says claude-hr itself is "finishing in the background", the reinstall takes a minute or two
(up to four if a claude-hr program is slow to close): **do not open `claude-hr` again until `claude-hr-ctl --version` shows the
new version.** (On Windows the helper checks for running sessions only before it starts the reinstall; a session that starts while it runs can leave the tool environment half-deleted: see Troubleshooting.) On Windows the helper first waits up to 2 minutes for the updater to exit, then up to 2 minutes for every running
`claude-hr` program; a session that is still running from the tool environment when that wait ends makes it leave claude-hr as it
is (it logs `NOT reinstalling`) rather than let uv fail halfway and leave the environment half-deleted. Nothing is lost: the
checkout is already on the new release, and once no claude-hr session runs, the next `claude-hr update` finishes the job at
once. While a session runs, a plain `update` answers `deferred` (exit 75) and `update --force` queues the reinstall again,
says so in the report, and the helper skips it again: close the session first.

**A self-update that did not finish:** claude-hr's own reinstall runs in the background after `update` exits and logs to
`~/.claude-hr/logs/self-update.log` (Windows: a one-shot Task Scheduler task `selfupdate` in the `claude-hr` folder that deletes
itself and its script; Linux: a transient `claude-hr-selfupdate-*` systemd user unit). `logs/update.jsonl` has a `self` row with
action `launched` once the helper was started and how (task scheduler, systemd unit or detached process; on Windows a detached
process is the fallback when the scheduler refuses, and it may not outlive the command); an `updated` row without it means the
run ended before that point (closed terminal, Ctrl-C). If `doctor` warns that the installed version is behind the checkout, run
`claude-hr-ctl update --only self` to retry (the next daily update retries too), or re-run the installer. A retry waits 15
minutes only after a reinstall WAS launched (`state/self-update.json`, written when the helper is launched; removed when the
launch fails or is interrupted and, on Windows, when the helper's reinstall did not happen; on Linux and macOS a reinstall that
fails inside the unit leaves it until the 15 minutes pass); a run that ended earlier can be retried at once. Last resort, from a
terminal with no `claude-hr` running:
`uv tool install --python 3.13 --force --reinstall ~/.claude-hr/repo`.

## Monitoring and alerts
`monitor tick` (every 15 min) writes `state/health.json`, appends `logs/monitor.jsonl`, restarts a dead proxy, and alerts
(once per 6 h per condition) on: low disk, high RAM, large `~/.claude`, proxy down. On Linux it also watches Claude's shared
background scope (see below) and the kernel's pressure stall information: `scope-full` (a scope holds `monitor.scope_warn_pct` = 90%
of its memory ceiling, the soft limit else the hard cap; reclaimable file cache is not counted), `scope-capped` (it reached its hard
cap) and `scope-oom` (it lost a process to the OOM killer), both counted since the previous tick, and `pressure` (memory or I/O
stalled tasks for `monitor.psi_warn_pct` = 20% of the time since the previous tick, from the kernel's cumulative stall counters, or
of the last minute). These alerts arrive shortly AFTER the event, within one `monitor.interval_minutes` (15; a changed interval
reaches the scheduler with `claude-hr-ctl schedule install`), and a frozen machine cannot run the tick at all. The monitor also
keeps the caps right for the machine (`monitor.heal_resource_caps`). The weekly `maintain` job also runs
`creds scan` over the last 7 days of transcripts and sends a one-off `transcript-secrets` alert through the same channels.
Channels (set any): `monitor.alert_ntfy_url` (phone push), `monitor.alert_webhook_url`, `monitor.alert_command`
(argv, no shell; text arrives in `CLAUDE_HR_ALERT_TITLE` / `CLAUDE_HR_ALERT_BODY`). Claude's own phone push needs Remote Control,
which is disabled behind a proxy, hence ntfy.

## Scheduler specifics
- **Windows**: Task Scheduler folder `\claude-hr\`, runs `pythonw.exe` (no console window), only while you are logged on.
- **Linux**: `systemd --user` timers. On a headless machine (no `DISPLAY` or `WAYLAND_DISPLAY`) setup turns lingering on for
  your own user (`loginctl enable-linger`, no root needed on most systems, never a prompt) and prints `linger: enabled`,
  `linger: on` or, when the system refuses, `linger: still off, needs root once (run: loginctl enable-linger NAME)` (advice only: setup still succeeds); undo with `loginctl disable-linger`. A desktop is left alone. `doctor`
  has a `linger` line: WARN when it is off on a headless machine (the daily update, the monitor and the proxy self-heal stop
  while nobody is logged in), INFO on a desktop, OK when on; it is silent on Windows and macOS and where `loginctl` is missing.
  Without systemd (containers) it falls back to a marked cron block. `systemd-run --user` caps also need `dbus-user-session`.
- **macOS**: LaunchAgents `io.github.timchrist49.claude-hr.*`.

## Resource governor tuning (`~/.claude-hr/config.toml`)
```toml
[resources]
max_sessions = 4            # or "auto"
memory_max_gb = 8           # per session tree; 0 disables hard caps
low_priority = true         # below-normal CPU priority
[headroom]
footprint = "lite"          # fewer extras (proxy, code, mcp): a smaller download and less RAM
extra_proxy_args = []       # extra flags for `headroom proxy`, e.g. ["--lossless"]
```
`headroom.extra_proxy_args` is passed to `headroom proxy` when claude-hr starts it, so a change applies the next time the proxy
starts (restart it only when no session is using it). `--lossless` is Headroom's no-CCR mode: it compresses tool output with
format-native lossless compaction and never emits a retrieval marker, so no `headroom_retrieve` call is needed; see
`headroom proxy --help` for the other flags.
CPU quotas on Linux need the `cpu` controller delegated to user managers (one-time, root):
`/etc/systemd/system/user@.service.d/delegate.conf` → `[Service]\nDelegate=cpu cpuset io memory pids`, then
`systemctl daemon-reload` and re-login; then set `resources.cpu_quota_pct`. Without that delegation systemd accepts `CPUQuota`
and ignores it; `doctor` says so (`cpu quota`) when the setting is on and a running scope has no CPU limit.

**Claude's background sessions share one scope.** `claude agents` / `--bg` run inside Claude's background service, which the
process wrapper (`~/.claude-hr/bin/hr-wrap.sh`, set as `CLAUDE_CODE_PROCESS_WRAPPER`) puts into ONE systemd scope,
`claude-hr-<pid>.scope`, together with every session it hosts and their MCP servers and test runs. Its caps are sized for the whole
group: `MemoryMax` = `memory_max_gb` x min(the session limit, 4) (the session limit is `resources.max_sessions`; `auto` = the RAM,
core and `session_cap` formula), at most 70% of RAM; `MemoryHigh` = 75% of that (`memory_high_gb = 0` turns the soft limit off: the
kernel then kills at the hard cap instead of throttling the allocating tasks above it, which is worse, see below); `CPUQuota` = `cpu_quota_pct` x the same count, at most all
cores. The background service keeps that scope, and its caps, for as long as it runs (days), so the numbers must follow the machine:
- the wrapper records what it was sized for (`# sized for:` line) and the monitor re-writes it when RAM, CPUs or `resources.*`
  change (more than 5%: a few MB of MemTotal noise is not a resize); `doctor` shows `agent caps` with both sizes while it is stale;
- the scope that is already running is RAISED to the new numbers with `systemctl --user set-property --runtime` (never given a cap
  it did not have; a soft limit the config no longer wants is lifted). A LOWER number (the VM shrank, or you tightened `resources.*`)
  applies to the next scope only: `doctor` flags the running scope as larger than the machine allows, and
  `claude-hr-ctl daemon restart` replaces it once no session is running;
- `doctor` lists each running scope with its real numbers (`agent scopes`: what it holds without reclaimable cache, with it, hard cap,
  soft limit, tasks, how often it went over the soft limit and reached the hard cap). `doctor` and the monitor cover this shared
  scope only; the scopes of sessions started through `claude-hr` itself (`run-*.scope`) are not listed.

**Why a soft limit at 75% of the cap, and not 90% or none** (measured, not assumed: a sealed 2 GB scope, swap off, with 3 "sessions"
holding 350 MB each and timing small allocations, plus 15 workers growing towards 3.3 GB of demand in total). With the soft limit at
75% the kernel slowed the workers to a crawl (the scope peaked at 1.8 GB), killed nothing, and the sessions' allocations took at most
2 ms. At 90% the narrow band could not hold the workers: they reached the hard cap after 16 s and the OOM killer killed a SESSION
(twice), because it picks the process with the most memory, not the runaway. With no soft limit it killed a session after 1.5 s
(5 kills in the run). At 50% the soft limit sat below the sessions' own memory and their allocations stalled for seconds. So the
band between the soft limit and the cap is the room the kernel has to slow a runaway down instead of killing the largest process;
narrowing it, or removing it (`memory_high_gb = 0`), trades a slow test run for a dead session. Keep the soft limit above what the
sessions themselves hold. The test used anonymous memory only (no file cache pressure, no disk I/O), so it does not rule out other
causes of a stall.

Session admission (`max_sessions`) counts the sessions started through `claude-hr`; sessions hosted by the background service are
bounded by their shared scope instead, not counted. Above the soft limit the kernel throttles the tasks that allocate memory, which
can make every session in the scope crawl; at the hard cap it kills a process. Bound heavy runs inside agent sessions: `jest
--maxWorkers=2`, `pytest -n 2` (needs pytest-xdist), `cargo test -- --test-threads=2` (`-j` only limits compile jobs). An unbounded
test run starts a worker per core.

## Who chooses the model and the effort
claude-hr does not choose a model or an effort for you, and the managed `settings.json` carries no `model`, `modelSettings` or `effortLevel`. Headroom does not change them either.

| What runs | Who decides it | Detail |
|---|---|---|
| The main conversation | You | Flags (`claude-hr --model opus --effort high`), `/model` and `/effort` inside the session, the `model`, `modelSettings` and `effortLevel` keys of your own `settings.json`, or `claude.default_flags` (below). |
| A sub-agent | A model that Claude names in the call itself, else the `model:` line of the agent's own definition, else `CLAUDE_CODE_SUBAGENT_MODEL` when it is set, else the model of the conversation that started it (Claude Code's own order) | `hr-core`: `explorer` and `log-triage` on Haiku, `security-reviewer` on Opus. `hr-engineering` (part of the setup; its hooks act only in an enrolled project): `scout` on Haiku; `requirements-analyst`, `builder` and `tester` on Sonnet; `planner`, `plan-reviewer` and `reviewer` on Opus; `architect` on Fable, when Fable is available and authorised for the project. |
| The agents of a Workflow | The model of your session: the shipped `hr-review-changes` and `hr-plan-execute` scripts name no model and no effort | `claude-hr-ctl workflows install` copies them into a project; they run only when you ask Claude for them. |
| The effort of a sub-agent | The `effort:` line of the agent's own definition, else Claude Code's own rule (below). A per-call `effort` that Claude passes, or `CLAUDE_CODE_EFFORT_LEVEL`, wins over the line | `security-reviewer`, `planner`, `plan-reviewer`, `reviewer` and `architect` at `high`; `requirements-analyst`, `builder` and `tester` at `medium`. `explorer`, `log-triage` and `scout` (Haiku) set none. No skill or Workflow of claude-hr sets an effort. |

Nothing in claude-hr picks a role or a model for a prompt by itself. `claude-hr-ctl eng route KIND` is a lookup (it makes no model call and starts nothing): the session, or you, still decides to delegate, and the delegation hook of the engineering plugin refuses a delegation that breaks the project's rules (a model that disagrees with the role, Fable that is not authorised, a spent budget). The one model value claude-hr can write for you is `tokens.subagent_model` (empty by default): when you fill it in, `CLAUDE_CODE_SUBAGENT_MODEL` goes into `settings.json` `env` for sub-agents that name no model themselves.

**Effort per role.** Claude Code lets an agent definition carry `effort:` (`low`, `medium`, `high`, `xhigh`, `max`; the levels a model accepts depend on the model: Sonnet 5.5, Opus 5.5 and Fable accept all five, Opus 4.6 and Sonnet 4.6 have no `xhigh`, and a level above what the model supports runs at the highest supported level at or below it; checked against code.claude.com/docs/en/model-config and /sub-agents on 2026-12-15). A sub-agent on the session's own model with no `effort:` runs at the session's effort, so with `--effort ultracode` (`xhigh`) every delegated search, edit and test run would be paid at `xhigh`. The roles above therefore set their own: `medium` for the roles that execute (builder, tester, requirements-analyst) and `high` for those that plan, review or check security. The Haiku roles set none: the `haiku` alias is Haiku 5.5 on the Anthropic API but Haiku 4.5 on Bedrock, Google Cloud's Agent Platform and Foundry, and the docs list no effort levels for Haiku 4.5 and do not say what happens when one is set there; a sub-agent on a model other than the session's does not take the session's effort anyway. The role table (`tests/test_roles_effort.py`) is the source for these values. `claude-hr-ctl eng route` shows the role and the model, not the effort.

**The delegation line and what it is not.** The managed CLAUDE.md asks the session, when it delegates (Agent calls, Workflow stages), to name the cheapest model and effort that can do the job instead of inheriting its own: search and log reading `haiku`, `low`; mechanical edits and test runs `sonnet`, `medium`; planning, review and security `opus`, `high`. It is one line (about 60 tokens in every session), a request to the model and not a guarantee. Routing in claude-hr is fixed roles plus that rule: there is no automatic router, and `ultracode` multiplies the number of sub-agents (by one measurement, 76 percent of one account's token cost was sub-agents and workflows), so the effort they run at matters more than it would in a plain session.

**`--effort ultracode`** is two things at once: effort `xhigh`, and the separate Claude Code switch `ultracode` (Claude plans a multi-agent workflow for each substantial task, whatever the effort). It needs Claude Code 2.1.203 or later; an older one prints `Unknown --effort value 'ultracode'` and starts at the default effort. `ultracode` is **not** a valid value for `effortLevel` in `settings.json` or for `CLAUDE_CODE_EFFORT_LEVEL`: for every session Claude Code has its own `ultracode` settings key (`"ultracode": true`), which has not been tried here at user scope. claude-hr writes neither.

**Starting every session with the same flags (`claude.default_flags`).** The list is empty until you set it. For `--effort ultracode`:
```
claude-hr-ctl config set claude.default_flags "['--effort','ultracode']"
claude-hr-ctl config get claude.default_flags      # must print ["--effort", "ultracode"]
claude-hr --hr-dry-run                             # prints `command: ...`, nothing runs
claude-hr-ctl config set claude.default_flags '[]' # none again
```
- They are put in front of an interactive session and a headless run (`claude-hr -p ...`, also through the `claude` shim); what you type follows them. Not added to `claude-hr update`, `claude-hr-ctl ...`, Claude's own subcommands, `--version` / `--help`, `claude-hr agents`, `--bg`, nor to a `claude` that a hook or plugin command starts inside a running claude-hr session. A flag you type again after the same flag in the defaults reaches Claude twice: which one counts is Claude Code's rule, not checked here.
- **They apply to headless runs too**, so a script or a scheduled job that calls `claude-hr -p` pays for them: `--effort ultracode` there lets Claude plan a multi-agent workflow for each substantial task, which can cost much more than a plain run. If you want it only in the sessions you type, start those with `claude-hr --effort ultracode` and leave the default empty.
- **Quote it exactly as above.** Windows PowerShell 5.1 strips the double quotes of `'["--effort","ultracode"]'`, so the stored value is a plain string and not a list, and the launch breaks (`config get` then prints a quoted string instead of a list). The spelling above (TOML single quotes inside double quotes) gives the same list in bash, Windows PowerShell 5.1 and PowerShell 7.
- `config set` rewrites `~/.claude-hr/config.toml` from its parsed content: **the comments you wrote in that file are lost** (the first line it writes says so). To keep them, edit the file by hand (`claude-hr-ctl config path`). There is no `config unset`: set a key back to its default value, or delete its line.

## Security work: flagged messages and several accounts
**What happens to a flagged message.** Anthropic's safety checks flag some legitimate security work. Claude Code then answers that message on the
fallback model Anthropic names for it (Opus 5.6 goes to Opus 4.8, Sonnet 5.6 to Sonnet 5) and, by itself, stays there. Since 0.7.2:
- `switchModelsOnFlag: true` is part of the managed settings, so a session never stops to ask. If you chose **Ask each time** in `/config`, that stays.
- The plugin `hr-return` puts the session back on the model it was on when the flagged turn ends. You see a `/model` line in the transcript.
- A conversation that still holds the flagged text is usually flagged again. Then the next return waits 2, 4 and at most 8 turns, because every
  round trip re-reads the whole conversation. `/clear` and `/compact` return at once: the text is gone. One unflagged turn resets the wait.
- Esc on a flagged answer: either Claude Code takes the message back and returns to your model itself, or the return waits for the end of your next turn.
- A model you pick yourself stands. A session started on a model other than your saved default (`--model`) stays on the fallback and prints the
  command to go back: Claude Code can only switch by saving a default, and yours is not changed for you.
- A sub-agent that is flagged falls back alone; the main session keeps its model. Good for risky test cases, which then do not affect each other.
- Off: `claude plugin disable hr-return@claude-hr`.

**What claude-hr does not do.** It never sends a flagged request to another account, key or provider, and it does not change or avoid the check: every
message is still checked. Anthropic's Usage Policy forbids using several accounts to get around its guardrails. If the fallback model declines
too, the message stays declined.

**The way to fewer flags is Anthropic's [Cyber Verification Program](https://support.claude.com/en/articles/14604842-cyber-verification-program)** (read 2026-12-31):
Defense Access (detection, incident response, malware analysis) is open to Pro, Max, Team, Enterprise and API accounts; Red Team Access (penetration
testing, offensive tools) only to Enterprise and API organizations. Each organization applies for itself, and a Claude plan and a Console account count as two. Approval
covers internal use; a product or service for customers needs its own approval.

**Several accounts, chosen by you.** For example a Max plan for daily work and a Console organization with Red Team Access for the tools that need it:
```
ant auth login --profile redteam       # once per account; needs Anthropic's ant CLI, stores a sign-in and no API key
claude-hr --hr-account redteam         # this session only
```
- **Pick the right workspace in the browser.** Access from the Cyber Verification Program is switched on per Console workspace and never for the Default
  one, and the profile keeps the workspace of its first sign-in.
- **`ant auth login --profile` also makes that profile the active one of the machine.** A claude.ai login that works stays ahead of it, but a plain
  `claude` can use it once that login has expired, and `ant` uses it from then on. If you had another one (`ant profile list`), switch back with
  `ant profile activate NAME`.
- **It refuses rather than start on another account:** when the name is missing or signed out, when `/login` saved an API key, and when your settings or the
  folder's `.claude/settings.json` set anything that chooses a login, a provider or a server (a cloned repository can do that). The same settings in
  the environment, a gateway in `ANTHROPIC_BASE_URL` included, are left out of the session.
- **What it cannot see:** a key that `/login` saved in the macOS keychain, an `ANTHROPIC_API_KEY` that `credentials.op_env_file` injects, a file you
  pass with `--settings`, your organization's managed settings and a company gateway sign-in. `/status` shows the account in use.
- Only for a session you start yourself, not for `agents`, `--bg` and the other background commands, which share one service.
- A second claude.ai plan (a work login next to a personal one) needs its own config folder: `CLAUDE_CONFIG_DIR=~/.claude-work claude`. claude-hr manages one
  config folder per machine: do not run `claude-hr-ctl setup` for the second one, or the daily job stops looking after the first.

## Using your own gateway or router (not part of claude-hr)
claude-hr ships no router and never writes `ANTHROPIC_BASE_URL`, a provider or a model into `settings.json`. If you want one anyway, keep it outside the
baseline:
- **How the launcher treats it.** When `ANTHROPIC_BASE_URL` is already set in the environment of a launch to a gateway, the launcher leaves it alone and
  does not route that launch through Headroom (`claude-hr --hr-dry-run` shows `route=direct (ANTHROPIC_BASE_URL is already set to a gateway)`). That holds for
  a remote gateway and for a local one (a loopback address on any port other than Headroom's own, with something listening). A loopback URL on Headroom's own
  port, or one that nothing listens on (a stale leftover), is replaced by the proxy URL as always.
- **Use a separate wrapper**, like your own `claudehr-omni` launcher (claude-hr only hashes that file, it never edits it): a script that exports the gateway
  URL and its key for that one launch and then starts `claude`. Keep the key out of `settings.json` and out of shell history (for example `op run`). If the
  gateway is down, the launch fails; claude-hr does not know about it and will not silently send your prompts somewhere else.
- **API keys only.** Do not route a Claude Pro/Max subscription login through OpenRouter, 9Router or any other third-party service: Anthropic's legal page
  (code.claude.com/docs/en/legal-and-compliance) does not permit routing plan credentials through third parties, and a gateway credential is billed per
  token whatever your plan is.
- **Proxies that pool subscription logins (CLIProxyAPI, 9Router and the projects built on them) are not an option for a Claude login.** Their purpose is to
  re-expose consumer-plan OAuth logins as an API, with several accounts rotated, and for Claude they imitate the real Claude Code client. Anthropic's legal page,
  its Usage Policy ("route requests through consumer subscriptions or misrepresent the product or client being used") and its sign-in help article forbid that,
  and users of these proxies report suspended accounts. Their defaults also need care (CLIProxyAPI binds every network interface and allows all requests until
  client keys are set, and keeps tokens as plain files). A gateway with API keys only, bound to 127.0.0.1, is the most that belongs in a wrapper.
  One trap: with only `ANTHROPIC_BASE_URL` set and no gateway credential, Claude Code keeps using the saved claude.ai login for the requests it sends to that URL.
- **Know what you give up.** Anthropic does not support routing Claude Code to non-Claude models through a gateway, and a feature Claude Code adds that the
  gateway does not forward stops working. Each model has its own prompt cache, so switching the model of the main conversation mid-session recomputes the
  whole prompt; a sub-agent on a cheaper model has its own cache and does not cost the main one. The gateway sees every prompt and every file excerpt:
  do not send a client's code to a service the client has not approved.
- **Cheaper delegation without any gateway** (checked on Claude Code 2.1.346): keep one model for the main conversation and change `/effort` instead of the
  model. The built-in `Explore` agent runs on the main conversation's model. A `.claude/agents/Explore.md` (project) or `~/.claude/agents/Explore.md`
  (user) with `model: haiku` replaces it. A plugin cannot do that: an agent named `Explore` in a plugin is registered as `<plugin>:Explore` next to the
  built-in one, which keeps running when a prompt says `Explore`. Name the plugin agent explicitly (claude-hr's `hr-core:explorer` is read-only and runs on
  Haiku) when you want it.

## Troubleshooting
| Symptom | Cause / fix |
|---|---|
| `[claude-hr] … continuing WITHOUT compression` | Proxy not healthy. `claude-hr-ctl headroom status`, `claude-hr-ctl headroom logs`, `claude-hr-ctl headroom start --wait 180`. First start after install downloads models. |
| Claude says it cannot reach the API | A stale `ANTHROPIC_BASE_URL` in your shell or settings. `claude-hr-ctl doctor` names it. |
| Background sessions not compressed | The Claude daemon was started by a plain `claude`. `claude-hr-ctl daemon status`; `claude-hr-ctl daemon restart` when idle. |
| Subscription limit burning faster than expected | `ANTHROPIC_API_KEY` exported (overrides login — `creds doctor`), or many parallel sessions: lower `resources.max_sessions`. `claude-hr-ctl usage --by project`. Once the 7-day window is full, extra usage is billed at API prices: `claude-hr-ctl status` and `doctor` show the window and the extra-usage dollars (from Headroom's poll, so the proxy must have run), and the status line adds `7d` at 80% and the extra dollars when the window is full. Fast mode (`/fast`) doubles Opus prices; `fastModePerSessionOptIn` in settings.json keeps it from persisting across sessions. |
| `/rc` (Remote Control) unavailable | Disabled by Claude Code behind any custom base URL. `claude-hr --hr-direct`. |
| High RAM | Proxy ~1.2 GB + ~0.3–0.7 GB per session. `footprint = "lite"`, fewer sessions. |
| Linux VM crawls or freezes while several background (`claude agents`) sessions work; `ps` and `git` time out | Likely cause: a heavy run (a full test suite with a worker per core) in the memory-capped scope the background sessions share, or a cap sized for a smaller machine. `claude-hr-ctl doctor` (`agent caps`, `agent scopes`: near its ceiling? sized for a smaller machine?), `claude-hr-ctl monitor tick` to re-size now, then bound the runner (`--maxWorkers`). The `scope-*` and `pressure` alerts follow within one monitor interval. To see what the kernel did, the previous boot's log must be persistent (`Storage=persistent` in journald.conf): `sudo journalctl -k -b -1 --no-pager \| grep -i -E "oom\|hung_task\|Memory cgroup"`; your hypervisor's disk-latency graph covers the I/O side. |
| `claude-hr update` printed nothing for a minute and the version did not change | The report comes at the end, and claude-hr's own reinstall finishes in the background (see "While it runs" under Updates). Check `claude-hr-ctl --version` after two minutes; `logs/update.jsonl` shows whether the helper was `launched`, `logs/self-update.log` what it did. |
| Windows: `claude-hr` or `claude-hr-ctl` no longer starts after `claude-hr update`, or `logs/self-update.log` shows uv failing to remove files of the tool environment | The reinstall of claude-hr's own tool environment ran while a claude-hr session started and left the environment half-deleted. The helper looks for running sessions only before it starts the reinstall, so it cannot stop one that starts later, and a session-proof reinstall (build the new environment aside, then swap it in) does not exist yet. **Prevention:** close every claude-hr session before `claude-hr update`, and do not start one right after it until `logs/self-update.log` shows a `post phase exit code` line. **Repair:** close all claude-hr sessions, run the command that `logs/self-update.log` shows after `running:`, which is `uv tool install --python 3.13 --force --reinstall ~/.claude-hr/repo` (the checkout under the claude-hr home, written out in full), then `claude-hr-ctl update`. |
| Windows installer stops with `Invoke-RestMethod : Unable to connect to the remote server` (older installers, at the uv or Claude Code step) | That PC cannot open a connection to the host: a firewall, web filter or proxy, not a TLS or login problem. The installer now tries a second route (uv: its GitHub release, then winget; Claude Code: winget) and, when all fail, prints what it tried and which hosts answer. Give that list to whoever runs the network, or run `winget install --id astral-sh.uv -e`, open a new terminal and run the one-liner again. The installer is fetched from `main`, so no claude-hr release is needed to get the fix. |
| Windows installer: `... installed at <path>, but it will not run: Program 'claude.exe' failed to run: Access is denied` (older installers crashed with `iex : Program 'claude.exe' failed to run`) | The program is there but Windows will not start it: antivirus or application control (AppLocker, WDAC, an endpoint rule), or a scan that has not finished (the installer already tried four times over 15 s). In a normal PowerShell window run `& '<path>' --version` for Windows' own message, and have whoever manages the PC allow that file; then run the one-liner again. A Claude Code that winget installed is a portable `claude.exe` under `%LOCALAPPDATA%\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_*` reached through a link in `...\WinGet\Links`: the rule has to allow that folder. |
| Windows installer: `WARNING: claude-hr-ctl was installed at <path> but Windows will not start it: ... Access is denied`, then `What this PC records about claude-hr-ctl.exe:` and `claude-hr is installed - with stand-ins for its launcher programs` (older installers crashed with `iex : Program 'claude-hr-ctl.exe' failed to run: Access is denied`, or in PowerShell 7 `... failed to run: StandardOutputEncoding is only supported when standard output is redirected`: the same refusal, PowerShell 7 just words it differently) | Windows refuses claude-hr's launcher programs (`claude-hr.exe`, `claude-hr-ctl.exe`, `claude-hr-hook.exe`, which uv writes to `%USERPROFILE%\.local\bin`): they are new files, different on every PC, and a tool that only lets known programs run (ThreatLocker, AppLocker, Defender's attack-surface rules, an endpoint product) may refuse them while it lets Python run. **The install carries on anyway**: setup runs through the tool's Python and its `launchers` step moves each refused launcher aside (`<name>.exe.refused`) and writes `<name>.cmd` (PowerShell, cmd.exe) and a shell script `<name>` (Git Bash) that start the same command through Python. The lines under `What this PC records` name the cause when the PC knows it: a Deny rule on the file, a ThreatLocker or other security service that is still there (after removing such a product restart Windows: it may keep blocking until then), or the Defender / code-integrity / AppLocker event that blocked it. To get the real launchers back have the programs in `%USERPROFILE%\.local\bin` allowed by file (your own account can write to that folder), then `claude-hr-ctl launchers ensure`; the stand-ins run claude-hr through Python, which the PC allows, so if the refusal is a policy of your organisation ask before relying on them. Not available while launchers are refused: Headroom (`headroom.exe` is refused the same way, so it is not installed), the end-of-turn gates of the `hr-gates` plugin (Claude Code starts `claude-hr-hook` there without a shell; whether it can start a `.cmd` that way was not verified, assume they do not run) and exact arguments in PowerShell / cmd.exe: a `.cmd` hands its arguments to cmd.exe, which acts on `& \| < >` and `% ^ !` in them and drops everything after a line break, so do not pass it text from an untrusted source (a script calls `<tool env>\Scripts\python.exe -I -m claude_hr.launcher ...`); `claude-hr-ctl config set launchers.cmd false` keeps only the Git Bash scripts and `launchers.fallback = false` turns the whole thing off. `claude-hr-ctl launchers` shows the state (`ensure` fixes, `remove` takes the stand-ins away), `doctor` warns while it is in use. If Python is refused too the installer stops with the reason and the programs in both folders to allow. |
| `doctor`: `launchers  Windows refuses ...; the stand-in ... is missing or hidden by a new launcher program` | An update or a reinstall wrote new launcher programs (`claude-hr.exe` ...) and Windows refuses them: the new `.exe` wins over the `.cmd` in the same folder until the stand-ins are put back. `claude-hr-ctl launchers ensure` (the post phase of an update does it by itself). If `claude-hr-ctl` itself no longer starts by name, run it through Python: `& "$env:APPDATA\uv\tools\claude-hr\Scripts\python.exe" -I -m claude_hr.ctl launchers ensure`. |
| Windows installer: `git could not fetch the claude-hr repository` followed by `it printed:` and git's own lines | Read git's lines: that is the cause. `dubious ownership` means git refuses a folder that another token created, which an **Administrator** PowerShell can trigger on the folder the normal window made (and the other way round): run the installer in a normal, not elevated, window. Nothing in it needs Administrator rights, and an elevated run can leave files owned by Administrators. Otherwise it is the network (`github.com`), a proxy or credentials. The same layout is used when `uv tool install` fails (it needs `pypi.org`, `files.pythonhosted.org` and `github.com`). |
| `~/.claude` huge | `claude-hr-ctl cleanup` (dry-run) then `--apply`. |
| Plugin token cost too high | `claude-hr-ctl plugins audit`; move big ones to project scope (`plugins suggest`). |
| Claude shows a non-blocking hook notice every turn | `claude-hr-hook` is not on PATH in the shell Claude runs in: `uv tool update-shell`, open a new terminal (`doctor` says so). |
| The gate never runs the tests | `verify status`: no recipe, not trusted, changed since trusted, or declined ("declined on ..."). `claude-hr-ctl verify enable` in a normal terminal (or the manual way: `verify init --write`, read it, `verify trust`). `trail` shows what the last turns did. Also check that the `hr-gates` plugin is installed (`doctor`, plugins line) and `claude-hr-hook` is on PATH (`doctor`). |
| `verify enable` turned on fewer checks than expected, or none | Only checks that pass today are kept (a gate that fails on problems that were already there only wastes Claude's time); the others are listed with the reason ("failing today", "could not start", "did not finish within Ns") and written into the file as comments. Fix them, or add them to `.claude/hr-verify.toml` yourself, then run `verify enable` again or `verify trust`. |
| `claude-hr` asked about the gate, and I do not want that | Answer `n` (remembered for that folder), or `claude-hr-ctl config set verify.offer off` for everywhere. Nothing is asked in `-p`, `agents` or subcommands. |
| An empty terminal window titled with the path of `headroom.exe` keeps popping up on Windows (and closing it stops the proxy) | claude-hr 0.2.1 or older started the proxy with `DETACHED_PROCESS`, which made Windows open a console for the python process uv's `headroom.exe` starts. Fixed in 0.2.2 (the proxy now owns a hidden console): `claude-hr-ctl update`, then `claude-hr-ctl headroom restart` when no Claude session is running. To check on your machine: `& "$env:APPDATA\uv\tools\claude-hr\Scripts\python.exe" "$env:USERPROFILE\.claude-hr\repo\tests\windows\proxy_window_probe.py" --restart --keep` (stops a running proxy, starts it again and watches for a new console window; exit 0 = none and healthy, 1 = a window appeared or the proxy did not come up, 2 = it did not run). The same fix covers the self-update helper (a one-shot task started through `conhost.exe --headless`) and the monitor's `alert_command`. If the proxy's hidden console host was killed from outside, `claude-hr-ctl headroom restart` brings it back. |
| The Headroom upgrade is rolled back every night (`claude-hr update` reports `ROLLED BACK` for Headroom, `logs/update.jsonl` has `rolled-back` rows for `headroom`, sometimes with `rollback could not be verified`) | **Cause fixed in 0.5.1:** the upgrade's smoke test required the compression test to save tokens, and a proxy started with `--lossless` (`headroom.extra_proxy_args = ["--lossless"]` or `HEADROOM_LOSSLESS`) never does, so every upgrade failed, and so did the check of the restored known-good release. Since 0.5.1 a lossless proxy passes with a valid answer and the right version, and the detail of the row says which stage failed and why. **Not fixed:** a new release that does not become ready within the 150 s start-up wait (it may still be loading its models) still ends in a rollback; the detail then says `start`. To look: `claude-hr-ctl headroom bench` (PASS or FAIL, stage, reason, rule) and the `detail` of the last `headroom` rows in `~/.claude-hr/logs/update.jsonl`. **Stop-gap** that ends the nightly attempts: pin the release that is installed now, `claude-hr-ctl headroom status` (the `installed=` value) then `claude-hr-ctl config set headroom.version <that version>`; Headroom is then never updated until you undo it. Undo: `claude-hr-ctl config set headroom.version '""'` (an empty value means the newest release again; there is no `config unset`), or delete the `version` line under `[headroom]` in the file `claude-hr-ctl config path` prints. |
| `doctor` says `headroom settings` | The running Headroom proxy was started with other settings than the ones in force now (or by an older claude-hr), for example after 0.2.1 turned memory and the output shaper off. `claude-hr-ctl headroom restart` applies them; do it when no Claude session is running (sessions lose Headroom for up to a minute). |
| `claude-hr` never asks about the gate | It asks only in an interactive session with a real terminal on stdin, stdout and stderr (Windows Terminal, PowerShell, a Linux/macOS terminal; Git Bash's default mintty window looks like a pipe to Windows Python: use Windows Terminal or `winpty`), outside a Claude Code session, in a git work tree that is not your home directory and whose top folder Claude Code has already been told to trust (start `claude` there once and accept its trust question), with `verify.offer = "ask"`, `gates.enabled` and `verify.gate` on, and project files claude-hr recognises (package.json, pyproject.toml, Cargo.toml, go.mod, Makefile ...). `claude-hr-ctl verify status` shows whether the folder was already answered; `claude-hr-ctl verify enable` asks on request. |
| `claude-hr` asks again about a folder I declined | The folder's `.claude/hr-verify.toml` changed since you said no (a recipe that arrives with a `git pull` is shown to you before anything runs), or Ctrl-C/EOF at the question counts as "not now". `verify disable` records a no for the current file. |
| `.claude/hr-verify.toml` is missing from `git status` | `enable` (and `verify init --write`, except in a project enrolled the tracked way) adds it to `.git/info/exclude` so a generated file is never committed by accident. To share it with the team, remove that line and commit the file. |
| The update report says `plugins PENDING`, or `doctor` says a plugin is missing | The daily update installs a missing plugin only when it can do so without asking (section Updates, "Plugins after an update"). The text names the plugin and the reason. Run `claude-hr-ctl plugins sync` yourself (it passes `-y` and adds a missing marketplace), or `claude-hr-ctl setup` when the marketplace is not registered. A pending plugin is tried again at every daily update until it is there. |
| `doctor` says `the applied-version record has no plugins entry` | Set up before 0.2.0, or with `--skip plugins` / `--only`: the daily update never adds plugins on such a machine. `claude-hr-ctl plugins sync` installs them now; `claude-hr-ctl setup --only plugins` also records the step, so later releases converge by themselves. |
| `.claude/hr/` or `.claude/hr-eng.toml` shows in `git status` | Something un-ignored the private folder (a `!` rule in the repository's `.gitignore`, a changed `info/exclude`). Do not commit it. `claude-hr-ctl eng enroll --private --repair` puts the exclude block back and checks it with git. If git still lists the folder, `--repair` refuses and says why (a `!` rule of the repository's own `.gitignore` wins over the exclude file): then remove the private project, after copying the notes you want (`claude-hr-ctl eng unenroll --apply --purge --no-auto` deletes them; it refuses while git tracks files there). `eng doctor` and the start of every session in the project check this, but a prompt does not: a `!` rule that arrives during a session (a `git pull` that changed `.gitignore`) leaves the folder visible to `git add -A` until the next session starts, so run `claude-hr-ctl eng doctor` after such a pull. |
| A repository was not enrolled privately | By design when it is not a git work tree, is your home folder or a folder of several repositories, sits under `~/.claude`, `~/.claude-hr` or the temp folder, has its own `docs/handoff/CURRENT.md`, was declined (`no-auto` marker in `<git-dir>/claude-hr-eng/`), `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0` is set, or git did not confirm that both paths are ignored (it then writes nothing). claude-hr also refuses, writing nothing and placing no marker, a repository whose `.git` entry it cannot tie to the work tree: a `.git` folder with a `commondir` file, a `.git` file that names another repository's folder, a repository made with `git init --separate-git-dir`, a subfolder of a repository, or a linked worktree whose back-pointer is a relative path (git 2.48 `worktree.useRelativePaths`; checked by editing the file only); each session in it starts Python again and says nothing. To enroll on purpose, `claude-hr-ctl eng enroll --private --apply` applies only the fail-closed git checks and names its reason when it refuses; a repository with its own convention can use the tracked `claude-hr-ctl eng enroll`. A Windows work tree opened from WSL, or the reverse, is refused because the two gits cannot read each other's git directory paths. |
| A session starts with `claude-hr could not create the private engineering workspace this time` | A refusal that may pass by itself: git was slow or missing from the hook's PATH, the clone's exclude file is locked, read-only or has a half-present claude-hr block, or the configuration file could not be written. Nothing was created and no `no-auto` marker was written, so the next session tries again; while the cause lasts, every session repeats this one line (it names no text from git or the repository). To see the reason, run `claude-hr-ctl eng enroll --private --apply` in the repository: it enrolls the repository when nothing is wrong, and otherwise names the reason and writes nothing (the dry run that the line points to does not test whether the exclude file can be written); remove the cause (put `git` on PATH, free or fix the file, remove the half block by hand), or stop the attempts with `claude-hr-ctl eng unenroll --apply --no-auto` or `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0`. |
| `trail` shows `note=another gate run in progress` or `note=cannot start` | The first: a second session's Stop found the per-repository lock (`state/verify-run-<hash>.lock`, stale after max(180 s, timeout + 60 s) or when its owner is gone); it is retried at the next Stop. The second: a check's tool is missing: the other checks still ran, the tree is remembered until it changes; install the tool or edit the recipe. |
| `trail` shows `note=time budget` | The hook's one 150 s budget (git, formatter and checks together; the plugin kills the hook at 170 s) ran out. If no check started the turn is retried next time; a run that was cut short is remembered, so an over-long suite is not started again on every Stop. Move slow checks to the `full` tier. |
| The gate blocks again and again | After `verify.gate_max_blocks` blocks for the same tree it stops and names the failure; fix it or `verify untrust`. A check that is flaky or slow belongs in the `full` tier, not `fast`. |
| A file was not formatted | `fmt` lists the formatter the repo configures and marks one as `NOT USED` with the reason. A formatter inside the repo (`.venv`, `node_modules/.bin`) or prettier (its configuration can load code) is used only after `verify trust` for that repository (or `format.repo_tools = always`). On Windows a file another program holds open (an editor, an antivirus scan) cannot be replaced atomically: after a short retry it is left unformatted and the report says `cannot write: file in use by another process` (never truncated or half-written; close the program or run `claude-hr-ctl fmt <path>`). In a repository that is not trusted yet a ruff or black on your PATH is used even when the project has its own copy in `.venv`. A tracked file whose committed version was never formatted is left alone on purpose (`format.clean_gate = false` to change that); `trail` records skips. |
| Hook errors after uninstalling claude-hr | `hr-core` hook commands exit 0 when `claude-hr-hook` is absent. The `hr-gates` Stop hook (exec form, no shell) shows a non-blocking notice each turn until the plugin is removed: `claude-hr-ctl uninstall` does that, or `claude plugin uninstall hr-gates@claude-hr`. |
| Windows: long-path clone failures in plugin install | `git config --system core.longpaths true`, or shorten `CLAUDE_CONFIG_DIR`. |

## The engineering workflow: enrolling a project, the pilot package
Contract: [ENGINEERING.md](ENGINEERING.md). The `hr-engineering` plugin is part of the one setup (`claude-hr-ctl setup`; the daily update
adds it, see Updates). A git work tree enrolls itself privately at its first session: an untracked `.claude/hr/` and `.claude/hr-eng.toml`,
both listed in that clone's own `info/exclude`, nothing written into a tracked file (ENGINEERING.md section 1.1 has the conditions, the
fail-closed order and the limits).
```
claude-hr-ctl eng status                      # project, binding, plan, open work, blockers, the next action (mode: private for a private project)
claude-hr-ctl eng doctor                      # workflow health in this clone; asks git whether the private folder is still ignored; `doctor prune` removes old check run folders
claude-hr-ctl eng enroll --private --apply    # enroll by hand what a session does by itself (a dry run without --apply)
claude-hr-ctl eng enroll --private --repair   # put the exclude block back and check it with git
claude-hr-ctl eng unenroll                    # dry run: what leaving would remove; --apply deletes .claude/hr-eng.toml and keeps .claude/hr/
claude-hr-ctl eng unenroll --apply --no-auto  # leave, and do not enroll this repository again by itself
claude-hr-ctl eng enroll                      # TRACKED enrollment, a dry run: files, the 3-line CLAUDE.md block, the plan template (for the owner's own repositories)
claude-hr-ctl eng enroll --apply              # write .claude/hr-eng.toml and the rest; never overwrites; never sets [github] repo
claude-hr-ctl eng resume                      # a fresh clone or a new session: the goal, what changed, the next command
claude-hr-ctl eng work finish ID              # exit 1 and the blockers while a build/package/smoke check is missing or stale
```
**Private or tracked.** A session enrolls a git work tree privately, so nothing can end up in a client's repository by
accident. Use the tracked enrollment where the plans are meant to be committed, such as your own repositories, or where the repository
already keeps `docs/handoff/CURRENT.md` (a session never enrolls such a repository by itself). An existing private project is not
turned into a tracked one: `eng enroll` refuses and points to `eng unenroll`.

**Leaving.** `eng unenroll --apply` deletes `.claude/hr-eng.toml`, keeps `.claude/hr/` and reduces the exclude block to one line, so the
notes stay out of `git add -A`. `--purge` deletes `.claude/hr/` and the block; `--purge --yes` also deletes the files of this clone's ledger
(`<git-common-dir>/claude-hr-eng`: work items and evidence) and keeps its `no-auto` marker, so an earlier opt-out stands. Without `--no-auto`
the next session enrolls the repository again. A tracked project is left with `git rm`, and `unenroll` refuses (a dry run too) to delete
`.claude/hr-eng.toml`, or with `--purge` `.claude/hr/`, while git tracks files there or cannot say. The exclude block belongs to the whole
clone: it is left as it is while another linked work tree still has `.claude/hr-eng.toml` or `.claude/hr` (or when git cannot list the
work trees), and the plan and the result say so; unenroll there as well, and the last one removes it.

**What a private project does not have.** The plans, handoff and lessons live only in that work tree on that machine. claude-hr does not
back them up, `git clean -fdx` and a fresh clone lose the folder, and `git add -f` can still add it. A linked worktree enrolls itself
(the ledger and the declined marker are shared). Since 0.7.1 `migrate export` carries them when you run it: for every work tree that
claude-hr enrolled privately on this machine (its registry is `~/.claude-hr/state/eng-worktrees.json`; the folder must still exist and
still carry the exclude block), the text files of `.claude/hr/` and `.claude/hr-eng.toml` go into the export under `state/engineering/`
(see "Moving the Claude text state with `migrate`" below; `--no-engineering` leaves them out). A work tree that 0.7.0 enrolled is not in the
registry until its next session start under 0.7.1 registers it (one small file read, nothing written when it is registered already), or
`claude-hr-ctl eng enroll --private --repair` runs there; one that was moved on disk drops out of it until it is enrolled, repaired or started in
again; the registry is written without a lock, so two sessions starting in two repositories at the same instant can lose one entry
(the next enrollment or repair puts it back). A hand-made `.claude/hr` is not exported: copy it by hand.

The hooks' knobs are environment variables: `CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0`, `CLAUDE_HR_ENGINEERING__NUDGE=0`,
`CLAUDE_HR_ENGINEERING__AUTO_CHILD=0`, `CLAUDE_HR_ENGINEERING__STOP_BLOCK=0`, `CLAUDE_HR_ENGINEERING__INJECT_CHARS=800` (a hook may not afford
reading the config files; `config.toml` is not read for them). `NUDGE=0` turns off the nudge, the capture line and also everything a typed
priority switch does (the checkpoint, its line and the child). `AUTO_CHILD` (`engineering.auto_child`, default on) decides whether an explicit
urgent request in a session whose item is active opens a linked child item (`AUTO-<8 hex>`, objective `auto-opened: priority switch`, the
session follows it, and goes back to the parent when the child is finished or cancelled; an auto-opened child that alone paused the parent
resumes it automatically, a parent that you paused with `eng work interrupt` stays paused and the command prints `eng resume`) or is only checkpointed, with a line that asks the model to run `eng work interrupt`; the child, the pending attach in
`~/.claude-hr/state/eng-pending/` (one small file per clone and work tree, 30 minutes; the first session whose hook runs in that work tree
takes it; in a submodule or a relative worktree only a prompt that is a priority switch, a substantial request or a correction, or the next session start, takes it) and the capture nudges are described in ENGINEERING section 8.
Turn the workflow off for one tracked project by deleting `.claude/hr-eng.toml` (hooks go quiet at once; the marked block in `CLAUDE.md` and
the files under `docs/` stay until you remove them with Git); for one private repository use `eng unenroll --apply --no-auto`.
GitHub is touched only after a person sets `[github] repo` in `.claude/hr-eng.toml` and reviews it; `eng sync status` shows what
would be written and `eng sync push` writes one issue (and with `--create-pr` one pull request) per open work item. Two keys of that
file are new in 0.7.1: `required_checks = ["build", "test"]` (the CI checks that must pass; while it is empty, `eng ci` reads the required
checks of the base branch's protection and rulesets through `gh api`, which needs a token allowed to read them, and with no list known the
state is `unknown`) and `write = false` (`eng sync push`, `replay`, `resolve` and `discover` then refuse with `sync-write-off`, while
`sync status`, `sync pull`, `eng ci` and `eng delivery show` keep reading). `eng ci` exits 1 on a failed, cancelled, timed-out, skipped or
neutral required check and 0 while checks are pending; `eng delivery show` prints the candidate, CI, merge, release and deploy stages from the
ledger without calling GitHub, and `--milestone NAME` on the four write commands records which milestone a write was authorized for. A skipped
or neutral required check counts as a failure on purpose (stricter than GitHub's merge rule). Release and deploy are read only through the work
item's own pull request (an item with no pull request has none), and the release stage needs the tag to be local (`git fetch --tags`). A
record carries the one repository label `claude-hr-work` (created once; dropped without a word if the token may not create labels) and is
found by that label (listed to the end), then by search, then by a paged list of 10 pages, so a repository of over 1000 issues works; a
record made by 0.7.0 gets the label with its next update; when the label lookup or the search answers 429 or 5xx the lookup falls through, and
in a repository of more than 1000 issues a retry after a lost create response can then open a second record (the plain list reads 1000
issues at most). A `required_checks` name is 0.7.0's (a letter, digit or `_` first, any text up to 200 characters, no control or invisible
character, so `Lint & Test` loads); the names read from branch protection are never dropped, they are compared exactly and shown escaped.
`eng ci` stores HEAD's CI only for an item whose own pull request is at HEAD (or that has none): the pull request of an item is its link, else
that of the checked-out branch when the item recorded that branch or you name it with `--work ID` (an active, paused or finished item of this
work tree), else when it is the one active or paused item (with none, the newest finished root item that has no branch, pull request or link,
so a plain `eng ci` after `eng work finish` and `gh pr create` works and records the branch). Another item stores nothing and is listed as
`not this commit` (finished ones that were not chosen are not listed). The first GitHub write (`sync push`, `replay`, `resolve`, `discover`) pins the `gh` account for the clone and prints one
line on stderr; later writes refuse with `BINDING_MISMATCH` when `gh` is signed in as another account and with `ACCOUNT_UNREADABLE` when it
cannot say which (`gh auth status`, then retry; nothing is queued, also offline), and `eng bind check --pin-account` (which asks first) re-pins;
`sync status`, `pull` and `ci` never pin or check. None of it has been run against a live GitHub (QUALIFICATION.md). Editing `.claude/hr-eng.toml` and the private
lesson folder (`.claude/hr/lessons/`) asks first (managed `ask` rules, SECURITY.md), and so do `lesson specialist qualify`, `lesson curate
--seal-legacy` and `bind check --pin-account` (the rules match the command line as typed, and the `eng` parsers accept no abbreviated flag; another
spelling of the same command, such as an absolute path to the executable, is not matched); a tracked `docs/lessons/` has no rule (a pull request reviews it); `eng sync push`, `replay`,
`discover` and `resolve` have no such rule. A `[budget]` limit, `[providers] allow` or `[tools] deny` reaches agents outside the plugin
(Explore, general-purpose, other plugins) only when the project set it itself, and a value equal to the packaged default counts as not set:
set another number to bound them. Before a
fan-out of agents check the plan meter: `claude-hr-ctl status` (when the 7-day window is above 90% or extra usage is being spent,
use fewer agents or defer).

### The worker pilot package
A pilot is one exact commit, built once, installed on one worker with a snapshot to roll back to. The builder runs on a clean
commit of the claude-hr repository (`pilot.py` and `PILOT.md` committed):
```
python3 -I src/claude_hr/eng/pilot.py build . --out dist --number N     # claude-hr-worker-v9-pilot-N.tar.gz and .tar.gz.sha256
```
Send the digest (the contents of the `.sha256` file) to the worker by a different channel than the package. On the worker:
```
# 1. check the digest with the operating system BEFORE unpacking (the package carries its own pilot.py)
echo "<digest>  claude-hr-worker-v9-pilot-N.tar.gz" | sha256sum -c -                          # Linux; must print OK
(Get-FileHash -Algorithm SHA256 .\claude-hr-worker-v9-pilot-N.tar.gz).Hash.ToLower() -eq '<digest>'   # Windows; must print True
# 2. unpack into a new empty folder, then, from the unpacked claude-hr-worker-v9-pilot-N folder, with the SYSTEM Python:
python3 -I pilot.py preview ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>              # changes nothing
python3 -I pilot.py apply   ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>
python3 -I pilot.py health                                                                      # exit 1 when any item fails
python3 -I pilot.py rollback                                                                    # newest snapshot back (code only)
```
On Windows use `py -3 -I pilot.py ...`. Exit codes: 0 done, 1 failed (an apply that restored the snapshot, an unhealthy install),
2 refused (`pilot: <code>: <reason>`). Apply refuses a wrong digest, takes a lock and a journal, snapshots `~/.claude-hr/repo`
(with its `.git`), `config.toml` and the tool list, runs the normal installer from the package
(`install.sh --local` / `install.ps1 -Local`) and then `health` (on Windows a folder rename that the system refuses for a moment, as a virus scanner does while it looks at a freshly copied folder, is tried again for about 15 seconds); a failed install or health check restores the snapshot by itself,
a second apply of the same digest does nothing, an interrupted apply or rollback is finished or undone by the next run. Since 0.7.0 there is one setup: the installer's own `setup` step installs every plugin of the list, so a pilot worker gets `hr-engineering` without an option, `health` always requires `hr-engineering@claude-hr` to be enabled in `settings.json`, `apply --profile X` is
still accepted and ignored (one stderr line: `note: --profile is ignored; claude-hr has one setup since 0.7.0`), `rollback --profile-only` is
still accepted but does nothing (the same stderr line, then `nothing to do: --profile-only is ignored since 0.7.0` and exit 0; no lock, no snapshot
or journal is touched, so an old runbook cannot roll the code back by it), and a plain
rollback is code only (the repo folder and the tool reinstalled through uv; plugins and `config.toml` stay as they are). The `--json` reports of
`preview` and `rollback` lost their `profile` and `profile_only` fields, so a script that reads them must stop doing so. Snapshots and interrupted
journals written by 0.4 to 0.6 are still read, and the profile in them is ignored. `pilot.py` itself never
edits `config.toml`, Claude Code's settings or memory, and never touches the `claudehr-omni` launcher (it only hashes it:
`health` fails if the hash changed); the installer it runs does what `claude-hr-ctl setup` always does. `preview` says so since 0.7.1:
`apply re-applies (the normal installer runs claude-hr setup):` the managed `settings.json` keys, the CLAUDE.md block and the plugins in
the Claude config folder, Headroom and the scheduled jobs (your own values are kept, and rollback does not undo them) and `config.toml`
(setup rewrites it, and the comments in it are lost, only when a lite Headroom footprint is chosen and not saved in it yet; the snapshot
keeps a copy), and `apply never touches:` project folders, memory, transcripts, credentials and the launcher. After the install the worker no longer follows release tags until the next pilot or a normal
install: the self-updater takes `vX.Y.Z` tags only, and a worker whose `~/.claude-hr/repo` has no `.git` makes `claude-hr-ctl update`
skip claude-hr's own update (`not a managed checkout (dev install?)`) without running git, network or `uv`.

**Health, 0.7.1.** `health` has two more items. `routing` compares with the newest snapshot (taken before the apply) the names, never the
values, of the `settings.json` env keys that hold BASE_URL, GATEWAY, OMNI or PROXY, the hashes of `omni` files (other than the `claudehr-omni`
launcher, which has its own item) in a few fixed folders (the uv tool bin folder, `~/.local/bin`, `~/.claude-hr/bin` and the user systemd
unit folders; never the rest of `PATH`, so a different `PATH` in a cron job or a non-login ssh cannot turn it red, and a file counts as gone
or new only in a folder both runs looked in), and the names of user unit files with proxy or omni in them (a unit file is never read; no
`systemctl`, no scheduled tasks, no system units); it fails with `changed since snapshot N: ...` and
names what changed, so a routing change you make on purpose after an apply turns it red until the next apply. `installed copy` requires every
source file of the package (the list is in `MANIFEST.sha256`; the installer records it in `installed.json`) to be present, unchanged and a
regular file in `~/.claude-hr/repo` (`installed copy was modified: PATHS`, exit 1; a worker installed by an older package passes with a note).
An `apply` over an installed copy that differs from the last applied package exits 2 with `installed-modified`, names the files and changes
nothing (no snapshot); `apply ... --force-replace` goes on and the snapshot keeps the edit, and `preview` lists the edited files under `apply
would replace`. A successful `rollback` ends with `left as it is (rollback restores the code only):` the managed settings and CLAUDE.md block,
the plugins the newer setup added (by name from the snapshot, or `names not recorded: see claude plugin list`), the Headroom version before the
apply, the scheduled jobs, and then the commands that undo them by hand: `claude plugin uninstall NAME --scope user`, `claude-hr-ctl headroom
install --version VERSION` and `claude-hr-ctl schedule remove`, or `claude-hr-ctl uninstall` to remove everything claude-hr set up (managed
settings keys, CLAUDE.md block, MCP entry, claude-hr plugins and jobs; it stops Headroom; your own settings stay). A later `claude-hr-ctl
setup` or the update job applies the managed settings, the block and the plugins again. `config.toml` is copied into every snapshot and
never restored.

**Which digest runs where.** The repository cannot show that each pilot VM runs the same package: `health` prints the version, not the digest.
Read the digest each worker recorded in `~/.claude-hr/pilot/installed.json`, or run `pilot preview --sha256 DIGEST` on it (`already installed`),
and compare by hand. CI proves the package on Linux, not a worker: the job `pilot-e2e` builds it from the commit twice and runs preview,
apply, health, a second apply, rollback, an apply crashed at each step and the edited-copy refusal in a sandbox with the real installer
(`tests/pilot/sandbox-install.sh`); the Windows scripts stay manual, and a live-VM rollback or a routed-worker run is not in the repository.
**Rollback caveat:** claude-hr older than 0.4.0 refuses a `.claude/hr-verify.toml` that uses the new keys (`kind`, `produces`, `paths`,
`needs`, `expect_stdout`); after rolling back, remove them from each such recipe and trust it again. The project files themselves are
reverted with Git. `claude-hr-ctl eng pilot ...` runs the same code but refuses to run from claude-hr's own uv tool environment (the
installer replaces it): use the standalone `pilot.py`.

## Moving to a new VM
**Before you install:** 4 GB of RAM at least (Claude Code's own minimum; 8 GB for parallel sessions), `git`, `curl`, `python3` and
Node.js (Ponytail's hooks). Log in over SSH as the user who will run Claude, not through `su` or `sudo -i`, or scheduled jobs fall back to
cron without linger and memory caps. One claude-hr user per machine: a second one would share the first one's proxy on port 8787.

**Decide per machine** and write `~/.claude-hr/config.toml` before the installer runs. Do not copy the file of another machine whole: it
carries that machine's version pins. The keys worth a decision:

```toml
[headroom]
extra_proxy_args = ["--lossless"]           # never shorten tool output lossily; or enabled = false for no proxy at all
[claude]
channel = "latest"                          # "stable" can be weeks behind the newest models
[claude.env]
CLAUDE_HR_ENGINEERING__AUTO_ENROLL = "0"    # client machines: write no engineering files into any clone
[monitor]
alert_ntfy_url = ""                         # one alert channel, or nobody hears about a problem
```

**Then** run the installer, open a new login, start `claude-hr` and `/login` once, and check: `claude-hr-ctl doctor` exits 0, `claude-hr-ctl
schedule status` lists the jobs, and after a reboot both still hold. Updates wait while a session or background agent runs, so a machine
that is never idle never updates: look at `claude-hr-ctl status` weekly and give it an idle window.

For a fleet, put shared overrides in `/etc/claude-hr/config.toml` (Windows `%ProgramData%\claude-hr\config.toml`).
To bring your Claude text state (memory, your own agents, skills, rules, hooks, plans) along as well, use `migrate` (0.5.0):

### Moving the Claude text state with `migrate`
`migrate` copies the text state of one machine into a temporary PRIVATE GitHub repository that you create and name, and restores it
from there on the new machine. You name the repository every time; nothing is scheduled and nothing runs by itself. It needs `git`
and `gh` (logged in with `gh auth login`) on both machines.

**What it moves** (text only, every file scanned): from `~/.claude` `CLAUDE.md`, `settings.json`, `keybindings.json`, the folders `agents`, `commands`,
`skills` (not `skills/synced`: your account syncs those again), `rules`, `output-styles`, `hooks`, `plans`, `agent-memory`, the plugin lists
(`plugins/installed_plugins.json`, `known_marketplaces.json`, `plugin-directory-bindings.json`) and `projects/<folder>/memory/**` (the auto-memory only);
claude-hr's `config.toml`, `state/install.json` and `state/applied-version.json`; a sanitized copy of `~/.claude.json` (MCP servers and project trust, with
environment values, headers, URL queries and secret-looking arguments masked); the files you name in `migrate.extra_files` or `--include-file` (under your home folder
only); and generated notes: `INVENTORY.md` (OS, versions, home path, user name, and each cron job as a schedule and a program name only: no environment line and no argument is recorded, and a line that is not a plain schedule is shown as `<unparsed line>`), `REPOS.md` (git clones on the
machine: remote URLs with credentials masked, current branch, branches and stashes that exist only here) and `MANIFEST.txt` (counts, what was skipped, what was withheld; a name there that looks like a secret is shown as `(a name that looks like a secret)`).
Two files whose names differ only by case or accents (Linux can hold `Foo.md` and `foo.md`; macOS and Windows cannot, and `import` refuses such a pair) are not both exported: the first one in sorted order is, the other is skipped and listed in `MANIFEST.txt` ("its name differs only by case or accents from another file"). The same holds for a file and a folder (a file `skills/Foo` next to a folder `skills/foo/`, which a disk that ignores case cannot hold either): the files of a folder are visited before those of its sub-folders, so the file `skills/Foo` is kept and the files of `skills/foo/` are skipped and listed.
**Private plans (0.7.1).** Besides `~/.claude`, the export reads, for each work tree in claude-hr's registry of privately enrolled work trees
(`state/eng-worktrees.json`) that still exists, still has claude-hr's exclude block and has `.claude/hr/` or `.claude/hr-eng.toml`, the
regular text files of those two paths and writes them below `state/engineering/<slug>/` with a `state/engineering/index.json` (slug, display
name = the folder name, `origin` with credentials, query and fragment removed, and the relative paths). Every registered work tree gets its own
slug (12 hex digits of a SHA-256 of the normalized `owner/name` of `origin` and the folder name, then `-` and the registry id in hex, always,
so a clone that appears later changes no slug), so no work tree is left out for sharing an origin. This is on by default and client clones are included: the summary before
the confirmation lists each work tree (name, cleaned origin, file count; the first 30, the rest in `index.json`), and `--no-engineering` leaves
them all out. The same secret scan, `migrate.max_file_kb` and `migrate.max_total_mb` apply, links are skipped, a plan or lesson that looks like
it holds a credential is withheld and listed by pattern name in `MANIFEST.txt` and on screen. A hand-made `.claude/hr` that claude-hr did not
enroll is not exported, and the ledger (`.git/claude-hr-eng`: work items and evidence) is not carried: `eng recover` rebuilds it from the
handoff `state.json` that is. The first export (also `--dry-run`) writes the registry file once if a row of 0.7.0 has no `id` yet.

`migrate import` prints, for each exported work tree, the local work tree it would go to: the one registered work tree whose normalized origin equals
the exported one, or the folder named with `--engineering-map SLUG=PATH` (repeatable, the plan prints the slug); an export without an origin goes to
the one registered work tree with the same folder name that has no origin either, never into a clone that has one. Several clones for one export,
or several exported trees for one clone, are never guessed, whatever their origins say: the problem line names the slugs and asks for the map. With no clone it prints `no local clone found for NAME: clone it and enroll it (run claude-hr once
in it; with auto-enrollment off run claude-hr-ctl eng enroll --private --apply in it), then import again, or name the folder with
--engineering-map SLUG=PATH` and skips that tree while the rest of the import succeeds. A clone is found only when claude-hr enrolled it (or you
name it), because the registry is what is searched. With `--apply` it refuses a target that is not a git work tree; calls the private-enrollment
preparation (the exclude block, then git must confirm that `.claude/hr` and `.claude/hr-eng.toml` are ignored; it refuses when git cannot
confirm, or tracks files there) before it writes anything; refuses links and unsafe paths on every destination; never overwrites an existing
file, even with `--overwrite` (a differing file stays and the incoming copy goes to `<review folder>/incoming/engineering/<slug>/...`), and creates
a new file exclusively (a file that appeared after the plan is kept the same way), owner-only, so nothing is replaced by a race; never touches a
tracked file. `.claude/hr-eng.toml` of the archive is never written by an import, in any state (not over a file you edited, not over an unedited
stub, not when none exists; it holds the project's boundary: allowed providers, denied tools, GitHub repository, budgets): the incoming copy
always goes to the review folder (the plan marks a new one `new->review only`). The import prints a copy command (`cp`; on Windows `copy`) only when the
local file is missing or is the unedited enrollment stub, to run after you have read the file; for a file you edited it prints a compare
command (`diff INCOMING LOCAL`; on Windows `fc.exe "INCOMING" "LOCAL"`) and you merge by hand; for a folder, a link or a blocked path it prints
none. No command is printed for a path with any character outside printable ASCII (typographic quotes included) on any system, nor, on Windows,
for one with `$`, `%`, a backtick or a double quote: copy by hand from the review folder. The one exception to "never overwrites" is an
unedited enrollment stub other than that file (an empty `CURRENT.md`, the README files of handoff, lessons, plans and decisions, the plan
template): a new clone that
enrolled itself has them, and the incoming file replaces them as a compare-and-swap, checked again just before the replace; a file that changed
meanwhile is kept (`changed while importing: your file was kept`, the incoming copy goes to the review folder). The plan marks them `replaces a
stub`, and the result says `replaced a stub` or `kept your file`. After a restore do not run `eng handoff write` (the ledger has not seen the
restored `state.json`). The summary ends with **one line per clone that received plans** that says what comes first: *not enrolled* (no
`.claude/hr-eng.toml`: copy the reviewed file, or `claude-hr-ctl eng enroll --private --apply`, then `eng recover`), *only the enrollment stub*
(copy the reviewed file first, then `eng recover`), *your own file* (`eng recover` there now), or a boundary file that is a link, a folder, a
device or unreadable (never opened: inspect it by hand, then enrol, then recover). The line says "the command printed above" only when a copy
command was printed, otherwise "copy the reviewed file by hand from the review folder"; an archive with no boundary file for that clone gets
only the `eng recover` or `eng enroll --private --apply` step; a clone where one file failed is told the restore is partial. Run
`claude-hr-ctl eng recover` in the clone, then `claude-hr-ctl eng status` (a new session rebuilds the ledger from `state.json` by itself only
while the ledger has no work items at all). `eng handoff write` loads an empty ledger from `state.json` first and refuses (exit 2) when
`state.json` lists valid work IDs the ledger lacks: it says to run `eng recover` first, or, when the file cannot be read into the ledger (a
bad field, a newer schema), names the path and the reason and says to repair the file or upgrade claude-hr; deleting `state.json` is never the
remedy, it drops those work items too. A clone joins the registry through an import only when a file was written or
replaced there, or it was registered already. A refused work tree makes `import --apply` finish with exit 1 after the rest was applied; "no
local clone found" does not. An export from an older version (no `state/engineering`) imports as before; an importer older than 0.7.1 skips
`state/engineering/` without a word, so install 0.7.1 or newer on the new machine first. A malformed index, a slug that is not 12 lowercase
hex digits (or those, `-` and 4 to 8 hex digits), or a path that is absolute, has `..`, a drive letter or a backslash, names `.git`, or is not `.claude/hr-eng.toml` or below
`.claude/hr/` refuses the whole import before anything is written. Owner proposals in `lessons/proposals/` travel like any other private text:
that is transport, not review.

**What it never moves:** session transcripts (`*.jsonl`), `~/.claude/jobs`, credentials (`.credentials.json`, `hosts.yml`, `.ssh`, files named like `*.pem`, `*.key`,
`id_rsa*`, `.env*`, `*token*`, `*secret*`, `*credential*`), logs, caches, `node_modules`, `.git`, symlinks (never followed), binary files and files over
`migrate.max_file_kb`. A file that matches a secret pattern is withheld and listed in `MANIFEST.txt` by pattern name, never by value. The scanner knows common secret
shapes; it cannot know that a note contains something private, so read the dry-run summary.

**With the skill** (`claude-migrate`, from the `hr-core` plugin; manual only, it pre-approves no command, so each step is a normal permission prompt):
1. On the old machine create an empty PRIVATE repository on your own GitHub account, for example `gh repo create alice/claude-move --private`. Never a project repository and never a client's.
2. In Claude, name that repository when you start the skill: `/hr-core:claude-migrate alice/claude-move`. It runs the dry run, tells you what would be pushed and what was
   withheld, asks, and only then pushes.
3. On the new machine start the skill the same way (or use the commands below). It shows the plan and the commit the plan was made from, asks, applies exactly that commit (`--apply --expect-commit <the full 40-digit commit id the plan named>`: it refuses if the repository changed in between), and walks you through the next steps.
4. When the new machine works, delete the temporary repository yourself (`gh repo delete alice/claude-move`). The tool never deletes it.

**New machine without the skill** (the bootstrap): install claude-hr 0.5.0 or later (see the README), then
```
gh auth login                                          # git gets its credentials from gh; the token is never printed and never written to the repository
claude-hr-ctl migrate import alice/claude-move         # the plan: the commit it read, what would be restored, renamed, kept, and what is review-only. Changes nothing
claude-hr-ctl migrate import alice/claude-move --apply --expect-commit 3f9c2a1d4b7e86f05a2c9d1e7b3a4f60c8d5e2b1   # restore exactly the commit the plan named: copy the FULL 40-digit id from the plan (a prefix is refused)
claude-hr-ctl setup                                    # then: log in to claude, re-add MCP servers, reinstall plugins, clone the repositories listed in REPOS.md
```
`--expect-commit` matters because the plan and `--apply` each clone the repository: anyone who can push to it (a collaborator, a leaked token, a mistaken push) could change it between the two, and a plain `--apply` would then apply
something you did not read. With the flag, `--apply` refuses ("the repository changed since the plan you saw: run the plan again") when the repository is no longer at that commit. Only the whole id is accepted (40 hex digits, 64 in a sha256 repository, in either case, compared for equality): a prefix is refused, because anyone who can push to the repository could grind a commit whose id starts with the 7 digits you copied (28 bits: minutes on one CPU) and push it between the plan and the apply. It is optional (a brand-new machine whose repository nobody else can touch may skip it, and without
it `--apply` behaves as before, and prints the commit it applied); the skill always passes it.
The old machine, in the same terms:
```
claude-hr-ctl migrate export alice/claude-move --dry-run   # the summary only: nothing is cloned, pushed or written outside a temporary folder
claude-hr-ctl migrate export alice/claude-move             # asks "Push N files to alice/claude-move (private)? [y/N]" in a terminal; without one it refuses and says to pass --yes
claude-hr-ctl migrate export alice/claude-move --yes       # pushes without the question (the skill uses this only after you said yes)
```
Other flags: `export --allow-owner OWNER` (a second account or organisation that may own the repository; repeatable), `--include-file PATH` (repeatable) and `--no-engineering` (leave out the private plans);
`import --expect-commit FULL_SHA` (see above), `import --overwrite` (replace a file that differs, after saving the old one), `--map OLD=NEW` (repeatable) and `--engineering-map SLUG=PATH` (repeatable: the private plans with that slug go into the git work tree PATH when no registered clone has the same origin). `OWNER/NAME` may also be written as
`https://github.com/OWNER/NAME`, `https://github.com/OWNER/NAME.git` or `git@github.com:OWNER/NAME.git`; any other host or shape is refused.
Exit codes: 0 done, 1 failed, 2 refused (`migrate: <reason>` on stderr). A second export with nothing changed pushes nothing and says so.

**What export refuses** (checked in this order; nothing is pushed or written remotely):

1. the repository is not a plain GitHub `OWNER/NAME`;
2. `gh` is not logged in;
3. the owner is neither the logged-in account nor one of `--allow-owner` / `migrate.allowed_owners` (a repository in `migrate.deny_repos` is refused in every case);
4. GitHub does not say the repository is private (a public repository, or an answer without that field, refuses), or it is archived, a fork, or the account cannot push;
5. the repository is a remote of any git clone found under `migrate.repo_scan_roots` (this is what keeps a client repository from being chosen by mistake; the scan gives up after 25 seconds, says so, and refuses only when it found a match). The scan reads the clones' configuration files as text; `REPOS.md` then asks git read-only questions in each clone, with every transport and lazy fetching switched off, and does not run git at all in a clone whose own files name a path on a network share (it is listed as UNKNOWN). On Windows that includes a clone with any `include` / `includeIf` in its configuration, a `config.worktree`, a configuration line that ends in a backslash, a path spelled in pieces (`/""/host/share`), and alternates whose own repository has alternates;
6. the repository is not empty and was not made by claude-migrate (it holds no `claude-migrate.json` marker with `tool` = `claude-migrate`; a repository written by the older private backup tool is refused too);
7. no `--yes` and no terminal to ask on. An export over `migrate.max_total_mb` is refused as well.

**What import does.** It makes checks 1 to 3 and, from check 4, that the repository is private and not archived (a public repository is refused: private state in a public repository has already leaked), clones the repository shallowly
into a temporary folder under `~/.claude-hr/state/migrate/` (always deleted afterwards) and verifies it before it writes anything: the marker is present and `schema` is 1, every file
has the sha256 the marker records, the repository holds no file the marker does not list, and no path is a symlink, an absolute path, a drive letter, a device name, contains `..`,
a `.git` folder under any name (`.git`, the Windows short name `GIT~1`), a zero-width or other format character, leaves the target folders (a link or junction that leads into a `.git` folder counts) or is over the size cap;
two files whose names would be the same on a disk that ignores case or accents (`Foo.md` and `foo.md`) are refused on every system; and so is a repository that would turn a folder into a git directory under another name (a folder that would get a `HEAD` together with `objects`, `refs`, `config`, `commondir` or `config.worktree`, in any case: `skills/HEAD`, `skills/objects/x`, `skills/refs/x` and a `skills/config` with a `core.fsmonitor` would make `~/.claude/skills` a bare repository that runs that command the first time any git command is run there; `commondir` lets git take `objects`, `refs` and `config` from another folder, so `skills/HEAD` and `skills/commondir` naming `../agents/x` is enough). A repository written by the older private backup tool (no marker, but `state/MANIFEST.txt`, `RESTORE.md` and `state/claude/`) is accepted
with the line `legacy repo, contents not hash-verified`. Then it prints the plan (counts per category, every file it would restore with what is there now, the folder renames, conflicts, review-only files; files whose front matter names `allowed-tools`, `allowedTools`, `disallowedTools`, `permissionMode`, `mcpServers`, `mcp-servers` or `hooks` as a whole word anywhere (no colon needed), or `tools` as a key (plain, quoted, in a flow mapping, as an explicit `? key`, with comments before the colon, or behind an alias), are listed first and marked FLAGGED, and so is a file whose front matter is not closed by a line that is exactly `---` within its first 256 KB: the test is deliberately blunt and flags a file that only mentions one of these words; the commit the plan read is printed at its top, and the marker fields and MCP server names it shows contain no blank, so no sentence of the repository can be written with them) and, with `--apply`:
- restores `agents`, `commands`, `skills`, `rules`, `output-styles`, `hooks`, `plans` and `agent-memory` into `~/.claude/`, and `projects/<folder>/memory/**` into `~/.claude/projects/<folder>/memory/`;
- renames project folders when the home path differs: Claude Code names a project folder after the project path (every character that is not a letter or digit becomes `-`), so the old home
  path recorded in the marker (`/home/alice` becomes `-home-alice`) is replaced by the current one (`C:\Users\alice` is `C--Users-alice`). A project that moved somewhere else needs
  `--map /old/path=/new/path` (two absolute paths; the first matching rule wins; every rename is printed);
- **never applies** `settings.json`, `keybindings.json`, `CLAUDE.md`, the plugin lists, the sanitized `~/.claude.json`, claude-hr's own files, `INVENTORY.md` and `REPOS.md`: they are copied to
  `~/.claude-hr/state/migrate/<UTC time>/review/` with the reason, because claude-hr manages the settings and the CLAUDE.md block (`claude-hr-ctl setup` writes them) and the other files
  describe the old machine. For `.claude.json` it prints the MCP server names and the `claude mcp add` hint (their secrets were masked);
- keeps a file that already exists here with other content: the incoming copy goes to `.../<UTC time>/incoming/<path>` and is listed. With `--overwrite` the old file is first copied to
  `.../<UTC time>/replaced/<path>` (where a replaced symbolic link pointed goes to `.../<UTC time>/replaced-links/<path>`); a saved copy never replaces another one. A file with identical content is left alone ("unchanged"). Every write is atomic (a temporary file in the same folder, then a rename);
  on Linux and macOS a restored file is owner-only (mode 600, or 700 for a script that had the execute bit), whatever your umask, and so is every folder this tool creates for it (mode 700; a folder that already exists keeps its mode).
It never deletes anything on the new machine and never touches `~/.claude/settings.json` or `~/.claude.json`.

**Not moved, so do it by hand:** log in again (`claude`, `gh auth login`), re-add MCP servers and their secrets (`claude-hr-ctl setup` installs the plugins of the list; plugins you added yourself need `claude plugin ...`), clone the repositories listed in `REPOS.md` and
push or recreate the branches and stashes that exist only on the old machine, and set up credentials again. Conversation history stays on the old machine.

| `[migrate]` key | Default | Meaning |
|---|---|---|
| `migrate.allowed_owners` | `[]` | GitHub accounts besides the logged-in one that may own the temporary repository |
| `migrate.deny_repos` | `[]` | `"owner/name"` repositories that migrate refuses in every case (put client repositories here); clones found on this machine are refused anyway |
| `migrate.repo_scan_roots` | `["~"]` | where `export` looks for git clones, to refuse them as a target and to list them in `REPOS.md` |
| `migrate.repo_scan_depth` | 6 | folder levels searched below each root |
| `migrate.max_file_kb` | 5120 | a larger text file is skipped and listed |
| `migrate.max_total_mb` | 100 | a larger export is refused |
| `migrate.extra_files` | `[]` | more files to collect, relative to the home folder (each is scanned like the rest) |

**Limits.** The CI tests use a local bare repository as the remote, not GitHub: a live round trip through GitHub was not tested offline. What `git clone` downloads is bounded by its 10-minute timeout, not by a size (the file size limits are applied to the listing of the clone before any file is read into memory). `--expect-commit` protects against a change between the plan and the apply, not against a repository that was already bad when you read the plan. On Windows, a home folder that itself lies on a network share makes the search for git clones blind (it says how many folders it could not read), and a symbolic link to a network share is resolved by Windows before the check can refuse it. The hash check on import compares the files with the marker
stored in the same repository: it catches a damaged or partly edited repository, not someone who can write to the repository and rewrites the marker as well. A restored skill, agent, rule or hook is
text and scripts that Claude then follows or can run, so import only a repository you made yourself. See [SECURITY.md](SECURITY.md#moving-the-claude-text-state-migrate).
