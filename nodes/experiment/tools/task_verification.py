"""Methods for checking a frozen natural-language task, not a second task contract.

The model interprets requirements; the runtime executes optional checks and
records their results. A proposed checking method is not a new required task
condition. Neither verbatim quotation nor paraphrase proves completeness.
"""
from __future__ import annotations

from typing import Any

try:
    from . import claim_evidence, content_verification, obligations
except ImportError:  # pragma: no cover
    from tools import claim_evidence, content_verification, obligations  # type: ignore


SEMANTIC_COVERAGE = "model_interpretation"
LIMITATION = (
    "Task verification methods are the model's interpretation of the frozen task. "
    "The runtime evaluated declared objects and listed checks, not the semantic completeness "
    "or sufficiency of that interpretation. Arbitrary shell checks do not provide a complete "
    "file-read dependency trace; object identity and command execution are separate evidence."
)


class VerificationError(ValueError):
    """Malformed method declaration, distinct from corrupt persisted task data."""

    def __init__(self, message, *, skipped_groups=None):
        super().__init__(message)
        self.skipped_groups = skipped_groups or []


_COMMON = {"kind", "note"}
_FIELDS = {
    "file": _COMMON | {"path", "non_empty", "json_equals", "json_value"},
    "glob": _COMMON | {"pattern", "min_count"},
    "check": _COMMON | {"command", "expect_exit", "expect_stdout_contains", "timeout_s", "cwd"},
}
_METHOD_SHAPES = {
    "file": '{"kind": "file", "path": "result.txt", "non_empty": false}',
    "glob": '{"kind": "glob", "pattern": "results/*.json", "min_count": 1}',
    "check": '{"kind": "check", "command": "test -f result.txt", "cwd": "<absolute working directory>", "expect_exit": 0}',
}


def prepare(state: Any, verification: Any, *, keep_observations=False) -> dict[str, Any]:
    """Plan independent optional groups before execution. Shared limits apply to the entire request."""
    source = obligations.task_source(state)
    if verification is None or verification == []:
        return {"source_task": source, "semantic_coverage": "not_assessed", "requirements": [], "checks": []}
    if not isinstance(verification, list) or len(verification) > 100:
        raise VerificationError("verification must be an array of at most 100 requirement/check entries")
    if not source:
        raise VerificationError("verification needs the original task text; formal required checks still run without it")
    requested = sum((len(e["checks"]) if isinstance(e.get("checks"), list) else 0) + ("when" in e)
                    for e in verification if isinstance(e, dict))
    if requested > 100:
        raise VerificationError("verification supports at most 100 checks per finish call")

    entries, checks, skipped = [], [], []
    reserved = {row["id"] for row in obligations.frozen(state)}
    for index, entry in enumerate(verification):
        try:
            prepared, methods = _prepare_group(index, entry, reserved, len(checks))
        except VerificationError as exc:
            rejected = _skip(index, entry, str(exc))
            skipped.append(rejected)
            if keep_observations:
                _preserve_reads(rejected, entry, reserved, checks)
            continue
        entries.append(prepared)
        checks.extend(methods)
    if not entries and not keep_observations:
        raise VerificationError(skipped[0]["reason"], skipped_groups=skipped)
    plan = {"source_task": source, "semantic_coverage": SEMANTIC_COVERAGE if entries else "not_assessed",
            "requirements": entries, "checks": checks, "submitted_groups": len(verification)}
    if skipped:
        plan.update(skipped_groups=skipped, issues=[s["reason"] for s in skipped])
    return plan


def _skip(index, entry, reason):
    """Retain dependencies, never executable fragments or values from an invalid group."""
    row = {"index": index, "reason": reason}
    if not isinstance(entry, dict):
        return row
    key = entry.get("commitment")
    if isinstance(key, str) and 0 < len(key.strip()) <= 512:
        row["commitment"] = key.strip()
    methods = entry.get("checks")
    if isinstance(methods, dict):
        methods = [methods]  # Identify links only. The malformed group stays skipped.
    if not isinstance(methods, list):
        return row
    # A rejected comparison must not certify a participant via another group.
    # Do not infer a comparison merely from several unrelated checks.
    if ("agree" in entry and entry["agree"] is not False) or any(
            isinstance(m, dict) and "agree" in m and m["agree"] is not False for m in methods):
        for method in methods:
            if not isinstance(method, dict):
                continue
            path = method.get("path")
            if not isinstance(path, str) or not path.strip():
                continue
            pointer, assertions = method.get("json_value"), method.get("json_equals")
            pointers = list(assertions) if isinstance(assertions, dict) else []
            if isinstance(pointer, str):
                # With both selectors present, only json_value participates in agreement.
                pointers = [pointer]
            if pointers:
                row.setdefault("selectors", []).append({"path": path.strip(), "pointers": pointers})
    return row


def _preserve_reads(rejected, entry, reserved, checks):
    """Keep independent counterevidence without admitting a malformed claim."""
    if not isinstance(entry, dict) or not isinstance(entry.get("checks"), list):
        return
    methods = entry["checks"]
    # A misplaced comparison is still a dependency. Never reinterpret the
    # other half of a comparison, condition or commitment as a standalone read.
    coupled = {"agree", "when", "commitment"}
    if coupled.intersection(entry) or any(isinstance(m, dict) and coupled.intersection(m) for m in methods):
        return
    for method in methods:
        if not (isinstance(method, dict) and method.get("kind") == "file"
                and ("json_equals" in method or "json_value" in method)):
            continue
        try:
            prepared, reads = _prepare_group(rejected["index"], {**entry, "checks": [method]},
                                             reserved, len(checks))
        except VerificationError:
            continue
        if "purpose" in prepared:
            rejected["purpose"] = prepared["purpose"]
        rejected.setdefault("observation_names", []).extend(prepared["check_names"])
        checks.extend(reads)


def _prepare_group(index, entry, reserved, offset):
    # Stage everything locally. Even a late error (including in the condition)
    # must not leave an executable command or a dangling condition in the plan.
    checks = []
    if not isinstance(entry, dict) or set(entry) - {"requirement", "checks", "explanation", "commitment", "when", "agree", "purpose"}:
        raise VerificationError(f"verification[{index}] accepts requirement, checks and optional explanation, commitment, when, agree and purpose")
    requirement = entry.get("requirement")
    if not isinstance(requirement, str) or not requirement.strip():
        raise VerificationError(f"verification[{index}].requirement must explain the task requirement")
    explanation = entry.get("explanation", "")
    if not isinstance(explanation, str):
        raise VerificationError(f"verification[{index}].explanation must be a string")
    methods = entry.get("checks")
    if not isinstance(methods, list) or not methods or len(methods) > 100:
        raise VerificationError(f"verification[{index}].checks needs concrete file/glob/check methods, not a passed assertion")
    prepared_entry = {"requirement": requirement, "explanation": explanation, "check_names": []}
    if "purpose" in entry:
        if entry["purpose"] not in ("support", "observe"):
            raise VerificationError(f"verification[{index}].purpose must be support or observe")
        prepared_entry["purpose"] = entry["purpose"]
    commitment = entry.get("commitment")
    if isinstance(commitment, str) and 0 < len(commitment.strip()) <= 512:
        prepared_entry["commitment"] = commitment.strip()
    agree = entry.get("agree", False)
    if type(agree) is not bool:
        raise VerificationError(f"verification[{index}].agree must be true or false")
    if agree:
        if len(methods) < 2 or not all(isinstance(m, dict) and m.get("kind") == "file"
                and isinstance(m.get("path"), str) and isinstance(m.get("json_value"), str) for m in methods):
            raise VerificationError(f"verification[{index}].agree needs at least two file observations with json_value")
        selectors = {(m["path"].strip(), m["json_value"]) for m in methods}
        if len(selectors) != len(methods):
            raise VerificationError(f"verification[{index}].agree needs distinct file and pointer pairs")
        prepared_entry["agree"] = True
    methods_to_observe = methods
    if "when" in entry:
        condition = entry["when"]
        if (not isinstance(condition, dict) or set(condition) != {"path", "json_value", "below"}
                or not content_verification.is_finite_number(condition["below"])):
            raise VerificationError(f"verification[{index}].when needs path, json_value and a finite below threshold")
        if not all(isinstance(m, dict) and m.get("kind") == "file"
                   and ("json_equals" in m or "json_value" in m) for m in methods):
            raise VerificationError(f"verification[{index}].when only applies to read-only JSON result observations")
        methods_to_observe = [*methods, {"kind": "file", "path": condition["path"], "json_value": condition["json_value"]}]
    for method_index, method in enumerate(methods_to_observe):
        if not isinstance(method, dict) or not isinstance(method.get("kind"), str) or method["kind"] not in _FIELDS:
            raise VerificationError(f"verification[{index}].checks[{method_index}] must have kind file, glob or check")
        kind = method["kind"]
        location = (f"verification[{index}].checks[{method_index}]" if method_index < len(methods)
                    else f"verification[{index}].when")
        unsupported = set(method) - _FIELDS[kind]
        if unsupported:
            hint = (f"Place verification[{index}].agree beside checks, only for observations "
                    "of the same quantity. " if "agree" in unsupported else "")
            raise VerificationError(
                f"{location}: {kind} has unsupported fields {sorted(unsupported)}; "
                f"{hint}accepted fields: {', '.join(sorted(_FIELDS[kind]))}. "
                f"Valid shape: {_METHOD_SHAPES[kind]}. "
                "Results, IDs and required flags belong to the runtime. "
                "This optional declaration is recorded without executing its checks."
            )
        primary = {"file": "path", "glob": "pattern", "check": "command"}[kind]
        if not isinstance(method.get(primary), str) or not method[primary].strip():
            raise VerificationError(
                f"{location}: {kind} needs a non-empty {primary}. "
                f"Valid shape: {_METHOD_SHAPES[kind]}. "
                "This optional declaration is recorded without executing its checks."
            )
        for key in ("note", "expect_stdout_contains", "cwd"):
            if key in method and not isinstance(method[key], str):
                raise VerificationError(f"{location}: {key} must be a string")
        for key in ("min_count", "expect_exit", "timeout_s"):
            if key in method and type(method[key]) is not int:
                raise VerificationError(f"{location}: {key} must be an integer")
        if "non_empty" in method and type(method["non_empty"]) is not bool:
            raise VerificationError(f"{location}: non_empty must be a boolean")
        if method.get("min_count", 1) < 1 or not 1 <= method.get("timeout_s", 120) <= 300:
            raise VerificationError(f"{location}: min_count must be positive and timeout_s between 1 and 300")
        try:
            row = obligations._normalize(method, offset + len(checks), source="model_interpretation")
        except obligations.ObligationError as exc:
            raise VerificationError(f"{location}: {exc}") from exc
        # Model-authored checks are observations, never additions to the
        # frozen task. A mistaken grep must not require rewriting correct
        # research files or repeating finish to obtain a completion license.
        row["required"] = False
        if kind == "file":
            # A method does not silently add a task-level size condition.
            # Keep the frozen formal-obligation default in _normalize intact.
            row["non_empty"] = method.get("non_empty", False)
        # Names only join the derived result rows; they are not task or job identities.
        name = f"task_verification_{offset + len(checks)}"
        while name in reserved:
            name += "_"
        row["id"] = name
        row["requirement"] = requirement
        checks.append(row)
        if method_index < len(methods):
            prepared_entry["check_names"].append(name)
        else:
            prepared_entry["condition"] = {"check_name": name, "below": entry["when"]["below"]}
    return prepared_entry, checks



def _evidence_groups(interpreted, claims):
    """Only accepted groups have corresponding claim items."""
    items = (claims or {}).get("items", [])
    for index, entry in enumerate(interpreted["requirements"]):
        yield entry, items[index] if items else {}, {"requirement_index": index}
    for skipped in interpreted.get("skipped_groups", []):
        if names := skipped.get("observation_names"):
            yield {"check_names": names, "purpose": skipped.get("purpose")}, {}, {
                "skipped_group_index": skipped["index"]}


def _matches_object(ref, objects):
    obj = objects.get(ref.get("path"))
    return bool(obj and ref.get("sha256") and ref["sha256"] == (obj.get("identity_now") or {}).get("sha256")
                and ref.get("producers") == obj.get("producers"))


def _agreement_members(item, objects):
    """Only bind values actually read from the delivered generations."""
    members, values = {}, set()
    for read in item.get("observations", []):
        path, field = read.get("path"), read.get("json_pointer")
        if not isinstance(field, str) or not content_verification.is_finite_number(read.get("json_value")):
            continue
        if not read.get("producer"):
            continue
        ref = {"path": path, "field": field, "sha256": read.get("sha256"), "producers": [read["producer"]]}
        if _matches_object(ref, objects):
            members[path, field] = ref
            values.add(read["json_value"])
    # A conflict propagated through other checks need not be a disagreement
    # between these particular fields. Preserve only direct counterexamples.
    if len(members) < 2 or (item["status"] == "conflicting" and len(values) < 2):
        return []
    return [members[key] for key in sorted(members)]


def _selectors(members):
    return frozenset((ref["path"], ref["field"]) for ref in members)


def evidence_scope(interpreted, checks, claims, previous=None):
    """Summarize existing observations. A check exit alone never proves file contents."""
    results = {c["name"]: c for c in checks}
    objects = {c["evidence"]["path"]: c["evidence"] for c in checks if c.get("passed")
               and c.get("assessment_kind") == "delivery_object" and c["evidence"].get("path")}
    concerns, disputed, compared = [], set(), set()
    disagreements, limited_reads = {}, set()
    content_reads = 0
    # Compare with the original assignment independently of model-selected
    # methods. Only the same field of the same observed file can resolve a
    # mistaken expectation. A failed formal requirement remains a hard gap.
    literals = {m["id"]: m for m in interpreted.get("task_literals", [])}
    basis = {"formal": 0, "task_literal": 0, "model": len(interpreted.get("checks", []))}
    confirmed, contradicted, model_only = set(), set(), set()
    for row in checks:
        evidence = row["evidence"]
        observation = evidence.get("content_verification")
        if not observation:
            continue
        literal = literals.get(row["name"]) if row.get("source") == "task_literal" else None
        if not row.get("required") and not literal:
            continue
        basis["task_literal" if literal else "formal"] += 1
        matched = observation.get("matched_pointers", [])
        different = set(observation.get("failed_pointers", [])) - set(observation.get("missing_pointers", []))
        byte_check = observation.get("comparison") == "exact_bytes"
        content_reads += int(bool(matched or different or byte_check or "json_pointer" in observation))
        confirmed.update((evidence["path"], field) for field in matched)
        if literal and not row["passed"]:
            contradicted.update((evidence.get("path"), field) for field in different)
            reason = ("task_target_unresolved" if literal.get("content_error") else
                      "task_value_" + content_verification.comparison_status(observation))
            concerns.append({"reason": reason, "limits_claim": True, "target": literal["target"],
                             "field": next(iter(literal.get("json_equals", {})), "bytes")})
    for entry, item, location in _evidence_groups(interpreted, claims):
        status = item.get("status")
        if entry.get("condition"):
            trigger = results[entry["condition"]["check_name"]]
            content_reads += int("json_pointer" in trigger["evidence"].get("content_verification", {}))
        if status == "not_triggered":
            continue
        rows = [results[name] for name in entry["check_names"]]
        failed = [c for c in rows if not c["passed"]]
        mismatches, invalid_expectations = set(), set()
        for row in (rows if status != "trigger_unknown" else ()):
            evidence = row["evidence"]
            if not (content := evidence.get("content_verification")):
                continue
            path = evidence["path"]
            missing = set(content.get("missing_pointers", []))
            matched = content.get("matched_pointers", [])
            different = set(content.get("failed_pointers", [])) - missing
            content_reads += int(bool(matched or different or "json_pointer" in content
                                      or content.get("counter_observation")))
            # A skipped group can reveal a mismatch but cannot certify a correction.
            if "requirement_index" in location:
                compared.update((path, field) for field in matched)
                if entry.get("purpose") != "observe":
                    model_only.update((path, field) for field in matched if (path, field) not in confirmed)
            contrary = {(path, field) for field in different}
            if contrary and contrary <= confirmed and not missing and not content.get("reason"):
                invalid_expectations.add(row["name"])
            if path in objects:
                mismatches.update(contrary - confirmed)
        if entry.get("agree") and status == "conflicting" and entry.get("purpose") != "observe":
            members = _agreement_members(item, objects)
            if members:
                disagreements[_selectors(members)] = {"agreement": members}
        if status in {"conflicting", "trigger_unknown", "missing_branch_evidence"}:
            reason = status
        elif mismatches:
            reason = "field_mismatch"
        elif failed and all(row["name"] in invalid_expectations for row in failed):
            reason = "method_expectation_conflict"
        elif failed:
            reason = "check_not_verified"
        elif status == "unverified" and (entry.get("agree") or entry.get("commitment")):
            reason = "unverified"
        elif entry.get("commitment") and status not in {"measured", "discharged"}:
            reason = "commitment_unverified"
        else:
            continue
        # A separate shell checker may have failed for unrelated reasons.
        # Sharing a group with a file is not a verified read of that file.
        purpose = entry.get("purpose")
        direct_conflict = status == "conflicting" and any(
            o.get("path") in objects for o in item["observations"])
        # Repeating the same comparison does not multiply the original gap.
        if reason == "field_mismatch" and mismatches <= contradicted:
            continue
        needed = reason != "method_expectation_conflict" and (
            purpose == "support" or (purpose is None and (direct_conflict or bool(mismatches))))
        if needed:
            disputed.update(mismatches)
            if status == "conflicting":
                limited_reads.update(
                    (o["path"], o["json_pointer"], o["sha256"], o["producer"])
                    for o in item["observations"]
                    if o.get("producer") and o.get("sha256") and "json_pointer" in o
                )
        concerns.append({**location, "reason": reason, "limits_claim": needed})
    # Removing a method cannot erase a contrary read of the same generation.
    # A new producer or a corrected comparison does not inherit that result.
    prior = (previous or {}).get("evaluation") or {}
    prior_scope = prior.get("evidence_scope") or {}
    outstanding, pending = [], False
    for ref in prior_scope.get("field_disputes", []):
        if members := ref.get("agreement"):
            # Keep the relation intact. Unrelated deliveries neither resolve
            # it nor inherit it merely by reusing a filename.
            selectors = _selectors(members)
            related = not objects or any(_matches_object(member, objects) for member in members)
            if (related and selectors in disagreements) or claim_evidence.agreement_rechecked(
                    members, (claims or {}).get("items", [])):
                continue
            outstanding.append(ref)
            # A claim limited by a read of this disputed generation already
            # accounts for it. Keep the original relation for later revisions.
            covered = any(
                (m["path"], m["field"], m["sha256"], producer) in limited_reads
                for m in members for producer in m["producers"]
            )
            pending |= related and not covered
            continue
        path = ref["path"]
        obj = objects.get(path)
        key = path, ref["field"]
        if key in confirmed or key in disputed:
            continue
        if obj and not _matches_object(ref, objects):
            continue
        if key in compared:
            # A new model comparison may correct an interpretation. Keep
            # that decision visible and never use it to discharge an input
            # criterion, which is observed independently on every revision.
            concerns.append({"reason": "model_comparison_revised", "limits_claim": False,
                             "previous_delivery": previous["delivery"]["delivery_id"]})
            continue
        outstanding.append(ref)
        pending = True
    if pending:
        concerns.append({"reason": "prior_field_mismatch", "limits_claim": True,
                         "previous_delivery": previous["delivery"]["delivery_id"]})
    outstanding.extend(disagreements.values())
    for path, field in sorted(disputed):
        obj = objects[path]
        outstanding.append({"path": path, "field": field, "sha256": obj["identity_now"].get("sha256"),
                            "producers": obj.get("producers")})
    return {
        "field_disputes": outstanding,
        "basis_counts": basis,
        "model_only_matches": len(model_only),
        "verified_objects": len(objects),
        "content_reads": content_reads,
        "checks_executed": sum(c.get("evidence", {}).get("executed") is True for c in checks),
        # Keep limiting facts ahead of advisory checks in the bounded receipt.
        "concerns": sorted(concerns, key=lambda issue: not issue["limits_claim"]),
        "claims_unconfirmed": sum(c["limits_claim"] for c in concerns),
    }


CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string",
                 "description": "file 用 path；glob 用 pattern/min_count；check 用 command/cwd，只读核验。其他方法不执行，仅记录观察。"},
        "path": {"type": "string", "description": "仅 kind=file：单个文件路径，按 Core 工具工作区坐标解释；glob 不使用 path。"},
        "json_equals": {"type": "object", "additionalProperties": {},
                        "description": '仅 kind=file，按 JSON Pointer 核对预期值，含布尔值，例如 {"/done":true}。最多 32 项，UTF-8 JSON 文件至多 1 MiB。'},
        "json_value": {"type": "string",
                       "description": "仅 kind=file，用 JSON Pointer（如 /sample_count）实读有限数值。布尔值用 json_equals。"},
        "pattern": {"type": "string", "description": "仅 kind=glob：用 pattern（不是 path）给工作区 glob，例如 results/*.json。"},
        "non_empty": {"type": "boolean", "default": False,
                      "description": "仅 kind=file：默认 false，只核对存在、身份与来源，不要求内容非空；false 不证明零字节。任务要求确实为空时，用只读 check 检查实际大小；要求非空时显式 true。"},
        "min_count": {"type": "integer", "default": 1,
                      "description": "仅 kind=glob：至少匹配的文件数，正整数，默认 1；配合 pattern，不是每个文件的字节数。"},
        "command": {"type": "string", "description": "仅 kind=check：实际执行的只读核验命令，命令内相对路径基于 cwd。"
                    "直接读取已有结果，不重跑原任务或回写原件。核验脚本如需临时输出，请使用标准输出或 $TMPDIR。"},
        "expect_exit": {"type": "integer"},
        "expect_stdout_contains": {"type": "string",
                                   "description": "仅 kind=check：按字面子串匹配标准输出，不作数值等价判断。数值先在检查脚本内断言（浮点比较使用适合任务及精度的容差），全部通过后输出稳定文本标记，避免依赖浮点打印格式。"},
        "timeout_s": {"type": "integer", "description": "只读观察的运行上限（1至300秒）；无效值只记录问题，不执行方法。"},
        "cwd": {"type": "string", "description": "仅 kind=check：命令工作目录；省略使用当前默认目录，也可用项目相对路径，无需重复长绝对路径。"},
        "note": {"type": "string"},
    },
    "required": ["kind"], "additionalProperties": False,
}

SCHEMA = {
    "type": "array",
    "description": (
        "可选核验。每个独立问题一组，组内 requirement、checks 和可选的 agree、when 同层。"
        "单条检查只写 file、glob 或只读 check 的参数。格式错误的组不受理、不运行命令，其他有效组仍执行。"
        "不涉及条件、对账或承诺的无效组可保留独立的 JSON 只读反证，不据此确认该组完成。"
        "运行时记录实际结果；模型提出的方法不成为新增的必过条件，不认证任务语义完整性。"
        "需写文件或管理进程的实际操作先用执行工具完成，这里只读核对其结果，不重做副作用。"
        "失败或无效方法保留为观察，不要求重发 finish 或改写正确产物。原有明确任务条件仍独立核验。"
        "工具路径相对工作区，check 内路径相对其 cwd。"
    ),
    "items": {"type": "object", "properties": {
        "requirement": {"type": "string", "description": "可选方法针对的实际问题，无需逐字重述原任务；方法不产生新任务条件"},
        "purpose": {"type": "string", "enum": ["support", "observe"],
                    "description": "可选。support 表示本次完成主张依赖这组证据，未证实时只交阶段成果。observe 用于报告实测、正反对照或辅助诊断，负结果本身可以是答案。两者都不能替换正式条件。"},
        "commitment": {"type": "string", "description": "可选，关联本轮正式绑定的预注册条目原键。普通任务不需要。"},
        "agree": {"type": "boolean", "description": (
            "仅在同一指标的至少两个不同取值位置应精确相等时设为 true。整组示例 "
            '{"requirement":"两表总数一致","agree":true,"checks":['
            '{"kind":"file","path":"a.json","json_value":"/total"},'
            '{"kind":"file","path":"b.json","json_value":"/total"}]}'
        )},
        "when": {"type": "object", "properties": {
            "path": {"type": "string"}, "json_value": {"type": "string"}, "below": {"type": "number"},
        }, "required": ["path", "json_value", "below"], "additionalProperties": False,
            "description": (
                "沿用任务原定的低于阈值条件。组内 checks 仅用 file 的 json_value 或 json_equals 核对补做结果，"
                "不接受 command 或 glob。整组示例 "
                '{"requirement":"样本不足时核对补测值","when":{"path":"a.json","json_value":"/n","below":20},'
                '"checks":[{"kind":"file","path":"extra.json","json_value":"/estimate"}]}'
            )},
        "checks": {"type": "array", "items": CHECK_SCHEMA,
                   "description": "本组的具体方法。agree 和 when 放在 checks 旁边，不放入数组元素。"},
        "explanation": {"type": "string"},
    }, "required": ["requirement", "checks"], "additionalProperties": False},
}
