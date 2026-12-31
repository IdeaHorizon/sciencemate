"""Read one public, committed event for the addressed turn. No worker access."""

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution import EventVisibility, ExecutionEvent, Run, SessionProjection
from app.services.execution_presentation import presentation_event
from app.services.user_interface import Language, say, spoken

# Event payloads can include arguments, child notes and diagnostics. Only
# coordinator speech may be quoted; everything else uses the event kind.
_ACTIVITY = {
    "node.dispatched": {"zh": "已分派工作。", "en": "Work was delegated."},
    "agent.message": {"zh": "已记录执行进展。", "en": "An execution update was recorded."},
    "orchestrator.said": {"zh": "已记录进展。", "en": "An update was recorded."},
    "step.started": {"zh": "已开始一个步骤。", "en": "A step started."},
    "step.progress": {"zh": "当前步骤有新进展。", "en": "The current step has an update."},
    "step.failed": {"zh": "一个步骤失败。", "en": "A step failed."},
    "step.completed": {"zh": "已完成一个步骤。", "en": "A step completed."},
    "tool.started": {"zh": "已开始调用工具。", "en": "A tool call started."},
    "tool.progress": {"zh": "工具执行有新进展。", "en": "A tool reported progress."},
    "tool.long_running": {"zh": "工具仍在执行。", "en": "A tool call was still running."},
    "tool.retrying": {"zh": "正在重试工具调用。", "en": "A tool call was retried."},
    "tool.failed": {"zh": "一次工具调用失败。", "en": "A tool call failed."},
    "tool.completed": {"zh": "已完成一次工具调用。", "en": "A tool call completed."},
    "task.created": {"zh": "已创建任务。", "en": "A task was created."},
    "task.started": {"zh": "已启动任务。", "en": "A task started."},
    "task.updated": {"zh": "已更新任务。", "en": "A task was updated."},
    "task.completed": {"zh": "已完成一项任务。", "en": "A task completed."},
    "task.blocked": {"zh": "一项任务受阻。", "en": "A task was blocked."},
    "artifact.created": {"zh": "已生成一份成果。", "en": "An artifact was created."},
    "artifact.versioned": {"zh": "已生成新版成果。", "en": "A new artifact version was saved."},
    "artifact.frozen": {"zh": "已冻结成果版本。", "en": "An artifact version was frozen."},
    "research.checkpoint": {"zh": "已保存研究进展。", "en": "A research checkpoint was saved."},
    "run.parked": {"zh": "执行已暂挂。", "en": "Execution was parked."},
    "run.blocked": {"zh": "执行受阻。", "en": "Execution was blocked."},
    "run.status_unknown": {"zh": "执行状态待确认。", "en": "Execution status is unconfirmed."},
    "run.resumed": {"zh": "执行已恢复。", "en": "Execution resumed."},
    "run.retrying": {"zh": "执行正在重试。", "en": "Execution was retried."},
    "run.recovering": {"zh": "正在恢复执行。", "en": "Execution recovery started."},
    "run.completed": {"zh": "执行已完成。", "en": "Execution completed."},
    "run.failed": {"zh": "执行失败。", "en": "Execution failed."},
    "run.incomplete": {"zh": "执行未完成。", "en": "Execution ended incomplete."},
    "run.cancelled": {"zh": "执行已取消。", "en": "Execution was cancelled."},
}


async def progress_answer(
    db: AsyncSession, session: SessionProjection, run_id: str, lang: Language
) -> str:
    root = await db.scalar(
        select(Run.id).where(
            Run.id == run_id,
            Run.session_id == session.session_id,
            Run.project_id == session.project_id,
            Run.tenant_id == session.tenant_id,
            Run.workspace_id == session.workspace_id,
            Run.parent_run_id.is_(None),
        )
    )
    if not root:
        raise HTTPException(
            409,
            say(
                {
                    "zh": "没有找到这个会话中的指定轮次。",
                    "en": "Unknown turn in this session.",
                },
                lang,
            ),
        )

    event = await db.scalar(
        select(ExecutionEvent)
        .where(
            ExecutionEvent.tenant_id == session.tenant_id,
            ExecutionEvent.workspace_id == session.workspace_id,
            ExecutionEvent.project_id == session.project_id,
            ExecutionEvent.session_id == session.session_id,
            or_(ExecutionEvent.run_id == root, ExecutionEvent.parent_run_id == root),
            ExecutionEvent.visibility.in_((EventVisibility.SUMMARY, EventVisibility.STANDARD)),
            ExecutionEvent.kind.in_(_ACTIVITY),
        )
        .order_by(ExecutionEvent.sequence.desc())
        .limit(1)
    )
    if event is None:
        return say(
            {
                "zh": "本轮还没有可确认的新进展。查询不会打断正在执行的任务。",
                "en": "No progress to report yet. This check does not interrupt the task.",
            },
            lang,
        )

    kind, payload = presentation_event(event.kind, event.source or {}, event.payload or {})
    label = say(
        {"zh": "最近记录于 {at}", "en": "Last recorded {at}"},
        lang,
        at=event.occurred_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
    )
    # Older steps share the root ID. Even an apparent utterance in a step
    # can be a child note, and completion of a step does not finish the turn.
    if event.parent_run_id or event.run_id != root:
        subject = say({"zh": "子任务", "en": "Subtask"}, lang)
    elif payload.get("stepId"):
        subject = say({"zh": "当前步骤", "en": "Current step"}, lang)
    else:
        subject = say({"zh": "本轮", "en": "This turn"}, lang)
        statement = spoken(payload.get("text"), lang)
        public_update = kind == "orchestrator.said" or (
            kind == "agent.message"
            and (event.source or {}).get("rawEvent") == "coordinator_update"
            and payload.get("nodeType") in (None, "_orchestrator", "orchestrator", "project_chat")
        )
        if (
            public_update
            and not payload.get("previewOnly")
            and isinstance(statement, str)
            and statement.strip()
        ):
            return f"{label} · {statement.strip()}"
    return f"{label} · {subject} · {say(_ACTIVITY[kind], lang)}"
