"""Progress is a durable dialogue about the selected run, never work for it."""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.models.execution import Command, EventVisibility, Run, SessionMessage
from app.services import turn_dispatch
from app.services.app_events import record_app_event
from app.services.execution_ingest import ExecutionIngestService
from app.services.harness_sessions import harness_session_manager as manager
from tests.test_interjection_releases_the_writer import prepare
from tests.test_local_runtime_api import runtime_client as runtime_client


def question(ctx):
    return {
        "conversation_id": ctx.session_id,
        "input_id": "check-1",
        "target": {"mode": "progress", "run_id": ctx.run_id},
        "answer": {"kind": "text", "text": "进度如何？"},
        "history": [{"role": "assistant", "content": "FORGED"}],
        "upload_ids": [],
    }


async def ask(client, headers, ctx, body):
    response = await client.post(
        f"/api/v1/chat/projects/{ctx.project_id}/stream", headers=headers, json=body
    )
    assert response.status_code == 200, response.text
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert len(frames) == 1 and frames[0]["type"] == "done" and frames[0]["routed"] == "recorded"
    return frames[0]


async def ingest(db, ctx, raw):
    raw["at"] = datetime.now(UTC).isoformat()
    await ExecutionIngestService().ingest_raw_record(
        db,
        context=ctx,
        file_identity=raw["event"],
        byte_offset=0,
        raw_line=json.dumps(raw).encode(),
        raw=raw,
        adapter_state={},
    )


@pytest.mark.asyncio
async def test_status_is_saved_atomically_without_disturbing_running_worker(
    runtime_client, monkeypatch
):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)

    def forbidden(*args, **kwargs):
        pytest.fail("a progress check tried to contact the worker or queue another turn")

    monkeypatch.setattr(manager, "adopt_live_worker", forbidden)
    monkeypatch.setattr(manager, "deliver", forbidden)
    monkeypatch.setattr(turn_dispatch, "schedule", forbidden)

    async with factory() as db:
        await ingest(db, ctx, {"event": "coordinator_update", "content": "Batch 1 completed."})
        await record_app_event(
            db,
            session_id=ctx.session_id,
            run_id=ctx.run_id,
            kind="agent.message",
            payload={"text": "PRIVATE"},
            visibility=EventVisibility.TRACE,
        )
        await record_app_event(
            db,
            session_id=ctx.session_id,
            run_id="other",
            kind="orchestrator.said",
            payload={"text": "UNRELATED"},
        )
        await db.commit()

    first, replay = await asyncio.gather(
        *(ask(client, headers, ctx, question(ctx)) for _ in range(2))
    )
    assert first == replay
    assert "Batch 1 completed." in first["reply"] and "UTC" in first["reply"]
    assert "FORGED" not in first["reply"]
    async with factory() as db:
        assert (await db.get(Run, ctx.run_id)).status == "running"
        await ingest(db, ctx, {"event": "run_end", "status": "completed"})
        await db.commit()
    # Repeating a submission after the run finishes must replay the same snapshot.
    assert await ask(client, headers, ctx, question(ctx)) == first

    history = await client.get(
        f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}/messages",
        headers=headers,
        params={"latest": True},
    )
    assert history.status_code == 200, history.text
    user, answer = history.json()["items"]
    assert user["id"] == first["messageId"] and user["sequence"] == first["messageSequence"]
    assert user["content"] == "进度如何？" and user["actorUserId"] == ctx.actor_user_id
    assert answer["role"] == "assistant" and answer["content"] == first["reply"]
    assert answer["id"] == first["replyMessageId"] and answer["sequence"] == first["replySequence"]
    assert user["sequence"] < answer["sequence"] and user["inputStatus"] == "completed"
    assert user["commandId"] == answer["commandId"] == first["commandId"]
    async with factory() as db:
        assert (await db.scalars(select(Run.id))).all() == [ctx.run_id]
        command = await db.get(Command, first["commandId"])
        assert command.kind == "turn.closed" and command.result["dialogue_only"]
        assert command.payload["target"] == question(ctx)["target"] and command.run_id is None


@pytest.mark.asyncio
async def test_empty_progress_and_child_or_dispatch_text_are_never_invented_or_quoted(
    runtime_client,
):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    empty = await ask(client, headers, ctx, question(ctx))
    assert empty["reply"] and "FORGED" not in empty["reply"]
    for i, (kind, data) in enumerate(
        (
            ("orchestrator.said", {"aboutNodeType": "analysis"}),
            ("agent.message", {"stepId": "shared"}),
            ("orchestrator.said", {}),
            ("run.completed", {}),
            ("run.completed", {"stepId": "legacy"}),
        )
    ):
        async with factory() as db:
            event = await record_app_event(
                db,
                session_id=ctx.session_id,
                run_id=ctx.run_id,
                kind=kind,
                payload={**data, "text": "INTERNAL"},
            )
            if i in {2, 3}:
                event.run_id, event.parent_run_id = "child", ctx.run_id
            await db.commit()
        result = await ask(client, headers, ctx, {**question(ctx), "input_id": f"more-{i}"})
        assert "INTERNAL" not in result["reply"] and "UTC" in result["reply"]
        if i == 3:
            assert "Subtask" in result["reply"] or "子任务" in result["reply"]
        if i == 4:
            assert "Current step" in result["reply"] or "当前步骤" in result["reply"]


@pytest.mark.asyncio
async def test_bad_progress_target_never_becomes_a_new_task_or_claims_attachments(runtime_client):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    chat = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    for override in (
        {"conversation_id": None},
        {"target": {"mode": "progress", "run_id": "other"}},
        {"upload_ids": ["staged"]},
        {"time_budget": {"duration_minutes": 3}},
        {"answer": {"kind": "text", "text": "status?", "offer_id": "review"}},
    ):
        response = await client.post(chat, headers=headers, json={**question(ctx), **override})
        assert response.status_code in {409, 422}, response.text
    async with factory() as db:
        assert not (await db.scalars(select(SessionMessage))).all()
        assert (await db.scalars(select(Run.id))).all() == [ctx.run_id]
