"""analysis 节点专属 loop hook —— 运行时细节日志 + JSON 转义修复。"""
from __future__ import annotations

import json
import logging
from typing import Any

from core.llm import LLMMessage, LLMResponse
from core.loop_hooks import HookContext, LoopHook, register_loop_hook
from core import tool_registry
from core.tool_call_recovery import parse_tool_arguments as decode_arguments

from nodes.analysis import assessment_window
from nodes.analysis.json_tool_args import (
    normalize_prereg_metadata,
    parse_tool_arguments,
    sanitize_message_tool_calls,
)

log = logging.getLogger("analysis.runtime_trace")

# hook_state keys
_TOOL_COUNT_KEY = "runtime_trace_tool_count"
_TRUNCATED_TURN_KEY = "last_truncated_turn"
_FREEZE_CAPITAL_FAILS_KEY = "freeze_capital_basis_fail_count"
_CAPITAL_BASIS_NUDGE_KEY = "nudge_capital_basis_format"
_OVERVIEW_AFTER_FREEZE_NUDGE_KEY = "nudge_overview_after_freeze_stall"


def _brief_value(value: Any, *, max_len: int = 120) -> Any:
    """把参数/结果压成适合日志的一行预览。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        text = value.replace("\n", "\\n")
        return text if len(text) <= max_len else text[: max_len - 3] + "..."
    if isinstance(value, dict):
        return {k: _brief_value(v, max_len=max_len) for k, v in list(value.items())[:8]}
    if isinstance(value, list):
        if len(value) <= 5:
            return [_brief_value(v, max_len=max_len) for v in value]
        head = [_brief_value(v, max_len=max_len) for v in value[:3]]
        return head + [f"... +{len(value) - 3} more"]
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= max_len else text[: max_len - 3] + "..."


def _tool_result_status(result: Any) -> str:
    if isinstance(result, dict):
        status = result.get("status")
        if status:
            return str(status)
        if result.get("error"):
            return "error"
        return "ok"
    return type(result).__name__


def _runtime_trace_on_turn_start(ctx: HookContext) -> None:
    max_turns = ctx.harness.max_turns
    turn_limit = "∞" if max_turns <= 0 else str(max_turns)
    log.info(
        "━━━ analysis loop turn %d/%s 开始 (run=%s) ━━━",
        ctx.turn,
        turn_limit,
        ctx.state.run_id,
    )


def _runtime_trace_on_llm_response(ctx: HookContext, response: LLMResponse) -> None:
    if getattr(response, "finish_reason", "") == "length":
        ctx.state.hook_state[_TRUNCATED_TURN_KEY] = ctx.turn
        log.warning(
            "turn %d: LLM 输出被 max_output_tokens 截断；"
            "若正在 save 大 artifact，请改用 stage_analysis_draft + "
            "save_artifact(content_from_file=...)",
            ctx.turn,
        )

    tool_calls = response.tool_calls or []
    if not tool_calls:
        log.info(
            "turn %d: LLM 完成，无 tool call（finish_reason=%s）",
            ctx.turn,
            response.finish_reason,
        )
        preview = (response.content or "").strip().replace("\n", " ")
        if preview:
            log.info("turn %d: 回复预览: %s", ctx.turn, _brief_value(preview, max_len=200))
        return

    names = [tc.get("function", {}).get("name", "?") for tc in tool_calls]
    log.info(
        "turn %d: LLM 请求 %d 个 tool → %s",
        ctx.turn,
        len(tool_calls),
        ", ".join(names),
    )
    for idx, tc in enumerate(tool_calls, start=1):
        fn = tc.get("function", {}) or {}
        name = fn.get("name", "?")
        raw_args = fn.get("arguments")
        try:
            args = decode_arguments(raw_args)
        except ValueError:
            args = {"_raw": raw_args}
        log.info(
            "turn %d:   [%d/%d] 准备调用 %s args=%s",
            ctx.turn,
            idx,
            len(tool_calls),
            name,
            _brief_value(args),
        )


def _runtime_trace_on_turn_end(ctx: HookContext) -> None:
    records = ctx.tool_call_records or []
    if not records:
        return

    total = int(ctx.state.hook_state.get(_TOOL_COUNT_KEY, 0))
    for rec in records:
        total += 1
        name = rec.get("name", "?")
        status = _tool_result_status(rec.get("result"))
        log.info(
            "turn %d: tool #%d 完成 %s → %s result=%s",
            ctx.turn,
            total,
            name,
            status,
            _brief_value(rec.get("result")),
        )
    ctx.state.hook_state[_TOOL_COUNT_KEY] = total


def _runtime_trace_on_end(ctx: HookContext, loop_result: Any) -> None:
    total = int(ctx.state.hook_state.get(_TOOL_COUNT_KEY, 0))
    log.info(
        "━━━ analysis loop 结束: status=%s turns=%d tool_calls=%d run=%s ━━━",
        getattr(loop_result, "status", "?"),
        getattr(loop_result, "turns", ctx.turn),
        total,
        ctx.state.run_id,
    )


async def _auto_validation_on_end(ctx: HookContext, _loop_result: Any) -> None:
    """Observe the delivered state once; neither old success nor failure authorizes it."""
    if ctx.harness.node_type != "analysis":
        return

    # 至少要有一类核心产物，否则空跑无意义
    if not any(ctx.state.list_artifacts(kind, own_only=True)
               for kind in ("pre_registration", "research_plan", "analysis_report")):
        return

    from nodes.analysis.tools.output_validator import _validate_analysis_outputs

    try:
        result = await _validate_analysis_outputs(ctx.state, save_report=True)
    except Exception as exc:
        # An unavailable diagnostic is not a scientific pass or a workflow veto.
        ctx.state.append_transcript(
            "analysis_auto_validation", status="unverified",
            error_type=type(exc).__name__, workflow_blocking=False,
            reason="diagnostic_unavailable",
        )
        log.exception("analysis_auto_validation unavailable (run=%s)", ctx.state.run_id)
        return
    ctx.state.append_transcript(
        "analysis_auto_validation",
        passed=result.get("passed"),
        failed_checks=(result.get("failed_checks") or [])[:20],
        unverified_checks=result.get("unverified_checks") or [],
        artifact_id=result.get("artifact_id"),
        workflow_blocking=False,
        reason="delivered_state_observation",
    )
    log.info(
        "analysis_auto_validation: passed=%s failed=%s (run=%s)",
        result.get("passed"),
        result.get("failed_checks"),
        ctx.state.run_id,
    )


_PROGRESS_ARTIFACT_TYPES = frozenset({
    "pre_registration",
    "research_plan",
    "hypothesis_innovation_report",
    "analysis_research_overview",
    "hypothesis_conclusion_audit",
    "hypothesis_cluster_report",
    "research_state",
})


def _required_outputs(ctx: HookContext) -> list[str]:
    from nodes.analysis.tools.analysis_mode import current_mode

    return ctx.harness.required_outputs_for({"mode": current_mode(ctx.state)})


def _completion_gate_snapshot(ctx: HookContext) -> dict[str, Any]:
    """机械快照：缺哪些 required、validate 是否已过。"""
    required = _required_outputs(ctx)
    produced = {a["type"] for a in ctx.state.list_artifacts()}
    missing = [t for t in required if t not in produced]

    validation_passed = False
    failed_checks: list[str] = []
    existing = ctx.state.list_artifacts("analysis_output_validation")
    if existing:
        rec = ctx.state.read_artifact(existing[-1]["id"]) or {}
        meta = rec.get("metadata") or {}
        validation_passed = meta.get("passed") is True
        raw_failed = meta.get("failed_checks")
        if isinstance(raw_failed, list):
            failed_checks = [str(x) for x in raw_failed if x]

    has_progress = bool(produced & _PROGRESS_ARTIFACT_TYPES)
    return {
        "required": required,
        "missing": missing,
        "validation_passed": validation_passed,
        "failed_checks": failed_checks,
        "has_progress": has_progress,
        "has_validation_report": bool(existing),
    }


def _completion_gate_debt_nudge(ctx: HookContext) -> str | None:
    """Retired: reports and version counters do not authorize progress."""
    return None


def _missing_outputs_nudge_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """Inject system nudges for truncation / capital_basis / overview / completion gate."""
    notes: list[str] = []

    if ctx.state.hook_state.pop(_CAPITAL_BASIS_NUDGE_KEY, None):
        notes.append(
            "[analysis] freeze_artifact 因 metadata.capital_basis 失败。"
            "正确形状（二选一）：\n"
            '  metadata.capital_basis = ["claim_…", …]   # 承重 claim id 列表\n'
            '  metadata.capital_basis = "none_found"     # 检索过但无相关资本\n'
            '禁止 {"item": ["claim_…"]}（tool-call 数组包装会被判「未声明」）。\n'
            "framework 已尝试自动 unwrap；若仍失败请用上述正确形状重 save 后再 freeze。"
            "不要空转多次 save+freeze。"
        )

    if (ctx.state.hook_state.pop(_OVERVIEW_AFTER_FREEZE_NUDGE_KEY, None)
            and "analysis_research_overview" in _required_outputs(ctx)):
        notes.append(
            "[analysis] freeze 已多次卡在 capital_basis，且 analysis_research_overview "
            "仍缺失。请先 "
            "stage_analysis_draft(analysis_research_overview) → "
            "save_artifact(artifact_type='analysis_research_overview', "
            "content_from_file=drafts/analysis_research_overview.md)，"
            "再回头用正确 capital_basis 重试 freeze。overview 是 required_output，"
            "不要把全部轮次耗在 freeze 上。"
        )

    if ctx.state.hook_state.get(_TRUNCATED_TURN_KEY) == ctx.turn - 1:
        required = set(_required_outputs(ctx))
        produced = {a["type"] for a in ctx.state.list_artifacts()}
        missing = required - produced
        if missing:
            notes.append(
                "[analysis] 上一轮 LLM 输出被截断，以下必需产出仍缺失："
                f"{sorted(missing)}。"
                " 需要正式交付计划时请显式保存所采纳的草稿；审计只读取所选内容。"
                " overview 请用 stage_analysis_draft → "
                "save_artifact(content_from_file=<返回的 staged_file>)，"
                " **禁止 content_b64  inline 大正文**。"
            )

    gate_note = _completion_gate_debt_nudge(ctx)
    if gate_note:
        notes.append(gate_note)

    if not notes:
        return None
    return [LLMMessage(role="system", content="\n\n".join(notes))]


def _rewrite_prereg_metadata(state: Any, artifact_id: str, metadata: dict) -> bool:
    """Re-save an unfrozen pre_registration with normalized metadata. Returns True if rewritten."""
    rec = state.read_artifact(artifact_id) or {}
    if not rec or rec.get("type") != "pre_registration":
        return False
    if (rec.get("metadata") or {}).get("frozen"):
        return False
    try:
        state.save_artifact(
            "pre_registration",
            rec.get("name") or artifact_id,
            rec.get("content") or "",
            metadata=metadata,
        )
    except Exception as exc:
        log.warning("rewrite prereg metadata failed for %s: %s", artifact_id, exc)
        return False
    return True


def _latest_prereg_id(state: Any) -> str | None:
    arts = state.list_artifacts("pre_registration") or []
    if not arts:
        return None
    return arts[-1].get("id")


async def _fix_capital_basis_metadata_on_turn_end(ctx: HookContext) -> None:
    """After save/freeze: unwrap {"item":…} capital_basis and optionally retry freeze.

    e2e6: agent repeatedly saved capital_basis as {"item":[claim_ids]}, freeze gate
    treated it as undeclared, burned all turns, never wrote overview.
    """
    records = ctx.tool_call_records or []
    if not records:
        return

    # 1) Normalize metadata on any pre_registration saved this turn.
    for rec in records:
        if rec.get("name") != "save_artifact":
            continue
        result = rec.get("result") or {}
        if not isinstance(result, dict):
            continue
        args = rec.get("args") or {}
        if args.get("artifact_type") and args.get("artifact_type") != "pre_registration":
            continue
        artifact_id = result.get("id") or result.get("artifact_id")
        if not artifact_id and args.get("name"):
            # Fallback: locate by name among prereg artifacts
            for a in ctx.state.list_artifacts("pre_registration") or []:
                if a.get("name") == args.get("name"):
                    artifact_id = a.get("id")
                    break
        if not artifact_id:
            continue
        stored = ctx.state.read_artifact(artifact_id) or {}
        if stored.get("type") != "pre_registration":
            continue
        meta, changed = normalize_prereg_metadata(stored.get("metadata") or {})
        if not changed:
            continue
        if _rewrite_prereg_metadata(ctx.state, artifact_id, meta):
            ctx.state.append_transcript(
                "analysis_capital_basis_normalized",
                artifact_id=artifact_id,
                capital_basis=meta.get("capital_basis"),
            )
            log.info(
                "turn %d: normalized capital_basis on %s → %r",
                ctx.turn,
                artifact_id,
                meta.get("capital_basis"),
            )

    # 2) If freeze failed on capital_basis, fix + retry once.
    freeze_failed_capital = False
    freeze_artifact_id: str | None = None
    for rec in records:
        if rec.get("name") != "freeze_and_register":
            continue
        result = rec.get("result") or {}
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except json.JSONDecodeError:
                result = {"status": "error", "error": result}
        if not isinstance(result, dict):
            continue
        err = str(result.get("error") or "")
        if result.get("status") == "error" and "capital_basis" in err:
            freeze_failed_capital = True
            freeze_artifact_id = (rec.get("args") or {}).get("artifact_id")
            break

    if not freeze_failed_capital:
        return

    fails = int(ctx.state.hook_state.get(_FREEZE_CAPITAL_FAILS_KEY, 0)) + 1
    ctx.state.hook_state[_FREEZE_CAPITAL_FAILS_KEY] = fails
    ctx.state.hook_state[_CAPITAL_BASIS_NUDGE_KEY] = True

    artifact_id = freeze_artifact_id or _latest_prereg_id(ctx.state)
    if artifact_id:
        stored = ctx.state.read_artifact(artifact_id) or {}
        meta, changed = normalize_prereg_metadata(stored.get("metadata") or {})
        if changed:
            _rewrite_prereg_metadata(ctx.state, artifact_id, meta)
        # Retry freeze once per turn after unwrap (only if we now have a list / none_found).
        basis = meta.get("capital_basis")
        can_retry = basis == "none_found" or (
            isinstance(basis, list) and bool(basis)
        )
        if can_retry:
            try:
                new_result = await tool_registry.execute(
                    "freeze_and_register",
                    ctx.state,
                    artifact_id=artifact_id,
                )
            except Exception as exc:
                log.warning("freeze retry after capital_basis fix failed: %s", exc)
                new_result = {"status": "error", "error": str(exc)}
            ctx.state.append_transcript(
                "analysis_freeze_retry_after_capital_basis_fix",
                artifact_id=artifact_id,
                result_status=(
                    new_result.get("status")
                    if isinstance(new_result, dict)
                    else type(new_result).__name__
                ),
                capital_basis=basis,
            )
            log.info(
                "turn %d: freeze retry after capital_basis fix → %s",
                ctx.turn,
                _tool_result_status(new_result),
            )
            if isinstance(new_result, dict) and new_result.get("status") == "success":
                ctx.state.hook_state[_FREEZE_CAPITAL_FAILS_KEY] = 0
                ctx.state.hook_state.pop(_CAPITAL_BASIS_NUDGE_KEY, None)
                return

    # 3) After repeated freeze stalls, nudge overview before burning more turns.
    produced = {a["type"] for a in ctx.state.list_artifacts()}
    if (fails >= 2 and "analysis_research_overview" not in produced
            and "analysis_research_overview" in _required_outputs(ctx)):
        ctx.state.hook_state[_OVERVIEW_AFTER_FREEZE_NUDGE_KEY] = True


def _json_repair_on_turn_start(ctx: HookContext) -> None:
    fixed = sanitize_message_tool_calls(ctx.messages)
    if fixed:
        log.info("turn %d: 修复 %d 条历史 tool-call arguments", ctx.turn, fixed)


async def _json_repair_on_turn_end(ctx: HookContext) -> None:
    sanitize_message_tool_calls(ctx.messages)
    await _fix_capital_basis_metadata_on_turn_end(ctx)
    records = ctx.tool_call_records or []
    if not records:
        return

    assistant = next(
        (m for m in reversed(ctx.messages) if m.role == "assistant" and m.tool_calls),
        None,
    )
    if not assistant or not assistant.tool_calls:
        return

    call_by_id = {tc["id"]: tc for tc in assistant.tool_calls if tc.get("id")}

    for rec in records:
        result = rec.get("result") or {}
        if not (
            rec.get("name") == "save_artifact"
            and isinstance(result, dict)
            and "JSON 解析失败" in str(result.get("error", ""))
        ):
            continue

        tc = next(
            (
                call_by_id[cid]
                for cid, call in call_by_id.items()
                if (call.get("function") or {}).get("name") == "save_artifact"
            ),
            None,
        )
        if tc is None:
            continue

        raw_args = (tc.get("function") or {}).get("arguments")
        args, repaired = parse_tool_arguments(raw_args)
        if not args:
            continue
        if repaired:
            (tc.get("function") or {})["arguments"] = repaired

        try:
            new_result = await tool_registry.execute(
                "save_artifact", ctx.state, **args,
            )
        except Exception as exc:
            log.warning("save_artifact 转义修复后重试失败：%s", exc)
            continue

        rec["args"] = args
        rec["result"] = new_result
        call_id = tc.get("id")
        if call_id:
            for msg in reversed(ctx.messages):
                if msg.role == "tool" and msg.tool_call_id == call_id:
                    msg.content = json.dumps(new_result, ensure_ascii=False, default=str)
                    break

        log.info(
            "turn %d: save_artifact JSON 转义已修复并重试 → %s",
            ctx.turn,
            _tool_result_status(new_result),
        )


register_loop_hook(
    LoopHook(
        name="runtime_trace",
        description="hypothesis 运行时细节日志：turn 序号、LLM 请求的 tool、tool 执行结果。",
        on_turn_start=_runtime_trace_on_turn_start,
        on_llm_response=_runtime_trace_on_llm_response,
        on_turn_end=_runtime_trace_on_turn_end,
        on_end=_runtime_trace_on_end,
    )
)

register_loop_hook(
    LoopHook(
        name="json_tool_args_repair",
        description=(
            "修复 LLM tool-call JSON 中非法转义（如 LaTeX \\|）；"
            "unwrap save_artifact metadata.capital_basis 的 {\"item\":…} 包装并必要时重试 freeze；"
            "必要时重试 save_artifact。"
        ),
        on_turn_start=_json_repair_on_turn_start,
        on_turn_end=_json_repair_on_turn_end,
    )
)

register_loop_hook(
    LoopHook(
        name="artifact_recovery",
        description="Legacy profile entry; durable drafts remain available for explicit submission.",
    )
)

async def _validation_before_finish(ctx) -> list | None:
    """Quality observations are collected on_end, without another model turn."""
    return None


register_loop_hook(
    LoopHook(
        name="analysis_auto_validation",
        description=(
            "Observe this run's submitted analysis once and record any unresolved checks."
        ),
        on_end=_auto_validation_on_end,
    )
)

register_loop_hook(
    LoopHook(
        name="truncation_nudge",
        description=(
            "Recover missing requested outputs after truncation or a failed legacy protocol operation."
        ),
        on_turn_start=_missing_outputs_nudge_on_turn_start,
    )
)


# ── Analysis 轮次 briefing + research_state 收尾闸（v2.1 P3c）───────────────

_ROUND_BRIEFING_KEY = "_analysis_round_briefing_shown"


def _experiment_evidence(state) -> list[str]:
    """experiment 节点交付的产物 —— 有结果才谈得上"后续轮"。

    扫盘而不是问模型"有没有新实验"：模型答不准，而且这是可机械观察的事实。
    走框架的 artifact 归属（owner_node），不自己拼 `<worktree>/experiment/
    artifacts/*.json` —— 产物目录由框架单点决定，自己拼就是第二个真相源。
    """
    from nodes.analysis.tools.analysis_mode import experiment_artifact_ids

    try:
        return sorted(experiment_artifact_ids(state))
    except Exception:
        return []


def _resolve_and_record_mode(ctx) -> dict:
    """Resolve this request from its intent and available work."""
    from nodes.analysis.tools.analysis_mode import MODES, resolve_mode

    state = ctx.state
    cached = state.hook_state.get("_analysis_mode_resolution")
    if isinstance(cached, dict):
        return cached

    resolution = resolve_mode(state, state.hook_state.get("node_inputs"))
    state.hook_state["_analysis_mode_resolution"] = resolution
    # `_request_mode` 是框架读交付契约 / QC 适用性 / 轮次预算的那一个字段
    # （core.executor / core.quality_checks / core.agent_loop 都读它）。
    # 解析结果必须落在它上面，否则四层分流只贯通了 prompt 那一层。
    if resolution["mode"] in MODES:
        state.hook_state["_request_mode"] = resolution["mode"]
    state.append_transcript(
        "analysis_mode_resolved",
        mode=resolution["mode"],
        declared=resolution.get("declared"),
        downgraded=bool(resolution.get("downgraded")),
        reason=resolution.get("reason"),
    )
    return resolution


def _analysis_round_briefing(ctx) -> list | None:
    """Expose existing scientific context once, without manufacturing obligations."""
    if ctx.state.hook_state.get(_ROUND_BRIEFING_KEY):
        return None
    ctx.state.hook_state[_ROUND_BRIEFING_KEY] = True
    from nodes.analysis.tools.research_state import current_state, _meta
    from nodes.analysis.tools.seed_research_plan import plan_seed_messages_for_round
    resolution = _resolve_and_record_mode(ctx)
    meta = _meta(current_state(ctx.state)) or {}
    evidence = _experiment_evidence(ctx.state)
    return [*plan_seed_messages_for_round(ctx, resolution), LLMMessage(role="system", content=(
        f"[analysis context] Existing mode={resolution['mode']}, research_state version={meta.get('version')}, "
        f"verdict={meta.get('verdict')}; available experiment outputs={len(evidence)}. "
        "These are scientific context, not admission requirements. Follow the actual task; "
        "reuse unchanged work, update state for meaningful changes, and deliver findings with "
        "unknowns and failed observations preserved. No score, audit pass or version increase is required to finish."
    ))]


async def _research_state_before_finish(ctx) -> list | None:
    """An unchanged scientific state must not force a fabricated version bump."""
    return None


def _research_state_snapshot_baseline(ctx) -> None:
    """进入本轮时记下版本基线 —— 收尾闸靠它判断"本轮有没有出新版本"。"""
    state = ctx.state
    if "_research_state_baseline_version" in state.hook_state:
        return
    from nodes.analysis.tools.research_state import current_state, _meta
    state.hook_state["_research_state_baseline_version"] = int(
        (_meta(current_state(state)) or {}).get("version") or 0
    )


def _analysis_round_on_turn_start(ctx) -> list | None:
    if (ctx.state.hook_state.get("reader_edit_target") or {}).get("started"):
        return None
    _research_state_snapshot_baseline(ctx)
    return ((_analysis_round_briefing(ctx) or []) + assessment_window.returned_study_context(ctx.state)
            + assessment_window.prior_direction_context(ctx.state)
            + (assessment_window.offer(ctx) or [])) or None


def _return_requested_assessment(ctx):
    state = ctx.state
    if (state.hook_state.get("reader_edit_target") or {}).get("started"):
        return None
    inputs = assessment_window.assignment(state)
    pending = assessment_window.pending_studies(state)
    direction_requested = inputs.get("reconsider_direction") is True
    if not (pending or direction_requested or inputs.get("return_artifact") == "scientific_assessment"):
        return None
    from nodes.analysis.tools.scientific_assessment import current_assessment_record
    record = current_assessment_record(state)
    metadata = (record or {}).get("metadata") or {}
    pending = assessment_window.pending_studies(state, metadata)
    need_direction = direction_requested and not metadata.get("direction_choice") and not assessment_window.unresolved_opinion(metadata)
    if record and not (pending or need_direction):
        return None
    instructions = []
    if pending:
        instructions.append("Interpret your actual returned comparisons together. Attach the applicable "
                            "study_dispatch_ids: " + ", ".join(pending) + ". A partial or failed study can leave the question open.")
    if need_direction:
        instructions.append("The caller requested a decision about the research direction. Include direction_choice: "
                            "compare the current path with a genuinely different scientific question, strategy or stopping, "
                            "using the finding and what each route could teach within the authorized scope.")
    if not instructions:
        instructions.append("Writing requested the actual adjudication and the supporting evidence.")
    instructions.append("Use report_scientific_assessment to return the answer from existing work and its limits.")
    return [LLMMessage(role="system", content=" ".join(instructions))]


register_loop_hook(
    LoopHook(
        name="analysis_round_state",
        description=(
            "开局注入轮次 briefing（第几轮 / 上一版 verdict / 未裁决假说 / "
            "experiment 新产物），提供现有研究状态；未变化时不强迫增加版本。"
        ),
        on_turn_start=_analysis_round_on_turn_start,
        on_turn_end=assessment_window.observe,
        on_before_finish=_return_requested_assessment,
    )
)
