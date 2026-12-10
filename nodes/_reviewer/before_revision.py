"""A reviewer may return an actionable finding to its assigned downstream author."""
import json

from core.artifact_provenance import true_producer
from core.llm import framework_notice
from core.task_outcome import record_task_outcome


def assignment(state):
    inputs = state.hook_state.get("node_inputs") or {}
    dispatch = getattr(state, "parent_dispatch_id", None)
    author = inputs.get("review_waiting_author")
    pin = inputs.get("project_review_assignment") or inputs.get("review_subject")
    if (state.node_type != "_reviewer" or inputs.get("review_sequence") != "before_revision"
            or not dispatch or inputs.get("review_waiting_dispatch_id") != dispatch
            or not author or not isinstance(pin, dict)):
        return None
    subject_id = pin.get("artifact_id")
    record = state.read_artifact(subject_id) if subject_id else None
    if (not record or record.get("type") != "manuscript" or true_producer(record) != ("writing", author)
            or record.get("version") != pin.get("version") or record.get("content_hash") != pin.get("content_hash")):
        return None
    return {"author_run_id": author, "dispatch_id": dispatch, "subject": {
        "artifact_id": subject_id, "version": record["version"], "content_hash": record["content_hash"]}}


def with_handoff(state, result, ready, unchecked):
    """Keep the published observation even if it cannot release this assignment."""
    if ready is not True or result.get("status") != "success":
        return result
    bound = assignment(state)
    finding = result.get("published_finding") or {}
    subject = finding.get("subject") or {}
    if (not bound or finding.get("reviewer_run_id") != state.run_id or
            any(subject.get(k) != v for k, v in bound["subject"].items())):
        return result
    return {**result, "review_stage_handoff": {
        **bound, "reviewer_run_id": state.run_id, "finding": finding, "complete_review": False,
        "unchecked_scope": (unchecked.strip() if isinstance(unchecked, str) else "") or
                           "Coverage beyond the published observation has not been reported."}}


def finding_in_current_dispatch(state, tool_call_id):
    """An interrupted tool from another assignment cannot release this author."""
    anchor = getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    dispatch = None
    with state.transcript_path.open(encoding="utf-8") as log:
        for line in log:
            if '"run_start"' not in line and '"review_finding_published"' not in line:
                continue
            row = json.loads(line)
            if row.get("event") == "run_start":
                dispatch = row.get("parent_dispatch_id")
            elif (row.get("event") == "review_finding_published" and row.get("tool_call_id") == tool_call_id
                  and row.get("dispatch_anchor") == anchor):
                return bool(dispatch and dispatch == state.parent_dispatch_id)
    return False


def after_evidence(ctx):
    state = ctx.state
    offered = state.hook_state.get("_scoped_review_opportunity")
    if (offered and offered["dispatch_id"] == state.parent_dispatch_id
            and not any(row.get("name") == "record_manuscript_finding" for row in ctx.tool_call_records)):
        return None
    bound = assignment(state)
    if not bound:
        return None
    for row in ctx.tool_call_records:
        result = row.get("result")
        if not isinstance(result, dict) or result.get("status") != "success":
            continue
        receipt = result.get("review_stage_handoff") or {}
        if (row.get("name") == "record_manuscript_finding" and receipt
                and all(receipt.get(k) == v for k, v in bound.items())
                and receipt.get("reviewer_run_id") == state.run_id):
            from core import cancellation
            cancellation.check("reviewer.before_revision")
            if state.hook_state.get("_scoped_review_returned") != bound:
                state.append_transcript("review_stage_handed_to_author", **receipt)
                state.hook_state["_scoped_review_returned"] = bound
            record_task_outcome(state, "partial", detail="A scoped finding is available to the assigned author. "
                                "The full independent review remains open.", reported_by="reviewer_before_revision")
            state.hook_state["_loop_terminal"] = {
                "status": "completed", "requested_by": "reviewer_before_revision",
                "reason": "The reviewer elected to release the waiting author with a scoped finding.",
                "final_text": f"Scoped finding for the original author: {receipt['finding']['text']}\n"
                              f"Unchecked scope: {receipt['unchecked_scope']}"}
            return None
    if state.hook_state.get("_scoped_review_opportunity") == bound:
        return None
    for row in ctx.tool_call_records:
        result = row.get("result")
        if not isinstance(result, dict) or result.get("status") != "success":
            continue
        tool = row.get("name")
        source = ((tool == "read_file" or (tool == "read_artifact" and result.get("field") != "metadata"))
                  and result.get("content"))
        if tool == "read_argument_context":
            source = any(isinstance(excerpt, dict) and excerpt.get("content") for excerpt in result.get("manuscript") or [])
        output = tool in {"run_bash", "execute_python"} and result.get("returncode") == 0 and result.get("stdout_tail")
        if source or output or (tool == "record_manuscript_finding" and result.get("published_finding")):
            state.hook_state["_scoped_review_opportunity"] = bound
            state.append_transcript("review_stage_handoff_offered", turn=ctx.turn, observed_tool=tool, **bound)
            return [framework_notice(
                "The original author is waiting to revise this version. When you can identify an actionable "
                "observation, publish or update it with record_manuscript_finding(ready_for_author=true); explain "
                "the evidence, affected passage and unchecked_scope. This returns your scoped finding immediately, "
                "leaving a full independent review of the revised draft available. If the evidence is inconclusive, "
                "continue the necessary checks or submit the independent judgment you can support.")]
    return None
