from datetime import datetime, timedelta, timezone
import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api.v1.chat import ChatRequest, freeze_deadline
from app.models.execution import Command, Run
from app.services.local_execution import _recorded_research_deadline
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["startup", "unknown_delivery"])
async def test_expired_command_needs_positive_pre_dispatch_evidence(runtime_client, monkeypatch, tmp_path, phase):
    from app.config import settings
    from app.models.execution import ExecutionEvent, RunAttempt, SessionMessage
    from app.services import harness_sessions as hs, local_execution

    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    monkeypatch.setattr(settings, "harness_control_socket", False)
    monkeypatch.setattr(settings, "harness_timeout_seconds", 0.4)
    monkeypatch.setattr(settings, "harness_root", str(Path(__file__).resolve().parents[3]))
    monkeypatch.setattr(settings, "harness_python", sys.executable)
    marker = tmp_path / "operations"
    original_spawn = hs._spawn_child_owned_by_the_os
    script = ("import json, sys\nfrom pathlib import Path\n"
              "for line in sys.stdin:\n"
              f" with Path({str(marker)!r}).open('a') as f: f.write(json.loads(line)['op']+'\\n')\n")

    async def spawn(args, **kwargs):
        return await original_spawn([sys.executable, "-c", script], **kwargs)

    class Awake(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + (timedelta(hours=2) if marker.exists() else timedelta())

    monkeypatch.setattr(hs, "_spawn_child_owned_by_the_os", spawn)
    monkeypatch.setattr(local_execution, "datetime", Awake)
    if phase == "unknown_delivery":
        async def unconfirmed(**kwargs):
            marker.touch()
            raise hs.HarnessSessionError("ACK unconfirmed", code="harness_control_timeout",
                                         details={"worker_alive": True})
        monkeypatch.setattr(hs.harness_session_manager, "turn", unconfirmed)
    backend = (await client.post("/api/v1/settings/model-backends", headers=headers, json={
        "provider": "openai_compatible", "display_name": "Startup test", "model": "fixture",
        "base_url": "http://provider.invalid/v1", "api_key": "fixture",
    })).json()
    await client.post(f"/api/v1/settings/model-backends/{backend['id']}/default", headers=headers)
    project = (await client.get("/api/v1/projects/", headers=headers)).json()[0]
    sid = (await client.post(f"/api/v1/projects/{project['id']}/sessions", headers=headers,
                             json={"title": "Wake before dispatch"})).json()["id"]
    response = await client.post(f"/api/v1/chat/projects/{project['id']}/stream", headers=headers,
        json={"conversation_id": sid, "answer": {"kind": "text", "text": "Read project status"},
              "time_budget": {"duration_minutes": 2}})
    done = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
    assert done["type"] == "done", done
    async with factory() as db:
        run = await db.get(Run, done["run_id"])
        events = list(await db.scalars(select(ExecutionEvent).where(ExecutionEvent.run_id == run.id)))
        terminal = [event for event in events if event.kind == "run.incomplete"]
        command = await db.scalar(select(Command).where(Command.run_id == run.id, Command.kind == "run.start"))
        if phase == "unknown_delivery":
            assert done["status"] == "running" and command.result is None and not terminal
            assert any(event.kind == "run.transport_disconnected" for event in events)
            return
        assert marker.read_text().splitlines() == ["init"]
        assert run.status == done["status"] == command.result["status"] == "incomplete"
        assert len(terminal) == 1 and terminal[0].origin == "app_command"
        assert terminal[0].payload["requestDispatched"] is False
        assert isinstance(terminal[0].payload["workerExitCode"], int)
        assert not any(event.kind in {"run.transport_disconnected", "usage.updated"} for event in events)
        attempt = await db.scalar(select(RunAttempt).where(RunAttempt.run_id == run.id))
        assert attempt.exit_reason == "incomplete" and attempt.ended_at is not None
        message = await db.scalar(select(SessionMessage).where(
            SessionMessage.run_id == run.id, SessionMessage.role == "assistant"))
        assert message.content == done["reply"]
    detail = await client.get(f"/api/v1/runs/{done['run_id']}", headers=headers)
    assert detail.json()["run"]["status"] == "incomplete"


def test_duration_and_offset_freeze_to_one_absolute_deadline():
    received = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    def contract(value):
        request = ChatRequest.model_validate({"answer": {"kind": "text", "text": "work"}, "time_budget": value})
        return freeze_deadline(request.time_budget, received)
    a = contract({"duration_minutes": 30})
    assert a == contract({"deadline_at": "2026-12-04T18:30:00+08:00"})
    assert datetime.fromisoformat(a["deadline_at"]) == received + timedelta(minutes=30)
    assert datetime.fromisoformat(a["closeout_at"]) == received + timedelta(minutes=29)
    for bad in ({"duration_minutes": True}, {"duration_minutes": 0}, {"duration_minutes": 1.5},
                {"deadline_at": "2026-12-04T18:30:00"}, {"deadline_at": "1796380200"}, {"duration_minutes": 30, "deadline_at": a["deadline_at"]}):
        with pytest.raises(ValidationError):
            contract(bad)


@pytest.mark.asyncio
async def test_composer_budget_is_in_stream_command_and_durable_run(runtime_client):
    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    headers = _headers(token)
    project = (await client.get("/api/v1/projects/", headers=headers)).json()[0]
    session = (await client.post(f"/api/v1/projects/{project['id']}/sessions",
        headers=headers, json={"title": "Budgeted turn"})).json()["id"]

    async def submit(**options):
        response = await client.post(f"/api/v1/chat/projects/{project['id']}/stream", headers=headers,
            json={"answer":{"kind":"text", "text":"Each simulated trial lasted 45 minutes."},
                  "conversation_id":session, **options})
        assert response.status_code == 200, response.text
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    events = await submit(time_budget={"duration_minutes": 30})
    done = events[-1]
    assert done["type"] == "done", done
    progress, = [ev for ev in events if ev.get("event") == "research.deadline"]
    deadline = progress["research_deadline"]
    assert done["research_deadline"] == deadline
    assert deadline["origin_run_id"] == done["run_id"]
    detail = await client.get(f"/api/v1/runs/{done['run_id']}", headers=headers)
    assert detail.json()["run"]["summary"]["researchDeadline"] == deadline
    async with factory() as db:
        run = await db.get(Run, done["run_id"])
        command = await db.scalar(select(Command).where(Command.run_id==run.id, Command.kind=="run.start"))
        assert command.payload["researchDeadline"] == run.summary["researchDeadline"] == deadline
        assert await _recorded_research_deadline(db, tenant_id=run.tenant_id,
            session_id=run.session_id, run_id=run.id) == deadline
    resumed = await submit(target={"mode": "continue", "run_id": done["run_id"]},
                           time_budget={"duration_minutes": 90})
    assert resumed[-1]["type"] == "done" and resumed[-1]["research_deadline"] == deadline
    assert resumed[-1]["run_id"] != done["run_id"]
    unbudgeted = await submit()
    assert unbudgeted[-1]["type"] == "done" and not any(ev.get("research_deadline") for ev in unbudgeted)


@pytest.mark.asyncio
async def test_restart_claim_keeps_original_expired_contract(db_session):
    from app.models.execution import SessionProjection
    from app.models.user import User
    from app.services import restart_resume
    from tests.test_continuous_run_resumes_after_restart import _seed

    predecessor = await db_session.get(Run, await _seed(db_session))
    session = await db_session.get(SessionProjection, predecessor.session_id)
    user = await db_session.get(User, session.created_by_user_id)
    original = {**freeze_deadline(ChatRequest.model_validate({
        "answer": {"kind":"text", "text":"research"}, "time_budget":{"duration_minutes":30},
    }).time_budget, datetime.now(timezone.utc) - timedelta(hours=4)),
        "origin_run_id": predecessor.id, "language":"en"}
    predecessor.summary = {**(predecessor.summary or {}), "researchDeadline": original}
    await db_session.commit()
    claim = await restart_resume._claim_continuation(db_session, restart_resume.ResumeTarget(
        predecessor.id, predecessor.project_id, predecessor.session_id), session, user)
    assert claim.run_id != predecessor.id and claim.payload["researchDeadline"] == original
    assert await _recorded_research_deadline(db_session, tenant_id=predecessor.tenant_id,
        session_id=session.session_id, run_id=claim.run_id) == original


@pytest.mark.asyncio
async def test_worker_partial_is_preserved_in_chat_and_public_run(runtime_client, monkeypatch, tmp_path):
    from app.config import settings
    from app.services.harness_sessions import harness_session_manager

    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    backend = (await client.post("/api/v1/settings/model-backends", headers=headers, json={
        "provider": "openai_compatible", "display_name": "Budget test", "model": "fixture",
        "base_url": "http://provider.invalid/v1", "api_key": "fixture",
    })).json()
    await client.post(f"/api/v1/settings/model-backends/{backend['id']}/default", headers=headers)
    project = (await client.get("/api/v1/projects/", headers=headers)).json()[0]
    sid = (await client.post(f"/api/v1/projects/{project['id']}/sessions", headers=headers,
                             json={"title":"Partial task"})).json()["id"]
    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path))
    transcript = tmp_path / "original-worker" / "transcript.jsonl"
    transcript.parent.mkdir()
    transcript.write_text("", encoding="utf-8")
    dispatched = []
    async def return_native_partial(**kwargs):
        dispatched.append(kwargs["research_deadline"])
        return {"status":"incomplete", "final_text":"Partial result. Outstanding checks remain unverified.",
                "tokens_used_delta":0, "artifact_paths":[], "transcript_path":str(transcript)}

    monkeypatch.setattr(harness_session_manager, "turn", return_native_partial)
    response = await client.post(f"/api/v1/chat/projects/{project['id']}/stream", headers=headers, json={
        "conversation_id":sid, "answer":{"kind":"text", "text":"Complete the research task."},
        "time_budget":{"deadline_at":(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()},
    })
    done = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
    assert done["type"] == "done" and done["status"] == "incomplete", done
    assert "unverified" in done["reply"] and not done.get("project_commit_sha")
    run = (await client.get(f"/api/v1/runs/{done['run_id']}", headers=headers)).json()["run"]
    assert run["status"] == "incomplete"
    assert dispatched == [run["summary"]["researchDeadline"]] == [done["research_deadline"]]
