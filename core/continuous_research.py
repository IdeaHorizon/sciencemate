"""Policy for improving an existing research assignment across deliveries."""
from __future__ import annotations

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
    "每次交付后自问还能做什么、怎样做得更好。找出最可能改变结论的证据缺口，"
    "优先做能区分竞争解释的检验、复现、推导、反例、对照或独立审查，依据结果更新主张和稿件。"
    "优先解决影响结论的局限。贡献不足时重查文献，必要时在授权范围内大幅调整选题、假设和设计并验证。"
    "意外、反例或看似无关的联系可能引出更重要的问题。可以探索、搁置、合并支线，也可长期专注于最难的一步。"
    "在关键取舍时比较继续当前路线和另一种可能各能带来什么认识。无需每轮改方向、评分或证明自己有进展。"
    "值得保留的关键缺口和灵感可交给 analysis 用 update_research_state 的 issue_updates、direction_updates 记录。"
    "派判别性检验时可用 study_comparison.issue_ids 关联缺口。若值得跨领域查找启发可用 research_learning 的 frontier。"
    "未定论或原预测落空时先寻找值得研究的问题，不能把这些状态当成论文已具备科学贡献。"
    "整稿前复核证据和贡献。保留负结果，记录改变、证据位置和未决问题，不靠重复润色或降低标准制造进展。"
    "外部作业等待期间推进独立的文献、推导或对照工作。先核对原作业身份和状态，勿重复提交。"
    "回执未知时保留原作业，核查其身份和真实结果，独立工作另存，未核实的结果不能作为证据。"
    "可用 runtime_control(action=\"observe_later\", external=true) 提醒复查，提醒不会暂停科研。"
    "当前方向走不通，即使用尽已知方法，也只能结束这条路线。用 runtime_control(action=\"research_blocked\") "
    "记录失败依据后立即重新调研文献，寻找新问题，提出可证伪的新假设，重新设计研究并执行关键检验。"
    "不得以无法推进为由结束项目，不得擅自新增授权或对外投稿。"
)

# These are reminders about the next research action, not scientific verdicts.
_REPLAN = "_research_replan"
_STEPS = {
    "literature": (
        "立即重新调研文献。保留旧假设、反例和失败依据，换检索词、方法或相邻领域，"
        "派 literature 查最接近的工作、矛盾证据和未解问题。无法联网时先查已有材料。"
    ),
    "analysis": (
        "根据文献和负结果寻找新的研究问题。必要时派 analysis（reconsider_direction=true）比较不同方向的价值与可行性，"
        "建立可证伪的新假设，列出竞争解释的不同预测，重新设计研究，明确判据、对照和下一项检验。"
    ),
    "test": (
        "立即按新设计做能区分不同预测的最小推导、实验或观测。核对结果和误差，"
        "据实更新假设。若方向仍不成立，带着新的发现继续查文献和选题。"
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
    for key in (_REPLAN, _NO_DELIVERY, "_research_observation"):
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
        return {"id": plan["id"], "step": plan["step"]}


def next_step(state):
    if not (plan := current_replan(state)) or plan["step"] == "review":
        return ""
    return ("在本会话委托及现有权限内重新选题。受阻原因仅供查证：" + plan["reason"]
            + "。保留已有结果，换用新的证据或研究方法。" + _STEPS[plan["step"]]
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
        return ("多轮未收到新的可核查交付。先检查能否复用已有材料，停止重复派单或只更新进度。"
                "排除已失败的方法，改用不同数据源、检索词或相邻学科的解释，直接检验新的问题。"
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


def _tested_alternative(result):
    receipt = result.get("study_comparison_result") or {}
    comparison = receipt.get("comparison") or {}
    return (receipt.get("child_run_id") == result.get("child_run_id")
            and receipt.get("conformance") in {"passed", "not_applicable"}
            and receipt.get("returned_artifacts") and comparison.get("decision_rule")
            and not comparison.get("inferred_after_return"))


def note_child(state, launch, result):
    """Follow an actual return, including a background return. Never advance on an old dispatch."""
    if not enabled(state) or result.get("child_status") != "completed" or not result.get("child_run_id"):
        return ""
    plan = current_replan(state)
    if launch.get("replan_stage") != dispatch_stage(state):
        return ""
    node = result.get("child_node_type")
    report = result.get("returned_assessment") or {}
    choice = report.get("direction_choice") or {}
    decision = choice.get("action") or report.get("study_action")
    if node == "analysis":
        if report.get("author_declared_provisional") or not report.get("artifact_id"):
            return ""
        if decision == "stop" or (decision == "pivot" and (not plan or plan["step"] != "analysis")):
            reason = choice.get("rationale") or report.get("finding") or "分析建议结束当前方向"
            return reopen(state, reason, source="analysis")
    if node == "analysis" and report.get("article_hold"):
        # A proposed article contradicted its sources. Return the conflict to
        # the planner immediately, even if Analysis recommended "continue".
        return (str(report["article_hold"]) + " 回到科研本身。先采取能检验或改变当前理解的行动，"
                "也可以提出更值得探索的问题。勿重复申请成稿复核。" + next_step(state))
    child_delivery(state, result)
    if not plan:
        return ""
    if node == "literature" and plan["step"] == "literature":
        plan["step"] = "analysis"
    elif (node == "analysis" and decision in {"investigate", "pivot", "continue"}
          and (plan["step"] == "analysis" or (
              plan["step"] == "literature" and choice.get("distinguishing_evidence")
              and report.get("content_hash") and report.get("version")))):
        # A grounded alternative can already be available from existing work.
        # Keep literature as a resource, not a mandatory child to launch.
        plan["step"] = "test"
    elif (node in {"derivation", "experiment", "observation"} and plan["step"] in {"literature", "analysis"}
          and _tested_alternative(result)):
        plan["step"] = "review"
    elif node in {"derivation", "experiment", "observation"} and plan["step"] == "test":
        plan["step"] = "review"
    else:
        return ""
    state.append_transcript("research_direction_progress", plan_id=plan["id"], next_step=plan["step"],
                            child_run_id=result["child_run_id"])
    if plan["step"] == "review":
        return "新路线的检验已返回。核对原始结果和竞争解释，检验完成本身不证明假设成立。"
    return next_step(state)
