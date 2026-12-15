# claude-hr

A managed Claude Code distribution. `claude-hr` is a drop-in replacement for `claude`: every flag and
subcommand passes straight through, but sessions run through a local [Headroom](https://github.com/headroomlabs-ai/headroom)
proxy, under a resource governor, with vetted plugins, a lean CLAUDE.md baseline, credential guards, and
scheduled, smoke-tested upgrades. One installer sets up a new VM; one command repairs or updates it.
Since 0.2.0 it also gives Claude a verified development loop that costs no tokens: changed files are formatted with the
formatter your repo already uses, the repo's own tests run before a turn can finish, and a failing check goes straight back to
Claude (see [The development loop](#the-development-loop)).

```
claude-hr                                        # interactive, same as `claude`
claude-hr agents --dangerously-skip-permissions  # background agents, routed + governed
claude-hr -p "summarize this repo" --output-format json
claude-hr-ctl doctor                             # health check, with the fix for anything wrong
```

## Install

Needs only `git` and `curl` (Linux/macOS/WSL) or `git` + PowerShell (Windows). The installer adds
[uv](https://docs.astral.sh/uv/) and Claude Code if they are missing, then runs `claude-hr-ctl setup`.
Tested on Windows 11 (PowerShell 5.1) and Ubuntu 22.04 (x86_64, systemd); macOS is covered by unit tests only.

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/timchrist49/claude-hr/main/install.sh | bash
```
```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/timchrist49/claude-hr/main/install.ps1 | iex
```

From a checkout instead (also how you test local changes; this installs a copy of the working tree, which cannot
self-update, so re-run the installer from a fresh checkout to upgrade it):

```bash
git clone https://github.com/timchrist49/claude-hr.git && cd claude-hr
./install.sh --local .
```
```powershell
git clone https://github.com/timchrist49/claude-hr.git; cd claude-hr
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Local .   # plain .\install.ps1 only works if your execution policy allows local scripts
```

Useful flags (bash spelling / PowerShell spelling):

- `--profile minimal|standard|process|audit|full|lean-output|engineering|complete` / `-Profile`: which plugins to install (default `standard`, see [Plugins](#what-it-does-about-each-concern); `engineering` adds the opt-in [engineering workflow](#engineering-workflow-opt-in); `complete` is the maintainer's own full setup, `engineering` plus the third-party Ponytail plugin, and not a recommendation for others). Saved to `~/.claude-hr/config.toml`, so later `setup` / `plugins sync` runs keep it.
- `--no-headroom-install` / `-NoHeadroomInstall`: skip the Headroom install for now. It is large: a download of about 0.5 GB on Windows and about 3.4 GB on Linux x86_64 (it pulls the CUDA build of PyTorch), which is about 2 GB and 6.7 GB on disk. Until you run `claude-hr-ctl setup` without the flag, `claude-hr-ctl doctor` reports `FAIL headroom: not installed` and `claude-hr` runs Claude directly. For a small install (download about 0.2 GB, about 0.8 GB on disk on Linux, without the ML-based features) set `CLAUDE_HR_HEADROOM__FOOTPRINT=lite` before running the installer; setup saves the choice to `~/.claude-hr/config.toml`, and machines under 8 GB RAM get it automatically.
- `--skip-schedule` / `-SkipSchedule`: do not register the scheduled jobs.
- `--shim` / `-Shim`: create a `claude` shim in `~/.claude-hr/bin`. Plain `claude` runs claude-hr only after you put that folder first on your PATH (e.g. `export PATH="$HOME/.claude-hr/bin:$PATH"` in your shell profile; on Windows, in front of your user `Path`). Undo with `claude-hr-ctl shim remove` and delete that PATH entry.
- `--dry-run` / `-DryRun`: previews only the `claude-hr-ctl setup` step (settings, CLAUDE.md, MCP servers, plugins, scheduled jobs). Everything around it still runs: uv and Claude Code are installed if missing, the claude-hr checkout is fetched and moved to the requested ref, the commands are always reinstalled from it, and `--shim` still creates the shim.
- `--no-modify-path` (bash only, or `CLAUDE_HR_NO_MODIFY_PATH=1`): do not add `~/.local/bin` to your shell startup files.
- `--ref vX.Y.Z` / `-Ref vX.Y.Z`: install a release instead of `main`. Self-updates only ever move forward, to the newest `vX.Y.Z` release tag.
- `--repo` / `-Repo` (or `CLAUDE_HR_REPO_URL`): install from a fork. Re-running the installer on a machine that already has claude-hr moves it to the requested ref of that repo (a fresh `origin/main` by default), so it doubles as a manual upgrade.

To pass flags through the one-liners:

```bash
curl -fsSL https://raw.githubusercontent.com/timchrist49/claude-hr/main/install.sh | bash -s -- --profile minimal --no-headroom-install
```
```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/timchrist49/claude-hr/main/install.ps1))) -Profile minimal -NoHeadroomInstall
```

**A blocked download (Windows):** if the PC cannot reach `astral.sh` the installer does not stop at `Unable to connect to the
remote server`. It installs uv from its GitHub release instead (the zip is checked against the release's SHA-256 file), then
with `winget`; Claude Code falls back to `winget` as well. When every route fails it lists what it tried and which hosts the
PC can reach, so a firewall or proxy rule is easy to name: the install talks to `astral.sh` / `releases.astral.sh` (uv),
`github.com` / `release-assets.githubusercontent.com` (the claude-hr source, the uv release, Python builds), `pypi.org` /
`files.pythonhosted.org` (packages), `claude.ai` (Claude Code) and, later, `huggingface.co` (Headroom's models). Install uv by
hand (`winget install --id astral-sh.uv -e`), open a new terminal and run the one-liner again if you prefer.

A program the installer has just installed is also started once (`--version`) before it counts. If Windows refuses to start it
(antivirus or application control: `Program 'claude.exe' failed to run: Access is denied`) the installer stops with that
reason, the program's path, **what the PC itself recorded about the file** (a Deny rule on it, security software that is
present, Defender / code-integrity / AppLocker events that name it) and the command that shows Windows' own message, so whoever
manages the PC knows which file to allow; running the one-liner again afterwards is quick. The reason is Windows' own in every
PowerShell: Windows PowerShell 5.1 says `Access is denied`, PowerShell 7 says `StandardOutputEncoding is only supported when
standard output is redirected` for the same refusal, so the installer asks Windows. After removing a product such as
ThreatLocker, restart Windows before you try again, it may keep blocking until then. A Claude Code installed through `winget`
is updated by `winget` (`winget upgrade Anthropic.ClaudeCode`), not by `claude-hr update`. You do not need an Administrator
window for any of this; a normal one is the better choice (git can refuse a folder that another token created).

**claude-hr's own commands are launcher programs** (`claude-hr.exe`, `claude-hr-ctl.exe`, `claude-hr-hook.exe`) that uv writes
when it installs the tool: new files, different on every PC, which a tool that only lets known programs run (ThreatLocker,
AppLocker, Defender's attack-surface rules, an endpoint product) may refuse while it lets Python run. Where that happens the
install does not stop: setup runs through the tool's Python (`python -I -m claude_hr.ctl setup`), and its `launchers` step moves
each refused launcher aside (`claude-hr.exe.refused`) and writes stand-ins next to it that start the same command through
Python: `claude-hr.cmd` for PowerShell and cmd.exe, and a shell script of the same name for Git Bash (where the hooks and
skills run). Every later `setup`, update and `claude-hr-ctl launchers ensure` looks again: a launcher that is allowed
meanwhile gets its name back, and a reinstall that writes a new refused launcher gets its stand-ins again. What this does **not**
give you: Headroom (`headroom.exe` comes from the same tool and is refused the same way, so it is not downloaded), the
end-of-turn gates of the `hr-gates` plugin (Claude Code starts `claude-hr-hook` there without a shell, and whether it can start a
`.cmd` that way was not verified: assume they do not run), and exact arguments in PowerShell and cmd.exe: a `.cmd` hands its arguments to cmd.exe, which acts on `& | < >` and `% ^ !` in them and
drops everything after a line break. So never pass text from an untrusted source to `claude-hr` that way (that includes a
permission rule that allows `claude-hr-ctl` for an agent: it reads PowerShell, cmd.exe reads it again); a script calls Python
directly (`<tool env>\Scripts\python.exe -I -m claude_hr.launcher ...`), and `claude-hr-ctl config set launchers.cmd false`
keeps only the Git Bash scripts. Plain `claude` never gets such a stand-in (`claude-hr-ctl shim install` refuses). The stand-ins
run claude-hr through Python, which that PC allows, in place of the launcher programs, which it refuses: if the refusal is a
policy of your organisation, ask whoever manages the PC before you rely on this, and have the programs allowed by file (both
folders are writable by your account) to get the real launchers back. `launchers.fallback = false` switches the whole thing off.
`claude-hr-ctl launchers` shows the state, `claude-hr-ctl doctor` warns while it is in use.

The repo is public, so the installers clone `https://github.com/timchrist49/claude-hr.git` anonymously and the scheduled
self-update needs no credentials. **Private fork:** set `CLAUDE_HR_REPO_URL` and export `CLAUDE_HR_GIT_TOKEN` (a fine-grained
PAT, *Contents: read-only*, that repo only) for the first clone. It is sent as a one-shot HTTP header and never written to
disk. For unattended self-updates of a private fork give the VM a read-only **deploy key** and use the SSH URL
(`git@github.com:you/claude-hr.git`), or run `gh auth login`.

### First run

Open a new terminal and run `claude-hr-ctl doctor`. If the shell says `command not found`, the tool directory is not on your
PATH yet: run `uv tool update-shell` (use `~/.local/bin/uv` if plain `uv` is not found) and open another terminal.

**Log in once.** Start `claude-hr` and use `/login` (subscription). On a headless VM run `claude setup-token` once and export
the result as `CLAUDE_CODE_OAUTH_TOKEN` from your secret manager. Until a credential exists, claude-hr deliberately starts
Claude *without* Headroom so the login can work (Linux and Windows; on macOS claude-hr cannot see the keychain and routes
immediately, so do the first `/login` with `claude-hr --hr-direct`); quit and run `claude-hr` again and the session is routed. The first routed
launch after a boot may wait up to ~1 minute while the proxy warms up (a scheduled job pre-starts it at login, so you
normally never see this).

On a headless Linux VM setup turns lingering on for your own user where the system allows it (`doctor` shows the `linger` line;
if it is refused run `sudo loginctl enable-linger $USER` once), otherwise the user-level scheduled jobs only run while
someone is logged in.

### Upgrading from 0.1.x

The daily update job moves claude-hr itself to the newest release. 0.2.0 changes defaults that an unattended update never applies on its own (it installs no plugins and passes no `-y`), so after the update run once:

```bash
claude-hr-ctl doctor                                          # lists what is stale, with the exact fix
claude-hr-ctl setup --only settings claude-md plugins         # adds hr-gates, the lean profile and the new permission rules; it only adds
```

0.2.1 also turns two Headroom features off by default (`headroom.memory`, `headroom.output_shaper`; see the changelog). They reach a Headroom proxy that is already running only after a restart, which `claude-hr-ctl doctor` reminds you of (`claude-hr-ctl headroom restart`, when no Claude session is running).

The 0.2.0 `standard` profile no longer includes Superpowers, feature-dev or code-simplifier; a machine that already has them keeps them. Uninstall them by name (`claude plugin uninstall superpowers`) to save their tokens, or keep them with `--profile process`. (`plugins sync --prune` removes *every* user-scope plugin outside the profile, including ones you added yourself.) The end-of-turn test gate needs no per-repository setup any more: the first time you start `claude-hr` in a git repository in a normal terminal it offers to turn the gate on (see [Automatic checks](#automatic-checks-the-test-gate)).

## What it does about each concern

| Concern | Mechanism | Where |
|---|---|---|
| **Token usage** | Headroom proxy in its cache-safe `coding` profile (compresses tool output, dedups, defers tool schemas; Headroom's memory and output shaper are off by default, see below); `ENABLE_TOOL_SEARCH` kept on behind the proxy; per-plugin always-on cost audit; native token ledger (`claude-hr-ctl usage`); status line with context %, cost, savings, 5-hour plan usage (plus the 7-day window from 80%, and the extra-usage dollars once it is full); `status` and `doctor` show the same plan meter | `headroom`, `plugins audit`, `usage` |
| **Quality** | No model, effort or thinking setting is written to `settings.json` or the launch environment (Headroom's output shaper, which only adds a "be brief" line to the system prompt and never touches model, effort or thinking, is off by default: `headroom.output_shaper = true` turns it on); the two exceptions are keys you fill in yourself, `claude.default_flags` and `tokens.subagent_model` (both empty by default). CLAUDE.md baseline is ~18 lines (the delegation line added about 60 tokens to what every session loads); linter enforces budgets, conflicts, dangling references, secrets, stale model scaffolding. Headroom never lossy-compresses file reads. `learn` suggestions are read-only until a human applies them. Subagents that don't need project instructions skip them | `claudemd lint`, `plugins/hr-core` |
| **Parallel agents** | `claude agents` / `--bg` routed through the shared proxy (the Claude daemon freezes the env of whoever starts it; claude-hr detects a daemon started without the proxy and restarts it when idle, otherwise warns). Session limit from RAM and cores (default cap 6; going over it only warns unless `resources.enforce_sessions = "block"`, low free RAM blocks interactive launches). Git-worktree helper and skill. Subagent/tool fan-out caps. Unattended runs wait out 429/529 instead of dying | launcher, `wt`, `daemon` |
| **VM/device resources** | Admission control (session count, free RAM). Linux: systemd cgroup scope per session (`MemoryMax/High`, tasks cap) and the same for Claude's own background spawns via `CLAUDE_CODE_PROCESS_WRAPPER` (all background sessions share one scope; its caps are raised automatically when the VM grows, a lower cap needs `claude-hr-ctl daemon restart`, and `doctor` / the monitor show its real usage and warn near the ceiling); needs a systemd user session with D-Bus (`apt install dbus-user-session` on minimal VMs and stock WSL), otherwise sessions run uncapped and `doctor` warns. Windows: Job Object memory cap + kill-on-exit for orphaned MCP servers. macOS: admission control only (CPU priority is lowered only if `resources.low_priority = true`). Disk janitor for what Claude's own sweep misses (`~/.claude/jobs` reached 22 GB here). Monitor with ntfy/webhook alerts | `resources`, `cleanup`, `monitor` |
| **Skills** | `claude-hr-ctl skills` (description size, missing descriptions, name mismatch, listing budget); few skills, and all but one are manual-only (`disable-model-invocation`: not in the skill listing, no always-on tokens; a test enforces it) | `skills` |
| **Code consistency, tests, security** | The end-of-turn gate of `hr-gates` (format changed files with the repo's own formatter, run the trusted fast checks, metadata-only audit trail), a read-only `audit`, scaffolding for CI / Dependabot / issue and PR templates, git-safety confirmations. See [The development loop](#the-development-loop) | `fmt`, `verify`, `audit`, `init-repo`, `trail` |
| **CLAUDE.md** | Managed block that imports `~/.claude/claude-hr/baseline.md`; your own content is never touched; 13 lint rules (`claude-hr-ctl claudemd lint`) | `claudemd` |
| **Plugins** | Declarative profiles applied idempotently (setup only adds; `--prune` also removes user-scope plugins outside the profile). `minimal` = `hr-core` only; `standard` (default, lean: about 160 always-on tokens for our own plugins, measured by `footprint`) = `hr-core` + `hr-gates` + claude-md-management, security-guidance, context7, headroom-snip; `process` = `standard` + superpowers + feature-dev (adds roughly 1.5-2k always-on tokens: only for that flow); `audit` = `standard` + claude-security (deep scans before a release); `full` = `process` + claude-security + skill-creator; `lean-output` = `standard` + the third-party Ponytail plugin (it changes how the model writes code, evaluate first); `engineering` = `standard` + `hr-engineering` (the opt-in [engineering workflow](#engineering-workflow-opt-in); about 400 always-on tokens for its eight roles, in no profile but `engineering` and `complete`; `footprint` reports about 990 because it also counts the up-to-600-token SessionStart brief that only an enrolled project pays); `complete` = `engineering` + Ponytail (the maintainer's own full setup: standard, the engineering workflow and the Ponytail behaviour layer, with the costs of both; choose it with `--profile complete` or `plugins.profile = "complete"`; Ponytail stays pinned at the last version before its in-process "band" mod, see [docs/ADDONS.md](docs/ADDONS.md)). `security-guidance`'s per-turn Opus review is switched off (`security.stop_review`); its regex layer and commit review stay on. Plugins come only from Anthropic's SHA-pinned catalog or this repo (the one exception is `headroom-snip` from Headroom's own marketplace; turn it off with `headroom.install_plugins = false`); project-scoped candidates (e.g. Vercel) are suggested, not installed globally; redundancy flags | `plugins` |
| **Models, effort and routing** | **You** choose the model and the effort of the main conversation (flags, `/model`, `/effort`, the `model` / `modelSettings` / `effortLevel` keys of your own `settings.json`, or `claude.default_flags`, see [Commands](#commands)); claude-hr never writes them. A sub-agent runs on the `model:` and `effort:` of its own definition (the only place claude-hr sets an effort, so that delegated roles do not all inherit your session's own effort, which with `ultracode` is `xhigh`: `security-reviewer`, `planner`, `plan-reviewer`, `reviewer` and `architect` at `high`, `requirements-analyst`, `builder` and `tester` at `medium`; the Haiku roles `explorer`, `log-triage` and `scout` set none, see [OPERATIONS.md](docs/OPERATIONS.md#who-chooses-the-model-and-the-effort)): deliberately minimal, 3 read-only subagents in `hr-core` (`explorer`, `log-triage` on Haiku; `security-reviewer` on Opus; all limited to the Read/Grep/Glob tools; the managed CLAUDE.md asks the main session to call `security-reviewer` before it finishes a change that touches authentication, untrusted paths, subprocesses, SQL, deserialization, secrets or crypto) and, only with the `engineering` or `complete` profile in an enrolled project, the eight roles of `hr-engineering` (`eng route` names the role that fits a kind of work, with no model call; it does not start anything). The 2 opt-in Workflows name no model or effort, so their agents run on your session's model; the managed CLAUDE.md has one line asking the session to name the cheapest model and effort that can do the job when it delegates. Routing is fixed roles plus that rule, not an automatic router. 8 skills of which 7 are manual-only (`hr-plan`, `hr-done`, `hr-gh`, `hr-audit`, `hr-status`, `hr-parallel-worktrees`, `claude-migrate`); no meta-router that picks models by itself (see [DESIGN.md](docs/DESIGN.md#10-routing) for why). Details: [OPERATIONS.md](docs/OPERATIONS.md#who-chooses-the-model-and-the-effort) | `plugins/hr-core` |
| **Credentials** | Deny rules for `.env`/ssh/cloud creds; a Bash guard hook that blocks printing secrets into the transcript; `creds doctor` (auth shadowing, plaintext stores) and `creds scan` (secrets already in transcripts, never printed); optional `op run` launch; repo PAT never stored; confirmations (not blocks) for `--no-verify` (also `git commit -n`, `--no-veri`, `git -c core.hooksPath=`), force-push of a protected branch, `reset --hard`, `clean -f`, and (0.5.1) the actions that leave the machine or are hard to undo: pushing a tag, any force-push, deleting a remote branch or tag, `git branch -D`, `git tag -d`, `gh release create\|delete`, `gh repo delete`, `migrate export\|import` and the worker pilot's `apply` / `rollback` in their common spellings (`python -m`, `uv run`, a program with a path), recognised only where a command starts, so a commit message that merely contains the words does not trigger them; `security.profile = "strict"` refuses these instead of asking (a command-text check, not a security boundary: see [SECURITY.md](docs/SECURITY.md)); a repository's own test commands run unattended only after you trust that file | `creds`, hook |
| **Updates** | **`claude-hr update`** (or `claude-hr-ctl update`; the daily job runs the same thing) updates everything in the setup: claude-hr itself, Claude Code, Headroom, user-scope plugins and their marketplaces, then re-applies the managed settings and CLAUDE.md block, restarts the Headroom proxy when it is idle and running old settings, and ends with a table of what changed and a health verdict (`--check` previews, `--only` picks components, `--no-restart` leaves the proxy alone; Claude Code's own updater is `claude-hr update --claude-only`). Never downgrades. Claude Code, Headroom and claude-hr itself wait while sessions run (plugin updates do not). Claude Code (native build only) and Headroom get a smoke test and an automatic rollback; Headroom also a 5-day cooldown on new releases (a fresh install takes the newest). claude-hr itself follows the newest `vX.Y.Z` tag with no cooldown, smoke test or rollback: its reinstall runs in the background after the update finishes (on Windows from a one-shot scheduled task) and logs to `~/.claude-hr/logs/self-update.log`; if it did not finish, `doctor` says so and the next update retries. After claude-hr itself was upgraded, the steps that need the new code (re-applying the managed settings and CLAUDE.md block, restarting a stale proxy, the health verdict) run right after the background reinstall finishes (never `--prune`, never a plugin install, never a Headroom install); `claude-hr-ctl status` shows the last result. Setup turns off Claude's own auto-updater, so if you installed Claude Code with npm/Homebrew/WinGet update it with that tool, or run `claude-hr-ctl config set claude.manage_updates false` and then `claude-hr-ctl setup --only settings` (the flag only reaches `settings.json` when setup runs) | `update` |

## The development loop

Built for one way of working: you plan with `opusplan` and run at Ultracode effort, and you want code that is consistent,
tested, verified and security-checked without paying tokens for the machinery. Everything in this table is deterministic:
it costs **no model tokens** unless something fails or you ask for a review. claude-hr never writes a model, effort or thinking setting, and nothing in the proxy changes them either (the optional output shaper only adds a "be brief" line to the system prompt and is off by default).

| Step | What happens | Cost |
|---|---|---|
| **Format** | At the end of each turn the files git reports as changed in the working tree (Claude's, and any uncommitted or untracked file of yours) are formatted with a formatter the repo already configures (ruff/black, prettier/biome, gofmt, rustfmt; never one it does not set up). A formatter that lives inside the repo (`.venv`, `node_modules/.bin`) and prettier (its configuration can load code) are used only for a repository you trusted (see below) or with `format.repo_tools = "always"`. A tracked file is rewritten only if its committed version was already clean, so you never get a whole-file drift diff. | none; one process per turn |
| **Verify** | The same hook runs the repo's trusted fast checks. A failure goes back to Claude as the reason it cannot stop yet, at most twice per unchanged working tree. Possibly weakened tests (removed asserts, new skip markers) are named in that message. A tree that did not change since the last green run is not checked again. | tokens only when a check fails |
| **Audit trail** | `claude-hr-ctl trail`: one metadata-only record for each turn on which the gate ran (a git repository, not plan mode or a subagent, working tree changed since the last pass): what ran, when, pass or fail. Never code or output. Kept 90 days. | none |
| **Plan, build, prove** | `/hr-core:hr-plan` (a plan file with a verify command per step, your approval, one step at a time), `/hr-core:hr-done` (evidence instead of "it works"), `/hr-core:hr-gh` (issue and PR recipes with the `gh` CLI, no MCP server). For independent steps the opt-in `hr-plan-execute` workflow runs them in parallel git worktrees and merges the passing ones one by one. | manual-only skills: nothing until you call them |
| **Review ladder** | `/hr-core:hr-audit`: the free `claude-hr-ctl audit` first, then the bundled `/code-review`, `/security-review` only for changes at a trust boundary, and the opt-in `hr-review-changes` workflow for a risky release. LLM reviews are advisory; the repo's checks and CI are the gate. | on request |

### Automatic checks (the test gate)

**What it is.** After each turn, claude-hr can run the project's own checks (its linter and its tests) and, if one of them
fails, hand the failure back to Claude to fix before the turn can end. It only uses checks the project already has (for
example `ruff check .` and `pytest -q`) and it costs no tokens unless something fails.

**What you see the first time.** The first time you start `claude-hr` in a git repository, in a normal terminal, after you
have already answered Claude Code's own "do you trust this folder?" question for it (so a freshly cloned repository is
offered nothing on its very first start), it asks once:

```
claude-hr can double-check Claude's work in this folder (optional; asked once per folder).
After each turn it would run this project's own checks and send any failure back to Claude to fix:
    1. ruff check .
    2. pytest -q
This also runs the project's own scripts and test code (package.json scripts, Makefile targets, conftest.py) and lets the end-of-turn formatter use tools and config from this folder (.venv, node_modules, prettier configuration).
Nothing runs unless you say yes now. If you do, they run once, here, to see which pass today.
These checks run code from this folder, so say no if you do not trust it.
Turn it on? [Y/n]
```

Enter means yes (keys you pressed before the question appeared are ignored, so a stray Enter cannot answer it). For a check
that goes through `npm run`, `make` or `just`, the script it will run is printed under it. claude-hr then runs each check once, while you watch, and keeps only the ones that pass today (a check that
already fails would only block Claude on a problem it did not cause; those are listed so you can fix them or add them
yourself). The list is saved as `.claude/hr-verify.toml` and kept out of `git status` through `.git/info/exclude` (local to
your clone, never committed by accident). If the folder's agent settings look risky (the same scan as `claude-hr-ctl audit`),
the findings are shown first and the default answer is No; so it is when a script shown on the screen looks like fetching or
sending data, decoding and running something, reading credentials or deleting your home (a short pattern list, not proof).

**How to say no.** Type `n` (or `no`, `nope`, `nah`, `no thanks`): you are not asked again for that folder. Pressing Enter on a
question whose default was No (the screen shows `[y/N]`) means "later": it asks again after a week. If no check passes yet (a
fresh clone before `npm install`, say) it asks again after three days, and after five minutes without an answer, after a day.
Ctrl-C, closing the terminal, `later`, `skip` and two unclear answers are "not now" and record nothing. To stop the question everywhere: `claude-hr-ctl config set verify.offer off`.

**How to undo it.** `claude-hr-ctl verify disable` turns the gate off for this folder and keeps the file;
`claude-hr-ctl verify enable` turns it on again; `claude-hr-ctl verify status` shows where the folder stands (on, off, or never
offered). To remove the file as well, delete `.claude/hr-verify.toml` (and its line in `.git/info/exclude`); a folder you turned
on and then removed the file from is not asked about again, `verify enable` turns it on again.

**What it never does.** It never asks in `claude -p`, `claude agents`, `claude mcp ...` or any other subcommand, inside a
Claude Code session, with piped input, a redirected stderr or without a terminal, and no flag or environment variable answers for you. A repository
that brings its own `.claude/hr-verify.toml` (a clone, a pull request) is shown in full, every command of both tiers, with No as
the default; editing the file later asks again. The gate runs the commands you saw and nothing else, but those commands run
the project's own scripts and tests as they are at that moment: a `git pull` that changes a `package.json` script, a Makefile
target or a `conftest.py` changes what runs after the next turn, without a new question.

### The manual way

`.claude/hr-verify.toml` is text from that repository (a clone, a PR, a dependency), so it never runs until you have trusted its
exact bytes. The offer above does this for you; to do it by hand:

```bash
claude-hr-ctl verify init --write   # propose checks from what the repo already declares (package.json scripts, pyproject, Cargo, go.mod, Makefile, CI); nothing runs
claude-hr-ctl verify status
claude-hr-ctl verify trust          # in a normal terminal, after reading the file; shows anything `audit` flags first
claude-hr-ctl verify run [--tier full]
```

Editing the file afterwards revokes the trust. There is no `--yes`: `verify trust` and `verify enable` refuse to run inside a Claude Code session
or without a terminal, the bash guard denies an agent that tries it anyway, and `verify run` will not run an untrusted recipe
for an agent. Checks run without a shell, with a scrubbed environment (credential-looking names, cloud/CI/agent prefixes such as `ANTHROPIC_` and `AWS_`, `SSH_AUTH_SOCK` are dropped), a time limit, and the whole process tree is ended on a timeout and when a check exits leaving children running.
`verify trust` shows every check of both tiers in full with terminal and bidi characters escaped, prints the file's SHA-256 and trusts exactly the bytes it showed. A repo without a recipe is simply not gated; formatting still happens.

The rest of the toolbox, all read-only or dry-run by default: `claude-hr-ctl audit` (hooks, MCP servers and skills that run or
fetch code, hidden Unicode and prompt-injection text in CLAUDE.md and READMEs, GitHub workflow risks, masked secrets; `--tools` also
runs gitleaks, pip-audit, npm audit and osv-scanner when installed), `claude-hr-ctl init-repo` (issue forms with an agent-task form,
PR template, CODEOWNERS, Dependabot, `docs/plans` and `docs/decisions`, `REVIEW.md`, `.editorconfig`, `.gitattributes`, a hardened CI skeleton; never overwrites; `--only` picks groups, e.g. leave out `editor` to keep your line endings),
`claude-hr-ctl footprint` (what each plugin costs in always-on context, including what `claude plugin details` does not count),
`claude-hr-ctl fmt`.

Switches: `CLAUDE_HR_GATES=off` in the environment (or `gates.enabled = false`) disables the hook, `format.enabled`,
`verify.gate`, `gates.trail` switch single steps, `verify.offer = "off"` stops the one-time question at launch, `security.profile = "strict"` makes the git confirmations refusals. Everything fails
open: a missing tool, an error or running out of the overall time budget exits quietly and never blocks `claude`. A trusted check that fails, or exceeds its own `timeout_s`, is a failed check and does block (at most `verify.gate_max_blocks` times for the same tree); a check's `timeout_s` is capped by `verify.gate_timeout_s` and by what is left of the hook's 150 s budget, and a check cut short by that shared budget is inconclusive: it never blocks and you get a one-line notice.

## Engineering workflow (opt-in)

For substantial work (several deliverables, interruptions, more than one clone or machine) there is an opt-in workflow that answers
five questions from the repository itself: what was asked, what is still missing, what actually passed, what changed during an
interruption, and what the next session should do. Nothing here is on by default; the contract is
[ENGINEERING.md](docs/ENGINEERING.md) and the decision record is [0001](docs/decisions/0001-engineering-workflow-architecture.md).

- **Turn it on.** `claude-hr-ctl setup --profile engineering` adds the `hr-engineering` plugin (eight roles, nine manual skills,
  nine hooks), and in a project `claude-hr-ctl eng enroll` shows what would change (a dry run). `--apply` writes
  `.claude/hr-eng.toml`, a marked block of at most four lines in `CLAUDE.md` or `AGENTS.md` and the plan template; it never
  overwrites a file and never fills `[github] repo`, so nothing talks to GitHub until a person names the repository.
- **What it keeps.** The plan with the owner's original deliverables and stable requirement IDs (`docs/plans/`), a generated handoff
  (`docs/handoff/CURRENT.md` and `state.json`: no transcript, no secrets, no absolute paths) that a fresh clone recovers from, and a
  local ledger of work items, checks and interruptions (never shared). After an urgent hotfix the next session is told the original
  objective, what the hotfix changed, which earlier result is no longer valid and the exact next command.
- **"Finished" needs the build.** A green unit test cannot hide a broken archive: the recipe (`.claude/hr-verify.toml`, trusted by
  hash as before) may mark checks as `build`, `package` or `smoke`, say what they `produce` and what they `need`, and what a smoke
  test must print (`expect_stdout`); `eng work finish` refuses while one of them failed, never ran here, or is stale because the
  code changed since. Evidence from another clone is shown but never counted.
- **Cost.** In a project that is not enrolled, a hook is one small shell and prints nothing (about 0.1 s on Windows). In an enrolled
  project each prompt and each stop starts Python, and a session start adds at most about 600 tokens (measured on one Windows 11 PC, median of five runs with a warm byte-code cache: a prompt with nothing to say 0.2 s; session end 0.4 s; delegation gate or observe 0.7 s; stop with a claim and blockers 1.1 s; a checkpoint (interrupt, compaction, typed priority switch) 0.9 to 1.2 s; session start 1.3 s, up to about 2.5 s with a cold cache. Python itself starts in 0.06 s here; the rest is git and the tree fingerprint. Not measured on Linux or macOS). Measure the always-on part with `claude-hr-ctl footprint`.
- **Off switches.** Delete `.claude/hr-eng.toml` (the hooks go quiet), `claude plugin disable hr-engineering@claude-hr`, or set
  `CLAUDE_HR_ENGINEERING__NUDGE=0`, `CLAUDE_HR_ENGINEERING__STOP_BLOCK=0` or `CLAUDE_HR_ENGINEERING__INJECT_CHARS=800`.
- **Worker pilot.** A versioned, checksummed package with preview, apply, health check and rollback commands for one worker at a
  time: see [OPERATIONS.md](docs/OPERATIONS.md#the-worker-pilot-package).
- **Not proven offline.** Real Claude Code hook delivery, a live GitHub round trip, the token and latency comparison with the old
  setup, Fable entitlement and the routed OmniRoute worker (OmniRoute stays Planned: this workflow never sets a provider or edits a
  launcher). See [ENGINEERING.md](docs/ENGINEERING.md) section 11.

## Moving to a new machine (`migrate`, 0.5.0)

`claude-hr-ctl migrate` moves the Claude **text** state of one machine to another through a temporary **private** GitHub repository that you
create and name: `export` writes it into the repository, `import` restores it on the new machine. In Claude the same thing is the manual-only
skill `claude-migrate` (`/hr-core:claude-migrate OWNER/NAME`); without the skill, on the new machine: install claude-hr, `gh auth login`, then
`claude-hr-ctl migrate import OWNER/NAME` (the plan, which names the commit it read; changes nothing) and the same with `--apply --expect-commit FULL_SHA` (the full 40-digit commit id the plan named, never a prefix: `--apply` then refuses if the repository is no longer at that commit).

- **Moved:** memory (`CLAUDE.md`, the auto-memory of every project, `agent-memory`), your own agents, commands, skills, rules, output styles, hooks and plans, claude-hr's config,
  and an inventory of the old machine and of its git clones. Settings, keybindings, `CLAUDE.md`, the plugin lists and the sanitized MCP list are copied to a review folder and **not applied**
  (claude-hr manages them: `claude-hr-ctl setup` writes them on the new machine).
- **Not moved:** session transcripts, background jobs, logins and credentials, logs, and any file that matches a secret pattern (withheld and listed by pattern name).
- **Refuses** to push to a repository that is public, a fork, archived, owned by another account, not empty, or the remote of any git clone on the machine (so never a client repository).
  It shows a summary first (`export --dry-run`) and asks before pushing. Delete the temporary repository yourself afterwards; the tool never does.
- **Limits:** the scanner knows common secret shapes only; the tests use a local repository, not GitHub. Details and limits: [OPERATIONS.md](docs/OPERATIONS.md#moving-the-claude-text-state-with-migrate)
  and [SECURITY.md](docs/SECURITY.md#moving-the-claude-text-state-migrate).

## Commands

`claude-hr [--hr-*] <anything claude accepts>` — claude-hr-only switches are stripped before Claude sees them:
`--hr-direct` (skip Headroom), `--hr-wrap` (use `headroom wrap claude`), `--hr-force` (ignore session/RAM
limit), `--hr-no-limits`, `--hr-dry-run` (print the plan and exit), `--hr-verbose`, `--hr-wait N`. Also `CLAUDE_HR_DIRECT=1`.
They change routing and limits only, not the managed settings or plugins. `claude-hr ctl ...` is the same as `claude-hr-ctl ...`.

**Default flags (`claude.default_flags`).** A list of Claude Code flags that `claude-hr` puts in front of what you type, so you do not type them every time.
It is empty until you set it, for example to start every session at `xhigh` effort with Ultracode on (`--effort ultracode`, Claude Code 2.1.203 or later):

```
claude-hr-ctl config set claude.default_flags "['--effort','ultracode']"
claude-hr-ctl config get claude.default_flags      # must print ["--effort", "ultracode"]
claude-hr --hr-dry-run                             # prints the command line that would be started; nothing runs
claude-hr-ctl config set claude.default_flags '[]' # back to none
```

- **Where they apply:** an interactive session (`claude-hr`, `claude-hr "prompt"`, `--resume` ...) and a headless run (`claude-hr -p ...`, also through the `claude` shim when you installed it). The flags come first and what you type comes after them.
  They are **not** added to `claude-hr update`, `claude-hr-ctl ...`, Claude's own subcommands and `--version` / `--help`, `claude-hr agents`, `--bg`, or to a `claude` that a hook or plugin command starts inside a running claude-hr session.
- **Headless runs pay too.** A script or job that calls `claude-hr -p` gets the same flags. With `--effort ultracode` Claude plans a multi-agent workflow for every substantial task, which can cost a lot more than a plain run: if you want it only in sessions you type, start those with `claude-hr --effort ultracode` instead of setting the default.
- **Quoting.** Use the spelling above (TOML single quotes inside double quotes): it works unchanged in bash, Windows PowerShell 5.1 and PowerShell 7. Windows PowerShell 5.1 removes the double quotes from `'["--effort","ultracode"]'`, which stores a plain string instead of a list and breaks the launch; `config get` shows that as a quoted string instead of a list.
- **`config set` rewrites `~/.claude-hr/config.toml` from its parsed content: the comments you wrote in that file are lost** (the first line it writes says so). Edit the file by hand (`claude-hr-ctl config path`) if you want to keep them.

| `claude-hr-ctl …` | |
|---|---|
| `setup [--only\|--skip headroom settings claude-md mcp plugins schedule] [--profile minimal\|standard\|process\|audit\|full\|lean-output\|engineering\|complete] [--dry-run] [--force] [--prune] [--no-headroom-install]` | install/repair everything; idempotent; keeps your own settings (`--force` overwrites keys you changed; `--prune` also uninstalls user-scope plugins outside the profile; `--profile` is saved) |
| `doctor [--deep] [--json]` / `status` | health with fixes / dashboard |
| `headroom start\|stop\|restart\|status\|logs\|bench\|upgrade` | the shared proxy (`bench` is the smoke test that every Headroom upgrade must pass, run on its own: PASS or FAIL, the stage it reached, the reason, and whether the lossless or the token-saving rule applied; `upgrade` is a plain reinstall of the newest release without cooldown or rollback: prefer `update --only headroom`) |
| `plugins sync\|audit\|update\|suggest\|list` , `skills` | plugin and skill management |
| `claudemd lint\|learn` | CLAUDE.md hygiene / read-only learned-pattern suggestions |
| `usage [--days N] [--by day\|model\|project] [--no-subagents]` | local token ledger (cache hit rate included) for main sessions AND subagent/workflow transcripts, with an estimated list-price cost, a main-vs-subagent split and a note when subagents dominate (they are often most of the volume); fast mode is priced at 2x on Opus |
| `update [--check] [--only claude headroom plugins self]` | staged upgrades |
| `schedule install\|remove\|status`, `monitor tick\|show` | scheduled jobs / health snapshot |
| `cleanup [--apply]` | reclaim `~/.claude` scratch, MCP logs, oversized daemon log |
| `creds doctor\|scan` | credential hygiene (auth shadowing, plaintext secrets in settings, in top-level AND project-scoped MCP servers of `~/.claude.json`, and in project `.mcp.json` files), secrets in transcripts (main sessions first) |
| `wt new <name> [--base ref]\|list\|rm <name> [--force] [--delete-branch]` | git worktrees for parallel agents (`.claude/worktrees/<name>` on branch `hr/<name>`; `rm` keeps the branch; `--delete-branch` deletes it only if it is fully merged, otherwise it is kept and the command says so) |
| `workflows list\|install` | copies the opt-in Workflows `hr-review-changes` (parallel review + adversarial verification, typically 10-40 agents and up to about 85 with the defaults; `votes` and `maxPerDimension` raise it) and `hr-plan-execute` (independent plan steps in parallel worktrees, up to ~25 agents, `dryRun` first) into a project's `.claude/workflows/`; they only run when you ask Claude to |
| `fmt [paths] [--changed] [--check]` | no arguments: which formatter this repo configures. With paths or `--changed`: format them (`--check` only reports and exits 1 if something needs formatting) |
| `verify enable\|disable\|status` | the end-of-turn test gate for this folder: `enable` runs the discovered checks once, keeps the ones that pass, asks you, writes `.claude/hr-verify.toml` and trusts it (the same thing the launcher offers once per folder; a person in a terminal only, no `--yes`); `disable` turns it off and stops the offer; `status` shows where the folder stands |
| `verify init [--write] [--force]\|trust\|untrust\|run [--tier fast\|full]` | the manual way: propose the recipe `.claude/hr-verify.toml` from what the repo declares, trust its exact bytes (a person in a terminal only), revoke, run it |
| `audit [path] [--json] [--strict] [--tools]` | read-only, zero-token audit of a repository (agent-config attack surface, hidden Unicode, workflow lint, masked secrets); exit 0 when it ran, 1 with `--strict` on any high or medium finding (an incomplete scan or an unreadable agent file counts), 2 when it could not run |
| `init-repo [path] [--apply] [--only github,docs,editor,dependabot,codeowners,review,ci,eng]` | scaffold the files an agent workflow relies on, at the top level of a git work tree (a plain folder, a bare repository or a subdirectory gets a warning and exit 2 / only the groups that make sense there); a dry run unless `--apply`, creates only files that do not exist, skips the CI skeleton when another workflow already runs tests, never touches git or the network; the `eng` group is opt-in and is never part of a default run |
| `eng enroll\|status\|resume\|recover\|work\|check\|plan\|handoff\|tidy\|sync\|ci\|review\|route\|model\|bind\|lesson\|doctor\|pilot …` | the opt-in [engineering workflow](#engineering-workflow-opt-in). `claude-hr-ctl eng --help` and `eng <group> --help` list the exact forms ([ENGINEERING.md](docs/ENGINEERING.md) section 9); every verb takes `--json`; exit 0 done, 1 blocked (the blockers are printed), 2 refused; read-only verbs create no file |
| `migrate export OWNER/NAME [--dry-run] [--yes] [--allow-owner OWNER] [--include-file PATH]` | copy the Claude text state of this machine into a private GitHub repository you name (a summary first; `--dry-run` stops there; asks before pushing unless `--yes`). See [Moving to a new machine](#moving-to-a-new-machine-migrate-050) |
| `migrate import OWNER/NAME [--apply] [--expect-commit FULL_SHA] [--overwrite] [--map OLD=NEW] [--allow-owner OWNER]` | restore it on the new machine: a plan only until `--apply` (the plan prints the commit it read; `--expect-commit FULL_SHA`, the whole 40-digit id, makes `--apply` refuse if the repository is no longer at that commit); a differing file is kept unless `--overwrite`; settings and `CLAUDE.md` are never applied (review folder) |
| `footprint [--probe] [--strict]` | estimated always-on tokens per enabled plugin and the hidden costs; `--probe` measures one real turn (spends tokens) |
| `trail [--tail N] [--prune]` | the metadata-only audit trail of the end-of-turn gate |
| `daemon status\|restart` | status: is the Claude background service routed through Headroom? restart: stops the service (without checking for running background sessions); the next `claude-hr agents` / `--bg` starts a new one routed through Headroom |
| `shim install\|remove` | create/remove a `claude` shim in `~/.claude-hr/bin` so plain `claude` runs claude-hr. It does not edit PATH: put that folder first on PATH yourself (the command prints the line). On Windows the shim is a real `claude.exe` copy: a `.cmd` file would mangle shell metacharacters and newlines in prompts |
| `config show\|get <key>\|set <key> <value>\|path` | layered config (defaults < `/etc/claude-hr/config.toml` (Windows `%ProgramData%\claude-hr\config.toml`) < `~/.claude-hr/config.toml` < `CLAUDE_HR_<SECTION>__<KEY>` env, e.g. `CLAUDE_HR_HEADROOM__PORT=9000`). `set` rewrites your `config.toml` without its comments, and there is no `unset`: set the key back to its default (`headroom.version '""'`, `claude.default_flags '[]'`) or delete its line in the file (`config path`) |
| `uninstall [--purge]` | see [Uninstall](#uninstall) |

## What setup changes (reversible; settings.json and CLAUDE.md are backed up first)

`~/.claude/settings.json` gets a managed baseline merged in (ownership-tracked: your values are never overwritten,
keys you deleted stay deleted, `uninstall` restores originals; a copy is saved to `~/.claude-hr/backups/settings/` before every change).
`~/.claude/CLAUDE.md` gets one marked import block (copy in `backups/claude-md/`) that imports `~/.claude/claude-hr/baseline.md`.
User-scope MCP servers `headroom` and `serena` are registered once (no per-launch cost). Plugins per profile (not backed up;
`uninstall` removes only `hr-core` and `hr-gates`). Scheduled jobs: `warm` (login), `monitor` (15 min), `update` (daily 03:17), `maintain` (weekly).
State, logs, backups and the checkout live in `~/.claude-hr/` (owner-only on Linux/macOS); the `claude-hr` and `headroom-ai`
programs live in uv's tool directory; the scheduled jobs live in your OS scheduler (Linux: `~/.config/systemd/user/claude-hr-*`).
It does **not** put `ANTHROPIC_BASE_URL` in your settings: routing is per launch, so a dead proxy can never break plain `claude`.

Plain `claude` is not stock after setup: it still reads the managed `settings.json` (deny rules, status line, Claude's own
auto-updater off), the CLAUDE.md block, the plugins and the MCP servers. Only the Headroom routing is skipped. To remove all of
that, run `claude-hr-ctl uninstall`.

## Uninstall

```bash
claude-hr-ctl uninstall --purge   # scheduled jobs, managed settings keys, CLAUDE.md block, headroom/serena MCP entries, hr-core and hr-gates plugins + their marketplace, the claude shim file; stops the proxy; --purge also uninstalls Headroom and deletes ~/.claude-hr
uv tool uninstall claude-hr       # the claude-hr / claude-hr-ctl / claude-hr-hook commands themselves
```

Left in place on purpose: the other profile plugins (remove with `claude plugin uninstall <name>`), the
`claude-plugins-official` and `headroom-marketplace` marketplaces, Claude Code and uv, the `~/.local/bin` PATH line that
`install.sh` may have added to your shell startup files (it is uv's standard line, shared with other uv tools; delete it yourself
if you want it gone), any PATH line you added for the shim, and Headroom's downloaded models in the Hugging Face cache
(`~/.cache/huggingface`).

## Known limits (read these)

- **Savings are workload-dependent and often modest.** The only end-to-end figure measured here is 2.5% on a one-word prompt;
  the larger effects come from big repetitive tool output (see [DESIGN.md](docs/DESIGN.md)). Behind any proxy Claude Code turns
  tool search off (174k vs 36k input tokens for a bare prompt with a 200-tool plugin); claude-hr keeps it on, so that is a
  regression avoided, not a saving versus plain `claude`. Measure with `claude-hr-ctl usage` and `headroom savings`; don't
  judge by "tokens saved".
- Behind any custom base URL Claude Code disables **Remote Control (`/rc`)**; use `--hr-direct` for those sessions.
- The proxy holds ~1.2 GB RAM and a cold start is 40–70 s. Machines under 8 GB RAM get a lite install automatically.
- Windows: no Bash sandbox (Claude limitation), no per-agent cgroup equivalent for `claude agents` workers (the
  process-wrapper variable is ignored on Windows).
- Headroom's CCR store keeps plaintext copies of compressed tool output in `~/.claude-hr/headroom` (owner-only on
  Linux/macOS). Treat it like your transcripts. Releases before 0.1.3 registered the `headroom` MCP tool without that
  workspace, so it also wrote `ccr_store.db` and `session_stats.jsonl` to `~/.headroom` (Headroom's default workspace, which also
  holds `memory.db` and your Headroom config if you use Headroom on its own): delete those two files, or the whole folder only if
  you never used Headroom outside claude-hr, then run `claude-hr-ctl setup` to re-register the tool.
- The end-of-turn gate is best-effort: a hook can be disabled (`disableAllHooks`), and it runs while Claude Code waits (on a turn that changed something: up to
  `format.timeout_s` 30 s plus `verify.gate_timeout_s` 120 s plus git overhead, held under one overall budget of 150 s inside the hook's
  170 s timeout). CI is the authoritative gate; `init-repo` scaffolds one.
  The hook calls `claude-hr-hook` by name, so it must be on PATH (`doctor` warns when it is not).
- Pattern checks are not proof: the bash guard, `audit` and the trust-refusal checks catch the common cases and raise the
  cost of the rest (a determined agent can allocate a pty or obfuscate a command). They sit on top of Claude Code's own
  permission prompts; see [SECURITY.md](docs/SECURITY.md).
- [Headroom Desktop](docs/ADDONS.md) (a separate paid tray app) and claude-hr cannot both route Claude: it writes
  `ANTHROPIC_BASE_URL` into `settings.json`, which overrides claude-hr's per-launch routing. `doctor` warns when it sees it.
- `CLAUDE_CODE_PROCESS_WRAPPER`/cgroup caps were verified on WSL2 Ubuntu 22.04 (systemd 249) with `dbus-user-session`
  installed, not on macOS. Without that package the caps are silently skipped (timers still work); `doctor` says so.

## Extending it for your team

- **A team skill or subagent**: fork this repo and install your machines from the fork (`CLAUDE_HR_REPO_URL=<your fork> ./install.sh`,
  or `-Repo <url>` on Windows; machines installed with `--local` never self-update). Add `plugins/hr-core/skills/<name>/SKILL.md`
  (or `agents/<name>.md`), bump the version in all four places together (`src/claude_hr/__init__.py`, `pyproject.toml`, `plugins/hr-core/.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`),
  then push a tag named `vX.Y.Z` in the fork (`git tag vX.Y.Z && git push --tags`). Machines installed from the fork pick it up on
  their next `claude-hr-ctl update`. Keep `description` short and specific (at most 300 characters, no ALWAYS/MUST/CRITICAL) and mark every new skill
  `disable-model-invocation: true` (unless you also add its name to `MODEL_INVOKED_SKILLS` in `tests/test_repo_hygiene.py`). Before tagging run `uv run --with pytest pytest -q tests/test_repo_hygiene.py`
  (every skill and agent needs `name` and `description`; versions must agree) and `claude plugin validate plugins/hr-core`
  (validates `plugin.json` only; `claude-hr-ctl skills` audits installed skills, not the checkout).
- **A third-party plugin**: if it is in Anthropic's SHA-pinned catalog, add `<name>@claude-plugins-official` to a profile in
  `src/claude_hr/data/plugins.toml`. For anything else, vendor it into this repo's `.claude-plugin/marketplace.json` with
  `source: {source: url, url: …, sha: <40 chars>}` (a test enforces the full SHA) **and** add `<name>@claude-hr` to a profile in
  `plugins.toml`: being in the marketplace alone installs nothing. The daily `update` only refreshes plugins that are already
  installed, so after the release lands (a self-update) run `claude-hr-ctl plugins sync` (or `setup`) on each machine to install
  the new one; `claude-hr-ctl doctor` lists machines that are missing it.
- **Fleet-wide settings**: `/etc/claude-hr/config.toml` (Windows `%ProgramData%\claude-hr\config.toml`); any key in
  `defaults.toml` can be overridden. See which plugins are worth their tokens with `claude-hr-ctl plugins audit` (uses real
  invocation counts from transcripts) and `claude-hr-ctl usage --tools`.

## Documentation

[DESIGN.md](docs/DESIGN.md) architecture, decisions and evidence · [OPERATIONS.md](docs/OPERATIONS.md) day-2 runbook ·
[SECURITY.md](docs/SECURITY.md) credential model · [ADDONS.md](docs/ADDONS.md) what was included, optional, or rejected ·
[ENGINEERING.md](docs/ENGINEERING.md) the opt-in engineering workflow (contract, commands, pilot package) and its
[decision record](docs/decisions/0001-engineering-workflow-architecture.md).

## Develop

```bash
uv run --with pytest pytest -q            # unit tests
uv run --with ruff ruff check src
uv run --with ruff ruff format --check .   # the repo formats itself with the formatter it configures
# fresh-VM install test in a container (needs Docker; downloads Headroom, takes minutes; never run the script directly on your own machine)
docker build -f tests/docker/Dockerfile.linux -t claude-hr-linux-test tests/docker
docker run --rm -v "$PWD:/src:ro" -e SRC_DIR=/src claude-hr-linux-test bash /src/tests/docker/run-linux-e2e.sh
```
```powershell
# Windows: sandboxed full install + 45 checks in %TEMP%\esb3 (~3-5 min; about 0.5 GB download, 2 GB on disk). Needs a logged-in `claude`: makes ONE tiny real
# `claude -p` call. Never writes to your real ~/.claude or ~/.claude-hr.
powershell -NoProfile -ExecutionPolicy Bypass -File tests\windows\verify-windows.ps1
# Windows self-update (builds a throwaway git origin with 3 releases, no Headroom download, ~3 min)
powershell -NoProfile -ExecutionPolicy Bypass -File tests\windows\verify-windows-selfupdate.ps1
```

## License

[MIT](LICENSE). Third-party components that claude-hr installs or configures (Claude Code, Headroom, Serena and the plugins listed in
[ADDONS.md](docs/ADDONS.md)) are separate works under their own licenses; nothing here changes those terms.
