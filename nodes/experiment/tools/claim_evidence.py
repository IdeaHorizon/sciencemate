"""Describe what finish actually observed, without interpreting scientific prose.

Only a read numeric field belonging to this run can enter Core's measurement
projection. A verified field in a prior input remains a useful observation.
Arbitrary checks, including a script printing success, cannot discharge a
scientific statement. All rows are explanatory and never gate finish.
"""
from __future__ import annotations

from collections import Counter
import os

from core.ledger import record_version, sha256_text
from core.prereg_commitments import NUMERIC, STATEMENT, parse_questions

try:
    from . import run_contract
    from .content_verification import is_finite_number
except ImportError:  # standalone harness loader
    from tools import run_contract
    from tools.content_verification import is_finite_number


def _bound_items(state):
    contract = run_contract.load_run_contract(state)
    if not all(contract.get(k) for k in ("prereg_artifact_id", "prereg_version", "prereg_content_hash")):
        return {}, None
    record = run_contract.load_bound_frozen_prereg(state)
    if not record:
        return {}, None
    content = record.get("content") or ""
    binding = {"artifact_id": record["id"], "version": record_version(record),
               "content_hash": sha256_text(content)}
    if (binding["content_hash"] != contract["prereg_content_hash"]
            or binding["artifact_id"] != contract["prereg_artifact_id"]
            or str(binding["version"]) != str(contract["prereg_version"])):
        return {}, None
    items = {}
    for question in parse_questions(content).values():
        for item in question.closure:
            # One measured value may serve several thresholds for the same
            # metric. A reused statement ID cannot select one procedure.
            if item.key not in items:
                items[item.key] = item.kind
            elif items[item.key] != NUMERIC or item.kind != NUMERIC:
                items[item.key] = "ambiguous"
    return items, binding


def _file_observation(result, method):
    if method.get("kind") != "file" or result.get("passed") is not True:
        return None
    evidence = result.get("evidence") or {}
    content = evidence.get("content_verification") or {}
    if content.get("passed") is not True:
        return None
    kind = evidence.get("object_kind")
    producers = evidence.get("producers") or []
    if kind == "runtime_record_reference":
        source = "runtime_record"
    elif kind == "existing_input_reference":
        source = "existing_input"
    elif len(producers) == 1 and producers[0]:
        source = "current_run_output"
    else:
        source = "unattributed"
    observed = {"check": result["name"], "source": source, "path": evidence.get("path"),
                "sha256": (evidence.get("identity_now") or {}).get("sha256")}
    if source == "current_run_output":
        observed["producer"] = producers[0]
        action = evidence.get("measurement_action") or {}
        if action.get("action_id") == producers[0] and action.get("tool"):
            # The execution ledger, evaluated by finish, owns this attribution.
            observed["measurement_action"] = action
    elif source == "existing_input":
        observed["input_reference"] = evidence.get("input_reference")
    elif source == "runtime_record":
        observed["record_reference"] = evidence.get("record_reference")
    for key in ("json_pointer", "json_value", "matched_pointers"):
        if key in content:
            observed[key] = content[key]
    return observed


def _trusted(row):
    return bool(row and row["source"] in {"current_run_output", "existing_input"}
                and row["path"] and row["sha256"])


def _pointers(row):
    pointers = set(row.get("matched_pointers") or [])
    if "json_pointer" in row:
        pointers.add(row["json_pointer"])
    return pointers


def _result_fields(row, trigger):
    if not _trusted(row):
        return set()
    pointers = _pointers(row)
    canonical_path = _field_id(row)[0]
    if trigger and canonical_path == _field_id(trigger)[0]:
        # Checking the same trigger value twice supplies no branch output.
        pointers.discard(trigger["json_pointer"])
    return {(canonical_path, p) for p in pointers}


def _field_id(row):
    return (os.path.normcase(os.path.normpath(row["path"])), row.get("json_pointer"))


def _verified_formal_checks(formal_obligations, checks):
    """Only the dispatcher's frozen check for this precise key can certify it."""
    obligations = {ob["id"]: ob for ob in formal_obligations}
    key_counts = Counter(ob["id"] for ob in formal_obligations)
    result_counts = Counter(row["name"] for row in checks)
    verified = {}
    for row in checks:
        key = row["name"]
        ob = obligations.get(key, {})
        if (key_counts[key] != 1 or result_counts[key] != 1 or ob.get("kind") != "check"
                or ob.get("required") is not True or row.get("required") is not True
                or row.get("passed") is not True or row.get("source") != ob.get("source")
                or not str(ob.get("source", "")).startswith("node_inputs.")):
            continue
        evidence = row.get("evidence") or {}
        marker = ob.get("expect_stdout_contains")
        if (evidence.get("executed") is not True or evidence.get("error") or not evidence.get("action_id")
                or not ob.get("command") or evidence.get("command") != ob["command"]
                or type(evidence.get("exit_code")) is not int
                or evidence["exit_code"] != ob.get("expect_exit", 0)
                or (marker and (evidence.get("marker") != marker or evidence.get("marker_found") is not True))):
            continue
        verified[key] = {"name": key, "action_id": evidence["action_id"], "source": ob["source"]}
    return verified


def _evaluate_entry(entry, checks, observations, kinds, duplicate_keys, contradictions, formal_checks):
    key = entry.get("commitment")
    names = entry.get("check_names") or []
    claim = {"requirement": entry["requirement"], "observations": []}
    if entry.get("agree"):
        claim["agree"] = True
    if key:
        claim["commitment"] = key
    condition = entry.get("condition")
    trigger = None
    if condition:
        trigger_id = condition["check_name"]
        trigger = observations.get(trigger_id)
        names = [name for name in names if name != trigger_id]
        claim["condition"] = {"below": condition["below"], "observation": trigger,
                              "basis": "model_interpretation_of_task"}
    observed = [observations[n] for n in names if observations.get(n)]
    claim["observations"] = observed
    if condition:
        if not (_trusted(trigger) and "json_pointer" in trigger and is_finite_number(trigger.get("json_value"))
                and _field_id(trigger) not in contradictions):
            return {**claim, "status": "trigger_unknown", "reason": "Trigger field was not verified."}
        if trigger["json_value"] >= condition["below"]:
            return {**claim, "status": "not_triggered", "reason": "Observed trigger is at or above the threshold."}
    complete = bool(names) and all(checks.get(n, {}).get("passed") is True for n in names)
    fields = [_result_fields(o, trigger) for o in observed]
    field_observations = [o for o, group in zip(observed, fields) if group]
    distinct_results = {frozenset(group) for group in fields if group}
    if not complete or not field_observations or (condition and len(distinct_results) != len(names)):
        return {**claim, "status": "missing_branch_evidence" if condition else "unverified",
                "reason": "A check failed, or no distinct result field was verified."}
    if claim.get("agree"):
        numeric = [o for o in field_observations if "json_pointer" in o and is_finite_number(o.get("json_value"))]
        if len(numeric) != len(names) or len({_field_id(o) for o in numeric}) < 2:
            return {**claim, "status": "unverified",
                    "reason": "Agreement requires numeric reads of at least two distinct fields."}
        if len({o["json_value"] for o in numeric}) != 1:
            return {**claim, "status": "conflicting", "reason": "The compared result values disagree."}
    if any(_field_id(o) in contradictions for o in field_observations):
        return {**claim, "status": "conflicting", "reason": "Repeated reads of the same field disagree."}
    if not key:
        return {**claim, "status": "observed_result", "reason": "Result fields were checked."}
    if key in duplicate_keys:
        return {**claim, "status": "unverified", "reason": "More than one requirement declared this commitment."}
    if key not in kinds:
        return {**claim, "status": "observed_result", "reason": "No matching commitment in an exactly bound protocol."}
    if kinds[key] == STATEMENT and key in formal_checks:
        if not condition or all(o.get("measurement_action") for o in field_observations):
            return {**claim, "status": "discharged", "formal_check": formal_checks[key],
                    "evidence_checks": [key, *(o["check"] for o in field_observations)],
                    "reason": "Dispatch's frozen check for this statement passed with verified result fields."}
    if kinds.get(key) != NUMERIC:
        return {**claim, "status": "observed_result",
                "reason": "Checked fields do not establish the meaning or completion of a scientific statement."}
    # Use the contracted field name, not model text or the expected value in a
    # check. A differently named / nested estimate has no such binding.
    pointer = "/" + key.replace("~", "~0").replace("/", "~1")
    metric = [o for o in field_observations if o.get("json_pointer") == pointer]
    if (not metric or any(not o.get("measurement_action") or not is_finite_number(o.get("json_value"))
                          for o in metric)):
        return {**claim, "status": "observed_result",
                "reason": "No unambiguous current-run numeric observation of the contracted field."}
    values = {o["json_value"] for o in metric}
    if len(values) != 1:
        return {**claim, "status": "conflicting", "reason": "Observed metric values disagree."}
    return {**claim, "status": "measured", "value": metric[0]["json_value"],
            "evidence_checks": [o["check"] for o in metric]}


def summarize(state, interpreted, checks, formal_obligations=()):
    """Build the delivery view from already executed methods; no new executions."""
    entries = interpreted.get("requirements") or []
    methods = {m["id"]: m for m in interpreted.get("checks") or []}
    by_name = {r["name"]: r for r in checks}
    observations = {name: _file_observation(row, methods.get(name, {})) for name, row in by_name.items()}
    seen = {}
    contradictions = set()
    for row in observations.values():
        if _trusted(row) and "json_pointer" in row and is_finite_number(row.get("json_value")):
            field = _field_id(row)
            version_and_value = (row["sha256"], row["json_value"])
            if seen.setdefault(field, version_and_value) != version_and_value:
                contradictions.add(field)
    counts = Counter(e["commitment"] for e in entries if e.get("commitment"))
    binding_issue = None
    try:
        kinds, binding = _bound_items(state) if counts else ({}, None)
    except Exception as exc:
        # This optional metadata projection must not prevent an honest delivery
        # when an old artifact/history cannot be read. No positive projection.
        kinds, binding = {}, None
        binding_issue = type(exc).__name__
    duplicates = {key for key, count in counts.items() if count > 1}
    formal_checks = _verified_formal_checks(formal_obligations, checks) if counts else {}
    items = [_evaluate_entry(e, by_name, observations, kinds, duplicates, contradictions, formal_checks)
             for e in entries]
    # A separate successful check of A cannot override an explicit A/B discrepancy
    # on the same observed field in this delivery.
    disputed = {_field_id(o) for item in items if item.get("agree") and item["status"] == "conflicting"
                for o in item["observations"] if _trusted(o) and "json_pointer" in o}
    metrics, discharges = {}, {}
    for item in items:
        if item["status"] not in {"measured", "discharged"}:
            continue
        if any(_field_id(o) in disputed for o in item["observations"] if _trusted(o)):
            item.pop("value", None)
            del item["evidence_checks"]
            item.update(status="conflicting", reason="A comparison disputes the evidence for this commitment.")
            continue
        fact = {"status": item["status"], "evidence": "checks: " + ", ".join(item["evidence_checks"]),
                "prereg_binding": binding}
        if item["status"] == "measured":
            metrics[item["commitment"]] = {**fact, "value": item["value"]}
        else:
            discharges[item["commitment"]] = {**fact, "check_action": item["formal_check"]["action_id"]}
    summary = {"items": items, "measured_metrics": metrics, "closure_discharges": discharges}
    if binding is not None:
        # Omission from this report says nothing about historical execution.
        summary["prereg_binding"] = binding
        summary["unassessed_commitments"] = sorted(kinds.keys() - counts.keys())
    if binding_issue:
        summary["binding_issue"] = binding_issue
    return summary
