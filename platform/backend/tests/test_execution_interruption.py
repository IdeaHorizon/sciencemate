"""One cancellation path, exact ownership, and worker-confirmed pause settlement."""

from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.harness_sessions import (
    AppRunBinding,
    HarnessSessionManager,
    _ProjectHarnessSession,
)


@pytest.mark.asyncio
async def test_management_receipt_releases_a_paused_worker_without_killing_it():
    result = {"status": "cancelled"}
    owner = SimpleNamespace(
        paused=True,
        pause_id="pending-choice",
        binding=object(),
        _rpc_locked=AsyncMock(return_value={"result": result, "occupancy": "idle"}),
        _kill=AsyncMock(),
    )
    owner._apply_result_pause = MethodType(_ProjectHarnessSession._apply_result_pause, owner)
    receipt = await _ProjectHarnessSession.deliver(
        owner, kind="stop", text="stop", author="user", run_id="run-1"
    )
    assert receipt["result"] == result
    assert owner.paused is False and owner.pause_id is None and owner.binding is None
    owner._kill.assert_not_called()
    assert owner._rpc_locked.call_args.args[0]["run_id"] == "run-1"


@pytest.mark.asyncio
async def test_late_interrupt_does_not_reach_a_different_run():
    manager = HarnessSessionManager()
    owner = SimpleNamespace(
        alive=True,
        binding=AppRunBinding(
            user_id="user", conversation_id="session", session_id="session", run_id="new"
        ),
        deliver=AsyncMock(),
    )
    manager._sessions[manager._key("project", "session")] = owner
    with pytest.raises(ValueError, match="no longer current"):
        await manager.interrupt_run(
            user_id="user", project_id="project", session_id="session", run_id="old", reason="stop"
        )
    owner.deliver.assert_not_called()
