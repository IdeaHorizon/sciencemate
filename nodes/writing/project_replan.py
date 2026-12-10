"""Yield a complete-paper author to the coordinator for a scientific route decision."""
import json

from core.agent_loop import LoopResult
from core.artifact_provenance import true_producer
from core.review_revision import _record
from shared.tools.run_node import record_upstream_rework


def source_ref(assessment):
    return {key: assessment["assessment_record"][key] for key in ("artifact_id", "version", "content_hash")}


def pending_result(state, work, messages, *, error=None):
    pending = work["project_replan"]
    ref = pending["source"]
    request = record_upstream_rework(state, target="analysis", missing=pending["reason"],
        acceptance=pending["acceptance"], blocking=True, scientific_source=ref)
    state.hook_state["project_replan_handoff"] = {
        "owner_run_id": state.run_id, "project_replan_source": ref,
        "reason": request["missing"], "acceptance": request["acceptance"],
        "state": "awaiting_project_decision",
        **({"author_declared_provisional": True} if pending.get("author_declared_provisional") else {}),
        **({"direction_choice": pending["direction_choice"]} if pending.get("direction_choice") else {}),
    }
    text = ("Scientific route decision needed; current manuscript retained. "
        + json.dumps(state.hook_state["project_replan_handoff"], ensure_ascii=False)
        + ". Within the original scope, send Analysis the exact project_replan_source above to revise the plan,"
          " obtain and interpret actual evidence, then resume this Writing run with project_replan_decision"
          " containing source and reassessment_id. Alternatively resume it with source and limit_reason"
          " to finish within the original evidence. No further manuscript review has been scheduled.")
    if error:
        text = error + "\n" + text
    return LoopResult(final_text=text, turns=work["used_turns"], max_turns=work["original_cap"],
                      messages=messages, terminal_cause="hook_terminal_completed")


def decision_for(state, pending, decision):
    if not isinstance(decision, dict) or decision.get("source") != pending["source"]:
        raise ValueError("This decision must refer to the original project_replan_source.")
    identifier = decision.get("reassessment_id")
    limitation = decision.get("limit_reason")
    if isinstance(limitation, str) and limitation.strip() and not identifier:
        return {"source": pending["source"], "decision": "limited_scope", "limit_reason": limitation.strip()}
    if not isinstance(identifier, str) or not identifier or limitation:
        raise ValueError("Return a linked Analysis reassessment_id or an explicit scope decision with limit_reason.")
    record = _record(state, identifier)
    metadata = record.get("metadata") or {}
    if (true_producer(record)[0] != "analysis" or metadata.get("record") != "scientific_assessment"
            or metadata.get("reassesses_project_replan") != pending["source"] or metadata.get("session_id") != state.session_id):
        raise ValueError("Analysis must reassess this exact scientific proposal; another successful run does not settle it.")
    return {"source": pending["source"], "decision": "reassessed", "reassessment_id": identifier,
            "version": record["version"], "content_hash": record["content_hash"],
            "disposition": metadata.get("disposition"), "manuscript_implications": metadata.get("manuscript_implications") or []}
