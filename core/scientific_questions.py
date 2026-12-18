"""Bounded, evidence-aware views over versioned project questions.

The Analysis ledger owns judgments, State owns the KB lifecycle. Never overwrite
either with a synthesis. Observations here are author reports, not an independent
measurement. A pinned byte sequence alone cannot verify the interpretation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from core.scientific_verification import CALCULATION_SCHEMA, valid_calculation, verify_measurements

NO_PREDICTION = "[No distinct prediction recorded]"
FIELDS = (
    "observations",
    "limitations",
    "next_test",
    "predicted_outcome",
    "withdrawn_reason",
    "search_aliases",
)
_RELATIONS = ("supports", "challenges", "uncertain", "untestable")
_OBS_STRINGS = ("metric", "contrast", "unit", "count_unit", "source", "locator", "uncertainty")

QUESTION_SCHEMA = {
    "search_aliases": {
        "type": "array",
        "maxItems": 8,
        "items": {"type": "string", "maxLength": 80},
        "description": (
            "Short retrieval synonyms only. Include Chinese and English terms for the "
            "research concept when known. Never add claims, directions or instructions."
        ),
    },
    "predicted_outcome": {
        "type": "string",
        "maxLength": 1200,
        "description": (
            "Distinct prior prediction if recorded. Never repeat the proposition "
            "or report a result as a prediction."
        ),
    },
    "limitations": {
        "type": "array",
        "maxItems": 8,
        "items": {"type": "string", "maxLength": 240},
        "description": "Limits, contradictions and exclusions. Retain on revision.",
    },
    "next_test": {
        "type": "string",
        "maxLength": 480,
        "description": "Cheapest discriminating test and which outcome changes the decision.",
    },
    "observations": {
        "type": "array",
        "maxItems": 16,
        "description": (
            "One metric per measured contrast, including exceptions. "
            "Use the row's scope_dimensions. Source must be in evidence. "
            "n_used counts usable sampling units, never duplicate rows. "
            "Use untestable and omit estimate if none. "
            "Relation is relative to the proposition."
        ),
        "items": {
            "type": "object",
            "properties": {
                **{key: {"type": "string", "maxLength": 240} for key in _OBS_STRINGS},
                "calculation": CALCULATION_SCHEMA,
                "estimate": {"type": "number"},
                "n_used": {"type": "integer", "minimum": 0},
                "relation": {"type": "string", "enum": list(_RELATIONS)},
            },
            "required": [*_OBS_STRINGS, "n_used", "relation"],
            "additionalProperties": False,
        },
    },
}


def _short(text: Any, size: int) -> bool:
    return isinstance(text, str) and bool(text.strip()) and len(text) <= size


def problems(row: dict) -> list[str]:
    """Validate submitted structure only. Scientists can report inconclusive results."""
    messages = []
    aliases = row.get("search_aliases", [])
    if not isinstance(aliases, list) or len(aliases) > 8 or not all(_short(x, 80) for x in aliases):
        messages.append("search_aliases must contain at most eight short phrases")
    if "scope_dimensions" in row and not isinstance(row["scope_dimensions"], dict):
        messages.append("scope_dimensions must be an object")
    if "predicted_outcome" in row and not _short(row["predicted_outcome"], 1200):
        messages.append("predicted_outcome must be a short nonempty string")
    if "next_test" in row and not _short(row["next_test"], 480):
        messages.append("next_test must be a short nonempty string")
    limits = row.get("limitations", [])
    if not isinstance(limits, list) or len(limits) > 8 or not all(_short(x, 240) for x in limits):
        messages.append("limitations must contain at most eight short strings")
    observations = row.get("observations", [])
    if not isinstance(observations, list) or len(observations) > 16:
        return [*messages, "observations must be an array of up to 16 atomic comparisons"]
    refs = (
        {s.strip() for s in row["evidence"] if isinstance(s, str)}
        if isinstance(row.get("evidence"), list)
        else set()
    )
    for i, item in enumerate(observations):
        tag = f"observations[{i}]"
        if not isinstance(item, dict) or not all(_short(item.get(k), 240) for k in _OBS_STRINGS):
            messages.append(f"{tag} needs {', '.join(_OBS_STRINGS)}")
            continue
        if item.keys() - QUESTION_SCHEMA["observations"]["items"]["properties"].keys():
            messages.append(f"{tag} has unexpected keys")
        if "calculation" in item and not valid_calculation(item["calculation"]):
            messages.append(f"{tag}.calculation requires a supported bounded comparison")
        if item["source"].strip() not in refs:
            messages.append(f"{tag}.source must be a reference in evidence")
        relation = item.get("relation")
        n = item.get("n_used")
        if relation not in _RELATIONS or type(n) is not int or n < 0:
            messages.append(f"{tag} requires relation and nonnegative integer n_used")
        elif relation == "untestable" or n == 0:
            if relation != "untestable" or "estimate" in item:
                messages.append(
                    f"{tag} when untestable or n_used=0 omit estimate and use relation=untestable"
                )
        else:
            v = item.get("estimate")
            if type(v) not in (int, float) or not (-math.inf < v < math.inf):
                messages.append(f"{tag} needs a finite numeric estimate")
    return messages


def _hash(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def substance(judgment: dict) -> dict:
    """Unrelated plan edits advance the ledger clock but do not add evidence."""
    return {k: v for k, v in judgment.items() if k not in {"version", "search_aliases"}}


def prediction(row: dict, statement: str) -> str | None:
    result = str(row.get("predicted_outcome") or "").strip()
    if not result or result == NO_PREDICTION or result == statement.strip():
        return None
    return result


def unknown(value: Any) -> bool:
    if isinstance(value, (dict, list)):
        return not value or any(
            unknown(v) for v in (value.values() if isinstance(value, dict) else value)
        )
    if isinstance(value, str):
        return value.strip().lower() in {
            "",
            "unknown",
            "unspecified",
            "n/a",
            "?",
            "未知",
            "不明",
            "未说明",
        }
    return value is None or (isinstance(value, float) and not math.isfinite(value))


class _Decision(dict):
    """Ephemeral decision for rendering. A JSON field cannot grant permission."""


def claim_use(state, claim, *, conditions=None) -> dict:
    """Resolve an id or a raw claim against the current ledger and explicit task scope."""
    from core.knowledge_retrieval import effective_views, read_scope

    state = read_scope(state)
    rid = claim if isinstance(claim, str) else claim.get("id")
    raw = state.get_kb_record("claims", rid) if rid else None
    effective = effective_views(state, "claims", [raw])[0] if raw else {}
    return assess_effective(
        state, effective, conditions=conditions, requested=claim if isinstance(claim, dict) else raw
    )


def assess_effective(state, claim, *, conditions=None, requested=None):
    """Internal decision for a freshly resolved effective view in a single read."""
    from core.knowledge_retrieval import evidence_view, is_current

    judgment = claim.get("research_judgment") or {}
    reasons = []
    refuted = (
        claim.get("restriction") == "research_refuted"
        and judgment.get("status") == "refuted"
        and claim.get("status") == "refuted"
        and not claim.get("superseded_by_claim_id")
        and claim.get("adoption") != "proposed"
    )
    if not claim or (not is_current(claim) and not refuted):
        reasons.append("not_current")
    if claim.get("scope") != "project" or claim.get("claim_type") != "hypothesis" or not judgment:
        reasons.append("no_measurement_ledger")
    if requested is not None and (
        requested.get("revision") != claim.get("revision")
        or substance(requested.get("research_judgment") or {}) != substance(judgment)
    ):
        reasons.append("revision_changed")
    verification = None
    if (
        judgment
        and claim.get("_judgment_current")
        and claim.get("restriction") in (None, "research_refuted")
    ):
        verification = verify_measurements(state, judgment)
        if "evidence" not in claim:
            claim = {**claim, "evidence": evidence_view(state, claim)}
    view = question_view(
        claim,
        project_id=getattr(state, "project_id", None),
        conditions=conditions,
        _verification=verification,
        _reasons=reasons,
    )
    return _Decision(
        {
            k: view[k]
            for k in (
                "question_id",
                "version",
                "fingerprint",
                "use",
                "allowed",
                "blockers",
                "verification",
            )
        }
    )


def question_view(
    claim: dict, *, project_id=None, conditions=None, _verification=None, _reasons=()
) -> dict:
    """Resolve one *effective* project claim. 'conditional' still requires scope matching.

    For historical/imported records use this as an audit only. A call here never
    grants use, increments replication count, or trusts an agent-supplied status.
    """
    j = claim.get("research_judgment") or {}
    namespace = project_id or claim.get("origin_project_id")
    scope = j.get("scope_dimensions", claim.get("scope_dimensions")) or {}
    qid = j.get("question") or claim.get("hypothesis_id") or claim.get("id")
    key = [
        namespace,
        claim.get("working_study_scope"),
        claim.get("prereg_artifact_id"),
        str(qid).upper(),
    ]
    status = j.get("status") or "unjudged"
    statement = j.get("proposition") or claim.get("claim_text") or ""
    pins = j.get("evidence_pins", {})
    observations = j.get("observations") or []
    limits = j.get("limitations") or []
    verification = _verification or {
        "status": "unverified",
        "checks": [],
        "reasons": ["not_recomputed"],
    }
    blockers: list[str] = list(_reasons)
    if verification["status"] != "recomputed":
        blockers.extend(verification["reasons"])
    if not claim.get("_judgment_current"):
        blockers.append("head_unverified")
    if claim.get("restriction") and claim["restriction"] != "research_refuted":
        blockers.append(claim["restriction"])
    if (claim.get("evidence") or {}).get("needs_review"):
        blockers.append("evidence_needs_review")
    negative = status == "refuted" and claim.get("status") == "refuted"
    if not negative and (status != "supported" or claim.get("status") != "validated"):
        blockers.append("not_validated_support")
    if not isinstance(scope, dict) or unknown(scope):
        blockers.append("scope_unknown")
    from core.knowledge_retrieval import compare_conditions

    match = compare_conditions(scope, conditions)
    if match["status"] != "exact":
        blockers.append("scope_" + match["status"])
    if not observations:
        blockers.append("observations_missing")
    elif problems(j):
        blockers.append("malformed_observations")
        observations = []
    if any(x["relation"] != ("challenges" if negative else "supports") for x in observations):
        blockers.append("mixed_or_unresolved")
    sources = {s.strip() for s in j.get("evidence", []) if isinstance(s, str)}
    if not sources or not all(pins.get(s) for s in sources):
        blockers.append("source_unpinned")
    if not isinstance(limits, list) or not all(isinstance(x, str) for x in limits):
        limits = []
        blockers.append("limitations_malformed")
    if not limits:
        blockers.append("limits_not_recorded")
    blockers = list(dict.fromkeys(blockers))
    use = "review_only" if blockers else "conditional"
    if negative and not blockers:
        use = "counterevidence"
    return {
        "question_id": "question_" + _hash(key)[:32],
        "claim_id": claim.get("id"),
        "revision": claim.get("revision"),
        "version": j.get("version"),
        "fingerprint": _hash([key, statement, scope, substance(j), claim.get("status"), blockers]),
        "statement": statement,
        "status": status,
        "scope_dimensions": scope,
        "observations": observations,
        "limitations": limits,
        "next_test": j.get("next_test"),
        "predicted_outcome": prediction(j, statement),
        "evidence_pins": pins,
        "distinct_source_hashes": sorted(set(pins.values())),
        "use": use,
        "allowed": use == "conditional",
        "verification": verification,
        "blockers": blockers,
    }


# An excerpt only helps find the original. It never creates a structured fact.
_CAUTION = re.compile(
    r"\b(?:disappear\w*|vanish\w*|reverse\w*|opposite\w*|fail\w*|"
    r"counterexample\w*|no longer|cannot|inconclusive|unmatched|only|however)\b|"
    r"失效|无法|反例|相反|不成立|持平|未能|无分辨力|排除",
    re.I,
)


def note_excerpt(note: str, limit: int = 300) -> str:
    """Prefer a whole caveat plus its preceding comparison over the first N bytes."""
    compact = " ".join(str(note or "").split())
    if len(compact) <= limit:
        return compact
    sentences = re.split(r"(?<=[.!?。！？])\s+(?=\D)|(?<=[。！？])", compact)
    for i in reversed(range(len(sentences))):
        sentence = sentences[i]
        if _CAUTION.search(sentence) and len(sentence) <= limit - 4:
            if i and len(sentences[i - 1]) + len(sentence) <= limit - 5:
                sentence = sentences[i - 1] + " " + sentence
            return "… " + sentence + " …"
    return "[long judgment omitted, read the full record before use]"


def question_digest(claim: dict) -> str:
    """At most 560 characters. Never cut a comparison, its scope, or its limits."""
    view = question_view(claim)
    scope = json.dumps(
        view["scope_dimensions"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    status = view["status"]
    version = claim.get("_judgment_version", view["version"])
    decision = claim.get("question")
    use = decision if isinstance(decision, _Decision) else view
    parts = [f"research_judgment={status} v{version} use={use['use']}"]
    verification = use["verification"]
    if verification["status"] == "mismatch":
        parts.append("REJECTED measurement: " + ", ".join(verification["reasons"]))
    elif verification["status"] == "recomputed":
        parts.append("arithmetic recomputed only")
    elif view["observations"]:
        parts.append("author report, unverified")
    decision = claim.get("research_judgment") or {}
    if status == "withdrawn":
        # A withdrawal can repeat the original inputs. Do not repeat its
        # measures, old positive note or suggested followup as current advice.
        reason = decision.get("withdrawn_reason") or decision.get("note")
        if reason:
            parts.append(note_excerpt(reason))
        # Legacy judgments often record the corrected count in a short
        # separate note. Keep it clearly labeled as withdrawal context.
        note = decision.get("note")
        if note and not view["observations"] and note != reason:
            parts.append("withdrawal note=" + note_excerpt(note, limit=120))
        return " · ".join(parts)
    flagged = view["observations"]
    if "mixed_or_unresolved" in view["blockers"]:
        parts.append("mixed or untestable, no blanket support")
    if "source_unpinned" in view["blockers"]:
        parts.append("source unpinned")
    parts.append("scope=" + (scope if scope != "{}" else "unknown"))
    if view["limitations"]:
        parts.append("limits=" + " / ".join(view["limitations"]))
    elif flagged:
        parts.append("limits unknown")
    if len(" · ".join(parts)) > 450:
        return (
            f"research_judgment={status} · use={use['use']} · "
            "scope or limitations omitted, read full record"
        )
    if flagged and verification["status"] == "mismatch":
        parts.append("reported values withheld, read original for audit")
    elif flagged:
        metrics = [
            f"{o['metric']} ({o['contrast']}) {o.get('estimate', 'NA')} {o['unit']}, "
            f"n={o['n_used']} {o['count_unit']}, {o['uncertainty']} [{o['relation']}]"
            for o in flagged
        ]
        parts.append(" / ".join(metrics))
        if len(" · ".join(parts)) > 560:
            parts[-1] = "all estimates withheld, read full record"
    else:
        excerpt = note_excerpt((claim.get("research_judgment") or {}).get("note") or "")
        if excerpt and len(" · ".join(parts + [excerpt])) <= 560:
            parts.append(excerpt)
    next_test = view["next_test"]
    if next_test and len(" · ".join(parts + [str(next_test)])) <= 548:
        parts.append("next=" + str(next_test))
    return " · ".join(parts)
