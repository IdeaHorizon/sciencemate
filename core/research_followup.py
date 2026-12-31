"""Keep consequential returns visible until the coordinator acts or explains the choice.

Only receipts can raise a question. This never launches work, grants permission,
changes the study ledger, or treats an attempted comparison as confirmation.
"""
from __future__ import annotations

import json

from core.coordinator_turn import identity
from core.side_effect_contract import promised_read_only
from core.study_feedback import available_goal_digest


def _current(state, *, create=False):
    review = state.hook_state.get("_research_followup")
    goal = available_goal_digest(state)
    if review and review["owner"] == identity(state) and review["goal"] == goal:
        return review
    if create and goal:
        review = {"owner": identity(state), "goal": goal, "pending": {}}
        state.hook_state["_research_followup"] = review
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
    if papers or result.get("child_node_type") == "writing":
        _manuscripts(state, owner, inputs, papers)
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


def _manuscripts(state, owner, inputs, papers):
    work = inputs.get("writing_work")
    work = work if isinstance(work, dict) else {}
    scope = work.get("scope")
    whole = scope == "complete_manuscript" or (not scope and inputs.get("complete_manuscript") is True)
    outputs = work.get("requested_outputs")
    control = getattr(state, "science_goal", None)
    mandate = control and control.running and scope in (None, "unknown", "complete_manuscript")
    checks = set()
    if work.get("final_review_scope") == "full" or mandate:
        checks.add("checks_complete")
    if whole and isinstance(outputs, list) and "pdf" in outputs:
        checks.add("rebuild_verified" if "source" in outputs else "pdf_verified")
    if not (review := _current(state, create=bool(checks or (whole and papers)))):
        return
    # Until a manuscript exists, the commission belongs to its author. Once
    # identified, its requirements travel with the paper across revisions.
    deliveries = review.setdefault("deliveries", {})
    # An unscoped legacy edit has no article owner yet. Only the original
    # mandate's own accepted receipt can clear this outstanding request.
    if mandate and papers:
        control.observe(papers, review["goal"])
        if control.delivery:
            _settle(state, control.owner, verified_manuscript=control.delivery["manuscript_id"])
    checks.update(review["pending"].get(owner, {}).get("checks", ()))
    if not papers:
        if checks:
            key = control.owner if mandate and not whole else owner
            _open(state, owner, {"child_run_id": owner}, "全文核验",
                  "未收到整稿核验回执。核对原稿，按完整论文委托继续，保留实际交付要求。",
                  checks=checks, key=key)
        return
    _settle(state, owner, manuscript_received=papers[0]["manuscript"])
    for item in papers:
        pin = item["manuscript"]
        key = pin["artifact_id"]
        required = checks.union(deliveries.get(key, {}).get("checks", ()))
        if required:
            delivery = dict(owner=owner, manuscript=pin, checks=sorted(required))
            deliveries[key] = delivery
            _check_delivery(state, delivery, item)
        elif item.get("checks_complete"):
            _settle(state, key, verified_manuscript=pin)
        elif whole and item.get("stage") == "needs_research":
            _open(state, owner, pin, "全文核验", str(item.get("gaps"))[:450])


def _check_delivery(state, delivery, facts):
    pin = delivery["manuscript"]
    labels = {"checks_complete": "同版全文独审", "pdf_verified": "登记的同版 PDF",
              "rebuild_verified": "从交付源码包独立重编核对 PDF"}
    missing = [check for check in labels if check in delivery["checks"] and not facts.get(check)]
    if missing:
        detail = ("待核验 " + "、".join(labels[k] for k in missing) + "。"
                  + str(facts.get("gaps") or [])[:450])
        _open(state, delivery["owner"], pin, "全文核验", detail,
              checks=delivery["checks"], missing=missing, pdf_diagnosis=facts.get("pdf_diagnosis"))
    else:
        _settle(state, pin["artifact_id"], verified_manuscript=pin)


def _open(state, owner, pin, action, question, *, checks=(), key=None,
          missing=(), pdf_diagnosis=None):
    if not (review := _current(state, create=True)):
        return
    entry = dict(child_run_id=owner, source=pin, action=action, question=question)
    key = key or pin.get("artifact_id", owner)
    existing = review["pending"].get(key, {})
    if checks:
        entry.update(required=True, checks=sorted(checks))
    if missing:
        entry["missing_checks"] = missing
        if {"pdf_verified", "rebuild_verified"}.intersection(missing):
            entry["pdf_diagnosis"] = pdf_diagnosis
    if all(existing.get(name) == value for name, value in entry.items()):
        return
    review["pending"][key] = entry
    state.append_transcript("research_choice_returned", **entry)


def _settle(state, artifact, **basis):
    if (review := _current(state)) and (entry := review["pending"].pop(artifact, None)):
        state.append_transcript("research_choice_addressed", **entry, **basis)


def has_alternative(state, artifact_id):
    """A pending investigation on another opinion can outlive this branch."""
    pending = (_current(state) or {}).get("pending", {})
    return any(key != artifact_id and entry.get("action") in {"investigate", "pivot"}
               and not entry.get("deferred") for key, entry in pending.items())


def note_comparison(state, result, *, launch=None):
    """One verified probe can discharge only the opinion it actually tested."""
    from core.continuous_research import current_replan, enabled, tested_alternative

    if enabled(state) and not launch:
        return False
    if not tested_alternative(state, launch or {}, result):
        return False
    receipt = result["study_comparison_result"]
    source = ((current_replan(state) or {}).get("source") if receipt.get("proposal")
              else receipt["comparison"].get("source"))
    if source and receipt.get("dispatch_id") and (review := _current(state)):
        artifact = source["artifact_id"]
        if source == review["pending"].get(artifact, {}).get("source"):
            _settle(state, artifact, comparison_dispatch=receipt["dispatch_id"])
            if not review["pending"]:
                review.pop("offered", None)
    return True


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
            from core.continuous_research import retire_probe
            retire_probe(state, item["source"])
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


def outstanding_work(state):
    """Describe held checks without forwarding private questions, IDs or author directions."""
    pending = (_current(state) or {}).get("pending", {})
    labels = {"checks_complete": "全文独立审读", "pdf_verified": "PDF 版本核对",
              "rebuild_verified": "用交付源码重编 PDF 的核对"}
    notes = []
    for item in pending.values():
        if item.get("action") != "全文核验":
            notes.append("有一项研究判断仍待确认。")
        elif missing := [k for k in item.get("missing_checks", ()) if k in labels]:
            version = item["source"].get("version")
            label = f"论文第 {version} 版" if str(version).isdigit() else "这版论文"
            notes.append(f"{label}还缺{'、'.join(labels[k] for k in missing)}记录。")
            if item.get("pdf_diagnosis"):
                notes.append(item["pdf_diagnosis"])
        else:
            notes.append("尚未收到这版论文的完整核验记录。")
    return "".join(dict.fromkeys(notes))


def before_finish(state):
    """A new report or a wording change alone cannot reset the one-shot correction."""
    if (not (review := _current(state)) or promised_read_only(state)
            or state.hook_state.get("scheduled_observation") or state.hook_state.get("_unconfirmed_tool_calls")):
        return
    from core.science_evidence import collect_science_evidence

    for key, delivery in review.get("deliveries", {}).items():
        # A reviewer can finish after the author's last save. Recheck the
        # commissioned version itself, never the latest article by recency.
        pin = delivery["manuscript"]
        facts = collect_science_evidence(state, manuscript_id=key, expected=pin)
        if key in review["pending"] and facts.get("manuscript_id") != key:
            # No matching receipt. Preserve the outstanding gaps and any
            # decision to defer them rather than reopening an unknown version.
            continue
        _check_delivery(state, delivery, dict(facts, checks_complete=facts["ready"]))
    if not review["pending"]:
        return
    if review.get("offered") or not (notice := _notice(state)):
        return "incomplete"
    review["offered"] = True
    return notice
