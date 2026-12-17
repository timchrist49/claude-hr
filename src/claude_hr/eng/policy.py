"""The project's governance policy and the binding of a session to it (V9-GOV, requirement R6).

Pure functions over plain data: no ledger, no git, no network. `check_binding` never reads the filesystem; paths are compared
as text after a lexical normalisation, so a caller that wants symlinks or 8.3 names resolved passes resolved paths.

`Policy.from_dict` takes the parsed `.claude/hr-eng.toml` (tables other than these are other modules' and are ignored):

    [project]    client = "acme"                       a short id (letters, digits, . _ -): it names a folder
    [github]     repo = "owner/name"                   "" (the default) means nothing here talks to GitHub
    [providers]  allow = ["anthropic", "headroom"]     from PROVIDER_KINDS; "omniroute" is Planned and refused
    [tools]      deny = ["Bash"]                       tool names or globs that no delegated role may carry
    [models]     fable = "auto"                        auto | authorized | unavailable (see routing.py)
                 fallback = { fable = "opus" }         the approved substitute when Fable cannot be used
                 pins = { opus = "claude-opus-5-5" }   family to full model ID: evidence to compare against
    [budget]     max_failed_hypotheses = 3, max_escalations = 2, max_parallel = 3

The four tables that decide what is refused ([providers], [tools], [models], [budget]) reject a key they do not know, so a
typo such as `[tools] denny` cannot silently switch a denial off; a misspelt table name (`[tool]`) is refused for the same
reason. Defaults are conservative: Anthropic and Headroom only, Fable only on evidence, no fallback, no pins.

What this cannot show: the provider kind is read from the environment variables of the session. The upstream behind a
loopback proxy, the launcher, the credentials and OS-level isolation are deployment facts that only the worker can show.
OmniRoute is a Planned label: `classify_provider` never returns it and `from_dict` refuses it in `allow`.

Public entry points: Budget, Policy, SessionFacts, ProviderInfo, classify_provider, origin_slug, check_binding,
role_tools_ok, BudgetState, budget_state, inflight_count, check_agent_dispatch, is_escalation_model, ENFORCEMENT,
enforcement_rows, enforcement_lines. Nothing here raises for odd facts; `Policy.from_dict` and the
dataclasses raise EngError (code "policy") for a file that cannot be used.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .errors import EngError
from .model import WORK_ID, Blocker
from .models import FAMILIES, MODEL_ID, family_of

PROVIDER_KINDS = (
    "anthropic",
    "headroom",
    "bedrock",
    "vertex",
    "foundry",
    "custom",
    "unknown-upstream",
)
# labels the project may read about but that are never reported as enabled
PLANNED_PROVIDERS = ("omniroute",)
DEFAULT_PROVIDERS_ALLOW = ("anthropic", "headroom")
FABLE_MODES = ("auto", "authorized", "unavailable")
BUDGET_KEYS = ("failed_hypotheses", "escalations", "parallel")
DEFAULT_HEADROOM_PORT = 8787  # [headroom] port in claude-hr's defaults.toml
ANTHROPIC_HOST = "api.anthropic.com"

_MAX_BUDGET = 1000
# an approved substitute is always another Claude family, never another provider
_SUBSTITUTES = ("haiku", "sonnet", "opus")
_HINT = "edit .claude/hr-eng.toml; it is reviewed like code"
# a table that looks like one of ours but is spelt differently: ignoring it would leave a rule switched off without a word
_TABLE_TYPOS = {
    "tool": "tools",
    "provider": "providers",
    "model": "models",
    "budgets": "budget",
    "gitub": "github",
}
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+\Z")
_SLUG_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}\Z")
_TRUE = {"1", "true", "yes", "on"}
# (provider kind, the switch that selects it in Claude Code, the variable that may name its gateway, how to say it)
_CLOUDS = (
    ("bedrock", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_BEDROCK_BASE_URL", "Amazon Bedrock"),
    ("vertex", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_VERTEX_BASE_URL", "Google Vertex AI"),
    ("foundry", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_FOUNDRY_BASE_URL", "Microsoft Foundry"),
)


def _bad(message: str, hint: str = _HINT) -> EngError:
    return EngError(f"hr-eng.toml: {message}", code="policy", hint=hint)


# ---- the policy ---------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Budget:
    """Bounds per work item and per project. A limit of 0 forbids the thing altogether."""

    # failed hypotheses recorded before debugging by delegation stops
    max_failed_hypotheses: int = 3
    # paid escalations (architect consults)
    max_escalations: int = 2
    # delegates in flight at once
    max_parallel: int = 3

    def __post_init__(self) -> None:
        for name in ("max_failed_hypotheses", "max_escalations", "max_parallel"):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= _MAX_BUDGET:
                raise _bad(f"[budget] {name} must be a whole number from 0 to {_MAX_BUDGET}")

    def limits(self) -> dict[str, int]:
        """The limits under the names of the counters they bound (BUDGET_KEYS)."""
        return {
            "failed_hypotheses": self.max_failed_hypotheses,
            "escalations": self.max_escalations,
            "parallel": self.max_parallel,
        }


def _freeze(mapping: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class Policy:
    """What the project allows. Read-only: `fallback` and `pins` are read-only views, so code that consumes a policy
    cannot widen it by accident."""

    client: str = ""
    github_repo: str = ""  # "owner/name", or "" when nothing may talk to GitHub
    providers_allow: tuple[str, ...] = DEFAULT_PROVIDERS_ALLOW
    tools_deny: tuple[str, ...] = ()
    fable: str = "auto"  # auto | authorized | unavailable
    # family -> approved substitute family (only "fable" today)
    fallback: Mapping[str, str] = field(default_factory=dict)
    # family -> full model ID, evidence to compare against
    pins: Mapping[str, str] = field(default_factory=dict)
    budget: Budget = field(default_factory=Budget)

    def __post_init__(self) -> None:
        # every Policy is checked and normalised here, however it was made: a program cannot build one that routes to an
        # external provider or carries a pin of another family
        object.__setattr__(self, "client", _client(self.client))
        object.__setattr__(self, "github_repo", _repo(self.github_repo))
        object.__setattr__(self, "providers_allow", _kinds(self.providers_allow))
        object.__setattr__(self, "tools_deny", _strings(self.tools_deny, "[tools] deny"))
        object.__setattr__(self, "fable", _fable(self.fable))
        object.__setattr__(self, "fallback", _freeze(_fallback(self.fallback)))
        object.__setattr__(self, "pins", _freeze(_pins(self.pins)))
        if not isinstance(self.budget, Budget):
            raise _bad("[budget] must be a Budget")

    def __hash__(self) -> int:
        return hash(
            (
                self.client,
                self.github_repo,
                self.providers_allow,
                self.tools_deny,
                self.fable,
                tuple(sorted(self.fallback.items())),
                tuple(sorted(self.pins.items())),
                self.budget,
            )
        )

    def explicit_bounds(self) -> frozenset[str]:
        """The bounds the project set itself, as counter or table names (parallel, escalations, providers, tools).

        Only those apply to agents that are not the plugin's own roles (Explore, general-purpose, other plugins' agents) and
        to the provider ask: a project that keeps the packaged value, which `eng enroll` and auto-enrolment write out in full,
        must never see ordinary agents refused or asked about. shortcut: a value equal to the packaged default counts as not
        set (the file written by enrolment cannot be told from a deliberate choice), so bound them with another number."""
        base = Budget()
        found = set()
        if self.budget.max_parallel != base.max_parallel:
            found.add("parallel")
        if self.budget.max_escalations != base.max_escalations:
            found.add("escalations")
        if set(self.providers_allow) != set(DEFAULT_PROVIDERS_ALLOW):
            found.add("providers")
        if self.tools_deny:
            found.add("tools")
        return frozenset(found)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready, for `eng bind show --json`."""
        return {
            "client": self.client,
            "github_repo": self.github_repo,
            "providers_allow": list(self.providers_allow),
            "tools_deny": list(self.tools_deny),
            "fable": self.fable,
            "fallback": dict(self.fallback),
            "pins": dict(self.pins),
            "budget": {
                "max_failed_hypotheses": self.budget.max_failed_hypotheses,
                "max_escalations": self.budget.max_escalations,
                "max_parallel": self.budget.max_parallel,
            },
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> Policy:
        """The policy of a parsed `.claude/hr-eng.toml` (a missing file or table gives the conservative default)."""
        if d is None:
            d = {}
        if not isinstance(d, Mapping):
            raise _bad("the file must parse to a table of tables")
        for typo, right in _TABLE_TYPOS.items():
            if typo in d and right not in d:
                raise _bad(f"[{typo}] is not a table this file knows: did you mean [{right}]?")
        project = _table(d, "project")
        github = _table(d, "github")
        providers = _table(d, "providers", ("allow",))
        tools = _table(d, "tools", ("deny",))
        models = _table(d, "models", ("fable", "fallback", "pins"))
        budget = _table(d, "budget", tuple(f"max_{key}" for key in BUDGET_KEYS))
        return cls(
            client=project.get("client", ""),
            github_repo=github.get("repo", ""),
            providers_allow=providers.get("allow", DEFAULT_PROVIDERS_ALLOW),
            tools_deny=tools.get("deny", ()),
            fable=models.get("fable", "auto"),
            fallback=models.get("fallback", {}),
            pins=models.get("pins", {}),
            budget=Budget(**dict(budget)),
        )


def _table(
    doc: Mapping[str, Any], name: str, known: tuple[str, ...] | None = None
) -> Mapping[str, Any]:
    value = doc.get(name)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _bad(f"[{name}] must be a table")
    if known is not None:
        for key in value:
            if key not in known:
                raise _bad(
                    f"[{name}] has the unknown key {str(key)[:40]!r} (known: {', '.join(known)})"
                )
    return value


def _client(value: Any) -> str:
    if not isinstance(value, str):
        raise _bad("[project] client must be a string")
    text = value.strip()
    if text and (not WORK_ID.fullmatch(text) or text.endswith(".")):
        raise _bad(
            "[project] client must be 1 to 64 letters, digits, dots, dashes or underscores, starting with a letter or "
            "digit and not ending in a dot (it names a folder)"
        )
    return text


def _repo(value: Any) -> str:
    if not isinstance(value, str):
        raise _bad("[github] repo must be a string")
    text = value.strip()
    if text.endswith(".git"):
        text = text[:-4]
    if text and not _REPO.fullmatch(text):
        raise _bad(
            "[github] repo must be OWNER/NAME (not a URL), or empty to keep GitHub out of reach"
        )
    return text


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Iterable) or isinstance(value, Mapping):
        raise _bad(f"{where} must be a list of strings")
    out: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item.strip()
            or len(item) > 200
            or not item.isprintable()
        ):
            raise _bad(
                f"{where} must hold only non-empty printable strings of at most 200 characters"
            )
        if item.strip() not in out:
            out.append(item.strip())
    return tuple(out)


def _kinds(value: Any) -> tuple[str, ...]:
    kinds = tuple(item.lower() for item in _strings(value, "[providers] allow"))
    for kind in kinds:
        if kind in PLANNED_PROVIDERS:
            raise _bad(
                f"[providers] allow names {kind!r}, which is Planned only: it is never enabled by this workflow",
                "that route stays outside this file until the owner qualifies it separately",
            )
        if kind not in PROVIDER_KINDS:
            raise _bad(
                f"[providers] allow names {kind[:40]!r} (known: {', '.join(PROVIDER_KINDS)})"
            )
    if not kinds:
        raise _bad(
            "[providers] allow is empty, so every session would be refused: list at least one provider"
        )
    return tuple(dict.fromkeys(kinds))


def _fable(value: Any) -> str:
    mode = value.strip().lower() if isinstance(value, str) else ""
    if mode not in FABLE_MODES:
        raise _bad(f"[models] fable must be one of {', '.join(FABLE_MODES)}")
    return mode


def _fallback(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _bad('[models.fallback] must be a table such as { fable = "opus" }')
    out: dict[str, str] = {}
    for key, substitute in value.items():
        family = str(key).strip().lower()
        if family not in FAMILIES:
            raise _bad(
                f"[models.fallback] names {family[:40]!r}, which is not a family ({', '.join(FAMILIES)})"
            )
        name = substitute.strip().lower() if isinstance(substitute, str) else ""
        # project.py accepts any family for any family; only Fable can be unserved today (routing reads only
        # fallback["fable"]), and its substitute must be one of the three families every profile serves
        allowed = _SUBSTITUTES if family == "fable" else FAMILIES
        if name not in allowed or name == family:
            raise _bad(
                f"[models.fallback] {family} must name another Claude family on the same provider "
                f"({', '.join(f for f in allowed if f != family)}), never an external provider"
            )
        out[family] = name
    return out


def _pins(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _bad('[models.pins] must be a table such as { opus = "claude-opus-5-5" }')
    out: dict[str, str] = {}
    for key, pin in value.items():
        family = str(key).strip().lower()
        if family not in FAMILIES:
            raise _bad(
                f"[models.pins] names {family[:40]!r}, which is not a family ({', '.join(FAMILIES)})"
            )
        text = pin.strip() if isinstance(pin, str) else ""
        # an Anthropic ID, or a cloud provider's ID of the same model (us.anthropic.claude-opus-4-1-v1:0), which
        # project.py accepts too; an alias has no version and pins nothing
        if not (
            MODEL_ID.fullmatch(text)
            or (_PROVIDER_ID.fullmatch(text) and any(ch.isdigit() for ch in text))
        ):
            raise _bad(
                f"[models.pins] {family} must be a full model ID with a numeric version, such as claude-{family}-5-1"
            )
        if family_of(text) != family:
            raise _bad(f"[models.pins] {family} names a {family_of(text)} model")
        out[family] = text
    return out


# ---- the session --------------------------------------------------------------------------------------------------------
@dataclass
class SessionFacts:
    """What the hook or the CLI could observe about the running session. An empty string means "not known"."""

    repo_root: str
    worktree: str
    origin_url: str
    branch: str
    env: Mapping[str, str]
    gh_account: str = ""
    cwd: str = ""
    headroom_port: int = DEFAULT_HEADROOM_PORT  # `headroom.port` of claude-hr's config: how a loopback proxy is told as Headroom


@dataclass(frozen=True)
class ProviderInfo:
    kind: str  # one of PROVIDER_KINDS
    host: str  # a host name only: never a URL, a path, a user name or a token
    detail: str  # one sentence of fact, safe to print


def _is_loopback(host: str) -> bool:
    host = host.strip("[]").lower().rstrip(".")
    if host in ("127.0.0.1", "::1", "localhost") or host.endswith(".localhost"):
        return True
    if not host or not (host[0].isdigit() or ":" in host):
        return False
    import ipaddress  # imported here: only an IP literal other than the usual two needs it

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _split_url(url: str) -> tuple[str, int] | None:
    """(host, port) of an http(s) URL; None when it is not one. Port 0 means "not written"."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or 0
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return host, port


def _host_port(host: str, port: int) -> str:
    shown = f"[{host}]" if ":" in host else host
    return f"{shown}:{port}" if port else shown


def classify_provider(
    env: Mapping[str, str], *, headroom_port: int = DEFAULT_HEADROOM_PORT
) -> ProviderInfo:
    """Which provider route the environment of a session selects.

    anthropic: no base URL, or api.anthropic.com. headroom: a loopback base URL that is claude-hr's proxy (its port, or the
    X-Headroom header that claude-hr adds). bedrock, vertex, foundry: the switch of Claude Code is on. custom: any other
    base URL, an unusable one, or switches that contradict each other. unknown-upstream: a loopback proxy that is not
    recognised as Headroom (a gateway of its own): where it forwards cannot be known from the environment, and the
    gateway's own upstream record is separate evidence. "omniroute" is never returned: it is Planned, not enabled.
    Values of variables are never echoed beyond a host name and a port.
    """

    def get(name: str) -> str:
        value = env.get(name) if isinstance(env, Mapping) else None
        return str(value).strip() if value is not None else ""

    on = [
        (kind, switch, url_var, label)
        for kind, switch, url_var, label in _CLOUDS
        if get(switch).lower() in _TRUE
    ]
    if len(on) > 1:
        names = ", ".join(switch for _, switch, _, _ in on)
        return ProviderInfo(
            "custom",
            "",
            f"{names} are all switched on, so the provider of this session cannot be told",
        )
    if on:
        kind, switch, url_var, label = on[0]
        parts = _split_url(get(url_var)) if get(url_var) else None
        via = f", through the gateway {_host_port(*parts)}" if parts else ""
        return ProviderInfo(
            kind, parts[0] if parts else "", f"{switch} is on: requests go to {label}{via}"
        )
    base = get("ANTHROPIC_BASE_URL")
    if not base:
        return ProviderInfo(
            "anthropic",
            ANTHROPIC_HOST,
            "no ANTHROPIC_BASE_URL is set: Claude Code talks to Anthropic's own API",
        )
    parts = _split_url(base)
    if parts is None:
        return ProviderInfo(
            "custom", "", "ANTHROPIC_BASE_URL is set but is not an http(s) URL with a host"
        )
    host, port = parts
    if _is_loopback(host):
        marker = "x-headroom" in get("ANTHROPIC_CUSTOM_HEADERS").lower()
        if marker or (headroom_port and port == headroom_port):
            return ProviderInfo(
                "headroom",
                host,
                f"ANTHROPIC_BASE_URL is the loopback proxy {_host_port(host, port)}, recognised as Headroom; "
                "where it forwards is not in the environment (unknown-upstream: ask the gateway)",
            )
        return ProviderInfo(
            "unknown-upstream",
            host,
            f"ANTHROPIC_BASE_URL is the loopback proxy {_host_port(host, port)}, which is not Headroom; "
            "the environment cannot show where it forwards (unknown-upstream: ask the gateway, its own record is separate evidence)",
        )
    if host.lower().rstrip(".") == ANTHROPIC_HOST:
        return ProviderInfo(
            "anthropic", ANTHROPIC_HOST, "ANTHROPIC_BASE_URL names api.anthropic.com"
        )
    return ProviderInfo(
        "custom",
        host,
        f"ANTHROPIC_BASE_URL names the gateway {_host_port(host, port)}; where it forwards is not in the environment "
        "(unknown-upstream: ask the gateway)",
    )


def origin_slug(url: Any) -> str:
    """`owner/name` of a GitHub-style remote URL (https, ssh, scp-like, with or without .git and credentials), or "".

    Only the two path segments are read, so a host alias such as `git@github-work:owner/repo.git` works, and a token inside
    a URL is dropped. A local path, a file URL or anything that is not exactly owner/name gives "".
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" in text:
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(text)
        except ValueError:
            return ""
        if parts.scheme.lower() not in ("https", "http", "ssh", "git", "git+ssh", "ssh+git"):
            return ""
        path = parts.path
    else:
        match = re.fullmatch(r"(?:[^@/\\\s]+@)?([^:/\\\s]+):(?!//)(.+)", text)
        if not match or (len(match.group(1)) == 1 and match.group(2)[:1] in ("/", "\\")):
            return ""  # not scp-like, or a Windows drive such as C:/work/repo
        path = match.group(2)
    segments = [s for s in path.strip("/").split("/") if s]
    if len(segments) != 2:
        return ""
    owner, name = segments[0], segments[1].removesuffix(".git")
    return f"{owner}/{name}" if _SLUG_PART.fullmatch(owner) and _SLUG_PART.fullmatch(name) else ""


def _key(path: Any) -> str:
    text = str(path or "").strip()
    return os.path.normcase(os.path.normpath(text)) if text else ""


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _mismatch(subject: str, detail: str, next_action: str) -> Blocker:
    return Blocker("BINDING_MISMATCH", subject, detail, next_action)


def check_binding(
    policy: Policy, facts: SessionFacts, *, bound: Mapping[str, Any] | None = None
) -> list[Blocker]:
    """BINDING_MISMATCH blockers: the session against the policy and against what the work was bound to.

    * origin: with `[github] repo` set, `origin` must name that owner/name (case aside; a token in the URL is never shown).
    * repo_root, worktree: must equal the values in `bound` (keys of the same names; absent or empty means not bound yet).
    * gh_account: must equal `bound["gh_account"]` when both sides are known.
    * cwd: when given, must be inside the worktree.
    * provider: the kind `classify_provider` finds must be in `policy.providers_allow`.
    Every blocker names the thing, says what was found, and says the next thing to do. No filesystem access.
    """
    found: list[Blocker] = []
    wanted = policy.github_repo
    if wanted:
        actual = origin_slug(facts.origin_url)
        if not str(facts.origin_url or "").strip():
            found.append(
                _mismatch(
                    "origin",
                    f"this clone has no origin remote, so the GitHub destination {wanted} cannot be confirmed",
                    f"add it with `git remote add origin https://github.com/{wanted}.git`, or empty [github] repo in "
                    ".claude/hr-eng.toml (reviewed like code) to keep GitHub out of reach",
                )
            )
        elif not actual:
            found.append(
                _mismatch(
                    "origin",
                    f"origin is not an owner/name URL on GitHub, so the destination {wanted} cannot be confirmed",
                    f"point origin at the project's repository (`git remote set-url origin https://github.com/{wanted}.git`)",
                )
            )
        elif actual.lower() != wanted.lower():
            found.append(
                _mismatch(
                    "origin",
                    f"origin points at {actual} but the project is bound to {wanted}",
                    f"open the session in a clone of {wanted}; if the project moved, change [github] repo in "
                    ".claude/hr-eng.toml through review (nothing is written to GitHub until they agree)",
                )
            )
    bound = bound or {}
    for subject in ("repo_root", "worktree"):
        was = str(bound.get(subject) or "").strip()
        now = str(getattr(facts, subject, "") or "").strip()
        if was and _key(now) != _key(was):
            found.append(
                _mismatch(
                    subject,
                    f"the session's {subject.replace('_', ' ')} is {now or '(unknown)'} but the work was bound to {was}",
                    f"start the session in {was}, or run `claude-hr-ctl eng resume` there; do not continue this work from here",
                )
            )
    was_account = str(bound.get("gh_account") or "").strip()
    now_account = str(facts.gh_account or "").strip()
    if was_account and now_account and now_account.lower() != was_account.lower():
        found.append(
            _mismatch(
                "gh_account",
                f"the session uses the GitHub account {now_account} but the work was bound to {was_account}",
                f"switch with `gh auth switch --user {was_account}` before anything is written to GitHub",
            )
        )
    tree, here = _key(facts.worktree), _key(facts.cwd)
    if tree and here and not _inside(here, tree):
        found.append(
            _mismatch(
                "cwd",
                f"the working directory {facts.cwd} is outside the bound worktree {facts.worktree}",
                f"return to {facts.worktree}, or start a session there for the other tree",
            )
        )
    info = classify_provider(facts.env, headroom_port=facts.headroom_port)
    if info.kind not in policy.providers_allow:
        allowed = ", ".join(policy.providers_allow)
        found.append(
            _mismatch(
                "provider",
                f"this session reaches the model through {info.kind}, which the project does not allow: {info.detail}",
                f"start the session on an allowed route ({allowed}), or have the owner add {info.kind!r} to [providers] "
                "allow in .claude/hr-eng.toml (reviewed like code)",
            )
        )
    return found


# ---- tools --------------------------------------------------------------------------------------------------------------
def _tool_list(value: Any) -> list[str]:
    """Tool names from a list or from the comma-separated text of an agent's `tools:` line (commas inside (...) stay)."""
    if value is None:
        return []
    if isinstance(value, str):
        items, depth, current = [], 0, ""
        for ch in value:
            depth += (ch == "(") - (ch == ")")
            if ch == "," and depth <= 0:
                items.append(current)
                current = ""
            else:
                current += ch
        items.append(current)
        return [item.strip() for item in items if item.strip()]
    if isinstance(value, Iterable) and not isinstance(value, Mapping):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def _base_name(tool: str) -> str:
    # Claude Code ignores a `Bash(git diff *)` filter in an agent's tools list and grants the whole tool, so a denial of Bash
    # covers every spelling of it
    return tool.split("(", 1)[0].strip().lower()


def _denied(tool: str, deny: Sequence[str]) -> bool:
    name = _base_name(tool)
    # no tools line: the role inherits every tool, so whatever the project denies applies
    if name == "*":
        return True
    for entry in deny:
        pattern = _base_name(entry)
        if not pattern:
            continue
        if name == pattern:
            return True
        if "*" in pattern or "?" in pattern:
            import fnmatch  # imported here: only a project that denies by pattern needs it

            if fnmatch.fnmatchcase(name, pattern):
                return True
        # `mcp__server` denies every tool of that MCP server
        if pattern.startswith("mcp__") and name.startswith(pattern.rstrip("_") + "__"):
            return True
    return False


def role_tools_ok(role_tools: Any, policy: Policy | None) -> tuple[bool, list[str]]:
    """(ok, the tools of the role that the project denies). `role_tools` is a list or an agent's `tools:` text; None or
    empty means there is nothing to check. Names compare without case and without a `(filter)`; a `*` pattern and an MCP
    server prefix in `[tools] deny` work as written; a role that inherits everything (`*`) carries every denied tool."""
    deny = tuple(policy.tools_deny) if policy is not None else ()
    tools = _tool_list(role_tools)
    if not deny or not tools:
        return True, []
    hit = [tool for tool in tools if _denied(tool, deny)]
    return (not hit), list(dict.fromkeys(hit))


# ---- budgets ------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BudgetState:
    # counter names (BUDGET_KEYS) that have reached their limit: no more of that is allowed
    exhausted: tuple[str, ...]
    # per counter, never below 0
    remaining: Mapping[str, int]


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else 0


def budget_state(counts: Mapping[str, Any] | None, policy: Policy | None = None) -> BudgetState:
    """Which budgets are used up. `counts` has the keys of BUDGET_KEYS (missing or unusable means 0); a counter at its
    limit is exhausted, because the next one would exceed it. Without a policy the default Budget applies."""
    limits = (policy.budget if policy is not None else Budget()).limits()
    counts = counts if isinstance(counts, Mapping) else {}
    used = {key: _count(counts.get(key)) for key in BUDGET_KEYS}
    return BudgetState(
        exhausted=tuple(key for key in BUDGET_KEYS if used[key] >= limits[key]),
        remaining=MappingProxyType({key: max(0, limits[key] - used[key]) for key in BUDGET_KEYS}),
    )


def _stamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def inflight_count(
    events: Iterable[Mapping[str, Any]] | None, *, now: float, window_s: float = 1200
) -> int:
    """Delegations dispatched and not yet observed, from event dicts `{"kind": "dispatch" | "observe", "id": ..., "ts": ...}`.

    A dispatch counts while no observe with the same id exists and it is younger than `window_s`: an observe that was lost
    (the session died, the hook missed) expires with the window instead of blocking delegation for good. Events without an
    id are paired oldest first. Events that are not mappings, have another kind or have no usable timestamp are ignored.
    """
    cutoff = float(now) - float(window_s)
    dispatched: dict[str, float] = {}
    anonymous: list[float] = []
    observed: set[str] = set()
    anonymous_observed = 0
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        stamp = _stamp(event.get("ts"))
        if stamp is None:
            continue
        ident = event.get("id")
        ident = "" if ident is None else str(ident)
        if event.get("kind") == "dispatch":
            if ident:
                dispatched[ident] = max(stamp, dispatched.get(ident, stamp))
            else:
                anonymous.append(stamp)
        elif event.get("kind") == "observe":
            if ident:
                observed.add(ident)
            else:
                anonymous_observed += 1
    anonymous.sort()
    live = sum(
        1 for ident, stamp in dispatched.items() if ident not in observed and stamp >= cutoff
    )
    return live + sum(1 for stamp in anonymous[anonymous_observed:] if stamp >= cutoff)


# ---- what is enforced and what is only advice --------------------------------------------------------------------------------
# (dimension, level, how): printed by `eng bind check` and `eng status`, pinned by a test, so the product never claims more
# than it does. The launcher, per-client credentials and OS isolation are deployment matters outside this package.
ENFORCEMENT = (
    ("client label", "advisory", "a label for lesson scoping and the handoff; nothing compares it with the session"),
    (
        "repository and worktree",
        "reported at session start",
        "SessionStart names an origin, working-directory or provider mismatch in one line (the provider only when [providers] allow "
        "was changed; it does not compare the worktree: `eng bind check --work ID` does); nothing stops the session",
    ),
    (
        "provider",
        "asked at agent dispatch",
        "when [providers] allow differs from the default (anthropic, headroom), an Agent/Task call on a route outside it asks a "
        "person first; the lead's own requests are not gated",
    ),
    (
        "tools deny",
        "only for delegated agents",
        "any [tools] deny entry refuses every delegated agent whose tools are unknown (every agent that is not an hr-engineering "
        "role or a read-only hr-core agent); the lead's own tools are governed by Claude Code permission rules",
    ),
    (
        "GitHub destination and account",
        "enforced for GitHub writes",
        "`eng sync` refuses a write when [github] repo, origin or the pinned gh account disagree, or the account cannot be read "
        "while one is pinned; the account is neither pinned nor checked by reads (status, pull, ci)",
    ),
    (
        "credentials, OS isolation, CI policy",
        "not enforced by claude-hr",
        "deployment matters of the machine, the launcher and the repository host",
    ),
)  # fmt: skip


def enforcement_rows() -> list[dict[str, str]]:
    return [{"dimension": d, "level": level, "how": how} for d, level, how in ENFORCEMENT]


def enforcement_lines() -> list[str]:
    """The enforced/advisory table as printable lines (one per dimension)."""
    width = max(len(d) for d, _, _ in ENFORCEMENT)
    return [f"  {d:<{width}}  {level}: {how}" for d, level, how in ENFORCEMENT]


# ---- agents that are not the plugin's roles ------------------------------------------------------------------------------------
_PAID_FAMILIES = ("opus", "fable")


def is_escalation_model(model: Any) -> bool:
    """A requested model that counts as paid escalation when an agent other than the architect asks for it."""
    return family_of(model) in _PAID_FAMILIES


# the read-only agents of hr-core (plugins/hr-core/agents/*.md `tools:` lines): their tools are known, so a [tools] deny entry
# that none of them carries must not take the security reviewer away from the project
_KNOWN_AGENT_TOOLS = {
    f"hr-core:{name}": "Read, Grep, Glob"
    for name in ("explorer", "log-triage", "security-reviewer")
}


def check_agent_dispatch(
    policy: Policy | None,
    *,
    model: Any = "",
    counts: Mapping[str, Any] | None = None,
    agent: Any = "",
) -> tuple[str, str]:
    """(code, reason) of the refusal of an Agent/Task call whose agent is not one of the plugin's roles, else ("", "").

    The project bounds apply to every delegate: parallelism, paid escalation (a requested opus or fable model), Fable
    authorization, and [tools] deny. What tools such an agent carries is not visible to the hook, so with a deny list it is
    treated as carrying every tool (the plugin's own roles list theirs). The two counted budgets bind these agents only when
    the project set them itself (Policy.explicit_bounds): the packaged default never refuses an ordinary agent.
    `counts` has the keys of BUDGET_KEYS.
    """
    pol = policy if policy is not None else Policy()
    known = _KNOWN_AGENT_TOOLS.get(str(agent or "").strip().casefold())
    if pol.tools_deny and not (known and role_tools_ok(known, pol)[0]):
        return (
            "tool-denied",
            f"this agent's tools are not known to the hook and the project denies tools ([tools] deny: "
            f"{', '.join(pol.tools_deny)[:120]}). Use an hr-engineering role (their tools are listed), do this in the lead, "
            "or have the owner change the policy in .claude/hr-eng.toml (reviewed like code).",
        )
    paid = is_escalation_model(model)
    if family_of(model) == "fable" and pol.fable != "authorized":
        return (
            "fable-unavailable" if pol.fable == "unavailable" else "fable-not-authorized",
            f'the call asks for Fable and [models] fable is "{pol.fable}": the owner authorizes it in .claude/hr-eng.toml '
            "(reviewed like code)",
        )
    state = budget_state(counts, pol)
    explicit = pol.explicit_bounds()
    if "parallel" in state.exhausted and "parallel" in explicit:
        return (
            "budget-parallel",
            f"{_count((counts or {}).get('parallel'))} delegates are in flight and the project allows "
            f"{pol.budget.max_parallel} at once: wait for one to report back before dispatching another",
        )
    if paid and "escalations" in state.exhausted and "escalations" in explicit:
        return (
            "budget-escalations",
            f"{_count((counts or {}).get('escalations'))} paid escalations are used and the budget allows "
            f"{pol.budget.max_escalations}: decide with the evidence in hand, or have the owner raise [budget] "
            "max_escalations in .claude/hr-eng.toml",
        )
    return "", ""
