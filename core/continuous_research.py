"""Policy for improving an existing research assignment across deliveries."""
from __future__ import annotations

import json
from uuid import uuid4

from core.coordinator_turn import current, identity
from core.secrets import redact
from core.research_progress import (
    KEY as _NO_DELIVERY, RECONSIDER as _RECONSIDER_AFTER, child_delivery,
    needs_action as needs_action, note_turn as note_turn,
)

MODE = "continuous_research"

# These leave a usable conversation and no ambiguous side effects. Completion
# checks still run on the next attempt. Deadlines, cancellation and unresolved
# operations retain their own handling.
RECOVERABLE = frozenset({
    "research_unresolved", "unattended_blocker", "output_limit", "provider_protocol",
    "memory_output_violation",
})

GUIDANCE = (
    "持续科研。以本会话用户委托的科研质量为目标，遵守最新范围、权限、预算、时限和停止指令。"
    "自主选择方法和取舍，遇到问题先查证、修正或换路，不等待用户替你做常规决定。"
    "有明确下一步就立即执行或派单，不能只给计划、阶段总结或询问是否继续。"
    "关键结果返回时，分清失效的前提和仍成立的判断。优先改变能推进原目标的变量，"
    "用可区分竞争解释的检验、复现、推导或对照决定下一笔投入。已有方案就直接验证。"
    "先判断检验是否有效。修实现、换数据或换方法都可直接推进。核实即使成功能比已有工作多解决什么。"
    "意外、反例或看似无关的联系可能引出更重要的问题。可以探索、搁置、合并支线，也可长期专注于最难的一步。"
    "在关键取舍时比较继续当前路线和另一种可能各能带来什么认识。无需每轮改方向、评分或证明自己有进展。"
    "值得保留的关键缺口和灵感可交给 analysis 用 update_research_state 的 issue_updates、direction_updates 记录。"
    "派判别性检验时可用 study_comparison.issue_ids 关联缺口。若值得跨领域查找启发可用 research_learning 的 frontier。"
    "委托要求新方法时，诊断或旁支收益不能替代主目标。新现象可以独立立题并用未参与选择的证据验证。"
    "保留负结果、原判据和未决问题。有可信核心贡献才申请整稿复核（manuscript_review=true）。"
    "外部作业等待期间推进独立的文献、推导或对照工作。先核对原作业身份和状态，勿重复提交。"
    "回执未知时保留原作业，核查其身份和真实结果，独立工作另存，未核实的结果不能作为证据。"
    "可用 runtime_control(action=\"observe_later\", external=true) 提醒复查，提醒不会暂停科研。"
    "支线停止时可直接检验其他方案。没有可行线索时用 runtime_control(action=\"research_blocked\") "
    "记录失败依据，重新调研文献、选题和验证。"
    "不得以无法推进为由结束项目，不得擅自新增授权或对外投稿。"
)

# These are reminders about the next research action, not scientific verdicts.
_REPLAN = "_research_replan"
_STEPS = {
    "literature": (
        "已有可行检验就直接做。缺少思路时立即重新调研文献。保留反例和失败依据，换检索词、方法或相邻领域，"
        "派 literature 查最接近的工作、矛盾证据和未解问题。无法联网时先查已有材料。"
    ),
    "analysis": (
        "考虑文献和反例。确有取舍时派 analysis（reconsider_direction=true）比较研究方案，"
        "建立可证伪的新假设，列出竞争解释的不同预测，重新设计研究，明确判据、对照和下一项检验。"
    ),
    "test": (
        "立即按新设计做能区分不同预测的最小推导、实验或观测。核对结果和误差，"
        "用 study_comparison.source 关联分析意见。正式检验沿用协议。无可行路线时重新调研文献。"
    ),
}


def enabled(state) -> bool:
    return state.hook_state.get("autonomy_mode") == MODE


def current_replan(state):
    plan = state.hook_state.get(_REPLAN)
    if plan and enabled(state) and state.hook_state.get("continuous_loop") and plan["owner"] == identity(state):
        return plan


def resume_assignment(state):
    """Keep a checkpoint only on a host continuation of the same human request."""
    owner = identity(state)
    if not owner["intake"] or not enabled(state):
        return ""
    for key in (_REPLAN, _NO_DELIVERY, "_research_observation", "_research_followup"):
        item = state.hook_state.get(key)
        if not item:
            continue
        previous = item.get("owner") or {}
        if previous.get("session") == owner["session"] and previous.get("intake") == owner["intake"]:
            item["owner"] = owner
    return next_step(state)


def dispatch_stage(state):
    """Pin the stage at launch, even after a test has returned, to fence off late reviews."""
    if plan := current_replan(state):
        from core.research_target import binding
        stage = {"id": plan["id"], "step": plan["step"]}
        if target := binding(state):
            stage["target"] = target
        return stage


def inspection(state):
    """One compact reminder. Never turn a proposed comparison into an observed result."""
    plan = current_replan(state)
    if not plan or plan["step"] not in {"test", "review"}:
        return ""
    if plan["step"] == "review":
        if not plan.get("tested_dispatch"):
            return ""
        return (f"检验 {plan['tested_dispatch']} 已返回，按原判据核对证据。"
                "使用平台提供的 assessment_ref 交回 analysis 判定。"
                "核实失败机制，再决定继续、修正或换路。检验完成不代表主张成立。")
    stage = dispatch_stage(state)
    pending = ""
    for dispatch, record in (getattr(state, "_child_dispatches", None) or {}).items():
        if (record.get("replan_stage") == stage and not record.get("finished")
                and record.get("node_type") in _TESTS):
            pending = f"。在途派单 {dispatch}，先核对范围和状态，勿重复派单。"
            break
    source = plan.get("source") or {}
    if not source:
        return pending.lstrip("。")
    questions, issues = _focus(state, plan)
    scope = {"source": source}
    for key, values in (("question_ids", questions), ("issue_ids", issues)):
        if values:
            scope[key] = sorted(values)[:4]
    hints = json.dumps(scope, ensure_ascii=False)
    if len(hints) > 460:
        hints = json.dumps({"source": source}, ensure_ascii=False) + "。核对完整目标编号。"
    return ("待检验线索 " + plan.get("probe", "")[:180] + "。"
            "诊断用 node_inputs.study_comparison，写 decision_rule、scope_limit，按实际范围选相关编号。"
            "来源与可选编号 " + hints + pending)


def next_step(state):
    if not (plan := current_replan(state)) or plan["step"] == "review":
        return ""
    return ("在本会话委托及现有权限内选择下一步。受阻原因仅供查证：" + plan["reason"]
            + "。保留已有结果，换用新的证据或研究方法。" + _STEPS[plan["step"]] + inspection(state)
            + "以上是思考线索，可按新发现改变顺序或直接做已有依据的判别性检验。"
              "有可执行工作就直接推进，不能只列计划、重复报障或转去写整稿。")


def reopen(state, reason, *, source):
    """Retire a direction, never the project. Duplicate reports keep their place."""
    from core.manuscript_evidence import invalidate_review

    if not enabled(state) or not state.hook_state.get("continuous_loop"):
        return ""
    reason = redact(str(reason).strip())[:600]
    plan = current_replan(state)
    # Once a new design exists, even the same obstacle can rule *that* design out.
    if (not plan or plan["step"] in {"test", "review"}
            or (source in {"analysis", "redesign"} and plan["step"] == "analysis")):
        plan = dict(owner=identity(state), id=uuid4().hex, reason=reason, step="literature")
        state.hook_state[_REPLAN] = plan
        invalidate_review(state)
        state.append_transcript("research_direction_reopened", source=source, reason=reason, plan_id=plan["id"])
    return next_step(state)


def followup(state, *, status, repeated, stalls, stop_key, busy):
    """Recover a turn locally. Never treat an API failure as evidence against a hypothesis."""
    cause = current(state).get("cause")
    plan = current_replan(state)
    if needs_action(state) and (state.hook_state.get(_NO_DELIVERY) or {}).get("verify"):
        return ("近期连续更新了材料。先独立检查原始数据或推导中的关键一步，"
                "验证完再继续改写。保留原始文件和未决作业。" + next_step(state))
    if cause in {"output_limit", "degenerate_repetition", "provider_protocol", "protocol_circuit_break"}:
        return ("上一轮输出截断、重复或格式异常。保留已完成的操作，核对已有产物，勿重复提交。"
                "只选一个可核验的子问题，用一次简短工具调用先保存中间公式、原始数据或检验结果。"
                "逐步接续推导，不复述整篇内容，不因输出失败放弃研究方向。" + next_step(state))
    watch = state.hook_state.get(_NO_DELIVERY) or {}
    turns = watch.get("turns", 0) if watch.get("owner") == identity(state) else 0
    stuck = stop_key == "repeated_producing_failure" or (status == "complete" and (repeated or stalls >= 3))
    if busy:
        parallel = ("多轮未收到新的可核查交付。立即独立重查文献，提出替代假设并设计区分性检验，"
                    "保留原任务供稍后比对。" if turns >= _RECONSIDER_AFTER else "")
        return ("在途任务保留原执行者。核对其进展，推进不依赖它的研究，不重复派单、不覆盖其文件。"
                + parallel + next_step(state))
    if turns >= _RECONSIDER_AFTER and turns - watch.get("reconsidered", 0) >= _RECONSIDER_AFTER:
        watch["reconsidered"] = turns
        state.append_transcript("research_direction_reconsidered", turns=turns,
                                previous_step=plan["step"] if plan else None)
        return ("多轮未见新证据或判断变化。检查有无新推导或计分修正，停止重复派单或只更新进度。"
                "下一项工作能区分哪些仍成立的解释？选择能改变投入的检验，必要时换数据或方法。"
                + reopen(state, "多轮未取得新结果，重新比较可行方向", source="redesign"))
    if stuck and not next_step(state):
        return reopen(state, "同一路线反复受阻或没有产生新证据", source="stall")
    return next_step(state)


def report_blocker(state, reasoning, attempts, recovery):
    """Accept old reports too. No number of reports may terminate a run."""
    if not enabled(state) or not state.hook_state.get("continuous_loop"):
        return {"status": "error", "error": "仅限持续科研运行期间使用。"}
    if not isinstance(reasoning, str) or not reasoning.strip():
        return {"status": "error", "error": "用 reasoning 说明当前路线的失败依据。"}
    report = redact(dict(reason=reasoning.strip(), attempts=attempts or [], recovery=recovery))
    state.append_transcript("research_blocker_reported", **report)
    return {"status": "success", "research_followup": reopen(state, reasoning, source="coordinator")}


_TESTS = {"derivation", "experiment", "observation"}


def _focus(state, plan):
    """An opinion can discuss many questions. Prefer the user's bound objective."""
    from core.research_target import current as target

    goal = target(state) or {}
    if goal:
        return set(goal["required_all"]), set(goal.get("required_issues") or ())
    return set(plan.get("questions") or ()), set(plan.get("issues") or ())


def _design(state, plan, report, result):
    from shared.lib.scientific_assessments import pinned_assessment

    source = {k: report[k] for k in ("artifact_id", "version", "content_hash")}
    choice = report.get("direction_choice") or {}
    proposals = [p for p in (result.get("task_proposals") or {}).get("proposals", ())
                 if p.get("status") == "ready" and p.get("reference")]
    plan.update(source=source, probe=redact(str(choice.get("distinguishing_evidence") or ""))[:180],
                proposals=[p["reference"] for p in proposals],
                tests=[dict(proposal=p["reference"], key=t["key"], test_id=t["test_id"],
                            questions=t["question_ids"])
                       for p in proposals for t in p.get("tasks", ()) if t.get("test_id")])
    # Project-wide critical gaps may belong to an abandoned branch. A fresh proposal
    # names the next test explicitly, even when the cited opinion describes the old one.
    questions = {q for p in proposals for t in p.get("tasks", ()) for q in t.get("question_ids", ())}
    issues = set()
    if not questions and hasattr(state, "read_artifact"):
        meta = (pinned_assessment(state, source) or {}).get("metadata") or {}
        rows = meta.get("study_comparison_results") or [meta.get("study_comparison_result")]
        for row in filter(None, rows):
            comparison = row.get("comparison") or {}
            questions.update(row.get("question_ids") or comparison.get("question_ids") or ())
            issues.update(comparison.get("issue_ids") or ())
    plan.update(questions=sorted(questions), issues=sorted(issues))


def retire_probe(state, source):
    """A documented decision to spend elsewhere can retire an unexecuted plan."""
    plan = current_replan(state)
    if plan and plan["step"] == "test" and plan.get("source") == source:
        state.hook_state.pop(_REPLAN, None)
        state.append_transcript("research_test_deferred", plan_id=plan["id"], source=source)


def _same_assignment(state, launch, result):
    from core.research_target import binding
    from core.study_feedback import available_goal_digest

    if (launch.get("replan_stage") != dispatch_stage(state)
            or (launch.get("node_type") and launch["node_type"] != result.get("child_node_type"))
            or ("research_target_binding" in launch and launch["research_target_binding"] != binding(state))
            or ("execution" in launch and launch["execution"].get("human_intake_ref")
                != state.hook_state.get("human_intake_ref"))
            or (launch.get("study_goal_digest") and launch["study_goal_digest"] != available_goal_digest(state))):
        return False
    return (not launch.get("child_run_id") or launch["child_run_id"] == result.get("child_run_id"))


def tested_alternative(state, launch, result):
    """The same acceptance check controls advancement and clearing the reminder."""
    plan = current_replan(state) or {}
    receipt = result.get("study_comparison_result") or {}
    comparison = receipt.get("comparison") or {}
    node = result.get("child_node_type")
    if (node not in _TESTS or result.get("child_status") != "completed" or not result.get("child_run_id")
            or not _same_assignment(state, launch, result)
            or receipt.get("child_status", "completed") != "completed"
            or receipt.get("child_node_type", node) != node
            or receipt.get("child_run_id") != result["child_run_id"]
            or receipt.get("conformance") not in {"passed", "not_applicable"}
            or not receipt.get("returned_artifacts") or not str(comparison.get("decision_rule") or "").strip()
            or comparison.get("inferred_after_return") or plan.get("step") == "review"):
        return False
    if launch.get("dispatch_id") and receipt.get("dispatch_id") != launch["dispatch_id"]:
        return False
    if receipt.get("comparison_kind") == "formal" and not receipt.get("proposal"):
        return False
    ids = receipt.get("question_ids", comparison.get("question_ids")) or ()
    if comparison.get("question_ids") and set(ids) != set(comparison["question_ids"]):
        return False
    pinned = ((launch.get("execution") or {}).get("node_inputs") or {}).get("study_comparison")
    if pinned and pinned != comparison:
        return False
    if plan.get("source"):
        if receipt.get("proposal"):
            # Formal receipts cite their protocol and specific test, never an opinion as source.
            if (node != "experiment" or receipt["conformance"] != "passed"
                    or receipt["proposal"] not in plan.get("proposals", ())):
                return False
            if plan.get("tests") and not any(
                row["proposal"] == receipt["proposal"] and row["key"] == receipt.get("task_key")
                and row["test_id"] == receipt.get("test_id") and row["questions"] == receipt.get("question_ids")
                for row in plan["tests"]
            ):
                return False
        elif comparison.get("source") != plan["source"]:
            return False
    questions, issues = _focus(state, plan)
    if not questions and not issues:
        return True
    selected = comparison.get("issue_ids") or ()
    if issues and selected:
        return bool(issues.intersection(selected)) and (
            not ids or not questions or bool(questions.intersection(ids)))
    return bool(questions.intersection(ids))


def _review_decision(state, launch, dispatch, report):
    """A sibling assessment cannot consume the pending test, even at the right stage."""
    from core.study_feedback import available_goal_digest, study_status

    subject = launch.get("assessment_subject") or {}
    if subject and dispatch not in (subject.get("study_returns") or {}):
        return
    pin = {k: report.get(k) for k in ("artifact_id", "version", "content_hash")}
    for row in study_status(state):
        if (row["dispatch_id"] == dispatch and row["assessment"] == pin
                and row["goal_digest"] == available_goal_digest(state) and not row["owed_by"]):
            return row


def note_child(state, launch, result):
    """Follow an actual return, including a background return. Never advance on an old dispatch."""
    if not enabled(state) or result.get("child_status") != "completed" or not result.get("child_run_id"):
        return ""
    plan = current_replan(state)
    if not _same_assignment(state, launch, result):
        return ""
    node = result.get("child_node_type")
    report = result.get("returned_assessment") or {}
    choice = report.get("direction_choice") or {}
    decision = choice.get("action") or report.get("study_action")
    ready = False
    if node == "analysis":
        if report.get("author_declared_provisional") or not report.get("artifact_id"):
            return ""
        ready = (choice.get("distinguishing_evidence") and report.get("content_hash")
                 and report.get("version") and not report.get("article_hold"))
        if plan and plan["step"] == "review" and plan.get("tested_dispatch"):
            row = _review_decision(state, launch, plan["tested_dispatch"], report)
            if not row:
                return ""
            state.append_transcript("research_test_assessed", plan_id=plan["id"], sources_current=row["sources_current"],
                                    dispatch_id=plan["tested_dispatch"], report=report["artifact_id"])
            if not row["sources_current"]:
                # Analysis may legitimately retire a test whose files have since changed.
                # The ledger no longer offers it for review. Never treat stale data as a pass.
                from core.manuscript_evidence import invalidate_review
                invalidate_review(state)
                if row["action"] == "stop" or decision == "stop":
                    decision = "stop"
                elif decision not in {"pivot", "investigate"} or not ready:
                    plan.update(step="test", id=uuid4().hex, reason="原始证据已变化，先恢复来源或重新检验")
                    plan.pop("tested_dispatch")
                    return next_step(state)
            state.hook_state.pop(_REPLAN, None)
            plan = None
        if (decision == "investigate" and ready and not plan and launch.get("dispatch_id")
                and state.hook_state.get("continuous_loop")):
            plan = dict(owner=identity(state), id=uuid4().hex, reason="已有待验证的研究判断", step="analysis")
            state.hook_state[_REPLAN] = plan
        if decision == "stop":
            from core.research_followup import has_alternative
            if has_alternative(state, report["artifact_id"]):
                return "保留原检验的停止决定。另有待处理的研究意见，先判断对应检验能否推进主目标。"
        if decision == "stop" or (decision == "pivot" and (not plan or plan["step"] != "analysis")):
            reason = choice.get("rationale") or report.get("finding") or "分析建议结束当前方向"
            prompt = reopen(state, reason, source="analysis")
            plan = current_replan(state)
            if decision == "stop" or not ready or not plan:
                return prompt
    if node == "analysis" and report.get("article_hold"):
        # A proposed article contradicted its sources. Return the conflict to
        # the planner immediately, even if Analysis recommended "continue".
        return (str(report["article_hold"]) + " 回到科研本身。先采取能检验或改变当前理解的行动，"
                "也可以提出更值得探索的问题。勿重复申请成稿复核。" + next_step(state))
    child_delivery(state, result)
    if node in _TESTS:
        from core.research_followup import note_comparison
        if not note_comparison(state, result, launch=launch):
            return ""
    if not plan:
        return ""
    if node == "literature" and plan["step"] == "literature":
        plan["step"] = "analysis"
    elif (node == "analysis" and decision in {"investigate", "pivot", "continue"}
          and plan["step"] in {"analysis", "literature"} and ready):
        # A grounded alternative can already be available from existing work.
        # Keep literature as a resource, not a mandatory child to launch.
        plan["step"] = "test"
        _design(state, plan, report, result)
    elif node in _TESTS:
        plan["step"] = "review"
        plan["tested_dispatch"] = result["study_comparison_result"].get("dispatch_id")
    else:
        return ""
    state.append_transcript("research_direction_progress", plan_id=plan["id"], next_step=plan["step"],
                            child_run_id=result["child_run_id"])
    if plan["step"] == "review":
        return "新路线的检验已返回。核对原始结果和竞争解释，检验完成本身不证明假设成立。"
    return next_step(state)
