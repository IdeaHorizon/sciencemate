"""Restore scientific responsibility and reasoning through normal Core compaction."""
import json
from pathlib import Path
from datetime import datetime, timezone
from core.loop_hooks import LoopHook, register_loop_hook
from core.llm import framework_notice
from core.research_workspace import bind_owner, read_workspace
from shared.lib.external_content import frame_payload


def _pending_reassessment(work):
    return [key for key, row in work["records"].items() if row["needs_reassessment"]
            and work["issue_states"].get(key) != "addressed_opinion"]


def _navigation_record(row, issue_state=None):
    """Keep the actual objection in view; its full signed review stays in the workspace."""
    excerpt = row["text"]
    if row["key"].startswith("review-finding:") and row["kind"] == "issue":
        try:
            finding = json.loads(excerpt)
            excerpt = str(finding["text"])
        except (KeyError, TypeError, ValueError):
            pass
    if row["kind"] == "issue" and row["key"].startswith("review:"):
        try:
            review = json.loads(excerpt)
            concern = review["concern"]
            if isinstance(concern, dict):
                excerpt = " ".join(str(concern[k]) for k in
                    ("severity", "title", "description", "affected_use", "evidence") if concern.get(k))
        except (ValueError, KeyError, TypeError):
            pass
    entry = {**row, "text": excerpt[:1100], "excerpt_truncated": len(excerpt) > 1100}
    if issue_state:
        entry["issue_state"] = issue_state
    return entry


def _context(ctx):
    if ctx.state.node_type != "research":
        return None
    bind_owner(ctx.state)
    work = read_workspace(ctx.state)
    now = datetime.now(timezone.utc)
    started = work["owner"]["attempt_clocks"][str(ctx.state.platform_attempt_id or "local")]
    rows = list(work["records"].values())
    pending = set(_pending_reassessment(work))
    selected = [row for row in rows if row["key"] in pending or row.get("interpretation_pending") or
                (row["kind"] == "issue" and work["issue_states"].get(row["key"]) != "addressed_opinion")]
    selected += [row for row in rows[-10:] if row not in selected]
    navigation = {"owner": work["owner"], "workspace_revision": work["revision"],
        "records": [_navigation_record(row, work["issue_states"].get(row["key"])) for row in selected[:18]],
        "record_count": len(rows), "issue_states": work["issue_states"],
        "execution_clock": {"now_utc": now.isoformat(), "owner_attempt_started_utc": started,
            "elapsed_seconds": int((now - datetime.fromisoformat(started)).total_seconds()),
            "meaning": "Actual wall time since this owner joined the platform attempt; scheduling before that is excluded. Use actual user/platform resource constraints to prioritize work; this clock grants no budget or scientific approval."},
        "meaning": "Prior reasoning is attributed work, not scientific truth. Read originals and revise as needed. No mandatory research stages or approval authority."}
    from nodes.writing.tools.w_measurements import saved_measurement_groups
    groups = saved_measurement_groups(ctx.state)
    if groups:
        navigation["saved_measurements"] = {"groups": groups,
            "use": "Open and replay an existing group with render_manuscript(analysis={group: NAME}) or run_measurements(group=NAME). The record alone does not verify a calculation."}
    content = json.dumps(frame_payload(navigation, via="resources",
        source="research workspace: prior reasoning and actual evidence identities"), ensure_ascii=False)
    from core.research_continuation import is_direct_research_owner, status_instruction
    if is_direct_research_owner(ctx.state) and ctx.state.hook_state.get("continuous_loop"):
        content = status_instruction() + "\n" + content
    return framework_notice(content)


register_loop_hook(LoopHook(name="research_continuity", on_turn_start=_context,
    context_slot="research_continuity"))


async def _end(ctx, result):
    """Final facts reach the caller even when a model's final prose omits them."""
    from nodes.writing.completion import writing_delivery_observations
    work = read_workspace(ctx.state)
    try:
        delivery = await writing_delivery_observations(ctx.state)
    except Exception as exc:
        delivery = {"observation_status": "unavailable", "error": type(exc).__name__}
    facts = {"owner_run_id": ctx.state.run_id,
        "last_local_calculation": ctx.state.hook_state.get("last_local_calculation"),
        "issue_states": work["issue_states"],
        "needs_reassessment": _pending_reassessment(work),
        "uninterpreted_work": [k for k, row in work["records"].items() if row.get("interpretation_pending")],
        "manuscript_changed_since_response": [k for k, row in work["records"].items()
                                               if row.get("manuscript_changed_since_response")],
        "delivery": delivery, "scientific_approval_implied": False,
        "meaning": "Observed work/output identities, not permission to deliver or proof of scientific correctness."}
    path = Path(ctx.state.root) / "research_completion_observation.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(facts, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)
    ctx.state.hook_state["research_completion_observation"] = facts
    ctx.state.append_transcript("research_work_observed", **facts)


def _response(ctx, _response):
    from core.research_continuation import consume_feedback
    consume_feedback(ctx.state, ctx.messages)


register_loop_hook(LoopHook(name="research_delivery_observation", on_llm_response=_response, on_end=_end))
