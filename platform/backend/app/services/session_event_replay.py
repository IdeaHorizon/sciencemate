"""后端不在的那段时间里，worker 说过的话，补回来（RFC 异步运行时 P0-3）。

## 这个模块存在之前发生了什么

`session_event_log.read_events` 连同它的跨进程测试在 2026-08-18 就写好了，
worker 也一直在往 `events.jsonl` 落盘。但全后端**没有一个生产调用点** ——
读的那一半有库、有测试、没有调用方。于是 P0-3 的验收判据（"事件无丢失无
重复，byte_offset 对账"）在生产路径上从来没有兑现过，而测试全绿。

「机制存在但没接到路径」第 N 次。这个文件就是那条路径。

## 补的是什么、不补什么

补**持久事实**：transcript 包装事件 —— 它们是研究本身留下的痕迹，恢复之后
库里必须有。走的是与实时路径**同一个**函数（`ingest_transcript_wrapper`），
不另写一份摄取。

不补**转瞬即逝的东西**：token 流、进度百分比。它们是给当时盯着屏幕的人看的，
补回来只会在时间线上塞进一堆早已过期的噪音。

## 先认请求，再看断点

`events.jsonl` 跨 run 追加。恢复时只认正在接回的 RPC，不能把上次遗漏、
换盘后文件身份变化的记录交给当前 run。子节点也跟随外层 RPC，插话会改变
原生记录的 submission_id，答复则会为同一 run 开一个新的 RPC。

断点仅是已经核对过的连续前缀。每页的源记录先逐条提交，最后才保存断点。
崩溃时断点可以落后，重读由源记录键去重。实时写入可能跳过缺口，不能推进断点。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution import ExecutionEvent, Run
from app.services.execution_ingest import ExecutionIngestService, IngestContext
from app.services.harness_transcript_ingest import (
    commit_transcript_wrapper,
    file_identity_of,
    ingest_transcript_wrapper,
    resolve_wrapper,
)
from app.services.session_event_log import (
    EVENT_BATCH_BYTES,
    emitted_since,
    journal_cursor,
    previous_turn_end,
    read_events,
    resume_offset,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReplayReport:
    """一次补齐的**见证**：做了什么、跳过了什么、有没有读到坏行。"""

    #: 事件文件在不在。不在 = 这个 worker 没落过盘（老版本），不是错误。
    events_file: bool = False
    #: 扫过的记录条数。
    scanned: int = 0
    #: 真正补进库的条数。
    ingested: int = 0
    #: 源记录已经存在而跳过的条数。
    already_known: int = 0
    #: JSON 解析失败的行数（见证，不是故障）。
    malformed: int = 0
    #: 摄取失败；停止本轮补录，保留已提交记录，下一轮重试缺口。
    failed: int = 0
    #: 日志中不属于当前请求的 transcript 数，不算补录失败。
    skipped: int = 0

    @property
    def worth_logging(self) -> bool:
        return bool(self.ingested or self.failed or self.malformed)


async def _known_source_positions(
    db: AsyncSession,
    context: IngestContext,
    positions: set[int],
) -> set[tuple[str, int]]:
    """这个 session 已经提交过哪些源记录位置。

    按 **session** 而不是按 run 取：`events.jsonl` 是会话级的，里面躺着这个
    会话历次 turn 的包装事件。只看当前 run 的记录，历史那些会被当成"没摄过"
    重新摄一遍 —— 而摄取的幂等键含 run_id，换个 run_id 就不会被挡住，结果是
    同一段历史在库里出现两次、挂在错误的 run 名下。
    """
    rows = await db.execute(
        select(ExecutionEvent.file_identity, ExecutionEvent.byte_offset)
        .where(
            ExecutionEvent.tenant_id == context.tenant_id,
            ExecutionEvent.workspace_id == context.workspace_id,
            ExecutionEvent.project_id == context.project_id,
            ExecutionEvent.session_id == context.session_id,
            ExecutionEvent.file_identity.is_not(None),
            ExecutionEvent.byte_offset.in_(positions),
        )
        .distinct()
    )
    return {
        # Narration, standby events and rejection witnesses can be the only
        # stored projection. All suffixes follow the physical device:inode.
        (str(identity).partition("#")[0], int(offset))
        for identity, offset in rows.all()
        if identity is not None and offset is not None
    }


async def replay_missed_events(
    db: AsyncSession,
    *,
    service: ExecutionIngestService,
    context: IngestContext,
    events_path: Path | str,
    request_id: str = "",
    run_created_at: datetime | None = None,
) -> ReplayReport:
    """把 `events_path` 里还没进库的 transcript 记录补进来。

    幂等：跳过确实已提交的源记录，不把较大的 offset 当成完整前缀的证明。
    """
    path = Path(events_path)
    if not path.is_file():
        return ReplayReport(events_file=False)

    # A live reader is already registered. Do not chase an ever-growing journal.
    end = path.stat().st_size
    requests = (
        (request_id,)
        if request_id
        else (
            f"turn-{context.run_id}",
            f"unattended-{context.run_id}",
        )
    )
    scope = (
        Run.id == context.run_id,
        Run.tenant_id == context.tenant_id,
        Run.workspace_id == context.workspace_id,
        Run.project_id == context.project_id,
        Run.session_id == context.session_id,
    )
    journal = file_identity_of(path)
    saved = await db.scalar(select(Run.replay_cursor).where(*scope)) if request_id else None
    offset = resume_offset(path, request_id, saved)
    if not offset:
        offset = await asyncio.to_thread(previous_turn_end, path, request_id, run_created_at)
    harness_states: dict[str, dict] = {}
    scanned = ingested = already_known = skipped = malformed = failed = 0

    async def checkpoint(position: int) -> None:
        if not request_id or not position:
            return
        cursor = journal_cursor(path, request_id, position)
        if cursor is None or cursor["file"] != journal:
            raise RuntimeError("Worker journal changed during replay")
        # Never imply research activity by maintaining a recovery hint.
        await db.execute(
            update(Run)
            .where(*scope)
            .values(replay_cursor=cursor, updated_at=Run.updated_at)
            .execution_options(synchronize_session=False)
        )
        await db.commit()

    def belongs(record: dict) -> bool:
        rpc = record.get("request_id")
        if rpc not in (None, ""):
            return rpc in requests
        return run_created_at is None or emitted_since(
            record.get("at") or record["event"].get("at"), run_created_at
        )

    while offset < end:
        batch = await asyncio.to_thread(
            read_events,
            path,
            offset=offset,
            max_bytes=min(EVENT_BATCH_BYTES, end - offset),
        )
        if batch.truncated or file_identity_of(path) != journal:
            failed += 1
            break
        malformed += batch.malformed
        if batch.offset <= offset:
            # A partial tail stays pending. A full page with no newline
            # cannot be skipped or treated as successful replay.
            if end - offset >= EVENT_BATCH_BYTES:
                failed += 1
            break
        # Each query is bounded by this page, even for a multi-year session.
        page: list[tuple[dict, int]] = []
        for record, position in zip(batch.events, batch.ends, strict=True):
            scanned += 1
            if record.get("type") != "transcript" or not isinstance(record.get("event"), dict):
                continue
            if not belongs(record):
                skipped += 1
                continue
            page.append((record, position))

        for start in range(0, len(page), 256):
            rows = page[start : start + 256]
            positions = {
                row.get("byte_start", 0)
                for row, _ in rows
                if type(row.get("byte_start", 0)) is int and 0 <= row.get("byte_start", 0) < 2**63
            }
            known = await _known_source_positions(db, context, positions)
            for record, position in rows:
                try:
                    transcript_path, byte_start, _ = resolve_wrapper(
                        record,
                        project_id=context.project_id,
                        session_id=context.session_id,
                    )
                    source = (file_identity_of(transcript_path), byte_start)
                    if source in known:
                        already_known += 1
                    else:
                        outcomes = []
                        native = await commit_transcript_wrapper(
                            db,
                            ingest=ingest_transcript_wrapper,
                            service=service,
                            context=context,
                            event=record,
                            harness_states=harness_states,
                            run_created_at=run_created_at,
                            wait_for_writer=True,
                            outcomes=outcomes,
                        )
                        if native is None or (outcomes and not outcomes[-1].emitted_event_ids):
                            skipped += 1
                        elif outcomes and outcomes[-1].duplicate:
                            already_known += 1
                        else:
                            ingested += 1
                            known.add(source)
                except Exception:
                    await db.rollback()
                    logger.exception(
                        "Cannot replay worker fact (run=%s journal_end=%s)",
                        context.run_id,
                        position,
                    )
                    failed += 1
                    break
                offset = position
            if failed:
                break
            if start + len(rows) < len(page):
                await checkpoint(offset)
            await asyncio.sleep(0)
        if not failed:
            offset = batch.offset
        await checkpoint(offset)
        if failed:
            break
    return ReplayReport(
        events_file=True,
        scanned=scanned,
        ingested=ingested,
        already_known=already_known,
        skipped=skipped,
        malformed=malformed,
        failed=failed,
    )
