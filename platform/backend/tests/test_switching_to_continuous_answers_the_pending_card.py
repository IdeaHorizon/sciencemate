"""A mode switch requests a review. A recommendation is never a human reply."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import local_execution
from app.services.harness_sessions import (
    SANDBOX_PROTOCOL_VERSION,
    AppRunBinding,
    HarnessSessionStaleError,
    PendingReview,
    _probe_worker_status,
    _ProjectHarnessSession,
)
from app.services.local_execution import AutonomyPolicy
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401

_BINDING = AppRunBinding("u", "s", "r", "s")


@pytest.mark.parametrize(("mode", "approval_capable"), [
    ("autonomous", False), ("unattended", False),
    ("continuous_research", False), ("continuous_research", True),
])
async def test_old_worker_keeps_latest_scope_until_restart(mode, approval_capable, caplog):
    session = _ProjectHarnessSession(
        project_id="p", session_id="s", owner_user_id="u", platform_context_hash=None,
        process=SimpleNamespace(returncode=None), stderr_task=None, provider_secrets=(),
    )
    session.authorized_risk_classes = ["*"]

    async def rpc(payload, **_kwargs):
        assert payload["op"] == "status"
        return {"type": "status", "sandbox_protocol_version": SANDBOX_PROTOCOL_VERSION,
                "supports_review_pending": approval_capable}

    session._rpc_locked = rpc
    assert await _probe_worker_status(session)
    session._authorize(AutonomyPolicy(mode=mode, authorized_risk_classes=("compute",)))
    assert session.autonomy_mode == "assisted"
    assert session.authorized_risk_classes == ["compute"]
    assert "worker restart" in caplog.text
    assert session.pending_review() is None


async def test_create_and_update_keep_mode_and_permission_scope_separate(
    runtime_client, monkeypatch,  # noqa: F811
):
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    requests = []
    monkeypatch.setattr(local_execution, "review_pending_decisions", requests.append)
    for override, expected in [
        ({"operation_mode": "continuous_research"}, "continuous_research"),
        ({}, "autonomous"), ({"operation_mode": "unattended"}, "unattended"),
    ]:
        created = await client.post(
            "/api/v1/projects/", headers=headers, json={"name": expected, **override},
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["id"]
        url = f"/api/v1/projects/{project_id}"
        config = (await client.get(url, headers=headers)).json()["config"]
        assert config["operation_mode"] == expected
        assert not config["autonomous_authorized_risk_classes"]

    async def update(**changes):
        reply = await client.patch(url + "/config", headers=headers, json=changes)
        assert reply.status_code == 200, reply.text
        return (await client.get(url, headers=headers)).json()["config"]

    invalid = await client.patch(url + "/config", headers=headers, json={"operation_mode": None})
    assert invalid.status_code == 422
    await update(operation_mode="assisted")
    await update(cycle_soft_limit=2)
    assert not requests
    config = await update(operation_mode="unattended")
    assert config["operation_mode"] == "unattended"
    assert not config["autonomous_authorized_risk_classes"]
    await update(operation_mode="unattended")
    await update(cycle_soft_limit=3)
    assert requests == [project_id]
    for mode in ("unattended", "assisted", "continuous_research", "autonomous"):
        await update(
            operation_mode="autonomous", autonomous_authorized_risk_classes=[" * ", "compute"],
        )
        config = await update(operation_mode=mode)
        assert config["operation_mode"] == mode
        assert config["autonomous_authorized_risk_classes"] == ["compute"]
    assert requests == [project_id] * 8


@pytest.mark.parametrize("mode, status, still_paused, should_review", [
    ("autonomous", "waiting_human", True, True),
    ("unattended", "waiting_human", True, True),
    ("autonomous", "waiting_permission", True, False),
    ("unattended", "waiting_permission", True, True),
    ("continuous_research", "waiting_permission", True, True),
    ("unattended", "waiting_human", False, False),
    ("unattended", "completed", True, False),
])
async def test_review_only_the_live_run(monkeypatch, mode, status, still_paused, should_review):
    target = PendingReview(_BINDING, "pause", "offer", mode, ())
    calls = []

    class DB:
        async def get(self, cls, _key):
            return {
                "Run": SimpleNamespace(status=status, project_id="p", session_id="s"),
                "User": SimpleNamespace(id="u"),
                "SessionProjection": SimpleNamespace(archived_at=None, lifecycle_status="active"),
                "Project": SimpleNamespace(status="active", deletion_requested_at=None),
            }[cls.__name__]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            pass

    async def capture(_db, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("app.database.get_session_factory", lambda: DB)
    monkeypatch.setattr(local_execution, "execute_local_turn", capture)
    monkeypatch.setattr(
        local_execution.harness_session_manager, "paused_binding",
        lambda *_: _BINDING if still_paused else None,
    )
    await local_execution._review_pause("p", target)
    assert len(calls) == int(should_review)
    if should_review:
        assert calls[0]["review_pending"] == target
        assert calls[0]["message"] == ""
        assert calls[0]["answer_run_id"] == "r"
        assert "choice" not in calls[0]


@pytest.mark.parametrize("stale", [None, "pause_id", "offer_id", "autonomy_mode"])
async def test_review_needs_a_capable_worker_and_the_same_pause_and_policy(stale):
    session = _ProjectHarnessSession(
        project_id="p", session_id="s", owner_user_id="u", platform_context_hash=None,
        process=SimpleNamespace(returncode=None), stderr_task=None, provider_secrets=(),
    )
    session.binding = _BINDING
    pause = {
        "status": "paused", "pause_id": "pause",
        "pause_event": {"pending_tool_call_id": "pause", "offer": {"offer_id": "offer"}},
    }
    await session._apply_result_pause(pause)
    session._authorize(AutonomyPolicy(mode="autonomous"))
    calls = []
    capabilities = {}

    async def rpc(payload, **_kwargs):
        if payload["op"] == "sync":
            return {"type": "accepted", **capabilities}
        calls.append(payload)
        return {"type": "result", "data": pause}

    session._rpc_locked = rpc
    await session.sync_scope()
    assert session.pending_review() is None  # Old workers might accept "" as a human reply.
    capabilities["supports_review_pending"] = True
    await session.sync_scope()
    target = session.pending_review()
    assert target == PendingReview(_BINDING, "pause", "offer", "autonomous", ())

    async def answer():
        return await session.answer(
            binding=_BINDING, answer="", review_pending=target,
            on_progress=None, on_protocol_event=None,
        )

    if stale:
        setattr(session, stale, "changed")
        with pytest.raises(HarnessSessionStaleError):
            await answer()
        assert not calls
        return
    result = await answer()
    assert result["status"] == "paused"
    assert session.pending_review() == target
    assert len(calls) == 1
    assert calls[0]["op"] == "answer"
    assert calls[0]["pause_id"] == "pause"
    assert calls[0]["review_pending"] is True
    assert calls[0]["answer"] == ""
    assert "choice" not in calls[0]


async def test_worker_abstains_without_writing_a_human_message_or_a_second_card(
    runtime_client, monkeypatch,  # noqa: F811
):
    from sqlalchemy import select

    from app.models.execution import Command, Run, RunAttempt, SessionMessage, SessionProjection
    from app.services.harness_transcript_ingest import _session_runtime_root
    from app.services.sessions import append_session_message

    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    project_id = (await client.get("/api/v1/projects/", headers=headers)).json()[0]["id"]
    created = await client.post(
        f"/api/v1/projects/{project_id}/sessions", headers=headers, json={"title": "Review"},
    )
    session_id = created.json()["id"]
    run_id = "run-pending-review"
    async with factory() as db:
        session = await db.get(SessionProjection, session_id)
        binding = AppRunBinding(session.initiating_user_id, session_id, run_id, session_id)
        scope = dict(
            tenant_id=session.tenant_id, workspace_id=session.workspace_id,
            project_id=project_id, session_id=session_id,
        )
        db.add(Run(id=run_id, **scope, status="waiting_human", summary={}))
        db.add(RunAttempt(**scope, run_id=run_id, attempt_no=1, status="running"))
        await append_session_message(
            db, session_id=session_id, role="assistant", content="是否修改？",
            actor_user_id=None, run_id=run_id, offer_id="offer",
        )
        await db.commit()
    transcript = _session_runtime_root(project_id, session_id) / "dialogue" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("")
    target = PendingReview(binding, "pause", "offer", "autonomous", ())

    async def abstain(**kwargs):
        assert kwargs["answer"] == "" and not kwargs.get("choice")
        assert kwargs["review_pending"] == target
        return {
            "status": "paused", "_session_resumable": True, "run_id": run_id,
            "tokens_used_delta": 0, "artifact_paths": [], "transcript_path": str(transcript),
            "pause_id": "pause", "pause_event": {
                "question": "是否修改？", "pending_tool_call_id": "pause",
                "offer": {"offer_id": "offer"}, "metadata": {"type": "decision_package"},
            },
        }

    monkeypatch.setattr(
        local_execution.harness_session_manager, "paused_binding", lambda *_: binding,
    )
    monkeypatch.setattr(local_execution.harness_session_manager, "answer", abstain)
    await local_execution._review_pause(project_id, target)
    async with factory() as db:
        messages = (await db.scalars(select(SessionMessage))).all()
        assert [(m.role, m.offer_id) for m in messages] == [("assistant", "offer")]
        assert (await db.get(Run, run_id)).status == "waiting_human"
        command = await db.scalar(select(Command).where(Command.run_id == run_id))
        assert command.payload["reviewPending"] == "pause"
        assert "message" not in command.payload
        assert command.result["review"] == "abstained"
