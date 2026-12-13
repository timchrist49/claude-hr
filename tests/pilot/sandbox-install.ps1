<#
.SYNOPSIS
  Exercise the REAL claude-hr installer (install.ps1) through the pilot package, in a throwaway sandbox (docs/ENGINEERING.md,
  section 10). Windows PowerShell 5.1 or PowerShell 7.
.DESCRIPTION
  A person or the lead runs this by hand; pytest only checks that it parses. It uses the real uv, git and claude, downloads
  Python packages into the sandbox and takes several minutes. Run it from a CLEAN commit (build refuses a dirty tree):
    powershell -NoProfile -ExecutionPolicy Bypass -File tests\pilot\sandbox-install.ps1
  Every user location is redirected into a short folder under %TEMP% (CLAUDE_HR_HOME, CLAUDE_HR_USER_HOME, CLAUDE_CONFIG_DIR,
  UV_TOOL_DIR, UV_TOOL_BIN_DIR, UV_CACHE_DIR, UV_PYTHON_INSTALL_DIR, XDG_*, LOCALAPPDATA, APPDATA), with no scheduled task and no
  launcher shim. The sha256 of the REAL uv tool folder and bin folder (names, sizes and content hashes; bytecode caches, which any
  program of yours writes, are left out) and of the real claude-hr config and Claude settings is recorded before and after; any
  change fails the run. The process environment is put back when the script ends. The exact commands are printed at the end.
.PARAMETER BaseRef
  What the sandbox has installed before the pilot (a tag or commit of this repository; HEAD when it does not exist).
.PARAMETER CrashSteps
  Steps at which apply is crashed (CLAUDE_HR_PILOT_CRASH_AT) and then recovered. -CrashSteps @() skips them.
#>
[CmdletBinding()]
param(
  [string]$Python = '',
  [string]$BaseRef = 'v0.3.7',
  [string[]]$CrashSteps = @('verified', 'extracted', 'snapshot', 'installing', 'health', 'done'),
  [switch]$Keep
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$script:commands = New-Object System.Collections.ArrayList
$script:failures = 0
$script:lastOut = @()

function Say([string]$Text) { Write-Host "[pilot-sandbox] $Text" -ForegroundColor Cyan }
function Bad([string]$Text) { Write-Host "[pilot-sandbox] FAIL: $Text" -ForegroundColor Red; $script:failures++ }
function Format-Arg([string]$Text) {
  if ($Text -match '^[A-Za-z0-9_./:=@%+,\\-]+$') { return $Text }
  return "'" + $Text.Replace("'", "''") + "'"
}

# Run, print and record one native command. It must exit $Code and, when $Pattern is not empty, print a line matching it.
function Expect([int]$Code, [string]$Pattern, [string]$Exe, [string[]]$Arguments) {
  $line = '& ' + ((@($Exe) + @($Arguments) | ForEach-Object { Format-Arg $_ }) -join ' ')
  [void]$script:commands.Add($line)
  Say "+ $line"
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'  # Windows PowerShell 5.1 turns native stderr into terminating errors under 'Stop'
  try { $out = @(& $Exe @Arguments 2>&1 | ForEach-Object { "$_" }) } finally { $ErrorActionPreference = $prev }
  $rc = $LASTEXITCODE
  $out | ForEach-Object { Write-Host "    $_" }
  if ($rc -ne $Code) { Bad "exit $rc, expected $Code`: $line" }
  if ($Pattern -and -not ($out | Where-Object { $_ -match $Pattern })) { Bad "output lacks '$Pattern': $line" }
  $script:lastOut = $out
}

foreach ($tool in 'uv', 'claude', 'git') {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is required: this script never installs it into your real profile" }
}
if ($Python) { $py = $Python; $pyArgs = @() }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = 'py'; $pyArgs = @('-3') }
else { $py = 'python'; $pyArgs = @() }
$shell = (Get-Process -Id $PID).Path

# ---- the real locations, before anything is redirected --------------------------------------------------------------------
$fpScript = Join-Path ([IO.Path]::GetTempPath()) ('hrp-fp-' + [Guid]::NewGuid().ToString('N') + '.py')
@'
import hashlib, os, sys
total = hashlib.sha256()
def add(rel, path):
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
'@ | Set-Content -LiteralPath $fpScript -Encoding ASCII
function Get-Fingerprint([string[]]$Paths) { (& $py @pyArgs -I $fpScript @Paths | Select-Object -Last 1) }

$realHrHome = if ($env:CLAUDE_HR_HOME) { $env:CLAUDE_HR_HOME } else { Join-Path $env:USERPROFILE '.claude-hr' }
$realClaude = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE '.claude' }
$real = @((uv tool dir | Select-Object -First 1), (uv tool dir --bin | Select-Object -First 1), (Join-Path $realHrHome 'config.toml'), (Join-Path $realClaude 'settings.json'))
Say ("fingerprinting the real tool folders: " + ($real -join ', '))
$before = Get-Fingerprint $real

# ---- the sandbox (short paths: git clones fail past 260 characters) --------------------------------------------------------
$sb = Join-Path ([IO.Path]::GetTempPath()) ('hrp' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
if (Test-Path -LiteralPath $sb) { throw "the sandbox folder $sb exists already" }  # never reuse (and later delete) a folder
$dirs = @{
  CLAUDE_HR_USER_HOME = "$sb\h"; CLAUDE_HR_HOME = "$sb\h\.claude-hr"; CLAUDE_CONFIG_DIR = "$sb\h\.claude"
  UV_TOOL_DIR = "$sb\td"; UV_TOOL_BIN_DIR = "$sb\tb"; UV_PYTHON_BIN_DIR = "$sb\pb"
  UV_CACHE_DIR = "$sb\uc"; UV_PYTHON_INSTALL_DIR = "$sb\up"   # uv's cache and its downloaded Pythons
  XDG_CONFIG_HOME = "$sb\xc"; XDG_CACHE_HOME = "$sb\xk"; XDG_DATA_HOME = "$sb\xd"; XDG_STATE_HOME = "$sb\xs"; XDG_BIN_HOME = "$sb\tb"
  LOCALAPPDATA = "$sb\la"; APPDATA = "$sb\ad"
}
# what this script changes in the environment of its process; the `finally` below puts every one of them back, so that a run
# that was dot-sourced or typed into your own window leaves that window as it was
$envNames = @($dirs.Keys) + @('CLAUDE_HR_PILOT_SANDBOX', 'CLAUDE_HR_HEADROOM__PORT', 'CLAUDE_HR_HEADROOM__FOOTPRINT',
  'CLAUDE_HR_REPO', 'CLAUDE_HR_SESSION', 'CLAUDE_HR_PILOT_CRASH_AT', 'CLAUDE_HR_FORCE_INSTALL', 'PATH')
$envSaved = @{}
foreach ($n in $envNames) { $envSaved[$n] = [Environment]::GetEnvironmentVariable($n, 'Process') }

try {
  foreach ($k in $dirs.Keys) { New-Item -ItemType Directory -Force -Path $dirs[$k] | Out-Null; Set-Item -Path "Env:$k" -Value $dirs[$k] }
  $env:CLAUDE_HR_PILOT_SANDBOX = '1'
  $env:CLAUDE_HR_HEADROOM__PORT = '18799'
  $env:CLAUDE_HR_HEADROOM__FOOTPRINT = 'lite'
  Remove-Item Env:CLAUDE_HR_REPO, Env:CLAUDE_HR_SESSION, Env:CLAUDE_HR_PILOT_CRASH_AT -ErrorAction SilentlyContinue
  $env:PATH = "$($dirs.UV_TOOL_BIN_DIR);$env:PATH"
  # The installer refuses while any claude-hr session runs (yours, for one). Here it can only ever replace the tool environment of
  # the sandbox (UV_TOOL_DIR above), so the guard is switched off for this script alone.
  $env:CLAUDE_HR_FORCE_INSTALL = '1'
  Say "sandbox: $sb"

  # ---- a base install from a git clone, so the snapshot holds a .git -------------------------------------------------------
  $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  & git -C $repo rev-parse -q --verify "$BaseRef^{commit}" 2>&1 | Out-Null
  if ($LASTEXITCODE -ne 0) { $BaseRef = (& git -C $repo rev-parse HEAD) }
  $ErrorActionPreference = $prev
  Expect 0 '' $shell @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "$repo\install.ps1", '-Repo', $repo, '-Ref', $BaseRef, '-SkipSchedule', '-NoHeadroomInstall')
  # Stop before anything else runs if the base install failed: claude-hr-ctl would then resolve to a REAL tool of yours.
  $ctlPath = (Get-Command claude-hr-ctl -ErrorAction SilentlyContinue).Source
  if ($script:failures -or -not $ctlPath -or -not $ctlPath.StartsWith($dirs.UV_TOOL_BIN_DIR, [StringComparison]::OrdinalIgnoreCase)) {
    throw "the base install did not put claude-hr-ctl into the sandbox ($ctlPath): stopping before a real tool can be touched"
  }
  Expect 0 '' 'claude-hr-ctl' @('--version')
  $baseVersion = "$($script:lastOut | Select-Object -Last 1)".Trim()
  $configBefore = Get-Fingerprint @("$($dirs.CLAUDE_HR_HOME)\config.toml")

  # ---- build twice: the same digest ----------------------------------------------------------------------------------------
  $pkg = "$sb\dist\claude-hr-worker-v9-pilot-1.tar.gz"
  Expect 0 '' $py ($pyArgs + @('-I', "$repo\src\claude_hr\eng\pilot.py", 'build', $repo, '--out', "$sb\dist", '--number', '1'))
  Expect 0 '' $py ($pyArgs + @('-I', "$repo\src\claude_hr\eng\pilot.py", 'build', $repo, '--out', "$sb\dist2", '--number', '1'))
  $digest = ((Get-Content -LiteralPath "$pkg.sha256" -Raw) -split '\s+')[0]
  $digest2 = ((Get-Content -LiteralPath "$sb\dist2\claude-hr-worker-v9-pilot-1.tar.gz.sha256" -Raw) -split '\s+')[0]
  if ($digest -ne $digest2) { Bad 'two builds gave two digests' }
  New-Item -ItemType Directory -Force -Path "$sb\unpacked" | Out-Null
  # the Windows tar (bsdtar), not the tar of Git for Windows: that one reads 'C:' of a drive path as a remote host
  Expect 0 '' (Join-Path $env:SystemRoot 'System32\tar.exe') @('-xzf', $pkg, '-C', "$sb\unpacked")
  $pilot = "$sb\unpacked\claude-hr-worker-v9-pilot-1\pilot.py"
  $run = { param([string[]]$More) $pyArgs + @('-I', $pilot) + $More }

  # ---- preview, apply, health, a second apply, rollback --------------------------------------------------------------------
  Expect 2 'digest-mismatch' $py (& $run @('apply', $pkg, '--sha256', ('0' * 64)))
  Expect 0 'Nothing was changed' $py (& $run @('preview', $pkg, '--sha256', $digest))
  Expect 0 '^installed:' $py (& $run @('apply', $pkg, '--sha256', $digest))
  Expect 0 '^healthy' $py (& $run @('health'))
  Expect 0 '^already installed:' $py (& $run @('apply', $pkg, '--sha256', $digest))
  Expect 0 'rolled back' $py (& $run @('rollback'))
  Expect 0 ([regex]::Escape($baseVersion)) 'claude-hr-ctl' @('--version')
  Expect 0 'rolled back' $py (& $run @('rollback'))
  if (-not (Test-Path -LiteralPath "$($dirs.CLAUDE_HR_HOME)\repo\.git")) { Bad 'the rolled-back repo folder has no .git' }
  if ((Get-Fingerprint @("$($dirs.CLAUDE_HR_HOME)\config.toml")) -ne $configBefore) { Bad 'config.toml changed across apply and rollback' }

  # ---- an apply interrupted at each step, then recovered -------------------------------------------------------------------
  foreach ($step in $CrashSteps) {
    $env:CLAUDE_HR_PILOT_CRASH_AT = $step
    Expect 99 '' $py (& $run @('apply', $pkg, '--sha256', $digest))
    Remove-Item Env:CLAUDE_HR_PILOT_CRASH_AT
    [void]$script:commands.Add("   (the line above ran with CLAUDE_HR_PILOT_CRASH_AT=$step)")
    Expect 0 '' $py (& $run @('apply', $pkg, '--sha256', $digest))
    Expect 0 '^healthy' $py (& $run @('health'))
    Expect 0 'rolled back' $py (& $run @('rollback'))
    Expect 0 ([regex]::Escape($baseVersion)) 'claude-hr-ctl' @('--version')
  }
} finally {
  Remove-Item Env:CLAUDE_HR_PILOT_CRASH_AT -ErrorAction SilentlyContinue
  # ---- the real folders are untouched (the original APPDATA and LOCALAPPDATA are not needed to read them) -----------------
  $after = Get-Fingerprint $real
  if ($before -eq $after) { Say "real tool folders unchanged: $before" } else { Bad "the REAL tool folders changed: $before -> $after" }
  Say "package: $pkg"
  Say "sha256:  $digest"
  Say 'commands run (in order):'
  $script:commands | ForEach-Object { Write-Host "  $_" }
  if ($Keep) { Say "sandbox kept: $sb" } else { Remove-Item -LiteralPath $sb -Recurse -Force -ErrorAction SilentlyContinue }
  Remove-Item -LiteralPath $fpScript -Force -ErrorAction SilentlyContinue
  foreach ($n in $envNames) { [Environment]::SetEnvironmentVariable($n, $envSaved[$n], 'Process') }
}
if ($script:failures) { Say "FAILED ($($script:failures))"; exit 1 }
Say 'PASS'
exit 0
