"""Describe what finish actually observed, without interpreting scientific prose.

Only a read numeric field belonging to this run can enter Core's measurement
projection. A verified field in a prior input remains a useful observation.
Arbitrary checks, including a script printing success, cannot discharge a
scientific statement. All rows are explanatory and never gate finish.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import os

from core.ledger import record_version, sha256_text
from core.prereg_commitments import NUMERIC, STATEMENT, parse_questions

try:
    from . import obligations, run_contract
    from .content_verification import is_finite_number
except ImportError:  # standalone harness loader
    from tools import obligations, run_contract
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
    if method.get("kind") != "file":
        return None
    evidence = result.get("evidence") or {}
    content = evidence.get("content_verification") or {}
    counter = content.get("counter_observation")
    if not counter and (result.get("passed") is not True or content.get("passed") is not True):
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
    if counter:
        return {**observed, **counter, "counterevidence_only": True}
    for key in ("json_pointer", "json_value", "matched_pointers"):
        if key in content:
            observed[key] = content[key]
    return observed


def _trusted(row):
    return bool(row and row["source"] in {"current_run_output", "existing_input"}
                and row["path"] and row["sha256"])


_INDEX_STATUS = {
    "conflicting": "读数冲突", "missing_branch_evidence": "补做证据不足",
    "trigger_unknown": "触发条件未核实", "unverified": "字段依据不足",
    "not_triggered": "未触发", "observed_result": "已核对字段",
    "measured": "已记录测量值", "discharged": "约定检查已兑现",
}
_INDEX_SOURCE = {
    "current_run_output": "本轮产物", "existing_input": "已有输入",
    "runtime_record": "运行记录", "unattributed": "来源未确认",
}


def _inline(text, limit=64):
    # Only a display label. Keep untrusted filenames, selectors and model text
    # inside one Markdown code span. The original strings remain in clean.
    label = " ".join(text[:limit].split()).replace("`", r"\u0060")
    return f"`{label}{'…' if len(text) > limit else ''}`"


def _field_preview(row, action_positions):
    source = _INDEX_SOURCE.get(row["source"], "来源未确认")
    filename = os.path.basename(row["path"] or "") or "路径未记录"
    digest = (row.get("sha256") or "")[:12]
    location = f"{source} {_inline(filename)}" + (f" `{digest}`" if digest else "")
    if row.get("producer") in action_positions:
        location += f" 写入记录 `actions[{action_positions[row['producer']]}]`"
    if "json_value" in row:
        pointer = _inline(row["json_pointer"]) if row["json_pointer"] else "根值"
        suffix = "（另有断言未通过，仅用于核对冲突）" if row.get("counterevidence_only") else ""
        return f"{location} {pointer} = {row['json_value']}{suffix}"
    # json_equals stores matched selectors, not observed values. Never
    # substitute the submitted expectation for a value read from the file.
    pointers = row.get("matched_pointers") or []
    if not pointers:
        return location
    first = _inline(pointers[0]) if pointers[0] else "根值"
    return f"{location} 字段匹配 {first}" + (f" 等 {len(pointers)} 项" if len(pointers) > 1 else "")


def _failed_lookups(evaluation):
    """Link unsuccessful field checks without representing requests as readings."""
    plan = evaluation.get("task_verification") or {}
    methods = {m["id"]: m for m in plan.get("checks") or [] if m["kind"] == "file"}
    failed = {}
    for n, check in enumerate(evaluation.get("checks") or []):
        method = methods.get(check["name"])
        if not method or check.get("passed") is not False or check.get("applicable") is False:
            continue
        content = (check.get("evidence") or {}).get("content_verification") or {}
        pointer = next(iter(content.get("failed_pointers") or []),
                       method.get("json_value", next(iter(method.get("json_equals") or {}), None)))
        if pointer is None:
            continue
        filename = os.path.basename(method["path"])
        field = _inline(pointer) if pointer else "根值"
        failed[check["name"]] = f"未核实 · 请求字段 {_inline(filename)} {field} · 见 `evaluation.checks[{n}]`"
    return failed


_UNRESOLVED = {"conflicting": 0, "missing_branch_evidence": 1, "trigger_unknown": 1, "unverified": 1}


def _preview_order(pair):
    # Readers should see the comparison that found a discrepancy before its
    # consequences on other claims, even if the latter were declared first.
    item = pair[1]
    return _UNRESOLVED.get(item["status"], 2), not item.get("agree")


def unresolved_preview(claims):
    """Flag gaps before an attached report, even when the authored text omits them."""
    issues = [(i, item) for i, item in enumerate((claims or {}).get("items", []))
              if item["status"] in _UNRESOLVED]
    if not issues:
        return []
    issues.sort(key=_preview_order)
    return [f"**需复核的证据有 {len(issues)} 项**　详见同版 `evaluation.claim_evidence.items`。", "",
            *(f"- {_INDEX_STATUS[item['status']]} · `items[{i}]` · {_inline(item['requirement'], 90)}"
              for i, item in issues[:3]), ""]


def render_index(claims, evaluation=None, *, actions=()):
    """Bounded navigation into this exact delivery, never a second evaluation."""
    items = (claims or {}).get("items") or []
    if not items:
        return []
    lines = [
        "## 证据索引", "",
        "核查项来自提交说明，读数来自文件。写入文件不代表重新计算，字段核对不能代替独立验证。",
        "按下标查同版 `clean_results.evaluation.claim_evidence.items`。"
        "完整路径、SHA-256（此处显示前 12 位）和来源见对应记录。", "",
    ]
    # Keep original zero-based indices even when surfacing disagreements first.
    remaining = 2200
    action_positions = {a["action_id"]: i for i, a in enumerate(actions)}
    failed = _failed_lookups(evaluation or {})
    requirements = ((evaluation or {}).get("task_verification") or {}).get("requirements") or []
    ordered = sorted(enumerate(items), key=_preview_order)
    for shown, (i, item) in enumerate(ordered):
        status = _INDEX_STATUS.get(item["status"], "状态见原记录")
        group = [f"- **{status}** · `items[{i}]` · {_inline(item['requirement'], 90)}"]
        condition = item.get("condition")
        if condition:
            trigger = condition.get("observation")
            value = _field_preview(trigger, action_positions) if trigger else "未取得"
            group.append(f"  - 条件读数（申报条件为低于 {condition['below']}） {value}")
        observations = item["observations"]
        for j, row in enumerate(observations[:3]):
            group.append(f"  - `observations[{j}]` {_field_preview(row, action_positions)}")
        if len(observations) > 3:
            group.append(f"  - 另有 {len(observations) - 3} 条读数或匹配记录，见同一项。")
        if failed and i < len(requirements):
            entry = requirements[i]
            names = [(entry.get("condition") or {}).get("check_name"), *entry["check_names"]]
            misses = [failed[name] for name in names if name in failed]
            group.extend(f"  - {miss}" for miss in misses[:3])
            if len(misses) > 3:
                group.append(f"  - 另有 {len(misses) - 3} 条未核实，见同版检查记录。")
        remaining -= sum(len(line) + 1 for line in group)
        if remaining < 0:
            lines.append(f"- 索引省略 {len(items) - shown} 项，完整记录见同版整理结果。")
            break
        lines.extend(group)
    return [*lines, ""]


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


def _metric_pointer(key):
    return "/" + key.replace("~", "~0").replace("/", "~1")


def _numeric_read(row, trigger=None):
    # A single check may include both json_value and json_equals. Extra
    # matches do not turn the condition itself into a branch measurement.
    return (_trusted(row) and "json_pointer" in row and is_finite_number(row.get("json_value"))
            and (not trigger or _field_id(row) != _field_id(trigger)))


def _condition_status(trigger, condition, disputed):
    if not _numeric_read(trigger) or trigger.get("counterevidence_only") or _field_id(trigger) in disputed:
        return "trigger_unknown"
    if trigger["json_value"] >= condition["below"]:
        return "not_triggered"
    return None


def _unresolved_comparisons(state, skipped):
    """Match skipped comparisons to other reads in the same coordinate system.

    Resolving a selector establishes no observed value or disagreement.
    """
    fields = set()
    for group in skipped:
        for selector in group.get("selectors", ()):
            try:
                path = obligations.resolve_path(state, selector["path"])
            except (ValueError, OSError, RuntimeError):
                continue
            canonical = _field_id({"path": str(path)})[0]
            fields.update((canonical, pointer) for pointer in selector["pointers"])
    return fields


def _field_issues(entries, observations, kinds, unresolved, skipped_keys, prior=()):
    """Resolve only declared equality and same-metric dependencies on verified reads."""
    numbers = {name: row for name, row in observations.items() if _numeric_read(row)}
    inconsistent, seen = set(prior), {}
    for row in numbers.values():
        field = _field_id(row)
        fact = (row["sha256"], row["json_value"])
        if seen.setdefault(field, fact) != fact:
            inconsistent.add(field)

    def conflicts(excluded):
        # A missing field cannot vote, break a tie or erase an existing conflict.
        # An explicitly compared trigger can contradict a result, even though
        # the trigger alone cannot prove that a fallback was performed.
        groups = defaultdict(list)
        for index, entry in enumerate(entries):
            condition = entry.get("condition")
            trigger = numbers.get(condition["check_name"]) if condition else None
            if condition and _condition_status(trigger, condition, excluded):
                continue
            key = entry.get("commitment")
            pointer = _metric_pointer(key) if kinds.get(key) == NUMERIC else None
            for name in entry["check_names"]:
                row = numbers.get(name)
                if not row:
                    continue
                if entry.get("agree"):
                    groups[("comparison", index)].append(_field_id(row))
                if (row["json_pointer"] == pointer and row.get("measurement_action")
                        and _numeric_read(row, trigger)):
                    groups[("metric", key)].append(_field_id(row))

        # A=B and A=C have the same scope as A=B=C. Connect each group
        # through one member, then propagate disagreements only to its peers.
        peers = defaultdict(set)
        disputed = inconsistent.copy()
        incomplete = unresolved.copy()
        for (kind, key), (first, *others) in groups.items():
            if kind == "metric" and key in skipped_keys:
                incomplete.add(first)
            for field in others:
                peers[first].add(field)
                peers[field].add(first)
                if seen[first][1] != seen[field][1]:
                    disputed.add(first)

        def connected(seeds):
            affected = seeds.copy()
            pending = list(affected)
            while pending:
                for field in peers[pending.pop()] - affected:
                    affected.add(field)
                    pending.append(field)
            return affected

        # Incompleteness travels along the same dependencies, but never
        # invents a numerical disagreement or hides one that was observed.
        return connected(disputed), connected(incomplete)

    # A comparison may depend on a trigger disputed by another comparison.
    # Excluding more triggers can only remove edges. Alternate the certain
    # and possible sets until the latter stops shrinking. Circular support
    # cannot certify itself. Independent components remain usable.
    possible = conflicts(set())
    if not any(possible) or not any(entry.get("condition") for entry in entries):
        return possible
    while True:
        certain = conflicts(set.union(*possible))
        narrowed = conflicts(set.union(*certain))
        if narrowed == possible:
            return possible
        possible = narrowed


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


def _evaluate_entry(entry, checks, observations, kinds, duplicate_keys, field_issues, formal_checks):
    disputed, incomplete = field_issues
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
        status = _condition_status(trigger, condition, disputed | incomplete)
        if status:
            reason = "Observed trigger is at or above the threshold."
            if status == "trigger_unknown":
                contested = bool(_numeric_read(trigger) and _field_id(trigger) in disputed)
                claim["condition"]["disputed"] = contested
                reason = "Trigger field is disputed." if contested else "Trigger field was not verified."
                if not contested and _numeric_read(trigger) and _field_id(trigger) in incomplete:
                    reason = "A related verification group for the trigger was skipped."
            return {**claim, "status": status, "reason": reason}
    missing = [n for n in names if checks.get(n, {}).get("passed") is not True]
    if missing:
        claim["missing_checks"] = missing
    failures = [n for n in names if n in missing or (observations.get(n) or {}).get("counterevidence_only")]
    if failures:
        claim["unverified_checks"] = failures
    fields = [_result_fields(o, trigger) for o in observed]
    if any(not group.isdisjoint(disputed) for group in fields):
        return {**claim, "status": "conflicting", "reason": "The result depends on a disputed field."}
    if any(not group.isdisjoint(incomplete) for group in fields):
        return {**claim, "status": "unverified", "reason": "A related verification group for this result was skipped."}
    field_observations = [o for o, group in zip(observed, fields) if group]
    distinct_results = {frozenset(group) for group in fields if group}
    if not names or failures or not field_observations or (condition and len(distinct_results) != len(names)):
        return {**claim, "status": "missing_branch_evidence" if condition else "unverified",
                "reason": "A check failed, or no distinct result field was verified."}
    if claim.get("agree"):
        numeric = [o for o in field_observations if _numeric_read(o, trigger)]
        if len(numeric) != len(names) or len({_field_id(o) for o in numeric}) < 2:
            return {**claim, "status": "unverified",
                    "reason": "Agreement requires numeric reads of at least two distinct fields."}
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
    pointer = _metric_pointer(key)
    metric = [o for o in field_observations if _numeric_read(o, trigger) and o["json_pointer"] == pointer]
    if not metric or any(not o.get("measurement_action") for o in metric):
        return {**claim, "status": "observed_result",
                "reason": "No unambiguous current-run numeric observation of the contracted field."}
    return {**claim, "status": "measured", "value": metric[0]["json_value"],
            "evidence_checks": [o["check"] for o in metric]}


def _selector(member):
    return _field_id({"path": member["path"], "json_pointer": member["field"]})


def agreement_rechecked(members, items):
    """A revision may check the same fields without redeclaring output paths."""
    wanted = {_selector(m) for m in members}
    for item in items:
        if not item.get("agree") or item["status"] not in {"observed_result", "measured", "discharged"}:
            continue
        readings = {_field_id(o) for o in item["observations"] if _numeric_read(o) and o.get("producer")}
        if wanted <= readings:
            return True
    return False


def _prior_dependencies(previous, observations):
    scope = ((previous or {}).get("evaluation") or {}).get("evidence_scope") or {}
    reads = {(_field_id(o)[0], o["sha256"], o["producer"]) for o in observations.values()
             if _trusted(o) and o.get("producer")}
    for ref in scope.get("field_disputes", ()):
        members = ref.get("agreement")
        if members:
            active = {_selector(m) for m in members
                      if any((_selector(m)[0], m["sha256"], producer) in reads for producer in m["producers"])}
            if active:
                yield members, active


def summarize(state, interpreted, checks, formal_obligations=(), previous=None):
    """Build the delivery view from already executed methods; no new executions."""
    entries = interpreted.get("requirements") or []
    methods = {m["id"]: m for m in interpreted.get("checks") or []}
    by_name = {r["name"]: r for r in checks}
    observations = {name: _file_observation(row, methods.get(name, {})) for name, row in by_name.items()}
    counts = Counter(e["commitment"] for e in entries if e.get("commitment"))
    binding_issue = None
    try:
        kinds, binding = _bound_items(state) if counts else ({}, None)
    except Exception as exc:
        # This optional metadata projection must not prevent an honest delivery
        # when an old artifact/history cannot be read. No positive projection.
        kinds, binding = {}, None
        binding_issue = type(exc).__name__
    skipped = interpreted.get("skipped_groups") or []
    skipped_keys = {s["commitment"] for s in skipped if s.get("commitment")}
    duplicates = {key for key, count in counts.items() if count > 1} | skipped_keys
    formal_checks = _verified_formal_checks(formal_obligations, checks) if counts else {}
    unresolved = _unresolved_comparisons(state, skipped) if entries else set()
    # Resolve an earlier dispute only with a complete, applicable comparison.
    # Rejecting one trigger may invalidate another proposed correction. Add
    # affected fields monotonically; never rerun a tool or reopen a file.
    dependencies = list(_prior_dependencies(previous, observations)) if previous else []
    prior = set()
    while True:
        issues = _field_issues(entries, observations, kinds, unresolved, skipped_keys, prior)
        items = [_evaluate_entry(e, by_name, observations, kinds, duplicates, issues, formal_checks)
                 for e in entries]
        pending = {field for members, active in dependencies if not agreement_rechecked(members, items)
                   for field in active}
        if pending <= prior:
            break
        prior.update(pending)
    metrics, discharges = {}, {}
    for item in items:
        if item["status"] not in {"measured", "discharged"}:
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
