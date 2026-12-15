"""Hook / status line entry points. Must be fast (spawned per tool call) and fail OPEN on any error."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections.abc import Iterator

from . import paths, procutil

_B = r"(?<![\w.-])"  # path boundary: `.env` must start a path component, so `process.env` / `import.meta.env` don't match
_SECRET_NAME = r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)"
_SECRET_FILE = (
    rf"(?:{_B}\.env(?!\.(?:example|sample|template|dist)\b)(?:\.[\w-]+)?\b|"
    r"\bid_(?:rsa|ed25519|ecdsa|dsa)\b(?!\.pub)|[\w.-]*(?:key|priv|secret)[\w.-]*\.pem\b|\.p12\b|\.pfx\b|"
    r"\.aws[/\\]credentials|\.netrc|\.git-credentials|\.docker[/\\]config\.json|\.kube[/\\]config|"
    r"\.claude[/\\]\.credentials\.json|\.npmrc|\.config[/\\]gh[/\\]hosts\.yml|"
    r"\.ssh[/\\](?!config\b|known_hosts|authorized_keys|[\w.-]*\.pub\b)[\w.-]+)"
)
# Programs that PRINT or EXFILTRATE a file. cp / mv / tar are deliberately absent: they put nothing in the transcript
# and `cp .env.example .env` is a normal setup step.
_READERS = (
    r"(?:cat|less|more|head|tail|type|bat|nl|tac|sed|awk|grep|rg|strings|xxd|od|base64|Get-Content|gc|jq|cut|sort|uniq|"
    r"column|paste|diff|vi|vim|nano|view|curl|wget|scp|rsync|nc|ncat|Invoke-WebRequest|Invoke-RestMethod|"
    r"git\s+(?:log|show|diff|cat-file))"
)
RULES: list[tuple[re.Pattern, str]] = [
    (
        re.compile(rf"(?ism)(?:^|[;&|(\s]){_READERS}\b[^\n;&|]*{_SECRET_FILE}"),
        "reads a credential file",
    ),
    (
        re.compile(
            r"(?ism)(?:^|[;&|(])\s*(?:env|printenv|set|export\s+-p|compgen\s+-e|Get-ChildItem\s+Env:|gci\s+Env:|dir\s+Env:)\s*(?:$|[;&|>])"
        ),
        "dumps the whole environment",
    ),
    (
        re.compile(rf"(?ism)(?:^|[;&|(])\s*printenv\s+\w*{_SECRET_NAME}"),
        "prints a secret-looking variable",
    ),
    (re.compile(r"(?is)/proc/(?:self|\d+)/environ"), "reads process environment"),
    (
        re.compile(
            rf"(?is)\b(?:echo|printf|Write-Output|Write-Host)\b[^\n;&|]*\$\{{?(?:env:)?\w*{_SECRET_NAME}\w*\}}?"
        ),
        "prints a secret-looking variable",
    ),
    (
        re.compile(rf"(?ism)(?:^|[;&|(])\s*\$env:\w*{_SECRET_NAME}\w*\s*(?:$|[;&|])"),
        "prints a secret-looking variable",
    ),
    (re.compile(r"(?is)\bgh\s+auth\s+token\b"), "prints the GitHub token"),
    (
        re.compile(r"(?is)\bgh\s+auth\s+status\b[^\n;&|]*(?:\s-t\b|--show-token\b)"),
        "prints the GitHub token",
    ),
    (re.compile(r"(?is)\bop\s+(?:read|item\s+get)\b(?![^\n]*\|)"), "prints a 1Password secret"),
    (
        re.compile(r"(?is)\bsecurity\s+find-(?:generic|internet)-password\b[^\n]*\s-w\b"),
        "prints a keychain secret",
    ),
]


# Git operations that are hard to undo or that skip safety checks. The user is ASKED (permissionDecision "ask"), not
# blocked: these are legitimate when intended. Under security.profile = strict the baseline sets CLAUDE_HR_GIT_GUARD=deny.
# A regex or a tokeniser is not a security boundary (`git -C . push` gets past the regex; aliases, variables and
# `$(...)`-built arguments get past both): server-side branch protection is.
# `git` must be in command position (start of a command segment, optionally after VAR=x / sudo / time), so that
# `echo git reset --hard` or a commit message that mentions it is not mistaken for the command itself.
# Hook bypasses (--no-verify and its relatives) are judged by _hook_bypass() and by the pattern below, together.
_GIT = r"(?:^|[;&|(])\s*(?:\w+=\S+\s+)*(?:(?:sudo|command|time|nohup)\s+)*git\b[^\n;&|]*?"
_PROTECTED = r"(?:main|master|trunk|release[\w./-]*|production|prod)"
_NO_VERIFY_RE = re.compile(rf"(?ism){_GIT}\s--no-verify\b")
_NO_VERIFY_WHY = "skips the repository's git hooks (--no-verify)"
_COMMIT_N_WHY = "skips the repository's git hooks (git commit -n)"
_HOOKS_PATH_WHY = "redirects the repository's git hooks (core.hooksPath)"
# Trusting a verify recipe is what lets a repository's own commands run unattended at the end of every turn, so only the
# user does it (in their own terminal). The CLI refuses a Claude Code shell; this refuses the agent that tries anyway,
# in every permission mode, as long as hooks run. Like every pattern here it is not a boundary (`sh -c "$(echo ...)"`).
#
# The gaps between the words are BOUNDED and trust_attempt() scans a bounded amount of text: with an open-ended gap the
# match time grows with the cube of the line, so one comment line of padded keywords ran the hook past its timeout, and a
# hook that is killed lets the command through. The bounds are far longer than any typed command. Every alternative
# needs the word `verify` or `gate_offer`: text without either is not looked at by a pattern at all.
_GAP = 256  # `claude-hr ... verify trust`: other words between the program name and the verb
_GAP_PY = 128  # `claude_hr ... verify` / `claude_hr ... gate_offer` inside python -c
_GAP_CALL = 64  # `verify ... trust(`
_SCAN = 16_384  # characters scanned from the start and from the end of an over-long command
_KEYWORDS = ("verify", "gate_offer")
_VERIFY_TRUST = re.compile(
    rf"(?ism)claude[-_]hr[^\n;&|]{{0,{_GAP}}}?\bverify\s+(?:(?:un)?trust|enable|disable)\b"
    r"|\bverify-(?:trust|offer)\.json\b"
    rf"|\bclaude_hr\b[^\n]{{0,{_GAP_PY}}}\bverify\b[^\n]{{0,{_GAP_CALL}}}\b(?:un)?trust\s*\("
    rf"|\bclaude_hr\b[^\n]{{0,{_GAP_PY}}}\bgate_offer\b[^\n]{{0,{_GAP_CALL}}}"
    r"\b(?:enable|disable|record|forget|offer_now)\s*\("
)


def _scan(text: str) -> bool:
    lowered = text.lower()
    if not any(word in lowered for word in _KEYWORDS):
        return False
    return bool(_VERIFY_TRUST.search(text))


def trust_attempt(command: str) -> bool:
    """Does `command` try to trust, enable or disable a verify recipe, or touch the trust or the offer record?

    A command longer than 2 * _SCAN is looked at from its first and its last _SCAN characters only, so the time this takes
    has a ceiling however the command is padded (a trust attempt only in the middle of such a command is not seen)."""
    if len(command) > 2 * _SCAN:
        return _scan(command[:_SCAN]) or _scan(command[-_SCAN:])
    return _scan(command)


# Hook bypasses are judged twice and the answers are ORed.
# (1) On words (_hook_bypass): shlex splits the command the way a shell does, so `git commit -n` (short for --no-verify), an
#     abbreviated `--no-veri`, `git -c core.hooksPath=...` and a quoted "--no-verify" are seen. shlex is imported when first
#     needed, so that this module stays light.
# (2) By the old pattern, on the command with the values of -m / --message cut out: a commit message that merely mentions
#     --no-verify is not a request to skip hooks, but every other place the pattern matched before (`$(...)`, a command
#     that does not parse, the PowerShell tool) still asks.
# A longer command is not tokenised: shlex builds each word by repeated concatenation, so its time grows faster than
# linearly on long words (about 0.1 to 0.2 s at this size, 1.7 s at 260 KB).
_TOKEN_MAX = 65_536
_DEPTH = 3  # how deep `$(...)`, `sh -c '...'` and eval are followed
_SEGMENT_END = frozenset(";&|()")
_SEPARATORS = ";&|()"
_MASK = str.maketrans(dict(zip(_SEPARATORS, "", strict=True)))
_UNMASK = str.maketrans(dict(zip("", _SEPARATORS, strict=True)))
# a backslash that ends a line (not an escaped one) joins the next line to this one
_CONTINUATION = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n")
# words that may stand in front of the command and do not change what it is
_COMMAND_PREFIX = frozenset(
    {
        "sudo",
        "command",
        "time",
        "nohup",
        "exec",
        "env",
        "then",
        "do",
        "else",
        "elif",
        "if",
        "while",
        "until",
        "{",
        "!",
    }
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
_ENV_ASSIGN = re.compile(r"\w+=")
_GIT_NAMES = frozenset({"git", "git.exe"})
_GIT_VALUE_OPTIONS = frozenset({"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"})
# `git commit` options whose value is the NEXT word (`-m "-n fix"` is a message, not the -n flag)
_COMMIT_VALUE_OPTIONS = frozenset(
    {
        "--message",
        "--file",
        "--author",
        "--date",
        "--reuse-message",
        "--reedit-message",
        "--fixup",
        "--squash",
        "--template",
        "--cleanup",
        "--trailer",
        "--pathspec-from-file",
    }
)
_NO_VERIFY = "--no-verify"
# `-m "..."`, `-am '...'`, `--message="..."`: a commit message in quotes
_MESSAGE_VALUE = re.compile(
    r"""(?<!\S)(?:-[A-Za-z]*m|--message)(?:=|\s+)(?:"(?:[^"\\]|\\.)*"|'[^']*')""", re.S
)


def _mask_quoted(text: str) -> str:
    """`text` with the separator characters that sit inside quotes (or are escaped) replaced by private-use characters, so
    that shlex does not take `-m ";"` or `\\;` for a command separator. What stands between two backticks outside quotes is a
    command of its own: it is read after the line, and the line keeps one plain word in its place, so that the words that
    follow the substitution (`git commit -m `cat msg` -n`) stay with the command they belong to."""
    out: list[str] = []
    spans: list[str] = []  # the text of each backtick substitution, in order
    span: list[str] | None = None  # the substitution being read
    buf = out
    quote = ""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            buf.append(ch + text[i + 1].translate(_MASK))
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
                buf.append(ch)
            else:
                buf.append(ch.translate(_MASK))
        elif ch == "`":
            if span is None:
                span = []
                buf = span
                out.append(" _bt_ ")
            else:
                spans.append("".join(span))
                span = None
                buf = out
        else:
            if ch in "'\"":
                quote = ch
            buf.append(ch)
        i += 1
    if span is not None:  # a backtick that is never closed
        spans.append("".join(span))
    return "".join(out) + "".join(" ; " + part for part in spans)


def _segments(command: str) -> Iterator[list[str]]:
    """The words of each command segment of `command`, split the way a shell does it (quotes and line continuations
    respected), one segment at a time; raises ValueError for an unbalanced quote."""
    import shlex

    text = _mask_quoted(_CONTINUATION.sub(r"\1 ", command)).replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    segment: list[str] = []
    for token in lexer:
        # '' is a quoted empty word, not a separator
        if token and _SEGMENT_END.issuperset(token):
            yield segment
            segment = []
        else:
            segment.append(token)
    yield segment


def _hook_bypass(command: str, depth: int = 0) -> str | None:
    """Why `command` skips or redirects the repository's git hooks, judged on words; raises ValueError for an unbalanced quote."""
    for words in _segments(command):
        why = _segment_bypass(words, depth)
        if why:
            return why
    return None


def _nested_commands(words: list[str], start: int) -> list[str]:
    """Command text hidden inside the words of a segment: `$(...)` and backtick substitutions in any word, the script of
    `sh -c '...'` / `bash -lc '...'`, and what `eval` is given."""
    found: list[str] = []
    for word in words:
        text = word.translate(_UNMASK)
        if "$(" in text or "`" in text:
            found += text.split("$(")[1:] + text.split("`")[1::2]
    for j in range(
        min(start, len(words))
    ):  # `env -S 'git push --tags'`: the value of -S is a command line
        if _program(words[j]) == "env":
            for k in range(j + 1, min(start, len(words))):
                option = words[k]
                name = option.partition("=")[0]
                if option == "-S" or (
                    name.startswith("--") and _long_option(name, "--split-string", 4)
                ):
                    if "=" in option:
                        found.append(option.partition("=")[2].translate(_UNMASK))
                    elif k + 1 < len(words):
                        found.append(words[k + 1].translate(_UNMASK))
                elif option.startswith("-S") and not option.startswith("--") and len(option) > 2:
                    found.append(option[2:].translate(_UNMASK))
    if start < len(words):
        name = words[start].lower().rsplit("/", 1)[-1].removesuffix(".exe")
        if name == "eval":
            found.append(" ".join(words[start + 1 :]).translate(_UNMASK))
        elif name in _SHELLS:
            for j in range(start + 1, len(words) - 1):
                option = words[j]
                # `-c`, `-lc`, `-ec`: a cluster of short options with c in it; its script is the next word
                if option.startswith("-") and not option.startswith("--") and "c" in option[1:]:
                    found.append(words[j + 1].translate(_UNMASK))
                    break
    return found


# the programs that run another program, and the options of theirs that take a value in the next word (`sudo -u root git ...`,
# `env -u NAME git ...`, `nice -n 5 git ...`); a number of positional words come first for some (`timeout 60 git ...`)
_PREFIX_OPTIONS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {"-u", "-g", "-h", "-p", "-C", "-T", "-U", "-r", "-t", "-D", "-R", "-a", "-c"}
        | {"--user", "--group", "--host", "--prompt", "--chdir", "--close-from", "--role", "--type"}
        | {"--other-user", "--command-timeout", "--login-class", "--auth-type"}
    ),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "exec": frozenset({"-a"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
    "command": frozenset(),
    "nohup": frozenset(),
}
_PREFIX_POSITIONALS = {"timeout": 1}
# the long options that take NO value but start the same way as one that does (`--login` and `--login-class` of sudo): they are
# whole words, whatever getopt would make of a shorter prefix
_PREFIX_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {"--login", "--shell", "--stdin", "--set-home", "--preserve-env", "--background", "--edit"}
    ),
    "env": frozenset({"--ignore-environment", "--null", "--debug"}),
    "timeout": frozenset({"--foreground", "--preserve-status", "--verbose"}),
}


def _skip_prefix(words: list[str], i: int = 0) -> int:
    """The index of the program a command really runs: after `VAR=x`, the shell's own words (`then`, `{`, `!`) and the programs
    of _PREFIX_OPTIONS together with their options and their values."""
    n = len(words)
    while i < n:
        word = words[i]
        if _ENV_ASSIGN.match(word):
            i += 1
            continue
        name = _program(word)
        if word.lower() not in _COMMAND_PREFIX and name not in _PREFIX_OPTIONS:
            break
        i += 1
        takes_value = _PREFIX_OPTIONS.get(name)
        if takes_value is None:  # then, do, {, !: nothing follows them but the command
            continue
        positionals = _PREFIX_POSITIONALS.get(name, 0)
        while i < n:
            option = words[i]
            if option == "--":
                i += 1
                break
            if option.startswith("--") and len(option) > 2:
                # `--user root` takes the next word, `--user=root` carries it; getopt_long also takes `--us root`
                spelled = option.partition("=")[0]
                longs = [o for o in takes_value if o.startswith("--")]
                takes = (
                    "=" not in option
                    and spelled
                    not in _PREFIX_FLAGS.get(name, ())  # `--login` is whole: not `--login-class`
                    and (
                        spelled in takes_value
                        or (len(spelled) > 3 and any(o.startswith(spelled) for o in longs))
                    )
                )
                i += 2 if takes else 1
            elif option.startswith("-") and len(option) > 1:
                # a cluster of short options ends at the first letter that takes a value: `-u root` and `-Eu root` take the next
                # word, `-uroot` carries it, `-i` takes none
                at = next((n for n, ch in enumerate(option[1:], 1) if f"-{ch}" in takes_value), 0)
                i += 2 if at == len(option) - 1 else 1
            elif positionals and not _ENV_ASSIGN.match(option):
                positionals -= 1
                i += 1
            else:
                break
    return i


def _segment_bypass(words: list[str], depth: int = 0) -> str | None:
    i = _skip_prefix(words)
    if depth < _DEPTH:
        for inner in _nested_commands(words, i):
            try:
                why = _hook_bypass(inner, depth + 1)
            except Exception:  # noqa: BLE001 - a fragment that does not parse is not evidence of anything
                why = None
            if why:
                return why
    if i >= len(words) or words[i].lower().rsplit("/", 1)[-1] not in _GIT_NAMES:
        return None
    j = i + 1
    # git's own options come before the subcommand
    while j < len(words):
        option = words[j]
        if option in ("-c", "--config-env"):
            # `-c core.hooksPath=X`, `--config-env core.hooksPath=VAR`
            if j + 1 < len(words) and words[j + 1].lower().startswith("core.hookspath="):
                return _HOOKS_PATH_WHY
            j += 2
        elif option.lower().startswith("--config-env=core.hookspath="):
            return _HOOKS_PATH_WHY
        elif option in _GIT_VALUE_OPTIONS:
            j += 2
        elif option.startswith("-"):
            j += 1
        else:
            break
    if j >= len(words):
        return None
    commit = words[j] == "commit"
    args = words[j + 1 :]
    k = 0
    while k < len(args):
        arg = args[k]
        if arg == "--":
            break
        if arg.startswith("--"):
            name = arg.partition("=")[0]
            # an abbreviation is only unambiguous from `--no-veri` on (`--no-v...` could be --no-verbose: git rejects those)
            if name == _NO_VERIFY or (len(name) >= 9 and _NO_VERIFY.startswith(name)):
                return _NO_VERIFY_WHY
            if commit and arg in _COMMIT_VALUE_OPTIONS:
                k += 1
        elif commit and len(arg) > 1 and arg[0] == "-":
            # a cluster of short flags: -an, -sn, -vn, -nu
            for pos, letter in enumerate(arg[1:], 1):
                if letter == "n":
                    return _COMMIT_N_WHY
                # these take a value: attached (-mfix) or, last in the cluster, the next word
                if letter in "mFCct":
                    if pos == len(arg) - 1:
                        k += 1
                    break
                # an optional value, attached only (-umode, -SKEYID), ends the cluster
                if letter in "uS":
                    break
        k += 1
    return None


def git_risk(command: str, tool: str = "") -> str | None:
    """Why `command` deserves a confirmation (hook bypasses, outward and hard-to-undo actions), or None. `tool` is
    Claude Code's tool name ("Bash", "PowerShell"): PowerShell quotes differently, so the word-based checks are not used for
    it. Never raises: whatever goes wrong inside is no decision."""
    why = _no_verify_risk(command, tool)
    if why:
        return why
    why = _outward_risk(command, tool)
    if why:
        return why
    return None


# The one regular expression that is left (the --no-verify backstop, used for the PowerShell tool and for a command the word
# reader cannot parse) looks at a bounded amount of text: a command up to twice this is read whole, a longer one from its first
# and its last _PATTERN_VIEW characters. The worst shape found (a line of `git push` followed by an open parenthesis repeated)
# takes 0.5 s at this size and 7.8 s with a window of 16 KiB (the time grows with the square of the length), against a hook
# timeout of 10 s: do not widen it without measuring that shape again.
_PATTERN_VIEW = 4_096


def _views(command: str) -> tuple[str, ...]:
    if len(command) <= 2 * _PATTERN_VIEW:
        return (command,)
    return command[:_PATTERN_VIEW], command[-_PATTERN_VIEW:]


def _no_verify_risk(command: str, tool: str) -> str | None:
    # every pattern here needs the word git
    if "git" not in command.lower():
        return None
    if tool != "PowerShell" and len(command) <= _TOKEN_MAX:
        try:
            why = _hook_bypass(command)
        except Exception:  # noqa: BLE001 - an unbalanced quote or anything unforeseen: the pattern below still judges
            why = None
        if why:
            return why
    for text in _views(command):
        if _NO_VERIFY_RE.search(_MESSAGE_VALUE.sub(" -m X", text)):
            return _NO_VERIFY_WHY
    return None


# Outward and hard-to-undo actions: pushing a tag (by name, --tags, --follow-tags), a force-push of any branch, deleting a
# branch or tag (on the remote with --delete, -d or :ref; locally with git branch -D and git tag -d), gh release create and
# delete, gh repo delete, claude-hr's own migrate export and import, and pilot apply and rollback. The baseline promises to
# ask before force-pushing, deleting branches or tags and anything outward: this is the part that keeps the promise. The
# answer is the same as for the git asks above (an ask, a refusal under CLAUDE_HR_GIT_GUARD=deny), and so are the limits: it
# reads the text of one command, it is not a security boundary (an alias, a variable, `xargs`, a script that runs git itself
# or a command built at run time are not seen), and server-side protection of branches and tags is the control.
#
# It is judged on WORDS, in command position only (after the start, a separator, `$(`, a backtick, `VAR=x`, `sudo`, `env`,
# `command`, `time`, `nohup`, ...), so a quoted message or an `echo` that merely contains the words asks for nothing. The
# words come from the same reader as the hook bypasses (_segments: quotes, line continuations, `$(...)`, `sh -c '...'` and
# eval followed three levels deep). Everything here is a single pass over the words (no regular expression with a gap), so the
# time grows in step with the command, and an error of any kind is no decision.
#   - The PowerShell tool, and a command the word reader cannot parse (an unbalanced quote, an apostrophe in a heredoc), are
#     split crudely instead (_crude_risk: at ; & | ( ) ` and line breaks, then at white space): a quote that holds such a
#     character can then ask where it did not need to, and `sh -c '...'` is not followed.
#   - A command longer than _TOKEN_MAX is looked at from its first and its last _SCAN characters only (the crude way).
_OUTWARD_WORDS = (
    "git",
    "gh",
    "migrate",
    "pilot",
)  # a command without any of these is not looked at
_PROGRAM_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1")
_PROTECTED_BRANCH = re.compile(_PROTECTED, re.IGNORECASE)
# a release tag by its look: v1, v0.5.1, v1.0.0-rc.1 (v2-fix is a branch)
_TAG_NAME = re.compile(r"v\d+(?:\.\d+)*|v\d+(?:\.\d+)+-[0-9A-Za-z.]+")
_PUSH_VALUE_OPTIONS = frozenset({"--repo", "--push-option", "--receive-pack", "--exec"})
_BRANCH_VALUE_OPTIONS = frozenset(
    {
        "--set-upstream-to",
        "--sort",
        "--format",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    }
)
_TAG_VALUE_OPTIONS = frozenset(
    {
        "--message",
        "--file",
        "--local-user",
        "--cleanup",
        "--format",
        "--sort",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    }
)
# the programs that run another program (`python -m claude_hr.ctl ...`, `uv run claude-hr-ctl ...`) and how far into their
# words claude-hr's own program is looked for
_RUNNERS = re.compile(r"python[\d.]*|pythonw[\d.]*|py|uv|uvx|pipx")
_RUNNER_SPAN = 16
_LAUNCHER_NAMES = (
    "claude-hr",
    "claude_hr.launcher",
)  # `claude-hr ctl ...` is `python -m claude_hr.launcher ctl ...`
_CRUDE_SPLIT = re.compile(r"[;&|()`\n]+")


def _program(word: str) -> str:
    """The lower-case name of the program a word starts, without its folder and its .exe / .cmd / .bat / .ps1."""
    name = word.lower().replace("\\", "/").rsplit("/", 1)[-1]
    for suffix in _PROGRAM_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _long_option(name: str, full: str, shortest: int) -> bool:
    """`name` is the long option `full` or an abbreviation of it that git and gh read the same way (`--del` for --delete)."""
    return name == full or (len(name) >= shortest and full.startswith(name))


def _outward_risk(command: str, tool: str) -> str | None:
    """Why `command` pushes, publishes, deletes or installs something outside the working tree (see above), or None."""
    lowered = command.lower()
    if not any(word in lowered for word in _OUTWARD_WORDS):
        return None
    try:
        if len(command) > _TOKEN_MAX:
            return _crude_risk(command[:_SCAN]) or _crude_risk(command[-_SCAN:])
        if tool != "PowerShell":
            try:
                return _outward_words(command)
            except Exception:  # noqa: BLE001 - an unbalanced quote or anything unforeseen: the crude reader still judges
                pass
        return _crude_risk(command)
    except Exception:  # noqa: BLE001 - a guard must never break the session
        return None


def _outward_words(command: str, depth: int = 0) -> str | None:
    """Why `command` is an outward action, judged on words; raises ValueError for an unbalanced quote."""
    for words in _segments(command):
        why = _segment_outward(words, depth)
        if why:
            return why
    return None


def _crude_risk(text: str) -> str | None:
    for part in _CRUDE_SPLIT.split(text):
        words = [word.strip("'\"") for word in part.split()]
        if words:
            why = _segment_outward(words, _DEPTH)  # nothing nested is followed here
            if why:
                return why
    return None


def _segment_outward(words: list[str], depth: int = 0) -> str | None:
    i = _skip_prefix(words)
    if depth < _DEPTH:
        for inner in _nested_commands(words, i):
            try:
                why = _outward_words(inner, depth + 1)
            except Exception:  # noqa: BLE001 - a fragment that does not parse is not evidence of anything
                why = None
            if why:
                return why
    if i >= len(words):
        return None
    name = _program(words[i])
    if name == "git":
        return _git_outward(words, i + 1)
    if name == "gh":
        return _gh_outward(words, i + 1)
    return _claude_hr_outward(words, i)


def _git_outward(words: list[str], j: int) -> str | None:
    # git's own options come before the subcommand (as in _segment_bypass)
    while j < len(words):
        option = words[j]
        if option in ("-c", "--config-env") or option in _GIT_VALUE_OPTIONS:
            j += 2
        elif option.startswith("-"):
            j += 1
        else:
            break
    if j >= len(words):
        return None
    sub, args = words[j].lower(), words[j + 1 :]
    if sub == "push":
        return _push_risk(args)
    if sub == "branch":
        return _branch_risk(args)
    if sub == "tag":
        return _tag_risk(args)
    return _discard_risk(sub, args)


# the pathspecs that stand for the whole working tree
_WHOLE_TREE = frozenset({".", "./", ":/", ":/.", ":(top)", ":(top).", ":/:", ":(top)/"})


def _discard_risk(sub: str, args: list[str]) -> str | None:
    """`git reset --hard`, `git clean -f`, `git checkout .`, `git restore .`: the work in the tree that no commit holds."""
    if sub == "reset":
        # git takes an unambiguous abbreviation of a long option (`--ha`); `--h` would be --help
        for arg in args:
            if arg == "--":
                break
            if arg.startswith("--") and _long_option(arg.partition("=")[0], "--hard", 4):
                return "discards uncommitted work (git reset --hard)"
        return None
    if sub == "clean":
        for arg in args:
            if arg == "--":
                break
            if arg.startswith("--"):
                if _long_option(arg.partition("=")[0], "--force", 3):
                    return "deletes untracked files (git clean -f)"
            elif arg.startswith("-") and "f" in arg.lower():
                return "deletes untracked files (git clean -f)"
        return None
    if sub in ("checkout", "restore"):
        # a "." word is the whole tree, wherever the options (`-s HEAD`, `--source HEAD`, `HEAD`, `--`) put it
        return (
            "discards all uncommitted changes in the working tree"
            if _WHOLE_TREE.intersection(a.translate(_UNMASK) for a in args)
            else None
        )
    return None


def _push_risk(args: list[str]) -> str | None:
    force = delete = tags = follow = mirror = prune = False
    repo_option = False
    refs: list[str] = []
    positionals = 0
    options_done = False
    k = 0
    while k < len(args):
        arg = args[k]
        k += 1
        if options_done or arg == "-" or not arg.startswith("-"):
            positionals += 1
            if (
                positionals > 1 or repo_option
            ):  # the first word is the remote, unless --repo names it
                refs.append(arg)
        elif arg == "--":
            options_done = True
        elif arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            if name in _PUSH_VALUE_OPTIONS:
                repo_option = repo_option or name == "--repo"
                k += 0 if equals else 1  # the value is the next word
            elif name.startswith("--force"):  # --force, --force-with-lease, --force-if-includes
                force = True
            elif _long_option(name, "--delete", 4):
                delete = True
            elif _long_option(name, "--mirror", 3):
                mirror = True
            elif _long_option(name, "--prune", 5):
                prune = True
            elif _long_option(name, "--tags", 4):
                tags = True
            elif _long_option(name, "--follow-tags", 5):
                follow = True
        else:
            for pos, letter in enumerate(arg[1:], 1):
                if letter == "o":  # -o VALUE or -oVALUE: the rest is a value
                    k += 1 if pos == len(arg) - 1 else 0
                    break
                force = force or letter == "f"
                delete = delete or letter == "d"
    for ref in refs:
        if ref.startswith(":") and len(ref) > 1:  # `:branch` deletes it on the remote
            delete = True
        elif ref.startswith("+"):  # `+branch` is a force-push of that branch
            force = True
    if delete:
        return "deletes a branch or tag on the remote"
    if mirror:
        return "makes the remote an exact copy of this repository, deleting what it does not have (--mirror)"
    if prune:
        return "deletes the branches of the remote that this repository does not have (--prune)"
    if force:
        targets = (_ref_target(ref) for ref in refs)
        if any(
            _PROTECTED_BRANCH.fullmatch(target.removeprefix("refs/heads/")) for target in targets
        ):
            return "force-pushes a protected branch"
        return "force-pushes a branch (git push --force)"
    if tags:
        return "pushes all local tags to the remote (--tags)"
    if follow:
        return "pushes tags to the remote (--follow-tags)"
    for idx, ref in enumerate(refs):
        # `v0.5.1`, `refs/tags/x`, `HEAD:refs/tags/x`, or the words `tag x`
        target = _ref_target(ref)
        if (
            target.startswith("refs/tags/")
            or _TAG_NAME.fullmatch(target)
            or (ref == "tag" and idx + 1 < len(refs))
        ):
            return "pushes a tag to the remote"
    return None


def _ref_target(ref: str) -> str:
    """The name a refspec writes to: `+src:dst` and `src:dst` are dst, `+name` and `name` are name."""
    ref = ref.removeprefix("+")
    return ref.partition(":")[2] if ":" in ref else ref


def _short_flags(arg: str, value_letters: str) -> tuple[str, bool]:
    """The flag letters of a cluster like `-fd`, up to the first one that takes a value (and whether that value is the NEXT
    word: a value that is attached to the cluster, as in -mfix, ends it)."""
    letters = []
    for pos, letter in enumerate(arg[1:], 1):
        if letter in value_letters:
            return "".join(letters), pos == len(arg) - 1
        letters.append(letter)
    return "".join(letters), False


def _branch_risk(args: list[str]) -> str | None:
    delete = force = False
    k = 0
    while k < len(args):
        arg = args[k]
        k += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            if name in _BRANCH_VALUE_OPTIONS:
                k += 0 if equals else 1
            delete = delete or _long_option(name, "--delete", 4)
            force = force or _long_option(name, "--force", 6)
        elif len(arg) > 1 and arg[0] == "-":
            letters, takes_next = _short_flags(arg, "u")
            k += 1 if takes_next else 0
            if "D" in letters:
                return "deletes a branch even when it is not merged (git branch -D)"
            delete = delete or "d" in letters
            force = force or "f" in letters
    if delete and force:  # `-d -f` and `--delete --force` are `-D`
        return "deletes a branch even when it is not merged (git branch -D)"
    return None


def _tag_risk(args: list[str]) -> str | None:
    k = 0
    while k < len(args):
        arg = args[k]
        k += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            if name in _TAG_VALUE_OPTIONS:
                k += 0 if equals else 1
            elif _long_option(name, "--delete", 4):
                return "deletes a tag (git tag -d)"
        elif len(arg) > 1 and arg[0] == "-":
            letters, takes_next = _short_flags(arg, "mFu")
            k += 1 if takes_next else 0
            if "d" in letters:
                return "deletes a tag (git tag -d)"
    return None


def _gh_outward(words: list[str], j: int) -> str | None:
    found: list[str] = []
    while j < len(words) and len(found) < 2:
        word = words[j]
        if word in ("-R", "--repo", "--hostname"):
            j += 1  # its value is the next word
        elif not word.startswith("-"):
            found.append(word.lower())
        j += 1
    if found[:1] == ["release"] and found[1:2] == ["create"]:
        return "creates a GitHub release (gh release create)"
    if found[:1] == ["release"] and found[1:2] == ["delete"]:
        return "deletes a GitHub release (gh release delete)"
    if found[:1] == ["repo"] and found[1:2] == ["delete"]:
        return "deletes a GitHub repository (gh repo delete)"
    return None


def _is_ctl(word: str) -> bool:
    """claude-hr's control program, however it is called: `claude-hr-ctl`, `.../claude-hr-ctl.exe`, the module
    `claude_hr.ctl`, or the file claude_hr/ctl.py."""
    name = _program(word)
    # (a name that only ends in it too: the shell reader drops the backslashes of an unquoted C:\Users\x\claude-hr-ctl.exe)
    return (
        name.endswith("claude-hr-ctl")
        or name == "claude_hr.ctl"
        or word.lower().replace("\\", "/").endswith("claude_hr/ctl.py")
    )


def _is_pilot(word: str) -> bool:
    """The pilot package's script `pilot.py` (any folder) or its module."""
    return _program(word) in ("pilot.py", "claude_hr.eng.pilot") or word.lower().replace(
        "\\", "/"
    ).endswith("eng/pilot.py")


def _claude_hr_outward(words: list[str], i: int) -> str | None:
    """`migrate export|import` and `pilot apply|rollback` of claude-hr itself, however the program is started: by name or by
    path, as `claude-hr ctl ...`, or after a program that runs another one (`python -m claude_hr.ctl`, `uv run ...`)."""
    name = _program(words[i])
    if _RUNNERS.fullmatch(name):
        span = range(i + 1, min(len(words), i + 1 + _RUNNER_SPAN))
    elif _is_ctl(words[i]) or _is_pilot(words[i]) or name in _LAUNCHER_NAMES:
        span = range(i, i + 1)
    else:
        return None
    for m in span:
        word = words[m]
        if _is_pilot(word):
            return _pilot_why(words[m + 1 :])
        if _is_ctl(word):
            rest = words[m + 1 :]
        elif _program(word) in _LAUNCHER_NAMES and words[m + 1 : m + 2] == ["ctl"]:
            rest = words[m + 2 :]
        else:
            continue
        if rest[:1] == ["migrate"] and rest[1:2] == ["export"]:
            return "copies the Claude text state to a GitHub repository (migrate export)"
        if rest[:1] == ["migrate"] and rest[1:2] == ["import"]:
            return "writes the Claude text state of another machine into this one (migrate import)"
        if rest[:2] == ["eng", "pilot"]:
            return _pilot_why(rest[2:])
        return None
    return None


def _pilot_why(args: list[str]) -> str | None:
    if args[:1] == ["apply"]:
        return "installs a claude-hr package (pilot apply)"
    if args[:1] == ["rollback"]:
        return "rolls claude-hr back to an earlier snapshot (pilot rollback)"
    return None


# Where Windows refuses claude-hr-ctl.exe (and its siblings), `claude-hr-ctl` in PowerShell is the .cmd stand-in that
# `claude-hr-ctl launchers` wrote, and cmd.exe reads the arguments PowerShell hands it a second time: it acts on & | < > ^ % !
# whatever PowerShell's quotes say. A permission rule or an approval prompt for the PowerShell tool was judged on PowerShell
# syntax, so such a call is not let through.
#
# This does not try to read PowerShell: every reader of its quoting (backtick escapes, here-strings, $(...) inside strings,
# comments, a call inside a string that cmd /c or iex runs) had a way to be read differently by PowerShell. The rule has no
# parser to disagree with: once a launcher that runs as a stand-in is called, NOTHING after the call may contain a character
# cmd.exe acts on, or one with which PowerShell builds text at run time ($x, (...), @x, { }, a backtick). That is strict (a
# `| Select-String` or a `2>&1` after the call is refused too, and the message gives the Python command, which has no such
# limit), and it is best effort like the other guards, not a boundary: a name built at run time ('claude-hr-' + 'ctl') is
# not seen. Text BEFORE the call cannot be an argument of it and is not looked at.
_STAND_IN_CALL = re.compile(
    r"(?<![\w-])(claude-hr(?:-ctl|-hook)?)(?:\.cmd)?(?![\w-])(?![\\/]|\.\w)", re.IGNORECASE
)  # (not claude-hr.log, nor the folder .claude-hr/ or claude-hr\)
# (a line break too: inside a quoted argument cmd.exe ends the line there and drops the rest, a --dry-run among it; outside
# quotes it would only end the statement, but telling those apart is reading PowerShell's quoting)
_CMD_ACTS = re.compile(r"[&|<>^%!`$@(){}\r\n]")
_START_PROCESS = re.compile(r"(?i)(?<![\w-])(?:start-process|saps|start)(?![\w-])|-arg")


def stand_in_risk(command: str) -> str | None:
    """PowerShell tool: a call of a launcher that runs as a .cmd stand-in, with anything after it that cmd.exe acts on or
    that PowerShell builds at run time. Why not, or None."""
    if not paths.IS_WINDOWS or "claude-hr" not in command.lower():
        return None
    from . import launchers

    in_use: dict[str, bool] = {}
    for match in _STAND_IN_CALL.finditer(command):
        name = match.group(1).lower()
        if (
            name not in in_use
        ):  # each name is looked up once: padding with mentions must not cost file reads
            in_use[name] = name in launchers.LAUNCHERS and launchers.is_shimmed(name)
        if not in_use[name]:
            continue
        # what follows the first such call includes what follows every later one: this one look settles the command.
        # Start-Process takes its arguments BEFORE the program as well (-ArgumentList 'x&y' -FilePath claude-hr-ctl).
        start = 0 if _START_PROCESS.search(command) else match.end()
        if not _CMD_ACTS.search(
            command[start:].rstrip()
        ):  # (a line break at the very end ends nothing)
            return None
        python = launchers.console_python().replace(
            "'", "''"
        )  # the hook runs in the tool environment's Python
        return (
            f"on this PC Windows refuses {name}.exe, so `{name}` in PowerShell is a .cmd stand-in, and cmd.exe reads its "
            "arguments a second time: it acts on & | < > ^ % ! whatever the quotes say, and drops everything after a line "
            "break. After a call of it this guard allows none of & | < > ^ % ! ` $ @ ( ) { } nor a line break (not even a "
            "pipe, 2>&1 or a next line: put the call in a command of its own; text PowerShell builds at run time cannot be "
            f"checked). Call Python directly instead, which has no such limit: & '{python}' -I -m "
            f"{launchers.LAUNCHERS[name][0]} ... (or use the Bash tool: Git Bash runs the shell-script stand-in, "
            "without cmd.exe)"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    """`claude-hr-hook <bash-guard|stop|statusline|eng EVENT>`: a tiny entry point so hooks do not import the whole control CLI (~250 ms)."""
    argv = sys.argv[1:] if argv is None else argv
    name = argv[0] if argv else ""
    if name == "bash-guard":
        return bash_guard()
    if name == "stop":
        try:
            from . import stop_gate

            return stop_gate.run()
        except Exception:
            return 0  # a gate must never break the session
    if name == "statusline":
        return statusline()
    if name == "eng":
        try:
            from .eng import hooks as eng_hooks

            return eng_hooks.main(argv[1:])
        except Exception:
            return 0  # an engineering hook must never block a prompt or a stop
    sys.stderr.write(
        "usage: claude-hr-hook bash-guard | stop | statusline"
        " | eng start|prompt|checkpoint|dispatch|observe|stop\n"
    )
    return 2


def read_stdin_json() -> dict:
    """The hook payload from stdin ({} when it is empty or not a JSON object; raises ValueError for broken JSON).

    Claude Code sends UTF-8. Read the bytes and decode them as UTF-8 ourselves: Python decodes a Windows pipe with the
    console code page (mangling non-ASCII commands), and Windows PowerShell 5.1 can prepend a BOM when it pipes text to a
    native program, which made json.loads fail and the secret guard silently allow everything.
    """
    stream = sys.stdin
    buf = getattr(stream, "buffer", None)
    raw = buf.read() if buf is not None else stream.read()
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw.lstrip("﻿")
    data = json.loads(text.strip() or "{}")
    return data if isinstance(data, dict) else {}


def bash_guard() -> int:
    """PreToolUse(Bash). Exit 2 blocks and returns stderr to the model; anything else lets it run."""
    if os.environ.get("CLAUDE_HR_GUARD_OFF") == "1":
        return 0
    try:
        payload = read_stdin_json()
        command = str(payload.get("tool_input", {}).get("command", ""))
        return _judge(command, str(payload.get("tool_name", ""))) if command else 0
    except Exception:
        return 0  # a guard must never break the session: an error of its own lets the command through, silently


def _judge(command: str, tool: str = "") -> int:
    # The trust check goes first: it is the one with a ceiling on its time (see _VERIFY_TRUST, a few hundredths of a second
    # for any command), so padding aimed at the slower patterns below cannot keep it from running before the hook is killed.
    if trust_attempt(command):
        sys.stderr.write(
            "Blocked by the claude-hr guard: trusting or enabling (or editing the trust record of) a verify recipe lets "
            "commands run unattended after every turn, so only the user does it. Show the user .claude/hr-verify.toml "
            "and ask them to run `claude-hr-ctl verify enable` (or `verify trust`) in their own terminal.\n"
        )
        return 2
    for pattern, why in RULES:
        if pattern.search(command):
            sys.stderr.write(
                f"Blocked by the claude-hr secret guard: this command {why}, which would put credentials into the "
                "session transcript. Use the configured credential helper (gh auth, op run) or ask the user to "
                "run it themselves.\n"
            )
            return 2
    if tool == "PowerShell":
        try:
            risk = stand_in_risk(command)
        except Exception:  # a broken launchers.json must not switch off the git check below
            risk = None
        if risk:
            sys.stderr.write(f"Blocked by the claude-hr guard: {risk}\n")
            return 2
    mode = os.environ.get("CLAUDE_HR_GIT_GUARD", "ask").strip().lower()
    if mode != "off":
        why = git_risk(command, tool)
        if why:
            decision = "deny" if mode == "deny" else "ask"
            sys.stdout.write(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": decision,
                            "permissionDecisionReason": f"claude-hr: this command {why}.",
                        }
                    }
                )
            )
    return 0


# ---------------------------------------------------------------------------------------------
# status line:  model | ctx 41% | $0.83 | ✂ 183k saved 40% | 5h 3%
# ---------------------------------------------------------------------------------------------
def _fmt_tokens(n: float) -> str:
    n = float(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(int(n))


def _headroom_summary(port: int, named: tuple[str, ...] = ()) -> dict | None:
    """Headroom's numbers for the status line, cached for 20 s in the state folder. `named`: the folders the payload names;
    a state folder inside one of them (or inside the working folder) is the repository's to have chosen, so the cache is
    neither read nor written (paths.hook_write)."""
    cache = paths.state_dir() / "statusline-headroom.json"
    usable = not paths.inside_cwd(cache, *named)
    try:
        if usable and time.time() - cache.stat().st_mtime < 20:
            return json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    status, body = procutil.http_json(f"http://127.0.0.1:{port}/stats?cached=1", timeout=0.4)
    if status != 200 or not isinstance(body, dict):
        return None
    life = (body.get("persistent_savings") or {}).get("lifetime") or {}
    disp = body.get("display_session") or {}
    sub = (body.get("subscription_window") or {}).get("latest") or {}
    out = {
        "saved": (body.get("savings") or {}).get("total_tokens") or life.get("tokens_saved") or 0,
        "pct": disp.get("savings_percent"),
        "five_hour": (sub.get("five_hour") or {}).get("utilization_pct"),
        "seven_day": _field(sub, "seven_day", "utilization_pct"),
        "extra_used": _field(sub, "extra_usage", "used_credits_usd")
        if _field(sub, "extra_usage", "is_enabled") is True
        else None,
    }
    if usable:
        paths.hook_write(cache, json.dumps(out), *named)
    return out


def _num(value) -> float | None:
    """A JSON number (or a numeric string) as a finite float; None for anything else (a wrongly typed field is just absent)."""
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def _field(data, *keys):
    """data[k1][k2]... where any level that is not an object (null, a string, a number, a list) reads as absent."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _named_folders(data) -> tuple[str, ...]:
    """The folders a status line payload names (`cwd`, `workspace.current_dir`, `workspace.project_dir`)."""
    found = (
        _field(data, "cwd"),
        _field(data, "workspace", "current_dir"),
        _field(data, "workspace", "project_dir"),
    )
    return tuple(f for f in found if isinstance(f, str) and f)


def _statusline_parts(data, parts: list[str]) -> None:
    """Append the segments of the status line to `parts` one at a time, so a failure only loses the segments after it."""
    model = _field(data, "model", "display_name")
    if isinstance(model, str) and model.strip():
        parts.append(model.strip())
    ctx = _num(_field(data, "context_window", "used_percentage"))
    if ctx is not None:
        parts.append(f"ctx {ctx:.0f}%")
    cost = _num(_field(data, "cost", "total_cost_usd"))
    if cost:
        parts.append(f"${cost:.2f}")
    from . import config

    port = int(config.load().get("headroom.port", 8787))
    if os.environ.get("ANTHROPIC_BASE_URL", "").endswith(f":{port}"):
        hs = _headroom_summary(port, _named_folders(data))
        saved = _num(_field(hs, "saved"))
        if saved:
            pct = _num(_field(hs, "pct"))
            share = f" {pct:.0f}%" if pct else ""
            parts.append(f"✂ {_fmt_tokens(saved)} saved{share}")
        five_hour = _num(_field(hs, "five_hour"))
        if five_hour is not None:
            parts.append(f"5h {five_hour:.0f}%")
        seven_day = _num(_field(hs, "seven_day"))
        # the window only when it matters, so that the status line stays short
        if seven_day is not None and seven_day >= 80:
            parts.append(f"7d {seven_day:.0f}%")
        extra_used = _num(_field(hs, "extra_used"))
        # a full window means extra usage is being spent, at API prices
        if extra_used and seven_day is not None and seven_day >= 100:
            parts.append(f"extra ${extra_used:,.0f}")


def statusline() -> int:
    """Print one status line, always, and exit 0: this runs on every refresh of the prompt, so a payload field of the wrong
    type, a broken stdin, an unreadable config or a closed stdout may cost segments but never a traceback or a failing exit."""
    parts: list[str] = []
    try:
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            data = read_stdin_json()
        except Exception:
            data = {}
        try:
            _statusline_parts(data, parts)
        except Exception:
            pass  # whatever was built before the failure is still printed
        sys.stdout.write(" | ".join(parts) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
