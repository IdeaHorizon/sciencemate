"""A child may outlive its parent. A disconnected reader cannot prove non-delivery."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api.v1 import execution
from app.config import settings
from app.models.execution import Command, Run, SessionProjection
from app.services import harness_sessions as hs
from app.services.run_status import project_run_status
from tests import test_local_runtime_api as runtime

runtime_client = runtime.runtime_client
pytestmark = pytest.mark.asyncio


async def _session(client, headers=None):
    if headers is None:
        headers = runtime._headers(await runtime._token(client, "researcher@atrium.local"))
    project = (await client.get("/api/v1/projects/", headers=headers)).json()[0]["id"]
    response = await client.post(f"/api/v1/projects/{project}/sessions", headers=headers,
                                 json={"title": "Disconnected observer"})
    assert response.status_code == 201
    return headers, project, response.json()["id"]


async def test_cancelled_parent_waits_only_for_its_active_children(runtime_client, monkeypatch):
    client, factory = runtime_client
    _, project, session_id = await _session(client)
    async with factory() as db:
        session = await db.get(SessionProjection, session_id)
        tenant = session.tenant_id
        for run, parent, status in [
            ("run_a", None, "cancelled"), ("opaque", "run_a", "running"),
            ("run_a::unrelated", None, "running"), ("parked", "run_a", "waiting_human"),
        ]:
            db.add(Run(id=run, parent_run_id=parent, tenant_id=tenant,
                       workspace_id=session.workspace_id, project_id=project,
                       session_id=session_id, status=status, summary={}))
        await db.commit()

    waits = []

    async def child_finishes(revision, *, timeout):
        assert not waits, "an unrelated or parked run must not hold the stream open"
        waits.append(revision)
        async with factory() as db:
            child = await db.get(Run, "opaque")
            project_run_status(child, "completed", source="projector", evidence={"kind": "run.completed"})
            await db.commit()
        return revision + 1

    monkeypatch.setattr(execution, "wait_for_execution_events", child_finishes)
    frames = execution._iter_local_run_stream_frames(
        factory, tenant_id=tenant, session_id=session_id, run_id="run_a", after_sequence=0, lang="en")
    async with asyncio.timeout(5):
        result = [frame async for frame in frames]
    assert len(waits) == 1
    assert [kind for kind, _ in result] == ["end"]
    assert result[0][1]["status"] == "cancelled"


async def _closed_before_write(payload, *, mode="assisted"):
    error = hs.HarnessSessionError("lost control", code="harness_worker_unreachable",
                                   details={"worker_alive": True, "safe_to_resubmit": False})
    session = SimpleNamespace(alive=True, autonomy_mode=mode, channel=SimpleNamespace(usable=False),
                              _closed_control_error=AsyncMock(return_value=error))
    await hs._ProjectHarnessSession._rpc_locked(
        session, payload, terminal_types={"result"}, on_progress=None, on_protocol_event=None,
        timeout_seconds=None)


@pytest.mark.parametrize("payload", [
    {"op": "answer", "message": "yes"},
    {"op": "turn", "message": "continue", "system_continuation": True},
    {"op": "run_unattended", "message": "continue", "system_continuation": True},
    {"op": "turn", "message": ""},
])
async def test_no_new_message_keeps_the_existing_recovery_path(payload):
    with pytest.raises(hs.HarnessSessionError) as error:
        await _closed_before_write(payload)
    assert error.value.code == "harness_worker_unreachable"
    assert "request_dispatched" not in error.value.details


async def test_unsent_turn_gets_one_durable_failed_command(runtime_client, monkeypatch, tmp_path):
    client, factory = runtime_client
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path))
    headers = runtime._headers(await runtime._token(client, "researcher@atrium.local"))
    backend = await client.post("/api/v1/settings/model-backends", headers=headers, json={
        "provider": "openai_compatible", "display_name": "Control test", "model": "test-model",
        "base_url": "http://provider.invalid/v1", "api_key": "test-key",
    })
    assert backend.status_code == 201
    await client.post(f"/api/v1/settings/model-backends/{backend.json()['id']}/default", headers=headers)

    headers, project, session = await _session(client, headers)

    async def disconnected(**kwargs):
        await _closed_before_write({"op": "run_unattended", "message": kwargs["message"]})

    monkeypatch.setattr(hs.harness_session_manager, "turn", disconnected)
    monkeypatch.setattr(hs.harness_session_manager, "paused_binding", lambda *_: None)
    async with asyncio.timeout(10):
        response = await client.post(f"/api/v1/chat/projects/{project}/stream", headers=headers,
            json={"answer": {"kind": "text", "text": "Run an experiment for the current project"}, "conversation_id": session})
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    failure, = [event for event in events if event["type"] == "error"]
    assert failure["code"] == "harness_message_not_sent"
    assert failure["status"] == "failed"
    async with factory() as db:
        command, = (await db.scalars(select(Command).where(Command.run_id == failure["runId"]))).all()
        assert command.id == failure["commandId"]
        assert command.error["code"] == "harness_message_not_sent"
        run = await db.get(Run, failure["runId"])
        assert run.status == "failed"
        from app.services.restart_resume import find_resumable_continuous_runs
        assert not await find_resumable_continuous_runs(db)


@pytest.mark.parametrize("during_send", [True, False])
@pytest.mark.parametrize("recovery", [True, False])
async def test_an_attempted_send_never_promises_non_delivery(during_send, recovery):
    @asynccontextmanager
    async def waiting(*args, **kwargs):
        yield asyncio.Queue()

    error = hs.HarnessSessionError("reply lost", details={"worker_alive": True, "safe_to_resubmit": False})
    send = AsyncMock(side_effect=ConnectionError if during_send else None)
    session = SimpleNamespace(
        alive=True, channel=SimpleNamespace(usable=True, send_line=send),
        _closed_control_error=AsyncMock(return_value=error), _awaiting=waiting,
        _await_terminal=AsyncMock(side_effect=error), authorized_risk_classes=[],
        autonomy_mode="continuous_research" if recovery else "assisted", science_goal=None,
        execution_target=None,
        deliverable_target=None, resource_budget=None, binding=None, inflight_request_id="",
    )
    with pytest.raises(hs.HarnessSessionError) as caught:
        await hs._ProjectHarnessSession._rpc_locked(
            session, {"op": "run_unattended" if recovery else "turn", "message": "run",
                      "request_id": "turn-1", "system_continuation": recovery},
            terminal_types={"result"}, on_progress=None, on_protocol_event=None, timeout_seconds=None)
    assert caught.value is error
    assert "request_dispatched" not in error.details
    send.assert_awaited_once()
    if not during_send:
        assert session.inflight_request_id == "turn-1"
