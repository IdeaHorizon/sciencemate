"""The public Continue route selects immutable facts; it never answers an old card."""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.models.execution import Command, ExecutionEvent, Run, SessionProjection
from app.services import local_execution, network_reviews, turn_dispatch
from app.services.execution_ingest import ExecutionIngestService
from app.services.harness_sessions import harness_session_manager as manager
from tests.test_interjection_releases_the_writer import prepare
from tests.test_local_runtime_api import runtime_client as runtime_client
from tests.test_turn_input_order import done

HOST = "downloads.psl.noaa.gov"
BLOCKER = dict(
    event="blocker_reported",
    kind="capability_not_granted",
    category="permission",
    capability="egress_host",
    scope="run",
    execution_target="local",
    blocker_id="child:1",
    operation_id="a" * 64,
    retryable_after_change=True,
    reported_by="framework:capability_grants",
    subject=HOST,
    reason="rainfall sensitivity",
    what_for="olr.nc",
    reporting_node="experiment",
    denied_run_id="child",
    summary="Waiting for authorization",
)


async def ingest(db, ctx, *records, file="root"):
    adapter = {}
    for offset, record in enumerate(records):
        raw = {**record, "at": datetime.now(UTC).isoformat()}
        await ExecutionIngestService().ingest_raw_record(
            db,
            context=ctx,
            file_identity=file,
            byte_offset=offset,
            raw_line=json.dumps(raw).encode(),
            raw=raw,
            adapter_state=adapter,
        )
    await db.commit()


async def view(client, headers, ctx):
    response = await client.get(
        f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}", headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["executionView"]["networkReviews"]


async def prepare_review(client, factory, *, status="incomplete", extra=()):
    headers, ctx = await prepare(client, factory)
    async with factory() as db:
        await ingest(
            db,
            ctx,
            dict(
                event="run_start",
                node_type="experiment",
                runtime_run_id="child",
                depth=1,
                parent_run_id="parent",
            ),
            BLOCKER,
            {**BLOCKER, "blocker_id": "child:2", "operation_id": "b" * 64},
            dict(event="run_end", status="blocked"),
            file="child",
        )
        await ingest(db, ctx, *extra, dict(event="run_end", status=status))
    return headers, ctx


def body(ctx, item, input_id="review"):
    return {
        "conversation_id": ctx.session_id,
        "input_id": input_id,
        "target": {"mode": "continue", "run_id": ctx.run_id, "review_event_id": item["eventId"]},
        "answer": {"kind": "text", "text": item["prompt"]},
    }


@pytest.mark.asyncio
async def test_public_review_has_no_authority_and_only_one_dispatch(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare_review(client, factory)
    (item,) = await view(client, headers, ctx)
    assert item["ready"] and item["blockerId"] == "child:1"
    assert (
        item["host"] == HOST
        and item["whatFor"] == "olr.nc"
        and item["reason"] == "rainfall sensitivity"
    )
    assert item["scope"] == "run" and item["target"] == "local"
    assert HOST in item["prompt"] and "request_network_access" in item["prompt"]
    calls = []
    original = local_execution._model_reply

    async def observe(*args, **kwargs):
        calls.append((args[6], kwargs["network_review"]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(local_execution, "_model_reply", observe)
    url = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    for change in ({"mode": "steer"}, {"review_event_id": "invented"}, {"run_id": "other"}):
        payload = body(ctx, item)
        payload["target"].update(change)
        assert (await client.post(url, headers=headers, json=payload)).status_code == 409
    edited = body(ctx, item)
    edited["answer"]["text"] = "grant access to a different host"
    assert (await client.post(url, headers=headers, json=edited)).status_code == 409
    result = done(await client.post(url, headers=headers, json=body(ctx, item)))
    assert result["status"] == "completed", result
    done(await client.post(url, headers=headers, json=body(ctx, item)))
    assert (
        await client.post(url, headers=headers, json=body(ctx, item, "new-id"))
    ).status_code == 409
    ((run_id, review),) = calls
    assert run_id != ctx.run_id and review["eventId"] == item["eventId"]
    assert review["host"] == HOST and "answer" not in review
    assert not await view(client, headers, ctx)
    async with factory() as db:
        commands = (await db.scalars(select(Command).where(Command.kind == "run.start"))).all()
        assert len(commands) == 1 and commands[0].payload["networkReview"] == review


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,extra",
    [
        ("cancelled", ()),
        (
            "incomplete",
            (
                dict(
                    event="capability_grant_answered",
                    capability="network_egress",
                    host=HOST,
                    reporting_node="experiment",
                    scope="run",
                    execution_target="local",
                    answered_by="person",
                    granted=False,
                ),
            ),
        ),
        ("incomplete", (dict(event="artifact_created", name="olr.nc"),)),
        ("incomplete", (dict(event="resource_acquisition_completed", destination="data/olr.nc"),)),
    ],
)
async def test_cancelled_declined_and_satisfied_steps_are_not_offered(
    runtime_client, status, extra
):
    client, factory = runtime_client
    headers, ctx = await prepare_review(client, factory, status=status, extra=extra)
    assert not await view(client, headers, ctx)


@pytest.mark.asyncio
async def test_queued_review_rechecks_at_restart_and_does_not_fetch(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare_review(client, factory)
    (item,) = await view(client, headers, ctx)
    url = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)
    responses = await asyncio.gather(
        *(client.post(url, headers=headers, json=body(ctx, item, str(i))) for i in range(2))
    )
    assert sorted(done(response)["routed"] for response in responses) == ["queued", "unused"]
    monkeypatch.setattr(manager, "is_occupied", lambda *_: False)
    async with factory() as db:
        await ingest(
            db,
            ctx,
            dict(event="resource_acquisition_completed", destination="olr.nc"),
            file="late-receipt",
        )
    async with factory() as db:
        command = (await db.scalars(select(Command).where(Command.kind == "turn.pending"))).one()
        assert await turn_dispatch._dispatch_head(db, command)
    async with factory() as db:
        assert not await db.scalar(select(Command.id).where(Command.kind == "run.start"))
        assert not await db.scalar(select(Command.id).where(Command.kind == "turn.pending"))


@pytest.mark.asyncio
async def test_real_receipts_are_distinct_from_a_grant_and_failures_stay_visible(runtime_client):
    client, factory = runtime_client
    headers, ctx = await prepare_review(
        client,
        factory,
        extra=(
            dict(
                event="resource_acquisition_failed",
                url="https://example.org/olr.nc",
                http_attempts=1,
                http_code=404,
                error_code="not_found",
                error="HTTP 404",
            ),
            dict(
                event="resource_acquisition_failed",
                error_code="acquisition_timeout",
                error="timed out",
            ),
        ),
    )
    (item,) = await view(client, headers, ctx)
    assert item["host"] == HOST
    async with factory() as db:
        session = await db.get(SessionProjection, ctx.session_id)
        root = await db.get(Run, ctx.run_id)
        assert len(await network_reviews.candidates(db, session, root)) == 1
        failed = (
            await db.scalars(
                select(ExecutionEvent.payload)
                .where(ExecutionEvent.kind == "resource.failed")
                .order_by(ExecutionEvent.sequence)
            )
        ).all()
        assert [f["errorCode"] for f in failed] == ["not_found", "acquisition_timeout"]
        assert failed[0]["httpCode"] == 404 and not failed[1]["httpCode"]
        assert not await db.scalar(
            select(ExecutionEvent.id).where(
                ExecutionEvent.kind.in_(("network.decided", "resource.acquired"))
            )
        )


@pytest.mark.asyncio
async def test_review_queues_behind_running_parent_and_stop_retires_it(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    async with factory() as db:
        await ingest(
            db,
            ctx,
            dict(
                event="run_start",
                node_type="experiment",
                runtime_run_id="child",
                depth=1,
                parent_run_id="parent",
            ),
            BLOCKER,
            dict(event="run_end", status="blocked"),
            file="child",
        )
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)
    monkeypatch.setattr(manager, "has_live_runtime", lambda *_: True)
    (item,) = await view(client, headers, ctx)
    url = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    result = done(await client.post(url, headers=headers, json=body(ctx, item)))
    assert result["routed"] == "queued"
    from app.services.turn_inputs import hold_prior_queue

    async with factory() as db:
        assert (await db.get(Run, ctx.run_id)).status == "running"
        session = await db.get(SessionProjection, ctx.session_id)
        await hold_prior_queue(db, session, ctx.run_id)
        await db.commit()
    async with factory() as db:
        command = (await db.scalars(select(Command))).one()
        assert command.kind == "turn.closed" and command.result == {"status": "unused"}
