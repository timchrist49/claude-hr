"""Enroll a repository in the engineering workflow (`claude-hr-ctl eng enroll`, docs/ENGINEERING.md section 1).

Enrollment reuses what the project already has: `detect_layout` finds its plans and decisions folders and its entry
file (CLAUDE.md or AGENTS.md) and records them in `[layout]`. `plan_enrollment` lists the files it would create
(the same `initrepo.Action` values as `claude-hr-ctl init-repo`, group "eng"), each marked `exists` when something is
already there; `apply_enrollment` creates only the absent ones and then adds the marked entry block. Nothing is ever
overwritten, a second run changes nothing, and nothing here runs git or talks to the network: `[github] repo` stays
empty unless the person passes one (the github.com `origin`, when there is one, only appears in the notes).

Public entry points: `detect_layout`, `plan_enrollment`, `apply_enrollment`, `EnrollResult`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .. import initrepo, paths
from . import handoff, plan
from .errors import EngError
from .project import (
    CONFIG_REL,
    Layout,
    default_project,
    detected_origin_repo,
    load_project,
    render_project,
    write_path_problem,
)

GROUP = "eng"
PLANS_CANDIDATES = ("docs/plans", "doc/plans", "plans", "docs/plan")
DECISIONS_CANDIDATES = ("docs/decisions", "docs/adr", "doc/adr", "adr", "doc/decisions")
TEMPLATE_NAME = "_template-initiative.md"
_CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


def _is_dir(top: Path, rel: str) -> bool:
    return os.path.isdir(top / rel) and not os.path.islink(top / rel)


def detect_layout(top: str | os.PathLike[str]) -> dict[str, str]:
    """The five layout paths for the project at `top`, reusing its existing folders and entry file."""
    root = Path(top)
    plans = next((p for p in PLANS_CANDIDATES if _is_dir(root, p)), None)
    decisions = next((p for p in DECISIONS_CANDIDATES if _is_dir(root, p)), None)
    # a project that keeps its documentation in doc/ (and has no docs/) gets the new folders there too
    docs = "doc" if not _is_dir(root, "docs") and _is_dir(root, "doc") else "docs"
    if os.path.isfile(root / "CLAUDE.md"):
        entry = "CLAUDE.md"
    elif os.path.isfile(root / "AGENTS.md"):
        entry = "AGENTS.md"
    else:
        entry = "CLAUDE.md"
    return {
        "plans": plans or f"{docs}/plans",
        "decisions": decisions or f"{docs}/decisions",
        "handoff": f"{docs}/handoff",
        "lessons": f"{docs}/lessons",
        "entry": entry,
    }


def _data(name: str) -> str:
    text = (paths.package_data_dir() / "eng" / name).read_text(encoding="utf-8")
    return text.replace("\r\n", "\n")


def _repo_template(name: str) -> str:
    text = (paths.package_data_dir() / "repo-template" / name).read_text(encoding="utf-8")
    return text.replace("\r\n", "\n")


def _action(root: Path, rel: str, content: str) -> initrepo.Action:
    return initrepo.Action(rel, content, os.path.lexists(root / rel), GROUP)


def _codeowners_covers(root: Path) -> bool:
    for rel in _CODEOWNERS:
        try:
            with open(root / rel, encoding="utf-8", errors="replace") as handle:
                text = handle.read(200_000)
        except OSError:
            continue
        rules = [
            line.split()[0]
            for line in text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        wanted = {"hr-eng.toml", "hr-verify.toml"}
        covered = {
            name
            for name in wanted
            for rule in rules
            if rule
            in (
                "*",
                "/*",
                "/.claude/",
                ".claude/",
                "/.claude/*",
                ".claude/*",
                "/.claude/**",
                ".claude/**",
            )
            or rule.rstrip("/").endswith(name)
        }
        if covered == wanted:
            return True
    return False


def _stub_current(root: Path, cfg, layout: Layout) -> str:
    active = None
    try:
        rel = plan.authoritative_plan(root, layout)
        if rel:
            active = plan.load_plan(root, rel)
    except (EngError, OSError):
        active = None
    return handoff.render_current(
        {},
        plan=active,
        now_iso=date.today().isoformat(),
        handoff_dir=layout.handoff,
        objective=cfg.objective,
    )


def plan_enrollment(
    top: str | os.PathLike[str], *, client: str | None = None, github_repo: str | None = None
) -> tuple[list[initrepo.Action], list[str]]:
    """The files an enrollment of `top` would create and notes for the person. Reads only; never writes.

    A project already enrolled keeps its own configuration: its layout is used and the config action is `exists`."""
    root = Path(top)
    notes: list[str] = []
    existing = None
    if os.path.lexists(root / CONFIG_REL):
        try:
            existing = load_project(root)
        except EngError as exc:
            notes.append(
                f"eng: {CONFIG_REL} exists but is invalid ({exc}); it is kept, fix it by hand"
            )
    if existing is not None:
        cfg = existing
    else:
        cfg = default_project(
            root, client=client, github_repo=github_repo, layout=detect_layout(root)
        )
    layout = cfg.layout
    actions = [_action(root, CONFIG_REL, render_project(cfg))]
    current_rel = f"{layout.handoff}/{handoff.CURRENT_NAME}"
    actions.append(
        _action(
            root,
            current_rel,
            "" if os.path.lexists(root / current_rel) else _stub_current(root, cfg, layout),
        )
    )
    actions.append(_action(root, f"{layout.handoff}/README.md", _data("handoff-README.md")))
    actions.append(_action(root, f"{layout.lessons}/README.md", _data("lessons-README.md")))
    plans_existed = _is_dir(root, layout.plans)
    decisions_existed = _is_dir(root, layout.decisions)
    if not plans_existed:
        actions.append(
            _action(root, f"{layout.plans}/README.md", _repo_template("docs/plans/README.md"))
        )
    actions.append(_action(root, f"{layout.plans}/{TEMPLATE_NAME}", _data("plan-template.md")))
    if not decisions_existed:
        actions.append(
            _action(
                root, f"{layout.decisions}/README.md", _repo_template("docs/decisions/README.md")
            )
        )
    entry = handoff.entry_file(root, cfg)
    if not os.path.lexists(root / entry):
        actions.append(_action(root, entry, handoff.entry_block(cfg, entry) + "\n"))
    else:
        status = handoff.ensure_entry_block(root, cfg, apply=False)
        if status.startswith("would-"):
            notes.append(
                f"eng: {entry} gets a marked block of three lines linking to {current_rel} (enroll --apply)"
            )
        elif status == "malformed":
            problem = write_path_problem(root, entry)
            notes.append(
                f"eng: {problem}; the entry block is not written there"
                if problem
                else f"eng: {entry} has a claude-hr-eng begin marker without its end marker; fix it by hand"
            )
    notes.append(
        f"eng: layout plans={layout.plans} decisions={layout.decisions} handoff={layout.handoff} "
        f"lessons={layout.lessons} entry={entry}"
    )
    if not _codeowners_covers(root):
        notes.append(
            f"eng: make CODEOWNERS cover {CONFIG_REL} and .claude/hr-verify.toml, so a change to the policy or the "
            "verify recipe needs a review"
        )
    if not cfg.github_repo:
        origin = detected_origin_repo(root)
        hint = f" (origin is github.com/{origin})" if origin else ""
        notes.append(
            f"eng: [github] repo is empty, so nothing talks to GitHub{hint}; enable it with "
            "`claude-hr-ctl eng enroll --github OWNER/REPO` or an edit reviewed like code"
        )
    notes.append(
        f"eng: commit and push {layout.handoff}/ yourself: a fresh clone sees only what was pushed"
    )
    return actions, notes


@dataclass
class EnrollResult(initrepo.ApplyResult):
    """initrepo.ApplyResult plus `how`: for each path in `written`, what was done to it: "created" (a new file),
    "added" (the entry block appended to an existing entry file) or "updated" (an existing entry block rewritten)."""

    how: dict[str, str] = field(default_factory=dict)

    def verb(self, rel: str) -> str:
        return self.how.get(rel, "created")


def apply_enrollment(
    top: str | os.PathLike[str], actions: list[initrepo.Action], *, entry: bool = True
) -> EnrollResult:
    """Create the absent files of `actions` (never overwriting), then add or update the entry block when `entry`.
    The result says per written path whether it was created, or had the entry block added or updated (`how`)."""
    root = Path(top)
    # a layout folder reached through a committed symlink or junction is never written into (it could point anywhere)
    refused: list[tuple[str, str]] = []
    safe: list[initrepo.Action] = []
    for action in actions:
        problem = None if action.exists else write_path_problem(root, action.path)
        if problem:
            refused.append((action.path, problem))
        else:
            safe.append(action)
    applied = initrepo.apply_detailed(root, safe)
    result = EnrollResult(
        written=applied.written,
        skipped=applied.skipped,
        errors=applied.errors,
        how=dict.fromkeys(applied.written, "created"),
    )
    result.errors.extend(refused)
    if not entry:
        return result
    try:
        cfg = load_project(root)
    except EngError as exc:
        result.errors.append((CONFIG_REL, str(exc)))
        return result
    if cfg is None:
        result.errors.append((CONFIG_REL, "absent, so the entry block was not written"))
        return result
    rel = handoff.entry_file(root, cfg)
    try:
        status = handoff.ensure_entry_block(root, cfg, apply=True)
    except (OSError, EngError) as exc:
        result.errors.append((rel, str(exc)))
        return result
    if status in ("created", "added", "updated"):
        if rel not in result.written:
            result.written.append(rel)
            result.how[rel] = status
    elif status == "malformed":
        problem = write_path_problem(root, rel)
        result.errors.append(
            (
                rel,
                f"{problem}; nothing was written"
                if problem
                else "the claude-hr-eng block markers are broken; nothing was written",
            )
        )
    elif rel not in result.written and rel not in result.skipped:
        result.skipped.append(rel)
    return result
