"""Persist a reviewer's actual draft at loop end, without a finish veto.

A partial review retains the reviewer's own verdict, if any, and explicitly
records missing work. The framework never invents an approval or a finding.
"""
from __future__ import annotations

import json

from core.llm import LLMMessage, framework_notice
from core.loop_hooks import LoopHook, register_loop_hook

from .evidence import review_evidence
from .tools.critique_builder import _DRAFT_KEY, _summarize


# 剩多少轮开始催 finalize。与 hypothesis 的欠账提醒同口径：
# max(3, 上限的 1/5) —— 上限小的时候至少留 3 轮，大的时候按比例。
def _nudge_threshold(max_turns: int) -> int:
    return max(3, max_turns // 5)


def _draft(state) -> dict:
    d = state.hook_state.get(_DRAFT_KEY)
    return d if isinstance(d, dict) else {}


def _draft_has_material(d: dict) -> bool:
    """草稿里有没有值得抢救的东西。"""
    return bool(
        d.get("verdict")
        or d.get("summary")
        or (d.get("concerns") or [])
        or (d.get("strengths") or [])
        or (d.get("question_findings") or [])
        or d.get("final_claim_checks") or d.get("revision_assessments")
        or (d.get("recommended_action") or {}).get("action")
        or d.get("per_dimension_scores")
    )


def _critique_landed(state) -> bool:
    """本 run 是否已经产出 review_critique（own_only：只认自己产的）。"""
    try:
        return any(a.get("type") == "review_critique"
                   for a in state.list_artifacts(own_only=True))
    except Exception:
        return False


def _finalize_call_hint(d: dict) -> str:
    return ("可用一次submit_scientific_review(review={summary: 已形成的科学意见, ...})保存已有观察。"
            "实际concerns、核查、旧异议重审和未核查范围可一并提交；不需要逐字段登记或补评分。"
            "兼容草稿由原生结束钩子保存，不为落盘捏造判断或重新派发整份审读。")


def _complete_actual_opinion(ctx):
    """Return a durably saved one-call opinion, not another natural-stop turn."""
    from core import cancellation
    from core.conversation_store import unresolved_tool_calls, tool_result_is_unconfirmed
    if ctx.state.node_type != "_reviewer" or unresolved_tool_calls(ctx.messages):
        return None
    if any(tool_result_is_unconfirmed(row.get("result")) or (row.get("result") or {}).get("status") in {"pause", "cancelled"}
           for row in ctx.tool_call_records if isinstance(row.get("result"), dict)):
        return None
    for row in ctx.tool_call_records:
        result = row.get("result") or {}
        if row.get("name") != "submit_scientific_review" or result.get("status") != "success":
            continue
        identifier = result.get("artifact_id") or (result.get("artifact") or {}).get("id")
        record = ctx.state.read_artifact(identifier) if identifier else None
        from core.artifact_provenance import true_producer
        if not record or true_producer(record) != (ctx.state.node_type, ctx.state.run_id):
            continue
        cancellation.check("reviewer.saved_opinion")
        from core.task_outcome import record_task_outcome, task_outcome
        if (task_outcome(ctx.state) or {}).get("reported_by") == "reviewer_before_revision":
            record_task_outcome(ctx.state, "success", detail="The reviewer has now submitted the independent opinion.",
                                reported_by="reviewer_critique_lands")
        ctx.state.hook_state["_loop_terminal"] = {"status": "completed", "requested_by": "reviewer_critique_lands",
            "reason": "The actual one-call opinion and its provider result are saved; optional fields require no repair loop.",
            "final_text": f"Independent review saved as {identifier}. Its actual findings and unchecked scope remain in that opinion; this is not scientific approval."}
        return None
    from .deadline import observe_calculations
    observe_calculations(ctx)
    from .before_revision import after_evidence
    notice = after_evidence(ctx)
    if notice or ctx.state.hook_state.get("_loop_terminal"):
        return notice
    from .comparisons import after_calculation
    return _finalize_budget_nudge(ctx) or after_calculation(ctx)


def _observe_unsaved_opinion_response(ctx, response):
    state = ctx.state
    if (state.hook_state.get("node_inputs") or {}).get("source_node_type") != "writing":
        return
    if (state.hook_state.get("_finish_gate_used") and response.finish_reason == "stop"
            and response.reasoning_content and not response.tool_calls and not (response.content or "").strip()):
        state.hook_state["review_missing_submission_response"] = True
    else:
        state.hook_state.pop("review_missing_submission_response", None)


def _recover_unsaved_opinion(ctx):
    from .deadline import before_turn
    notice = before_turn(ctx)
    if notice:
        return notice
    if not ctx.state.hook_state.get("review_missing_submission_response") or _critique_landed(ctx.state):
        return None
    return [framework_notice(
        "The previous response contained no public opinion or tool call. Only the actual submitted text "
        "reaches the author. Use a small submit_scientific_review call now: in summary give the main "
        "finding, its source location, and the consequence. When research judgment is needed, include "
        "the concrete disputed claim in concerns. Other annotations can be omitted; preserve unchecked scope.")]


def _missing_actual_opinion(ctx):
    state = ctx.state
    if state.node_type != "_reviewer":
        return None
    inputs = state.hook_state.get("node_inputs") or {}
    if inputs.get("source_node_type") == "writing":
        from .tools.submit_review import _subject_id
        if _submitted_for_manuscript(state, _subject_id(state)):
            return None
    elif _critique_landed(state) or _draft_has_material(_draft(state)):
        return None
    ctx.state.append_transcript("review_opinion_not_saved", turn=ctx.turn)
    return [framework_notice("This review task has no saved opinion. A promise such as 'submitting the review' is not its output. Save your actual reasoning and findings now with submit_scientific_review(review={summary: ...}); disclose what was not checked. Do not restart reading or invent findings, verdicts or optional fields to fill a form.")]


def _submitted_for_manuscript(state, subject_id: str | None) -> bool:
    from core.review_revision import native_critique

    for row in state.list_artifacts("review_critique", own_only=True):
        try:
            _, opinion = native_critique(state, row["id"])
        except ValueError:
            continue  # An unfinished draft can still supply observations to the author.
        if not subject_id or opinion["review_subject"]["artifact_id"] == subject_id:
            return True
    return False


# ── 第 1 层：还来得及的时候就说 ────────────────────────────────────────────
def _finalize_budget_nudge(ctx) -> list | None:
    """轮次快用完 + 还没落盘 → 把 finalize 摆到面前。

    没轮数的时候再拦也拦不住什么（hypothesis 那条教训的原话）。真正能省下
    "又一个一小时"的只有这一层：趁还有 3-8 轮，让它把已有判断先落地。
    """
    state = ctx.state
    if _critique_landed(state):
        return None
    max_turns = getattr(ctx.harness, "max_turns", 0) or 0
    if max_turns <= 0:
        # yaml 写 0（开发模式）时框架另有默认上限，这里读不到 → 不催，
        # 由第 2、3 层兜。不猜一个上限出来。
        return None
    remaining = max_turns - ctx.turn
    if remaining > _nudge_threshold(max_turns):
        return None
    if state.hook_state.get("_critique_budget_nudged"):
        return None       # 只催一次，不跟模型拉锯

    d = _draft(state)
    state.hook_state["_critique_budget_nudged"] = True
    state.append_transcript(
        "review_critique_budget_nudge", turn=ctx.turn, remaining=remaining,
        draft_has_material=_draft_has_material(d),
    )
    body = (
        f"⏳ **本轮只剩约 {remaining} 轮**，而 `review_critique` 还没落盘。\n\n"
        "审查做到什么程度就落什么程度 —— 一份说明"
        "「审到哪、还缺什么」的 critique，远好过打满轮次一个产物都没有"
        "。未完成范围如实保留，不因此要求重新派发整份审读。\n\n"
        + _finalize_call_hint(d)
        + "\n\n落盘后若仍有实质新发现，可提交修订意见；不要为填可选字段反复续写。"
    )
    return [LLMMessage(role="user", content=body)]


# ── 第 3 层：两条出口都会跑的兜底 ──────────────────────────────────────────
def _interrupted_check(ctx, result):
    """Keep an actual run receipt separate from the reviewer's own scientific opinion."""
    if getattr(result, "terminal_cause", None) != "progress_circuit_break":
        return None
    fact = ctx.state.hook_state.get("interrupted_calculation_receipt") or {}
    if fact.get("turn") != getattr(result, "turns", None) or not fact.get("result_ref"):
        return None
    from core.context_view import get
    try:
        record = get(ctx.state).read_result(fact["result_ref"], limit=16000)
        if (record["tool_call_id"], record["turn"], record["tool_name"]) != (fact["tool_call_id"], fact["turn"], fact["tool"]):
            return None
        if not record["truncated"]:
            payload = json.loads(record["content"])
            if not isinstance(payload, dict) or payload.get("status") != "success" or payload.get("returncode") != 0:
                return None
            fact = {**fact, "stdout_excerpt": str(payload.get("stdout_tail") or "")[:1000]}
    except (OSError, ValueError, KeyError):
        return None
    inputs = ctx.state.hook_state.get("node_inputs") or {}
    return {"calculation": fact, "reviewer_run_id": ctx.state.run_id,
            "assigned_question_excerpt": str(inputs.get("task") or inputs.get("focus") or "")[:1200],
            "scope": "Observed console output from a completed calculation. The reviewer stopped before "
                     "returning a judgment on its implications for the assigned question. The result alone "
                     "does not establish the input provenance, method validity or coverage of the paper."}


def _land_partial_critique(ctx, _result, *, deadline_work=None) -> None:
    """loop 结束时还没落盘 → 框架把草稿落成**证据**。

    落的不是判决：模型没 set_verdict 就写 null，绝不替它填一个。
    """
    state = ctx.state
    d = _draft(state)
    if deadline_work is not None:
        # A previously completed opinion settles this run. A partial is not a verdict.
        from .deadline import submitted
        if submitted(state, deadline_work["subject"]):
            return
        draft_subject = d.get("_revision_subject_id") or state.hook_state.get("_question_review_subject_id")
        pin = deadline_work["subject"]
        head = state.read_artifact(pin["artifact_id"]) or {}
        if (not deadline_work["draft_changed"] or (draft_subject and draft_subject != pin["artifact_id"]) or
                (head.get("version"), head.get("content_hash")) != (pin["version"], pin["content_hash"])):
            d = {}
    interrupted = _interrupted_check(ctx, _result)
    checks_at_cutoff = (deadline_work or {}).get("calculations", [])
    inputs = state.hook_state.get("node_inputs") or {}
    pin = (deadline_work or {}).get("subject") or inputs.get("review_subject") or inputs.get("project_review_assignment")
    published = []
    if isinstance(pin, dict) and pin.get("artifact_id"):
        from core.review_findings import receive
        published = receive(state, state.run_id, pin["artifact_id"], review_subject=pin)
    if not _draft_has_material(d) and not interrupted and not checks_at_cutoff and not published:
        return
    manuscript = inputs.get("source_node_type") == "writing"
    if deadline_work is None and _critique_landed(state) and not d.get("question_findings"):
        from .tools.submit_review import _subject_id
        if not manuscript or _submitted_for_manuscript(state, _subject_id(state)):
            return

    verdict = d.get("verdict")           # 有就是模型自己下的，没有就是 None
    rec = d.get("recommended_action") or {}
    missing = _summarize(d)["unrecorded_optional_fields"]
    incomplete = {
        "reason": "reviewer run 结束时 critique 未 finalize（轮次耗尽或提前收手）",
        "unrecorded_optional_fields": missing,
        "turns_used": ctx.turn,
        "landed_by": "framework",
        "verdict_is_reviewer_own": bool(verdict),
    }
    content_obj = {
        "verdict": verdict,
        "confidence": d.get("confidence"),
        "summary": d.get("summary", ""),
        "concerns": d.get("concerns") or [],
        "strengths": d.get("strengths") or [],
        "question_findings": d.get("question_findings") or [],
        "recommended_action": rec or None,
        "review_incomplete": incomplete,
        "_composed_by": "reviewer_critique_lands_hook",
    }
    if interrupted:
        incomplete["reason"] = "The progress circuit stopped repeated calculations before the reviewer submitted a conclusion."
        content_obj["interrupted_check"] = interrupted
        checks = d.get("unverified_checks") or []
        content_obj["unverified_checks"] = [*checks] if isinstance(checks, list) else [str(checks)]
        content_obj["unverified_checks"].append(
            "No independent conclusion was returned for the recorded calculation and assigned question."
        )
    for key in ("final_claim_checks", "revision_assessments"):
        if d.get(key):
            content_obj[key] = d[key]
    subject_id = d.get("_revision_subject_id") or state.hook_state.get("_question_review_subject_id")
    if deadline_work is not None:
        incomplete["reason"] = "The shared task deadline was reached before a complete independent opinion was submitted."
        if verdict or rec or d.get("confidence") is not None:
            content_obj["unsubmitted_reviewer_position"] = {
                key: content_obj[key] for key in ("verdict", "recommended_action", "confidence")}
            content_obj.update(verdict=None, recommended_action=None, confidence=None)
            verdict, rec = None, {}
        content_obj["review_subject"] = deadline_work["subject"]
        content_obj["assigned_scope"] = str((state.hook_state.get("node_inputs") or {}).get("task") or
                                             (state.hook_state.get("node_inputs") or {}).get("focus") or "")[:1200]
        if checks_at_cutoff:
            content_obj["completed_calculations"] = checks_at_cutoff
            content_obj["unverified_checks"] = [
                *(d.get("unverified_checks") or []),
                "The saved console results do not establish an independent conclusion or its coverage."]
    elif subject_id:
        subject = state.read_artifact(subject_id) or {}
        content_obj["review_subject"] = {
            "artifact_id": subject_id, "version": subject.get("version"),
            "content_hash": subject.get("content_hash"),
        }
    if published:
        # An interim observation has its own signed subject and evidence. Keep
        # it usable even when the reviewer never submitted an overall judgment.
        content_obj["published_findings"] = published
        if deadline_work is None:
            content_obj["review_subject"] = {key: pin[key] for key in ("artifact_id", "version", "content_hash")}
    if interrupted:
        assigned = (state.hook_state.get("node_inputs") or {}).get("project_review_assignment")
        if isinstance(assigned, dict):
            # Keep the version actually assigned, even if the project has since changed.
            content_obj["assigned_record"] = {key: assigned.get(key) for key in ("artifact_id", "version", "content_hash")}
    if d.get("per_dimension_scores"):
        content_obj["per_dimension_scores"] = d["per_dimension_scores"]
    if manuscript or deadline_work is not None or published:
        for row in state.list_artifacts("review_critique", own_only=True):
            if row.get("name") == f"partial_critique_{state.run_id}":
                try:
                    prior = json.loads((state.read_artifact(row["id"]) or {}).get("content") or "")
                except (ValueError, TypeError):
                    continue
                if isinstance(prior, dict) and all(prior.get(k) == content_obj.get(k)
                       for k in prior.keys() | content_obj.keys() if k != "review_incomplete"):
                    return

    concerns = content_obj["concerns"]
    metadata = {
        "verdict": verdict,
        "confidence": content_obj["confidence"],
        "n_concerns": len(concerns),
        "n_critical_concerns": sum(1 for c in concerns
                                   if c.get("severity") == "critical"),
        "recommended_action": rec.get("action"),
        "recommended_target_node": rec.get("target_node"),
        # 机械读取者（decision_package 的 metadata 回退）必须一眼看见这是残件，
        # 否则它会把一份截断的审查当成一次正常审查用。
        "review_incomplete": True,
    }
    if content_obj.get("review_subject"):
        metadata["review_subject"] = content_obj["review_subject"]
    if d.get("question_findings"):
        metadata["question_review_scope"] = d["question_findings"][0]["scope"]
    try:
        from core.artifact_capabilities import save_typed_artifact

        saved = save_typed_artifact(
            state,
            artifact_type="review_critique",
            name=f"partial_critique_{state.run_id}",
            content=json.dumps(content_obj, ensure_ascii=False, indent=2),
            metadata=metadata,
        )
    except Exception:
        # 兜底层自己不能成为新的失败源 —— 落不下就算了，行为退回改动前。
        return
    state.append_transcript(
        "review_critique_landed_partial",
        artifact_id=saved["id"],
        turns_used=ctx.turn,
        has_reviewer_verdict=bool(verdict),
        n_concerns=len(concerns),
    )


def land_at_deadline(state, harness, messages, result):
    from core.loop_hooks import HookContext
    from .deadline import closeout_observations

    work = closeout_observations(state)
    if work:
        _land_partial_critique(HookContext(harness, state, messages, result.turns), result, deadline_work=work)


def _finish_review(ctx, result):
    from .before_revision import assignment
    scoped = ctx.state.hook_state.get("_scoped_review_returned")
    if scoped and scoped == assignment(ctx.state):
        return
    if getattr(result, "terminal_cause", None) == "research_deadline":
        land_at_deadline(ctx.state, ctx.harness, ctx.messages, result)
        return
    _land_partial_critique(ctx, result)
    inputs = ctx.state.hook_state.get("node_inputs") or {}
    if getattr(result, "status", None) != "completed" or inputs.get("source_node_type") != "writing":
        return
    from core.task_outcome import record_task_outcome, task_outcome
    from .tools.submit_review import _subject_id

    previous = task_outcome(ctx.state) or {}
    owner = "reviewer_critique_lands"
    if previous.get("outcome") in {"failed", "blocked", "cancelled"}:
        return
    if _submitted_for_manuscript(ctx.state, _subject_id(ctx.state)):
        if previous.get("outcome") == "partial" and previous.get("reported_by") == owner:
            record_task_outcome(ctx.state, "success", detail="The assigned opinion was submitted on resume.", reported_by=owner)
    elif previous.get("outcome") != "partial":
        record_task_outcome(ctx.state, "partial", detail="The reviewer ended without submitting an opinion on this manuscript. Any saved observations remain available.", reported_by=owner)


def _reviewer_orientation(ctx):
    """Open a full article at its frozen text. Never log this as a completed check."""
    state = ctx.state
    inputs = state.hook_state.get("node_inputs") or {}
    if ctx.turn != 1 or inputs.get("source_node_type") != "writing" or not inputs.get("artifact_id"):
        return None
    key = [inputs["artifact_id"], inputs.get("subject_version")]
    if state.hook_state.get("_review_reader_subject") == key:
        return None
    from nodes.writing.tools.w_argument_context import argument_revision, frozen_review_subject

    try:
        record, path, raw, _ = frozen_review_subject(state)
    except (ValueError, OSError):
        # Do not substitute a live manuscript for an unavailable assignment.
        return None
    request = (record.get("metadata") or {}).get("review_request") or {}
    if request.get("kind") != "full":
        return None

    from core.secrets import redact
    from shared.lib.external_content import render_frame

    body = record["content"]
    revision = argument_revision([(path, body, raw)])
    window = int(getattr(ctx.harness, "max_context_tokens", 120000) or 120000)
    page = body[:min(24000, max(1000, window // 5))]
    more = len(page) < len(body)
    cursor = (f'Continue with read_argument_context(offset={len(page)}, expected_revision="{revision}"). '
              if more else "")
    from .comparisons import opening
    context, counts = opening(body, window)
    notice = framework_notice(
        "Read this frozen manuscript as a peer encountering it for the first time. "
        + cursor +
        "What would the reader conclude from the title and abstract? Reconstruct the comparison "
        "from the method, table headings and original evidence, including which operation came first "
        "and which direction a difference favors. If these readings diverge, locate the passages and "
        "explain what inference changes. Do not use the project history to supply a missing premise. "
        "This view supplies text only. Verify the underlying evidence and page layout separately.\n"
        + render_frame(redact(page), via="resources", source="assigned manuscript") + context)
    state.hook_state["_review_comparison_revision"] = revision if counts else None
    state.hook_state["_review_reader_subject"] = key
    state.append_transcript("review_reader_context", artifact_id=record["id"], version=record["version"],
                            revision=revision, source_chars=len(page), total_chars=len(body),
                            next_offset=len(page) if more else None, **counts)
    from core.coordinator_update import full_review_started
    full_review_started(state)
    return [notice]


register_loop_hook(LoopHook(
    name="review_evidence",
    description="Surface the assigned comparison observations, table openings and coverage gaps.",
    on_turn_start=review_evidence, context_slot="review_evidence",
))


register_loop_hook(LoopHook(
    name="reviewer_orientation",
    description="Open full Writing reviews on the assigned text before project orientation.",
    on_turn_start=_reviewer_orientation, emits=("review_reader_context",),
))


register_loop_hook(
    LoopHook(
        name="reviewer_critique_lands",
        description=(
            "reviewer 的审查结论必须留下来：轮次将尽时催 finalize、"
            "loop 结束仍未落盘则由框架把草稿落成证据（绝不代填 verdict）。"
        ),
        on_turn_start=_recover_unsaved_opinion,
        on_llm_response=_observe_unsaved_opinion_response,
        context_slot="review_unsaved_opinion",
        on_turn_end=_complete_actual_opinion,
        on_before_finish=_missing_actual_opinion,
        on_end=_finish_review,
        emits=(
            "review_calculation_context",
            "review_critique_budget_nudge",
            "review_critique_landed_partial",
        ),
    )
)
