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


def research_window_notice(state):
    """Share the existing cutoff with the decision maker and the running experiment."""
    window = getattr(state, "research_deadline", None)
    if (not window or not window.get("accepted_at") or not window.get("closeout_at")
            or state.node_type not in {"_orchestrator", "experiment"}):
        return
    left = remaining(state)
    span = (datetime.fromisoformat(window["closeout_at"])
            - datetime.fromisoformat(window["accepted_at"])).total_seconds()
    if left <= 0 or left > span / 2:
        return
    late = left <= span / 5
    marker = [window["closeout_at"], late]
    if state.hook_state.get("_research_window_notice") == marker:
        return
    state.hook_state["_research_window_notice"] = marker
    if window.get("language") == "en":
        priority = ("Verify and deliver supported results. Keep unresolved explanations provisional." if late else
                    "Preserve reproducible findings first. Check what the next test would rule out. "
                    "If parameter changes cannot discriminate, change the test or narrow the claim.")
        return (f"About {int(left)} seconds of research time remain across the whole assignment. "
                f"{priority} Respect scope, read-only limits and running jobs.")
    priority = ("优先核对并交付已成立的结果，未区分的解释保留为假设。" if late else
                "先保存用户需要的可复算结果。下一项测试能排除什么？仅换参数无法区分时，换检验或收窄主张。")
    return f"本次研究全流程距预留收尾时间约 {int(left)} 秒。{priority}遵守原委托、只读限制和在途作业。"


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
        return f"Work stopped at the task cutoff ({contract['deadline_at']})."
    return "这次研究没能在时限内全部完成。"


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


def _task_activity(state, english):
    """Name the last observed handoff inside this session's bound task."""
    import json
    path = state.transcript_path
    bound = False
    last = None
    handoffs = ("subagent_call_start", "subagent_call_end", "subagent_call_paused")
    events = ("platform_request_start", "run_start", *handoffs, "child_workspace_changed")
    changed = {}
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not any(f'"{kind}"' in line for kind in events):
                    continue
                row = json.loads(line)
                kind = row.get("event")
                if row.get("session_id") != state.session_id:
                    continue
                if kind in events[:2]:
                    bound = row.get("research_deadline") == state.research_deadline
                    if not bound:
                        last = None
                        changed.clear()
                elif bound and kind in handoffs and row.get("child_node_type"):
                    last = (kind, row["child_node_type"])
                elif bound and kind == "child_workspace_changed":
                    for name in row.get("paths") or []:
                        if isinstance(name, str):
                            changed[name] = None
    except (OSError, ValueError):
        return "", []
    if not last:
        return "", list(changed)
    kind, node = last
    verbs = {"subagent_call_start": ("已派发", "dispatched"), "subagent_call_end": ("已返回", "returned"),
             "subagent_call_paused": ("已暂停", "paused")}
    status = verbs[kind][int(english)]
    if english:
        brief = f" Last recorded step: {node} ({status})."
    else:
        stage = {"writing": "写稿", "_reviewer": "审稿", "analysis": "研究设计",
                 "experiment": "实验", "literature": "查阅文献", "derivation": "推导"}.get(node)
        brief = f"最后处理的是{stage}。" if stage else ""
        if stage and kind == "subagent_call_paused":
            brief = f"{stage}已经暂停。"
    return brief, list(changed)


def _available_working_files(workspace, changed):
    from pathlib import Path
    from core.closing_manifest import _presentability_rank, _relative_to_workspace
    from core.secrets import is_sensitive_path
    from core.project_workspace import BOOKKEEPING, classify_project_path

    paths = set()
    for name in changed:
        path = _relative_to_workspace(name, workspace)
        if (path and not any(part.startswith(".") for part in Path(path).parts)
                and not is_sensitive_path(path) and classify_project_path(path) != BOOKKEEPING
                and (workspace / path).is_file()):
            paths.add(path)
    return sorted(paths, key=_presentability_rank)[:4]


def observed_closeout(state) -> str:
    import json
    from pathlib import Path
    from core.catalog import build

    from core.coordinator_update import public_finding

    # Use only what the coordinator has already said for this task. The time
    # reserved for returning files must never start a new model call.
    reply = closeout_text(state)
    if getattr(state, "node_type", None) == "_orchestrator":
        finding = public_finding(state)
        if finding:
            reply = finding + "\n\n" + reply
    workspace = getattr(state, "project_worktree", None)
    english = state.research_deadline.get("language") == "en"
    activity, changed = _task_activity(state, english)
    unavailable = " The output record could not be verified." if english else " 当前无法核实交付记录。"
    if not workspace or not Path(workspace).is_dir():
        return reply + activity + unavailable
    try:
        candidates = build(Path(workspace))
    except (OSError, ValueError, TypeError) as exc:
        state.append_transcript("research_deadline_catalog_unavailable", error=str(exc)[:300])
        return reply + activity + unavailable
    lines = []
    jobs = []
    unknown_owner = False
    for item in candidates:
        if not item.is_deliverable and item.kind != "job_submission":
            continue
        try:
            if not _issued_by_this_task(state, item):
                continue
        except (OSError, ValueError, TypeError, KeyError):
            unknown_owner = True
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
        from core.review_observations import review_status_text
        detail = review_status_text(item.independent_review, english) if item.independent_review else ""
        paths = item.files or [item.record_path]
        for index, path in enumerate(paths):
            if (Path(workspace) / path).is_file():
                lines.append(f"- [{Path(path).name}]({path}) · v{item.version}"
                             + (f" · {detail}" if detail and index == 0 else ""))
    if not lines or english:
        reply += activity
    if lines:
        title = "Registered outputs from this task" if english else "已保存的文件"
        reply += "\n\n" + title + "\n" + "\n".join(lines)
    if jobs:
        title = ("Recorded job observations" if state.research_deadline.get("language") == "en"
                 else "本次任务的作业观测")
        reply += "\n\n" + title + "\n" + "\n".join(jobs)
    if not lines:
        paths = _available_working_files(Path(workspace), changed)
        if paths:
            title = ("Files changed during this task, available in the workspace" if english
                     else "本轮改动过、目前可打开的工作文件")
            reply += "\n\n" + title + "\n" + "\n".join(f"- [{Path(p).name}]({p})" for p in paths)
    if not lines and not jobs:
        if unknown_owner:
            return reply + unavailable
        separator = "\n\n" if paths else " "
        return reply + separator + ("No registered output was found for this task." if english else "本轮未查到已登记的交付文件。")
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
