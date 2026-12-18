"""Methods for checking a frozen natural-language task, not a second task contract.

The model interprets requirements; the runtime executes optional checks and
records their results. A proposed checking method is not a new required task
condition. Neither verbatim quotation nor paraphrase proves completeness.
"""
from __future__ import annotations

from typing import Any

try:
    from . import content_verification, obligations
except ImportError:  # pragma: no cover
    from tools import content_verification, obligations  # type: ignore


SEMANTIC_COVERAGE = "model_interpretation"
LIMITATION = (
    "Task verification methods are the model's interpretation of the frozen task. "
    "The runtime evaluated declared objects and listed checks, not the semantic completeness "
    "or sufficiency of that interpretation. Arbitrary shell checks do not provide a complete "
    "file-read dependency trace; object identity and command execution are separate evidence."
)


class VerificationError(ValueError):
    """Malformed method declaration, distinct from corrupt persisted task data."""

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


def prepare(state: Any, verification: Any) -> dict[str, Any]:
    """Validate methods before executing any of them. Never write obligations A.

    There are no model-supplied internal IDs, truth values or required flags.
    Every supplied method is evaluated; formal requirements remain independent.
    """
    source = obligations.task_source(state)
    if verification is None or verification == []:
        return {"source_task": source, "semantic_coverage": "not_assessed", "requirements": [], "checks": []}
    if not isinstance(verification, list) or len(verification) > 100:
        raise VerificationError("verification must be an array of at most 100 requirement/check entries")
    if not source:
        raise VerificationError("verification needs the original task text; formal required checks still run without it")
    entries, checks = [], []
    names = {row["id"] for row in obligations.frozen(state)}
    for index, entry in enumerate(verification):
        if not isinstance(entry, dict) or set(entry) - {"requirement", "checks", "explanation", "commitment", "when", "agree"}:
            raise VerificationError(f"verification[{index}] accepts requirement, checks and optional explanation, commitment, when and agree")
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
            if len(checks) >= 100:
                raise VerificationError("verification supports at most 100 checks per finish call")
            if not isinstance(method, dict) or method.get("kind") not in _FIELDS:
                raise VerificationError("verification checks must have kind file, glob or check")
            kind = method["kind"]
            location = f"verification[{index}].checks[{method_index}]"
            unsupported = set(method) - _FIELDS[kind]
            if unsupported:
                raise VerificationError(
                    f"{location}: {kind} has unsupported fields {sorted(unsupported)}; "
                    f"accepted fields: {', '.join(sorted(_FIELDS[kind]))}. "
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
                    raise VerificationError(f"verification {key} must be a string")
            for key in ("min_count", "expect_exit", "timeout_s"):
                if key in method and type(method[key]) is not int:
                    raise VerificationError(f"verification {key} must be an integer")
            if "non_empty" in method and type(method["non_empty"]) is not bool:
                raise VerificationError("verification non_empty must be a boolean")
            if method.get("min_count", 1) < 1 or not 1 <= method.get("timeout_s", 120) <= 300:
                raise VerificationError("verification min_count must be positive and timeout_s between 1 and 300")
            row = obligations._normalize(method, len(checks), source="model_interpretation")
            # Model-authored checks are observations, never additions to the
            # frozen task. A mistaken grep must not require rewriting correct
            # research files or repeating finish to obtain a completion license.
            row["required"] = False
            if kind == "file":
                # A method does not silently add a task-level size condition.
                # Keep the frozen formal-obligation default in _normalize intact.
                row["non_empty"] = method.get("non_empty", False)
                try:
                    content_verification.validate(method)
                except ValueError as exc:
                    raise VerificationError(f"{location}: {exc}") from exc
                for field in ("json_equals", "json_value"):
                    if field in method:
                        row[field] = method[field]
            # Names only join the derived result rows; they are not task or job identities.
            name = f"task_verification_{len(checks)}"
            while name in names:
                name += "_"
            names.add(name)
            row["id"] = name
            row["requirement"] = requirement
            checks.append(row)
            if method_index < len(methods):
                prepared_entry["check_names"].append(name)
            else:
                prepared_entry["condition"] = {"check_name": name, "below": entry["when"]["below"]}
        entries.append(prepared_entry)
    return {"source_task": source, "semantic_coverage": SEMANTIC_COVERAGE,
            "requirements": entries, "checks": checks}


CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string",
                 "description": "file 用 path；glob 用 pattern/min_count；check 用 command/cwd，只读核验。其他方法不执行，仅记录观察。"},
        "path": {"type": "string", "description": "仅 kind=file：单个文件路径，按 Core 工具工作区坐标解释；glob 不使用 path。"},
        "json_equals": {"type": "object", "additionalProperties": {},
                        "description": "仅 kind=file：核对最多 1 MiB 的 UTF-8 JSON。键为 JSON Pointer，值为预期值，例如 {/counts/organized:321}；最多 32 项。"},
        "json_value": {"type": "string",
                       "description": "仅 kind=file：给出 JSON Pointer（如 /sample_count），从文件直接读取有限数值；不填预期值。"},
        "pattern": {"type": "string", "description": "仅 kind=glob：用 pattern（不是 path）给工作区 glob，例如 results/*.json。"},
        "non_empty": {"type": "boolean", "default": False,
                      "description": "仅 kind=file：默认 false，只核对存在、身份与来源，不要求内容非空；false 不证明零字节。任务要求确实为空时，用只读 check 检查实际大小；要求非空时显式 true。"},
        "min_count": {"type": "integer", "default": 1,
                      "description": "仅 kind=glob：至少匹配的文件数，正整数，默认 1；配合 pattern，不是每个文件的字节数。"},
        "command": {"type": "string", "description": "仅 kind=check：实际执行的只读核验命令；命令内相对路径基于 cwd。先用执行工具完成写入和作业操作，这里不重做副作用。"},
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
        "可选的核验观察：可给 file/glob 或只读 check 方法；省略也可正常交付。"
        "运行时记录实际结果；模型提出的方法不成为新增的必过条件，不认证任务语义完整性。"
        "需写文件或管理进程的实际操作先用执行工具完成，这里只读核对其结果，不重做副作用。"
        "失败或无效方法保留为观察，不要求重发 finish 或改写正确产物。原有明确任务条件仍独立核验。"
        "工具路径相对工作区，check 内路径相对其 cwd。"
    ),
    "items": {"type": "object", "properties": {
        "requirement": {"type": "string", "description": "可选方法针对的实际问题，无需逐字重述原任务；方法不产生新任务条件"},
        "commitment": {"type": "string", "description": "可选，关联本轮正式绑定的预注册条目原键。普通任务不需要。"},
        "agree": {"type": "boolean", "description": "可选，逐项核对至少两个不同字段的实读数值完全相等，适用于计数或应精确一致的值。每一项都用 file 的 path 和 json_value。"},
        "when": {"type": "object", "properties": {
            "path": {"type": "string"}, "json_value": {"type": "string"}, "below": {"type": "number"},
        }, "required": ["path", "json_value", "below"], "additionalProperties": False,
            "description": "可选。任务已有低于阈值才执行的分支时，给条件文件、数值的 JSON Pointer 及原阈值。checks 单独核对该分支自己的结果文件内容。"},
        "checks": {"type": "array", "items": CHECK_SCHEMA},
        "explanation": {"type": "string"},
    }, "required": ["requirement", "checks"], "additionalProperties": False},
}
