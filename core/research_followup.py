"""Keep consequential returns visible until the coordinator acts or explains the choice.

Only receipts can raise a question. This never launches work, grants permission,
changes the study ledger, or treats an attempted comparison as confirmation.
"""
from __future__ import annotations

import json

from core.coordinator_turn import identity
from core.side_effect_contract import promised_read_only
from core.study_feedback import available_goal_digest


def _current(state):
    review = state.hook_state.get("_research_followup")
    if (review and review["owner"] == identity(state)
            and review["goal"] == available_goal_digest(state)):
        return review


def consider(state, result, inputs, *, handback=False):
    """A scoped handback, direction assessment or commissioned full manuscript."""
    report = result.get("returned_assessment") or {}
    choice = report.get("direction_choice") or {}
    owner = result.get("child_run_id")
    if not owner or promised_read_only(state) or result.get("project_replan_handoff"):
        # The existing upstream rework obligation already owns a project replan.
        return
    papers = (result.get("current_delivery") or {}).get("manuscript_evidence") or []
    work = inputs.get("writing_work")
    work = work if isinstance(work, dict) else {}
    full = work.get("final_review_scope") == "full"
    if papers or (result.get("child_node_type") == "writing" and full):
        whole = inputs.get("complete_manuscript") is True or work.get("scope") == "complete_manuscript"
        prior = _current(state)
        full = full or bool(prior and prior["pending"].get(owner, {}).get("required"))
        if not papers:
            _open(state, owner, {"child_run_id": owner}, "全文核验", "未收到本次整稿核验回执。", required=True)
        for item in papers:
            pin = item["manuscript"]
            _settle(state, owner, manuscript_received=pin)
            if item.get("checks_complete"):
                _settle(state, pin["artifact_id"], verified_manuscript=pin)
            elif full or (whole and item.get("stage") == "needs_research"):
                _open(state, owner, pin, "全文核验", str(item.get("gaps") or [])[:450], required=full)
    elif handback or inputs.get("reconsider_direction") is True:
        if report.get("author_declared_provisional") or not report.get("artifact_id"):
            return
        pin = {k: report[k] for k in ("artifact_id", "version", "content_hash")}
        action = choice.get("action") or report.get("study_action")
        if action in {"continue", "stop"}:
            _settle(state, pin["artifact_id"], updated_assessment=pin)
        elif action in {"pivot", "investigate", "retry", "revise"}:
            _open(state, owner, pin, action,
                  str(choice.get("distinguishing_evidence") or choice.get("selected_course")
                      or report.get("finding") or "")[:450])
    else:
        return
    return _notice(state)


def _open(state, owner, pin, action, question, *, required=False):
    if not (review := _current(state)):
        if not (goal := available_goal_digest(state)):
            return
        review = {"owner": identity(state), "goal": goal, "pending": {}}
        state.hook_state["_research_followup"] = review
    entry = dict(child_run_id=owner, source=pin, action=action, question=question)
    key = pin.get("artifact_id", owner)
    existing = review["pending"].get(key, {})
    if required or existing.get("required"):
        entry["required"] = True
    if (existing.get("source") == pin and bool(existing.get("required")) == bool(entry.get("required"))
            and existing.get("question") == question):
        return
    review["pending"][key] = entry
    state.append_transcript("research_choice_returned", **entry)


def _settle(state, artifact, **basis):
    if (review := _current(state)) and (entry := review["pending"].pop(artifact, None)):
        state.append_transcript("research_choice_addressed", **entry, **basis)


def note_comparison(state, result):
    """Only a returned comparison tied to this exact opinion counts as a probe."""
    receipt = result.get("study_comparison_result") or {}
    source = (receipt.get("comparison") or {}).get("source") or {}
    if (not source or not receipt.get("returned_artifacts") or receipt.get("child_status") != "completed"
            or receipt.get("conformance") not in {"not_applicable", "passed"} or not (review := _current(state))):
        return
    artifact = source["artifact_id"]
    if source == review["pending"].get(artifact, {}).get("source"):
        _settle(state, artifact, comparison_dispatch=receipt["dispatch_id"])
        if not review["pending"]:
            review.pop("offered", None)


def resolve(state, child_run_id, reasoning):
    """Explain a different action, a scope limit or a decision against spending more."""
    review = _current(state)
    targets = [key for key, item in (review or {}).get("pending", {}).items()
               if item["child_run_id"] == child_run_id]
    if not targets or not isinstance(reasoning, str) or not reasoning.strip():
        return {"status": "error", "error": "Specify a current returned child_run_id and the basis for your decision."}
    for key in targets:
        item = review["pending"][key]
        if item.get("required"):
            # A model can explain why further work is infeasible. Only the
            # actual full-manuscript receipt can satisfy an explicit check.
            item["deferred"] = True
            state.append_transcript("research_delivery_incomplete", **item, reasoning=reasoning.strip())
        else:
            _settle(state, key, reasoning=reasoning.strip())
    return {"status": "success", "decision_recorded": targets, "approval_implied": False,
            "remaining": _notice(state)}


def _notice(state):
    if (review := _current(state)) and review["pending"]:
        active = [entry for entry in review["pending"].values() if not entry.get("deferred")]
        if not active:
            return
        return ("研究取舍待处理。按原委托判断。可解决的重要问题直接派最小检验，"
                "诊断性实验、推导或观测用 study_comparison.source 关联分析意见。全文核验要复用原作者和实际交付版本。"
                "若已有其他行动、证据足够、超出委托或无可行路径，用 runtime_control 的 "
                "resolve_research，传 child_run_id 和 reasoning 说明实际依据、保留的缺口。"
                "不要为了收尾重复派工。下列回执仅供判断。\n"
                + json.dumps(active[:3], ensure_ascii=False))


def before_finish(state):
    """A new report or a wording change alone cannot reset the one-shot correction."""
    if (not (review := _current(state)) or not review["pending"] or promised_read_only(state)
            or state.hook_state.get("scheduled_observation") or state.hook_state.get("_unconfirmed_tool_calls")):
        return
    if review.get("offered") or not (notice := _notice(state)):
        return "incomplete"
    review["offered"] = True
    return notice
