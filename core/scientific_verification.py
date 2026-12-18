"""Host-owned arithmetic checks on current evidence. No evaluation of supplied code.

The result certifies the specified contrast on these bytes only. The quality of
the study, sample independence, uncertainty and external validity are separate.
Receipts are transient and recomputed by the reader, never accepted from a row.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from fractions import Fraction
from pathlib import Path

from core.kb_file_evidence import file_is_current, pinned_artifact_record

VERSION = "csv-contrast-v1"
_MAX_BYTES = 2 * 1024 * 1024
_MAX_PAIRS = 20_000
_IDENTIFIER = re.compile(r"[\w.-]{1,80}")
CALCULATION_SCHEMA = {
    "type": "object",
    "description": (
        "Recompute a paired mean difference from the entire UTF-8 CSV. "
        "One row per pair and arm, matching nonempty ids in pair_column. "
        "metric names the numeric column. Set contrast to 'left minus right' using the arm labels, "
        "locator to 'whole file' and count_unit to 'pairs'. "
        "Construct the proposition by joining 'paired_mean_difference' directly to "
        "'(metric,arm_column,left,right,pair_column) < 0' with no intervening space, "
        "substituting the names, comparison and threshold. This checks only that arithmetic."
    ),
    "properties": {
        "kind": {"type": "string", "enum": ["paired_mean_difference"]},
        **{
            k: {"type": "string", "maxLength": 80}
            for k in ("arm_column", "left", "right", "pair_column")
        },
        "comparison": {"type": "string", "enum": ["<", ">"]},
        "threshold": {"type": "number"},
    },
    "required": ["kind", "arm_column", "left", "right", "pair_column", "comparison", "threshold"],
    "additionalProperties": False,
}


class Uncheckable(ValueError):
    """An unimplemented or ambiguous measurement stays readable for review."""


def valid_calculation(spec):
    return (
        isinstance(spec, dict)
        and set(spec) == set(CALCULATION_SCHEMA["required"])
        and spec["kind"] == "paired_mean_difference"
        and all(
            isinstance(spec[k], str) and _IDENTIFIER.fullmatch(spec[k])
            for k in ("arm_column", "left", "right", "pair_column")
        )
        and spec["left"] != spec["right"]
        and spec["comparison"] in ("<", ">")
        and type(spec["threshold"]) in (float, int)
        and -math.inf < spec["threshold"] < math.inf
    )


def _source(state, judgment, source):
    sha = judgment.get("evidence_pins", {}).get(source)
    if not sha:
        raise Uncheckable("source_unpinned")
    for pin in judgment.get("file_pins", []):
        if pin.get("sha256") != sha:
            continue
        if pin["bytes"] > _MAX_BYTES:
            raise Uncheckable("source_too_large")
        if not file_is_current(state, pin):
            raise Uncheckable("source_changed")
        # Hash the bytes actually parsed. Never dereference an observation's locator.
        path = Path(state.project_worktree).resolve() / pin["project_path"]
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) != pin["bytes"] or hashlib.sha256(data).hexdigest() != sha:
            raise Uncheckable("source_changed")
        return data.decode("utf-8-sig")
    for pin in judgment.get("artifact_pins", []):
        if pin.get("sha256") != sha:
            continue
        from shared.lib.artifact_text import artifact_text

        record = pinned_artifact_record(state, pin)
        if not record:
            raise Uncheckable("source_changed")
        text = artifact_text(record)
        if len(text.encode()) > _MAX_BYTES:
            raise Uncheckable("source_too_large")
        return text
    raise Uncheckable("source_unpinned")


def _number(text):
    # Bound the exponent before constructing exact rationals.
    if not re.fullmatch(
        r"[+-]?(?:[0-9]{1,30}(?:\.[0-9]{0,30})?|\.[0-9]{1,30})(?:[eE][+-]?[0-9]{1,2})?", text
    ):
        raise Uncheckable("invalid_number")
    return Fraction(text)


def _legacy_spec(observation, columns, statement):
    """Only a complete two-arm CSV and an explicit, directed comparison."""
    labels = observation["contrast"].split(" minus ")
    if (
        len(columns) != 2
        or len(labels) != 2
        or labels[0] == labels[1]
        or not all(_IDENTIFIER.fullmatch(x) for x in labels)
        or observation["count_unit"] not in ("pair", "pairs", "distinct pairs")
        or observation["locator"].lower() not in ("rows 2 and 3", "rows 2-3", "whole file")
    ):
        raise Uncheckable("calculation_required")
    left, right = map(re.escape, labels)
    # This grammar deliberately rejects negations, qualifiers and compound claims.
    match = re.fullmatch(
        rf"(?:in this (?:one )?pair, )?(?:the )?(?:\w+ )?{left}(?: \w+)? "
        rf"(?:has|is) strictly (fewer|less|lower|smaller|more|higher|greater|larger)"
        rf"(?: \w+){{0,3}} than (?:the )?{right}(?: \w+)?[.]?",
        statement,
        re.I,
    )
    if not match or re.search(
        r"\b(?:not|never|no|neither|without|except|unless|if|or|and)\b", statement, re.I
    ):
        raise Uncheckable("ambiguous_proposition")
    op = "<" if match[1].lower() in ("fewer", "less", "lower", "smaller") else ">"
    return dict(
        arm_column=next(x for x in columns if x != observation["metric"]),
        pair_column=None,
        left=labels[0],
        right=labels[1],
        comparison=op,
        threshold=0,
    )


def _recompute(text, observation, statement):
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    columns = next(reader, [])
    metric = observation["metric"]
    if (
        not columns
        or not all(columns)
        or len(set(columns)) != len(columns)
        or metric not in columns
    ):
        raise Uncheckable("ambiguous_columns")
    spec = observation.get("calculation")
    if spec is None:
        spec = _legacy_spec(observation, columns, statement)
    else:
        if not valid_calculation(spec) or not _IDENTIFIER.fullmatch(metric):
            raise Uncheckable("invalid_calculation")
        args = ",".join(
            [metric, spec["arm_column"], spec["left"], spec["right"], spec["pair_column"]]
        )
        formula = f"paired_mean_difference({args}) {spec['comparison']} {spec['threshold']}"
        if (
            statement != formula
            or observation["contrast"] != f"{spec['left']} minus {spec['right']}"
            or observation["count_unit"] not in ("pairs", "distinct pairs")
            or observation["locator"] != "whole file"
        ):
            raise Uncheckable("calculation_statement_mismatch")
    arm, pair = spec["arm_column"], spec["pair_column"]
    if (
        arm not in columns
        or arm == metric
        or (pair and (pair not in columns or pair in (arm, metric)))
    ):
        raise Uncheckable("ambiguous_columns")
    left, right = spec["left"], spec["right"]
    samples = {}
    for values in reader:
        if len(values) != len(columns):
            raise Uncheckable("invalid_csv")
        row = dict(zip(columns, values))
        unit = row[pair] if pair else "single"
        if not unit.strip() or unit.strip() != unit or row[arm] not in (left, right):
            raise Uncheckable("unknown_sample_or_arm")
        group = samples.setdefault(unit, {})
        if len(samples) > _MAX_PAIRS or row[arm] in group:
            raise Uncheckable("duplicate_or_excess_samples")
        group[row[arm]] = _number(row[metric])
    if not samples or any(len(g) != 2 for g in samples.values()):
        raise Uncheckable("incomplete_pairs")
    observed = sum(g[left] - g[right] for g in samples.values()) / len(samples)
    threshold = Fraction(str(spec["threshold"]))
    positive = observed < threshold if spec["comparison"] == "<" else observed > threshold
    return observed, len(samples), "supports" if positive else "challenges"


def verify_measurements(state, judgment):
    """Require every comparison to agree. Fail closed without erasing a report."""
    from core.scientific_questions import problems

    result = dict(verifier=VERSION, status="unverified", checks=[], reasons=[])
    observations = judgment.get("observations")
    if not observations or problems(judgment):
        result["reasons"].append(
            "observations_missing" if not observations else "malformed_observations"
        )
        return result
    for index, obs in enumerate(observations):
        if obs["relation"] not in ("supports", "challenges"):
            result["reasons"].append("mixed_or_unresolved")
            break
        try:
            ref = obs["source"].strip()
            data = _source(state, judgment, ref)
            value, count, relation = _recompute(data, obs, judgment.get("proposition") or "")
        except Uncheckable as exc:
            result["reasons"].append(str(exc))
            break
        except (OSError, ValueError, TypeError, KeyError, csv.Error, OverflowError):
            result["reasons"].append("unreadable_evidence")
            break
        result["checks"].append(
            dict(
                index=index,
                source_hash=judgment["evidence_pins"][ref],
                estimate=str(value),
                n_used=count,
                relation=relation,
            )
        )
        estimate = obs["estimate"]
        # Accept the correctly rounded JSON float for a non-terminating mean.
        if Fraction(str(estimate)) != value and not (
            type(estimate) is float and float(value) == estimate
        ):
            result["reasons"].append("estimate_mismatch")
        if obs["n_used"] != count:
            result["reasons"].append("sample_count_mismatch")
        if obs["relation"] != relation:
            result["reasons"].append("direction_mismatch")
        if result["reasons"]:
            result["status"] = "mismatch"
            break
    if not result["reasons"]:
        result["status"] = "recomputed"
    return result
