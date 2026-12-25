"""`claude-hr-ctl eng ...`: the command line of the engineering workflow (docs/ENGINEERING.md section 9).

ctl.py registers only a stub `eng` subcommand and, when argv[0] is "eng", calls `main(argv[1:])` before its own parse,
so no other claude-hr-ctl command imports this package. `main` builds its own argparse tree (prog "claude-hr-ctl eng"),
lets `cli_ext.register(sub, cli_common)` add the other groups when that module exists, parses and runs the chosen
function. A command function takes the parsed args and returns the exit code: 0 done, 1 blocked or conflicts (the
blockers are printed), 2 refused (`eng: <reason>` on stderr).

This module owns the core workflow: enroll, unenroll, status, resume, recover, work, check, plan, handoff and doctor. Every
other module is imported inside the function that needs it, so `--help` is fast and works outside a repository.
Read-only verbs (status, resume without --note, work show|list|reconcile, check status, plan show|check|authoritative,
handoff check, doctor) open the ledger with create=False and write no file in the repository (`resume ID` writes a small
pick note under claude-hr's state folder, eng-pending/<hash>.json, never into the ledger, for the session hooks).

Readings of the contract (recorded as deviations): every verb but `enroll` and `unenroll` needs an enrolled project; `handoff write` in
a clone without a ledger keeps the committed state.json instead of replacing it with an empty one; plan IDs ever seen
are kept in the ledger meta `ids_seen` (plus the committed state.json) so `plan check` catches a deleted row.

Entry points: `main(argv)`, `build_parser()`, `build(sub)` (the stub for a parent parser).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from . import cli_common as common
from .errors import EngError

PROG = "claude-hr-ctl eng"
CTL = common.CTL
IDS_SEEN_META = "ids_seen"
RUN_KEEP = 5


# ---- the frame -----------------------------------------------------------------------------------------------------------
def build(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the stub `eng` subcommand on a parent parser (ctl.py does the same inline, without importing this)."""
    s = sub.add_parser("eng", help="engineering workflow (opt-in): claude-hr-ctl eng --help")
    s.add_argument("rest", nargs=argparse.REMAINDER)
    return s


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description="The engineering workflow of an enrolled project (docs/ENGINEERING.md section 9). "
        "Exit codes: 0 done, 1 blocked, 2 refused.",
        allow_abbrev=False,  # the managed ask rules match the flag text as typed: `--pin` must not mean `--pin-account`
    )
    sub = p.add_subparsers(dest="group", metavar="GROUP")
    _register_core(sub)
    try:
        from . import cli_ext
    except ImportError:
        cli_ext = None  # the other groups are optional: the core workflow works without them
    if cli_ext is not None and hasattr(cli_ext, "register"):
        cli_ext.register(sub, common)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse: --help is 0, a usage error is 2
        return exc.code if isinstance(exc.code, int) else common.EXIT_REFUSED
    fn = getattr(args, "fn", None)
    if fn is None:
        parser.print_help()
        return common.EXIT_OK if not argv else common.EXIT_REFUSED
    return int(fn(args) or 0)


def _group(sub, name: str, help_text: str) -> argparse._SubParsersAction:
    """A group with verbs; the group alone prints its help and exits 2."""
    g = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
    inner = g.add_subparsers(dest="verb", metavar="VERB")
    g.set_defaults(fn=lambda a, _g=g: (_g.print_help(), common.EXIT_REFUSED)[1])
    return inner


def _verb(sub, name: str, fn, help_text: str, *, json_flag: bool = True) -> argparse.ArgumentParser:
    parents = [common.json_parent()] if json_flag else []
    s = sub.add_parser(
        name, help=help_text, description=help_text, parents=parents, allow_abbrev=False
    )
    s.set_defaults(fn=fn)
    return s


def _add_criterion(s: argparse.ArgumentParser, *, required: bool) -> None:
    s.add_argument(
        "--criterion",
        action="append",
        default=[],
        required=required,
        metavar="TEXT::REQ::KIND",
        help="an observable acceptance criterion (repeatable); REQ is the plan ID it proves, KIND one of "
        "lint, test, build, package, smoke, acceptance (default)",
    )


def _register_core(sub) -> None:
    s = _verb(sub, "enroll", cmd_enroll, "enroll this repository (dry run unless --apply)")
    s.add_argument("--client", help="client id (default: the folder name)")
    s.add_argument("--github", metavar="OWNER/REPO", help="the GitHub destination (default: none)")
    s.add_argument("--apply", action="store_true", help="write the files that do not exist yet")
    s.add_argument(
        "--private",
        action="store_true",
        help="enroll privately: plans and notes in the untracked .claude/hr/, listed in git's info/exclude, "
        "nothing to commit (the SessionStart hook does this by itself in a git work tree)",
    )
    s.add_argument(
        "--repair",
        action="store_true",
        help="with --private: put the exclude entry of a private project back and verify it with git",
    )

    s = _verb(
        sub,
        "unenroll",
        cmd_unenroll,
        "remove a PRIVATE enrollment (dry run unless --apply); .claude/hr/ is kept unless --purge",
    )
    s.add_argument(
        "--apply", action="store_true", help="do it (the default only lists what would happen)"
    )
    s.add_argument(
        "--purge",
        action="store_true",
        help="also delete .claude/hr/ (your plans, lessons and handoff of this repository)",
    )
    s.add_argument(
        "--yes",
        action="store_true",
        help="with --purge: also delete the local ledger (work items and evidence) of this clone",
    )
    s.add_argument(
        "--no-auto",
        dest="no_auto",
        action="store_true",
        help="also stop the SessionStart hook from enrolling this repository again (a marker inside .git)",
    )

    _verb(sub, "status", cmd_status, "project, binding, plan, open work, blockers, next action")

    s = _verb(
        sub, "resume", cmd_resume, "reattach, or resume a paused item with a reconcile report"
    )
    s.add_argument("work_id", nargs="?", metavar="WORK_ID")
    s.add_argument("--note", help="what the interruption changed (resume)")
    s.add_argument("--next", dest="next_step", help="the next step after resuming")
    s.add_argument(
        "--invalidate", default="", metavar="C1,C2", help="criteria whose evidence no longer holds"
    )
    s.add_argument("--because", default="", help="why the --invalidate evidence is invalid")
    s.add_argument(
        "--assumption",
        action="append",
        default=[],
        metavar="TEXT",
        help="an assumption that changed while the item waited (repeatable; shown in the reconcile report)",
    )

    _verb(sub, "recover", cmd_recover, "rebuild the ledger from the handoff's state.json")

    w = _group(
        sub,
        "work",
        "work items: new, show, list, note, next, reconcile, cancel, interrupt, revise, ...",
    )
    s = _verb(w, "new", cmd_work_new, "open a work item")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--objective", required=True)
    _add_criterion(s, required=True)
    s.add_argument("--parent", metavar="ID")
    s.add_argument("--plan", metavar="PATH", help="the plan this item belongs to (repo-relative)")
    s.add_argument("--next", dest="next_step", default="")
    s = _verb(w, "show", cmd_work_show, "one work item (read-only)")
    s.add_argument("work_id", metavar="ID")
    s = _verb(w, "list", cmd_work_list, "open work of this worktree (read-only)")
    s.add_argument("--all", action="store_true", help="every state and every worktree")
    s = _verb(w, "note", cmd_work_note, "add a note")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("text", metavar="TEXT")
    s = _verb(w, "next", cmd_work_next, "set the next step")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("text", metavar="TEXT")
    s = _verb(w, "reconcile", cmd_work_reconcile, "the reconcile report now (read-only)")
    s.add_argument("work_id", metavar="ID")
    s = _verb(w, "cancel", cmd_work_cancel, "cancel a work item")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--note", required=True)
    s = _verb(w, "interrupt", cmd_work_interrupt, "pause PARENT and open the linked child CHILD")
    s.add_argument("parent", metavar="PARENT")
    s.add_argument("child", metavar="CHILD")
    s.add_argument("--objective", required=True)
    _add_criterion(s, required=True)
    s.add_argument(
        "--next", dest="next_step", required=True, help="the parent's next step on resume"
    )
    s.add_argument(
        "--assumption",
        action="append",
        default=[],
        metavar="TEXT",
        help="what the parent takes for granted and the child may change (repeatable; shown when it is reconciled)",
    )
    s = _verb(w, "revise", cmd_work_revise, "a new revision of the criteria")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--reason", required=True)
    _add_criterion(s, required=False)
    s.add_argument("--next", dest="next_step", required=True)
    s = _verb(w, "hypothesis", cmd_work_hypothesis, "record a failed hypothesis with its evidence")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--text", required=True)
    s.add_argument("--evidence", required=True)
    s = _verb(w, "claim", cmd_work_claim, "record which role writes which paths")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--owner", required=True, metavar="ROLE")
    s.add_argument("--path", action="extend", nargs="+", required=True, metavar="GLOB")
    s = _verb(w, "release", cmd_work_release, "release the claims of a work item")
    s.add_argument("work_id", metavar="ID")
    s.add_argument("--owner", metavar="ROLE")
    s = _verb(w, "finish", cmd_work_finish, "exit 0 only without blockers (locally_checked)")
    s.add_argument("work_id", metavar="ID")
    s.add_argument(
        "--milestone",
        metavar="M",
        help="a material milestone (finish, plan-revised, pr-ready): finish then also needs a recorded milestone review",
    )

    c = _group(sub, "check", "checks: run the trusted recipe, record a criterion, status")
    s = _verb(c, "run", cmd_check_run, "run the applicable checks of the trusted recipe")
    s.add_argument(
        "--work", metavar="ID", help="default: the single open work item of this worktree"
    )
    s.add_argument("--tier", choices=["fast", "full"], default="full")
    s.add_argument("--only", action="append", default=[], metavar="NAME")
    s.add_argument("--skip", action="append", default=[], metavar="NAME")
    s.add_argument(
        "--reason", default="", help="why the --skip checks are skipped (required with --skip)"
    )
    s = _verb(
        c, "record", cmd_check_record, "run an ad hoc command for one criterion and record it"
    )
    s.add_argument("work_id", metavar="ID")
    s.add_argument("criterion", metavar="CRITERION")
    s.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- ARGV")
    s = _verb(c, "status", cmd_check_status, "current and stale evidence (read-only)")
    s.add_argument("--work", metavar="ID")

    p = _group(
        sub, "plan", "the master plan: new, show, check, authoritative, revise, set, refresh"
    )
    s = _verb(p, "new", cmd_plan_new, "write a new draft plan that captures the request")
    s.add_argument("--initiative", required=True, metavar="SLUG")
    s.add_argument("--title", required=True)
    s.add_argument("--objective", required=True)
    s.add_argument(
        "--brief", required=True, metavar="PATH", help="the original request (a repository file)"
    )
    s.add_argument("--deliverable", action="append", required=True, metavar="ID::text")
    s.add_argument("--owner", default="", metavar="HANDLE")
    s = _verb(p, "show", cmd_plan_show, "the plan (read-only)")
    s.add_argument("path", nargs="?", metavar="PATH")
    s = _verb(p, "check", cmd_plan_check, "the plan's blockers; exit 1 when any")
    s.add_argument("path", nargs="?", metavar="PATH")
    _verb(p, "authoritative", cmd_plan_authoritative, "the active plan and its duplicates")
    s = _verb(p, "revise", cmd_plan_revise, "a logged revision of the plan's scope")
    s.add_argument("path", metavar="PATH")
    s.add_argument("--reason", required=True)
    s.add_argument("--change", required=True)
    s.add_argument("--add", action="append", default=[], metavar="IDS")
    s.add_argument("--supersede", action="append", default=[], metavar="OLD:NEW")
    s.add_argument("--defer", action="append", default=[], metavar="ID:WHO")
    s = _verb(p, "set", cmd_plan_set, "set the state cells of a requirement")
    s.add_argument("path", metavar="PATH")
    s.add_argument("req_id", metavar="ID")
    s.add_argument("--disposition", required=True)
    s.add_argument("--evidence")
    s.add_argument("--owner")

    s = _verb(
        p,
        "refresh",
        cmd_plan_refresh,
        "write the Work items table and Latest evidence of the plan from the ledger (links, never CI state)",
    )
    s.add_argument("path", nargs="?", metavar="PATH")

    h = _group(sub, "handoff", "the shared handoff: write, check")
    _verb(
        h,
        "write",
        cmd_handoff_write,
        "write CURRENT.md and state.json from the ledger and the plan",
    )
    _verb(
        h,
        "check",
        cmd_handoff_check,
        "is the committed handoff behind the ledger? exit 1 when it is",
    )

    s = _verb(
        sub,
        "doctor",
        cmd_doctor,
        "health of the workflow in this clone; `doctor prune` removes old runs",
    )
    s.add_argument("action", nargs="?", choices=["prune"])
    s.add_argument(
        "--keep", type=int, default=RUN_KEEP, help="prune: run folders kept per work item"
    )


# ---- small helpers ---------------------------------------------------------------------------------------------------------
def _ctx(args) -> common.Ctx:
    ctx = common.open_ctx(args)
    common.require_enrolled(ctx)
    return ctx


def _need_ledger(ctx: common.Ctx):
    """The existing ledger (EngError no-ledger otherwise): for verbs that only make sense on recorded work."""
    return common.open_ledger(ctx, create=False)


def _criteria(raw: list[str]) -> list[dict]:
    """`TEXT::REQ::KIND` values as criterion dicts, validated by the ledger's own rules (pure, writes nothing)."""
    from .ledger import normalize_criteria

    out = []
    for value in raw:
        parts = str(value).split("::")
        if len(parts) > 3:
            raise EngError(
                f"criterion {value[:60]!r}: use TEXT::REQ::KIND (at most two '::')",
                code="bad-criterion",
            )
        parts += [""] * (3 - len(parts))
        out.append({"text": parts[0].strip(), "req": parts[1].strip(), "kind": parts[2].strip()})
    return normalize_criteria(out) if out else []


def _lines(items, indent: str = "  ") -> list[str]:
    return [f"{indent}{x}" for x in items]


def _repo_rel(ctx: common.Ctx, text: str) -> str:
    """A path the person typed (relative to the current folder or to the top, or absolute inside the repository) as a
    repo-relative posix path. EngError bad-path for anything outside the repository."""
    from .project import rel_path_ok

    raw = str(text).strip()
    candidate = Path(raw)
    full = candidate if candidate.is_absolute() else ctx.cwd / candidate
    if os.path.lexists(full) or candidate.is_absolute():
        try:
            rel = os.path.relpath(os.path.realpath(full), os.path.realpath(ctx.top))
        except ValueError:  # another drive on Windows
            rel = ".."
        rel = Path(rel).as_posix()
    else:
        rel = raw.replace("\\", "/")
    if not rel or rel == ".." or rel.startswith("../") or not rel_path_ok(rel):
        raise EngError(f"{raw[:120]} is not a path inside this repository", code="bad-path")
    return rel


def _atomic_write(path: Path, text: str) -> None:
    """The handoff writer: a fresh temp file (mkstemp: never a name a repository could have committed as a link), then replace."""
    from . import handoff

    handoff._atomic_write(path, text)


def _ids_seen(ctx: common.Ctx, led=None) -> set[str]:
    """Plan IDs ever recorded: the ledger meta (when a ledger is open) plus the committed handoff state."""
    import json

    seen: set[str] = set()
    if led is not None:
        try:
            raw = json.loads(led.get_meta(IDS_SEEN_META, "[]") or "[]")
            seen |= {str(x) for x in raw if isinstance(x, str)}
        except (ValueError, TypeError):
            pass
    try:
        from . import handoff

        st = handoff.read_state(ctx.top, ctx.cfg.layout if ctx.cfg else None) or {}
        seen |= {str(x) for x in st.get("ids_seen") or () if isinstance(x, str)}
    except Exception:  # noqa: BLE001 - a broken state file only means fewer known IDs
        pass
    return seen


def _remember_ids(ctx: common.Ctx, ids) -> None:
    """Add plan IDs to the ledger meta, only when this clone already has a ledger (never creates one)."""
    import json

    if not common.ledger_exists(ctx):
        return
    with common.open_ledger(ctx) as led:
        seen = _ids_seen(ctx, led) | {str(i) for i in ids}
        led.set_meta(IDS_SEEN_META, json.dumps(sorted(seen)))


def _leaf(led, work_id: str | None) -> str:
    """The work item a verb is about: the one given, or the single open leaf of this worktree."""
    if work_id:
        led.get(work_id)
        return work_id
    found = led.lookup_for_session()
    if found["state"] == "one":
        return found["leaves"][0]["id"]
    if found["state"] == "none":
        raise EngError(
            "no open work item in this worktree", code="no-work", hint=f"{CTL} eng work new ID ..."
        )
    ids = ", ".join(leaf["id"] for leaf in found["leaves"])
    raise EngError(
        f"several open work items here ({ids})", code="ambiguous", hint="name one with --work ID"
    )


def _item_line(item: dict) -> str:
    parent = f" (child of {item['parent']})" if item.get("parent") else ""
    here = "" if item.get("here", True) else f" [worktree {item.get('tree_label') or '?'}]"
    return f"{item['id']} {item['state']}{parent}{here}: {item['objective']}"


def _report_lines(report: dict) -> list[str]:
    lines = [f"reconcile {report.get('parent', '')}:"]
    for child in report.get("children") or []:
        lines.append(f"  child {child['id']} {child['state']}: {child.get('objective', '')}")
    changed = report.get("changed_paths") or []
    lines.append(f"  changed paths ({len(changed)}): {', '.join(changed[:20]) or 'none'}")
    invalid = report.get("invalidated_checks") or []
    if invalid:
        lines.append("  invalidated checks:")
        for entry in invalid:
            lines.append(
                f"    {entry.get('criterion') or entry.get('name')}: {entry.get('reason', '')}"
            )
    else:
        lines.append("  invalidated checks: none")
    for dep in report.get("dependencies") or []:
        done = "settled" if dep.get("settled") else "still open"
        lines.append(f"  depends on {dep.get('id')} ({dep.get('state')}, {done})")
    for change in report.get("decisions") or []:
        lines.append(f"  plan decision {change.get('change')}: {change.get('text', '')}")
    for note in report.get("assumptions") or []:
        lines.append(f"  assumption: {note}")
    lines.append(f"  next step: {report.get('next_step', '')}")
    nxt = report.get("next_check")
    if nxt:
        what = nxt.get("criterion") or nxt.get("name")
        lines.append(f"  next check: {what} {nxt.get('text', '')}".rstrip())
    else:
        lines.append("  next check: none (everything recorded is current)")
    return lines


# ---- enroll ------------------------------------------------------------------------------------------------------------------
def _written_verb(result, rel: str) -> str:
    """created, added or updated: what enrollment did to a written path (an older result without `how`: created)."""
    verb = getattr(result, "verb", None)
    return verb(rel) if callable(verb) else "created"


def _enroll_private(args, top: Path, existing, broken: bool) -> int:
    from . import enroll, project

    if broken:
        return common.refuse(
            f"{project.CONFIG_REL} exists but is invalid; fix it or remove it by hand first"
        )
    if args.repair:
        if existing is None or not existing.private:
            return common.refuse("this is not a private project: there is nothing to repair")
        out = enroll.repair_private(top)
        if not out.ok:
            return common.refuse(f"not repaired: {out.reason}")
        obj = {"repaired": True, "exclude": str(out.exclude), "block": out.block}
        common.emit(
            args.json,
            obj,
            [
                f"exclude  {out.block}  {out.exclude}",
                "git confirms that .claude/hr/ and .claude/hr-eng.toml are ignored (private: nothing to commit)",
            ],
        )
        return common.EXIT_OK
    if existing is not None and not existing.private:
        return common.refuse(
            f"this project is enrolled as tracked ({project.CONFIG_REL} is part of the repository), so a private "
            "enrollment would hide a file that is committed. Keep the tracked enrollment, or remove it with git rm first"
        )
    out = enroll.enroll_private(top, apply=args.apply, client=args.client, github_repo=args.github)
    if not out.ok:
        return common.refuse(f"not enrolled, nothing was written: {out.reason}")
    notes = list(out.notes)
    if existing is not None and (args.client or args.github):
        notes.append(
            f"eng: {project.CONFIG_REL} exists and is kept: --client and --github change nothing; edit the file"
        )
    changes = any(not a.exists for a in out.actions)
    where = out.exclude
    if not args.apply:
        from ..initrepo import format_plan

        obj = {
            "apply": False,
            "mode": "private",
            "changes": changes,
            "exclude": str(where),
            "actions": [{"path": a.path, "exists": a.exists} for a in out.actions],
            "notes": notes,
        }
        text = [
            f"would list .claude/hr-eng.toml and .claude/hr/ in {where} (then check that git ignores them)",
            format_plan(out.actions, notes),
            "already enrolled privately: nothing to change"
            if not changes
            else f"dry run: nothing was written; `{CTL} eng enroll --private --apply` creates the files above",
        ]
        common.emit(args.json, obj, text)
        return common.EXIT_OK
    result = out.result
    assert result is not None
    obj = {
        "apply": True,
        "mode": "private",
        "changes": bool(result.written),
        "exclude": str(where),
        "block": out.block,
        "written": list(result.written),
        "how": {p: _written_verb(result, p) for p in result.written},
        "skipped": list(result.skipped),
        "errors": [{"path": p, "reason": r} for p, r in result.errors],
        "notes": notes,
    }
    text = [f"exclude  {out.block}  {where}"]
    text += [f"{_written_verb(result, p):<9}{p}" for p in result.written]
    text += [f"kept     {p}" for p in result.skipped]
    text += [f"error    {p}: {r}" for p, r in result.errors]
    text += [f"note: {n}" for n in notes]
    if not result.written and not result.errors:
        text.append("already enrolled privately: nothing changed")
    elif result.written:
        text.append(
            "enrolled privately: nothing to commit (git ignores .claude/hr/ and .claude/hr-eng.toml); "
            f"remove it with `{CTL} eng unenroll`"
        )
    common.emit(args.json, obj, text)
    if result.errors:
        return common.refuse(f"{len(result.errors)} file(s) could not be written")
    return common.EXIT_OK


@common.guarded
def cmd_enroll(args) -> int:
    from . import enroll, gitx, handoff, project

    top = gitx.toplevel(Path(os.getcwd()))
    try:
        existing = project.load_project(top)
    except EngError:
        existing = None  # plan_enrollment notes the broken file and keeps it
    if args.repair and not args.private:
        return common.refuse("--repair belongs to `eng enroll --private --repair`")
    if args.private:
        broken = existing is None and os.path.lexists(top / project.CONFIG_REL)
        return _enroll_private(args, top, existing, broken)
    if existing is not None and existing.private:
        return common.refuse(
            "this project is enrolled privately (.claude/hr/ is untracked); `eng enroll` would make it a tracked "
            f"project. Remove the private enrollment first with `{CTL} eng unenroll`, or keep it as it is"
        )
    actions, notes = enroll.plan_enrollment(top, client=args.client, github_repo=args.github)
    if existing is not None and (args.client or args.github):
        notes.append(
            f"eng: {project.CONFIG_REL} exists and is kept: --client and --github change nothing; "
            "edit the file through review"
        )
    entry_pending = False
    if existing is not None:
        try:
            status = handoff.ensure_entry_block(top, existing, apply=False)
            entry_pending = status.startswith("would-")
        except (EngError, OSError):
            entry_pending = False
    changes = any(not a.exists for a in actions) or entry_pending
    if not args.apply:
        from ..initrepo import format_plan

        obj = {
            "apply": False,
            "changes": changes,
            "actions": [{"path": a.path, "exists": a.exists} for a in actions],
            "notes": notes,
        }
        text = [format_plan(actions, notes)]
        text.append(
            "already enrolled: nothing to change"
            if not changes
            else f"dry run: nothing was written; `{CTL} eng enroll --apply` creates the files above"
        )
        common.emit(args.json, obj, text)
        return common.EXIT_OK
    result = enroll.apply_enrollment(top, actions)
    obj = {
        "apply": True,
        "changes": bool(result.written),
        "written": list(result.written),
        # what was done to each written path: created, added (the entry block appended) or updated
        "how": {p: _written_verb(result, p) for p in result.written},
        "skipped": list(result.skipped),
        "errors": [{"path": p, "reason": r} for p, r in result.errors],
        "notes": notes,
    }
    text = [f"{_written_verb(result, p):<9}{p}" for p in result.written]
    text += [f"kept     {p}" for p in result.skipped]
    text += [f"error    {p}: {r}" for p, r in result.errors]
    text += [f"note: {n}" for n in notes]
    if not result.written and not result.errors:
        text.append("already enrolled: nothing changed")
    elif result.written:
        text.append(
            "enrolled: review the files, then commit them (committing and pushing is your act)"
        )
    common.emit(args.json, obj, text)
    if result.errors:
        return common.refuse(f"{len(result.errors)} file(s) could not be written")
    return common.EXIT_OK


def _rmtree(path: Path) -> None:
    """Delete a folder tree; a read-only file (Windows) is made writable first. Never follows a link out of the tree."""
    import shutil
    import stat

    def _force(func, target, exc) -> None:
        # only Windows has the read-only attribute that blocks a delete, and chmod follows a symbolic link to its TARGET on
        # POSIX (a link inside the folder must never change the mode of a file outside it): elsewhere the error stands
        if os.name != "nt" or os.path.islink(target):
            raise exc if isinstance(exc, BaseException) else exc[1]
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force)
    else:
        shutil.rmtree(path, onerror=_force)


def _listing(folder: Path) -> list[str]:
    """The names inside `folder` (nothing when it is missing, a link or unreadable)."""
    try:
        if os.path.islink(folder) or not folder.is_dir():
            return []
        return os.listdir(folder)
    except OSError:
        return []


def _empty_ledger(folder: Path) -> None:
    """Delete everything in the ledger folder except the no-auto marker; the folder itself goes when nothing is left."""
    from .. import gitexclude

    for name in os.listdir(folder):
        if name == gitexclude.NO_AUTO_NAME:
            continue
        path = folder / name
        if path.is_dir() and not os.path.islink(path) and not gitexclude._is_link(path):
            _rmtree(path)
        else:
            os.unlink(path)
    if not os.listdir(folder):
        folder.rmdir()


@common.guarded
def cmd_unenroll(args) -> int:
    from .. import gitexclude
    from . import gitx, project
    from .project import PRIVATE_DIR, write_path_problem

    if args.yes and not args.purge:
        return common.refuse("--yes only confirms --purge (it deletes the local ledger too)")
    top = gitx.toplevel(Path(os.getcwd()))
    try:
        cfg = project.load_project(top)
    except EngError as exc:
        return common.refuse(f"{exc}; its mode is unknown, so nothing was removed")
    folder = top / PRIVATE_DIR
    loc, why = gitexclude.locate(top)
    block = gitexclude.block_state(loc.exclude) if loc is not None else "refused"
    leftovers = os.path.lexists(folder) or block == "present"
    if cfg is None:
        if not args.no_auto and not (args.purge and leftovers):
            return common.refuse(
                "this repository has no engineering enrollment to remove "
                f"(`{CTL} eng unenroll --no-auto` only stops the automatic one)"
            )
    elif not cfg.private:
        return common.refuse(
            "tracked project: nothing private to remove; use git rm "
            f"({project.CONFIG_REL} and the files of the layout are part of the repository)"
        )

    if cfg is not None or (args.purge and os.path.lexists(folder)):
        # the folder and the config are deleted only when git does not track anything there: a repository that commits
        # .claude/hr/ or .claude/hr-eng.toml owns those files, and git that cannot answer is not a yes
        tracked, tracked_why = gitexclude.tracked_conflicts(top)
        if tracked or tracked_why:
            shown = ", ".join(tracked[:3]) + (" ..." if len(tracked) > 3 else "")
            return common.refuse(
                f"git tracks files at the private paths ({shown}): they belong to the repository, so nothing was removed "
                f"(use git rm)"
                if tracked
                else f"{tracked_why}; git has to confirm that nothing there is tracked, so nothing was removed"
            )

        # a committed `.claude` that is a link (or junction) would point the delete at a file outside the repository
        link_problem = (
            write_path_problem(top, project.CONFIG_REL)
            if cfg is not None
            else write_path_problem(top, PRIVATE_DIR)
        )
        if link_problem:
            return common.refuse(f"{link_problem}, so nothing was removed")
    keep_folder = cfg is not None and os.path.lexists(folder) and not args.purge
    touch_exclude = cfg is not None or args.purge
    # the exclude block is shared by every linked work tree of the clone: it is left as it is while another one still holds a
    # private folder or config (or when git cannot say), otherwise its files would show up in that work tree's git status
    shared_note = ""
    if loc is not None and block == "present" and touch_exclude:
        others, shared_why = gitexclude.other_worktrees_using_private(top)
        if shared_why:
            shared_note = f"{shared_why}, so the block is left as it is"
        elif others:
            names = ", ".join(str(o) for o in others[:3]) + (" ..." if len(others) > 3 else "")
            shared_note = f"another work tree of this clone still has a private workspace ({names}), so the block is left as it is"
    plan: list[tuple[str, str]] = []  # (what, detail) in the order they are done
    if cfg is not None:
        plan.append(("delete", project.CONFIG_REL))
    if args.purge and os.path.lexists(folder):
        plan.append(("delete", f"{PRIVATE_DIR}/ (plans, lessons, handoff of this repository)"))
    if loc is not None and block == "present" and touch_exclude and shared_note:
        plan.append(("keep", f"the claude-hr block of {loc.exclude}: {shared_note}"))
    elif loc is not None and block == "present" and touch_exclude:
        if keep_folder:
            plan.append(
                (
                    "keep",
                    f"only `/{PRIVATE_DIR}/` listed in {loc.exclude} (the folder stays out of git)",
                )
            )
        else:
            plan.append(("delete", f"the claude-hr block of {loc.exclude}"))
    elif loc is None and touch_exclude and (cfg is not None or leftovers):
        plan.append(("warn", f"cannot find git's exclude file ({why})"))
    ledger_dir = (loc.common_dir / gitexclude.STATE_FOLDER) if loc is not None else None
    # the no-auto marker lives in the ledger folder but is an opt-out, not ledger data: it stays
    marker_kept = loc is not None and gitexclude.has_no_auto(loc.common_dir)
    ledger_has_data = ledger_dir is not None and any(
        name != gitexclude.NO_AUTO_NAME for name in _listing(ledger_dir)
    )
    if args.purge and ledger_dir is not None and ledger_has_data:
        keeps = " (the no-auto marker stays)" if marker_kept else ""
        if args.yes:
            plan.append(
                (
                    "delete",
                    f"the ledger {ledger_dir} (work items and evidence of this clone){keeps}",
                )
            )
        else:
            plan.append(("keep", f"the ledger {ledger_dir}; add --yes to delete it too"))
    if keep_folder:
        plan.append(("keep", f"{PRIVATE_DIR}/ (your plans and lessons; --purge deletes them)"))
    if args.no_auto:
        plan.append(("create", "the no-auto marker: this repository will not enroll itself again"))
    elif cfg is not None:
        plan.append(
            (
                "note",
                "the next session enrolls this repository again by itself; add --no-auto to stop that "
                "(CLAUDE_HR_ENGINEERING__AUTO_ENROLL=0 turns it off everywhere)",
            )
        )
    lines = [
        f"{'would ' if not args.apply and what in ('delete', 'create') else ''}{what}: {detail}"
        for what, detail in plan
    ]
    obj: dict[str, Any] = {
        "apply": bool(args.apply),
        "purge": bool(args.purge),
        "steps": [{"what": w, "detail": d} for w, d in plan],
    }
    if not args.apply:
        lines.append(f"dry run: nothing was changed; add --apply (`{CTL} eng unenroll --apply`)")
        common.emit(args.json, obj, lines)
        return common.EXIT_OK

    done: list[str] = []
    problems: list[str] = []
    if cfg is not None:
        try:
            os.unlink(top / project.CONFIG_REL)
            done.append(f"deleted {project.CONFIG_REL}")
            from .enroll import registry_remove

            registry_remove(top)  # `migrate export` no longer carries this work tree
        except OSError as exc:
            return common.refuse(
                f"{project.CONFIG_REL} could not be deleted ({exc.strerror or exc})"
            )
    if args.purge and os.path.lexists(folder):
        bad = write_path_problem(top, PRIVATE_DIR)
        if bad or not folder.is_dir():
            problems.append(f"{PRIVATE_DIR}/ was not deleted: {bad or 'it is not a plain folder'}")
        else:
            try:
                _rmtree(folder)
                done.append(f"deleted {PRIVATE_DIR}/")
                claude = top / ".claude"
                if claude.is_dir() and not claude.is_symlink() and not any(claude.iterdir()):
                    claude.rmdir()
            except OSError as exc:
                problems.append(
                    f"{PRIVATE_DIR}/ could not be fully deleted ({exc.strerror or exc})"
                )
    if loc is not None and block == "present" and touch_exclude and shared_note:
        done.append(f"left the claude-hr block of {loc.exclude} as it is: {shared_note}")
    elif loc is not None and block == "present" and touch_exclude:
        if keep_folder:
            res = gitexclude.add_block(loc.exclude, gitexclude.KEPT_ENTRIES)
            verb = "kept only /.claude/hr/ in"
        else:
            res = gitexclude.remove_block(loc.exclude)
            verb = "removed the claude-hr block from"
        (done if res.ok else problems).append(
            f"{verb} {loc.exclude}" if res.ok else f"{loc.exclude} was not changed: {res.reason}"
        )
    if args.purge and args.yes and ledger_dir is not None and ledger_has_data:
        if gitexclude._is_link(ledger_dir):
            problems.append(f"{ledger_dir} is a symbolic link; it was not deleted")
        else:
            try:
                _empty_ledger(ledger_dir)
                done.append(
                    f"deleted the ledger {ledger_dir}"
                    + (" (kept the no-auto marker)" if marker_kept else "")
                )
            except OSError as exc:
                problems.append(f"the ledger could not be fully deleted ({exc.strerror or exc})")
    if args.no_auto:
        if loc is not None and gitexclude.write_no_auto(loc.common_dir):
            done.append("placed the no-auto marker (this repository will not enroll itself again)")
        else:
            problems.append("the no-auto marker could not be placed")
    if keep_folder:
        done.append(f"kept {PRIVATE_DIR}/ (and its exclude line, so it stays out of git)")
    obj.update({"done": done, "problems": problems})
    common.emit(args.json, obj, [*done, *[f"problem: {p}" for p in problems]])
    if problems:
        return common.refuse(f"{len(problems)} step(s) could not be completed")
    return common.EXIT_OK


# ---- status ------------------------------------------------------------------------------------------------------------------
def _headroom_port() -> int:
    try:
        from .. import config as hrconfig

        value = int(hrconfig.load().get("headroom.port", 8787) or 8787)
        return value if 0 < value < 65536 else 8787
    except Exception:  # noqa: BLE001 - a broken user config only means the default port
        return 8787


def _binding(ctx: common.Ctx) -> dict:
    from . import gitx, policy

    try:
        pol = policy.Policy.from_dict(ctx.cfg.policy_dict())
    except EngError as exc:
        return {"ok": False, "error": str(exc), "blockers": []}
    facts = policy.SessionFacts(
        repo_root=str(ctx.top),
        worktree=str(ctx.top),
        origin_url=gitx.remote_url(ctx.top),
        branch=gitx.current_branch(ctx.top),
        env=os.environ,
        cwd=os.path.realpath(ctx.cwd),
        headroom_port=_headroom_port(),
    )
    found = policy.check_binding(pol, facts)
    if (
        "providers" not in pol.explicit_bounds()
    ):  # the packaged allow list is not the owner's choice (as in the hooks)
        found = [b for b in found if b.subject != "provider"]
    return {"ok": not found, "error": "", "blockers": [b.to_dict() for b in found]}


def _plan_summary(ctx: common.Ctx) -> dict | None:
    from collections import Counter

    from . import plan as planmod

    rel = planmod.authoritative_plan(ctx.top, ctx.cfg.layout)
    if not rel:
        return None
    try:
        p = planmod.load_plan(ctx.top, rel)
    except EngError as exc:
        return {"path": rel, "error": str(exc)}
    counts = Counter(r.disposition for r in p.requirements)
    return {
        "path": rel,
        "title": p.title,
        "status": p.front.get("status", ""),
        "revision": p.revision,
        "dispositions": dict(sorted(counts.items())),
        "next_action": p.next_action,
    }


_FINISHED_SHOWN = 5


def _confirm_command(work_id: str) -> str:
    return f"{CTL} eng work finish {work_id}"


def _finished_roots(led) -> list[dict]:
    """Root items of this worktree that reached locally_checked, newest first: not open work, but their evidence can go
    stale after the finish, so status and work list keep them in sight with the command that re-checks them."""
    items = [it for it in led.list_work(states=("locally_checked",)) if not it.get("parent")]
    return sorted(items, key=lambda it: (-int(it.get("updated") or 0), it["id"]))


@common.guarded
def cmd_status(args) -> int:
    from . import checks
    from .model import OPEN_STATES

    ctx = _ctx(args)
    cfg = ctx.cfg
    obj: dict[str, Any] = {
        "project": {
            "client": cfg.client,
            "objective": cfg.objective,
            "github_repo": cfg.github_repo,
            "mode": cfg.mode,
        },
        "binding": _binding(ctx),
        "plan": _plan_summary(ctx),
        "ledger": common.ledger_exists(ctx),
        "work": [],
        "finished": [],  # locally_checked root items: confirm their evidence with `eng work finish ID`
        "leaves": [],
    }
    lines = [f"project: {cfg.client}" + (f" ({cfg.objective})" if cfg.objective else "")]
    if cfg.private:
        lines.append(
            "mode: private (.claude/hr/ is untracked and listed in git's info/exclude: nothing to commit)"
        )
    lines.append(f"github: {cfg.github_repo or 'off (nothing talks to GitHub)'}")
    bind = obj["binding"]
    if bind["error"]:
        lines.append(f"binding: policy refused: {bind['error']}")
    elif bind["ok"]:
        lines.append("binding: ok")
    else:
        lines.append("binding: MISMATCH")
        lines += _lines(
            f"{b['code']} {b['subject']}: {b['detail']} -> {b['next_action']}"
            for b in bind["blockers"]
        )
    from .policy import enforcement_lines, enforcement_rows

    obj["enforcement"] = enforcement_rows()
    lines += ["enforced or advice:", *enforcement_lines()]
    pl = obj["plan"]
    if pl is None:
        lines.append("plan: none")
    elif pl.get("error"):
        lines.append(f"plan: {pl['path']}: {pl['error']}")
    else:
        counts = ", ".join(f"{k} {v}" for k, v in pl["dispositions"].items()) or "no requirements"
        lines.append(f"plan: {pl['path']} revision {pl['revision']} ({pl['status']}): {counts}")
    if not obj["ledger"]:
        lines.append(
            f"work: no ledger in this clone yet ({CTL} eng work new, or {CTL} eng recover)"
        )
        common.emit(args.json, obj, lines)
        return common.EXIT_OK
    with common.open_ledger(ctx) as led:
        items = led.list_work(states=OPEN_STATES)
        obj["work"] = [
            {k: it.get(k) for k in ("id", "parent", "state", "objective", "next_step", "revision")}
            for it in items
        ]
        lines.append(f"open work: {len(items)}" if items else "open work: none in this worktree")
        lines += _lines(_item_line(it) for it in items)
        finished = _finished_roots(led)
        obj["finished"] = [
            {
                **{k: it.get(k) for k in ("id", "state", "objective", "revision")},
                "confirm": _confirm_command(it["id"]),
            }
            for it in finished
        ]
        if finished:
            lines.append(
                f"finished here (locally_checked): {len(finished)}; the evidence may have gone stale since, "
                "so confirm it before relying on it"
            )
            lines += _lines(
                f"{_item_line(it)} -> {_confirm_command(it['id'])}"
                for it in finished[:_FINISHED_SHOWN]
            )
            if len(finished) > _FINISHED_SHOWN:
                lines.append(f"  and {len(finished) - _FINISHED_SHOWN} more ({CTL} eng work list)")
        for leaf in led.lookup_for_session()["leaves"][:5]:
            try:
                st = checks.status(led, leaf["id"])
                blockers, nxt = st.blockers, st.next
            except EngError as exc:
                blockers, nxt = [], {"why": str(exc)}
            obj["leaves"].append(
                {
                    "id": leaf["id"],
                    "next_step": leaf["next_step"],
                    "blockers": [b.to_dict() for b in blockers],
                    "next_check": nxt,
                }
            )
            lines.append(f"{leaf['id']}: next action: {leaf['next_step']}")
            if nxt:
                lines.append(f"  next check: {nxt.get('command') or nxt.get('why', '')}")
            lines.append(f"  blockers: {len(blockers)}")
            lines += _lines((b.line() for b in blockers[:8]), "    ")
    common.emit(args.json, obj, lines)
    return common.EXIT_OK


# ---- resume / recover ----------------------------------------------------------------------------------------------------------
def _leaf_summary(leaf: dict) -> dict:
    return {
        "id": leaf["id"],
        "state": leaf["state"],
        "objective": leaf["objective"],
        "next_step": leaf["next_step"],
        "chain": [c["id"] for c in leaf.get("chain") or []],
    }


def _choices(led) -> tuple[dict, list[str]]:
    found = led.lookup_for_session()
    leaves = [_leaf_summary(leaf) for leaf in found["leaves"]]
    obj = {"state": found["state"], "ledger": True, "leaves": leaves}
    if found["state"] == "none":
        return obj, ["no open work item in this worktree"]
    if found["state"] == "one":
        leaf = leaves[0]
        lines = [
            f"reattach: {leaf['id']} {leaf['state']}: {leaf['objective']}",
            f"  next step: {leaf['next_step']}",
        ]
        if leaf["chain"]:
            lines.append(f"  parents: {' <- '.join(leaf['chain'])}")
        return obj, lines
    lines = ["several open work items in this worktree; pick one (nothing was written):"]
    for leaf in leaves:
        chain = f" (parents {' <- '.join(leaf['chain'])})" if leaf["chain"] else ""
        lines.append(f"  {leaf['id']} {leaf['state']}{chain}: {leaf['objective']}")
        lines.append(f"    {CTL} eng resume {leaf['id']}")
    return obj, lines


def _show_for_resume(led, work_id: str) -> tuple[dict, list[str]]:
    item = led.get(work_id)
    children = led.children(work_id)
    obj: dict[str, Any] = {"work": item, "children": children, "report": None}
    lines = [_item_line(item), f"  next step: {item['next_step']}"]
    open_children = [c for c in children if c["state"] in ("active", "paused")]
    if open_children:
        lines += _lines(
            f"open child {c['id']} {c['state']}: {c['objective']}" for c in open_children
        )
        lines.append("finish or cancel the open child first")
    elif item["state"] == "paused":
        obj["report"] = led.reconcile(work_id)
        lines += _report_lines(obj["report"])
        lines.append(
            f"resume it: {CTL} eng resume {work_id} --note T --next T [--invalidate C1 --because T]"
        )
    return obj, lines


def _remember_pick(led, work_id: str) -> None:
    """The person picked `work_id` here: the next hook of this work tree attaches its session to it (the command line has
    no session id). Only an open leaf of this work tree; a busy ledger or anything else just leaves the pick unremembered."""
    try:
        item = led.get(work_id)
        open_child = any(c["state"] in ("active", "paused") for c in led.children(work_id))
        if item["here"] and item["state"] in ("active", "paused") and not open_child:
            led.set_pending_attach(work_id)
    except (
        EngError,
        OSError,
    ):  # the pick is advice: it never fails a command that already did its work
        pass


@common.guarded
def cmd_resume(args) -> int:
    ctx = _ctx(args)
    writing = args.note is not None or args.next_step is not None
    if writing and not (args.work_id and args.note and args.next_step):
        return common.refuse("resume needs WORK_ID, --note and --next together")
    if (args.invalidate or args.because or args.assumption) and not writing:
        return common.refuse("--invalidate, --because and --assumption go with --note and --next")
    rebuilt: list[str] = []
    if not common.ledger_exists(ctx) and not writing:
        rebuilt = _rebuild_from_handoff(
            ctx
        )  # a fresh clone: the same rebuild that the session start does
    if not common.ledger_exists(ctx):
        if writing or args.work_id:
            return common.refuse(
                f"no ledger in this clone ({CTL} eng recover rebuilds it from the handoff)"
            )
        obj = {"state": "none", "leaves": [], "ledger": False}
        common.emit(args.json, obj, "no ledger in this clone: nothing to resume")
        return common.EXIT_OK
    with common.open_ledger(ctx) as led:
        if writing:
            keys = [k.strip() for k in args.invalidate.split(",") if k.strip()]
            report = led.resume(
                args.work_id,
                note=args.note,
                next_step=args.next_step,
                invalidate=keys,
                because=args.because,
                assumptions=args.assumption,
            )
            _remember_pick(led, args.work_id)
            common.emit(args.json, report, [f"{args.work_id} resumed", *_report_lines(report)])
            return common.EXIT_OK
        obj, lines = _show_for_resume(led, args.work_id) if args.work_id else _choices(led)
        if args.work_id:
            _remember_pick(led, args.work_id)
    if rebuilt:
        if isinstance(obj, dict):
            obj["recovered"] = rebuilt
        lines = [
            f"rebuilt the ledger from {ctx.cfg.layout.handoff}/state.json ({', '.join(rebuilt)}); "
            "evidence from the other clone is shown as imported and never counts here",
            *lines,
        ]
    common.emit(args.json, obj, lines)
    return common.EXIT_OK


def _rebuild_from_handoff(ctx) -> list[str]:
    """Rebuild this clone's ledger from the committed state.json (the work item IDs created), [] when there is none.

    Read-only towards the repository: it writes only this clone's local ledger, exactly as `eng recover` and the
    SessionStart hook do. Any failure leaves the clone without a ledger, as before."""
    from . import handoff, state

    try:
        st = handoff.read_state(ctx.top, ctx.cfg.layout)
        if st is None:
            return []
        with common.open_ledger(ctx, create=True) as led:
            return list(state.hydrate(led, st).created)
    except Exception:  # noqa: BLE001 - a clone that cannot rebuild just has nothing to resume
        return []


@common.guarded
def cmd_recover(args) -> int:
    from . import handoff, state

    ctx = _ctx(args)
    st = handoff.read_state(ctx.top, ctx.cfg.layout)
    if st is None:
        return common.refuse(
            f"no readable {ctx.cfg.layout.handoff}/{handoff.STATE_NAME} to recover from"
        )
    with common.open_ledger(ctx, create=True) as led:
        report = state.hydrate(led, st)
    lines = [
        f"created   {', '.join(report.created) or 'none'}",
        f"skipped   {', '.join(report.skipped) or 'none'}",
    ]
    if report.conflicts:
        lines.append(
            f"conflicts {', '.join(report.conflicts)} (the local revision differs; the local item was kept)"
        )
    common.emit(args.json, report.to_dict(), lines)
    return common.EXIT_BLOCKED if report.conflicts else common.EXIT_OK


# ---- work --------------------------------------------------------------------------------------------------------------------
@common.guarded
def cmd_work_new(args) -> int:
    ctx = _ctx(args)
    crit = _criteria(args.criterion)
    plan_rel = ""
    if args.plan:
        from . import plan as planmod

        plan_rel = _repo_rel(ctx, args.plan)
        planmod.load_plan(
            ctx.top, plan_rel
        )  # refuse a missing or unparseable plan before any write
    with common.open_ledger(ctx, create=True) as led:
        item = led.new_work(
            args.work_id,
            args.objective,
            crit,
            parent=args.parent,
            plan=plan_rel,
            next_step=args.next_step,
        )
    lines = [f"opened {_item_line(item)}", f"  next step: {item['next_step']}"]
    from . import cli_ext

    # lessons that fire on the objective, so the check is picked up when the item is opened
    if not args.json:
        lines += cli_ext.lesson_hint_lines(ctx, f"{args.objective} {item['next_step']}")
    common.emit(args.json, item, lines)
    return common.EXIT_OK


@common.guarded
def cmd_work_show(args) -> int:
    from . import checks

    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        item = led.get(args.work_id)
        chain = [c["id"] for c in led.parent_chain(args.work_id)]
        children = led.children(args.work_id)
        events = led.events(args.work_id, 10)
        try:
            st = checks.status(led, args.work_id).to_dict()
        except EngError:
            st = None
    obj = {"work": item, "chain": chain, "children": children, "events": events, "status": st}
    lines = [_item_line(item), f"  revision {item['revision']}, next step: {item['next_step']}"]
    if item.get("plan"):
        lines.append(f"  plan: {item['plan']}")
    if chain:
        lines.append(f"  parents: {' <- '.join(chain)}")
    lines += _lines(f"child {c['id']} {c['state']}: {c['objective']}" for c in children)
    shown = (st or {}).get("criteria") or [
        {"key": c["key"], "text": c["text"], "outcome": "", "current": False}
        for c in item["criteria"]
    ]
    for crit in shown:
        mark = "current" if crit.get("current") else (crit.get("outcome") or "no check")
        lines.append(f"  {crit['key']} [{mark}] {crit['text']}")
    lines += _lines(f"event {ev['kind']}: {ev['note']}" for ev in events[-5:])
    common.emit(args.json, obj, lines)
    return common.EXIT_OK


@common.guarded
def cmd_work_list(args) -> int:
    from .model import OPEN_STATES

    ctx = _ctx(args)
    if not common.ledger_exists(ctx):
        common.emit(args.json, [], "no ledger in this clone: no work items")
        return common.EXIT_OK
    with common.open_ledger(ctx) as led:
        items = led.list_work(states=None if args.all else OPEN_STATES, here_only=not args.all)
        if not args.all:
            # a finished root item stays in sight: its evidence can go stale after the finish (EX-1)
            items = sorted(items + _finished_roots(led), key=lambda it: it["id"])
    keys = ("id", "parent", "state", "objective", "next_step", "revision", "here")
    obj = []
    lines = []
    for it in items:
        row = {k: it.get(k) for k in keys}
        line = _item_line(it)
        if it["state"] == "locally_checked" and not it.get("parent"):
            row["confirm"] = _confirm_command(it["id"])
            line += f" (finished here; confirm the evidence is still current: {row['confirm']})"
        obj.append(row)
        lines.append(line)
    common.emit(args.json, obj, lines or ["no work items"])
    return common.EXIT_OK


@common.guarded
def cmd_work_note(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        seq = led.event(args.work_id, "note", args.text)
    common.emit(args.json, {"work": args.work_id, "seq": seq}, f"noted on {args.work_id}")
    return common.EXIT_OK


@common.guarded
def cmd_work_next(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        led.set_next(args.work_id, args.text)
        item = led.get(args.work_id)
    common.emit(args.json, item, f"{args.work_id} next step: {item['next_step']}")
    return common.EXIT_OK


@common.guarded
def cmd_work_reconcile(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        report = led.reconcile(args.work_id)
    common.emit(args.json, report, _report_lines(report))
    return common.EXIT_OK


@common.guarded
def cmd_work_cancel(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        led.cancel(args.work_id, note=args.note)
        hint = _paused_parent_hint(led, args.work_id)
    obj = {"work": args.work_id, "state": "cancelled"}
    common.emit(args.json, obj, [f"{args.work_id} cancelled", *hint])
    return common.EXIT_OK


def _paused_parent_hint(led, work_id: str) -> list[str]:
    """The one command that resumes the parent of a child that was just finished or cancelled, when the parent is still
    paused (a person paused it with `work interrupt`: only an auto-opened child resumes it by itself); else []."""
    try:
        parent = led.get(work_id)["parent"]
        if parent and led.get(parent)["state"] == "paused":
            return [f"{parent} is still paused: {CTL} eng resume {parent} --note T --next T"]
    except EngError:
        pass
    return []


@common.guarded
def cmd_work_interrupt(args) -> int:
    ctx = _ctx(args)
    crit = _criteria(args.criterion)
    with _need_ledger(ctx) as led:
        child = led.interrupt(
            args.parent,
            args.child,
            args.objective,
            crit,
            next_step=args.next_step,
            assumptions=args.assumption,
        )
        try:  # the child is the item of the session that asked: its next hook attaches it (the CLI has no session id)
            led.set_pending_attach(args.child)
        except (EngError, OSError):  # advice only: the interruption is already committed
            pass
    lines = [
        f"{args.parent} paused (checkpoint written); its next step on resume: {args.next_step}",
        f"opened {_item_line(child)}",
        f"when {args.child} is finished: {CTL} eng resume {args.parent} --note T --next T",
    ]
    common.emit(args.json, child, lines)
    return common.EXIT_OK


@common.guarded
def cmd_work_revise(args) -> int:
    ctx = _ctx(args)
    crit = _criteria(args.criterion) if args.criterion else None
    with _need_ledger(ctx) as led:
        item = led.revise(args.work_id, crit, reason=args.reason, next_step=args.next_step)
    common.emit(args.json, item, f"{args.work_id} is at revision {item['revision']}")
    return common.EXIT_OK


@common.guarded
def cmd_work_hypothesis(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        seq = led.hypothesis(args.work_id, args.text, args.evidence)
        count = len(led.hypotheses(args.work_id))
    obj = {"work": args.work_id, "seq": seq, "failed_hypotheses": count}
    common.emit(args.json, obj, f"failed hypothesis recorded on {args.work_id} ({count} so far)")
    return common.EXIT_OK


@common.guarded
def cmd_work_claim(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        led.claim(args.work_id, args.owner, args.path)
    obj = {"work": args.work_id, "owner": args.owner, "paths": sorted(set(args.path))}
    common.emit(args.json, obj, f"{args.owner} claims {', '.join(obj['paths'])} for {args.work_id}")
    return common.EXIT_OK


@common.guarded
def cmd_work_release(args) -> int:
    ctx = _ctx(args)
    with _need_ledger(ctx) as led:
        count = led.release(args.work_id, args.owner)
    obj = {"work": args.work_id, "released": count}
    common.emit(args.json, obj, f"released {count} claim(s) of {args.work_id}")
    return common.EXIT_OK


_PLAN_TRIGGERS = ("scope-change", "requirements-intake", "plan-review-due")


def _finish_triggers(
    ctx: common.Ctx,
    led,
    work_id: str,
    milestone: str,
    findings_out: list | None = None,
    material_out: list | None = None,
) -> tuple[list, str]:
    """The independent-review triggers `eng review trigger` computes for the item (milestone, conflicting evidence, scope
    change, repeated failures), so that finish enforces them as REVIEW_REQUIRED. Never raises: when they cannot be
    computed, finish goes on without them and says so in a warning. The plan's own triggers (scope change, requirements
    intake) gate a root item only, like the plan blockers: a hotfix child of an open parent does not wait for the plan."""
    try:
        from . import checks, cli_ext

        item = led.get(work_id)
        # the scope this item started from is not a change made during it: count plan changes after the plan revision
        # of its first executed check (none yet: every change counts)
        first = [
            int(r.get("plan_revision") or 0)
            for r in led.checks(work_id)
            if r.get("source") == "executed" and int(r.get("plan_revision") or 0) > 0
        ]
        due = list(
            cli_ext.due_triggers(
                ctx,
                led,
                item,
                milestone,
                check_definition=False,
                scope_since=min(first) if first else 0,
            )
        )
        if not checks._gate(led, item)[0]:
            due = [t for t in due if t.name not in _PLAN_TRIGGERS]
        elif findings_out is not None:
            # the deterministic review findings: they block only when the plan was materially changed since the item's last
            # recorded plan review, or since its first check (checks.review_findings), and only for an item that links a plan
            from . import oversight

            try:  # its own guard: a failure here must not lose the triggers computed above
                facts = cli_ext._review_facts(ctx, led, item, milestone)
                base = max(
                    min(first) if first else 0,
                    checks.review_baseline(
                        led,
                        work_id,
                        str(item.get("plan") or ""),
                        cli_ext._plan_revision_log(ctx, item),
                    ),
                )
                scope = cli_ext._scope_facts(ctx, item, base)
                facts.update(scope)
                findings_out.extend(oversight.deterministic_review(facts))
                if material_out is not None:
                    material_out.append(
                        bool(item.get("plan"))
                        and any(t.name == "scope-change" for t in oversight.triggers(scope))
                    )
            except Exception:  # noqa: BLE001 - advice that could not be computed is not a blocker
                pass
        return due, ""
    except Exception as exc:  # noqa: BLE001 - a trigger failure must never break finish; the other blockers still apply
        return [], (
            f"the independent-review triggers could not be computed ({type(exc).__name__}); "
            f"see {CTL} eng review trigger --work {work_id}"
        )


@common.guarded
def cmd_work_finish(args) -> int:
    from . import checks

    ctx = _ctx(args)
    milestone = getattr(args, "milestone", None) or ""
    found: list = []
    material: list = []
    with _need_ledger(ctx) as led:
        triggers, note = _finish_triggers(ctx, led, args.work_id, milestone, found, material)
        blocking, advice = checks.review_findings(found, triggers, bool(material and material[0]))
        result = checks.finish(
            led, args.work_id, project=ctx.cfg, triggers=triggers, findings=blocking
        )
        hint = _paused_parent_hint(led, args.work_id) if result.ok else []
    result.warnings.extend(advice)
    result.warnings.extend(hint)
    if note:
        result.warnings.append(note)
    # duplicate, contradicting, stale and unpromoted lessons: flags to look at, never a blocker
    if milestone:
        from . import cli_ext

        result.warnings.extend(cli_ext.lesson_flag_lines(ctx))
    if args.json:
        common.emit(True, result.to_dict(), "")
        return common.EXIT_OK if result.ok else common.EXIT_BLOCKED
    for warning in result.warnings:
        print(f"warning: {warning}", flush=True)
    if result.ok:
        print(
            f"{args.work_id} is locally_checked (delivery is separate: {CTL} eng sync, {CTL} eng ci)",
            flush=True,
        )
        if result.notice:
            print(f"notice: {result.notice}", flush=True)
        return common.EXIT_OK
    print(
        f"{args.work_id} cannot finish ({result.state}): {len(result.blockers)} blocker(s)",
        flush=True,
    )
    return common.blocked(result.blockers)


# ---- check -------------------------------------------------------------------------------------------------------------------
def _outcome_line(o) -> str:
    who = o.name or o.criterion
    code = "" if o.exit_code is None else f" exit {o.exit_code}"
    note = f": {o.note}" if o.note else ""
    return f"{o.outcome:<14}{who}{code}{note}"


@common.guarded
def cmd_check_run(args) -> int:
    from . import checks

    ctx = _ctx(args)
    if args.skip and not args.reason.strip():
        return common.refuse(
            "--skip needs --reason (a skipped check is recorded and still blocks finish)"
        )
    skip = {name: args.reason for name in args.skip}
    with _need_ledger(ctx) as led:
        work_id = _leaf(led, args.work)
        report = checks.run_checks(
            led, work_id, tier=args.tier, only=tuple(args.only), skip=skip or None
        )
    obj = {"work": work_id, **report.to_dict()}
    if args.json:
        common.emit(True, obj, "")
        return common.EXIT_OK if report.ok else common.EXIT_BLOCKED
    lines = [f"{work_id}: run {report.run_id or '(nothing ran)'}"]
    lines += _lines(_outcome_line(o) for o in report.outcomes)
    lines += _lines(f"{'not run':<14}{n['name']}: {n['reason']}" for n in report.not_run)
    common.emit(False, obj, lines)
    if report.ok:
        print("every check of this run passed", flush=True)
        return common.EXIT_OK
    return common.blocked(report.blockers)


@common.guarded
def cmd_check_record(args) -> int:
    from . import checks

    ctx = _ctx(args)
    argv = list(args.argv or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        return common.refuse(f"give the command after --: {CTL} eng check record ID C1 -- ARGV...")
    with _need_ledger(ctx) as led:
        outcome = checks.record_criterion(led, args.work_id, args.criterion, argv)
    common.emit(args.json, outcome.to_dict(), _outcome_line(outcome))
    return common.EXIT_OK if outcome.outcome == "passed" else common.EXIT_BLOCKED


@common.guarded
def cmd_check_status(args) -> int:
    from . import checks

    ctx = _ctx(args)
    if not common.ledger_exists(ctx):
        return common.refuse(f"no ledger in this clone ({CTL} eng work new or {CTL} eng recover)")
    with common.open_ledger(ctx) as led:
        work_id = _leaf(led, args.work)
        st = checks.status(led, work_id)
    kind = "root" if st.root else "child"
    lines = [f"{work_id} {st.state} ({kind}); recipe {st.recipe.get('trust', '')}"]
    for crit in st.criteria:
        mark = "current" if crit["current"] else f"stale: {crit['why']}"
        lines.append(f"  {crit['key']} {crit['outcome'] or 'no check'} [{mark}] {crit['text']}")
    for check in st.checks:
        req = "required" if check["required"] else "optional"
        mark = "current" if check["current"] else f"stale: {check['why']}"
        ran = check["outcome"] or "never ran"
        lines.append(f"  {check['name']} ({check['kind']}, {req}) {ran} [{mark}]")
    lines.append(f"  blockers: {len(st.blockers)}")
    lines += _lines((b.line() for b in st.blockers), "    ")
    if st.next:
        lines.append(f"  next: {st.next.get('command', '')}")
    common.emit(args.json, st.to_dict(), lines)
    return common.EXIT_OK


# ---- plan --------------------------------------------------------------------------------------------------------------------
def _plan_rel(ctx: common.Ctx, given: str | None) -> str:
    from . import plan as planmod

    if given:
        return _repo_rel(ctx, given)
    rel = planmod.authoritative_plan(ctx.top, ctx.cfg.layout)
    if not rel:
        raise EngError(
            f"no plan under {ctx.cfg.layout.plans}",
            code="PLAN_MISSING",
            hint=f"{CTL} eng plan new ...",
        )
    return rel


def _plan_dict(p, rel: str) -> dict:
    return {
        "path": rel,
        "front": dict(p.front),
        "title": p.title,
        "objective": p.objective,
        "revision": p.revision,
        "deliverables": [{"id": d[0], "text": d[1], "source": d[2]} for d in p.deliverables],
        "requirements": [
            {
                "id": r.id,
                "text": r.text,
                "deliverables": list(r.deliverables),
                "owner": r.owner,
                "acceptance": r.acceptance,
                "disposition": r.disposition,
                "evidence": r.evidence,
            }
            for r in p.requirements
        ],
        "work_items": list(p.work_items),
        "blockers": list(p.blockers),
        "open_questions": [{"material": m, "text": t} for m, t in p.open_questions],
        "next_action": p.next_action,
        "revisions": list(p.revisions),
    }


def _save_plan(ctx: common.Ctx, rel: str, p) -> None:
    from . import plan as planmod
    from .project import write_path_problem

    problem = write_path_problem(ctx.top, rel)
    if problem:  # a plan folder that is a link could send the write outside the repository
        raise EngError(f"{rel}: {problem}", code="bad-path")
    _atomic_write(ctx.top / rel, planmod.render_plan(p))
    try:
        _remember_ids(ctx, p.ids())
    except EngError:
        pass  # a busy ledger must not undo a plan edit: the revision log holds the IDs as well


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


@common.guarded
def cmd_plan_new(args) -> int:

    from . import plan as planmod

    ctx = _ctx(args)
    brief_rel = _repo_rel(ctx, args.brief)
    brief = ctx.top / brief_rel
    if not brief.is_file():
        return common.refuse(f"no brief file at {brief_rel}: save the original request there first")
    digest = planmod.brief_digest(brief.read_bytes())
    deliverables = []
    for value in args.deliverable:
        rid, sep, text = str(value).partition("::")
        if not sep:
            return common.refuse(f"deliverable {value[:60]!r}: use ID::text")
        deliverables.append((rid.strip(), text.strip()))
    date = _today()
    p = planmod.new_plan(
        title=args.title,
        initiative=args.initiative,
        owner=args.owner,
        objective=args.objective,
        brief_path=brief_rel,
        brief_sha256=digest,
        deliverables=deliverables,
        date=date,
    )
    rel = f"{ctx.cfg.layout.plans}/{date}-{args.initiative}.md"
    if os.path.lexists(ctx.top / rel):
        return common.refuse(f"{rel} already exists: a plan is never overwritten")
    p.path = rel
    _save_plan(ctx, rel, p)
    obj = {"path": rel, "brief": brief_rel, "brief_sha256": digest, "ids": sorted(p.ids())}
    lines = [f"wrote {rel}", f"  brief {brief_rel}@sha256:{digest}", f"next: {p.next_action}"]
    common.emit(args.json, obj, lines)
    return common.EXIT_OK


@common.guarded
def cmd_plan_show(args) -> int:
    from . import plan as planmod

    ctx = _ctx(args)
    rel = _plan_rel(ctx, args.path)
    p = planmod.load_plan(ctx.top, rel)
    status = p.front.get("status", "")
    lines = [f"{rel}: {p.title} ({status}, revision {p.revision})", f"objective: {p.objective}"]
    lines += _lines(f"{d[0]} {d[1]}" for d in p.deliverables)
    lines += _lines(
        f"{r.id} [{r.disposition}] {r.text} -> {' '.join(r.deliverables)}" for r in p.requirements
    )
    lines.append(f"next action: {p.next_action}")
    common.emit(args.json, _plan_dict(p, rel), lines)
    return common.EXIT_OK


@common.guarded
def cmd_plan_check(args) -> int:
    from . import plan as planmod

    ctx = _ctx(args)
    rel = _plan_rel(ctx, args.path)
    p = planmod.load_plan(ctx.top, rel)
    findings: list = []  # advice at plan check, a blocker at the finish of the item that owns the plan
    if common.ledger_exists(ctx):
        from . import checks

        with common.open_ledger(ctx) as led:
            known = _ids_seen(ctx, led)
            findings = checks.requirement_findings(led, p, ctx.top)
    else:
        known = _ids_seen(ctx)
    found = planmod.check_plan(
        ctx.top, p, known_ids=known, brief_bytes=planmod.read_brief(ctx.top, p)
    )
    if args.json:
        obj = {
            "path": rel,
            "ok": not found,
            "blockers": [b.to_dict() for b in found],
            "findings": [b.to_dict() for b in findings],
        }
        common.emit(True, obj, "")
        return common.EXIT_BLOCKED if found else common.EXIT_OK
    if not found:
        print(f"{rel}: no blockers", flush=True)
        for finding in findings:
            print(f"finding {finding.line()}", flush=True)
        return common.EXIT_OK
    print(f"{rel}: {len(found)} blocker(s)", flush=True)
    code = common.blocked(found)
    for finding in findings:
        print(f"finding {finding.line()}", flush=True)
    return code


@common.guarded
def cmd_plan_authoritative(args) -> int:
    from . import plan as planmod
    from . import tidy

    ctx = _ctx(args)
    rel = planmod.authoritative_plan(ctx.top, ctx.cfg.layout)
    nominated = tidy.nominate_authoritative(ctx.top, ctx.cfg.layout.as_dict())
    dupes = [str(d) for d in nominated.get("duplicates") or []]
    obj = {"path": rel, "duplicates": dupes, "reason": nominated.get("reason", "")}
    lines = [rel or "no plan", *_lines(f"duplicate: {d}" for d in dupes)]
    common.emit(args.json, obj, lines)
    return common.EXIT_OK


def _pairs(values: list[str], what: str) -> list[tuple[str, str]]:
    out = []
    for value in values:
        left, sep, right = str(value).partition(":")
        if not sep or not left.strip() or not right.strip():
            raise EngError(f"{what} {value[:60]!r}: expected A:B", code="bad-plan-edit")
        out.append((left.strip(), right.strip()))
    return out


@common.guarded
def cmd_plan_revise(args) -> int:
    from . import plan as planmod

    ctx = _ctx(args)
    rel = _repo_rel(ctx, args.path)
    p = planmod.load_plan(ctx.top, rel)
    added = [t for value in args.add for t in str(value).replace(",", " ").split() if t]
    defer = _pairs(args.defer, "--defer")
    authorized = ", ".join(dict.fromkeys(who for _, who in defer)) or None
    revised = planmod.revise_plan(
        p,
        reason=args.reason,
        change=args.change,
        added=added,
        superseded=_pairs(args.supersede, "--supersede"),
        deferred=[rid for rid, _ in defer],
        authorized_by=authorized,
        date=_today(),
    )
    _save_plan(ctx, rel, revised)
    obj = {"path": rel, "revision": revised.revision}
    common.emit(args.json, obj, f"{rel} is at revision {revised.revision}")
    return common.EXIT_OK


@common.guarded
def cmd_plan_set(args) -> int:
    from . import plan as planmod

    ctx = _ctx(args)
    rel = _repo_rel(ctx, args.path)
    p = planmod.load_plan(ctx.top, rel)
    fields = {"disposition": args.disposition}
    if args.evidence is not None:
        fields["evidence"] = args.evidence
    if args.owner is not None:
        fields["owner"] = args.owner
    updated = planmod.set_requirement(p, args.req_id, **fields)
    _save_plan(ctx, rel, updated)
    req = updated.requirement(args.req_id)
    obj = {"path": rel, "id": req.id, "disposition": req.disposition, "evidence": req.evidence}
    common.emit(args.json, obj, f"{rel}: {req.id} is {req.disposition}")
    return common.EXIT_OK


@common.guarded
def cmd_plan_refresh(args) -> int:
    """Work items and Latest evidence of the plan, generated from the ledger. Evidence carries links (issue and PR URLs) and
    the count of passing criteria, never a CI state: CI is read per commit from GitHub, not stored in a tracked file."""
    from . import checks, handoff
    from . import plan as planmod

    ctx = _ctx(args)
    rel = _plan_rel(ctx, args.path)
    p = planmod.load_plan(ctx.top, rel)
    if not common.ledger_exists(ctx):
        return common.refuse("no ledger in this clone: there is no work to refresh the plan from")
    auth = planmod.authoritative_plan(ctx.top, ctx.cfg.layout)
    repo = str(getattr(ctx.cfg, "github_repo", "") or "")
    rows: list[dict] = []
    lines = [
        f"Generated from the ledger by {CTL} eng plan refresh. CI and merge state are not recorded here: open the PR."
    ]
    with common.open_ledger(ctx) as led:
        for item in led.list_work(here_only=False):
            if (item.get("plan") or auth or "") != rel:
                continue
            rows.append(
                {
                    "id": item["id"],
                    "objective": item["objective"],
                    "state": item["state"],
                    "parent": item["parent"] or "",
                    "next_action": item["next_step"],
                }
            )
            try:
                crit = checks.status(led, item["id"], top=ctx.top).criteria
            except EngError:
                crit = []
            passing = sum(1 for c in crit if c["current"] and c["outcome"] == "passed")
            covers = sorted({c["req"] for c in crit if c.get("req")})
            parts = [
                f"{item['id']} ({item['state']})"
                + (f" covers {' '.join(covers)}" if covers else "")
                + f": {passing} of {len(crit)} criteria pass now"
            ]
            for label, key in (("PR", "pr"), ("issue", "issue")):
                if item.get(key):
                    parts.append(f"{label} {handoff.item_link(key, item[key], repo)}")
            lines.append("- " + "; ".join(parts))
    if not rows:
        msg = f"{rel}: no work item is linked to this plan (eng work new --plan {rel}): nothing written"
        common.emit(args.json, {"path": rel, "work_items": 0, "changed": False}, msg)
        return common.EXIT_OK
    refreshed = planmod.refresh_plan(p, rows, lines)
    changed = planmod.render_plan(refreshed) != planmod.render_plan(p)
    if changed:
        _save_plan(ctx, rel, refreshed)
    withheld = refreshed.withheld
    note = (
        f"; {withheld} text(s) held a secret shape or a machine path and were replaced by {planmod.WITHHELD}"
        if withheld
        else ""
    )
    common.emit(
        args.json,
        {
            "path": rel,
            "work_items": len(rows),
            "changed": changed,
            **({"withheld": withheld} if withheld else {}),
        },
        f"{rel}: {len(rows)} work item(s) {'written' if changed else 'already current'}{note}",
    )
    return common.EXIT_OK


# ---- handoff ------------------------------------------------------------------------------------------------------------------
def _fresh_state(ctx: common.Ctx, led, active_plan) -> dict:
    from . import state

    ids = _ids_seen(ctx, led) | (active_plan.ids() if active_plan is not None else set())
    return state.export_state(led, ids_seen=ids)


def _active_plan(ctx: common.Ctx):
    from . import plan as planmod

    rel = planmod.authoritative_plan(ctx.top, ctx.cfg.layout)
    if not rel:
        return None
    try:
        return planmod.load_plan(ctx.top, rel)
    except EngError:
        return (
            None  # the handoff still names what the ledger holds; `eng plan check` reports the plan
        )


def _hydrate_before_write(ctx, led) -> tuple[list[str], Exception | None]:
    """(the IDs state.json lists that `led` lacks, why hydrate rejects state.json or None), after a ledger with no work at
    all took them from it (as SessionStart does): a clone whose ledger was opened before state.json arrived (a pull, an
    import) must not overwrite it. Only valid work IDs count: one junk entry does not block every write. A ledger that
    holds work is checked by a dry run (rolled back), so the refusal can name the reason `eng recover` would fail with."""
    from . import handoff, state
    from .model import WORK_ID

    shared = handoff.read_state(ctx.top, ctx.cfg.layout) or {}
    work = shared.get("work")
    listed = (
        [
            w["id"]
            for w in work
            if isinstance(w, dict) and isinstance(w.get("id"), str) and WORK_ID.match(w["id"])
        ]
        if isinstance(work, list)
        else []
    )
    err: Exception | None = None
    if listed and not led.list_work(here_only=False):
        try:
            state.hydrate(led, shared)
        except Exception as exc:  # noqa: BLE001 - unreadable shared state: the refusal names why
            err = exc
    held = {w["id"] for w in led.list_work(here_only=False)}
    lacking = [i for i in listed if i not in held]
    if lacking and err is None:

        class _DryRun(Exception):
            pass

        try:
            with led.tx():
                state.hydrate(led, shared)
                raise _DryRun
        except _DryRun:
            pass
        except Exception as exc:  # noqa: BLE001
            err = exc
    return lacking, err


@common.guarded
def cmd_handoff_write(args) -> int:
    import json

    from . import handoff

    ctx = _ctx(args)
    active = _active_plan(ctx)
    if common.ledger_exists(ctx):
        with common.open_ledger(ctx) as led:
            lacking, why = _hydrate_before_write(ctx, led)
            if lacking:
                named = f"{', '.join(lacking[:5])}{' ...' if len(lacking) > 5 else ''}"
                if why is not None:
                    if getattr(why, "code", "") == "ledger-busy":
                        raise why
                    path = Path(ctx.top) / ctx.cfg.layout.handoff / handoff.STATE_NAME
                    return common.refuse(
                        f"{path} lists work items this clone's ledger lacks ({named}), but it cannot be read into the "
                        f"ledger: {why}. Writing now would drop them. Repair that file (or upgrade "
                        "claude-hr when the reason says the file is from a newer version), then run "
                        "`claude-hr-ctl eng handoff write` again"
                    )
                return common.refuse(
                    f"{ctx.cfg.layout.handoff}/{handoff.STATE_NAME} lists work items this clone's ledger lacks "
                    f"({named}); writing now would drop them. Run `claude-hr-ctl eng recover` first (a new session "
                    "rebuilds a ledger only while it has no work items at all)"
                )
            st = _fresh_state(ctx, led, active)
            written = handoff.write_handoff(ctx.top, ctx.cfg, st, active)
            led.set_meta(IDS_SEEN_META, json.dumps(sorted(st.get("ids_seen") or [])))
        source = "ledger"
    else:
        # no ledger here: keep what the committed handoff already holds instead of replacing it with nothing
        st = handoff.read_state(ctx.top, ctx.cfg.layout) or {
            "schema": 1,
            "generated_by": "claude-hr",
            "work": [],
            "sync": {"last_synced_revision": 0, "pending": [], "conflicts": []},
            "models": [],
            "ids_seen": sorted(active.ids()) if active is not None else [],
        }
        written = handoff.write_handoff(ctx.top, ctx.cfg, st, active)
        source = "plan"
    folder = ctx.cfg.layout.handoff
    lines = [f"wrote {p}" for p in written]
    if source == "plan":
        lines.append(
            "no ledger in this clone: the work items are the ones the handoff already held"
        )
    if ctx.cfg.private:
        lines.append("private: nothing to commit")
    else:
        lines.append(
            f"committing and pushing is your act: git add {folder} && git commit && git push"
        )
    common.emit(args.json, {"written": written, "source": source}, lines)
    return common.EXIT_OK


def _committed_state(ctx: common.Ctx) -> dict | None:
    import json

    from . import gitx, handoff

    if ctx.cfg.private:
        # nothing of a private project is committed: the file on disk is the shared form
        return handoff.read_state(ctx.top, ctx.cfg.layout)
    rel = f"{ctx.cfg.layout.handoff}/{handoff.STATE_NAME}"
    rc, out, _ = gitx.run_git(ctx.top, "show", f"HEAD:{rel}")
    if rc != 0:
        return None
    try:
        value = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _work_map(st: dict | None) -> dict[str, dict]:
    items = (st or {}).get("work") or []
    return {w["id"]: w for w in items if isinstance(w, dict) and isinstance(w.get("id"), str)}


def _as_fresh(a: dict, b: dict) -> dict:
    """The committed item `a` as this version would have written it, for the comparison with the fresh export `b`: a
    state.json of 0.7.0 has no `hypotheses` (treated as equal) and still holds the local-only CI fact and its events,
    which an export no longer writes. Without this every item would be reported behind after the upgrade."""
    out = dict(a)
    if "hypotheses" not in out and "hypotheses" in b:
        out["hypotheses"] = b["hypotheses"]
    if isinstance(out.get("delivery"), dict):
        out["delivery"] = {k: v for k, v in out["delivery"].items() if k not in ("ci",)}
    if isinstance(out.get("events"), list):
        out["events"] = [
            e
            for e in out["events"]
            if not (
                isinstance(e, dict)
                and e.get("kind") == "delivery"
                and str(e.get("note") or "").startswith("ci=")
            )
        ]
    return out


def _differences(committed: dict | None, fresh: dict) -> list[dict]:
    old, new = _work_map(committed), _work_map(fresh)
    diffs: list[dict] = []
    for work_id in sorted(set(old) | set(new)):
        a, b = old.get(work_id), new.get(work_id)
        if a is not None and b is not None:
            a = _as_fresh(a, b)
        if a is None:
            diffs.append(
                {"work": work_id, "behind": True, "detail": "not in the committed handoff"}
            )
        elif b is None:
            detail = "only in the committed handoff (not in this ledger)"
            diffs.append({"work": work_id, "behind": False, "detail": detail})
        elif a.get("revision") != b.get("revision"):
            detail = f"revision {a.get('revision')} -> {b.get('revision')}"
            diffs.append({"work": work_id, "behind": True, "detail": detail})
        elif a != b:
            keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            diffs.append({"work": work_id, "behind": True, "detail": f"changed: {', '.join(keys)}"})
    return diffs


def _stale_handoff(ctx: common.Ctx, state: dict | None) -> list[str]:
    """The reasons the handoff on disk is stale (handoff.stale_reasons): a Next action that names finished or cancelled
    work, or a Generated time far older than the newest commit of non-documentation files. Never raises."""
    try:
        from . import handoff

        folder = ctx.cfg.layout.handoff
        try:
            text = (ctx.top / folder / handoff.CURRENT_NAME).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            text = ""
        newest = (
            handoff.newest_code_commit(ctx.top, ("docs/", f"{folder.strip('/')}/"))
            if text
            else None
        )
        return handoff.stale_reasons(state, _active_plan(ctx), text, newest)
    except Exception:  # noqa: BLE001 - advice only
        return []


@common.guarded
def cmd_handoff_check(args) -> int:
    ctx = _ctx(args)
    committed = _committed_state(ctx)
    if not common.ledger_exists(ctx):
        stale = _stale_handoff(ctx, committed)
        obj = {
            "behind": False,
            "committed": committed is not None,
            "differences": [],
            "ledger": False,
            "stale": stale,
        }
        common.emit(
            args.json,
            obj,
            ["no ledger in this clone: the committed handoff is all there is"]
            + [f"stale: {r}" for r in stale],
        )
        return common.EXIT_BLOCKED if stale else common.EXIT_OK
    with common.open_ledger(ctx) as led:
        fresh = _fresh_state(ctx, led, _active_plan(ctx))
    diffs = _differences(committed, fresh)
    behind = any(d["behind"] for d in diffs)
    stale = _stale_handoff(ctx, fresh)
    obj = {
        "behind": behind,
        "committed": committed is not None,
        "differences": diffs,
        "ledger": True,
        "stale": stale,
    }
    folder = ctx.cfg.layout.handoff
    private = ctx.cfg.private
    kind = "private" if private else "committed"
    if committed is None:
        lines = [
            f"no {folder}/state.json yet"
            if private
            else f"no committed {folder}/state.json at HEAD"
        ]
    elif behind:
        lines = [f"the {kind} handoff is behind the ledger:"]
    else:
        lines = [f"the {kind} handoff is up to date"]
    lines += _lines(f"{d['work']}: {d['detail']}" for d in diffs)
    lines += _lines(f"stale: {r}" for r in stale)
    if behind:
        lines.append(
            f"next: {CTL} eng handoff write (private: nothing to commit)"
            if private
            else f"next: {CTL} eng handoff write, then commit and push {folder}/"
        )
    common.emit(args.json, obj, lines)
    return common.EXIT_BLOCKED if behind or stale else common.EXIT_OK


# ---- doctor -----------------------------------------------------------------------------------------------------------------
def _item(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def _git_ignored(top: Path, rel: str) -> bool:
    import subprocess

    from .. import procutil
    from . import gitx

    # gitx.run_git sets GIT_LITERAL_PATHSPECS, which `git check-ignore` refuses ("pathspec magic not supported"), so
    # this one read-only call runs git itself, with the same scrubbed environment otherwise
    env = gitx._env()
    env.pop("GIT_LITERAL_PATHSPECS", None)
    exe = procutil.resolve_exe("git", env)
    if exe is None:
        return False
    # the file may not exist yet, so a `dist/` rule only matches when its folder is named as a folder (trailing slash)
    parts = rel.split("/")
    names = [rel] + ["/".join(parts[:n]) + "/" for n in range(1, len(parts))]
    cmd = [exe, "-c", "core.fsmonitor=false", "check-ignore", "--no-index", "--", *names]
    try:
        run = subprocess.run(
            cmd, cwd=str(top), env=env, capture_output=True, timeout=30, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return run.returncode == 0  # 0: at least one of the names is ignored; 1: none is


def _stale_runs(ctx: common.Ctx, keep: int) -> int:
    import re

    from . import gitx
    from .ledger import LEDGER_DIR

    run_id = re.compile(r"[0-9]{14}-[0-9a-f]{6}\Z")  # the ledger's run folder names
    root = gitx.common_dir(ctx.top) / LEDGER_DIR / "out"
    if not root.is_dir() or root.is_symlink():
        return 0
    stale = 0
    for work_dir in root.iterdir():
        if work_dir.is_dir() and not work_dir.is_symlink():
            runs = [p for p in work_dir.iterdir() if run_id.match(p.name)]
            stale += max(0, len(runs) - keep)
    return stale


def _plugin_enabled(ctx: common.Ctx) -> tuple[str, str]:
    import json

    from .. import paths

    name = "hr-engineering@claude-hr"
    places = [
        ctx.top / ".claude" / "settings.local.json",
        ctx.top / ".claude" / "settings.json",
        paths.claude_settings(),
    ]
    for place in places:
        try:
            with open(place, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        enabled = data.get("enabledPlugins") if isinstance(data, dict) else None
        if isinstance(enabled, dict) and name in enabled:
            on = bool(enabled[name])
            return (
                "ok" if on else "warn"
            ), f"{name} is {'enabled' if on else 'disabled'} in {place.name}"
    return "advice", (
        f"{name} is not enabled in a settings file found here (`{CTL} setup` installs it with the rest of the setup, "
        "or enable it for this project)"
    )


def _private_item(ctx: common.Ctx) -> dict:
    """The private project's safeguard: does git still ignore .claude/hr/ and .claude/hr-eng.toml (checked every time)?"""
    from .. import gitexclude

    ignored, detail = gitexclude.verify_private(ctx.top)
    if ignored is True:
        return _item(
            "private",
            "ok",
            ".claude/hr/ and .claude/hr-eng.toml are ignored by git (private: nothing to commit)",
        )
    if ignored is False:
        return _item(
            "private",
            "fail",
            f"git no longer ignores {detail}: it would show in git status and could be committed; "
            f"repair it with `{CTL} eng enroll --private --repair`",
        )
    return _item("private", "warn", f"git could not confirm that .claude/hr/ is ignored ({detail})")


def _codeowners_item(ctx: common.Ctx) -> dict:
    try:
        from . import enroll

        covered = bool(enroll._codeowners_covers(ctx.top))  # the rule enrollment uses for its note
    except Exception:  # noqa: BLE001 - advice only
        covered = False
    if covered:
        return _item("codeowners", "ok", "covers .claude/hr-eng.toml and .claude/hr-verify.toml")
    return _item(
        "codeowners",
        "advice",
        "make CODEOWNERS cover .claude/hr-eng.toml and .claude/hr-verify.toml, so a policy or recipe change "
        "needs a review",
    )


def _recipe_items(ctx: common.Ctx) -> list[dict]:
    from . import checks, fingerprint

    rs = checks.load_recipe(ctx.top)
    if not rs.exists:
        if ctx.cfg is not None and ctx.cfg.private:
            # `verify init --write` saves the file where git would show it; `verify enable` also lists it in info/exclude
            detail = (
                f"no {checks.RECIPE_REL} ({CTL} verify enable proposes one and keeps it out of git status; "
                "`verify init --write` does not)"
            )
        else:
            detail = f"no {checks.RECIPE_REL} ({CTL} verify init --write proposes one)"
        return [_item("recipe", "advice", detail)]
    if rs.error:
        return [_item("recipe", "fail", f"invalid: {rs.error}")]
    items = [
        _item("recipe", "ok", "present and trusted")
        if rs.trusted
        else _item("recipe", "warn", f"{rs.trust}: nothing of it runs until `{CTL} verify trust`")
    ]
    if rs.trusted and rs.recipe is not None:
        items += [
            _item(b.code, "warn", f"{b.subject}: {b.detail}. Fix: {b.next_action}")
            for b in checks.unchecked_builds(rs.recipe)
        ]
    ignore = fingerprint.ignore_for(ctx.top)
    for check in checks.combined_checks(rs.recipe, "full"):
        produced = getattr(check, "produces", "") or ""
        if not produced or produced.startswith("{out}"):
            continue
        if fingerprint.matches(produced, ignore) or _git_ignored(ctx.top, produced):
            continue
        items.append(
            _item(
                "produces",
                "warn",
                f"{check.name} produces {produced}, which is neither ignored by git nor in [evidence] ignore: "
                "building it changes the fingerprint (write it under {out}/ instead)",
            )
        )
    return items


@common.guarded
def cmd_doctor(args) -> int:
    ctx = _ctx(args)
    if args.action == "prune":
        if not common.ledger_exists(ctx):
            common.emit(args.json, {"removed": 0}, "no ledger in this clone: nothing to prune")
            return common.EXIT_OK
        with common.open_ledger(ctx) as led:
            removed = led.prune_runs(keep=max(0, args.keep))
        common.emit(args.json, {"removed": removed}, f"removed {removed} run folder(s)")
        return common.EXIT_OK
    items: list[dict] = []
    if common.ledger_exists(ctx):
        try:
            with common.open_ledger(ctx, busy_ms=800) as led:
                count = len(led.list_work(here_only=False))
            items.append(_item("ledger", "ok", f"readable, {count} work item(s)"))
        except EngError as exc:
            items.append(_item("ledger", "fail", str(exc)))
    else:
        detail = f"none yet ({CTL} eng work new or {CTL} eng recover)"
        items.append(_item("ledger", "advice", detail))
    items += _recipe_items(ctx)
    items.append(_private_item(ctx) if ctx.cfg.private else _codeowners_item(ctx))
    items.append(_item("plugin", *_plugin_enabled(ctx)))
    from . import cli_ext

    items += cli_ext.lesson_doctor_items(ctx)
    items.append(
        _item(
            "footprint",
            "ok",
            "in enrolled projects (a git work tree enrolls itself privately at its first session) the SessionStart "
            "hook injects about 600 tokens at most and a prompt adds at "
            f"most one line (`{CTL} footprint` measures the installed plugins)",
        )
    )
    stale = _stale_runs(ctx, RUN_KEEP)
    items.append(
        _item("runs", "warn", f"{stale} stale run folder(s): {CTL} eng doctor prune")
        if stale
        else _item("runs", "ok", "no stale run folders")
    )
    failed = any(i["status"] == "fail" for i in items)
    lines = [f"[{i['status']:<6}] {i['name']}: {i['detail']}" for i in items]
    common.emit(args.json, {"ok": not failed, "items": items}, lines)
    return common.EXIT_BLOCKED if failed else common.EXIT_OK
