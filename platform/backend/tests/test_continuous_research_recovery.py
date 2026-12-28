"""A disconnected control channel can lose a continuation before its first write."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.models.execution import Command, Run
from app.models.project import OperationMode, ProjectConfig
from app.services import harness_sessions, local_execution, restart_resume
from app.services.harness_sessions import HarnessSessionProcessError, harness_session_manager
from tests import test_local_runtime_api as runtime
from tests.test_continuous_run_resumes_after_restart import _seed
from tests.test_local_turn_delivery_and_child_stream import _closed_before_write, _session
from tests.test_typed_provider_failure_continues_with_a_bound import drain

runtime_client = runtime.runtime_client


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(restart_resume, "_resuming", set())
    monkeypatch.setattr(harness_session_manager, "_sessions", {})


async def test_long_studies_cannot_hold_every_recovery_slot(db_session, db_engine, monkeypatch):
    first, second = await _seed(db_session), await _seed(db_session)
    await db_session.execute(update(ProjectConfig).values(
        operation_mode=OperationMode.CONTINUOUS_RESEARCH,
        autonomous_authorized_risk_classes=[],
    ))
    await db_session.commit()
    monkeypatch.setattr(restart_resume, "MAX_RESUMES_PER_PASS", 1)
    calls = asyncio.Queue()
    release = asyncio.Event()

    async def execute(db, **kwargs):
        command = kwargs["continuation"]
        await calls.put(command.payload["predecessorRunId"])
        await release.wait()

    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    launch = restart_resume.resume_interrupted_continuous_runs
    try:
        a, = await launch(factory)
        assert await asyncio.wait_for(calls.get(), 5) == a
        b, = await launch(factory)
        assert await asyncio.wait_for(calls.get(), 5) == b
        assert {a, b} == {first, second}
        assert not await launch(factory)
    finally:
        release.set()
        await drain()


async def test_recovery_transport_preserves_one_authorized_assignment(
    runtime_client, monkeypatch, tmp_path,
):
    client, factory = runtime_client
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    monkeypatch.setattr(
        runtime.app.state, "execution_boundary", runtime._verified_execution_boundary(), raising=False,
    )
    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path))
    headers = runtime._headers(await runtime._token(client, "researcher@atrium.local"))
    backend = await client.post("/api/v1/settings/model-backends", headers=headers, json={
        "provider": "openai_compatible", "display_name": "Recovery test", "model": "model",
        "base_url": "http://provider.invalid/v1", "api_key": "test-key",
    })
    assert backend.status_code == 201
    await client.post(
        f"/api/v1/settings/model-backends/{backend.json()['id']}/default", headers=headers,
    )
    headers, project, session = await _session(client, headers)
    async with factory() as db:
        await db.execute(update(ProjectConfig).where(ProjectConfig.project_id == project).values(
            operation_mode=OperationMode.CONTINUOUS_RESEARCH, autonomous_authorized_risk_classes=[],
        ))
        await db.commit()
    transcript = tmp_path / "original-worker" / "transcript.jsonl"
    transcript.parent.mkdir()
    transcript.write_text("", encoding="utf-8")
    requests = []

    async def turn(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            raise HarnessSessionProcessError("Worker exited", exit_code=1)
        if len(requests) == 2:
            await _closed_before_write({
                "op": "run_unattended", "message": kwargs["message"],
                "system_continuation": kwargs["system_continuation"],
            }, mode=kwargs["autonomy"].mode)
        return {"status": "incomplete", "final_text": "Unconfirmed outcome.",
                "tokens_used_delta": 0, "artifact_paths": [], "transcript_path": str(transcript)}

    monkeypatch.setattr(harness_session_manager, "turn", turn)
    message = "Check convergence using only the existing data."
    response = await client.post(f"/api/v1/chat/projects/{project}/stream", headers=headers, json={
        "answer": {"kind": "text", "text": message}, "conversation_id": session,
        "time_budget": {"duration_minutes": 60},
    })
    assert response.status_code == 200
    launch = restart_resume.resume_interrupted_continuous_runs
    original = requests[0]
    assert not original["system_continuation"]
    # Re-check the host at recovery. A missing probe must block automatic
    # dispatch without consuming the original assignment.
    with monkeypatch.context() as unverified:
        unverified.setattr(runtime.app.state, "execution_boundary", None)
        assert not await launch(factory)
        assert len(requests) == 1
    assert await launch(factory) == [original["run_id"]]
    await drain()
    failed = requests[1]
    async with factory() as db:
        run = await db.get(Run, failed["run_id"])
        cmd = await db.scalar(select(Command).where(Command.run_id == run.id))
        assert run.status == "failed" and cmd.error["requestDispatched"] is False
        assert run.summary["failure"]["code"] == "harness_message_not_sent"
        assert cmd.payload["predecessorRunId"] == original["run_id"]
        assert run.summary["researchDeadline"] == original["research_deadline"]
        monkeypatch.setattr(harness_session_manager, "has_live_runtime", lambda *_: True)
        monkeypatch.setattr(
            harness_sessions, "read_worker_activity", lambda *_: SimpleNamespace(declared="idle"),
        )
        monkeypatch.setattr(harness_session_manager, "is_occupied", lambda *_: True)
        find = restart_resume.find_resumable_continuous_runs
        assert not await find(db)
        monkeypatch.setattr(harness_session_manager, "is_occupied", lambda *_: False)
        assert [t.run_id for t in await find(db)] == [run.id]
        expired = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        for change in (
            {"interruptionRequestedAt": datetime.now(UTC).isoformat()},
            {"failure": {**run.summary["failure"], "requestDispatched": True}},
            {"researchDeadline": {"closeout_at": expired}},
        ):
            saved = run.summary
            run.summary = {**saved, **change}
            assert not await find(db)
            run.summary = saved
        await db.execute(update(ProjectConfig).where(ProjectConfig.project_id == project).values(
            operation_mode=OperationMode.UNATTENDED,
        ))
        assert not await find(db)
        await db.rollback()

    assert await launch(factory) == [failed["run_id"]]
    await drain()
    assert len(requests) == 3
    for retry in requests[1:]:
        assert retry["system_continuation"] is True
        assert retry["research_deadline"] == original["research_deadline"]
        assert retry["session_id"] == session and retry["project_id"] == project
    assert not await launch(factory)  # No replay for a generic incomplete outcome.
