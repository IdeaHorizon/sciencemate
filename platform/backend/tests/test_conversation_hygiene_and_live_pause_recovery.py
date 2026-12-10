"""Regression tests for conversation hygiene & live pause recovery (52faf45d incident)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.execution import ExecutionEvent, Run, RunStatus, SessionMessage, SessionProjection
from app.services import run_failures
from app.services.local_execution import _display_content_for_choice_answer
from app.services.sessions import _pending_approval, append_session_message


@pytest.mark.asyncio
async def test_duplicate_assistant_offer_message_is_deduplicated(db_session) -> None:
    session = SessionProjection(
        tenant_id=settings.runtime_tenant_id,
        workspace_id="ws-1",
        project_id="proj-1",
        session_id="sess-offer-dedup",
        initiating_user_id="user-1",
        title="Dedup",
    )
    db_session.add(session)
    await db_session.flush()

    first = await append_session_message(
        db_session,
        session_id="sess-offer-dedup",
        role="assistant",
        content="你想往哪个方向做？",
        actor_user_id=None,
        command_id="cmd-1",
        run_id="run-1",
        offer_id="offer-xyz",
    )
    # Rejoin path writes the same offer_id with command_id=None.
    second = await append_session_message(
        db_session,
        session_id="sess-offer-dedup",
        role="assistant",
        content="你想往哪个方向做？",
        actor_user_id=None,
        command_id=None,
        run_id="run-1",
        offer_id="offer-xyz",
    )
    assert second.id == first.id
    rows = (
        await db_session.scalars(
            select(SessionMessage).where(SessionMessage.session_id == "sess-offer-dedup")
        )
    ).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_live_worker_pause_body_survives_a_rejected_resume_event(db_session) -> None:
    """52faf45d shape: seq 255 run.paused + seq 258 run.resumed (from rejected attempt),
    while the live worker still reports live_offer_id pending.
    """
    offer_id = "orchestrator__p__session__s:qabad448a:obdd6d038"
    run = Run(
        id="run-live-pause",
        tenant_id=settings.runtime_tenant_id,
        workspace_id="ws-1",
        project_id="proj-1",
        session_id="sess-live-pause",
        status=RunStatus.FAILED.value,
        summary={
            "pause": {
                "question": "你想往哪个方向做？",
                "options": ["记忆评测与投毒防御", "Agent 可靠性统计"],
                "offer_id": offer_id,
            }
        },
    )
    db_session.add(run)
    db_session.add_all([
        ExecutionEvent(
            id="ev-pause-255",
            tenant_id=settings.runtime_tenant_id,
            workspace_id="ws-1",
            project_id="proj-1",
            session_id="sess-live-pause",
            run_id="run-live-pause",
            sequence=255,
            occurred_at=datetime(2026, 12, 9, 23, 43, 6, tzinfo=UTC),
            origin="raw_transcript",
            visibility="standard",
            adapter_version="1",
            kind="run.paused",
            payload={
                "reason": "waiting_human",
                "prompt": "你想往哪个方向做？",
                "context": "文献扫描已完成，13 个方向里三个是空白区。",
                "options": ["记忆评测与投毒防御", "Agent 可靠性统计"],
                "optionDetails": [
                    {"id": "option_1", "label": "记忆评测与投毒防御", "description": "高性价比", "recommended": True},
                    {"id": "option_2", "label": "Agent 可靠性统计", "description": "算力友好", "recommended": False},
                ],
                "offer": {"offer_id": offer_id, "decision_id": "dec-1"},
                "pauseKind": "structured_question",
            },
        ),
        ExecutionEvent(
            id="ev-resume-258",
            tenant_id=settings.runtime_tenant_id,
            workspace_id="ws-1",
            project_id="proj-1",
            session_id="sess-live-pause",
            run_id="run-live-pause",
            sequence=258,
            occurred_at=datetime(2026, 12, 10, 0, 5, 27, tzinfo=UTC),
            origin="app_command",
            visibility="standard",
            adapter_version="1",
            kind="run.resumed",
            payload={"attemptNo": 2},
        ),
    ])
    await db_session.flush()

    # Without live worker confirmation, resumed hides the old pause (safety invariant preserved).
    assert await _pending_approval(db_session, run=run, consult_history=True, live_offer_id=None) is None

    # With live worker confirmation on the exact offer_id, the full 5-option pause body is recovered.
    recovered = await _pending_approval(
        db_session, run=run, consult_history=True, live_offer_id=offer_id,
    )
    assert recovered is not None
    assert recovered["offerId"] == offer_id
    assert recovered["prompt"] == "你想往哪个方向做？"
    assert len(recovered["optionDetails"]) == 2


def test_choice_answer_persists_human_label_instead_of_blank_bubble() -> None:
    summary = {
        "pause": {
            "option_details": [
                {"id": "option_1", "label": "记忆评测与投毒防御"},
                {"id": "option_2", "label": "Agent 可靠性统计"},
            ]
        }
    }
    assert _display_content_for_choice_answer(
        "", {"offer_id": "o1", "choice_id": "option_1"}, summary, "zh"
    ) == "记忆评测与投毒防御"
    assert _display_content_for_choice_answer(
        "顺便补一下 ICLR 2025", {"offer_id": "o1", "choice_id": "option_1"}, summary, "zh"
    ) == "记忆评测与投毒防御\n\n顺便补一下 ICLR 2025"
    assert _display_content_for_choice_answer(
        "", {"offer_id": "o1", "choice_id": "proceed"}, {}, "zh"
    ) == "接受并继续"


def test_sandbox_authorization_mismatch_has_actionable_user_copy() -> None:
    copy = run_failures.copy_for("sandbox_authorization_mismatch", lang="zh")
    assert "运行模式" in copy["title"]
    assert copy["retryable"] is True
