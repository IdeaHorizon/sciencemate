"""Request-scoped context measurements and transactional working-set compaction.

The append-only history is evidence. The messages submitted to a model are a
bounded projection of that history. A model-generated summary is one possible
projection, never the authority deciding whether the request fits.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, replace

from .llm import (
    framework_notice,
    framework_notice_body,
    is_framework_notice,
    is_primary_input,
    normalize_request_messages,
)
from .tool_call_recovery import parse_tool_arguments


@dataclass(frozen=True)
class RequestContext:
    message_tokens: int
    schema_tokens: int
    predicted_tokens: int
    budget_tokens: int
    calibration: float
    configured_window: int
    budget_window: int
    provider_window: int | None
    output_tokens: int
    message_breakdown: tuple[tuple[str, int], ...]

    @classmethod
    def measure(cls, harness, state, messages, *, output_tokens, usage=None):
        from . import summarizer as sm

        usage = usage or sm.MessageUsage().include(messages)
        estimate = usage.total
        schemas = sm._state_int(state, sm._TOOL_SCHEMA_TOKENS_KEY)
        samples = (state.hook_state.get("_ctx_prompt_samples") or []) if state else []
        point = sorted(samples)[len(samples) // 2] if samples else 1.0
        return cls(
            estimate,
            schemas,
            int((estimate + schemas) * point),
            sm.effective_prompt_tokens(estimate, state),
            sm.effective_calibration(state),
            sm.configured_context_window(harness, state),
            sm.effective_context_window(harness, state),
            sm._state_int(state, sm.PROVIDER_HARD_CAP_KEY) or None,
            int(output_tokens),
            tuple(usage.buckets.items()),
        )

    @property
    def local_tokens(self):
        return self.message_tokens + self.schema_tokens

    def report(self):
        return {
            "predicted_tokens": self.predicted_tokens,
            "budget_tokens": self.budget_tokens,
            "budget_window": self.budget_window,
            "provider_window": self.provider_window,
            "reserved_output_tokens": self.output_tokens,
            "measurement": "request",
        }


@dataclass(frozen=True)
class CompactionResult:
    strategy: str
    status: str
    tokens_before: int
    tokens_after: int
    target_tokens: int
    reason: str | None = None
    history_ref: str | None = None

    @property
    def target_met(self):
        return self.tokens_after <= self.target_tokens


@dataclass(frozen=True)
class InputBudget:
    tokens: int
    margin: int
    constraint: str

    @classmethod
    def measure(cls, harness, state, output_tokens=None):
        from . import summarizer as sm

        hard = sm.hard_cap_window(harness, state)
        effective = sm.effective_context_window(harness, state)
        output = (
            getattr(harness, "max_output_tokens", 0) if output_tokens is None else output_tokens
        )
        margin = sm.presend_margin(hard)
        # A degradation observation already measures prompt alone. Never
        # subtract the reply from that prompt-only observation a second time.
        threshold = int(effective * sm.compression_ratio(harness.summarizer))
        safe = max(0, hard - int(output or 0) - margin)
        if safe < threshold:
            return cls(safe, margin, "reply_reserve")
        if effective < hard:
            return cls(threshold, margin, "observed_prompt")
        if hard < sm.configured_context_window(harness, state):
            return cls(threshold, margin, "provider_limit")
        return cls(threshold, margin, "configured_ratio")


def target_tokens(harness, state, output_tokens=None):
    """Raw message allowance after schemas, response reserve and safety margin."""
    from . import summarizer as sm

    budget = InputBudget.measure(harness, state, output_tokens)
    return max(
        0,
        int(budget.tokens / sm.effective_calibration(state))
        - sm._state_int(state, sm._TOOL_SCHEMA_TOKENS_KEY),
    )


def projection_signature(messages, target):
    from .conversation_store import msg_to_jsonable

    raw = json.dumps(
        [target, [msg_to_jsonable(m) for m in messages]], sort_keys=True, ensure_ascii=False
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _slot(message):
    if not is_framework_notice(message):
        return None
    slot = message.context_slot
    if slot and slot.startswith("writing-work:"):
        return ":".join(slot.split(":")[:2])
    if not slot and framework_notice_body(message).startswith(("⚠️ 你已经连续", "📊 事实：你已经")):
        return "progress_warning"
    return slot


def _project_duplicate_work_receipts(messages, *, before=None):
    """Show a previous delegation's exact work-note/registration payload once.

    The original typed arguments remain verbatim beside the confirmation. Only
    framework fields with a known echo contract qualify. Keep observed results,
    all receipt metadata, errors and pending calls intact. For compaction
    the current delegation is protected. A disposable view supplies its own
    recent-exchange boundary.
    """
    from .conversation_store import tool_result_is_unconfirmed

    boundary = before
    if boundary is None:
        boundary = next(
            (i for i in range(len(messages) - 1, -1, -1)
             if messages[i].origin == "delegation" and is_primary_input(messages[i])), 0,
        )
    candidate = list(messages)
    changed = False
    fields = {"write_scratchpad": ("board", "content"),
              "report_scientific_assessment": ("direction_choice", "direction_choice")}
    for i in range(1, boundary):
        call, receipt = messages[i - 1:i + 1]
        if (call.role != "assistant" or is_primary_input(call) or len(call.tool_calls or []) != 1 or
                receipt.role != "tool" or is_primary_input(receipt) or receipt.name not in fields):
            continue
        tool = call.tool_calls[0]
        function = tool.get("function") or {}
        if (not tool.get("id") or tool["id"] != receipt.tool_call_id
                or function.get("name") != receipt.name):
            continue
        try:
            result = json.loads(receipt.content)
            arguments = parse_tool_arguments(function["arguments"])
        except (KeyError, TypeError, ValueError):
            continue
        if (not isinstance(result, dict) or result.get("status") != "success"
                or tool_result_is_unconfirmed(result) or result.get("do_not_resubmit")):
            continue
        result_key, argument_key = fields[receipt.name]
        original = arguments.get(argument_key)
        # The scratchpad writer strips edge whitespace. The scientific decision
        # registration returns a JSON object. Match exact JSON types and values.
        if receipt.name == "write_scratchpad" and isinstance(original, str):
            original = original.strip()
            source = f"{argument_key}.strip()"
        elif receipt.name == "report_scientific_assessment" and isinstance(original, dict):
            source = argument_key
        else:
            continue
        exact = json.dumps(original, ensure_ascii=False, sort_keys=True)
        pointer = {"exact_copy_of_preceding_call_argument": source}
        if len(exact) <= len(json.dumps(pointer)) or exact != json.dumps(result.get(result_key), ensure_ascii=False, sort_keys=True):
            continue
        result[result_key] = pointer
        updated = replace(receipt, content=json.dumps(result, ensure_ascii=False))
        if before is not None:
            from .summarizer import estimate_tokens
            if estimate_tokens([updated]) >= estimate_tokens([receipt]):
                continue
        candidate[i] = updated
        changed = True
    return candidate if changed else None


def project_long_request(harness, state, messages, *, output_tokens, usage=None):
    """Remove exact echoes early only in a disposable, replayable request.

    Keep the configured recent exchanges (at least three) unchanged. No
    summary call, mutation of canonical receipts, or new archival dependency.
    """
    from .summarizer import estimate_tokens

    config = harness.summarizer
    if not config.enabled or config.trigger_type != "token_threshold":
        return messages
    if not any(m.role == "tool" and m.name in {"write_scratchpad", "report_scientific_assessment"}
               for m in messages):
        return messages
    threshold = min(65536, target_tokens(harness, state, output_tokens) // 2)
    if (usage.total if usage is not None else estimate_tokens(messages)) < threshold:
        return messages
    keep = max(3, config.keep_last_n_turns)
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == "assistant":
            keep -= 1
            if not keep:
                return _project_duplicate_work_receipts(messages, before=i) or messages
    return messages


def _working_projection(messages, reference):
    """Retire superseded framework state and retain the last completed tool exchange.

    Keep data at tool authority, including the call arguments and failure status.
    Unconfirmed calls and all caller inputs remain exact in their original order.
    """
    from .context_view import RESULT_SLOT, _compactor_for
    from .manual_receipts import excerpt_source

    latest = {}
    for i, m in enumerate(messages):
        slot = _slot(m)
        if slot:
            latest[slot] = i
    working = [m for i, m in enumerate(messages) if not _slot(m) or latest[_slot(m)] == i]
    start = next((i for i in range(len(working) - 1, -1, -1) if working[i].role == "assistant"), None)
    if start is None or not working[start].tool_calls:
        return working, []
    end = start + 1
    while end < len(working) and working[end].role == "tool":
        end += 1
    results = working[start + 1:end]
    ids = [c.get("id") for c in working[start].tool_calls]
    if (not all(ids) or len(results) != len(ids) or set(ids) != {m.tool_call_id for m in results}
            or any(is_primary_input(m) for m in working[start:end])):
        return working, []
    for i in range(start + 1, end):
        message = working[i]
        raw = message.content
        if not isinstance(raw, str) or len(raw) <= 4500 or not reference:
            continue
        # A typed receipt page already has a bounded representation. A second
        # text slice would corrupt its rows, decision objects and continuation.
        if (message.context_slot or "").startswith(RESULT_SLOT):
            continue
        raw = excerpt_source(message.name, raw)
        compactor = _compactor_for((message.name or "") + "|{}")
        try:
            brief = compactor(raw) if compactor else None
        except (TypeError, ValueError, KeyError, AttributeError):
            brief = None
        if not isinstance(brief, str) or not brief or len(brief) >= len(raw):
            brief = raw[:2700] + "\n[…]\n" + raw[-1200:]
        working[i] = replace(message, content=brief[:12000] +
                f"\n[Excerpt of completed tool result {message.tool_call_id}; exact exchange: {reference}]")
    return working, working[start:end]


def _current_snapshots(messages):
    """Keep named state and recognize pre-slot ledgers without editing history."""
    from . import summarizer as sm

    snapshots = {}
    for message in messages:
        if not is_framework_notice(message):
            continue
        slot = _slot(message)
        if slot and slot not in {"context_history", "memory_manual"}:
            snapshots[slot] = message
        elif (sm._is_compression_notice(message)
              and sm._COMPRESSION_SUMMARY_HEADER in (message.content or "")):
            snapshots[sm.CONTINUATION_SLOT] = replace(message, context_slot=sm.CONTINUATION_SLOT)
    return snapshots


def _archive_projection(ctx, reference=None, target=None, *, retain_exchange=True):
    """Use the largest recent working set that meets the budget.

    Recency and verbatim preferences are useful defaults, not unlimited memory
    exemptions. Caller authority, current named state and unconfirmed effects
    are the hard retention rules. Confirmed exchanges remain exact in history.
    """
    from . import summarizer as sm
    from .conversation_store import unresolved_tool_calls
    from .tool_call_cache import is_cacheable

    original = ctx.messages
    reference = reference or sm._context_view_of(ctx.state).archive_history(original, turn=ctx.turn)
    if not reference:
        return original, None, "history_storage_unavailable"
    messages, exchange = _working_projection(original, reference)
    if not retain_exchange:
        exchange = []
    assistants = [i for i, m in enumerate(messages) if m.role == "assistant"]
    keep = min(max(0, ctx.harness.summarizer.keep_last_n_turns), len(assistants))
    target = target_tokens(ctx.harness, ctx.state) if target is None else target
    primary_groups = set()
    for index, message in enumerate(messages):
        if message.role != "assistant" or not message.tool_calls:
            continue
        end = index + 1
        while end < len(messages) and messages[end].role == "tool":
            end += 1
        if any(is_primary_input(m) for m in messages[index:end]):
            primary_groups.update(id(m) for m in messages[index:end])
    pending = unresolved_tool_calls(messages)
    pending_start = min(
        (
            i
            for i, m in enumerate(messages)
            if any(call.get("id") in pending for call in m.tool_calls or [])
        ),
        default=len(messages),
    )
    opening = [messages[0]] if messages and messages[0].role == "system" else []
    snapshots = _current_snapshots(messages)
    index_ref = sm._context_view_of(ctx.state).history_index_ref()
    notice = sm.build_compression_notice(
        ctx.turn,
        "archive 策略：已确认的旧消息组已保存，当前状态与未确认动作原样保留。",
        body=(
            f'完整历史只读取回：read_tool_result(result_ref="{reference}")，'
            "用 offset/limit 分页，不会重新执行工具。需要最近记录时，可根据第一页的"
            " total_chars 从末尾分页读取；需要旧结论或原始参数时先取回，不要猜测或重跑动作。"
            + (f'\n全部历史归档目录：read_tool_result(result_ref="{index_ref}")。'
               "目录先列出 retained 短摘录的原文定位，再按 turn 列出归档引用。"
               if index_ref else "")
        ),
    )
    best = original
    previous_tail = None
    for count in range(keep, -1, -1):
        tail = min(assistants[-count] if count else len(messages), pending_start)
        if tail == previous_tail:
            continue
        previous_tail = tail
        exchange_ids = {id(m) for m in exchange}
        callers = [m for m in messages[:tail] if is_primary_input(m) or id(m) in primary_groups
                   or id(m) in exchange_ids]
        recent_ids = {id(m) for m in messages[tail:]}
        derived = [m for m in snapshots.values() if id(m) not in recent_ids]
        retained = {id(m) for m in [*opening, *callers, *derived, *messages[tail:]]}
        if all(id(m) in retained for m in original):
            continue
        candidate = [*opening, *callers, notice, *derived, *messages[tail:]]
        if sm.estimate_tokens(candidate) < sm.estimate_tokens(best):
            best = candidate
        if sm.estimate_tokens(candidate) <= target:
            return candidate, reference, None
    if exchange and sm.estimate_tokens(best) > target:
        # A completed write can have enormous arguments. Its full exchange
        # is durable; never invent smaller arguments or drop a pending effect.
        from shared.lib.external_content import frame_payload
        data = [{"tool": m.name, "tool_call_id": m.tool_call_id,
                 "excerpt": (m.content or "")[:900]} for m in exchange[1:9]]
        notice = framework_notice("Completed exchange, quoted tool data. Exact history: " + reference + "\n"
                                  + json.dumps(frame_payload({"results": data}, via="tool_history"), ensure_ascii=False))
        notice.context_slot = "last_completed_exchange"
        exchange_ids = {id(m) for m in exchange}
        smaller = [notice if m is exchange[0] else m for m in messages
                   if m is exchange[0] or id(m) not in exchange_ids]
        projected, _, _ = _archive_projection(replace(ctx, messages=smaller), reference, target,
                                              retain_exchange=False)
        # A bounded read is already a page. Replacing it with a reference when
        # protected inputs alone exceed the budget creates a read/archive loop.
        # Still archive a large exchange or one whose removal makes the view fit.
        if (sm.estimate_tokens(projected) < sm.estimate_tokens(best)
                and (sm.estimate_tokens(projected) <= target
                     or sm.estimate_tokens(exchange) > target
                     or not all(m.name and is_cacheable(m.name) for m in exchange[1:]))):
            best = projected
    return best, reference, None if best is not original else "only_protected_messages"


def research_state_snapshot(harness, state):
    """Bind the existing scientific owner, using a reference for large states."""
    from . import research_state_reader
    from . import summarizer as sm

    if getattr(state, "node_type", None) == "_orchestrator" and "situation_router" in (getattr(harness, "loop_hooks", None) or []):
        from .loop_hooks_builtin import current_situation_notice
        _, body = current_situation_notice(state)
        notice = framework_notice(body)
        notice.context_slot = "research_situation"
        return notice
    if not callable(getattr(state, "artifact_versions", None)):
        return None
    try:
        data = research_state_reader.read_for_state(state)
    except Exception as exc:
        sm.log.warning("research_state context read failed: %s", type(exc).__name__)
        state.append_transcript("context_research_state_unavailable", error_type=type(exc).__name__)
        return None
    if not data.get("exists"):
        return None
    text = json.dumps(data, ensure_ascii=False)
    allowance = max(256, min(4096, target_tokens(harness, state) // 4))
    notice = framework_notice(text)
    if sm.estimate_tokens([notice]) > allowance:
        # No partial JSON or rounded numeric substitute. The original owner
        # remains readable; version and digest make this a verifiable pointer.
        notice = framework_notice(json.dumps(
            research_state_reader.versioned_reference(data["version"], data["content"]), ensure_ascii=False))
    notice.context_slot = "research_state"
    return notice


def _refresh_derived_state(state, messages, turn, *, harness=None):
    """Rebuild current derived snapshots before the final capacity check."""
    from .loop_hooks_builtin import ORIENTATION_PREFIX, build_orientation_snapshot
    from .tool_call_cache import findings_digest

    fresh = build_orientation_snapshot(state)
    result = [
        m
        for i, m in enumerate(messages)
        if not (
            is_framework_notice(m) and m.context_slot == "tool_findings"
            or getattr(state, "project_worktree", None) is not None
            and (is_framework_notice(m) or (m.role == "system" and i > 0))
            and framework_notice_body(m).startswith(ORIENTATION_PREFIX)
        )
    ]
    if fresh:
        snapshot = framework_notice(fresh + "\n\n（压缩后重扫，以本快照为准。）")
        snapshot.context_slot = "orientation"
        result.append(snapshot)
        state.append_transcript("orientation_refreshed_after_compress", turn=turn)
    digest = findings_digest(state)
    if digest:
        snapshot = framework_notice(digest)
        snapshot.context_slot = "tool_findings"
        result.append(snapshot)
        state.append_transcript(
            "compression_findings_digest_injected", turn=turn, digest_chars=len(digest)
        )
    if harness is not None:
        research = research_state_snapshot(harness, state)
        if research is not None:
            result = [m for m in result if not (is_framework_notice(m) and
                      m.context_slot in {"research_state", "research_situation"})]
            result.append(research)
    return result


def _with_history_reference(state, messages, reference):
    from . import summarizer as sm

    index_ref = sm._context_view_of(state).history_index_ref()
    history_notice = framework_notice(
        f'本次整理前的完整历史：read_tool_result(result_ref="{reference}")；'
        "只读、可分页，不会重跑工具。\n"
        + (f'全部历史归档目录：read_tool_result(result_ref="{index_ref}")；'
           "可直接定位 retained 短摘录原文和早期归档。" if index_ref else "")
    )
    history_notice.context_slot = "context_history"
    return [m for m in messages if _slot(m) != "context_history"] + [history_notice]


def _timed_request(state):
    deadline = getattr(state, "research_deadline", None)
    if not isinstance(deadline, dict) or not deadline.get("accepted_at"):
        from .work_progress import REVISION_KEY
        ledger = getattr(state, "hook_state", {}).get(REVISION_KEY) or {}
        if ledger.get("identity"):
            return [ledger["identity"], ledger.get("changed_at"), ledger.get("last_receipt")]
        return None
    return [deadline["accepted_at"], getattr(state, "platform_attempt_id", None),
            getattr(state, "parent_dispatch_id", None)]


def _fallback_archive_target(state, before, target, output_tokens):
    """A failed ledger was just archived; make room for the growth actually seen since then."""
    from . import summarizer as sm

    prior = getattr(state, "hook_state", {}).get("_context_compaction") or {}
    request = _timed_request(state)
    if (not request or prior.get("fallback_request") != request or before <= target or not output_tokens):
        return None
    # The calibrated target can move after every model response, even on the
    # same backend. Never transfer a failure across a model/window switch.
    if prior.get("fallback_binding") != state.hook_state.get("_ctx_binding"):
        return None
    old_target = prior.get("target_tokens")
    if not isinstance(old_target, int):
        return None
    growth = before - prior["tokens_after"]
    allowance = output_tokens / sm.effective_calibration(state)
    if growth <= 0 or growth + abs(target - old_target) > allowance:
        return None
    if target != old_target and not prior.get("fallback_binding"):
        return None
    return max(0, target - growth)


def _finish_compaction(harness, state, messages, candidate, strategy, reason, reference, before, target, turn):
    from . import summarizer as sm

    after = sm.estimate_tokens(candidate)
    if after >= before:
        candidate, after, strategy = messages, before, "unchanged"
        reason = reason or "no_reduction"
    status = "ready" if after <= target else "irreducible"
    if status == "irreducible":
        reason = reason or "protected_context_exceeds_budget"
    result = CompactionResult(strategy, status, before, after, target, reason, reference)
    if state:
        from . import summary_policy
        coverage = summary_policy.commit(state, messages, candidate, turn, reason, reference)
        data = {**asdict(result), "target_met": result.target_met, "summary_coverage": coverage}
        state.hook_state["_context_compaction"] = {**data, "turn": turn}
        if status == "ready" and strategy == "archive" and reason in {"truncated", "empty", "oversized_ledger", "invalid_ledger"}:
            state.hook_state["_context_compaction"]["fallback_request"] = _timed_request(state)
            state.hook_state["_context_compaction"]["fallback_binding"] = state.hook_state.get("_ctx_binding")
        state.hook_state[sm._LAST_COMPRESS_EST_KEY] = after
        state.hook_state["_context_projection_signature"] = projection_signature(candidate, target)
        sm.note_compress_result(state, turn=turn, tokens_before=before, tokens_after=after)
        state.append_transcript("context_compaction", turn=turn, **data)
        state.append_transcript(
            "summarizer_compress",
            turn=turn,
            configured_strategy=harness.summarizer.strategy,
            messages_before=len(messages),
            messages_after=len(candidate),
            compression_ratio=round(after / before, 4) if before else None,
            **data,
        )
    return candidate


async def compact(harness, state, messages, llm, turn, estimated_tokens, *, output_tokens=None):
    from . import summarizer as sm

    before = sm.estimate_tokens(messages)
    target = target_tokens(harness, state, output_tokens)
    strategy, reason = "clear_tool_results", None
    reference = sm._context_view_of(state).archive_history(messages, turn=turn)
    if not reference:
        result = CompactionResult(
            "unchanged", "irreducible", before, before, target, "history_storage_unavailable"
        )
        if state:
            state.hook_state["_context_compaction"] = {**asdict(result), "turn": turn}
            state.append_transcript("context_compaction", turn=turn, **asdict(result))
            state.hook_state[sm._LAST_COMPRESS_EST_KEY] = before
            state.hook_state.pop("_context_projection_signature", None)
        return messages
    if before > target and harness.summarizer.strategy == "llm":
        projected = _project_duplicate_work_receipts(messages)
        if projected is not None:
            # Nothing else has been evicted. Current named snapshots and every
            # scientific argument and observation retain their original order.
            projected = _with_history_reference(state, normalize_request_messages(projected), reference)
            if sm.estimate_tokens(projected) + max(1, harness.summarizer.target_tokens) <= target:
                return _finish_compaction(harness, state, messages, projected, "receipt_echoes", None,
                                          reference, before, target, turn)
    # Eviction and custom strategies prepare a candidate on private state.
    # The live index is reconciled only by render_context_change at commit.
    working, exchange = _working_projection(messages, reference)
    planned_view = sm._context_view_of(state).fork()
    ctx = sm.SummarizerContext(harness, state, deepcopy(working), before, llm, turn,
                               context_view=planned_view)
    cleared = await sm._strategy_clear_tool_results(ctx)
    if exchange:
        for index in range(len(cleared) - 1, -1, -1):
            if cleared[index].role != "assistant":
                continue
            group = cleared[index:index + len(exchange)]
            if (group[0].tool_calls == exchange[0].tool_calls
                    and [m.tool_call_id for m in group[1:]] == [m.tool_call_id for m in exchange[1:]]):
                cleared[index:index + len(exchange)] = exchange
            break
    candidate = cleared
    # Respect an explicit invocation (turn-count/custom callers) even below the
    # normal threshold unless lossless eviction itself solved the pressure.
    reserve_target = _fallback_archive_target(state, before, target,
        getattr(harness, "max_output_tokens", 0) if output_tokens is None else output_tokens)
    if reserve_target is not None and harness.summarizer.strategy == "llm" and sm.estimate_tokens(cleared) > target:
        # The old history was archived in full in this request and the newest
        # exchange stays verbatim. Try this reversible projection once; a new
        # request, larger body of work or unmet budget still takes the normal path.
        ctx = sm.SummarizerContext(harness, state, messages, before, llm, turn, context_view=planned_view)
        projected, _, _ = _archive_projection(ctx, reference, reserve_target)
        if sm.estimate_tokens(projected) <= reserve_target and all(message in projected for message in exchange):
            candidate, strategy, reason = projected, "archive", "increment_since_archived_summary"
    if strategy != "archive" and exchange and sm.estimate_tokens(cleared) > target and sm.estimate_tokens(working) < before:
        ctx = sm.SummarizerContext(harness, state, messages, before, llm, turn, context_view=planned_view)
        projected, _, _ = _archive_projection(ctx, reference, target)
        if sm.estimate_tokens(projected) <= target:
            candidate, strategy = projected, "archive"
    if strategy != "archive" and (sm.estimate_tokens(cleared) > target or sm.estimate_tokens(cleared) == before):
        fn = sm.get_summarizer_for(harness)
        strategy = harness.summarizer.strategy
        ctx = sm.SummarizerContext(harness, state, deepcopy(cleared),
                                   sm.estimate_tokens(cleared), llm, turn,
                                   context_view=planned_view)
        if fn:
            try:
                candidate = await fn(ctx)
            except Exception as exc:
                candidate, reason = cleared, type(exc).__name__
        else:
            reason = "strategy_unavailable"
        if not isinstance(candidate, list) or not candidate:
            candidate, reason = cleared, "invalid_projection"
        reason = ctx.summary_failure or reason
    # Current named task state remains exact even when a successful model
    # summary omitted a snapshot positioned in the middle of the history.
    snapshots = _current_snapshots(messages)
    # A newly accepted ledger supersedes the previous one; other named state
    # still comes verbatim from its existing authoritative owner.
    new_ledger = _current_snapshots(candidate).get(sm.CONTINUATION_SLOT)
    if new_ledger is not None:
        snapshots[sm.CONTINUATION_SLOT] = new_ledger
    candidate = [
        m for m in candidate if not (
            is_framework_notice(m) and (_slot(m) in snapshots
                                       or m.context_slot == "context_history"))
    ]
    candidate.extend(snapshots.values())
    # A strategy is not allowed to paraphrase away caller authority or remove
    # an unconfirmed effect. Validate even custom/node-provided strategies.
    from .conversation_store import unresolved_tool_calls

    pending = unresolved_tool_calls(messages)
    protected = [
        m
        for m in messages
        if is_primary_input(m) or any(call.get("id") in pending for call in m.tool_calls or [])
    ]
    if any(m not in candidate for m in protected):
        candidate, reason = cleared, "protected_message_removed"
    if exchange and not all(m in candidate for m in exchange):
        # Never append an orphan result or displace a later human directive.
        # Project from the original order if a strategy discarded recent work.
        ctx = sm.SummarizerContext(harness, state, messages, before, llm, turn)
        candidate, _, _ = _archive_projection(ctx, reference, target)
        strategy = "archive"
    candidate = normalize_request_messages(candidate)
    try:
        candidate = _refresh_derived_state(state, candidate, turn, harness=harness)
    except Exception:
        pass  # A derived filesystem snapshot cannot invalidate the projection.
    if strategy != "archive":
        candidate = _with_history_reference(state, candidate, reference)
    if sm.estimate_tokens(candidate) > target:
        ctx = sm.SummarizerContext(
            harness, state, candidate, sm.estimate_tokens(candidate), llm, turn
        )
        projected, reference, archive_error = _archive_projection(ctx, reference, target)
        if sm.estimate_tokens(projected) < sm.estimate_tokens(candidate):
            candidate, strategy = projected, "archive"
        else:
            reason = archive_error or reason or "protected_context_exceeds_budget"
    return _finish_compaction(harness, state, messages, candidate, strategy, reason, reference, before, target, turn)


def refocus_history(harness, state, messages, *, turn, reason, output_tokens=None):
    """Reduce confirmed history without inferring a smaller provider window.

    Reuse archive's protected user input, named state and unconfirmed effects.
    A failed archive never licenses dropping a message.
    """
    from . import summarizer as sm
    from .conversation_store import render_context_change
    from .tool_result_view import project_tool_results

    if not any(m.role == "assistant" for m in messages):
        return False
    # Measure the actual request. A 170 KB source may be one 4 KB page on
    # the wire. Slicing its full JSON would destroy the page and its cursor.
    projected = project_tool_results(harness, state, messages, output_tokens=output_tokens)
    before = sm.estimate_tokens(projected)
    if before < 4096:
        return False
    target = min(before // 2, target_tokens(harness, state, output_tokens))
    ctx = sm.SummarizerContext(harness, state, projected, before, None, turn)
    reference = sm._context_view_of(state).archive_history(messages, turn=turn)
    if reference:
        candidate, reference, error = _archive_projection(ctx, reference, target=target)
    else:
        candidate, error = projected, "history_storage_unavailable"
    if not reference or error or sm.estimate_tokens(candidate) >= before:
        state.append_transcript("context_refocus_skipped", turn=turn, trigger=reason,
                                reason=error or "no_reduction")
        return False
    result = _finish_compaction(harness, state, projected, candidate, "archive", reason,
                                reference, before, target, turn)
    render_context_change(state, messages, result, turn=turn, source=reason)
    return True


class RequestPreparation:
    """One tool projection shared by eviction, compaction and admission.

    A preparation lasts only until dispatch. History updates explicitly discard
    it. A live model binding can yield to other work, so compare actual input
    values on both sides of that await, including nested argument edits.
    """

    def __init__(self, harness, state, messages):
        self.harness = harness
        self.state = state
        self.messages = messages
        self.invalidate()

    def invalidate(self):
        self.rendered = self.usage = None

    def project(self, output_tokens):
        from .summarizer import MessageUsage
        from .tool_result_view import project_tool_results

        # A replacement page depends on an external receipt. Archival may
        # have failed transiently or the backing record may have changed.
        # Only an unchanged pass-through result is stable between stages.
        if self.rendered is not self.messages or self.output_tokens != output_tokens:
            self.output_tokens = output_tokens
            self.usage = MessageUsage()
            self.rendered = project_tool_results(
                self.harness, self.state, self.messages, output_tokens=output_tokens, usage=self.usage)
        return self.rendered

    def binding_inputs(self, live):
        """Freeze only inputs that can change while acquiring the binding."""
        from .checkpoint_history import message_blocks
        from .context_view import get
        from .conversation_store import msg_to_jsonable
        from .summarizer import _get_encoder
        from .tool_result_view import page_byte_limit

        if self.rendered is not self.messages:
            return None
        return (
            get(self.state), _get_encoder(), deepcopy(self.state.hook_state.get("_ctx_binding")),
            target_tokens(self.harness, self.state, self.output_tokens),
            page_byte_limit(self.harness, self.state),
            message_blocks([msg_to_jsonable(m) for m in self.messages]) if live else (),
        )

    def evict(self, *, turn, output_tokens, report=False):
        from .context_view import get
        from .conversation_store import render_context_change
        from .summarizer import derived_tool_budget_bytes

        view = get(self.state)
        if view is None:
            return
        # Eviction acts on the exact candidate that just exceeded the budget.
        rendered = self.rendered if self.rendered is not None else self.project(output_tokens)
        budget = derived_tool_budget_bytes(
            self.harness, self.state, rendered, output_tokens=output_tokens, usage=self.usage)
        dropped = view.enforce_budget(
            self.messages, max_bytes=budget, protect_turn_ge=turn - 1,
            rendered=rendered, already_adopted=True)
        if dropped:
            render_context_change(self.state, self.messages, view.apply(self.messages),
                                  turn=turn, source="working_set_eviction")
            self.invalidate()
            if report:
                self.state.append_transcript("working_set_evicted", turn=turn, count=dropped,
                                             budget_bytes=budget, **view.stats())


async def prepare_request_client(harness, state, messages, source, *, turn, output_tokens,
                                 preparation=None):
    """Prepare context against a coherent binding, including switches during compaction.

    Compaction is another model request and may take minutes. Re-resolve after
    that await; a newer selection gets its own capacity check before dispatch.
    No model response or scientific tool is replayed during this preparation.
    """
    from . import summarizer as sm
    from .conversation_store import render_context_change
    from .llm import bind_model_request, normalize_request_messages

    preparation = preparation or RequestPreparation(harness, state, messages)
    live = callable(getattr(type(source), "for_request", None))
    before = preparation.binding_inputs(live)
    request = await bind_model_request(source)
    compacted = False
    while True:
        sm.bind_context_model(state, request)
        normalized = normalize_request_messages(messages)
        if normalized is not messages or before is None or before != preparation.binding_inputs(live):
            preparation.invalidate()
        elif live:
            # The unchanged pass-through projection has no receipt dependencies.
            # Reconcile the mutable result index if the binding yielded.
            from .context_view import get
            from .tool_call_cache import is_cacheable

            if (view := get(state)) is not None:
                view.adopt(messages, replayable_of=is_cacheable)
        before = None
        render_context_change(state, messages, normalized,
                              turn=turn, source="provider_message_normalization")
        candidate = preparation.project(output_tokens)
        needed, estimate = sm.should_compress(
            harness, candidate, turn, state=state, output_tokens=output_tokens,
            estimate=preparation.usage.total)
        if not needed:
            return request, compacted
        preparation.invalidate()
        updated = await sm.run_summarizer(
            harness, state, candidate, request, turn, estimate, output_tokens=output_tokens)
        render_context_change(state, messages, updated, turn=turn, source="context_compaction")
        render_context_change(state, messages, normalize_request_messages(messages),
                              turn=turn, source="provider_message_normalization")
        compacted = True
        latest = await bind_model_request(source) if live else request
        same = getattr(type(request), "same_binding", None)
        unchanged = request.same_binding(latest) if callable(same) else request is latest
        if not live or unchanged:
            return request, compacted
        request = latest
