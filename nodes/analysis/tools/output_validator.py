"""validate_analysis_outputs — analysis 节点内部成果自检。

结果写入 `analysis_output_validation` artifact；framework
`completion_criteria.quality_checks` 机械读取 metadata.passed 保留观察结果，workflow_blocking=false；缺口不剥夺保存和结束当前工作的能力。
"""
from __future__ import annotations

import json
import re
from typing import Any

from core.ledger import sha256_text
from core.project_workspace import ProjectWorkspaceError
from core.state import State

from ..committed import committed_claim_texts, committed_falsifiers
from core.tool_registry import ToolDefinition, register_tool

from .artifact_save import save_analysis_singleton
from .artifact_staging import read_selected_draft
from .workflow_audit import WORKFLOW_SOURCE_PROPERTIES, inspect_workflow_science, resolve_workflow_source
from .workflow_graph import validate_workflow_dag
from .goal_alignment import assess_goal_coverage, assess_report_coverage, resolve_must_cover_themes
from .definition_lock import assess_definition_fidelity, resolve_locked_definitions
from .threshold_grounding import (
    assess_threshold_grounding,
    collect_falsifiers_for_audit,
)
from .comparison_protocol import (
    assess_comparison_protocol,
    collect_comparison_audit_inputs,
)
from .resource_feasibility import (
    assess_resource_feasibility,
    collect_resource_feasibility_inputs,
)
from .cost_instrumentation import (
    assess_cost_instrumentation,
    collect_cost_instrumentation_inputs,
)
from .analysis_mode import (
    MODE_PLAN,
    MODE_REVISE,
    current_mode,
    experiment_artifact_ids,
    resolved_adjudications,
    frozen_prereg_entries,
    run_authored_commitments,
    unaccounted_experiments,
    unresolvable_adjudication_evidence,
)
from .research_questions import (
    assess_question_plan_coverage,
    assess_question_restatement,
    assess_question_value_coverage,
    assess_research_questions,
    latest_prereg_content,
    state_expects_hypotheses,
)

_PLAN_CHECKS = {
    "research_questions_covered_by_plan", "research_plan_complete", "computational_workflow_coherence",
    "user_goal_coverage", "definition_fidelity", "comparison_protocol_complete",
    "resource_feasibility", "cost_instrumentation",
}

# ── 两层判定（v2.1 P-QC2，2026-08-08）───────────────────────────────────
# E2E v9 实测：research_plan 的 workflow DAG 里一条循环边 → validator passed=false
# → 节点 incomplete → 框架拒绝 review → orchestrator 只能绕道即兴。一条结构瑕疵
# 挡住整个研究 —— 它本该是 reviewer 的修订意见，不该是完成门。
#
# 拆法：**科学凭据**（防任务退化/改写定义/拍脑袋阈值/不可比硬比/无确认承诺 ——
# 每条都是历轮 E2E 用真事故换来的红线）继续一票否决；**结构质量**（计划章节
# 齐不齐、DAG 顺不顺、overview 在不在）降为 advisory：如实记录、随验证报告
# 交给 reviewer 当修订项，但不把 run 判死。
# metadata.passed 从此 = "科学凭据全过"；advisory_failures 单列。
_ADVISORY_CHECKS = frozenset({
    "hypothesis_innovation_assessed",
    "research_plan_complete",
    "computational_workflow_coherence",
    "research_overview_present",
    # ── 判决拆除批 3w（docs/verdict_demolition/verdicts_writing_nodes.md，
    # hypothesis 节 → H-OB1 研究问题纪律，2026-08-31）────────────────────────
    # 检查照跑、结果如实进报告交 reviewer；拒绝分支死（S2/S3）：
    #   research_questions_declared        ← research_questions.py:131（非空闸）
    #   research_questions_covered_by_plan ← research_questions.py:230/242
    #   research_questions_not_restatement ← research_questions.py:315
    #                                        （0.72 阈值只出信号，不判死）
    #   research_questions_value_assessed  ← research_questions.py:335/356
    #   threshold_grounding                ← threshold_grounding.py:324
    #                                        （解析失败与真无 falsifier 分开报）
    "research_questions_declared",
    "research_questions_covered_by_plan",
    "research_questions_not_restatement",
    "research_questions_value_assessed",
    "threshold_grounding",
})

_CHECK_NAMES = (
    "research_questions_declared",
    "research_questions_covered_by_plan",
    "research_questions_not_restatement",
    "research_questions_value_assessed",
    "prereg_frozen_and_registered",
    "structured_falsification_present",
    "hypothesis_innovation_assessed",
    "hif_plausibility_gate",
    "research_plan_complete",
    "computational_workflow_coherence",
    "not_conclusion_restatement",
    "research_overview_present",
    "user_goal_coverage",
    "definition_fidelity",
    "threshold_grounding",
    "comparison_protocol_complete",
    "resource_feasibility",
    "cost_instrumentation",
    "experiment_results_accounted",
    "adjudication_evidence_resolvable",
)

# ── 判据的适用范围（2026-08-16）────────────────────────────────────────
# 两条正交的适用轴，都**机械推导**，不靠模型或调用方申报：
#
# A. `authored`  —— 只在本轮**新增了科学承诺**（新假说 / 新 prereg / 新冻结）
#    时适用。事故：这几条判据从 per-run 的 transcript 取料，而 artifacts 是
#    跨 run 持久的。第 2 轮开局 transcript 是空的 → 判据全 fail → 节点被迫把
#    "生成→打分→冻结"整套重跑一遍，只为让 transcript 里有那几条调用。
#    prompt 写着"后续轮不要从零重做"，机制却说"不重做就判死"。
#
# B. `hypothesis` —— 只在本项目**有带命题的研究问题**时适用（见
#    research_questions）。产出是一个数/一张图/一个方法/一个解释/一次复现的
#    研究没有假设，也就没有 falsifier、没有 HIF、没有阈值依据可审。硬要它有，
#    就是英国饮食文化 E2E 里那三个凭空编出来的年份阈值。
_AUTHORED_ONLY_CHECKS = frozenset({
    "structured_falsification_present",
    "hif_plausibility_gate",
    "not_conclusion_restatement",
    "hypothesis_innovation_assessed",
    # threshold_grounding 守的是"**别冻**一个没依据的数字"。协议一旦冻结，
    # 阈值依据就改不动了 —— 后续轮再审它只能产出一个无法修复的 fail，节点在
    # 这道门上没有出口（issue #409 的同一个病灶）。它属于"本轮新写的承诺"。
    "threshold_grounding",
})
# ── 两层楼（v0.5.1，2026-08-16 A/B 实测后修正）──────────────────────────
# 第一层：所有研究问题都要过（含带命题的）。见 research_questions.py。
# 第二层：**只有写了 proposition 的**额外加码 —— 就是下面这张表。
#
# 上一版把「非结论复述 / 价值可信性 / scope」也放进了第二层，后果是无命题的
# 问题一项内容质量判据都拿不到（英国饮食实测：3 个问题只审了 1 个，而 Q1
# 「负面评价在什么时期形成并固化？」偷偷把待检验的前提当成了背景，没人管）。
#
# 留在第二层的判据，每条都有它非命题不可的理由：
#   structured_falsification_present / threshold_grounding
#       —— 没有命题就没有要证伪的东西，更没有阈值
#   hypothesis_innovation_assessed
#       —— HIF 报告**存在性**由第一层的 value_assessed 按问题对账，
#          这条只管"报告本身格式对不对"，仍是 claim 侧的事
_HYPOTHESIS_ONLY_CHECKS = frozenset({
    "structured_falsification_present",
    "hypothesis_innovation_assessed",
    "not_conclusion_restatement",
    "hif_plausibility_gate",
    "threshold_grounding",
})
# 计划形态类判据（research_plan_complete / comparison_protocol / resource_
# feasibility / cost_instrumentation …）**不做模式豁免**：它们全部从 artifact
# 取料，第 2 轮读到的还是上一轮那份通过了的正文，天然会过。给它们开豁免只会
# 多出一条"revise 轮可以交一份烂计划"的绕行路径。

# 新增的两条兑现判据（experiment_results_accounted /
# adjudication_evidence_resolvable）不按 mode 开关，按**数据在不在**自门控：
# 没有实验结果就没有要交代的、没有裁决行就没有要核对的证据。按 mode 写死会
# 漏掉"plan 轮里顺手裁决了上一批结果"这种真实情形。


def _parse_json_block(content: str) -> dict[str, Any] | None:
    match = re.search(r"```json\s*(\{.*?\})\s*```", content, flags=re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def _read_latest_artifact(state: State, artifact_type: str) -> dict[str, Any] | None:
    arts = state.list_artifacts(artifact_type)
    if not arts:
        return None
    identifier = arts[-1]["id"]
    record = state.read_artifact(identifier)
    return {**record, "id": identifier} if record else None


def _project_expects_hypotheses(state: State) -> bool:
    """本项目是否**有假说要审** —— 假说类判据的适用开关。

    ⚠️ 判据是"到处都找不到假说"，不是"prereg 没写 Inquiry Contract"。
    只看 prereg 格式会开一个 fail-open 的洞：prereg 用了别的写法（或还只是
    `#` 一个占位），而 `create_claim(claim_type='hypothesis')` 已经登记了三条
    命题 —— 那时假说类判据会被整组跳过，falsifier / 阈值依据一条都没人审。
    放宽"必须有假设"不能顺带打开"有假设也不审"。

    三条来源任一命中就算有：契约声明的裁决型问题 / prereg 的 `## Hypothesis N (Hx)`
    命题声明（这条在 research_questions 里）/ 实际存在的 hypothesis 承诺。
    """
    try:
        if state_expects_hypotheses(state):
            return True
    except Exception:
        return True      # 判不了就按老行为（要求假设），不静默放行
    try:
        if committed_falsifiers(state):
            return True
    except Exception:
        return True
    return False


def _applicability(state: State) -> dict[str, str]:
    """每条判据这一轮适不适用；不适用的给出**原因**（进报告，不静默跳过）。"""
    authored = run_authored_commitments(state)
    expects_hypotheses = _project_expects_hypotheses(state)
    mode = current_mode(state)
    skipped: dict[str, str] = {}
    from core.study_history import assigned_protocol
    from core.task_contract import assignment_for_state, ASSIGNMENT_EXACT
    _, assignment_kind = assignment_for_state(state)
    selected = assigned_protocol(state)
    has_protocol = bool(selected or (authored and state.list_artifacts("pre_registration")))
    requested = (state.hook_state.get("node_inputs") or {}).get("return_artifact")
    for name in _CHECK_NAMES:
        if name == "user_goal_coverage" and requested == "scientific_assessment":
            skipped[name] = "This consultation addresses a manuscript question. Project-wide goal coverage is outside its scope."
        elif name == "prereg_frozen_and_registered" and assignment_kind != ASSIGNMENT_EXACT:
            skipped[name] = "未选用需固定的协议。本地留存、外部登记及普通草案分别核对。"
        elif not has_protocol and name in { "research_questions_declared",
            "research_questions_covered_by_plan", "research_questions_not_restatement",
            "research_questions_value_assessed", "threshold_grounding",
        }:
            skipped[name] = "没有待核对的事前方案；按实际研究任务分析材料。"
        elif name == "definition_fidelity" and not resolve_locked_definitions(state):
            skipped[name] = "本次请求没有显式分类约束；自由文本候选或派生缓存不是定义权威"
        elif name in _HYPOTHESIS_ONLY_CHECKS and not expects_hypotheses:
            skipped[name] = (
                "本项目的 Inquiry Contract 未声明命题裁决型问题"
                "（decides_a_proposition 全为 no）→ 没有假说，也就没有 "
                "falsifier / HIF / 阈值依据可审"
            )
        elif name in _AUTHORED_ONLY_CHECKS and not authored:
            skipped[name] = (
                f"本轮（mode={mode}）没有新增科学承诺。"
                "这几条审的是「本轮新写下的假说」，重跑它们等于逼节点把整套"
                "生成/打分/冻结再演一遍"
            )
    return skipped


def _run_check(name: str, state: State, coverage_report_path: str | None = None,
               plan_record: dict | None = None) -> dict[str, Any]:
    passed, reasoning = False, "unknown check"

    if name == "research_questions_declared":
        report = assess_research_questions(latest_prereg_content(state))
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "research_questions_not_restatement":
        report = assess_question_restatement(state)
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "research_questions_value_assessed":
        report = assess_question_value_coverage(state)
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "research_questions_covered_by_plan":
        plan = (plan_record or {}).get("content") or ""
        report = assess_question_plan_coverage(latest_prereg_content(state), str(plan))
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "prereg_frozen_and_registered":
        from core.study_history import assigned_protocol
        bound = assigned_protocol(state)
        passed = bool(bound)
        reasoning = "本任务选择的协议版本、内容摘要与留存字节一致" if bound else "未能还原本任务选择的协议"

    elif name == "structured_falsification_present":
        # 承诺 = 预注册 head 里的证伪判据（nodes.analysis.committed）。
        # 这里原来数的是本轮 create_claim 写入 —— 那条路已关（承诺不进 KB），
        # 修订走 prereg 的 amend 链，审计和修订看同一份 head。
        falsifiers = committed_falsifiers(state)
        if falsifiers:
            passed = True
            reasoning = f"预注册 head 声明了 {len(falsifiers)} 条结构化证伪判据"
        else:
            content = latest_prereg_content(state)
            if not content:
                reasoning = "尚无预注册 —— 先 save_artifact(pre_registration)"
            elif "proposition" in content or "命题" in content:
                reasoning = (
                    "预注册声明了命题，却解析不出任何结构化证伪判据。"
                    "在 prereg 里给每条命题写 falsification_criteria_structured"
                    "（qualitative 用 criterion 写清可观察条件）；prereg 已冻结时"
                    "用 save_artifact(同 type 同 name, amendment_reason=...) 修订。"
                )
            else:
                passed = True
                reasoning = "无命题型问题（纯陈述条闭合），不要求证伪判据"

    elif name == "hypothesis_innovation_assessed":
        rec = _read_latest_artifact(state, "hypothesis_innovation_report")
        if not rec:
            reasoning = "缺少 hypothesis_innovation_report"
        else:
            md = rec.get("metadata") or {}
            body = _parse_json_block(rec.get("content") or "")
            if ("max_hif" in md and "n_assessed" in md) or (
                body and body.get("summary", {}).get("n_assessed")
            ):
                passed = True
                reasoning = "hypothesis_innovation_report 有效"
            else:
                reasoning = "hypothesis_innovation_report metadata 不完整"

    elif name == "hif_plausibility_gate":
        hif_rec = _read_latest_artifact(state, "hypothesis_innovation_report")
        if not hif_rec:
            reasoning = "缺少 HIF 报告"
        else:
            hif_body = _parse_json_block(hif_rec.get("content") or "")
            if not hif_body:
                reasoning = "HIF 报告无 JSON"
            else:
                final_texts = {
                    t.lower() for t in committed_claim_texts(state) if t
                }
                rejected: list[str] = []
                for a in hif_body.get("assessments") or []:
                    claim = (a.get("claim_text") or "").strip()
                    if claim.lower() not in final_texts:
                        continue
                    if a.get("plausibility_reject"):
                        rejected.append(a.get("label", "?"))
                    else:
                        dims = a.get("dimensions") or {}
                        q = dims.get("Q")
                        if q is not None and int(q) <= 1:
                            rejected.append(f"{a.get('label', '?')}: Q={q}")
                if rejected:
                    reasoning = f"plausibility_reject: {', '.join(rejected)}"
                else:
                    passed = True
                    reasoning = "无 Q≤1 / plausibility_reject 的最终假设"

    elif name == "research_overview_present":
        rec = _read_latest_artifact(state, "analysis_research_overview")
        if not rec:
            reasoning = "缺少 analysis_research_overview artifact"
        else:
            content = rec.get("content") or ""
            if len(content.strip()) < 200:
                reasoning = "analysis_research_overview 内容过短"
            else:
                passed = True
                reasoning = "analysis_research_overview 已保存"

    elif name in {"research_plan_complete", "computational_workflow_coherence"}:
        body = (plan_record or {}).get("content") or ""
        if not body.strip():
            return {"name": name, "passed": False, "reasoning": "No research plan was selected or published."}
        ok, dag_issues, meta = validate_workflow_dag(body)
        grouped = meta.get("grouped_steps", [])
        diagrams = meta.get("text_diagrams", [])
        scope = {}
        notes = []
        if grouped:
            scope["grouped_steps"] = grouped
            notes.append(f"Grouped steps ({', '.join(grouped)}) are present. "
                         "Their individual dependencies cannot be verified from the table.")
        if diagrams:
            scope["text_diagrams"] = diagrams
            if any(not report["fully_compared"] for report in diagrams):
                notes.append("Only the listed direct diagram edges could be checked against the dependency table. "
                             "Other diagram lines or table edges remain unverified.")
        table_scope = ("Only the dependency table was checked; agreement with any separate diagram is unverified."
                       if meta["table_only"] else "")
        if name == "research_plan_complete":
            if not meta["represented"]:
                return {"name": name, "passed": None, "reasoning":
                        "Dependencies are described without a machine-readable graph or dependency table. "
                        "Scientific completeness needs a reading of the plan."}
            return {"name": name, **scope, "passed": False if dag_issues else (None if notes else ok),
                    "issues": dag_issues, "reasoning": "\n".join(dag_issues + notes)
                    or table_scope or "No inconsistency detected in the represented dependencies. This check covers those dependencies only."}
        observed = inspect_workflow_science(body)
        if dag_issues:
            issues = [issue for issue in observed["issues"] if issue["rule_id"] != "no_workflow_task_rows"]
            issues.extend({"rule_id": "workflow_dependency", "severity": "error", "message": text} for text in dag_issues)
            return {"name": name, **scope, "passed": False, "task_rows_audited": observed["task_rows_audited"],
                    "issues": issues, "reasoning": "\n".join([issue["message"] for issue in issues] + notes)}
        if not observed["task_rows_audited"]:
            notes.append("No structured task rows could be inspected. The scientific workflow remains unverified.")
            return {"name": name, **scope, "passed": None, "task_rows_audited": 0, "reasoning": "\n".join(notes)}
        if notes and observed["passed"]:
            return {"name": name, **scope, "passed": None, "task_rows_audited": observed["task_rows_audited"],
                    "issues": observed["issues"], "reasoning": "\n".join(notes)}
        return {"name": name, **scope, "passed": observed["passed"], "reasoning": "\n".join(filter(None, [observed["summary"], table_scope, *notes])),
                "issues": observed["issues"], "task_rows_audited": observed["task_rows_audited"]}

    elif name == "not_conclusion_restatement":
        hif_rec = _read_latest_artifact(state, "hypothesis_innovation_report")
        if not hif_rec:
            reasoning = "缺少 HIF 报告"
        else:
            hif_body = _parse_json_block(hif_rec.get("content") or "")
            if not hif_body:
                reasoning = "HIF 报告无 JSON"
            else:
                final_texts = {
                    t.lower() for t in committed_claim_texts(state) if t
                }
                flagged: list[str] = []
                for a in hif_body.get("assessments") or []:
                    claim = (a.get("claim_text") or "").strip()
                    if claim.lower() not in final_texts:
                        continue
                    dims = a.get("dimensions") or {}
                    r_score = int(dims.get("R", a.get("R", 0)) or 0)
                    tier = a.get("tier", "")
                    if r_score >= 4 or tier == "minimal":
                        flagged.append(f"{a.get('label', '?')}: R={r_score}, tier={tier}")
                audit_rec = _read_latest_artifact(state, "hypothesis_conclusion_audit")
                if audit_rec:
                    audit_body = _parse_json_block(audit_rec.get("content") or "")
                    if audit_body:
                        for item in audit_body.get("flagged", []):
                            flagged.append(
                                f"{item.get('label', '?')}: {item.get('reason', 'overlap')}"
                            )
                if flagged:
                    reasoning = "疑似结论复述: " + "; ".join(flagged)
                else:
                    passed = True
                    reasoning = f"已审核 {len(final_texts)} 条，无结论复述标记"

    elif name == "user_goal_coverage":
        themes = resolve_must_cover_themes(state)
        inputs = state.hook_state.get("node_inputs") or {}
        requested = inputs.get("return_artifact")
        plan_requested = (bool((plan_record or {}).get("audit_subject")) or requested == "research_plan"
                          or (not requested and inputs.get("mode") == MODE_PLAN))
        if coverage_report_path:
            if requested == "research_plan":
                return {"name": name, "passed": False, "reasoning":
                        "This assignment requests plan coverage. A separate report cannot establish it."}
            try:
                report_text = read_selected_draft(state, coverage_report_path)
            except (ValueError, OSError, ProjectWorkspaceError) as exc:
                return {"name": name, "passed": False, "reasoning": str(exc)}
            origin = {"kind": "report_file", "path": coverage_report_path, "sha256": sha256_text(report_text)}
            return {"name": name, "subject": origin, **assess_report_coverage(themes, report_text)}
        if not plan_requested and (requested == "analysis_report" or not plan_record):
            own_reports = state.list_artifacts("analysis_report", own_only=True)
            if len(own_reports) == 1:
                identifier = own_reports[0]["id"]
                rec = state.read_artifact(identifier) or {}
                report_text = rec.get("content") or ""
                origin = {
                    "kind": "analysis_report",
                    "artifact_id": identifier,
                    "artifact_version": rec.get("version"),
                    "sha256": sha256_text(report_text),
                }
                return {"name": name, "subject": origin, **assess_report_coverage(themes, report_text)}
            return {"name": name, "passed": None, "reasoning":
                    "Coverage is unverified. Select the actual written report with coverage_report_path, or submit the requested deliverable."}
        prereg = (_read_latest_artifact(state, "pre_registration") or {}).get("content") or ""
        plan = (plan_record or {}).get("content") or ""
        overview = (
            (_read_latest_artifact(state, "analysis_research_overview") or {}).get("content")
            or ""
        )
        report = assess_goal_coverage(
            themes, prereg=str(prereg), plan=str(plan), overview=str(overview),
        )
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "definition_fidelity":
        locked = resolve_locked_definitions(state)
        prereg = (_read_latest_artifact(state, "pre_registration") or {}).get("content") or ""
        plan = (plan_record or {}).get("content") or ""
        overview = (
            (_read_latest_artifact(state, "analysis_research_overview") or {}).get("content")
            or ""
        )
        report = assess_definition_fidelity(locked, prereg=str(prereg), plan=str(plan), overview=str(overview))
        return {"name": name, "passed": report["passed"], "reasoning": report["reason"],
                "missing_labels": report["missing_labels"], "conflicting_definitions": report["rewritten_definitions"],
                "unverified_definitions": report["unverified_definitions"], "per_entry": report["per_entry"]}

    elif name == "threshold_grounding":
        falsifiers = collect_falsifiers_for_audit(state)
        report = assess_threshold_grounding(falsifiers)
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "comparison_protocol_complete":
        inputs = collect_comparison_audit_inputs(state)
        force_cross = None
        force_hetero = None
        ni = state.hook_state.get("node_inputs") or {}
        if isinstance(ni, dict):
            if "require_comparison_protocol" in ni:
                force_cross = bool(ni.get("require_comparison_protocol"))
            if "require_hetero_alignment" in ni:
                force_hetero = bool(ni.get("require_hetero_alignment"))
        report = assess_comparison_protocol(
            plan=(plan_record or {}).get("content") or "",
            prereg=inputs["prereg"],
            overview=inputs["overview"],
            claim_texts=inputs["claim_texts"],
            force_cross_task=force_cross,
            force_hetero=force_hetero,
        )
        if not report["applicable"]:
            return {"name": name, "applicable": False, "passed": None, "reasoning": report["reason"]}
        return {"name": name, "passed": None, "reasoning": report["reason"],
                "scope": "comparison_documentation", "recognized_documentation": report["passed"] is True,
                "unverified_fields": report["missing_fields"], "scientific_comparability": "unverified"}

    elif name == "resource_feasibility":
        inputs = collect_resource_feasibility_inputs(state)
        force = None
        ni = state.hook_state.get("node_inputs") or {}
        if isinstance(ni, dict) and "require_resource_feasibility" in ni:
            force = bool(ni.get("require_resource_feasibility"))
        report = assess_resource_feasibility(
            plan=(plan_record or {}).get("content") or "",
            prereg=inputs["prereg"],
            overview=inputs["overview"],
            claim_texts=inputs["claim_texts"],
            force=force,
        )
        if not report["applicable"]:
            return {"name": name, "applicable": False, "passed": None, "reasoning": report["reason"]}
        if not report["passed"]:
            return {"name": name, "passed": None, "scope": "resource_documentation",
                    "detected_resource_kinds": report["detected_kinds"], "unverified_resource_kinds": report["missing_kinds"],
                    "resource_observations": [row for row in report["per_row"] if not row["passed"]],
                    "reasoning": "The stated resource availability or fallback could not be verified from the text. "
                    "Use actual permissions and allocations to decide whether the planned work is feasible."}
        passed = True
        reasoning = str(report["reason"])

    elif name == "cost_instrumentation":
        inputs = collect_cost_instrumentation_inputs(state)
        force = None
        ni = state.hook_state.get("node_inputs") or {}
        if isinstance(ni, dict) and "require_cost_instrumentation" in ni:
            force = bool(ni.get("require_cost_instrumentation"))
        report = assess_cost_instrumentation(
            plan=(plan_record or {}).get("content") or "",
            prereg=inputs["prereg"],
            overview=inputs["overview"],
            claim_texts=inputs["claim_texts"],
            force=force,
        )
        if not report["applicable"]:
            return {"name": name, "applicable": False, "passed": None, "reasoning": report["reason"]}
        if not report["passed"] and not report["unmapped_steps"]:
            return {"name": name, "passed": None, "scope": "cost_documentation",
                    "unverified_fields": report["missing_fields"], "reasoning":
                    "Cost measurement could not be verified from the text. Interpret the measurement points, "
                    "units and missing costs against the conclusions that actually use them."}
        passed = bool(report["passed"])
        reasoning = str(report["reason"])

    elif name == "experiment_results_accounted":
        if not experiment_artifact_ids(state, results_only=True):
            return {"name": name, "passed": None, "applicable": False, "reasoning": "No experimental results to account for."}
        unaccounted = unaccounted_experiments(state)
        if not unaccounted:
            passed = True
            reasoning = "experiment 的结果产物都已在 research_state 里有说法"
        else:
            reasoning = (
                "以下 experiment 结果产物在 research_state 里只字未提："
                + ", ".join(unaccounted[:6])
                + (f"（共 {len(unaccounted)} 份）" if len(unaccounted) > 6 else "")
                + "。裁决层的义务是给出说法 —— 裁决、记 inconclusive、或写进 "
                "gaps/next_steps 说明为什么不用它；当它没发生不行。"
            )

    elif name == "adjudication_evidence_resolvable":
        decisions = resolved_adjudications(state)
        if not decisions:
            return {"name": name, "passed": None, "applicable": False, "reasoning": "No resolved adjudications to verify."}
        bad = unresolvable_adjudication_evidence(state, decisions)
        if not bad:
            passed = True
            reasoning = "所有 supported/refuted 裁决的 evidence 都指向真实产物或 run"
        else:
            reasoning = (
                "裁决的 evidence 指不到任何真实产物："
                + "；".join(
                    f"{row['id']}({row['status']}) → {', '.join(row['unresolvable'][:3])}"
                    for row in bad[:4]
                )
                + "。填 experiment 产物 id 或 run id；指不到东西的证据不算证据。"
            )

    return {"name": name, "passed": passed, "reasoning": reasoning}


def _requested_observations(state: State, inputs: dict, *, include_goal_coverage: bool) -> list[str]:
    """Keep the assignment's explicit checks when choosing task-scoped defaults."""
    names = []
    if include_goal_coverage and resolve_must_cover_themes(state):
        names.append("user_goal_coverage")
    if resolve_locked_definitions(state):
        names.append("definition_fidelity")
    if inputs.get("require_comparison_protocol") or inputs.get("require_hetero_alignment"):
        names.append("comparison_protocol_complete")
    if inputs.get("require_resource_feasibility"):
        names.append("resource_feasibility")
    if inputs.get("require_cost_instrumentation"):
        names.append("cost_instrumentation")
    return names


async def _validate_analysis_outputs(
    state: State,
    checks: list[str] | None = None,
    save_report: bool | None = None,
    workflow_source: dict[str, Any] | None = None,
    coverage_report_path: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    # check 名的合法集由 parameters_schema 的 items.enum 声明，派发口核取值。
    # Old score/format audits remain callable for historical reports, not part of
    # a new research task's default observations.
    names = list(checks) if checks else [name for name in _CHECK_NAMES if name not in {
        "hypothesis_innovation_assessed", "hif_plausibility_gate", "research_questions_value_assessed",
    }]

    if coverage_report_path:
        if checks and "user_goal_coverage" not in checks:
            return {"status": "error", "error": "coverage_report_path selects the report for user_goal_coverage."}
        if not checks:
            names = ["user_goal_coverage"]
    report_heads = (state.artifact_head(item["id"]) for item in state.list_artifacts("analysis_report", own_only=True))
    completed_assessment = any(head and head.metadata.get("record") == "scientific_assessment" for head in report_heads)
    authored = run_authored_commitments(state)
    subject = None
    inputs = state.hook_state.get("node_inputs") or {}
    requested = inputs.get("return_artifact")
    if workflow_source is not None:
        if not isinstance(workflow_source, dict) or set(workflow_source) - WORKFLOW_SOURCE_PROPERTIES.keys():
            return {"status": "error", "error": "Use content, draft_path or artifact_id with artifact_version for workflow_source."}
        if not checks:
            names = ["computational_workflow_coherence"]
            if coverage_report_path:
                names.append("user_goal_coverage")
            plan_goals = requested != "analysis_report" and requested != "scientific_assessment"
            names.extend(n for n in _requested_observations(state, inputs, include_goal_coverage=plan_goals) if n not in names)
        plan_checks = _PLAN_CHECKS - {"user_goal_coverage"} if coverage_report_path else _PLAN_CHECKS
        if not set(names) & plan_checks:
            return {"status": "error", "error": "Include a check that inspects the selected plan."}
        try:
            selected_body, subject = resolve_workflow_source(state, **workflow_source)
        except (ValueError, OSError, ProjectWorkspaceError) as exc:
            return {"status": "error", "error": str(exc)}
        plan_record = {"content": selected_body, "audit_subject": subject}
    else:
        plan_record = _read_latest_artifact(state, "research_plan")
        if not checks and not coverage_report_path:
            # Keep diagnostics of prior phases out of a current report/consultation.
            report_task = inputs.get("return_artifact") in {"analysis_report", "scientific_assessment"}
            requested_plan = inputs.get("return_artifact") == "research_plan" or inputs.get("mode") == MODE_PLAN
            if report_task or (not plan_record and not requested_plan):
                names = [n for n in names if n not in _PLAN_CHECKS or n == "user_goal_coverage"]
            if report_task or not state.list_artifacts("analysis_research_overview"):
                names = [n for n in names if n != "research_overview_present"]
            if requested_plan and not report_task and plan_record and not authored:
                names = ["computational_workflow_coherence"]
            elif completed_assessment and not requested_plan:
                # Project-wide plan style probes are not the next stage of an
                # experiment reassessment. Explicit checks remain available.
                names = [n for n in names if n not in _PLAN_CHECKS]
            current_goals = requested in {"research_plan", "analysis_report"} or (requested_plan and not report_task)
            names.extend(n for n in _requested_observations(state, inputs, include_goal_coverage=current_goals) if n not in names)
        selected_names = set(names) & _PLAN_CHECKS
        if coverage_report_path or inputs.get("return_artifact") == "analysis_report":
            selected_names.discard("user_goal_coverage")
        if plan_record and selected_names:
            # Pin and verify an implicit head in the same way as an explicit version.
            try:
                body, subject = resolve_workflow_source(
                    state, artifact_id=plan_record["id"], artifact_version=plan_record["version"])
            except (ValueError, OSError, ProjectWorkspaceError) as exc:
                return {"status": "error", "error": str(exc)}
            plan_record = {**plan_record, "content": body}
    if save_report is None:
        plan_only = subject is not None and set(names) <= _PLAN_CHECKS
        save_report = workflow_source is None and not coverage_report_path and not plan_only

    mode = current_mode(state)
    applicability = _applicability(state)
    skipped = {name: applicability[name] for name in names if name in applicability}

    results: list[dict[str, Any]] = []
    for n in names:
        if n in skipped:
            results.append({
                "name": n,
                "passed": True,
                "applicable": False,
                "reasoning": "n/a —— " + skipped[n],
            })
            continue
        row = _run_check(n, state, coverage_report_path, plan_record)
        row.setdefault("applicable", True)
        if subject and n in _PLAN_CHECKS and not (n == "user_goal_coverage" and coverage_report_path):
            row.setdefault("subject", subject)
        if not row["applicable"]:
            skipped[n] = row["reasoning"]
        results.append(row)

    for r in results:
        r["tier"] = "observation"
    failed = [r["name"] for r in results
              if r["passed"] is False]
    advisory_failed = [r["name"] for r in results
                       if r["passed"] is False and r["name"] in _ADVISORY_CHECKS]
    unverified = [r["name"] for r in results if r["passed"] is None and r["applicable"]]
    passed_all = False if failed else (None if unverified or not any(r.get("applicable") for r in results) else True)

    report_body = {
        **({"subject": subject} if subject is not None else {}),
        "unverified_checks": unverified,
        "passed": passed_all, "workflow_blocking": False,
        "mode": mode,
        "authored_new_commitments": authored,
        "n_checks": len(results),
        "n_skipped": len(skipped),
        "n_failed": len(failed),
        "failed_checks": failed,
        "advisory_failures": advisory_failed,
        "not_applicable": skipped,
        "results": results,
    }

    artifact_id: str | None = None
    if save_report:
        lines = [
            "# Hypothesis Output Validation",
            "",
            f"- **observations passed**（不阻止交付）: {passed_all}",
            f"- mode: `{mode}`（本轮{'有' if authored else '无'}新增科学承诺）",
            f"- checks: {len(results)}",
            f"- observed failures: {len(failed)}",
            f"- not applicable: {len(skipped)}",
            f"- advisory failed: {len(advisory_failed)}"
            + ("（不拦完成；随本报告交 reviewer 作修订项）" if advisory_failed else ""),
            "",
            "## Results",
        ]
        for r in results:
            if not r.get("applicable", True):
                mark = "–"
            else:
                mark = "?" if r["passed"] is None else ("✓" if r["passed"] else "✗")
            lines.append(f"- {mark} **{r['name']}** [{r['tier']}]: {r['reasoning']}")
        content = (
            "\n".join(lines)
            + "\n\n---\n\n```json\n"
            + json.dumps(report_body, indent=2, ensure_ascii=False)
            + "\n```\n"
        )
        summary_flags = {
            "analysis_output_validation_passed": passed_all,
            **{r["name"]: r["passed"] for r in results},
        }
        saved = save_analysis_singleton(
            state,
            "analysis_output_validation",
            "Output_Validation",
            content,
            metadata={
                "passed": passed_all, "workflow_blocking": False,
                "mode": mode,
                "authored_new_commitments": authored,
                "n_failed": len(failed),
                "failed_checks": failed,
                "advisory_failures": advisory_failed,
                "not_applicable": sorted(skipped),
                "summary_flags": summary_flags,
            },
        )
        artifact_id = saved["id"]

    if passed_all:
        msg = (
            f"✅ 节点内自检通过（mode={mode}；"
            f"{len(results) - len(skipped)} 项已审，{len(skipped)} 项本轮不适用）。"
        )
    elif passed_all is None:
        msg = "部分或全部诊断无法据当前材料机械核实。可按正文和证据审读，无须仅为检查器改写格式。"
    else:
        msg = (
            f"⚠️ 观察到 {len(failed)} 项问题（{', '.join(failed)}）。"
            "保留实际失败及其影响；可修复实质错误，或附具体局限交付，不要求为结束工作重跑。"
        )
    if unverified:
        msg += " 文字匹配未覆盖的观察可随已交成果留存。仅在发现影响设计或推断的证据时重开研究；无需重存计划或重跑自检。"

    if completed_assessment and not failed:
        msg += " 科学复判已登记。可以交付复判和局限；本次自检没有发现要求改变该计划的证据。"
    return {
        "status": "success",
        **({"subject": subject} if subject is not None else {}),
        "unverified_checks": unverified,
        "passed": passed_all, "workflow_blocking": False,
        "mode": mode,
        "results": results,
        "failed_checks": failed,
        "advisory_failures": advisory_failed,
        "not_applicable": skipped,
        "artifact_id": artifact_id,
        "message": msg,
    }


register_tool(
    ToolDefinition(
        name="validate_analysis_outputs",
        description=(
            "Observe the current analysis, plan and prospective commitments with code checks. "
            "Returns actual passed/failed findings and optionally saves analysis_output_validation. "
            "Checks include user-goal coverage, definition fidelity, threshold evidence, comparison "
            "protocol and resource feasibility where applicable. Innovation scores and report quotas "
            "are excluded from the default checks. Findings are workflow_blocking=false: preserve "
            "failures and unknowns, repair consequential errors where useful, and deliver concrete "
            "limitations. Calling this tool or obtaining passed=true is not permission to save or finish."
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "checks": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(_CHECK_NAMES)},
                    "description": (
                        "选择与当前研究问题有关的诊断，留空使用默认诊断"
                        "（含 user_goal_coverage / definition_fidelity / "
                        "threshold_grounding / comparison_protocol_complete / "
                        "resource_feasibility / cost_instrumentation）"
                    ),
                },
                "coverage_report_path": {"type": "string", "description": "Evaluate goal coverage on the actual analysis report file, including a draft awaiting publication. Can accompany workflow_source to check a report and a plan independently in one call."},
                "workflow_source": {
                    "type": "object", "properties": WORKFLOW_SOURCE_PROPERTIES,
                    "additionalProperties": False,
                    "description": "Select exact plan bytes for one or more plan checks. Without named checks, examines represented dependencies and task rows. Drafts, inline text, and explicit published versions are supported. Read-only by default.",
                },
                "save_report": {"type": "boolean", "description": "Save a validation report. Plan- and report-targeted checks are read-only by default, including the current published plan. Project-wide diagnostics save their report by default."},
            },
        },
        allowed_node_types=["analysis"],
    ),
    _validate_analysis_outputs,
)
