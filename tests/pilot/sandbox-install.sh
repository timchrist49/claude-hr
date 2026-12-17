#!/usr/bin/env bash
# Exercise the REAL claude-hr installer through the pilot package, in a throwaway sandbox (docs/ENGINEERING.md, section 10).
# CI runs it on every pull request and on main (.github/workflows/ci.yml, job pilot-e2e); a person can run it by hand too (Linux,
# macOS, or Git Bash on Windows). pytest only checks that it parses. It uses the real uv, git and claude, downloads Python
# packages into the sandbox and takes several minutes. The Windows twin (sandbox-install.ps1) and tests/windows/*.ps1 stay manual.
#
#   bash tests/pilot/sandbox-install.sh          # from a CLEAN commit of this repository (build refuses a dirty tree)
#
# Knobs (environment):
#   PYTHON=python3            the system Python that runs pilot.py
#   HRP_BASE_REF=v0.3.7       what the sandbox has installed before the pilot (a tag or commit of this repository; HEAD if absent)
#   HRP_CRASH_STEPS="verified extracted snapshot installing health done"
#                             steps at which apply is crashed (CLAUDE_HR_PILOT_CRASH_AT) and then recovered; set it empty to skip
#   HRP_KEEP=1                keep the sandbox folder afterwards
#
# Every user location is redirected into the sandbox (CLAUDE_HR_HOME, CLAUDE_HR_USER_HOME, CLAUDE_CONFIG_DIR, UV_TOOL_DIR,
# UV_TOOL_BIN_DIR, UV_CACHE_DIR, UV_PYTHON_INSTALL_DIR, XDG_*, LOCALAPPDATA, APPDATA), with no scheduled job and no launcher
# shim. The sha256 of the REAL uv tool folder and bin folder (names, sizes and content hashes; bytecode caches, which any program
# of yours writes, are left out) and of the real claude-hr config and Claude settings is recorded before and after; any change
# fails the run. The exact commands are printed at the end.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="${PYTHON:-python3}"
BASE_REF="${HRP_BASE_REF:-v0.3.7}"
CRASH_STEPS="${HRP_CRASH_STEPS-verified extracted snapshot installing health done}"
COMMANDS=()
FAIL=0

say() { printf '\033[1;36m[pilot-sandbox]\033[0m %s\n' "$*"; }
bad() { printf '\033[1;31m[pilot-sandbox] FAIL:\033[0m %s\n' "$*"; FAIL=1; }

# expect CODE PATTERN COMMAND...: run, print and record COMMAND; it must exit CODE and (when PATTERN is not empty) print PATTERN
expect() {
  local want="$1" pattern="$2" line out rc=0
  shift 2
  line="$(printf '%q ' "$@")"
  COMMANDS+=("${line% }")
  say "+ ${line% }"
  out="$("$@" 2>&1)" || rc=$?
  printf '%s\n' "$out" | sed 's/^/    /'
  [ "$rc" = "$want" ] || bad "exit $rc, expected $want: ${line% }"
  if [ -n "$pattern" ] && ! printf '%s\n' "$out" | grep -q -- "$pattern"; then bad "output lacks '$pattern': ${line% }"; fi
  LAST_OUT="$out"
}

# sha256 over the names, sizes and content hashes of every file below each argument (a file is hashed as itself)
fingerprint() {
  "$PY" -I - "$@" <<'PYEOF'
import hashlib, os, sys
total = hashlib.sha256()
def add(rel, path):
    if os.path.islink(path):
        total.update(f"{rel}\0link\0{os.readlink(path)}\n".encode())
        return
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        total.update(f"{rel}\0{os.path.getsize(path)}\0{digest.hexdigest()}\n".encode())
    except OSError as exc:
        total.update(f"{rel}\0unreadable\0{exc.errno}\n".encode())
for root in sys.argv[1:]:
    total.update(root.encode() + b"\0")
    if os.path.isfile(root):
        add(".", root)
        continue
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")  # caches: any program of yours writes them
        for name in sorted(files):
            path = os.path.join(base, name)
            add(os.path.relpath(path, root).replace(os.sep, "/"), path)
print(total.hexdigest())
PYEOF
}

command -v uv >/dev/null || { echo "uv is required: this script never installs it into your real home" >&2; exit 2; }
command -v claude >/dev/null || { echo "Claude Code is required: this script never installs it into your real home" >&2; exit 2; }
command -v git >/dev/null || { echo "git is required" >&2; exit 2; }

# ---- the real locations, before anything is redirected --------------------------------------------------------------------
REAL_TOOL_DIR="$(uv tool dir)"
REAL_BIN_DIR="$(uv tool dir --bin)"
REAL_HR_HOME="${CLAUDE_HR_HOME:-$HOME/.claude-hr}"
REAL_CLAUDE="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
REAL=("$REAL_TOOL_DIR" "$REAL_BIN_DIR" "$REAL_HR_HOME/config.toml" "$REAL_CLAUDE/settings.json")
say "fingerprinting the real tool folders: ${REAL[*]}"
BEFORE="$(fingerprint "${REAL[@]}")"

# ---- the sandbox (short paths: Windows git clones fail past 260 characters) -----------------------------------------------
SB="$(mktemp -d "${TMPDIR:-/tmp}/hrp.XXXXXX")"
export CLAUDE_HR_USER_HOME="$SB/h" CLAUDE_HR_HOME="$SB/h/.claude-hr" CLAUDE_CONFIG_DIR="$SB/h/.claude"
export UV_TOOL_DIR="$SB/td" UV_TOOL_BIN_DIR="$SB/tb" UV_PYTHON_BIN_DIR="$SB/pb"
# uv's own cache and its downloaded Pythons: set explicitly, so a UV_CACHE_DIR or UV_PYTHON_INSTALL_DIR of yours is not used
export UV_CACHE_DIR="$SB/uc" UV_PYTHON_INSTALL_DIR="$SB/up"
export XDG_CONFIG_HOME="$SB/xc" XDG_CACHE_HOME="$SB/xk" XDG_DATA_HOME="$SB/xd" XDG_STATE_HOME="$SB/xs" XDG_BIN_HOME="$SB/tb"
export LOCALAPPDATA="$SB/la" APPDATA="$SB/ad"
export CLAUDE_HR_PILOT_SANDBOX=1 CLAUDE_HR_NO_MODIFY_PATH=1 CLAUDE_HR_HEADROOM__PORT=18799 CLAUDE_HR_HEADROOM__FOOTPRINT=lite
unset CLAUDE_HR_REPO CLAUDE_HR_SESSION CLAUDE_HR_PILOT_CRASH_AT
mkdir -p "$CLAUDE_CONFIG_DIR" "$CLAUDE_HR_HOME" "$UV_TOOL_DIR" "$UV_TOOL_BIN_DIR" "$UV_PYTHON_BIN_DIR" \
  "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$LOCALAPPDATA" "$APPDATA" "$UV_CACHE_DIR" "$UV_PYTHON_INSTALL_DIR"
export PATH="$UV_TOOL_BIN_DIR:$PATH"
say "sandbox: $SB"

# ---- a base install from a git clone, so the snapshot holds a .git ---------------------------------------------------------
git -C "$REPO" rev-parse -q --verify "$BASE_REF^{commit}" >/dev/null || BASE_REF="$(git -C "$REPO" rev-parse HEAD)"
expect 0 "" env CLAUDE_HR_REPO_URL="$REPO" CLAUDE_HR_REF="$BASE_REF" bash "$REPO/install.sh" \
  --skip-schedule --no-headroom-install --no-modify-path
# stop before anything else runs if the base install failed: claude-hr-ctl would then be a REAL tool of yours
[ "$FAIL" = 0 ] && [ "$(command -v claude-hr-ctl)" = "$UV_TOOL_BIN_DIR/claude-hr-ctl" ] || { bad "the base install did not put claude-hr-ctl into the sandbox: stopping"; exit 1; }
expect 0 "" claude-hr-ctl --version
BASE_VERSION="$(printf '%s' "$LAST_OUT" | tail -1)"
CONFIG_BEFORE="$(fingerprint "$CLAUDE_HR_HOME/config.toml")"

# ---- build twice: the same digest ------------------------------------------------------------------------------------------
PKG="$SB/dist/claude-hr-worker-v9-pilot-1.tar.gz"
expect 0 "" "$PY" -I "$REPO/src/claude_hr/eng/pilot.py" build "$REPO" --out "$SB/dist" --number 1
expect 0 "" "$PY" -I "$REPO/src/claude_hr/eng/pilot.py" build "$REPO" --out "$SB/dist2" --number 1
DIGEST="$(cut -d' ' -f1 "$PKG.sha256")"
[ "$DIGEST" = "$(cut -d' ' -f1 "$SB/dist2/claude-hr-worker-v9-pilot-1.tar.gz.sha256")" ] || bad "two builds gave two digests"
cmp -s "$PKG" "$SB/dist2/claude-hr-worker-v9-pilot-1.tar.gz" || bad "two builds gave two different files"
# the digest file is checked by the system's own tool, not by pilot.py
expect 0 ": OK" bash -c 'cd "$1" && { sha256sum -c "$2" || shasum -a 256 -c "$2"; }' _ "$SB/dist" "$(basename "$PKG").sha256"
mkdir -p "$SB/unpacked"
expect 0 "" tar -xzf "$PKG" -C "$SB/unpacked"
PILOT="$SB/unpacked/claude-hr-worker-v9-pilot-1/pilot.py"

# ---- preview, apply, health, a second apply, rollback ---------------------------------------------------------------------
expect 2 "digest-required" "$PY" -I "$PILOT" apply "$PKG" --sha256 ""
expect 2 "digest-mismatch" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$(printf '0%.0s' $(seq 64))"
expect 0 "Nothing was changed" "$PY" -I "$PILOT" preview "$PKG" --sha256 "$DIGEST"
expect 0 "^installed:" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
expect 0 "installed copy: [0-9]* files match the package manifest" "$PY" -I "$PILOT" health
expect 0 "routing: unchanged since snapshot" "$PY" -I "$PILOT" health
expect 0 "^already installed:" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
expect 0 "rolled back" "$PY" -I "$PILOT" rollback
expect 0 "$BASE_VERSION" claude-hr-ctl --version
expect 0 "left as it is (rollback restores the code only)" "$PY" -I "$PILOT" rollback
[ -d "$CLAUDE_HR_HOME/repo/.git" ] || bad "the rolled-back repo folder has no .git"
[ "$(fingerprint "$CLAUDE_HR_HOME/config.toml")" = "$CONFIG_BEFORE" ] || bad "config.toml changed across apply and rollback"

# ---- an apply interrupted at each step, then recovered -------------------------------------------------------------------
for step in $CRASH_STEPS; do
  expect 99 "" env CLAUDE_HR_PILOT_CRASH_AT="$step" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
  expect 0 "" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
  expect 0 "^healthy" "$PY" -I "$PILOT" health
  expect 0 "rolled back" "$PY" -I "$PILOT" rollback
  expect 0 "$BASE_VERSION" claude-hr-ctl --version
done

# ---- an installed copy somebody edited: health says so, apply refuses, --force-replace goes on ---------------------------
expect 0 "^installed:" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
printf '# edited by the owner\n' >> "$CLAUDE_HR_HOME/repo/install.sh"
expect 1 "installed copy was modified: install.sh" "$PY" -I "$PILOT" health
expect 2 "installed-modified" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST"
grep -q 'edited by the owner' "$CLAUDE_HR_HOME/repo/install.sh" || bad "the refused apply did not keep the edit"
expect 0 "^installed:" "$PY" -I "$PILOT" apply "$PKG" --sha256 "$DIGEST" --force-replace
expect 0 "^healthy" "$PY" -I "$PILOT" health

# ---- the real folders are untouched --------------------------------------------------------------------------------------
AFTER="$(fingerprint "${REAL[@]}")"
if [ "$BEFORE" = "$AFTER" ]; then say "real tool folders unchanged: $BEFORE"; else bad "the REAL tool folders changed: $BEFORE -> $AFTER"; fi

say "package: $PKG"
say "sha256:  $DIGEST"
say "commands run (in order):"
for c in "${COMMANDS[@]}"; do printf '  %s\n' "$c"; done
if [ "${HRP_KEEP:-0}" = "1" ]; then say "sandbox kept: $SB"; else rm -rf "$SB"; fi
if [ "$FAIL" = "0" ]; then say "PASS"; else say "FAILED (see above)"; fi
exit "$FAIL"
