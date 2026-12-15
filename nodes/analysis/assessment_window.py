"""One opportunity to save an evidence-informed judgment before the shared task closes."""
from datetime import datetime
import hashlib
import json

from core.llm import framework_notice
from core.research_deadline import remaining
from .tools.scientific_assessment import assessment_question, current_assessment_record


def assignment(state):
    """Only this dispatch can open a new direction decision; merged prior inputs can describe an old one."""
    native = state.hook_state.get("_analysis_dispatch_assignment")
    if native is not None:
        return native if native.get("parent_dispatch_id") == state.parent_dispatch_id else {}
    if (state.hook_state.get("_resume_outcome") or {}).get("resumed"):
        return {}
    return state.hook_state.get("node_inputs") or {}



def prior_direction_context(state):
    """Surface prior empirical alternatives when this same scientist is asked to choose again."""
    dispatch = getattr(state, "parent_dispatch_id", None)
    if not dispatch:
        return []
    request = assignment(state)
    # A bare delegation can still continue this author's research. Reading
    # earlier evidence grants no authority to change a direction or run a study.
    if (not state.session_id
            or (request.get("return_artifact") and request.get("reconsider_direction") is not True)
            or state.hook_state.get("_analysis_prior_direction_dispatch") == dispatch):
        return []
    artifact_id = "analysis_report__scientific_assessment_" + state.run_id
    selected = state._artifact_head(artifact_id)
    state.hook_state["_analysis_prior_direction_dispatch"] = dispatch
    if selected is None:
        return []
    # Read the saved metadata without resolving every historical manuscript or
    # report body through Git. The immutable versions can be opened on demand.
    seen_dispatches, seen_choices = set(), set()
    records = []
    pivot = None
    for row in reversed(selected[1].saves):
        meta = row.get("metadata") or {}
        choice = meta.get("direction_choice")
        parent = meta.get("parent_dispatch_id")
        if (not isinstance(choice, dict) or meta.get("record") != "scientific_assessment"
                or meta.get("session_id") != state.session_id or not isinstance(parent, str) or not parent or parent == dispatch
                or row.get("produced_by_run_id") != state.run_id or row.get("produced_by_node_type") != "analysis"):
            continue
        # A bookkeeping resave or another handoff of the same choice adds no alternative.
        if not all(isinstance(choice.get(key), str) for key in ("action", "selected_course", "alternative", "rationale")):
            continue
        # The same recommendation can rest on new evidence or a different falsifier.
        signature = json.dumps(choice, sort_keys=True, ensure_ascii=False)
        if parent in seen_dispatches or signature in seen_choices:
            continue
        seen_dispatches.add(parent)
        seen_choices.add(signature)
        entry = {"version": row["version"], "sha256": row["sha256"], "action": choice["action"],
                 "selected_course": choice["selected_course"][:350], "alternative": choice["alternative"][:300],
                 "rationale": choice["rationale"][:550],
                 "distinguishing_evidence": str(choice.get("distinguishing_evidence") or "")[:450]}
        premise = choice.get("decisive_premise")
        if isinstance(premise, dict) and isinstance(premise.get("if_wrong"), str):
            entry["if_premise_fails"] = premise["if_wrong"][:280]
        if len(records) < 2:
            records.append(entry)
        if pivot is None and entry["action"] == "pivot":
            pivot = entry
        if len(records) == 2 and pivot is not None:
            break
    if pivot is not None and pivot not in records:
        records.append(pivot)
    if not records:
        return []
    state.append_transcript("analysis_prior_choices_located", artifact_id=artifact_id,
                            versions=[row["version"] for row in records], parent_dispatch_id=dispatch)
    return [framework_notice(
        "Earlier research choices by this Analysis author (historical evidence). "
        "When a past comparator could reverse today's investment decision, test it on the same cases or "
        "explain why its inputs or outcomes make it inapplicable. Earlier decisions confer no authorization. "
        + json.dumps({"artifact_id": artifact_id, "prior_choices": records}, ensure_ascii=False)
    )]

def returned_study_context(state):
    """Deliver the pending facts to a new Analysis sibling without forcing an unrelated task."""
    from core.study_feedback import study_status
    rows = [row for row in study_status(state) if row["owed_by"]]
    if not rows:
        return []
    visible = [{k: row[k] for k in ("dispatch_id", "child_run_id", "test_id", "task_key", "question_ids",
                                     "conformance", "reason", "evidence_use", "sources_current", "comparison")}
               | {"last_observation": (row["observations"] or [None])[-1],
                  "evidence": row["returned_artifacts"][:4]} for row in rows[:8]]
    token = hashlib.sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()
    if state.hook_state.get("_study_return_context") == token:
        return []
    state.hook_state["_study_return_context"] = token
    return [framework_notice(
        "Formal results awaiting Analysis judgment in this session. Only handle relevant questions. "
        "Review actual measurements and prior commitments. Use report_scientific_assessment with "
        "study_dispatch_id and study_action. Failed comparability cannot support a confirmatory claim. "
        "A negative effect with valid measurements is admissible. "
        + json.dumps(visible, ensure_ascii=False)[:12000])]


def pending_studies(state, meta=None):
    returned = state.hook_state.get("returned_study_comparisons") or {}
    assessed = state.hook_state.get("assessed_study_dispatches") or {}
    # Historical native returns can predate the hook state's adjudication index.
    for rec in ((meta or {}).get("study_comparison_result"), *((meta or {}).get("study_comparison_results") or [])):
        if isinstance(rec, dict) and rec.get("analysis_run_id") == state.run_id:
            assessed = {**assessed, rec.get("dispatch_id"): True}
    return [d for d, receipt in returned.items()
            if receipt.get("analysis_run_id") == state.run_id and d not in assessed]


def _slot(state):
    deadline = getattr(state, "research_deadline", None)
    if not deadline or state.node_type != "analysis":
        return None
    request = assignment(state)
    if not (request.get("reconsider_direction") is True
            or request.get("return_artifact") == "scientific_assessment" or pending_studies(state)):
        return None
    # A reused owner can receive another real dispatch of the same scientific question.
    inputs = state.hook_state.get("node_inputs") or {}
    scope = [state.run_id, state.parent_dispatch_id, state.task_instance_uuid, state.task_contract_digest,
             deadline, assessment_question(inputs), inputs.get("project_replan_source"), request]
    identity = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    slot = state.hook_state.get("_analysis_assessment_window")
    if not slot or slot.get("identity") != identity:
        slot = {"identity": identity}
        state.hook_state["_analysis_assessment_window"] = slot
    return slot


def observe(ctx):
    """Keep a locator for the current author's actual work, without interpreting any result."""
    slot = _slot(ctx.state)
    if slot is None or slot.get("offered"):
        return
    for call in ctx.tool_call_records:
        result = call.get("result")
        if not isinstance(result, dict) or result.get("status") != "success":
            continue
        name = call["name"]
        if name == "execute_python" and result.get("returncode") == 0 and str(result.get("stdout_tail") or "").strip():
            slot["calculation"] = {"tool": name, "turn": ctx.turn}
        elif name == "run_bash" and result.get("returncode", result.get("exit_code")) == 0 and (
                result.get("stdout_tail") or result.get("stdout")):
            slot["command_output"] = {"tool": name, "turn": ctx.turn}
        elif name in {"read_file", "read_artifact"} and (result.get("content") or (result.get("artifact") or {}).get("content")):
            slot["source_read"] = {"tool": name, "turn": ctx.turn}


def offer(ctx):
    state = ctx.state
    slot = _slot(state)
    if slot is None or slot.get("offered"):
        return None
    deadline = state.research_deadline
    window = (datetime.fromisoformat(deadline["closeout_at"]) - datetime.fromisoformat(deadline["accepted_at"])).total_seconds()
    left = remaining(state)
    # Preserve a scientific answer while there is still a substantial part of the user's working time
    # to challenge it. Reaching the midpoint alone supplies no evidence and creates no obligation.
    if left is None or not 0 < left <= window / 2:
        return None
    record = current_assessment_record(state)
    meta = (record or {}).get("metadata") or {}
    pending = pending_studies(state, meta)
    direction = assignment(state).get("reconsider_direction") is True
    if record and not pending and (not direction or meta.get("direction_choice") or unresolved_opinion(meta)):
        return None
    observation = slot.get("calculation") or slot.get("command_output") or slot.get("source_read")
    if not (observation or pending or record):
        return None
    slot["offered"] = True
    state.append_transcript("scientific_assessment_window_offered", turn=ctx.turn, seconds_before_closeout=round(left, 2),
                            observation=observation, returned_studies=pending, direction_requested=direction,
                            previous_version=(record or {}).get("version"))
    guidance = ("Compare the research directions you can actually support, including continuing or stopping. "
                "A consequential choice can be recorded with direction_choice. " if direction else
                "Record the inference you can defend, its implications and the remaining scientific question. ")
    if pending:
        guidance += f"Interpret the returned study dispatches {pending} within their actual coverage. "
    return [framework_notice(
        f"About {round(left)} seconds of research time remain before closeout. "
        + guidance + "Use report_scientific_assessment(provisional=true) to preserve a working judgment from "
        "the evidence already inspected before doing optional further checks. If the evidence cannot decide the question, "
        "give the concrete reason with disposition=unresolved and basis=insufficient_evidence. A file read or a "
        "calculation alone is not a result about the question. The report remains revisable if later evidence changes "
        "the judgment; saving it does not end the task.")]


def unresolved_opinion(meta):
    return (meta.get("author_declared_provisional") is True and meta.get("disposition") == "unresolved"
            and meta.get("declared_basis") == "insufficient_evidence")
