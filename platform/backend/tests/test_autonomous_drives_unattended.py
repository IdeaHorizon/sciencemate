"""The continuation loop is bounded and independent of who approves decisions."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.services import harness_sessions
from app.services.local_execution import AutonomyPolicy


@pytest.mark.parametrize("mode", ["assisted", "autonomous", "unattended", "continuous_research"])
@pytest.mark.parametrize("can_continue", [True, False])
async def test_forward_continuation_and_approval_as_independent_inputs(
    monkeypatch, mode, can_continue,
):
    manager = harness_sessions.HarnessSessionManager()
    session = harness_sessions._ProjectHarnessSession(
        project_id="p", session_id="s", owner_user_id="u", platform_context_hash=None,
        process=SimpleNamespace(returncode=None), stderr_task=None, provider_secrets=(),
    )
    calls = []

    async def get_session(**_kwargs):
        return session

    async def rpc(payload, **_kwargs):
        calls.append(payload)
        return {"data": {"status": "completed"}}

    monkeypatch.setattr(manager, "_get_or_create", get_session)
    monkeypatch.setattr(session, "_rpc_locked", rpc)
    await manager.turn(
        user=SimpleNamespace(id="u"), project_id="p", conversation_id="s", run_id="r",
        session_id="s", message="work", role_bindings={}, on_progress=None, on_protocol_event=None,
        autonomy=AutonomyPolicy(mode=mode, unattended=can_continue),
    )
    assert session.autonomy_mode == mode
    assert not session.authorized_risk_classes
    assert len(calls) == 1
    assert calls[0]["op"] == ("run_unattended" if can_continue else "turn")
    # The worker owns the live mode's default limit, including mid-turn changes.
    assert "max_turns" not in calls[0]
    assert "background_curation" not in calls[0]
    for setting in (True, False, "true"):
        await manager.turn(
            user=SimpleNamespace(id="u", preferences={"research": {"background_curation": setting}}),
            project_id="p", conversation_id="s", run_id="again", session_id="s",
            message="work", role_bindings={}, on_progress=None, on_protocol_event=None,
            autonomy=AutonomyPolicy(mode=mode, unattended=can_continue),
        )
        assert calls[-1].get("background_curation", False) is (setting is True)


def test_interactive_path_is_unchanged_by_default() -> None:
    signature = inspect.signature(harness_sessions._ProjectHarnessSession.turn)
    assert signature.parameters["unattended"].default is False
