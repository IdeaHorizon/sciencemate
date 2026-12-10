"""Keep completed reviewer calculations tied to their original subject at a task cutoff."""
from __future__ import annotations

from datetime import datetime
import json
from hashlib import sha256

from core.llm import framework_notice
from core.progress_breaker import completed_calculation
from core.research_deadline import remaining

from .tools.critique_builder import _DRAFT_KEY, _review_subject_snapshot


def _draft_hash(state):
    draft = state.hook_state.get(_DRAFT_KEY) or {}
    return sha256(json.dumps(draft, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _window(state):
    """Pin once, before research. A later head cannot replace the subject on closeout."""
    contract = getattr(state, "research_deadline", None)
    if not contract or state.node_type != "_reviewer":
        return None
    slot = state.hook_state.get("_deadline_review")
    if slot is not None and slot.get("contract") == contract and slot.get("run_id") == state.run_id:
        return slot
    inputs = state.hook_state.get("node_inputs") or {}
    assigned = inputs.get("project_review_assignment") or inputs.get("review_subject") or {}
    aid = assigned.get("artifact_id") if isinstance(assigned, dict) else None
    aid = aid or inputs.get("artifact_id") or inputs.get("review_target")
    selected = inputs.get("selected_input_ids") or state.hook_state.get("selected_input_ids")
    if not aid and isinstance(selected, list) and len(selected) == 1:
        aid = selected[0]
    subject = None
    if isinstance(aid, str) and aid:
        try:
            subject = _review_subject_snapshot(state, aid)
        except (OSError, ValueError, KeyError):
            pass
    slot = {"run_id": state.run_id, "contract": dict(contract), "subject": subject,
            "initial_draft": _draft_hash(state), "calculations": []}
    state.hook_state["_deadline_review"] = slot
    return slot


def before_turn(ctx):
    slot = _window(ctx.state)
    if slot is None or slot.get("nudged"):
        return None
    contract = slot["contract"]
    # Use the reserve accepted by the root task for a synthesis turn and its submission.
    reserve = (datetime.fromisoformat(contract["deadline_at"]) -
               datetime.fromisoformat(contract["closeout_at"])).total_seconds()
    seconds = remaining(ctx.state)
    if seconds is None or seconds <= 0 or seconds > 2 * reserve:
        return None
    slot["nudged"] = True
    if submitted(ctx.state, slot["subject"]):
        return None
    ctx.state.append_transcript("review_critique_deadline_nudge", turn=ctx.turn,
                                seconds_before_closeout=round(seconds, 2), calculations=len(slot["calculations"]))
    return [framework_notice(
        "The task is approaching its shared wall-clock cutoff. Return the independent assessment you "
        "can support in this next turn with submit_scientific_review. Identify the actual claim, the evidence "
        "you checked, its consequences, and what is still unverified. If the evidence does not settle the "
        "question, say so explicitly. Do not defer submission for optional additional calculations.")]


def observe_calculations(ctx):
    slot = ctx.state.hook_state.get("_deadline_review")
    if not slot or not slot.get("subject") or not any(r.get("name") == "execute_python" for r in ctx.tool_call_records):
        return
    subject = slot["subject"]
    current = ctx.state.read_artifact(subject["artifact_id"]) or {}
    if (current.get("version"), current.get("content_hash")) != (subject["version"], subject["content_hash"]):
        return
    response = next((m for m in reversed(ctx.messages) if m.role == "assistant" and m.tool_calls), None)
    for call in (response.tool_calls if response else ()):
        fact = completed_calculation(ctx.state, [call], ctx.messages)
        if fact and fact["turn"] == ctx.turn and fact not in slot["calculations"]:
            slot["calculations"].append(fact)


def submitted(state, subject):
    """A reviewer's optional verdict is independent of whether they actually submitted an opinion."""
    if not subject:
        return False
    for row in state.list_artifacts("review_critique", own_only=True):
        record = state.read_artifact(row["id"]) or {}
        if (record.get("metadata") or {}).get("review_subject") != subject:
            continue
        try:
            opinion = json.loads(record.get("content") or "")
        except (TypeError, ValueError):
            continue
        if (isinstance(opinion, dict) and opinion.get("_composed_by") == "compose_review_critique"
                and opinion.get("review_subject") == subject):
            return True
    return False


def closeout_observations(state):
    """Read the exact completed results in this run, without executing code or giving a verdict."""
    from core.context_view import get

    slot = state.hook_state.get("_deadline_review") or {}
    if slot.get("run_id") != state.run_id or slot.get("contract") != state.research_deadline or not slot.get("subject"):
        return None
    checks = []
    for fact in slot["calculations"]:
        try:
            record = get(state).read_result(fact["result_ref"], limit=16000)
            if (record["tool_call_id"], record["turn"], record["tool_name"]) != (fact["tool_call_id"], fact["turn"], fact["tool"]):
                continue
            check = dict(fact)
            if not record["truncated"]:
                payload = json.loads(record["content"])
                if payload.get("status") != "success" or payload.get("returncode") != 0:
                    continue
                check["stdout_excerpt"] = str(payload.get("stdout_tail") or "")[:1000]
            checks.append(check)
        except (KeyError, AttributeError, OSError, ValueError):
            continue
    return {"subject": slot["subject"], "calculations": checks,
            "draft_changed": _draft_hash(state) != slot["initial_draft"]}
