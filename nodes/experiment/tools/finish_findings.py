"""Bounded views of Experiment findings. These never decide acceptance."""
from __future__ import annotations

import json
from collections import Counter
from typing import Any

from core import secrets


# The counts describe claims affected, not the number of unreadable files
# or the number of execution contradictions. Keep those axes independent.
_SIGNALS = {
    "claim_conflicts": "读数冲突涉及的主张",
    "trigger_unknown": "条件待核",
    "missing_branch_evidence": "缺补测依据",
    "unverified": "字段依据不足",
    "failed_checks": "未通过的适用核查",
    "invalid_methods": "无效核查方法",
    "unlocated_deliverables": "申报缺少路径",
    "support_unavailable": "未取得可恢复版本的支撑材料",
    "report_unavailable": "正文未收录",
}


def sealed_evaluation(manifest):
    """Read the sealed revision, including on replay, never a mutable artifact head."""
    try:
        clean = json.loads(manifest["artifacts"]["clean_results"]["content"])
        evaluation = clean.get("evaluation")
    except (KeyError, AttributeError, TypeError, ValueError):
        return {}
    return evaluation if isinstance(evaluation, dict) else {}


def unresolved_claims(evaluation):
    items = (evaluation.get("claim_evidence") or {}).get("items") or []
    return Counter(item["status"] for item in items
                   if item["status"] in {"conflicting", "trigger_unknown", "missing_branch_evidence", "unverified"})


def verification_counts(evaluation):
    """Group admission and individual observations are separate facts in the sealed revision."""
    plan = evaluation.get("task_verification") or {}
    submitted = plan.get("submitted_groups")
    accepted = len(plan.get("requirements") or [])
    if type(submitted) is not int or not 0 <= accepted <= submitted:
        return {}  # Legacy errors did not record the number of submitted groups.
    # File and glob evaluations produce rows directly, including condition reads.
    # Command refusals and unknown launches produce rows too, without proving a run.
    executed = 0
    for row in evaluation.get("checks") or []:
        if row.get("source") != "model_interpretation":
            continue
        evidence = row.get("evidence") or {}
        if evidence.get("executed", "command" not in evidence) is True:
            executed += 1
    return {"submitted_groups": submitted, "accepted_groups": accepted,
            "skipped_groups": submitted - accepted, "executed_checks": executed}


def verification_notice(counts):
    if not counts.get("skipped_groups"):
        return ""
    return (f"可选核验申报 {counts['submitted_groups']} 组，受理 {counts['accepted_groups']} 组，"
            f"跳过 {counts['skipped_groups']} 组。确认执行的单项检查共 {counts['executed_checks']} 项")


def evidence_counts(evaluation):
    """Only project observed facts. Never decide success or order another action."""
    states = unresolved_claims(evaluation)
    counts = {
        "claim_conflicts": states["conflicting"],
        "trigger_unknown": states["trigger_unknown"],
        "missing_branch_evidence": states["missing_branch_evidence"],
        "unverified": states["unverified"],
        "failed_checks": sum(c.get("source") == "model_interpretation" and not c.get("passed")
                             and c.get("applicable") is not False for c in evaluation.get("checks") or []),
        "invalid_methods": len((evaluation.get("task_verification") or {}).get("issues") or []),
        "unlocated_deliverables": len(evaluation.get("unlocated_declarations") or []),
        "support_unavailable": sum(x["status"] == "unavailable" for x in evaluation.get("support_files") or []),
        "report_unavailable": int((evaluation.get("report_copy") or {}).get("status") == "not_included"),
    }
    findings = {k: v for k, v in counts.items() if v}
    coverage = verification_counts(evaluation)
    if coverage.get("skipped_groups"):
        # Preserve meaningful zeroes (including zero checks run).
        findings.update(coverage)
    return findings


def handoff_counts(delivery, observations, concerns):
    """Keep group coverage intact within Core's 16-field projection."""
    counts = {key: len(delivery.get(key) or []) for key in ("gaps", "contradictions", "limitations")}
    counts.update(observations)
    if concerns:
        counts["verification_concerns"] = concerns
        if len(counts) > 16 and counts.get("skipped_groups"):
            # The method errors remain in the sealed plan and in the tool
            # receipt. Parent summaries distinguish skipped groups from runs.
            counts.pop("invalid_methods", None)
    return counts


def evidence_notice(counts):
    coverage = verification_notice(counts)
    other = "，".join(f"{label} {counts[key]} 项" for key, label in _SIGNALS.items()
                     if counts.get(key) and not (coverage and key == "invalid_methods"))
    return "。".join(filter(None, (coverage, other)))


def verification_followup(evaluation):
    """Point both recipients at the same sealed evidence, without reclassifying failures."""
    concerns = [item for item in (evaluation.get("evidence_scope") or {}).get("concerns", [])
                if item.get("limits_claim")]
    failed_only = any(item.get("reason") == "only_failed_executions" for item in concerns)
    execution = failed_only or any(item.get("reason") == "execution_result_unconfirmed" for item in concerns)
    groups = {item["requirement_index"]: item.get("reason") for item in concerns
              if type(item.get("requirement_index")) is int}
    if not execution and not groups:
        return ""

    plan = evaluation.get("task_verification") or {}
    # Concern indices refer to admitted groups. Show the original submission
    # position, including any invalid groups preceding the failed check.
    skipped = {item["index"] for item in plan.get("skipped_groups", []) if type(item.get("index")) is int}
    names = {}
    position = 0
    for index, group in enumerate(plan.get("requirements", [])):
        while position in skipped:
            position += 1
        # A field mismatch can take precedence over a second failure in
        # the same group. Only support commands should prompt recovery.
        if index in groups and (groups[index] == "check_not_verified" or group.get("purpose") == "support"):
            for name in group.get("check_names", []):
                names[name] = position + 1
        position += 1
    checks = []
    scratch = False
    for row in evaluation.get("checks", []):
        if (row.get("name") not in names or row.get("passed") is not False
                or not row.get("applicable", True) or row.get("gap") != "check_failed"):
            continue
        evidence = row.get("evidence") or {}
        # Only expose generated identifiers and typed status. Command text,
        # output and diagnostics are untrusted data in the referenced record.
        name = row["name"]
        if (not isinstance(name, str) or len(name) > 32 or not name.startswith("task_verification_")
                or not name.removeprefix("task_verification_").rstrip("_").isdecimal()):
            continue
        code = evidence.get("exit_code")
        if evidence.get("executed") is False:
            status = "未启动"
        elif evidence.get("executed") is not True:
            status = "启动状态未知"
        elif type(code) is int:
            status = f"退出码 {code}"
            if evidence.get("marker_found") is False:
                status += "，未匹配输出标记"
        else:
            status = "已启动，未确认退出码"
        checks.append(f"第 {names[name]} 组 {name}（{status}）")
        profile = evidence.get("execution_profile") or {}
        if isinstance(profile, dict) and profile.get("writable_roots") and profile.get("read_only_roots"):
            scratch = True

    if not execution and not checks:
        return ""
    notes = ["仅见失败记录，先查失败原因，不重跑主程序。" if failed_only else "先按本版原件补验，不重跑主程序。"]
    if "field_mismatch" in groups.values():
        notes.append("已有字段与预期不符，须单独核实。")
    if execution:
        notes.append("对照 raw_results.ledger_records、日志和产物来源，核实主程序启动次数和实际退出码。")
    if checks:
        more = f"等 {len(checks)} 项" if len(checks) > 3 else ""
        notes.append(f"未通过的核验有{'、'.join(checks[:3])}{more}。"
                     "按名称查看 clean_results.evaluation.checks 的 evidence，区分核验方法故障和结果不符。")
        if scratch:
            notes.append("只读核验的临时输出请写到标准输出或 $TMPDIR。")
    if failed_only:
        notes.append("文件存在或数值吻合不能证明程序正常退出，保留执行缺口。")
    else:
        notes.append("若另派既有结果验收，使用 existing_results_only，无法确认的项保留缺口。")
    return "".join(notes)


def _short(value, limit=180):
    text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit // 2] + "…（截断）" + text[-limit // 2:]


def _fields(row, keys):
    return {k: _short(row[k]) if isinstance(row[k], str) else row[k]
            for k in keys if k in row and isinstance(row[k], (str, int, float, bool))}


def _sample(row):
    """Keep reasons and locations, never expand a recursive evidence tree."""
    if not isinstance(row, dict):
        return _short(row)
    item = _fields(row, ("obligation", "kind", "name", "gap", "code", "status", "path",
                         "job", "external_id", "action", "exit_code", "reason", "command"))
    for key in ("evidence", "error", "blocker"):
        value = row.get(key)
        if isinstance(value, str):
            item[key] = _short(value)
        elif isinstance(value, dict):
            detail = _fields(value, ("path", "pattern", "code", "reason", "error", "summary",
                                     "exit_code", "expected_exit", "execution_status", "stderr_tail",
                                     "member_count", "truncated"))
            members = value.get("member_gaps") or []
            if members:
                reasons = Counter(m["gap"] for m in members
                                  if isinstance(m, dict) and isinstance(m.get("gap"), str))
                detail["member_gap_count"] = len(members)
                detail["member_gap_reasons"] = {_short(k, 64): n for k, n in reasons.most_common(4)}
                detail["member_gap_examples"] = [
                    _fields(m, ("gap", "path")) for m in members[:3] if isinstance(m, dict)]
            if detail:
                item[key] = detail
    if item:
        return item
    # A legacy scalar detail can still be useful. Never stringify a giant subtree.
    return _fields(row, tuple(row)[:3]) or "详见完整记录"


def _preview(rows, count, budget):
    result = []
    for row in rows[:count]:
        item = _sample(row)
        size = len(json.dumps(item, ensure_ascii=False))
        if size > budget:
            if not result:
                result.append(_short(json.dumps(item, ensure_ascii=False), budget // 2))
            break
        result.append(item)
        budget -= size
    return result


def failure_receipt(state: Any, result: dict) -> dict:
    """Preserve the refusal and its full redacted details outside the context window."""
    if state is None or result.get("status") != "success_unsupported":
        return result
    action = result.get("next_action")
    if any(row.get("gap") == "directory_members_unverified"
           for row in result.get("gaps") or [] if isinstance(row, dict)):
        action = ("先看 gaps 中的目录、成员缺口原因和样例，按需读取完整成员清单。"
                  "核对原始执行记录和输出位置，不要为补来源删除、重写文件或重跑已通过的计算。"
                  "保留原任务要求，无法核实时如实交付 partial、failed 或 blocked。")
    # Preserve the original structured fields for small replies.
    if len(json.dumps(result, ensure_ascii=False, default=str)) <= 6000:
        return {"status": result["status"], "next_action": action,
                **{k: v for k, v in result.items() if k != "next_action"}}
    # This projection runs before Core's output filter. Redact the complete
    # strings before storing *or* shortening them, never a fragment afterwards.
    safe = secrets.redact(result)
    # Reuse the existing run-scoped observation store and its directory guard.
    from nodes.experiment.completion_admission import _store_observation
    stored = _store_observation(state, safe)
    preview = {
        "status": result["status"], "next_action": _short(secrets.redact(action or ""), 600),
        "execution_status": safe.get("execution_status"),
        "required_satisfied": safe.get("required_satisfied"), "details_truncated": True,
        "gap_count": len(safe.get("gaps") or []),
        "contradiction_count": len(safe.get("contradictions") or []),
        "failed_action_count": len(safe.get("failed_actions") or []),
    }
    if stored["status"] == "stored":
        preview.update(saved_to=stored["path"], detail_sha256=stored["sha256"],
                       detail_bytes=stored["bytes"],
                       note="这里只列样例。用 read_file 分段读取 saved_to，目录成员问题见 gaps[i].evidence.member_gaps。")
    else:
        preview.update(detail_error=stored["error_type"], note="完整回执未能保存，以下仅为样例，不能当作全部问题。")
    preview["gaps"] = _preview(safe.get("gaps") or [], 4, 2600)
    preview["contradictions"] = _preview(safe.get("contradictions") or [], 3, 1100)
    preview["failed_actions"] = _preview(safe.get("failed_actions") or [], 2, 700)
    preview["reachable_outcomes"] = safe.get("reachable_outcomes") or []
    return preview


def sealed_findings_summary(delivery: dict) -> list[str]:
    """Show findings from the validated delivery, with stable references for overflow."""
    parts = []
    for field, label in (("gaps", "核验缺口"), ("contradictions", "核验矛盾")):
        rows = delivery.get(field) or []
        if not rows:
            continue
        lines = [f"{label}共 {len(rows)} 项，完整记录见 clean_results 的 delivery.{field}。"]
        for index, row in enumerate(rows[:12]):
            item = _sample(secrets.redact(row))
            if isinstance(item, dict) and item.get("kind") == "delivery_object":
                detail = item.get("evidence") or {}
                code = item.get("gap", "unknown")
                reason = {"missing": "文件缺失", "unattributed": "来源未核实",
                          "path_unavailable": "路径不可用",
                          "directory_members_unverified": "目录成员未全部核实"}.get(code, "待核对")
                path = detail.get("path", "") if isinstance(detail, dict) else ""
                extra = (f"，{detail['member_gap_count']} 条成员缺口"
                         if isinstance(detail, dict) and detail.get("member_gap_count") else "")
                content = (f"{json.dumps(path, ensure_ascii=False)}  {reason}{extra}"
                           f"（{code}，delivery_object，{item.get('obligation', '')}）")
            else:
                content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item
            lines.append(f"{index + 1}. {_short(content, 420)}")
        if len(rows) > 12:
            lines.append(f"另有 {len(rows) - 12} 项，见上述完整记录。")
        parts.append("\n".join(lines))
    return parts


def declared_summary(manifest: dict, *, evaluation=None) -> str:
    """Count only distinct paths explicitly declared in this sealed revision."""
    if evaluation is None:
        evaluation = sealed_evaluation(manifest)
    checks = evaluation.get("checks") or []
    declared = [row for row in checks if isinstance(row, dict) and row.get("assessment_kind") == "delivery_object"
                and row.get("model_declared") is True]
    if not declared:
        return ""
    passed = sum(row.get("passed") is True for row in declared)
    return f"模型申报 {len(declared)} 项，已核实 {passed} 项，未核实 {len(declared) - passed} 项（按不同路径计）。"
