"""Model evidence: what Claude Code says it ran, checked offline, and how runs are compared. Standard library only.

V9-GOV, requirement R7 (docs/ENGINEERING.md section 6). Ported from the v8 worker (lib/models.py, lib/metrics.py) and
extended for the plugin's PostToolUse record of a delegated role.

What this module proves, and what it does not:
  * `verify` checks one fresh, single-turn Claude Code JSON result against one exact model ID. That is evidence of what
    Claude Code REPORTED for that run. It is not evidence of which provider served the request: behind a loopback proxy
    or a gateway the upstream is separate evidence (`upstream_note`).
  * A pin (`[models] pins`, family to full model ID) is something to compare an observation against. Nothing here writes
    a settings file, an environment variable or a launcher; `pin_mismatch` only says whether an observation differs.
  * `summarize_qualification` orders runs, correctness first. The order is a sort key, not a verdict: every column stays
    in the row so a person can weigh them, and one run of an arm is an anecdote, not a trend.

Public entry points: FAMILIES, family_of, validate_id, verify, counters, counters_from, compare, Observation,
observation_from_agent_response, pin_for, pin_mismatch, upstream_note, summarize, QualificationRecord,
summarize_qualification, qualification_text.

Hook safety: `observation_from_agent_response` is called from a hook and never raises, whatever the payload holds.
Everything else raises EngError (code "model-id" or "model-evidence") for input that cannot be used.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import EngError

FAMILIES = ("haiku", "sonnet", "opus", "fable")
# A full Anthropic model ID with a numeric version (claude-sonnet-4-5, claude-opus-4-5-20251101, claude-fable-5-2). An alias
# such as "sonnet" or "opusplan" names a family or a mode, not a model, so it can never be the evidence of an exact run.
MODEL_ID = re.compile(r"claude-(?:fable|haiku|sonnet|opus)-[0-9]+(?:-[0-9]+)*\Z")
# The family word inside an alias or an ID. "opusplan" must not read as opus, and a Bedrock ID keeps its prefix.
_FAMILY_WORD = re.compile(r"(?<![a-z])(fable|haiku|sonnet|opus)(?![a-z])")
# What may be kept of a model name taken from a tool response: it ends up in the ledger and in state.json, so only a plain
# token qualifies (never a sentence, a URL with credentials, or control characters).
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,99}\Z")
_DATE_SUFFIX = re.compile(r"-[0-9]{8}\Z")
_COUNTER_KEYS = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")
_VERIFY_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
# no real counter comes near it; it keeps a garbage number from drowning the sums
_MAX_COUNT = 10**12
_MAX_RESULT_BYTES = 8 * 1024 * 1024
_DATA = Path(__file__).resolve().parent.parent / "data" / "eng"


def _evidence(message: str) -> EngError:
    return EngError(message, code="model-evidence")


def family_of(name: Any) -> str:
    """The family word in an alias or a model ID ("opus[1m]", "claude-sonnet-4-5", "us.anthropic.claude-opus-4-1-v1:0"), or ""."""
    match = _FAMILY_WORD.search(str(name or "").lower())
    return match.group(1) if match else ""


def validate_id(model: Any) -> str:
    """The model ID itself, or EngError. Aliases are refused: exact evidence needs the exact ID."""
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
        raise EngError(
            "use a full Anthropic model ID with a numeric version, selected from your account's /model list",
            code="model-id",
        )
    return model


# ---- one fresh single-turn result (v8 lib/models.py) --------------------------------------------------------------------
def verify(expected: str, result: Any) -> dict[str, Any]:
    """Offline check of a fresh, single-turn `claude -p --output-format json` result against one exact model ID.

    Refuses (EngError, answer withheld) unless the result is a success, reports exactly the requested model and nothing
    else, carries usable output-token evidence and returned text. Model names that are not IDs are never echoed back.
    """
    validate_id(expected)
    if (
        not isinstance(result, dict)
        or result.get("type") != "result"
        or result.get("subtype") != "success"
        or result.get("is_error") is not False
    ):
        raise _evidence("no successful Claude Code result: model identity is unverified")
    usage = result.get("modelUsage")
    if not isinstance(usage, dict) or not usage:
        raise _evidence("missing modelUsage: model identity is unverified")
    if set(usage) != {expected}:
        names = sorted(
            s if isinstance(s, str) and MODEL_ID.fullmatch(s) else "<other model ID>" for s in usage
        )
        raise _evidence(
            f"requested {expected} but Claude Code reported {', '.join(names)}: result withheld"
        )
    metrics = usage[expected]
    if not isinstance(metrics, dict):
        raise _evidence("missing per-model token evidence")
    tokens = {key: metrics.get(key, 0) for key in _VERIFY_KEYS}
    if any(type(v) is not int or v < 0 for v in tokens.values()) or tokens["outputTokens"] == 0:
        raise _evidence("no usable output-token evidence for the selected model")
    text = result.get("result")
    if not isinstance(text, str) or not text.strip():
        raise _evidence("Claude Code returned no response text")
    return {
        "requested": expected,
        "reported": expected,
        "source": "Claude Code modelUsage",
        "tokens": tokens,
    }


# ---- token counters of two fresh results (v8 lib/metrics.py) ------------------------------------------------------------
def _loads(text: str) -> Any:
    import json  # imported here: only the commands that read a result file need it

    return json.loads(text)


def _read_json(path: Any) -> Any:
    target = Path(path)
    try:
        if target.stat().st_size > _MAX_RESULT_BYTES:
            raise _evidence(
                f"{target.name} is larger than {_MAX_RESULT_BYTES // (1024 * 1024)} MB: not a Claude Code result"
            )
        raw = target.read_bytes()
    except OSError as exc:
        raise _evidence(f"cannot read {target.name}: {exc.strerror or 'unreadable'}") from exc
    try:
        # Windows PowerShell 5 writes a redirected file as UTF-16 with a byte order mark; other shells write UTF-8
        text = (
            raw.decode("utf-16")
            if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
            else raw.decode("utf-8-sig")
        )
        return _loads(text)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _evidence(f"{target.name} is not a JSON document") from exc


def counters_from(doc: Any) -> tuple[dict[str, int], list[str]]:
    """The summed token counters of a successful result (all models of the run) and the sorted model names."""
    usage = doc.get("modelUsage") if isinstance(doc, dict) else None
    if (
        not isinstance(doc, dict)
        or doc.get("type") != "result"
        or doc.get("subtype") != "success"
        or doc.get("is_error") is not False
        or not isinstance(usage, dict)
        or not usage
    ):
        raise _evidence("a successful, fresh result with per-model usage is required for each side")
    counts = dict.fromkeys(_COUNTER_KEYS, 0)
    for entry in usage.values():
        if not isinstance(entry, dict) or "inputTokens" not in entry or "outputTokens" not in entry:
            raise _evidence("malformed modelUsage entry")
        for key in _COUNTER_KEYS:
            n = entry.get(key, 0)
            if type(n) is not int or n < 0:
                raise _evidence(f"invalid token counter: {key}")
            counts[key] += n
    if counts["outputTokens"] == 0:
        raise _evidence("no output-token evidence")
    return counts, sorted(usage)


def counters(path: Any) -> tuple[dict[str, int], list[str]]:
    """`counters_from` for a result file (UTF-8, or UTF-16 as PowerShell 5 writes it)."""
    return counters_from(_read_json(path))


def compare(before_path: Any, after_path: Any) -> dict[str, Any]:
    """Token counters of two fresh results and the difference (after minus before). One result per fresh run: the
    cumulative result of a resumed session would distort it."""
    before, names_before = counters(before_path)
    after, names_after = counters(after_path)
    return {
        "baseline_models": names_before,
        "pilot_models": names_after,
        "baseline": before,
        "pilot": after,
        "delta_pilot_minus_baseline": {key: after[key] - value for key, value in before.items()},
    }


# ---- the model Claude Code reports for one delegated role ---------------------------------------------------------------
def _nonneg(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and value >= 0:
        return min(value, _MAX_COUNT)
    return 0


def _label(value: Any) -> str:
    """A name worth keeping (model, role, source), or ""."""
    text = value.strip() if isinstance(value, str) else ""
    return text if _TOKEN.fullmatch(text) else ""


@dataclass(frozen=True)
class Observation:
    """What one PostToolUse of the Agent tool tells about a delegated role. Missing evidence is "" or 0, never a guess."""

    requested: str = ""  # what the call asked for: the role's family alias or a full ID (the hook knows it, the response does not)
    resolved: str = ""  # the model Claude Code reports it used
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    duration_ms: int = 0
    role: str = ""
    source: str = "claude-code"  # or "gateway" for a record made from the gateway's own log
    total_tokens: int = 0  # as reported (its exact meaning is Claude Code's); 0 when absent
    models_used: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "requested": self.requested,
            "resolved": self.resolved,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "duration_ms": self.duration_ms,
            "source": self.source,
            "total_tokens": self.total_tokens,
            "models_used": list(self.models_used),
        }


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _names(value: Any) -> list[str]:
    """Model names from a list, a dict keyed by model, or one string, keeping only plain tokens, in order, unique."""
    if isinstance(value, str):
        items: Iterable[Any] = [value]
    elif isinstance(value, Mapping):
        items = list(value)
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return []
    out: list[str] = []
    for item in items:
        name = _label(item)
        if name and name not in out:
            out.append(name)
    return out


def _observe(tool_response: Any, role: str, requested: str, source: str) -> Observation:
    doc = tool_response
    if isinstance(doc, str):
        text = doc.strip()
        doc = {}
        if text.startswith("{"):
            try:
                loaded = _loads(text)
            except ValueError:
                loaded = None
            doc = loaded if isinstance(loaded, dict) else {}
    if not isinstance(doc, dict):
        doc = {}
    usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
    per_model = doc.get("modelUsage") if isinstance(doc.get("modelUsage"), dict) else {}
    tokens = {"input": 0, "output": 0, "read": 0, "write": 0}
    if usage:
        tokens["input"] = _nonneg(_first(usage, "input_tokens", "inputTokens"))
        tokens["output"] = _nonneg(_first(usage, "output_tokens", "outputTokens"))
        tokens["read"] = _nonneg(
            _first(usage, "cache_read_input_tokens", "cacheReadInputTokens", "cache_read")
        )
        tokens["write"] = _nonneg(
            _first(usage, "cache_creation_input_tokens", "cacheCreationInputTokens", "cache_write")
        )
    elif per_model:
        for entry in per_model.values():
            if isinstance(entry, dict):
                tokens["input"] += _nonneg(entry.get("inputTokens"))
                tokens["output"] += _nonneg(entry.get("outputTokens"))
                tokens["read"] += _nonneg(entry.get("cacheReadInputTokens"))
                tokens["write"] += _nonneg(entry.get("cacheCreationInputTokens"))
    used = _names(doc.get("modelsUsed"))
    for name in _names(per_model):
        if name not in used:
            used.append(name)
    resolved = _label(_first(doc, "resolvedModel", "resolved_model")) or (used[0] if used else "")
    if resolved and resolved not in used:
        used.insert(0, resolved)
    return Observation(
        requested=_label(requested),
        resolved=resolved,
        input_tokens=tokens["input"],
        output_tokens=tokens["output"],
        cache_read=tokens["read"],
        cache_write=tokens["write"],
        duration_ms=_nonneg(_first(doc, "totalDurationMs", "duration_ms", "durationMs")),
        role=_label(role),
        source=_label(source) or "claude-code",
        total_tokens=_nonneg(_first(doc, "totalTokens", "total_tokens")),
        models_used=tuple(used),
    )


def observation_from_agent_response(
    tool_response: Any, *, role: str = "", requested: str = "", source: str = "claude-code"
) -> Observation:
    """The evidence in the `tool_response` of a PostToolUse of the Agent tool. Hook-safe: never raises.

    The documented response carries `resolvedModel`, `modelsUsed`, `totalTokens` and `usage` (snake_case or camelCase
    counters); the CLI's `modelUsage` shape is read too. Any of them may be missing, and a response that is not an object
    (a string, a list of content blocks, None) gives an empty observation. Model names that are not plain tokens are dropped.
    """
    try:
        return _observe(tool_response, role, requested, source)
    except Exception:
        # a hook calls this: the payload is data from outside and must not be able to raise here
        return Observation(
            requested=_label(requested), role=_label(role), source=_label(source) or "claude-code"
        )


# ---- pins and the upstream ----------------------------------------------------------------------------------------------
def pin_for(family: Any, pins: Mapping[str, str] | None) -> str | None:
    """The full model ID the project pinned for a family (an alias or an ID names the family), or None."""
    name = family_of(family)
    if not name or not isinstance(pins, Mapping):
        return None
    for key, value in pins.items():
        if str(key).strip().lower() == name and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def pin_mismatch(resolved: Any, family: Any, pins: Mapping[str, str] | None) -> bool:
    """True only when the project pinned this family AND the reported model is a different one.

    A pin is evidence to compare against, so no pin and no observation are both "nothing to compare" (False); the
    summary lists runs without an observation as unverified. A snapshot date after the pinned ID is the same model.
    """
    pin = pin_for(family, pins)
    seen = resolved.strip() if isinstance(resolved, str) else ""
    if not pin or not seen:
        return False
    if seen.lower() == pin.lower():
        return False
    return not (
        seen.lower().startswith(pin.lower()) and _DATE_SUFFIX.fullmatch(seen[len(pin) :].lower())
    )


_LOOPBACK_KINDS = ("headroom", "unknown-upstream")
_CLOUD_KINDS = ("bedrock", "vertex", "foundry")


def upstream_note(kind: Any) -> str:
    """What the environment can and cannot say about where requests end up, for `eng model report` and `eng bind show`.

    A loopback proxy (Headroom or any other gateway) or a custom gateway forwards to an upstream the environment does not
    show, so the model Claude Code reports does not say which provider served it: the gateway's own record is separate
    evidence. OmniRoute is a Planned label here and is never reported as enabled.
    """
    name = str(kind or "").strip().lower()
    ask = (
        "unknown-upstream: ask the gateway. "
        "The environment does not show where it forwards, so the model Claude Code reports does not say which provider "
        "served the request; the gateway's own upstream record is separate evidence "
        "(eng model observe --source gateway --upstream NAME)."
    )
    if name in _LOOPBACK_KINDS:
        return ask.replace("where it forwards", "where this loopback proxy forwards")
    if name == "custom":
        return ask.replace("where it forwards", "where this gateway forwards")
    if name == "anthropic":
        return "anthropic: no proxy is configured, so what Claude Code reports is the evidence of the model used."
    if name in _CLOUD_KINDS:
        return f"{name}: requests go to that provider; its own logs are the separate evidence of what served them."
    if name == "omniroute":
        return (
            "omniroute: Planned only. This workflow neither reads nor changes any route to it and never reports it as "
            "enabled; until a gateway record exists the upstream is unknown-upstream."
        )
    return "unknown-upstream: ask the gateway. The provider kind is not recognised, so nothing is known about the upstream."


# ---- the per-role report ------------------------------------------------------------------------------------------------
def _field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def _as_observation(item: Any) -> Observation:
    if isinstance(item, Observation):
        return item
    return Observation(
        requested=_label(_field(item, "requested")),
        resolved=_label(_field(item, "resolved")),
        input_tokens=_nonneg(_field(item, "input_tokens")),
        output_tokens=_nonneg(_field(item, "output_tokens")),
        cache_read=_nonneg(_field(item, "cache_read")),
        cache_write=_nonneg(_field(item, "cache_write")),
        duration_ms=_nonneg(_field(item, "duration_ms")),
        role=_label(_field(item, "role")),
        source=_label(_field(item, "source")) or "claude-code",
        total_tokens=_nonneg(_field(item, "total_tokens")),
    )


def summarize(
    observations: Iterable[Any],
    *,
    pins: Mapping[str, str] | None = None,
    fallback: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """One row per role, in the order of the roles table, from Observations or ledger rows (dicts with the same keys).

    Each row has the run count, the requested aliases, how often each resolved model was reported, the summed counters,
    the role's family, the project's pin for that family and three flags: `unverified` (no run reported a model),
    `family_mismatch` (a run reported a model outside the role's family; the approved `fallback` substitute counts as
    inside) and `pin_mismatch`. A role the table does not know is listed after the known ones.
    """
    from . import routing  # imported here: routing imports this module

    table = routing.roles()
    groups: dict[str, list[Observation]] = {}
    for item in observations or ():
        obs = _as_observation(item)
        groups.setdefault(obs.role or "(unknown role)", []).append(obs)
    ordered = [role for role in table if role in groups] + sorted(
        role for role in groups if role not in table
    )
    rows = []
    for role in ordered:
        runs = groups[role]
        family = table.get(role, "")
        accepted = {family} if family else set()
        substitute = family_of((fallback or {}).get(family, "")) if family else ""
        if substitute:
            accepted.add(substitute)
        seen: dict[str, int] = {}
        for obs in runs:
            if obs.resolved:
                seen[obs.resolved] = seen.get(obs.resolved, 0) + 1
        pin = pin_for(family, pins)
        rows.append(
            {
                "role": role,
                "family": family,
                "runs": len(runs),
                "requested": sorted({obs.requested for obs in runs if obs.requested}),
                "resolved": dict(sorted(seen.items())),
                "unverified": not seen,
                "family_mismatch": bool(family)
                and any(family_of(model) not in accepted for model in seen),
                "pin": pin,
                "pin_mismatch": any(pin_mismatch(model, family, pins) for model in seen),
                "input_tokens": sum(obs.input_tokens for obs in runs),
                "output_tokens": sum(obs.output_tokens for obs in runs),
                "cache_read": sum(obs.cache_read for obs in runs),
                "cache_write": sum(obs.cache_write for obs in runs),
                "duration_ms": sum(obs.duration_ms for obs in runs),
                "sources": sorted({obs.source for obs in runs}),
            }
        )
    return rows


# ---- qualification runs -------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class QualificationRecord:
    """One run of a qualification task (data/eng/qualification.md says what to record and how)."""

    label: str
    task: str = ""
    role: str = (
        ""  # the engineering role the run exercised ("" when it was the lead or not one role)
    )
    arm: str = "pilot"  # "baseline" (the current setup) or "pilot" (the engineering workflow)
    correct: bool = False  # every required check passed: scored before anything is counted
    missed_cases: int = 0
    unnecessary_edits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    retries: int = 0
    elapsed_s: float = 0.0
    # account usage credits, when the account reports them (included subscription usage is not credits)
    credits: float = 0.0
    delegates: int = 0
    requested: str = ""
    resolved: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QualificationRecord:
        """A record from a JSON object; missing or unusable numbers count as 0 (an unscored run is not `correct`)."""

        def number(key: str) -> float:
            value = data.get(key)
            return (
                float(value)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
                else 0.0
            )

        return cls(
            label=str(data.get("label") or "run")[:80],
            task=str(data.get("task") or "")[:200],
            role=_label(data.get("role")),
            arm=str(data.get("arm") or "pilot")[:20],
            correct=data.get("correct") is True,
            missed_cases=int(number("missed_cases")),
            unnecessary_edits=int(number("unnecessary_edits")),
            input_tokens=int(number("input_tokens")),
            output_tokens=int(number("output_tokens")),
            cache_read=int(number("cache_read")),
            cache_write=int(number("cache_write")),
            retries=int(number("retries")),
            elapsed_s=number("elapsed_s"),
            credits=number("credits"),
            delegates=int(number("delegates")),
            requested=_label(data.get("requested")),
            resolved=_label(data.get("resolved")),
            note=str(data.get("note") or "")[:300],
        )


def _order_key(rec: QualificationRecord) -> tuple[Any, ...]:
    # correctness first (an incorrect run is never "cheaper"), then what it cost: tokens, cache traffic, retries, time, credits
    return (
        not rec.correct,
        rec.missed_cases,
        rec.unnecessary_edits,
        rec.input_tokens + rec.output_tokens,
        rec.cache_read + rec.cache_write,
        rec.retries,
        rec.elapsed_s,
        rec.credits,
        rec.label,
    )


def summarize_qualification(records: Iterable[Any]) -> list[dict[str, Any]]:
    """Rows ordered within each task: correct runs first, then fewer missed cases and unnecessary edits, then fewer
    input plus output tokens, fewer cache reads plus writes, fewer retries, less elapsed time and fewer credits.

    Tasks keep the order in which they first appear. Every counter stays in the row, with `caveats` saying what the order
    does not show (a run that was not correct, a single run of an arm).
    """
    recs = [
        r if isinstance(r, QualificationRecord) else QualificationRecord.from_dict(r)
        for r in records or ()
    ]
    tasks: dict[str, list[QualificationRecord]] = {}
    for rec in recs:
        tasks.setdefault(rec.task, []).append(rec)
    rows: list[dict[str, Any]] = []
    for task, runs in tasks.items():
        per_arm: dict[str, int] = {}
        for rec in runs:
            per_arm[rec.arm] = per_arm.get(rec.arm, 0) + 1
        for rank, rec in enumerate(sorted(runs, key=_order_key), start=1):
            caveats = []
            if not rec.correct:
                caveats.append("not correct: its counters are not comparable with a correct run")
            if per_arm[rec.arm] == 1:
                caveats.append(
                    f"one {rec.arm} run of this task: repeat before drawing a conclusion"
                )
            rows.append(
                {
                    "task": task,
                    "role": rec.role,
                    "rank": rank,
                    "label": rec.label,
                    "arm": rec.arm,
                    "correct": rec.correct,
                    "missed_cases": rec.missed_cases,
                    "unnecessary_edits": rec.unnecessary_edits,
                    "input_tokens": rec.input_tokens,
                    "output_tokens": rec.output_tokens,
                    "tokens": rec.input_tokens + rec.output_tokens,
                    "cache_read": rec.cache_read,
                    "cache_write": rec.cache_write,
                    "retries": rec.retries,
                    "elapsed_s": rec.elapsed_s,
                    "credits": rec.credits,
                    "delegates": rec.delegates,
                    "requested": rec.requested,
                    "resolved": rec.resolved,
                    "caveats": caveats,
                }
            )
    return rows


def qualification_lines(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """summarize_qualification rows as a table: per role (as the records name it), quality columns first (correct, missed
    cases, unnecessary edits), then the token columns, then retries, time and credits; caveats under the row they belong to."""
    head = (
        f"{'task':<16}{'rank':>4}  {'role':<18}{'arm':<9}{'correct':<8}{'missed':>6}{'extra':>6}"
        f"{'tokens':>9}{'in':>8}{'out':>8}{'cache r/w':>14}{'retries':>8}{'sec':>7}{'credits':>8}  label"
    )
    lines = [head]
    for r in rows:
        lines.append(
            f"{str(r['task'] or '-')[:15]:<16}{r['rank']:>4}  {str(r.get('role') or '-')[:17]:<18}{r['arm'][:8]:<9}"
            f"{('yes' if r['correct'] else 'NO'):<8}{r['missed_cases']:>6}{r['unnecessary_edits']:>6}"
            f"{r['tokens']:>9}{r['input_tokens']:>8}{r['output_tokens']:>8}"
            f"{str(r['cache_read']) + '/' + str(r['cache_write']):>14}{r['retries']:>8}{r['elapsed_s']:>7.0f}"
            f"{r['credits']:>8.2f}  {r['label']}"
        )
        lines += [f"    caveat: {c}" for c in r.get("caveats", ())]
    return lines


def qualification_text() -> str:
    """The procedure for the live qualification run (data/eng/qualification.md), for `eng model qualify` to print."""
    try:
        return (_DATA / "qualification.md").read_text(encoding="utf-8")
    except OSError as exc:
        raise EngError(
            "the qualification procedure is missing from this install",
            code="data",
            hint="reinstall claude-hr",
        ) from exc
