"""Non-blocking structural comparison attribution observer for Experiment finish (#1481).

Separates computed differences from causal/single-factor attribution:
- Never rejects or blocks delivery, never drops computed numbers, and introduces
  zero software-specific rules or keyword gates.
- When multiple conditions changed or uncontrolled confounds exist (declared or
  observed in B-ledger execution_params), downgrades a claimed `single_factor`
  label to `effective_attribution_kind = "bundled_multi_factor"`, preserves the
  original numerical delta, and generates explicit disclosures for `limitations`
  and `experiment_log`.
- When a controlled comparison genuinely varies one factor with no confounds,
  passes cleanly with zero friction.
"""

from __future__ import annotations

from typing import Any

ATTRIBUTION_KINDS = (
    "single_factor",
    "bundled_multi_factor",
    "total_difference",
    "descriptive",
)

SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": (
        "Optional structured descriptions of numerical comparisons reported in this delivery "
        "(what was compared, which conditions actually changed, what was held constant, and "
        "whether the delta is a controlled single-factor increment or a bundled multi-condition "
        "difference). Non-blocking: preserves all computed values and discloses multi-factor "
        "confounds automatically (#1481)."
    ),
    "items": {
        "type": "object",
        "properties": {
            "label": {"type": "string", "minLength": 1},
            "baseline_ref": {"type": "string"},
            "candidate_ref": {"type": "string"},
            "changed_conditions": {
                "type": "array",
                "items": {"type": "string"},
            },
            "held_constant": {
                "type": "array",
                "items": {"type": "string"},
            },
            "uncontrolled_confounds": {
                "type": "array",
                "items": {"type": "string"},
            },
            "claimed_attribution_kind": {
                "type": "string",
                "enum": list(ATTRIBUTION_KINDS),
            },
            "claimed_factor": {"type": "string"},
            "measured_quantity": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["label"],
        "additionalProperties": False,
    },
}


def _flatten_params(mapping: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(mapping, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in sorted(mapping.items()):
        full = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(_flatten_params(value, full))
        else:
            out[full] = value
    return out


def _index_ledger_params(records: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Index factual execution_params from B-ledger action/intent records by ref."""
    index: dict[str, dict[str, Any]] = {}
    for row in records or []:
        if not isinstance(row, dict):
            continue
        params = row.get("execution_params")
        if not isinstance(params, dict):
            ctx = row.get("execution_context")
            if isinstance(ctx, dict) and isinstance(ctx.get("execution_params"), dict):
                params = ctx["execution_params"]
        if not isinstance(params, dict) or not params:
            continue
        flat = _flatten_params(params)
        if not flat:
            continue
        for ref_key in ("action_id", "nonce", "job_id", "external_id", "job_name", "run_id"):
            ref = str(row.get(ref_key) or "").strip()
            if ref:
                index[ref] = flat
    return index


def _param_diffs(base: dict[str, Any], cand: dict[str, Any]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for key in sorted(set(base) | set(cand)):
        if base.get(key) != cand.get(key):
            diffs.append({
                "parameter": key,
                "baseline": base.get(key),
                "candidate": cand.get(key),
            })
    return diffs


def _norm_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def audit_comparisons(
    comparisons: list[dict[str, Any]] | None,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Audit structured comparison declarations against declared & ledger facts.

    Always returns a non-blocking report (`blocking=False`) containing per-item
    effective attribution kinds, factual ledger parameter diffs, flags, and
    auto-generated limitation disclosures for any over-attributed items.
    """
    items = [c for c in (comparisons or []) if isinstance(c, dict)]
    if not items:
        return {
            "blocking": False,
            "comparisons": [],
            "flagged_count": 0,
            "disclosures": [],
        }

    ledger_params = _index_ledger_params(records)
    audited: list[dict[str, Any]] = []
    disclosures: list[str] = []
    flagged_count = 0

    for item in items:
        label = str(item.get("label") or "").strip() or "unnamed_comparison"
        changed = _norm_list(item.get("changed_conditions"))
        held = _norm_list(item.get("held_constant"))
        confounds = _norm_list(item.get("uncontrolled_confounds"))
        claimed_kind = str(item.get("claimed_attribution_kind") or "total_difference").strip()
        if claimed_kind not in ATTRIBUTION_KINDS:
            claimed_kind = "total_difference"
        claimed_factor = str(item.get("claimed_factor") or "").strip()
        baseline_ref = str(item.get("baseline_ref") or "").strip()
        candidate_ref = str(item.get("candidate_ref") or "").strip()

        ledger_diffs: list[dict[str, Any]] = []
        if baseline_ref and candidate_ref and baseline_ref in ledger_params and candidate_ref in ledger_params:
            ledger_diffs = _param_diffs(ledger_params[baseline_ref], ledger_params[candidate_ref])

        flags: list[dict[str, Any]] = []
        effective_kind = claimed_kind

        if claimed_kind == "single_factor":
            if len(changed) > 1:
                flags.append({
                    "code": "multi_factor_claimed_as_single",
                    "message": (
                        f"Comparison '{label}' lists {len(changed)} changed conditions ({', '.join(changed)}), "
                        "so the computed delta is a bundled multi-condition total difference rather than an "
                        f"isolated contribution of {claimed_factor or 'a single factor'}."
                    ),
                    "changed_conditions": changed,
                })
                effective_kind = "bundled_multi_factor"

            if confounds:
                flags.append({
                    "code": "uncontrolled_confound_claimed_as_isolated",
                    "message": (
                        f"Comparison '{label}' has uncontrolled confounds ({', '.join(confounds)}); "
                        f"the delta cannot be attributed solely to {claimed_factor or 'one factor'}."
                    ),
                    "uncontrolled_confounds": confounds,
                })
                effective_kind = "bundled_multi_factor"

            if len(ledger_diffs) > 1:
                diff_names = [d["parameter"] for d in ledger_diffs]
                flags.append({
                    "code": "ledger_confounding_params_changed",
                    "message": (
                        f"Recorded ledger execution_params between '{baseline_ref}' and '{candidate_ref}' "
                        f"differ on {len(diff_names)} parameters ({', '.join(diff_names)}); "
                        "computed difference reflects multiple changed conditions."
                    ),
                    "ledger_action_parameter_diffs": ledger_diffs,
                })
                effective_kind = "bundled_multi_factor"
            elif len(ledger_diffs) == 1 and claimed_factor:
                only_param = ledger_diffs[0]["parameter"]
                leaf = only_param.rsplit(".", 1)[-1]
                if claimed_factor.casefold() not in {only_param.casefold(), leaf.casefold()} and only_param not in changed:
                    flags.append({
                        "code": "ledger_confounding_params_changed",
                        "message": (
                            f"Ledger execution_params between '{baseline_ref}' and '{candidate_ref}' changed "
                            f"'{only_param}', which differs from claimed_factor '{claimed_factor}'."
                        ),
                        "ledger_action_parameter_diffs": ledger_diffs,
                    })
                    effective_kind = "bundled_multi_factor"

        if flags:
            flagged_count += 1
            reasons = "；".join(f["message"] for f in flags)
            disclosures.append(
                f"比较归因说明（{label}）：原标注为 single_factor"
                + (f"（{claimed_factor}）" if claimed_factor else "")
                + f"，按实际变更条件自动降级标注为 `{effective_kind}`（保留原数值与总差）：{reasons}"
            )

        audited.append({
            "label": label,
            "baseline_ref": baseline_ref or None,
            "candidate_ref": candidate_ref or None,
            "measured_quantity": str(item.get("measured_quantity") or "").strip() or None,
            "changed_conditions": changed,
            "held_constant": held,
            "uncontrolled_confounds": confounds,
            "claimed_attribution_kind": claimed_kind,
            "claimed_factor": claimed_factor or None,
            "effective_attribution_kind": effective_kind,
            "ledger_action_parameter_diffs": ledger_diffs,
            "flags": flags,
            "notes": str(item.get("notes") or "").strip() or None,
        })

    return {
        "blocking": False,
        "comparisons": audited,
        "flagged_count": flagged_count,
        "disclosures": disclosures,
    }


def render_markdown_section(audit: dict[str, Any] | None) -> list[str]:
    """Render comparison attribution facts into experiment_log Markdown."""
    if not isinstance(audit, dict) or not audit.get("comparisons"):
        return []
    lines = ["## Comparison attribution", ""]
    for item in audit["comparisons"]:
        label = item["label"]
        claimed = item["claimed_attribution_kind"]
        effective = item["effective_attribution_kind"]
        changed = ", ".join(item.get("changed_conditions") or []) or "not_specified"
        held = ", ".join(item.get("held_constant") or []) or "not_specified"
        confounds = ", ".join(item.get("uncontrolled_confounds") or []) or "none"
        line = (
            f"- **{label}**: effective=`{effective}` (claimed=`{claimed}`); "
            f"changed=[{changed}]; held_constant=[{held}]; uncontrolled_confounds=[{confounds}]"
        )
        if item.get("measured_quantity"):
            line += f"; measured={item['measured_quantity']}"
        lines.append(line)
        for flag in item.get("flags") or []:
            lines.append(f"  - [{flag['code']}] {flag['message']}")
    lines.append("")
    return lines
