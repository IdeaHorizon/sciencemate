"""Bind research article commissions to the actual Analysis return and its sources.

A completed run is an execution fact. The scientific judgment belongs to the
analyst. The host checks provenance, scope, and whether that judgment is current.
"""
from __future__ import annotations

import json

from core import issue_review, research_claims, research_target
from core.artifact_provenance import true_producer
from core.closure import session_evidence
from core.continuous_research import current_replan, enabled, next_step
from core.pause import active_children
from core.study_feedback import available_goal_digest
from shared.lib.scientific_assessments import pinned_assessment

_REVIEW = "_manuscript_evidence_review"
RESEARCH_FIRST = (
    "先解决会改变结论的缺口。输出超限时拆成单个可检验问题，逐步保存中间结果，"
    "复核收敛性、竞争解释与关键对照。若贡献薄弱或关键前提失效，回查文献，"
    "在委托范围内重新选题、换方法并验证。列为局限、改称初稿或未来工作不能替代取证。"
)
_REVIEW_QUESTION = (
    "对拟写的研究论文，核对原始证据、失败尝试、最强反例及相对最接近工作的实际贡献。"
    "缺关键证据时用 investigate 提出最小判别检验，方向价值不足时用 pivot 提出替代方案。"
    "只有证据足够且值得成文时才在 report_scientific_assessment 记录 manuscript_case"
    "（claim、contribution、critical_tests、remaining_limits），逐项交代仍未完成的 run_id"
    "（resolved_runs，每项附 resolution=replaced 或 irrelevant 及 basis，说明具体替代证据或新主张为什么不依赖它）。"
    "同时提供可复核原始材料 evidence_paths 或 artifact_ids、disposition=retain、"
    "实际 basis 和 direction_choice.action=continue。原始文件超过 16 MiB 时另存可核查的数据片段并标注出处。"
    "勿以计划、总结或写作承诺代替结果。"
)


def _gaps(attempts):
    return [a for a in attempts if a["status"] != "completed"]


def review_assignment(state, inputs):
    attempts = session_evidence(state)
    if not attempts and not enabled(state):
        return inputs, None
    task = str(inputs.get("task") or inputs.get("research_question") or "")
    question = _REVIEW_QUESTION + "\n本会话最近的取证记录仅供查证。\n" + json.dumps(attempts, ensure_ascii=False)
    if enabled(state):
        if objective := research_target.brief(state):
            question += "\n" + objective
        if guidance := research_claims.check(state)[1]:
            question += "\n" + guidance
        if state.hook_state.get("_scoped_evidence_reviews"):
            from core.scoped_review import analysis_context
            question += analysis_context(state)
        resolved, pending = issue_review.coverage(state)
        if resolved or pending:
            question += (
                "\n核对拟写主张依赖的关键问题。通过 issue_reviews 逐项记录实质依据，"
                "原件可直接用 evidence_refs，已关联检验可用 dispatch_id。"
                "仅当新主张不依赖某项时才用 irrelevant 说明理由，原问题仍保留。"
                "未解决时继续研究，不必为成稿勉强给出判断。以下是待核问题与已有意见的引用。\n"
                + json.dumps({"pending": pending, "reports": resolved}, ensure_ascii=False)
            )
    return {**inputs, "task": task + "\n" + question}, attempts


def _has_case(meta, attempts):
    choice = meta.get("direction_choice") or {}
    case = meta.get("manuscript_case")
    if (not isinstance(case, dict) or meta.get("author_declared_provisional")
            or choice.get("action") != "continue" or meta.get("disposition") != "retain"
            or meta.get("declared_basis") not in {"existing_evidence", "supplemented_evidence"}
            or meta.get("project_replan") or meta.get("study_action") not in {None, "continue"}):
        return False
    if not all(isinstance(case.get(k), str) and case[k].strip()
               for k in ("claim", "contribution", "critical_tests", "remaining_limits")):
        return False
    resolved = case.get("resolved_runs", [])
    if not isinstance(resolved, list):
        return False
    covered = {row["run_id"] for row in resolved if isinstance(row, dict)
               and isinstance(row.get("run_id"), str) and row["run_id"]
               and row.get("resolution") in ("replaced", "irrelevant")
               and isinstance(row.get("basis"), str) and row["basis"].strip()}
    return all(gap["run_id"] in covered for gap in _gaps(attempts))


def _current_sources(state, meta):
    from nodes.analysis.tools.scientific_assessment import _evidence

    rows = meta.get("evidence_observations") or []
    if not rows:
        return False
    for row in rows:
        if row.get("status") != "available":
            return False
        if identifier := row.get("artifact_id"):
            actual, = _evidence(state, [], [identifier])
            if not row.get("content_hash") or actual != row:
                return False
        else:
            path = row.get("project_path") or row.get("path")
            actual, = _evidence(state, [path], [])
            if not row.get("bytes") or not row.get("sha256") or actual.get("sha256") != row["sha256"]:
                return False
    return True


def invalidate_review(state):
    """The old direction's case cannot justify drafting a new article."""
    state.hook_state.pop(_REVIEW, None)


def record_review(state, launch, result, goal):
    plan = current_replan(state)
    if plan and plan["step"] in {"literature", "analysis"}:
        return  # Choosing the new design cannot also certify its results.
    attempts = launch.get("manuscript_evidence")
    report = result.get("returned_assessment") or {}
    if attempts is None:
        # A later negative result or replan supersedes the earlier case, even
        # when the analysis was commissioned for a different review purpose.
        if (result.get("project_replan_handoff") or report.get("disposition") in {"revise", "unresolved"}
                or (report.get("direction_choice") or {}).get("action") in {"pivot", "investigate", "stop"}):
            invalidate_review(state)
        return
    invalidate_review(state)
    pin = {k: report.get(k) for k in ("artifact_id", "version", "content_hash")}
    record = pinned_assessment(state, pin)
    if not record or result.get("child_status") != "completed" or result.get("project_replan_handoff"):
        return
    meta = record["metadata"]
    if (true_producer(record)[1] != result.get("child_run_id") or meta.get("parent_run_id") != state.run_id
            or meta.get("parent_dispatch_id") != launch["dispatch_id"]
            or not _has_case(meta, attempts) or not _current_sources(state, meta)):
        return
    review = dict(goal=goal, attempts=attempts, report=pin)
    if enabled(state):
        binding, hold = research_claims.check(state, meta)
        if hold or meta.get("article_hold") or binding != meta.get("question_binding"):
            state.append_transcript("manuscript_waiting_for_questions", detail=hold or "委托中的研究判断已改变")
            return
        proof, problem = research_target.coverage(state, meta)
        if not problem and launch.get("research_target_binding") != research_target.binding(state):
            problem = "委托的核心检验已改变，不能沿用原成文复核。"
        if problem:
            report["article_hold"] = problem
            state.append_transcript("manuscript_waiting_for_target", detail=problem)
            return
        if proof:
            review["research_target"] = proof
        review["questions"] = binding
        pins, pending = issue_review.coverage(state, pin)
        if pending:
            state.append_transcript("manuscript_waiting_for_issues", pending=pending)
            return
        review["issues"] = pins
    if plan and plan["step"] == "test":
        # A fresh verified case can also cover tests performed inline.
        plan["step"] = "review"
    state.hook_state[_REVIEW] = review
    state.append_transcript("research_evidence_reassessed", **review)


def _current_review(state, attempts):
    review = state.hook_state.get(_REVIEW)
    if not review or review["attempts"] != attempts or review["goal"] != available_goal_digest(state):
        return
    record = pinned_assessment(state, review["report"])
    if record and _has_case(record["metadata"], attempts) and _current_sources(state, record["metadata"]):
        if enabled(state):
            binding, hold = research_claims.check(state, record["metadata"])
            if hold or binding != review.get("questions") or binding != record["metadata"].get("question_binding"):
                return
            proof, problem = research_target.coverage(state, record["metadata"])
            if problem or proof != review.get("research_target"):
                return
            pins, pending = issue_review.coverage(state, review["report"])
            if pending or pins != review.get("issues", {}):
                return
        return review["report"]


def unfinished_notice(state):
    attempts = session_evidence(state)
    if (gaps := _gaps(attempts)) and not _current_review(state, attempts):
        return ("上次未完成的取证记录。若继续这项研究，" + RESEARCH_FIRST
                + "\n" + json.dumps(gaps, ensure_ascii=False))


def _author_scope(state, run_id):
    """A revision delta cannot narrow the accepted task of a returning author."""
    from types import SimpleNamespace

    from core.paths import project_run_path
    from nodes.writing.work_owner import effective_scope, load_owner

    root = project_run_path(state, run_id)
    if root:
        child = SimpleNamespace(root=root, run_id=run_id, node_type="writing",
                                project_id=state.project_id, session_id=state.session_id)
        if owner := load_owner(child):
            return effective_scope(child, owner)


def before_manuscript(state, inputs, *, resume_run_id=None, read_only=False):
    work = inputs.get("writing_work") or {}
    scope = work.get("scope") if isinstance(work, dict) else None
    explicit = scope == "complete_manuscript" or inputs.get("complete_manuscript") is True
    if not explicit:
        if not enabled(state):
            return
        if resume_run_id not in (None, "", "fresh"):
            try:
                scope = _author_scope(state, resume_run_id) or scope
            except (OSError, ValueError, KeyError, TypeError):
                return dict(status="error", error_code="writing_scope_unavailable", child_started=False,
                            error="无法核实原作者的任务范围。先核查原写作记录，其他研究可以继续。")
        # Protecting the user's originals still allows a derived article in paper/.
        # reader_edition selects an editor. Only a declared scope prevents an
        # unknown assignment from turning into a full article via begin_manuscript.
        if scope in ("focused_edit", "standalone_document", "read_only") or (
                read_only and scope != "complete_manuscript"):
            return
    busy = [r.node_type for r in active_children(state)
            if r.node_type in {"derivation", "experiment", "observation", "analysis"}]
    attempts = session_evidence(state)
    if not busy and not attempts and not enabled(state):
        return  # editing or producing a standalone paper from user-supplied material
    if busy:
        state.append_transcript("manuscript_waiting_for_evidence", active=busy)
        return dict(status="error", error_code="pending_research_evidence", child_started=False,
                    active=busy, error="关键取证或分析仍在进行。先核查其结果，同时可推进独立研究。")
    if pin := _current_review(state, attempts):
        if state.hook_state.get("_scoped_evidence_reviews"):
            from core.scoped_review import apply_to_article
            if hold := apply_to_article(state, pin, inputs):
                return hold
        if state.hook_state[_REVIEW].get("research_target"):
            # The author must put the actual primary sources before independent review.
            task = str(inputs.get("task") or "")
            guidance = ("核对当前委托及其核心问题。整稿要说明这些问题的检验条件、结果和反例，"
                        "独审需把主张核对到对应的原始确认材料。" + research_target.brief(state))
            if guidance not in task:
                inputs["task"] = task + "\n" + guidance
        refs = inputs.get("scientific_assessment_refs") or []
        if not isinstance(refs, list) and research_target.required(state):
            return dict(status="error", error_code="invalid_assessment_references", child_started=False,
                        error="scientific_assessment_refs 必须是复核原件引用列表。")
        if isinstance(refs, list):
            selected = list(refs)
            for item in (pin, *state.hook_state[_REVIEW].get("issues", {}).values()):
                if item not in selected:
                    selected.append(item)
            inputs["scientific_assessment_refs"] = selected
        return
    gaps = _gaps(attempts)
    pending = issue_review.coverage(state)[1] if enabled(state) else []
    question_advice = ""
    if enabled(state):
        question_advice = research_target.coverage(state)[1] or research_claims.check(state)[1]
    state.append_transcript("manuscript_waiting_for_evidence", gaps=gaps)
    return dict(
        status="error", error_code="unresolved_research_evidence", child_started=False,
        evidence_gaps=gaps, **({"issue_gaps": pending} if pending else {}),
        error="暂缓整稿。缺少针对当前证据的成文复核。" + question_advice
              + ("先处理 issue_gaps 中影响主张的具体问题，保留原件并用 issue_reviews 对应复核。" if pending else "")
              + (next_step(state) or RESEARCH_FIRST)
              + "先采取能改变判断的行动。仅在核心贡献已有实质证据时，携主张、相关工作与原始材料"
                "另派 analysis，传 manuscript_review=true，由它独立判断成文价值。相同依据勿重复申请。",
    )
