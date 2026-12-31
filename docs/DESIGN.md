# Design and decisions

Everything here was either measured on a real machine (Windows 11 + WSL2 Ubuntu 22.04, Claude Code 2.1.300,
Headroom 0.41.0) or taken from a cited source. Where neither holds, it says so.

## Shape of the system

```
                 claude-hr  (python, stdlib only, ~0.15-0.25 s overhead on Windows)
 you ──────────────►  1. classify the command (session | headless | agents | --bg | passthrough)
                      2. admission control: session count + free RAM        (resources.py)
                      3. proxy healthy?  yes ─► env: ANTHROPIC_BASE_URL, ENABLE_TOOL_SEARCH, project headers
                                         no  ─► start it (wait ≤90 s) ─► else FAIL OPEN to plain claude
                      4. exec claude  (POSIX: exec, inside a cgroup scope; Windows: Job Object parent)
                              │
                              ▼                      ┌──────────────────────────────────────────────┐
                           claude ──ANTHROPIC_BASE_URL──►  Headroom proxy  (one, shared, persistent)  │──► api.anthropic.com
                              │                      └──────────────────────────────────────────────┘
                              └─ MCP: headroom (compress/retrieve/stats); serena opt-in (registered once by setup)

 scheduled (systemd timer | launchd | Task Scheduler | cron):
   warm (login) · monitor (15 min) · update (daily) · maintain (weekly)
```

State: everything claude-hr owns is under `~/.claude-hr/` (`repo/`, `state/`, `logs/`, `backups/`, `bin/`, `headroom/`).
Claude's own files are touched only through the ownership-tracked merge (settings), one marked import block
(CLAUDE.md) and the `claude mcp` / `claude plugin` CLIs (never by editing `~/.claude.json`).

## Decisions

### 1. One persistent proxy, not `headroom wrap` per session
`headroom wrap claude` re-registers MCP servers on every start: **5.9 s** to launch `claude --version` through it
(measured), versus ~0.15-0.3 s for the claude-hr launcher (Windows; Python start-up alone is 0.11 s). Its proxy also dies with the session. The proxy itself needs
**40–70 s** to start (imports, model prefetch, embedder warm-up) and holds **~1.2 GB** RSS, so it has to be started
early (login job) and shared. `--hr-wrap` keeps the upstream behaviour available; it is also the only mode where
Headroom's per-project `--code-graph` watcher works, because that flag indexes the proxy's working directory.

### 2. Routing is per launch; `ANTHROPIC_BASE_URL` is never written to settings
A global base URL makes every `claude` depend on the proxy being up. claude-hr sets it in the child environment only,
after a health check, and fails open (`headroom.fail_open`) with a visible warning. The doctor flags a stale global
URL as FAIL.

### 3. `claude agents` / `--bg`: the daemon freezes the environment of its first client
Verified: with no daemon running, `ANTHROPIC_BASE_URL=… claude --bg …` started the daemon, and the worker's requests
appeared at the proxy. The daemon is transient (exits when its last client disconnects) and does not take the
environment of later clients. So claude-hr (a) always starts agent view/`--bg` with the routed environment and (b) detects a
daemon started by something else (by comparing the daemon's starter PID against a ring of PIDs it launched) and, per
`agents.foreign_daemon`, restarts it when idle or warns when it has running sessions. The documented alternative
(gateway URL in `settings.json` `env`) was rejected for the fail-open reason above.

### 4. Tool search must stay on behind a proxy
Claude Code loads every MCP tool schema eagerly when `ANTHROPIC_BASE_URL` is non-first-party. Measured on this machine
(Vercel plugin: 200+ MCP tools): a one-word prompt was **174k input tokens** without `ENABLE_TOOL_SEARCH`, **36k** with it.
The launcher sets it (Headroom's wrapper does the same, issue #746).

### 5. Headroom stays in its default `cache` mode / `coding` profile
Third-party measurements (500-session replay; 25-task benchmark) found `token` mode reduced prompt tokens but raised the
uncached share ~4× (123 vs 14 cache busts) with no cost benefit. `coding` also never lossy-compresses file reads,
which protects answer quality. Expect modest end-to-end savings on interactive coding (measured here: 2.5% on a
trivial prompt; the larger effects come from big repetitive tool output, and tool-schema deferral is a regression avoided
rather than a saving: behind a non-first-party base URL Claude Code turns tool search off, 174k vs 36k input tokens for a bare
prompt with a 200-tool plugin, and claude-hr keeps it on). Judge by
`claude-hr-ctl usage` (cache hit %) and measured spend, not "tokens saved". `headroom.output_holdout = 0.1` makes the
output-savings figure measured instead of estimated.

### 6. Settings: ownership-tracked three-way merge
Leaf-level merge of a baseline into `settings.json` with a record of what was applied and what was there before:
re-runs are no-ops; a baseline change replaces only values claude-hr itself wrote; keys the user edited or deleted are left
alone; `uninstall` restores originals. Lists (permission rules) are additive sets. Tested in `test_settings_merge.py`.
Nothing that changes model behaviour is in the baseline (no model, effort, thinking-token or output-length overrides),
and `disableBypassPermissionsMode` is only set under `security.profile = "strict"` because `--dangerously-skip-permissions`
is an intended workflow here.

### 7. Telemetry flags: only the safe one by default
`DISABLE_ERROR_REPORTING=1` is set. `DISABLE_TELEMETRY` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` also stop
feature-flag fetching (removing `/skill-doctor`, plugin sync and other flagged features), so they are behind
`claude.privacy = "strict"`.

### 8. Plugins
Third-party plugins come only from Anthropic's catalog (external entries are pinned to a 40-character SHA; Anthropic's own follow its main branch), or
from this repo (the single exception is `headroom-snip` from Headroom's own marketplace, installed when
`headroom.install_plugins` is true, which is no longer the default since 0.7.1). `plugins sync` treats a plugin as installed if the same *name* is installed from any marketplace (no
duplicate skills) and never removes anything without `--prune`. Since 0.7.0 there is one list (nine plugins since 0.7.2) and no profile
(`hr-core`, `hr-gates`, `claude-md-management`, `security-guidance`, `context7`, `headroom-snip`, `hr-engineering`, `hr-return`, the pinned
`ponytail`): 0.2.0 to 0.6.0 had eight profiles (`minimal` to `complete`) that differed by a few plugins each; the owner replaced them
with one list in 0.7.0, which `doctor` compares the machine with and the update job can converge to. Measured always-on cost with `claude plugin details` (0.1.x, with Superpowers): ≈ **1.3k tokens**/session
(superpowers 703, hr-core 269, feature-dev 194, claude-md-management 116), plus about 0.8-1k tokens of Superpowers' SessionStart
injection that `plugin details` does not count. 0.2.0 dropped Superpowers and feature-dev from the default (`claude-hr-ctl
footprint`: our own two plugins about 160 tokens), and 0.7.0 stopped installing them, claude-security and skill-creator at all: a
machine that has them keeps them, anyone can add them with `claude plugin install`, and the cost of what the list does hold is in
ADDONS (`hr-engineering` about 400 tokens for its roles, Ponytail about 1.6k). The daily update adds a plugin of the list that is
missing (SECURITY.md, "Third-party plugin code"); because that is unattended code installation, it is limited to what `setup` could
install without `-y` and without adding a marketplace, and a plugin that needs a decision is reported as pending.
The Vercel plugin (35 skills, 200+ MCP tools) is *suggested per project*, not installed globally. Headroom's own
`headroom` hooks plugin is **not** installed: it spawns a Python process on every Bash/PowerShell tool call to
ensure a `headroom init` deployment that claude-hr already manages. `headroom-snip` (live savings band) is, when asked for.

### 9. CLAUDE.md
Anthropic documents that longer files and conflicting rules reduce adherence, the files are re-sent every session and
by every subagent that doesn't set `omitClaudeMd`, and imports do not reduce cost. One study found LLM-generated
context files *lowered* task success slightly while raising cost >20%. Hence: an 17-line baseline, a linter with
measurable thresholds (size, always-loaded budget, emphasis words, derivable content, dangling imports/paths,
contradictions, stale model references, secrets), and `headroom learn` output is a read-only weekly report that a human
applies. The user's own CLAUDE.md content is never edited; claude-hr owns one marked block that imports `claude-hr/baseline.md`.

### 10. Routing
Anthropic's current guidance for Claude 5 models is that heavy routing scaffolding, "ALWAYS use skill X", and
verification-subagent instructions over-trigger and cost more. So: no meta-router skill, no routing table in CLAUDE.md.
`hr-core` ships three read-only subagents with an explicit model and `omitClaudeMd` where appropriate (the model/tool
difference is the reason they exist), one skill per genuinely repeated workflow (8 skills, 7 of them manual-only so they cost nothing until called), and relies on skill/agent
`description` fields for selection. Measure with `claude plugin eval` if you add more.

### 11. Resource governor
- *Admission*: `min((RAM − 4 GB) / 3 GB, cores / 2, 6)` sessions. Exceeding it only warns (`resources.enforce_sessions = "block"` to refuse); below 2 GB free RAM interactive/agent launches are refused, headless runs only warn. A `claude` replacement must never make `claude -p` batches fail with a resource error by default. Anthropic's own advice is 3–5 parallel sessions; memory and rate limits bind before CPU.
- *Hard caps*: Linux `systemd-run --user --scope` (MemoryMax = clamp(40% RAM, 6–16 GB), MemoryHigh = 80% of that, swap off, TasksMax). The launcher probes that the user bus works and falls back to uncapped rather than failing to start Claude (found by the WSL test). `CLAUDE_CODE_PROCESS_WRAPPER` applies the same to the agent-view daemon and its sessions (Linux; the variable is ignored on Windows); they all share ONE scope (the wrapper does not nest: a spawn already inside `claude-hr-*.scope` runs as it is), sized for up to four sessions. The scope outlives the wrapper script and the machine's size, so the monitor re-writes a stale wrapper and raises (never lowers: a lower cap needs a daemon restart) the running scope's caps, and `doctor` reads the scope's real numbers from cgroup v2 (`cgroups.py`). Per-session scopes were considered and not built: a scope created from inside another is a sibling, not a child, so it escapes the shared cap and the total becomes sessions x per-session cap unchecked, unless a parent slice is added too. Windows: Job Object with a memory cap and kill-on-close so orphaned MCP/dev-server children die; not applied to `agents`/`--bg` (the daemon must outlive the launcher).
- *Not* used: `NODE_OPTIONS=--max-old-space-size` (Claude Code is a native binary; a reported leak ignored it).
- *Disk*: Claude's `cleanupPeriodDays` does not cover `jobs/<id>/tmp`, `mcp-logs-*` or `daemon.log`; `cleanup` and the weekly job do, and never touch a running session's job dir.

### 12. Updates
`DISABLE_AUTOUPDATER=1` (not `DISABLE_UPDATES`, which also blocks `claude install` that the staged updater needs) plus a
daily job. Rules: never downgrade; Claude Code, Headroom and claude-hr itself defer while sessions run (plugin updates do
not); 5-day cooldown on Headroom releases (it ships ~weekly with breaking changes); smoke-test (`/v1/compress` must answer
on a synthetic payload and, unless the proxy runs `--lossless`, save tokens; the proxy must report the version under test; Claude must report the new version and list plugins) and roll back on failure, for Claude
Code and Headroom only. claude-hr itself follows the newest `vX.Y.Z` tag with no cooldown, smoke test or rollback (manual
rollback: docs/OPERATIONS.md). Its reinstall replaces the tool environment the updater runs from, so `update` only queues
it and starts it as the very last act: on Windows from a one-shot Task Scheduler task (uv's `claude-hr-ctl.exe` trampoline
kills any child process we spawn when it exits), on Linux as a transient systemd user unit (the timer's oneshot service
would kill leftovers, hence also `KillMode=process`), on macOS with `AbandonProcessGroup`. The checkout moves before the
reinstall runs, so a failed or killed reinstall is detected by comparing the installed version with the checkout's and
retried by the next update; `doctor` warns about it. Claude release channels are read from
`downloads.claude.ai/claude-code-releases/{stable,latest}`.

### 13. The development loop (0.2.0)
Plan: `docs/plans/2026-10-16-dev-workflow.md`; evidence and rejected options: `docs/ADDONS.md`.
- *One hook, once per turn.* Formatting and checks run in a single `Stop` hook (`hr-gates`), not per edit: a hook spawns a
  Python process (0.11-0.16 s on Windows), so per-tool-call hooks multiply that by hundreds of calls. A per-turn gate sees the
  finished change, which is also what a test run needs. The hook adds no context unless a trusted check failed.
- *Deterministic gates are authoritative, LLM review is advisory.* Hooks are best-effort (a user can disable them), so CI is the
  gate and `init-repo` scaffolds it. No model-judged Stop hooks (they add a model call every turn; `/goal` already covers
  per-task completion), no unattended LLM routines (deferred: they need a stored credential and share the subscription window).
- *Repo-aware, never imposing.* The formatter and the checks come from what the repository already declares. `bun fmt` merged
  2026-10-12 and is canary-only, it does not cover Python, Go or Rust; ruff/prettier/gofmt/rustfmt do.
- *Trust by hash.* A recipe is repository text. The gate runs it only after a person approved its exact bytes, and the approval
  path is hardened against an agent approving itself (SECURITY.md): no `--yes`, `verify run` of an untrusted recipe needs a
  person, the trust command is refused in every spelling the guard recognises (`claude-hr-ctl`, `claude-hr ctl`, `python -m
  claude_hr.ctl`, the trust record file), and each of these has a test.
- *Failure modes.* Every path exits 0 on error. The fingerprint of the working tree plus the recipe's trust state decides
  whether an idle `Stop` does any work; a blocked or errored tree is never remembered, so a fix is verified for real.
- *Parallel work.* Independent plan steps run in worktrees (`hr-plan-execute`, up to 8 at once, merged one by one with the
  checks run before each merge commit); steps that touch the same files are forced sequential.

### 14. The one-time offer of the test gate (0.2.1)
Problem: the gate was safe but nobody had it. Turning it on meant `verify init --write`, reading a TOML file and `verify trust` in
a separate terminal, in every repository; the people it helps most never got that far. Decision: make it effectively default-on
without changing what protects the user, by moving the *question* (not the approval) to the one moment a person is
provably there: starting an interactive session in a normal terminal.
- *The model of trust is untouched.* The recipe is still repository text; running it is still approval of its exact bytes by hash;
  an agent still cannot approve it. The launcher asks only when `human.not_a_person()` says a person is at a terminal (the same
  refusal as `verify trust`: not in a Claude Code shell, not without a terminal on both ends), never in `-p`, `agents`, a
  subcommand, a nested launch or `--hr-dry-run`, and no flag or variable answers for the person.
- *Only after Claude Code's own trust.* A freshly cloned repository must not be asked "run its checks every turn" before its owner has
  vouched for it once, so the launcher offers only when Claude Code's state file (`~/.claude.json`) records
  `hasTrustDialogAccepted` for the repository's top folder (a trusted parent or launch subfolder does not count: Claude Code
  inherits parent trust silently, which is the case to exclude). `verify enable` works anywhere.
- *The answer has to be a person's.* Pending console input is discarded right before the question (a habitual Enter typed during the
  start-up cannot answer it), the wait ends after five minutes as "not now" (asked again after a day), and two unclear answers are "not now" too: only an
  explicit yes or no is ever recorded. On Windows a real console is required (`NUL` is not a person).
- *What the person approves is what runs.* The offer shows the discovered commands in plain words, and for a check that goes
  through a task runner (`npm run`, `make`, `just`) the script it will run; `yes` runs each once while they
  watch, keeps only those that pass today (a gate that blocks Claude on a failure that predates it wastes tokens and trust),
  writes exactly those through the no-symlink writer, hashes the bytes it wrote and trusts that hash. A recipe that ships with
  the repository gets the old full screen (both tiers, escaped, audit preflight, SHA-256) and the default answer No.
- *Honest limit.* The approval is the hash of the recipe, not of the files its commands run: a pulled change to a `package.json` script,
  a Makefile target or a `conftest.py` runs after the next turn without a new question. Re-asking on every manifest change would
  make the gate unusable (the gate exists to run the tests Claude just edited), so the screen says it and SECURITY.md lists it.
- *Default answer follows risk.* Enter is Yes only when the audit preflight (read-only, bounded) finds nothing high or medium and
  no shown script text matches a short list of obviously dangerous shapes (fetch or send data, decode and run, credential files,
  `rm -rf` of `/` or `~`, non-local URLs), or No with the findings printed. EOF and Ctrl-C are "not now" and record nothing; an explicit `n` is remembered per folder in
  `state/verify-offer.json` (a record of an answer, never an approval) and `verify enable|disable` move it either way.
- *Costs nothing when nothing is due.* The launcher imports `gate_offer` only for a plain interactive session; "trusted", "declined" and
  "nothing in this folder to propose from" are decided with a handful of `stat`s and one SHA-256, without importing `verify` or
  `audit` and without a subprocess (about 3 ms, measured), by mirroring three constants of `verify.py` that a test keeps in step.
  A folder that has project files but nothing discovery can propose pays for `verify.discover` once: the empty answer is
  remembered with the newest modification time of the files that decide it, and asked again only when one of them changes.
  A probe that edits tracked files while it runs is left out of the recipe (a gate that rewrites files cannot run every turn).
- *Rejected:* an environment variable or flag that auto-answers (it would be the agent's lever too); asking from the Stop hook
  (no terminal there, and the person cannot answer a hook); a modal at first-ever `claude-hr` run (the answer is per folder);
  committing the generated file (it is the user's local choice, so it is kept out of `git status` through `.git/info/exclude`
  instead of the repository's `.gitignore`).

### 15. The engineering workflow (0.4.0; one setup and private enrollment since 0.7.0)
Contract: [ENGINEERING.md](ENGINEERING.md); decision record: [0001](decisions/0001-engineering-workflow-architecture.md); plan:
`docs/plans/2026-12-12-v9-engineering-workflow.md`. Problem: a green unit test hid a broken archive, a second clone could not
recover the first clone's goal, and nothing tied the request, the plan, the evidence and the handoff together.
- *Git is the shared memory; the ledger is local.* A sanitized `docs/handoff/state.json` and the plan travel with the repository,
  reviewed like code; the SQLite ledger under the git common directory holds execution detail for one clone and is rebuilt from
  the handoff on a fresh clone. Evidence imported that way is marked `imported` and never counts: it has to be run again here.
- *Evidence is bound to content, not to a commit.* The fingerprint hashes path, mode and blob of the work tree (ignoring the
  handoff, plans and lessons folders), so committing tested work keeps it current and any edit of a tested source makes it stale.
  A check also goes stale when its criterion text, the trusted recipe or the artifact it produced changes.
- *"Finished" needs the build.* The recipe's `kind`, `produces`, `paths`, `needs` and `expect_stdout` keys let the project say what
  a build and a smoke test of the produced file are; a root work item cannot finish while one of them failed, never ran or
  is stale. A hotfix child finishes on its own checks and the parent's finish later gates the combined tree.
- *Fail open, in a shell that costs nothing when not enrolled.* Hooks are `sh -c` commands that look for `.claude/hr-eng.toml`
  first and end in `|| exit 0`, never `exec`: an older `claude-hr-hook` that does not know `eng` returns 2, which Claude Code treats
  as a block. Only `Stop` can block a turn, once per tree state, and only with the exact blockers (the `PreToolUse` delegation gate denies a single `Agent` call that the policy forbids, with its reason).
- *Authority stays outside the model.* Model pins are evidence, never settings; Fable that is not available or not authorized
  gives a blocked route or an approved fallback, never a quiet substitute; a lesson that asks for a recipe, hook or permission
  change is guidance plus a proposal for its owner; GitHub is touched only for the repository named in `[github] repo`, which
  enrollment leaves empty. Since 0.7.1 an approval counts only when it was observed (a reviewer dispatch, or a stated
  `--independent-evidence`) or carries its own record (a lesson's promotion record), every Agent or Task call is bounded and not only the
  plugin's roles, and `eng bind check` prints what is enforced and what is advice (decision
  [0006](decisions/0006-enforced-versus-advisory.md)).
- *Rejected:* auto-binding to `origin` (a clone of a fork would write to the wrong repository), letting an approved lesson edit a
  skill, hook or recipe (a learned procedure cannot certify its own change), a service for shared state (Git is the only store
  a second machine is certain to share), and putting the workflow in the standard profile (its hooks start Python per prompt;
  0.7.0 reversed this, see below).
- *0.7.0: part of the one setup, enrolled privately.* The plugin is in the one list, and the first session in a git work tree creates
  an untracked `.claude/hr/` and `.claude/hr-eng.toml`, both listed in that clone's own `info/exclude`, so nothing reaches a client's
  repository (ENGINEERING.md section 1.1). The cost the 0.4.0 decision wanted to avoid is kept small: a folder that is not a git work
  tree still costs only the shell check, and a git work tree costs one Python start to enroll or to decline it. The price of private
  enrollment is that the plans exist on one machine only (no recovery by a fresh clone, no backup; since 0.7.1 `migrate export` carries them
  when a person runs it, decision [0005](decisions/0005-private-mode-keeps-plans-local.md)); the
  tracked enrollment stays for repositories whose plans belong in Git.
- *Honest limits:* the offline suite proves the logic and the artifacts, not real Claude Code hook delivery, a live GitHub round
  trip, the token and latency cost against the old setup, Fable entitlement, or the routed OmniRoute worker (ENGINEERING.md
  section 11).

## Failure modes

| Failure | Behaviour |
|---|---|
| Proxy down / cold | Launch waits ≤90 s, then runs plain `claude` with a warning (`fail_open`); monitor restarts the proxy (≤1×/10 min) |
| Proxy crashes on start, or its port is held by another program | Detected immediately (process exit / port-busy), not after 90 s; the next 10 minutes of launches skip the wait entirely (negative cache). `stop()` only ever signals processes whose command line is Headroom, so a dev server on the port is never killed |
| State files locked / corrupt (parallel launches, half-written JSON) | All launch-time bookkeeping is best-effort and retried; a failure never blocks or aborts the `claude` start |
| Update while sessions run (incl. `agents` workers) | Deferred. On Windows replacing the tool env under a running launcher breaks it, so claude-hr's own update and the installers refuse too |
| Headroom not installed | Warning, direct launch |
| Broken `config.toml` | Launcher ignores it with a warning; `claude-hr-ctl` reports the TOML error |
| No user D-Bus (minimal Linux/WSL) | Uncapped launch; doctor/e2e print how to enable caps |
| Daemon started without the route | Restarted if idle, loud warning otherwise |
| Update smoke test fails | Previous version reinstalled, logged to `logs/update.jsonl` |
| claude-hr itself uninstalled | Plain `claude` unaffected (no global base URL); `hr-core` hook commands exit 0 if `claude-hr-hook` is missing; the `hr-gates` Stop hook (exec form, no shell) shows a non-blocking notice each turn until `claude-hr-ctl uninstall` removes the plugin |
| The launcher's gate offer fails, hangs on a hostile repository, is interrupted (Ctrl-C) or hits EOF | Claude starts as before, nothing is recorded or approved; every file it reads from the repository is a size-bounded regular file, the preflight and the checks have time limits, and nothing is written outside `.claude/hr-verify.toml` and `.git/info/exclude` |
| Formatter missing, slow or failing; check times out or cannot start; state file unwritable; any bug in the gate | The turn ends normally; the reason is in `trail` / `logs/crash.log`. Running out of the overall time budget, or a check that cannot start, never blocks; a check that exceeds its own `timeout_s` is a failed check and does block (capped by `verify.gate_max_blocks`) |

## Decisions confirmed with the owner (2026-10-15)
MIT license (switched from all-rights-reserved when the repo went public); default plugin profile `standard` including Superpowers (since replaced: 0.7.0 has one setup and no profiles); `claude.privacy = standard` (error reporting off, telemetry left on so flag-gated features work); two saved Workflows, `hr-review-changes` and `hr-plan-execute`, installed per project on request and never run automatically (both validated offline by stubbed drivers, not by spawning agents). 2026-10-16, owner delegated all decisions for 0.2.0 ("I trust your judgement"): lean `standard` profile (Superpowers and feature-dev to `process`), `hr-gates`, manual-only workflow skills, trusted verify recipes, per-turn security review off.

## Not verified
macOS end to end (launchd plists and BSD tools are unit-tested only); Windows `statusLine` shell behaviour in an
interactive TUI (command uses forward slashes and an absolute path); whether Anthropic's Claude 5.x models change
`claude plugin eval` results for the bundled agents; Serena RAM per session.
