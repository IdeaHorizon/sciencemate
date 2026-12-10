"""An App-submitted wall-clock budget shared by a task and its children."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone

# asyncio's timer clock can stop during system sleep. Use it only to schedule
# the next UTC observation, never as the clock that owns a research deadline.
_UTC_RECHECK_S = 1.0


class ResearchTimeExpired(Exception):
    """New research would consume the time reserved for returning existing work."""


def remaining(state, *, until="closeout_at") -> float | None:
    contract = getattr(state, "research_deadline", None)
    if contract is None:
        return None
    return (datetime.fromisoformat(contract[until]) - datetime.now(timezone.utc)).total_seconds()


def closing(state) -> bool:
    seconds = remaining(state)
    return seconds is not None and seconds <= 0


@asynccontextmanager
async def wall_window(state, *, until="closeout_at", reserve_seconds=0.0):
    seconds = remaining(state, until=until)
    if seconds is None:
        yield
        return
    if seconds <= reserve_seconds:
        raise ResearchTimeExpired()
    loop = asyncio.get_running_loop()
    window = asyncio.timeout(None)
    check = None

    def recheck():
        nonlocal check
        left = remaining(state, until=until)
        if left is not None:
            if left <= reserve_seconds:
                window.reschedule(loop.time())
            else:
                check = loop.call_later(min(left - reserve_seconds, _UTC_RECHECK_S), recheck)

    try:
        async with window:
            check = loop.call_later(min(seconds - reserve_seconds, _UTC_RECHECK_S), recheck)
            yield
    except TimeoutError:
        if not window.expired():
            raise
        raise ResearchTimeExpired() from None
    finally:
        if check is not None:
            check.cancel()
    left = remaining(state, until=until)
    if left is not None and left <= reserve_seconds:
        raise ResearchTimeExpired()


model_window = wall_window


def closeout_text(state) -> str:
    contract = state.research_deadline
    if contract.get("language") == "en":
        return (f"This task has reached closeout for its {contract['deadline_at']} deadline. "
                "The requested work is incomplete. Outstanding checks remain unverified.")
    return (f"本次任务已进入收尾，截止时间为 {contract['deadline_at']}。"
            "委托工作未全部完成，尚未完成的检查仍未核实。")


def _issued_by_this_task(state, item) -> bool:
    """Match the actual version's producing run to its binding at the time of save."""
    import json
    from pathlib import Path

    producer = item.produced_by_run_id
    if not producer or producer != Path(producer).name or producer in {".", ".."}:
        return False
    issued = datetime.fromisoformat(item.created_at)
    if issued < datetime.fromisoformat(state.research_deadline["accepted_at"]):
        return False
    owner = None
    with (state.root.parent / producer / "transcript.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("event") not in {"run_start", "platform_request_start"}:
                continue
            if datetime.fromisoformat(event["at"]) > issued:
                break
            if event.get("session_id") == state.session_id:
                owner = event.get("research_deadline")
    return owner == state.research_deadline


def observed_closeout(state) -> str:
    import json
    from pathlib import Path
    from core.catalog import build

    reply = closeout_text(state)
    workspace = getattr(state, "project_worktree", None)
    if not workspace:
        return reply
    try:
        candidates = build(Path(workspace))
    except (OSError, ValueError, TypeError) as exc:
        state.append_transcript("research_deadline_catalog_unavailable", error=str(exc)[:300])
        return reply
    lines = []
    jobs = []
    for item in candidates:
        if not item.is_deliverable and item.kind != "job_submission":
            continue
        try:
            if not _issued_by_this_task(state, item):
                continue
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if item.kind == "job_submission":
            from nodes.experiment.tools.resource_manager import closeout_job_observation
            try:
                receipt = json.loads((Path(workspace) / item.record_path).read_text())
                fact = closeout_job_observation(state.root.parent / item.produced_by_run_id, receipt)
                if fact:
                    jobs.append(f"- {fact}")
            except (OSError, ValueError, TypeError, KeyError) as exc:
                state.append_transcript("research_deadline_job_unavailable",
                                        record_path=item.record_path, error_type=type(exc).__name__)
        if not item.is_deliverable:
            continue
        for path in item.files or [item.record_path]:
            if (Path(workspace) / path).is_file():
                lines.append(f"- [{Path(path).name}]({path}) · {item.artifact_id} v{item.version}")
    if lines:
        title = "Registered outputs from this task" if state.research_deadline.get("language") == "en" else "本次任务已登记的文件"
        reply += "\n\n" + title + "\n" + "\n".join(lines)
    if jobs:
        title = ("Recorded job observations" if state.research_deadline.get("language") == "en"
                 else "本次任务的作业观测")
        reply += "\n\n" + title + "\n" + "\n".join(jobs)
    return reply


async def expired_node_result(state, harness, messages):
    from core.agent_loop import LoopResult

    if state.node_type == "writing":
        from nodes.writing.agent_loop import export_at_research_deadline
        await export_at_research_deadline(state, harness)
    state.append_transcript("research_deadline_reached", **state.research_deadline)
    result = LoopResult(closeout_text(state), int(state.hook_state.get("_current_turn") or 0),
                        messages=messages, status="incomplete", terminal_cause="research_deadline")
    if state.node_type == "_reviewer":
        from nodes._reviewer.hooks import land_at_deadline
        land_at_deadline(state, harness, messages, result)
    return result


async def finish_session(state, messages) -> str:
    """Close unanswered offers only in this task. Physical ownership stays in its native ledger."""
    import json
    from core.executor import finalize_run
    from core.llm import LLMMessage
    from core.pause import clear_pause, list_paused
    from shared.tools.run_node import finish_background_continuation

    for ctx in sorted(list_paused(), key=lambda ctx: ctx.state.depth, reverse=True):
        if ctx.state is not state and not state.execution.contains(ctx.state.execution):
            continue
        if ctx.state.research_deadline != state.research_deadline:
            continue
        for index, msg in enumerate(ctx.messages):
            if msg.role == "tool" and msg.tool_call_id == ctx.pending_tool_call_id:
                ctx.messages[index] = LLMMessage(role="tool", name=msg.name, tool_call_id=msg.tool_call_id,
                    content=json.dumps({"status": "incomplete", "reason": "research_deadline",
                                        "answer_applied": False}))
        ctx.state.append_transcript("pause_expired", pending_tool_call_id=ctx.pending_tool_call_id)
        (ctx.state.root / "pause_pending.json").unlink(missing_ok=True)
        clear_pause(ctx.run_id)
        if ctx.state.depth:
            candidate = await expired_node_result(ctx.state, ctx.harness, ctx.messages)
            summary = await finalize_run(ctx.state, ctx.harness, candidate, None,
                                         depth=ctx.state.depth, sub_run_id=ctx.state.sub_run_id)
            if summary.get("status") != "suspended":
                finish_background_continuation(ctx.run_id, summary)

    reply = observed_closeout(state)
    state.append_transcript("research_deadline_reached", **state.research_deadline)
    messages.append(LLMMessage(role="assistant", content=reply))
    return reply
