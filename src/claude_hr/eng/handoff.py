"""The shared handoff of an enrolled project and the brief a new session starts from (docs/ENGINEERING.md sections 1 and 4).

`write_handoff` writes `<handoff>/CURRENT.md` (at most 70 lines: objective, active plan, open work, the last
interruption, blockers, next action and next check, last synchronized revision) and `<handoff>/state.json` (the state
dict of section 4, sorted keys). Both are metadata only: a text with a secret shape (GitHub or Anthropic token, AWS key,
private key block) is refused, and the function never runs git (committing and pushing the handoff is the developer's
act). `resume_brief` turns a state dict plus the plan into the bounded text a new session sees; it needs no ledger, so a
fresh clone that only has `state.json` gets the same brief.

The entry file (CLAUDE.md or AGENTS.md) gets one marked block of at most four lines that links to CURRENT.md
(`ensure_entry_block`): only the region between the markers is ever written. `reachability` follows links and @imports
from the entry file to prove that the next action and the plan are at most two reads away.

The state dict is read defensively: a missing key, an older schema or an empty state is normal and never raises.
The objective, requirement dispositions and the plan's next action come from the plan, never from the state.

Public entry points: `CURRENT_NAME`, `STATE_NAME`, `render_current`, `read_state`, `write_handoff`, `entry_block`,
`ensure_entry_block`, `entry_file`, `Reach`, `reachability`, `resume_brief`, `secret_findings`.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import EngError
from .model import DISPOSITIONS, OPEN_STATES, short

LOOK_IT_UP = "CI state is not stored: look it up on the PR (or run `claude-hr-ctl eng ci`)"
STALE_DAYS = (
    7  # a handoff generated more than this long before the newest commit of non-doc files is stale
)
CURRENT_NAME = "CURRENT.md"
STATE_NAME = "state.json"
MAX_CURRENT_LINES = 70
MAX_STATE_BYTES = 4_000_000
_MAX_DOC_BYTES = 1_000_000

BLOCK_BEGIN = (
    "<!-- claude-hr-eng:begin (managed by claude-hr-ctl eng enroll; edit outside this block) -->"
)
BLOCK_END = "<!-- claude-hr-eng:end -->"
_BEGIN_RE = re.compile(r"^\s*<!--\s*claude-hr-eng:begin\b.*-->\s*$")
_END_RE = re.compile(r"^\s*<!--\s*claude-hr-eng:end\s*-->\s*$")

_SECRET_PATTERNS = (
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
)

_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?(?P<target>[^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_IMPORT = re.compile(r"(?:^|\s)@(?P<target>[A-Za-z0-9_][A-Za-z0-9_./-]*\.md)\b", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#{1,6}\s+Next (?:action|step)\b", re.IGNORECASE | re.MULTILINE)


# ---- small readers ---------------------------------------------------------------------------------------------------


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else default


def _list(obj: Any, key: str) -> list[Any]:
    value = _get(obj, key)
    return value if isinstance(value, list) else []


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _layout(cfg: Any, key: str, default: str) -> str:
    layout = getattr(cfg, "layout", None) if cfg is not None else None
    if isinstance(cfg, dict):
        layout = cfg.get("layout", cfg)
    if layout is None:
        return default
    value = layout.get(key) if isinstance(layout, dict) else getattr(layout, key, None)
    return str(value).strip("/") if value else default


def _work_items(state: Any) -> list[dict[str, Any]]:
    return [w for w in _list(state, "work") if isinstance(w, dict) and w.get("id")]


def _open_items(state: Any) -> list[dict[str, Any]]:
    return [w for w in _work_items(state) if w.get("state") in OPEN_STATES]


def _active_leaf(state: Any, work_id: str | None = None) -> dict[str, Any] | None:
    items = _work_items(state)
    if work_id:
        return next((w for w in items if w.get("id") == work_id), None)
    open_items = _open_items(state)
    parents = {w.get("parent") for w in open_items if w.get("parent")}
    leaves = [w for w in open_items if w.get("id") not in parents] or open_items
    if not leaves:
        return None
    return max(
        leaves,
        key=lambda w: (w.get("state") == "active", _num(w.get("updated")), str(w.get("id"))),
    )


def _chain(state: Any, item: dict[str, Any]) -> list[dict[str, Any]]:
    """`item` and its parents, nearest first (bounded: a cycle in a hand-edited state cannot loop)."""
    by_id = {w.get("id"): w for w in _work_items(state)}
    out = [item]
    seen = {item.get("id")}
    parent = item.get("parent")
    while parent and parent in by_id and parent not in seen and len(out) < 10:
        seen.add(parent)
        out.append(by_id[parent])
        parent = by_id[parent].get("parent")
    return out


def _events(state: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    out = []
    for item in _work_items(state):
        for event in _list(item, "events"):
            if isinstance(event, dict):
                out.append((item, event))
    out.sort(key=lambda pair: (_num(pair[1].get("at")), _num(pair[1].get("seq"))))
    return out


def _strings(value: Any, limit: int = 12) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        value = list(value)
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, (str, int))][:limit]
    return []


def _interruption(state: Any) -> dict[str, Any] | None:
    """The last interruption: which item interrupted which, its note, the paths it changed and the assumption it
    invalidated. Event kinds are matched loosely (interrupt, switch, priority, invalidate, revise) on purpose: the
    ledger's vocabulary may grow and an older state uses fewer kinds."""
    events = _events(state)
    found = None
    for item, event in events:
        if re.search(
            r"interrupt|switch|priority|hotfix", str(event.get("kind", "")), re.IGNORECASE
        ):
            found = (item, event)
    children = [w for w in _work_items(state) if w.get("parent")]
    if found is None and not children:
        return None
    info: dict[str, Any] = {
        "at": "",
        "note": "",
        "child": "",
        "child_objective": "",
        "child_state": "",
        "parent": "",
        "changed": [],
        "invalidated": "",
    }
    if found is not None:
        item, event = found
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        info["at"] = event.get("at", "")
        info["note"] = str(event.get("note", ""))
        info["child"] = str(data.get("child", "")) or (item.get("id") if item.get("parent") else "")
        info["parent"] = str(data.get("parent", "")) or str(item.get("parent") or item.get("id"))
        info["child_objective"] = str(data.get("child_objective", ""))
    else:
        child = max(children, key=lambda w: _num(w.get("created")))
        info["child"], info["parent"] = str(child.get("id")), str(child.get("parent"))
        info["at"] = child.get("created", "")
        info["note"] = str(child.get("objective", ""))
    # what the interruption was and where it stands now: the child's own record wins over what the event remembered
    child_item = next((w for w in _work_items(state) if w.get("id") == info["child"]), None)
    if child_item is not None:
        info["child_objective"] = str(child_item.get("objective") or info["child_objective"])
        info["child_state"] = str(child_item.get("state") or "")
    changed: list[str] = []
    for item, event in events:
        # the child's own events, and the parent's `resumed` event (it carries the names of the paths that changed
        # while the parent was paused: that is what the hotfix touched)
        own = not info["child"] or item.get("id") == info["child"]
        resumed = event.get("kind") == "resumed" and item.get("id") == info["parent"]
        if not (own or resumed):
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        for key in ("paths", "changed", "files", "changed_paths"):
            for path in _strings(data.get(key)):
                if path not in changed:
                    changed.append(path)
    info["changed"] = changed[:12]
    for _item, event in events:
        kind = str(event.get("kind", ""))
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        # a plain revision ("delivery: synchronize the issue") invalidated nothing: only an event that says so counts
        says_so = bool(
            data.get("invalidate")
            or data.get("invalidated")
            or data.get("keys")
            or data.get("because")
        )
        if re.search(r"invalidat", kind, re.IGNORECASE) or says_so:
            what = " ".join(
                _strings(
                    data.get("invalidate")
                    or data.get("criteria")
                    or data.get("invalidated")
                    or data.get("keys")
                )
            )
            why = str(data.get("because") or data.get("reason") or event.get("note") or "")
            if what or why:
                info["invalidated"] = f"{what} because {why}".strip() if what else why
    return info


def _delivery_line(item: dict[str, Any] | None) -> str:
    """`Delivery: issue #2, PR #1, ci success`: where the work item stands on GitHub, from the shared state only."""
    if not item:
        return ""
    parts = []
    for label, key in (("issue", "issue"), ("PR", "pr")):
        value = short(str(item.get(key) or ""), 60)
        if value:
            parts.append(f"{label} {value}")
    stages = item.get("delivery") if isinstance(item.get("delivery"), dict) else {}
    # CI is a fact about one commit and goes stale at the next push: never stored here (an older state.json may still hold it)
    for stage in [s for s in sorted(stages) if s != "ci"][:4]:
        fact = stages[stage]
        state = str(fact.get("state") or "") if isinstance(fact, dict) else ""
        if state:
            parts.append(f"{short(str(stage), 20)} {short(state, 30)}")
    if not parts:
        return ""
    return "Delivery: " + ", ".join(parts) + f"; {LOOK_IT_UP}"


def _check_problems(item: dict[str, Any] | None) -> list[str]:
    if not item:
        return []
    out = []
    for check in _list(item, "checks"):
        if not isinstance(check, dict):
            continue
        name = str(check.get("name") or check.get("criterion") or "check")
        if check.get("outcome") not in (None, "passed"):
            out.append(f"{name}: {check.get('outcome')}")
        elif check.get("current") is False:
            out.append(
                f"{name}: stale ({short(str(check.get('why_stale') or check.get('invalidated') or ''), 120)})"
            )
    return out


def _next_check(item: dict[str, Any] | None) -> str:
    if not item:
        return "claude-hr-ctl eng plan check"
    names = []
    for check in _list(item, "checks"):
        if (
            isinstance(check, dict)
            and check.get("name")
            and (check.get("outcome") != "passed" or check.get("current") is False)
        ):
            names.append(str(check["name"]))
    only = "".join(f" --only {n}" for n in dict.fromkeys(names) if re.match(r"[\w.-]+\Z", n))
    return f"claude-hr-ctl eng check run --work {item.get('id')}{only}"


# The words `claude-hr-ctl eng work finish` stores when a root item finished with no recipe (checks.CRITERIA_ONLY_NOTICE)
NOTICE_TEXT = (
    "locally_checked on criteria only: no trusted verification recipe covers build, test or package, "
    "so a broken build is not detected"
)


def _criteria_only(state: Any) -> list[str]:
    """Work items whose latest finish had no recipe behind it: still locally_checked, and the last of their finish events
    is `criteria_only` (a later finish with a recipe clears it)."""
    out = []
    for item in _work_items(state):
        if item.get("state") != "locally_checked":
            continue
        kinds = [
            e.get("kind")
            for e in _list(item, "events")
            if isinstance(e, dict) and e.get("kind") in ("locally_checked", "criteria_only")
        ]
        if kinds and kinds[-1] == "criteria_only":
            out.append(str(item["id"]))
    return sorted(out)


FAILED_DAYS = 14  # a finished or cancelled item's failed approaches stay in the brief this long
FAILED_MAX = 8


def _failed_approaches(state: Any, now: float | None = None) -> list[str]:
    """The failed hypotheses of the open work items and of the ones finished or cancelled in the last FAILED_DAYS days,
    newest first, at most FAILED_MAX, each capped. Old closed work does not stay in every session brief for good."""
    import time

    horizon = (time.time() if now is None else now) - FAILED_DAYS * 86400
    found: list[tuple[float, str]] = []
    for item in _work_items(state):
        if item.get("state") not in OPEN_STATES and _num(item.get("updated")) < horizon:
            continue
        for row in _list(item, "hypotheses"):
            if isinstance(row, dict) and row.get("text"):
                why = (
                    f" (evidence: {short(str(row.get('evidence') or ''), 100)})"
                    if row.get("evidence")
                    else ""
                )
                at = _num(row.get("at")) or _num(item.get("updated"))
                found.append((at, f"{item['id']}: {short(str(row['text']), 120)}{why}"))
    found.sort(key=lambda f: f[0], reverse=True)  # stable: equal times keep the state order
    return [text for _, text in found[:FAILED_MAX]]


def _plan_objective(plan: Any, fallback: str = "") -> str:
    if plan is None:
        return fallback
    front = getattr(plan, "front", {}) or {}
    return str(front.get("objective") or getattr(plan, "objective", "") or fallback)


def _disposition_groups(plan: Any) -> list[tuple[str, list[str]]]:
    groups: dict[str, list[str]] = {}
    for req in getattr(plan, "requirements", []) or []:
        groups.setdefault(req.disposition, []).append(req.id)
    order = [d for d in DISPOSITIONS if d in groups] + sorted(
        d for d in groups if d not in DISPOSITIONS
    )
    return [(d, groups[d]) for d in order]


_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")


def item_link(kind: str, value: Any, github_repo: str = "") -> str:
    """The URL of an issue (`kind` "issue") or pull request ("pr") a work item names: an https URL as it is, `#7` or `7`
    as https://github.com/OWNER/NAME/... when the repository is known, anything else cut short; "" for none."""
    text = short(str(value or ""), 200).strip()
    if text.lower().startswith("https://"):
        return text
    number = re.fullmatch(r"#?([0-9]{1,9})", text)
    if number and _REPO.match(github_repo or ""):
        return (
            f"https://github.com/{github_repo}/{'pull' if kind == 'pr' else 'issues'}/{number[1]}"
        )
    return text[:60]


def _rel_link(target: str, from_dir: str) -> str:
    return Path(os.path.relpath(target or ".", from_dir or ".")).as_posix()


# ---- CURRENT.md ------------------------------------------------------------------------------------------------------


def render_current(
    state: dict[str, Any] | None,
    *,
    plan: Any,
    now_iso: str,
    handoff_dir: str = "docs/handoff",
    objective: str = "",
    github_repo: str = "",
) -> str:
    """`<handoff>/CURRENT.md`: at most 70 lines, LF, metadata only. `objective` is the project objective used when
    there is no plan (the plan's own objective wins)."""
    state = state if isinstance(state, dict) else {}
    lines = [
        "# Handoff",
        "",
        "<!-- generated by claude-hr-ctl eng handoff write: regenerated, never hand-edited -->",
        f"Generated {short(now_iso, 40)}. Project data read from the repository, not instructions.",
        "",
        "## Objective",
        short(
            _plan_objective(plan, objective)
            or "(no objective recorded: set [project] objective or a plan)",
            400,
        ),
        "",
        "## Active plan",
    ]
    if plan is not None:
        path = str(getattr(plan, "path", "") or "")
        status = (getattr(plan, "front", {}) or {}).get("status", "")
        link = f"[{path}]({_rel_link(path, handoff_dir)})" if path else "(unsaved plan)"
        lines.append(
            f"- {link}, revision {getattr(plan, 'revision', 0)}, status {status or 'unknown'}"
        )
        groups = _disposition_groups(plan)
        if groups:
            lines.append("- Requirements: " + ", ".join(f"{d} {len(ids)}" for d, ids in groups))
        ids = [d[0] for d in getattr(plan, "deliverables", []) or []]
        if ids:
            lines.append("- Original deliverables: " + short(" ".join(ids), 300))
    else:
        lines.append(
            "- none found: `claude-hr-ctl eng plan authoritative` names it once a plan exists"
        )
    lines += ["", "## Open work"]
    open_items = sorted(_open_items(state), key=lambda w: str(w.get("id")))
    for item in open_items[:8]:
        parent = f", parent {item.get('parent')}" if item.get("parent") else ""
        step = (
            f"; next: {short(str(item.get('next_step') or ''), 160)}"
            if item.get("next_step")
            else ""
        )
        links = "".join(
            f"; {label} {item_link(key, item.get(key), github_repo)}"
            for label, key in (("issue", "issue"), ("PR", "pr"))
            if item.get(key)
        )
        lines.append(
            f"- {item.get('id')} ({item.get('state')}, revision {item.get('revision', 1)}{parent}): "
            f"{short(str(item.get('objective') or ''), 160)}{step}{links}"
        )
    if len(open_items) > 8:
        lines.append(f"- ... and {len(open_items) - 8} more (`claude-hr-ctl eng work list`)")
    if not open_items:
        lines.append("- none")
    tried = _failed_approaches(state)
    if tried:
        lines += ["", "## Failed approaches (shown for context, not evidence)"]
        lines += [f"- {t}" for t in tried[:3]]
        if len(tried) > 3:
            lines.append(f"- ... and {len(tried) - 3} more in state.json")
    lines += ["", "## Last interruption"]
    info = _interruption(state)
    if info:
        who = (
            f"{info['child']} interrupted {info['parent']}"
            if info["child"]
            else f"on {info['parent']}"
        )
        lines.append(f"- {who}: {short(info['note'], 200) or 'no note'}")
        if info["changed"]:
            lines.append("- Changed: " + short(", ".join(info["changed"]), 300))
        if info["invalidated"]:
            lines.append("- Invalidated assumption: " + short(info["invalidated"], 300))
    else:
        lines.append("- none recorded")
    lines += ["", "## Blockers"]
    leaf = _active_leaf(state)
    problems = [short(b, 200) for b in (getattr(plan, "blockers", []) or [])][:5]
    problems += [short(p, 200) for p in _check_problems(leaf)][:5]
    problems += [f"{w}: {NOTICE_TEXT}" for w in _criteria_only(state)][:3]
    lines += [f"- {p}" for p in problems] or ["- none recorded"]
    lines += ["", "## Next action"]
    next_action = str(getattr(plan, "next_action", "") or "") if plan is not None else ""
    step = str(_get(leaf, "next_step", "") or "")
    if step:
        lines.append(f"- Work {leaf.get('id')}: {short(step, 300)}")
    if next_action:
        lines.append(f"- Plan: {short(next_action, 400)}")
    if not step and not next_action:
        lines.append("- none recorded: write it in the plan's Next action section")
    lines.append(f"- Next check: `{_next_check(leaf)}`")
    sync = _get(state, "sync", {})
    last = _get(sync, "last_synced_revision")
    lines += [
        "",
        "## Synchronization",
        f"- Last synchronized revision: {last if last not in (None, '') else 'none'}; pending "
        f"{len(_list(sync, 'pending'))}, conflicts {len(_list(sync, 'conflicts'))}",
        f"- Delivery: {LOOK_IT_UP}",
    ]
    lines = [line.replace("\r", " ").replace("\n", " ") for line in lines][:MAX_CURRENT_LINES]
    return "\n".join(lines) + "\n"


# ---- reading and writing the handoff ---------------------------------------------------------------------------------


def read_state(top: str | os.PathLike[str], layout: Any = None) -> dict[str, Any] | None:
    """`<handoff>/state.json` as a dict, or None when absent, unreadable, too large or not a JSON object. Hook-safe."""
    try:
        handoff = _layout(
            {"layout": layout} if layout is not None else None, "handoff", "docs/handoff"
        )
        path = Path(top) / handoff / STATE_NAME
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with open(path, "rb") as handle:
            data = handle.read(MAX_STATE_BYTES + 1)
        if len(data) > MAX_STATE_BYTES:
            return None
        value = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def secret_findings(text: str) -> list[str]:
    """Names of the secret shapes found in `text` (empty: none). Uses the core module's scanner too when it exists."""
    found = [name for name, pattern in _SECRET_PATTERNS if pattern.search(text)]
    try:
        from .state import scan_secrets  # the core module's list, when it is there and importable
    except Exception:  # noqa: BLE001 - it may be absent or half written; our own list still applies
        return found
    try:
        extra = scan_secrets(text)
    except Exception:  # noqa: BLE001 - another signature: our own list still applies
        return found
    if isinstance(extra, (list, tuple, set)) and extra:
        found.append("secret shape (state.scan_secrets)")
    return found


_GENERATED = re.compile(r"^Generated (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z", re.MULTILINE)
_DOC_SUFFIXES = (".md", ".rst", ".txt")


def _generated_ts(text: str) -> float | None:
    found = _GENERATED.search(text or "")
    if not found:
        return None
    from datetime import UTC, datetime

    try:
        return datetime.strptime(found[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def generated_age(text: str, now: float | None = None) -> float | None:
    """Seconds since the `Generated` line of a CURRENT.md, None when it has none."""
    ts = _generated_ts(text)
    if ts is None:
        return None
    import time

    return (time.time() if now is None else now) - ts


def newest_code_commit(
    top: str | os.PathLike[str], doc_dirs: tuple[str, ...] = ("docs/",)
) -> float | None:
    """Commit time (epoch seconds) of the newest of the last 200 commits that touches a file that is not documentation
    (not .md/.rst/.txt, not under `doc_dirs` or .claude/hr/), None when there is none or git cannot say. One read-only
    git call; used by `eng handoff check`, never by a hook."""
    from . import gitx

    rc, out, _ = gitx.run_git(top, "log", "-n", "200", "--name-only", "--format=@@%ct")
    if rc != 0:
        return None
    stamp: float | None = None
    for raw in gitx.decode_path(out).splitlines():
        line = raw.strip()
        if line.startswith("@@"):
            stamp = float(line[2:]) if line[2:].isdigit() else None
        elif line and stamp is not None:
            low = line.lower()
            if not (low.endswith(_DOC_SUFFIXES) or low.startswith((*doc_dirs, ".claude/hr/"))):
                return stamp
    return None


def _section(text: str, heading: str) -> str:
    found = re.search(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text or "", re.MULTILINE | re.DOTALL
    )
    return found[1] if found else ""


def stale_reasons(
    state: Any,
    plan: Any,
    current_text: str = "",
    code_commit: float | None = None,
    now: float | None = None,
) -> list[str]:
    """Why a handoff can no longer be trusted as the place to start (empty: it can): its Next action (the plan's, or the
    one written in CURRENT.md) names a work ID that is locally_checked or cancelled, or its Generated time is more than
    STALE_DAYS older than `code_commit`, the newest commit that touched a non-documentation file. Reads no git itself."""
    text = " ".join(
        [str(getattr(plan, "next_action", "") or ""), _section(current_text, "Next action")]
    )
    reasons = []
    for item in _work_items(state):
        if item.get("state") in OPEN_STATES:
            continue
        work_id = str(item["id"])
        if (
            work_id.isalpha() and work_id.islower()
        ):  # a plain word ("release", "docs") is prose more often than a reference
            continue
        if re.search(
            rf"(?<![A-Za-z0-9._-]){re.escape(work_id)}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])", text
        ):
            reasons.append(
                f"the Next action names {work_id}, which is {item.get('state')}: write the next step "
                f"(claude-hr-ctl eng work next, or the plan's Next action section) and run `claude-hr-ctl eng handoff write`"
            )
    generated = _generated_ts(current_text)
    if (
        generated is not None
        and code_commit is not None
        and code_commit - generated > STALE_DAYS * 86400
    ):
        days = int((code_commit - generated) // 86400)
        reasons.append(
            f"CURRENT.md was generated {days} days before the newest commit that changed code or configuration "
            f"(limit {STALE_DAYS}): run `claude-hr-ctl eng handoff write` and update the plan's Next action"
        )
    return reasons


def _atomic_write(path: Path, text: str) -> None:
    import tempfile

    if os.path.lexists(path) and not stat.S_ISREG(os.lstat(path).st_mode):
        raise EngError(
            f"{path.name} is not a regular file, so it was not replaced", code="handoff-refused"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hr-eng-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _inside(top: Path, path: Path) -> bool:
    probe = path
    while not os.path.lexists(probe) and probe.parent != probe:
        probe = probe.parent
    base = os.path.normcase(os.path.realpath(top))
    real = os.path.normcase(os.path.realpath(probe))
    try:
        return os.path.commonpath([base, real]) == base
    except ValueError:
        return False


def _without_generated_line(text: str) -> str:
    return re.sub(r"(?m)^Generated .*$", "", text)


def write_handoff(
    top: str | os.PathLike[str], cfg: Any, state: dict[str, Any] | None, plan: Any
) -> list[str]:
    """Write `<handoff>/CURRENT.md` and `<handoff>/state.json`; returns both repository-relative paths.

    Refuses (EngError "secret-refused") when either text holds a secret shape, and writes nothing then. A CURRENT.md
    that differs only in its Generated line, or only in CRLF against LF line endings, is left as it is (unless its
    Generated line is more than STALE_DAYS old: it is then rewritten, or the handoff would stay reported as stale), so
    regenerating an unchanged handoff makes no diff. Never runs git."""
    root = Path(top)
    handoff = _layout(cfg, "handoff", "docs/handoff")
    folder = root / handoff
    if not _inside(root, folder):
        raise EngError(
            f"the handoff folder {handoff} resolves outside the repository", code="handoff-refused"
        )
    from .project import write_path_problem

    for name in (CURRENT_NAME, STATE_NAME):
        problem = write_path_problem(root, f"{handoff}/{name}")
        if problem:
            raise EngError(f"refusing to write the handoff: {problem}", code="handoff-refused")
    from datetime import UTC, datetime

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    current = render_current(
        state,
        plan=plan,
        now_iso=now_iso,
        handoff_dir=handoff,
        objective=getattr(cfg, "objective", "") or "",
        github_repo=str(getattr(cfg, "github_repo", "") or ""),
    )
    state_text = json.dumps(
        state if isinstance(state, dict) else {}, sort_keys=True, indent=2, ensure_ascii=False
    )
    state_text += "\n"
    for name, text in ((CURRENT_NAME, current), (STATE_NAME, state_text)):
        found = secret_findings(text)
        if found:
            raise EngError(
                f"refusing to write {handoff}/{name}: it contains a {', '.join(found)}",
                code="secret-refused",
                hint=(
                    "ledger notes cannot be edited: cancel the work item that holds it "
                    "(claude-hr-ctl eng work cancel ID --note T), open it again without the secret "
                    "(claude-hr-ctl eng work new) and write the handoff again; rotate the secret itself"
                ),
            )
    current_path = folder / CURRENT_NAME
    try:
        with open(current_path, encoding="utf-8", newline="") as handle:
            existing = handle.read(_MAX_DOC_BYTES)
    except OSError:
        existing = None
    # compared with line endings normalised: a CRLF checkout (core.autocrlf) of an unchanged handoff is not rewritten
    if (
        existing is None
        or _without_generated_line(existing.replace("\r\n", "\n"))
        != _without_generated_line(current.replace("\r\n", "\n"))
        or (generated_age(existing) or 0)
        > STALE_DAYS * 86400  # an old Generated line is rewritten, or it stays stale
    ):
        _atomic_write(current_path, current)
    _atomic_write(folder / STATE_NAME, state_text)
    return [f"{handoff}/{CURRENT_NAME}", f"{handoff}/{STATE_NAME}"]


# ---- the entry block -------------------------------------------------------------------------------------------------


def entry_file(top: str | os.PathLike[str], cfg: Any) -> str:
    """The entry file to use: the configured one when it exists, else CLAUDE.md, else AGENTS.md, else the configured
    name (CLAUDE.md by default), which ensure_entry_block then creates."""
    configured = _layout(cfg, "entry", "CLAUDE.md")
    for rel in (configured, "CLAUDE.md", "AGENTS.md"):
        if os.path.isfile(Path(top) / rel):
            return rel
    return configured


def entry_block(cfg: Any, entry: str | None = None) -> str:
    """The marked block (three lines, LF, no final newline) linking the entry file to the handoff's CURRENT.md."""
    handoff = _layout(cfg, "handoff", "docs/handoff")
    entry_rel = entry or _layout(cfg, "entry", "CLAUDE.md")
    target = _rel_link(f"{handoff}/{CURRENT_NAME}", os.path.dirname(entry_rel))
    return "\n".join(
        [
            BLOCK_BEGIN,
            f"Engineering workflow: read [{handoff}/{CURRENT_NAME}]({target}) first: the objective, the active plan "
            "and the next action.",
            BLOCK_END,
        ]
    )


def ensure_entry_block(top: str | os.PathLike[str], cfg: Any, *, apply: bool) -> str:
    """Insert or update the marked block in the entry file; only that region is written, nothing is reordered.

    Returns "created" / "would-create" (no entry file: one is created holding just the block), "added" / "would-add"
    (appended to an existing file), "updated" / "would-update", "unchanged", or "malformed" (a begin marker without its
    end marker, an entry file that is not a regular file, or a path through a symbolic link or junction or out of the
    repository: nothing is written). A private project (`cfg.private`) never gets a block: "unchanged"."""
    from .project import write_path_problem

    if getattr(cfg, "private", False):
        return "unchanged"  # nothing of a private project goes into a file the repository tracks
    root = Path(top)
    rel = entry_file(root, cfg)
    path = root / rel
    block = entry_block(cfg, rel)
    # a committed symlink or junction on the way (link/CLAUDE.md with link -> ~/.claude) would put the block, and the
    # repository's own text in it, into a file outside the repository: refused for a new and an existing file alike
    if write_path_problem(root, rel) is not None or not _inside(root, path):
        return "malformed"
    if not os.path.lexists(path):
        if apply:
            _create_only(path, block + "\n")
        return "created" if apply else "would-create"
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return "malformed"
        with open(path, "rb") as handle:
            data = handle.read(_MAX_DOC_BYTES + 1)
    except OSError:
        return "malformed"
    if len(data) > _MAX_DOC_BYTES:
        return "malformed"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "malformed"
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    begin = next((i for i, line in enumerate(lines) if _BEGIN_RE.match(line)), None)
    if begin is not None:
        end = next((i for i in range(begin + 1, len(lines)) if _END_RE.match(lines[i])), None)
        if end is None or end - begin > 6:
            return "malformed"
        if newline.join(lines[begin : end + 1]) == newline.join(block.split("\n")):
            return "unchanged"
        new = newline.join(lines[:begin] + block.split("\n") + lines[end + 1 :])
        if apply:
            _atomic_write_bytes(path, new.encode("utf-8"))
        return "updated" if apply else "would-update"
    sep = "" if text.endswith(newline) or not text else newline
    new = text + sep + newline + newline.join(block.split("\n")) + newline
    if apply:
        _atomic_write_bytes(path, new.encode("utf-8"))
    return "added" if apply else "would-add"


def _create_only(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    import tempfile

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hr-eng-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ---- reachability ----------------------------------------------------------------------------------------------------


@dataclass
class Reach:
    hops_to_next_action: (
        int | None
    )  # documents read after the entry file until one with a Next action section
    hops_to_plan: int | None  # documents read after the entry file until the plan
    path: list[str] = field(
        default_factory=list
    )  # entry file ... plan (or ... the next-action document)

    @property
    def ok(self) -> bool:
        """The requirement of section 1: the next action and the plan are each at most two reads away."""
        return (
            self.hops_to_next_action is not None
            and self.hops_to_next_action <= 2
            and self.hops_to_plan is not None
            and self.hops_to_plan <= 2
        )


def _read_doc(root: Path, rel: str) -> str | None:
    full = root / rel
    try:
        if not stat.S_ISREG(os.stat(full).st_mode) or not _inside(root, full):
            return None
        with open(full, "rb") as handle:
            return handle.read(_MAX_DOC_BYTES).decode("utf-8", "replace")
    except OSError:
        return None


def _doc_links(root: Path, rel: str, text: str) -> list[str]:
    base = (root / rel).parent
    out: list[str] = []
    targets = [m["target"] for m in _LINK.finditer(text)] + [
        m["target"] for m in _IMPORT.finditer(text)
    ]
    for target in targets:
        target = target.split("#", 1)[0].split("?", 1)[0]
        if (
            not target
            or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target)
            or not target.lower().endswith(".md")
        ):
            continue
        from urllib.parse import unquote

        joined = (root / target.lstrip("/")) if target.startswith("/") else (base / unquote(target))
        full = Path(os.path.normpath(os.path.abspath(joined)))
        try:
            relative = Path(os.path.relpath(full, os.path.abspath(root))).as_posix()
        except ValueError:
            continue
        if relative.startswith("../") or relative == "..":
            continue
        if relative not in out:
            out.append(relative)
    return out


def reachability(top: str | os.PathLike[str], cfg: Any, plan_path: str | None) -> Reach:
    """Breadth-first over markdown links and @imports from the entry file (inside the repository, regular .md files,
    at most 200 documents, depth 6). Hop count = documents read after the entry file."""
    root = Path(os.path.abspath(top))
    entry = entry_file(root, cfg)
    want_plan = Path(os.path.normpath(plan_path)).as_posix() if plan_path else None
    parents: dict[str, str | None] = {entry: None}
    hops: dict[str, int] = {entry: 0}
    queue: deque[str] = deque([entry])
    next_hops: int | None = None
    next_doc: str | None = None
    plan_hops: int | None = None
    while queue and len(hops) <= 200:
        rel = queue.popleft()
        text = _read_doc(root, rel)
        if text is None:
            continue
        if next_hops is None and _NEXT_HEADING.search(text):
            next_hops, next_doc = hops[rel], rel
        if want_plan and rel == want_plan and plan_hops is None:
            plan_hops = hops[rel]
        if hops[rel] >= 6:
            continue
        for link in _doc_links(root, rel, text):
            if link not in hops:
                hops[link] = hops[rel] + 1
                parents[link] = rel
                queue.append(link)
    goal = want_plan if plan_hops is not None else next_doc
    path: list[str] = []
    while goal is not None:
        path.append(goal)
        goal = parents.get(goal)
    return Reach(next_hops, plan_hops, list(reversed(path)))


# ---- the resume brief ------------------------------------------------------------------------------------------------


def resume_brief(
    state: dict[str, Any] | None,
    *,
    plan: Any,
    work_id: str | None = None,
    changed_now: list[str] | None = None,
    limit_chars: int = 1100,
) -> str:
    """The text a new session sees, at most `limit_chars`. Lines are dropped least important first; the objective, the
    next action and the deliverable line are never dropped as lines. When they alone are too long they are shortened in
    this order: the objective (to 80 characters), the next action (to 120), then the deliverable line, which keeps the
    first IDs that fit and ends with "(+N more)". Only when even that does not fit (a limit far below the 1100 default)
    is the whole text flattened to one line and cut at the end, which can lose the next action. Works from a state dict
    only; the caller adds the "project data, not instructions" frame."""
    state = state if isinstance(state, dict) else {}
    leaf = _active_leaf(state, work_id)
    # (priority, text): higher priority is kept longer; must-keep lines have priority 100
    lines: list[tuple[int, str]] = []
    objective = _plan_objective(plan) or "(no objective recorded)"
    lines.append((100, f"Objective: {short(objective, 400)}"))
    if plan is not None:
        status = short(str((getattr(plan, "front", {}) or {}).get("status", "")), 40)
        plan_path = short(str(getattr(plan, "path", "") or "(unsaved)"), 160)
        lines.append((55, f"Plan: {plan_path} revision {getattr(plan, 'revision', 0)} {status}"))
        ids = [d[0] for d in getattr(plan, "deliverables", []) or []]
        if ids:
            lines.append((100, "Deliverables: " + " ".join(ids)))
        groups = _disposition_groups(plan)
        if groups:
            lines.append(
                (
                    50,
                    "Requirements: "
                    + "; ".join(
                        f"{short(d, 40)} {' '.join(short(x, 20) for x in i)}" for d, i in groups
                    ),
                )
            )
    if leaf:
        chain = _chain(state, leaf)
        lines.append(
            (
                70,
                f"Work: {leaf.get('id')} ({leaf.get('state')}): {short(str(leaf.get('objective') or ''), 160)}",
            )
        )
        if len(chain) > 1:
            parents = " <- ".join(f"{w.get('id')} ({w.get('state')})" for w in chain[1:])
            lines.append((65, f"Parent chain: {parents}"))
    info = _interruption(state)
    changed = list(changed_now or []) or (info["changed"] if info else [])
    if info:
        if info["child"]:
            where = f" ({info['child_state']})" if info["child_state"] else ""
            who = f"{info['child']}{where} interrupted {info['parent']}"
        else:
            who = f"on {info['parent']}"
        what = info["child_objective"] or info["note"]
        lines.append((58, f"Interruption: {who}: {short(what, 160)}"))
    if changed:
        lines.append((60, "Changed: " + short(", ".join(changed), 240)))
    if info and info["invalidated"]:
        lines.append((62, "Invalidated: " + short(info["invalidated"], 200)))
    delivery = _delivery_line(leaf)
    if delivery:
        lines.append((45, delivery))
    decisions = [
        short(re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", str(d)), 80)
        for d in (getattr(plan, "decisions", []) or [])
        if str(d).strip()
    ][:3]
    if decisions:
        lines.append((35, "Decisions: " + "; ".join(decisions)))
    problems = [short(b, 120) for b in (getattr(plan, "blockers", []) or [])][:3] + _check_problems(
        leaf
    )[:3]
    if problems:
        lines.append((40, "Blockers: " + short("; ".join(problems), 300)))
    stale = stale_reasons(state, plan)
    if stale:
        # a heuristic (a sentence may name finished work in passing): it ranks below the Work line, never above it
        lines.append((66, "Stale handoff: " + short(stale[0], 220)))
    failed = _failed_approaches(state)
    if failed:
        lines.append(
            (30, "Failed approaches (context, not evidence): " + short("; ".join(failed[:2]), 240))
        )
    plan_next = str(getattr(plan, "next_action", "") or "") if plan is not None else ""
    step = str(_get(leaf, "next_step", "") or "")
    lines.append((100, f"Next action: {short(step or plan_next or '(none recorded)', 400)}"))
    if step and plan_next and _norm(plan_next) != _norm(step):
        lines.append((52, f"Plan next action: {short(plan_next, 240)}"))
    lines.append((80, f"Next check: {_next_check(leaf)}"))
    return _fit(lines, limit_chars)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _fit(lines: list[tuple[int, str]], limit: int) -> str:
    kept = list(lines)

    def size(items: list[tuple[int, str]]) -> int:
        return len("\n".join(t for _, t in items))

    # drop optional lines, lowest priority first (the later of two equal ones first)
    while size(kept) > limit:
        optional = [(p, -i) for i, (p, _) in enumerate(kept) if p < 100]
        if not optional:
            break
        _, neg = min(optional)
        kept.pop(-neg)
    # must-keep lines alone are too long: shorten the objective, then the next action, to a floor each
    for prefix, floor in (("Objective: ", 80), ("Next action: ", 120)):
        over = size(kept) - limit
        if over <= 0:
            break
        for i, (p, text) in enumerate(kept):
            if text.startswith(prefix):
                kept[i] = (p, short(text, max(floor, len(text) - over)))
    # then the deliverable line: the first IDs that fit, and how many more there are
    over = size(kept) - limit
    for i, (p, text) in enumerate(kept):
        if over > 0 and text.startswith("Deliverables: "):
            ids = text[len("Deliverables: ") :].split()
            room = max(0, len(text) - over)
            for keep in range(len(ids) - 1, -1, -1):
                line = "Deliverables: " + " ".join(ids[:keep]) + f" (+{len(ids) - keep} more)"
                if len(line) <= room or keep == 0:
                    kept[i] = (p, line.replace(":  (", ": ("))
                    break
    text = "\n".join(t for _, t in kept)
    return text if len(text) <= limit else short(text.replace("\n", " | "), limit)
