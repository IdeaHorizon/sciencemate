"""Explicit continuation of a registered node owner, including runtime phases.

Runtime parents own a phase handle, never a fabricated provider tool exchange.
Actual human questions and their authority stay with the real child.
"""
from __future__ import annotations

import hashlib
import json

from core.conversation_store import write_snapshot


def installed(state) -> bool:
    owner = state.hook_state.get("_node_work_owner")
    return isinstance(owner, dict) and owner.get("node_type") == state.node_type and bool(owner.get("request_identity"))


async def continue_node(harness, state, messages, llm):
    from core.agent_loop import run_loop, LoopResult
    from core import cancellation
    if not installed(state):
        return await run_loop(harness, state, messages, llm)
    from core.custom_loop import resolve_custom_loop
    custom = resolve_custom_loop(state.node_type)
    if custom is None:
        raise ValueError("The accepted node work owner has no registered continuation")
    with cancellation.bind_run(state):
        try:
            cancellation.check("node_continuation.resume")
            return await custom(harness, state, messages, llm)
        except cancellation.RunCancelled as exc:
            return LoopResult(final_text=f"(cancelled: {exc.signal.get('reason') or 'Stop'})",
                turns=int(state.hook_state.get("_current_turn") or 0), messages=messages,
                terminal_cause="external_kill", cancel_meta=exc.signal)


def _phase_parent(ctx):
    value = (ctx.pause_event.metadata or {}).get("runtime_phase_parent")
    return value if isinstance(value, dict) else None


def _actual_phase(state, identity):
    from core.runtime_phase import load
    if not installed(state):
        raise ValueError("Runtime parent has no actual node work owner")
    phase = load(state)["phases"].get(identity.get("phase_key"))
    if (not phase or phase["intent_sha256"] != identity.get("intent_sha256")
            or (phase.get("dispatch") or {}).get("child_run_id") != identity.get("child_run_id")
            or phase["intent"]["request_identity"] != state.hook_state["_node_work_owner"]["request_identity"]):
        raise ValueError("Runtime parent phase/child/request does not match its actual owner")
    return phase


def _event_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest()


def pause_parent(harness, state, messages, llm, result, *, turn):
    from core.agent_loop import LoopResult, _persist_messages_checkpoint
    from core.pause import PausedRunContext, PauseEvent, register_pause, get_paused_run
    identity = result.get("runtime_phase") or {}
    _actual_phase(state, identity)
    child = get_paused_run(identity["child_run_id"])
    if child is None or child.parent_run_id != state.run_id:
        raise ValueError("A runtime parent can only relay its actual paused child")
    raw = child.pause_event.to_dict()
    binding = {key: identity[key] for key in ("phase_key", "intent_sha256", "child_run_id")}
    binding["child_pause_sha256"] = _event_digest(raw)
    payload = {**raw, "metadata": {**(raw.get("metadata") or {}), "runtime_phase_parent": binding}}
    event = PauseEvent.from_payload(payload, pending_tool_call_id=child.pending_tool_call_id,
        default_node_type=child.state.node_type, default_run_id=child.run_id)
    # Persist actual author messages and this separate phase marker, with no
    # assistant/tool call inserted into the provider transcript.
    _persist_messages_checkpoint(state, messages, turn=turn)
    write_snapshot(state.root / "pause_pending.json", {"origin": "runtime_phase",
        "run_id": state.run_id, "node_type": state.node_type,
        "node_work_owner": state.hook_state["_node_work_owner"],
        "phase": binding, "pause_event": event.to_dict(), "paused_at_turn": turn})
    ctx = PausedRunContext(run_id=state.run_id, state=state, messages=messages, harness=harness,
        llm=llm, pending_tool_call_id="", pause_event=event, parent_run_id=state.parent_run_id,
        parent_tool_call_id=state.hook_state.get("_parent_tool_call_id"))
    register_pause(ctx)
    state.append_transcript("loop_pause", turn=turn, question=event.question[:200],
        runtime_phase=binding, origin="runtime_phase", pending_tool_call_id=None)
    return LoopResult(final_text="", max_turns=harness.max_turns, turns=turn, messages=messages,
        status="paused", terminal_cause="pause_event", pause_event=event)


async def restore_parent(harness, state, messages, llm, saved):
    identity = saved.get("phase") or {}
    if saved.get("run_id") != state.run_id or saved.get("node_work_owner") != state.hook_state.get("_node_work_owner"):
        raise ValueError("Runtime pause marker belongs to a different work owner")
    _actual_phase(state, identity)
    # The durable node/phase state restores the original child first. Removing
    # this relay does not answer the child's real saved question.
    from core.pause import clear_pause
    clear_pause(state.run_id)
    (state.root / "pause_pending.json").unlink(missing_ok=True)
    state.append_transcript("runtime_phase_owner_restoring", phase_key=identity["phase_key"],
        child_run_id=identity["child_run_id"], human_answer_invented=False)
    return await continue_node(harness, state, messages, llm)


async def resume_after_child(parent_ctx, child_run_id):
    identity = _phase_parent(parent_ctx)
    if not identity or identity.get("child_run_id") != child_run_id:
        raise ValueError("This runtime parent does not own the completed child")
    _actual_phase(parent_ctx.state, identity)
    from core.pause import clear_pause
    if not parent_ctx.resume_recorded:
        parent_ctx.state.append_transcript("loop_resume", runtime_phase=identity,
            cascaded_from_run_id=child_run_id, response_preview="Actual runtime child settled; resuming its original node owner")
        parent_ctx.resume_recorded = True
    clear_pause(parent_ctx.run_id)
    (parent_ctx.state.root / "pause_pending.json").unlink(missing_ok=True)
    return await continue_node(parent_ctx.harness, parent_ctx.state, parent_ctx.messages, parent_ctx.llm)


async def resume_parent_answer(ctx, response_text):
    """A direct relay reply still answers the actual child's exact question."""
    identity = _phase_parent(ctx)
    _actual_phase(ctx.state, identity or {})
    from core.pause import get_paused_run
    from core.agent_loop import resume_loop
    child = get_paused_run(identity["child_run_id"])
    if child is None or _event_digest(child.pause_event.to_dict()) != identity["child_pause_sha256"]:
        raise ValueError("The actual child's question is unavailable or changed; relay reply was not applied")
    result = await resume_loop(child, response_text)
    if result.status == "paused":
        phase = _actual_phase(ctx.state, identity)
        return pause_parent(ctx.harness, ctx.state, ctx.messages, ctx.llm,
            {"runtime_phase": {**identity, "pending": True}, "pause_event": result.pause_event.to_dict()},
            turn=int(ctx.state.hook_state.get("_current_turn") or 0))
    from core.executor import finalize_run
    await finalize_run(child.state, child.harness, result, child.llm,
        depth=child.state.depth, sub_run_id=child.state.sub_run_id)
    return await resume_after_child(ctx, child.run_id)
