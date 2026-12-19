"""One session, one explicit research objective, unchanged project approvals."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.execution import Command, Run, SessionMessage, SessionProjection
from app.models.project import OperationMode, ProjectConfig
from app.services import local_execution, science_goals
from app.services.harness_sessions import (
    AppRunBinding,
    HarnessSessionError,
    _ProjectHarnessSession,
)
from app.services.project_repository import get_project_repository
from app.services.run_status import project_run_status
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401


@pytest.fixture
async def context(runtime_client, monkeypatch):  # noqa: F811
    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    pid = (await client.get("/api/v1/projects/", headers=headers)).json()[0]["id"]
    base = f"/api/v1/projects/{pid}/sessions"
    created = await client.post(base, headers=headers, json={"title": "Session goal"})
    sid = created.json()["id"]
    path = get_project_repository().session_runtime_path(pid, sid) / "science_goal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f"{base}/{sid}/science-goal"

    async def action(name, revision, expected=200, **data):
        reply = await client.patch(url, headers=headers, json={
            "action": name, "expectedRevision": revision, **data,
        })
        assert reply.status_code == expected, reply.text
        return reply.json()

    async def read():
        reply = await client.get(f"{base}/{sid}", headers=headers)
        assert reply.status_code == 200, reply.text
        return reply.json()["scienceGoal"]

    def report(goal, status="running", **fields):
        path.write_text(json.dumps({
            "goal_id": goal["goalId"], "revision": goal["revision"],
            "session_id": sid, "status": status, "goal": "Study ranking sensitivity",
            "proposal": "Reversals", "plan": "Recompute", "round": 1,
            "history": [{"round": 1, "evidence": "Replication", "plan_version": 2}],
            "remaining_seconds": 12.0, **fields,
        }))

    monkeypatch.setattr(local_execution, "_machine_missing_for_unattended", lambda: [])
    return SimpleNamespace(**locals())


async def test_controls_are_scoped_to_one_session_and_revision(context):
    c = context
    assert (await c.read())["status"] == "off"
    goal = await c.action("enable", 0)
    assert goal["status"] == "ready" and goal["enabled"]
    assert goal["revision"] == 1
    assert (await c.client.get(c.url, headers=c.headers)).json() == await c.read()
    await c.action("enable", 0, 409)
    await c.action("revise", 1, 409, goal="change old messages")
    await c.action("revise", 1, 422, enabled=True)
    async with c.factory() as db:
        assert not await db.scalar(select(Command))
        config = await db.scalar(select(ProjectConfig).where(ProjectConfig.project_id == c.pid))
        assert config.operation_mode == OperationMode.AUTONOMOUS
        assert not config.autonomous_authorized_risk_classes

    other = (await c.client.post(
        c.base, headers=c.headers, json={"title": "Untouched"},
    )).json()["id"]
    assert (await c.client.get(
        f"{c.base}/{other}/science-goal", headers=c.headers,
    )).json()["status"] == "off"
    c.report(goal, session_id=other)
    assert (await c.read())["status"] == "ready"
    c.report(goal)
    live = await c.read()
    assert live["history"][0]["planVersion"] == 2
    assert live["status"] == "running" and live["remainingSeconds"] == 12
    paused = await c.action("pause", 1)
    assert not paused["enabled"] and paused["status"] == "paused"
    revised = await c.action("revise", 2, goal="Use only project data")
    assert revised["status"] == "paused" and revised["goal"] == live["goal"]
    assert revised["amendments"][0]["text"] == "Use only project data"
    ended = await c.action("end", 3)
    assert ended["status"] == "ended" and not ended["enabled"]
    fresh = await c.action("enable", 4)
    assert fresh["goalId"] != goal["goalId"] and fresh["status"] == "ready"
    assert not fresh["goal"] and not fresh["history"] and not fresh["amendments"]
    c.report(goal, revision=5)
    assert (await c.read())["status"] == "ready"
    c.report(fresh, status="completed")
    assert not (await c.read())["enabled"]
    again = await c.action("enable", 5)
    assert again["goalId"] != fresh["goalId"]
    assert (await c.action("pause", 6))["status"] == "off"


async def test_access_environment_and_live_sync(context, monkeypatch):
    c = context
    outsider = _headers(await _token(c.client, "outsider@other.local"))
    denied = await c.client.patch(
        c.url, headers=outsider, json={"action": "enable", "expectedRevision": 0},
    )
    assert denied.status_code == 403
    monkeypatch.setattr(
        local_execution, "_machine_missing_for_unattended", lambda: ["write_boundary"],
    )
    await c.action("enable", 0, 409)
    monkeypatch.setattr(local_execution, "_machine_missing_for_unattended", lambda: [])
    worker = SimpleNamespace(supports_science_goal=False, private_runtime_root=None)
    manager = science_goals.runtime
    monkeypatch.setattr(manager, "science_goal_worker", lambda *_: worker)
    await c.action("enable", 0, 409)
    worker.supports_science_goal = True
    worker.private_runtime_root = c.path.parent
    await c.action("enable", 0, 409)
    worker.private_runtime_root = None
    syncs = []

    async def sync(pid, sid, control, _policy):
        assert (pid, sid) == (c.pid, c.sid)
        syncs.append(control)

    monkeypatch.setattr(manager, "sync_science_goal", sync)
    goal = await c.action("enable", 0)
    c.report(goal)
    await c.action("pause", 1)
    await c.action("revise", 2, goal="Do not use new data")
    assert [s["enabled"] for s in syncs] == [True, False, False]
    assert [s["revision"] for s in syncs] == [1, 2, 3]
    assert all(not s["resume"] and not s["allow_intake"] for s in syncs)
    monkeypatch.setattr(manager, "paused_binding", lambda *_: AppRunBinding("u", c.sid, "r", c.sid))
    resumed = await c.action("enable", 3)
    assert resumed["goalId"] == goal["goalId"]
    async with c.factory() as db:
        assert not await db.scalar(select(Command))  # A live approval remains with its owner.
        row = await db.get(SessionProjection, c.sid)
        row.lifecycle_status = "archived"
        await db.commit()
    await c.action("end", 4, 409)


@pytest.mark.parametrize("mode", list(OperationMode))
async def test_chat_continues_the_saved_goal_once_with_its_original_budget(
    context, monkeypatch, mode,
):
    c = context
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    created = await c.client.post(
        "/api/v1/settings/model-backends", headers=c.headers,
        json={
            "provider": "openai_compatible", "display_name": "Harness", "model": "test-model",
            "base_url": "http://provider.invalid/v1", "api_key": "test-key",
        },
    )
    selected = await c.client.post(
        f"/api/v1/settings/model-backends/{created.json()['id']}/default", headers=c.headers,
    )
    assert selected.status_code == 200
    async with c.factory() as db:
        cfg = await db.scalar(select(ProjectConfig).where(ProjectConfig.project_id == c.pid))
        cfg.operation_mode = mode
        session = await db.get(SessionProjection, c.sid)
        session.model_backend_id = created.json()["id"]
        await db.commit()
    goal = await c.action("enable", 0)
    calls = []
    transcript = c.path.parent / "transcript.jsonl"
    transcript.write_text("")

    async def turn(**kwargs):
        calls.append(kwargs)
        return {
            "status": "completed", "run_id": kwargs["run_id"], "final_text": "OK",
            "tokens_used": 0, "artifact_paths": [], "transcript_path": str(transcript),
        }

    monkeypatch.setattr(science_goals.runtime, "turn", turn)
    response = await c.client.post(
        f"/api/v1/chat/projects/{c.pid}/stream", headers=c.headers,
        json={
            "answer": {"kind": "text", "text": "Study ranking sensitivity"},
            "conversation_id": c.sid, "time_budget": {"duration_minutes": 30},
        },
    )
    assert response.status_code == 200, response.text
    assert len(calls) == 1, response.text
    assert calls[0]["science_goal"]["allow_intake"]
    assert not calls[0]["science_goal"]["resume"]
    prior = calls[0]["run_id"]
    c.report(goal, status="blocked", origin_run_id=prior)
    # Regression: the worker saved a blocked checkpoint and the app could not
    # confirm the final result. There was no human decision to resolve.
    async with c.factory() as db:
        run = await db.get(Run, prior)
        project_run_status(run, "stale_unknown", source="transport_failure")
        await db.commit()
    detail = (await c.client.get(f"{c.base}/{c.sid}", headers=c.headers)).json()
    assert detail["scienceGoal"]["enabled"]
    view = detail["executionView"]
    assert view["phase"] == "interrupted" and view["runId"] == prior
    assert not view.get("pauseRecovery") and view["answer"]["via"] == "composer"
    if mode == OperationMode.AUTONOMOUS:
        # Changing a setting, even on an existing goal, cannot submit work.
        disabled = await c.action("disable", 1)
        assert not disabled["enabled"] and disabled["goalId"] == goal["goalId"]
        await c.action("revise", 2, goal="Recalculate only")
        goal = await c.action("enable", 3)
        assert goal["enabled"] and goal["amendments"][0]["text"] == "Recalculate only"
        await c.action("enable", 3, 409)
    assert len(calls) == 1

    async def continue_chat(run_id):
        return await c.client.post(
            f"/api/v1/chat/projects/{c.pid}/stream", headers=c.headers,
            json={
                "answer": {"kind": "text", "text": "Continue the previous task"},
                "conversation_id": c.sid, "target": {"mode": "continue", "run_id": run_id},
            },
        )

    response = await continue_chat(prior)
    assert response.status_code == 200, response.text
    assert len(calls) == 2, response.text
    last = calls[-1]
    assert not last["system_continuation"]
    assert last["science_goal"]["continue_previous"]
    assert not last["science_goal"]["allow_intake"]
    assert last["science_goal"]["revision"] == goal["revision"]
    assert last["autonomy"].mode == mode.value
    assert last["research_deadline"] == calls[0]["research_deadline"]
    assert last["research_deadline"]["origin_run_id"] == prior
    async with c.factory() as db:
        assert not await db.scalar(select(Command).where(Command.kind == "run.continue"))
        messages = (await db.scalars(select(SessionMessage))).all()
        assert len([m for m in messages if m.role == "user"]) == 2
        assert not [m for m in messages if m.role == "system"]
        start = await db.scalar(select(Command).where(Command.run_id == prior))
        expired = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
        start.payload = {**start.payload, "researchDeadline": {"closeout_at": expired}}
        project_run_status(await db.get(Run, last["run_id"]), "cancelled", source="projector")
        await db.commit()
    # A second tab cannot continue an already superseded turn. A new attempt
    # after the original deadline must not silently receive fresh time.
    assert "unused" in (await continue_chat(prior)).text
    c.report(goal, status="paused", origin_run_id=prior)
    assert (await continue_chat(last["run_id"])).status_code == 409
    assert len(calls) == 2


async def test_unattended_model_retry_respects_the_science_switch_and_chat_stop(context):
    from app.services.restart_resume import find_resumable_continuous_runs

    c = context
    goal = await c.action("enable", 0)
    c.report(goal, origin_run_id="outage")
    async with c.factory() as db:
        session = await db.get(SessionProjection, c.sid)
        config = await db.scalar(select(ProjectConfig).where(ProjectConfig.project_id == c.pid))
        config.operation_mode = OperationMode.UNATTENDED
        scope = dict(tenant_id=session.tenant_id, workspace_id=session.workspace_id,
                     session_id=c.sid, project_id=c.pid)
        failure = local_execution._sanitized_platform_failure(
            HarnessSessionError("LLM API HTTP 503", code="upstream_unavailable"),
        )
        db.add(Run(id="outage", **scope, status="failed", summary={"failure": failure}))
        db.add(Command(
            **scope, run_id="outage", actor_user_id=session.initiating_user_id,
            kind="run.start", idempotency_key="input:outage", error=failure,
            payload={"scienceGoalId": goal["goalId"], "scienceGoalRevision": 1},
        ))
        await db.commit()
        targets = await find_resumable_continuous_runs(db)
        assert [t.run_id for t in targets] == ["outage"]
        c.report(goal, status="paused", origin_run_id="outage")
        assert not await find_resumable_continuous_runs(db)
    c.report(goal, origin_run_id="outage")
    await c.action("disable", 1)
    async with c.factory() as db:
        assert not await find_resumable_continuous_runs(db)


async def test_end_interrupts_only_the_targeted_execution(context, monkeypatch):
    c = context
    goal = await c.action("enable", 0)
    c.report(goal, origin_run_id="ongoing", resource_usage={
        "active_jobs": 1, "active_job_keys": ["job-a"],
    })
    async with c.factory() as db:
        session = await db.get(SessionProjection, c.sid)
        scope = dict(tenant_id=session.tenant_id, workspace_id=session.workspace_id,
                     session_id=c.sid, project_id=c.pid)
        db.add(Run(id="ongoing", **scope, status="running", summary={}))
        db.add(Command(
            **scope, run_id="ongoing", actor_user_id=session.initiating_user_id,
            kind="run.start", idempotency_key="explicit-research",
            payload={"scienceGoalId": goal["goalId"], "scienceGoalRevision": 1},
        ))
        await db.commit()
    sent = []

    async def stop(_db, session, run, _actor, why):
        sent.append((session.session_id, run.id, why))
        return "interrupt_requested"

    monkeypatch.setattr("app.services.turn_stop.request_stop", stop)
    ended = await c.action("end", 1)
    assert sent == [(c.sid, "ongoing", "science_goal_ended")]
    assert ended["resourceUsage"]["activeJobKeys"] == ["job-a"]
    assert ended["status"] == "ended"
    assert not (await c.read())["enabled"]


async def test_worker_flags_are_one_shot_and_stale_controls_cannot_revive_a_goal():
    session = _ProjectHarnessSession(
        project_id="p", session_id="s", owner_user_id="u", platform_context_hash=None,
        process=SimpleNamespace(returncode=None), stderr_task=None, provider_secrets=(),
    )
    active = {
        "goal_id": "g", "revision": 2, "enabled": True, "ended": False,
        "amendments": [], "resume": True, "allow_continuation": True, "allow_intake": False,
    }
    with pytest.raises(HarnessSessionError, match="Restart"):
        session.apply_science_goal(active)
    session.supports_science_goal = True
    session.apply_science_goal({**active, "continue_previous": True})
    assert not session.science_goal.get("continue_previous")
    assert not session.science_goal["resume"]
    session.apply_science_goal({**active, "revision": 3, "enabled": False})
    session.apply_science_goal(active)
    assert not session.science_goal["enabled"]


async def test_real_worker_applies_sync_without_waiting_for_the_conversation(context, monkeypatch):
    """Exercise the real wire envelope, worker declaration and disk-to-API projection."""
    import platform_runtime

    from app.services.harness_sessions import HarnessSessionManager

    c = context
    sent, replies = [], asyncio.Queue()
    events = []
    wake = asyncio.Event()
    state = SimpleNamespace(
        session_id=c.sid, project_id=c.pid, research_deadline=None,
        append_transcript=lambda event, **fields: events.append((event, fields)),
    )
    worker = SimpleNamespace(
        state=state, client=None, base_dir=c.path.parent, config={"state_dir": str(c.path.parent)},
        _operation_active=True, _authorized_risk_classes=[], _autonomy_mode="autonomous",
        _wake_signal=lambda: wake,
    )

    class Pipe:
        returncode = None

        def __init__(self):
            self.stdin = self.stdout = self

        def write(self, raw):
            message = json.loads(raw)
            sent.append(message)
            platform_runtime._apply_request_scope(worker, message)
            receipt = {
                "type": "accepted", "request_id": message["request_id"],
                "supports_science_goal": True, "supports_review_pending": True,
            }
            replies.put_nowait((json.dumps(receipt) + "\n").encode())

        async def drain(self):
            pass

        async def readline(self):
            return await replies.get()

    manager = HarnessSessionManager()
    session = _ProjectHarnessSession(
        project_id=c.pid, session_id=c.sid, owner_user_id="u", platform_context_hash=None,
        process=Pipe(), stderr_task=None, provider_secrets=(),
    )
    session.supports_science_goal = True
    manager._sessions[manager._key(c.pid, c.sid)] = session
    monkeypatch.setattr(science_goals, "runtime", manager)
    try:
        async with session.claim():
            armed = await asyncio.wait_for(c.action("enable", 0), timeout=5)
            assert armed["status"] == "ready"
            assert sent[0]["science_goal"]["allow_intake"] is False
            assert sent[0]["authorized_risk_classes"] == []
            assert sent[0]["autonomy_mode"] == "autonomous"
            assert state.science_goal.data["goal_id"] == armed["goalId"]
            state.science_goal.engaged = True
            state.science_goal.owner = armed["goalId"]
            state.science_goal.data.update(goal="Original objective", status="running")
            state.science_goal._save("science_goal_iteration")
            disabled = await asyncio.wait_for(c.action("disable", 1), timeout=5)
            assert not disabled["enabled"] and disabled["goal"] == "Original objective"
            assert not state.science_goal.engaged and not state.science_goal.halted
            assert wake.is_set()
            enabled = await c.action("enable", 2)
            assert enabled["enabled"] and not state.science_goal.engaged
            ended = await c.action("end", 3)
            assert ended["goal"] == "Original objective"
            assert state.science_goal.data["status"] == "ended"
            assert [msg["op"] for msg in sent] == ["sync"] * 4
            assert (await c.read())["status"] == "ended"
    finally:
        replies.put_nowait(b"")
        await asyncio.sleep(0)


async def test_late_pause_cancels_the_entire_resume_before_model_dispatch(context, monkeypatch):
    from sqlalchemy import update

    c = context
    goal = await c.action("enable", 0)
    c.report(goal, origin_run_id="source")
    async with c.factory() as db:
        session = await db.get(SessionProjection, c.sid)
        scope = dict(tenant_id=session.tenant_id, workspace_id=session.workspace_id,
                     session_id=c.sid, project_id=c.pid)
        db.add(Run(
            id="source", **scope, status="completed", summary={},
            created_at=datetime.now(UTC) - timedelta(minutes=10),
        ))
        command = Command(
            **scope, run_id="pending-resume", actor_user_id=session.initiating_user_id,
            kind="run.continue", idempotency_key="science-resume:test:1",
            payload={
                "predecessorRunId": "source", "originRunId": "source",
                "scienceGoalId": goal["goalId"], "scienceGoalRevision": 1,
                "scienceGoalResume": True, "language": "en",
            },
        )
        db.add(command)
        await db.commit()

    original = local_execution.project_autonomy_policy
    paused = []
    calls = []

    async def change_while_checking(db, project, **kwargs):
        policy = await original(db, project, **kwargs)
        if not paused and await db.get(Run, command.run_id):
            control = (await db.get(SessionProjection, c.sid)).science_goal
            # The caller's ORM instance still sees its earlier, valid snapshot.
            await db.execute(
                update(SessionProjection).where(SessionProjection.session_id == c.sid)
                .values(science_goal={**control, "revision": 2, "enabled": False})
                .execution_options(synchronize_session=False)
            )
            paused.append(True)
        return policy

    async def should_not_dispatch(*args, **kwargs):
        calls.append(kwargs)
        raise AssertionError("A superseded resumption was dispatched")

    monkeypatch.setattr(local_execution, "project_autonomy_policy", change_while_checking)
    monkeypatch.setattr(local_execution, "_model_reply", should_not_dispatch)
    await science_goals._execute_resume(c.factory, command.id)
    assert paused and not calls
    async with c.factory() as db:
        assert (await db.get(Run, command.run_id)).status == "cancelled"


async def test_queued_message_from_before_enable_cannot_bind_the_goal(context, monkeypatch):
    from app.models.project import Project
    from app.models.user import User
    from app.services import turn_dispatch, turn_inputs

    c = context
    async with c.factory() as db:
        session = await db.get(SessionProjection, c.sid)
        user = await db.get(User, session.initiating_user_id)
        admission = await turn_inputs.admit(db, session, user, "Previous request")
    await c.action("enable", 0)
    calls = []
    original = local_execution._model_reply

    async def capture(*args, **kwargs):
        calls.append(kwargs["science_goal"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(local_execution, "_model_reply", capture)
    async with c.factory() as db:
        await turn_dispatch.run_ready(
            db, user=await db.get(User, user.id), project=await db.get(Project, c.pid),
            conversation=await db.get(SessionProjection, c.sid),
            command_id=admission.command.id, on_progress=turn_dispatch._silent,
        )
    assert len(calls) == 1 and not calls[0]["allow_intake"]
    assert (await c.read())["status"] == "ready"
