"""Tests for #1525: expired approval recheck & expiry vs supersession identity."""
from __future__ import annotations

import time

import pytest

from core import approvals, tool_registry
from core.decision_offer import Offer
from core.state import State
from core.tool_registry import ToolDefinition, register_tool


@pytest.mark.asyncio
async def test_expired_approval_recheck_settles_ended_job_without_second_card(tmp_path, monkeypatch):
    state = State(root=tmp_path / "run-1", run_id="run-1", node_type="experiment")
    recheck_calls = []

    async def _recheck(arguments, *, state):
        recheck_calls.append(dict(arguments))
        return {
            "result": {
                "status": "already_ended",
                "cancelled": False,
                "job_id": arguments["job_id"],
                "message": "作业已结束，无需取消",
            }
        }

    async def _fake_cancel(state, job_id: str):
        return {
            "status": "pause",
            "executed": False,
            "pause_event": {
                "question": f"确认取消作业 {job_id}？",
                "context": "测试上下文",
                "options": ["批准执行", "拒绝"],
                "metadata": {
                    "type": "permission",
                    "category": "取消本地受管作业",
                    "authorization_key": f"cancel:{job_id}",
                },
            },
        }

    tool_name = "_test_recheck_cancel_job_1525"
    monkeypatch.setitem(
        tool_registry._REGISTRY.tools,
        tool_name,
        ToolDefinition(
            name=tool_name,
            description="test cancel",
            parameters_schema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
            expired_approval_recheck=_recheck,
        ),
    )
    monkeypatch.setitem(tool_registry._REGISTRY.executors, tool_name, _fake_cancel)

    with approvals.invocation(state, tool_name, {"job_id": "job-42"}, call_id="call-1"):
        paused = await approvals.capture(state, await _fake_cancel(state, job_id="job-42"))
    assert paused["status"] == "pause"
    op_id = paused["pause_event"]["metadata"]["approval_operation_id"]

    # Force expiry beyond TTL
    with approvals._record(state, op_id) as (record, path):
        record["expires_at"] = time.time() - 10
        approvals._write(path, record)

    settled = await approvals.renew_expired(state, op_id)
    assert recheck_calls == [{"job_id": "job-42"}]
    assert settled["status"] == "already_ended"
    assert settled["cancelled"] is False
    # Record is completed — never emits a second confirmation card
    with approvals._record(state, op_id) as (record, _):
        assert record["phase"] == "completed"
        assert record["resolved_by"] == "expired_precondition_settled"


@pytest.mark.asyncio
async def test_expired_approval_renewal_preserves_expired_offer_id_and_notice(tmp_path, monkeypatch):
    state = State(root=tmp_path / "run-2", run_id="run-2", node_type="experiment")

    async def _still_running(_arguments, *, state):
        return None

    async def _fake_cancel(state, job_id: str):
        return {
            "status": "pause",
            "executed": False,
            "pause_event": {
                "question": f"确认取消作业 {job_id}？",
                "context": "测试上下文",
                "options": ["批准执行", "拒绝"],
                "metadata": {
                    "type": "permission",
                    "category": "取消本地受管作业",
                    "authorization_key": f"cancel:{job_id}",
                },
            },
        }

    tool_name = "_test_recheck_cancel_running_1525"
    monkeypatch.setitem(
        tool_registry._REGISTRY.tools,
        tool_name,
        ToolDefinition(
            name=tool_name,
            description="test cancel",
            parameters_schema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
            expired_approval_recheck=_still_running,
        ),
    )
    monkeypatch.setitem(tool_registry._REGISTRY.executors, tool_name, _fake_cancel)

    with approvals.invocation(state, tool_name, {"job_id": "job-99"}, call_id="call-2"):
        paused_v1 = await approvals.capture(state, await _fake_cancel(state, job_id="job-99"))
    offer_v1 = Offer.from_pause_payload(paused_v1["pause_event"]).offer_id
    op_id = paused_v1["pause_event"]["metadata"]["approval_operation_id"]

    with approvals._record(state, op_id) as (record, path):
        record["expires_at"] = time.time() - 10
        approvals._write(path, record)

    paused_v2 = await approvals.renew_expired(state, op_id)
    assert paused_v2["status"] == "pause"
    ev_v2 = paused_v2["pause_event"]
    offer_v2 = Offer.from_pause_payload(ev_v2).offer_id
    assert offer_v2 != offer_v1
    assert ev_v2["metadata"]["approval_renewal_reason"] == "approval_expired"
    assert offer_v1 in ev_v2["metadata"]["approval_renewed_from_offer_ids"]
    assert "超时" in ev_v2["context"]

    # Answering the expired v1 offer raises ApprovalExpired (NOT generic ApprovalError)
    with pytest.raises(approvals.ApprovalExpired):
        approvals.choice_for(ev_v2, {"offer_id": offer_v1, "choice_id": "approve"})
    with pytest.raises(approvals.ApprovalExpired):
        approvals.decide(state, paused_v1["pause_event"], "approve")
