# claude-hr worker pilot package (v9, engineering workflow)

This package installs one exact commit of claude-hr on a worker, with a snapshot to roll back to. `pilot.py` is standard
library only and needs no claude-hr: run it with the system Python (`python3` on Linux and macOS, `py -3` or `python` on
Windows), never with the Python of claude-hr's own tool environment, which the installer replaces.

## The digest comes out of band

The person who built the package sends its sha256 by a channel other than the package (a chat message, a ticket, the
release notes). `preview` and `apply` refuse to run without `--sha256`, and they never read the `.sha256` file that sits next
to the package: anyone who can swap the package can swap that file too. `pilot.py` itself comes out of the package, so check
the digest with the operating system BEFORE you unpack anything, and only then unpack: a swapped package would otherwise
bring its own `pilot.py` that accepts any digest.

```text
Linux     echo "<digest>  claude-hr-worker-v9-pilot-N.tar.gz" | sha256sum -c -        must print: ...tar.gz: OK
macOS     echo "<digest>  claude-hr-worker-v9-pilot-N.tar.gz" | shasum -a 256 -c -    must print: ...tar.gz: OK
Windows   (Get-FileHash -Algorithm SHA256 .\claude-hr-worker-v9-pilot-N.tar.gz).Hash.ToLower() -eq '<digest>'    must print: True
```

If it does not match, stop and ask for the package again. `pilot.py` then checks the same digest again on the exact bytes it
extracts, so a package changed between your check and the install is still refused.

## Commands

Close every `claude-hr` session first: on Windows the installer refuses while one runs (replacing the tool environment under a running
launcher breaks it), and `apply` then restores the snapshot and exits 1. Unpack the package into a new empty folder (it is only read
afterwards; on Windows use `C:\Windows\System32\tar.exe`, not the `tar` of Git for Windows, which reads `C:` of a drive path as a host name),
then, from the unpacked package folder:

```text
python3 -I pilot.py preview ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>    changes nothing
python3 -I pilot.py apply   ../claude-hr-worker-v9-pilot-N.tar.gz --sha256 <digest>
python3 -I pilot.py health                                                              exit 1 when any item fails
python3 -I pilot.py rollback                                                            the newest snapshot back
```

Every command takes `--json`. Exit codes: 0 done, 1 failed (an apply that restored the snapshot, an unhealthy install, a
rollback that did not finish), 2 refused (`pilot: <code>: <reason>`), 99 only when a crash is injected for a test.

The builder runs, on a clean commit of the claude-hr repository:

```text
python3 -I src/claude_hr/eng/pilot.py build . --out dist --number N
```

Building the same commit twice gives the same digest.

## What apply changes

* It takes a lock (`~/.claude-hr/pilot/lock`) and writes a journal (`~/.claude-hr/pilot/journal.json`) before each step:
  verified, extracted, snapshot, installing, health, done.
* It checks the digest and the manifest of every file, and extracts with no trust in the archive (no absolute path, no `..`,
  no links or devices, size and count limits).
* It takes a snapshot in `~/.claude-hr/pilot/snapshots/<n>/`: the whole `~/.claude-hr/repo` folder including its `.git`, a copy
  of `config.toml`, the `uv tool list` text, the installed version and the hash of the `claudehr-omni`
  launcher. The tool folders themselves are not copied: rollback reinstalls the tool from the snapshot of the repo folder.
* It runs the normal installer from the package: `install.sh --local <source>` (Linux, macOS) or
  `install.ps1 -Local <source>` (Windows). There is one setup, "complete": the installer's `claude-hr-ctl setup` converges the plugins. `apply --profile X` and `rollback --profile-only` are still accepted by older command lines and print `note: --profile is ignored; claude-hr has one setup since 0.7.0`; `apply` ignores the value, and `rollback --profile-only` does nothing at all (see Rollback). The installer replaces `~/.claude-hr/repo` by a copy
  without `.git`, so this worker no longer follows release tags and stays on this digest until the next pilot or a normal
  install.
* It runs `health`. If the installer or the health check fails, the snapshot is restored automatically and apply exits 1
  saying so.
* A second apply of the digest that is already installed does nothing ("already installed").
* An apply or rollback that was interrupted (power loss, a closed window) is finished or undone by the next apply or rollback,
  so the worker is never left half installed.

## What it leaves alone

`pilot.py` itself never writes `config.toml`, Claude Code's settings, memory or projects, and never runs or changes the
`claudehr-omni` launcher: it only hashes it, and `health` fails if the hash changed since the snapshot. The installer it runs
does what `claude-hr-ctl setup` always does, so `preview` lists under "apply re-applies" the managed `settings.json` keys, the
CLAUDE.md block and the plugins of the Claude config folder, Headroom, the scheduled jobs (your own values stay) and `config.toml`
(setup rewrites it, and the comments in it are lost, only when a lite Headroom footprint is chosen and not saved in it yet). A
rollback does not undo any of these. `config.toml` is copied into the snapshot and never restored.

## Health

`health` checks, among other things, `routing`: against the newest snapshot (taken before the apply) the names, never the values, of the
`settings.json` env keys that hold BASE_URL, GATEWAY, OMNI or PROXY, the hashes of `omni` files (other than the `claudehr-omni`
launcher, which has its own item) in a few fixed folders only (the uv tool bin folder, `~/.local/bin`, `~/.claude-hr/bin` and the user
systemd unit folders, never the rest of `PATH`; a file counts as gone or new only in a folder both runs looked in), and the names of
user unit files with proxy or omni in them (a unit file is never read); and `installed copy`: every source file of this package must be present, unchanged and a
regular file in `~/.claude-hr/repo` (a worker installed by an older package has no recorded list and passes with a note). A routing
change you make on purpose after an apply turns `routing` red until the next apply; the item names what changed. `apply` over an
installed copy that was edited since the last apply exits 2 (`installed-modified`), names the changed files and changes nothing;
`apply ... --force-replace` goes on (the snapshot keeps your edit), and `preview` lists the edited files.

## Rollback

`rollback` restores the newest snapshot: the repo folder with its `.git`, the previous tool reinstalled from it
(`uv tool install --force --reinstall ~/.claude-hr/repo`). A rollback is code only: it leaves the plugins alone. `rollback --profile-only` (the old command that only removed the engineering plugin) is a no-op: it prints `nothing to do: --profile-only is ignored since 0.7.0`, takes no lock, touches no snapshot or journal and exits 0, so it can never roll the code back. Snapshots and
interrupted journals written by 0.4 to 0.6 (which record a plugin profile) are still read and the profile part is ignored.
Without a snapshot it refuses; repeating it is safe. A successful rollback ends with `left as it is (rollback restores the code only)`:
the managed settings and CLAUDE.md block, the plugins the newer setup added (by name, when the snapshot recorded them), the Headroom
version and the scheduled jobs. A later `claude-hr-ctl setup` or the update job applies the settings, the block and the plugins again. It
prints the commands that undo them by hand: `claude plugin uninstall NAME --scope user`, `claude-hr-ctl headroom install --version
VERSION` and `claude-hr-ctl schedule remove`; or, to remove everything claude-hr set up on this machine, `claude-hr-ctl uninstall` (the
managed settings keys, the CLAUDE.md block, the MCP entry, the claude-hr plugins and the jobs; it stops Headroom, and your own settings stay).

Caveat: claude-hr older than 0.4.0 refuses a `.claude/hr-verify.toml` that uses the recipe keys `kind`, `produces`, `paths`,
`needs` or `expect_stdout` (it fails closed). After a rollback to such a version, remove those keys from the recipe of each
project that uses them (the trust hash changes with the file, so trust it again). Project files are reverted with Git, on their
own; the pilot only changes the claude-hr install.

## Contents

`PILOT.md` (this file), `pilot.py`, `BUILD.json` (commit, branch, version, commit date), `MANIFEST.sha256` (the sha256 of every
other file) and `source/` (the committed files of the build commit, read from Git's object store, so nothing local to the
build machine, such as untracked files or attribute rules, can change them).
