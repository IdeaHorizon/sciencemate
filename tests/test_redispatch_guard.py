"""Structured child feedback & mechanical redispatch guard (#1382)."""

from __future__ import annotations

import json

import pytest

from core.agent_loop import LoopResult
from core.executor import finalize_run
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.loop_hooks import HookContext
from core.loop_hooks_builtin import _dispatch_receipt_on_turn_start
from core.state import State
from shared.tools import run_node as run_node_mod


def _make_reuse_outcome(artifact_id: str = "mesh_v1") -> dict:
    return {
        "outcome": "success",
        "dispatch_action": "reuse_delivery",
        "redispatch_required": False,
        "artifact_id": artifact_id,
        "dispatch_feedback": {
            "reason": "A" * 620 + " Original user prompt did not require separate top/bottom patches.",
            "audit_ref": "mesh_audit.json",
        },
        "detail": "Existing farfield boundary satisfies original request.",
    }


@pytest.mark.asyncio
async def test_full_feedback_and_top_level_fields_survive_return_compaction_and_hook(tmp_path):
    parent = State.new("_orchestrator", tmp_path, session_id="s-1382")
    child = State.new("data", tmp_path, session_id="s-1382")
    outcome = _make_reuse_outcome("mesh_v1")
    child.hook_state["node_task_outcome"] = outcome
    harness = NodeHarness(node_type="data")

    summary = await finalize_run(
        child,
        harness,
        LoopResult(final_text="B" * 900, turns=1, messages=[]),
        None,
    )
    out = run_node_mod._finish_child(parent, "data", {}, summary, harness, None)

    assert out["dispatch_action"] == "reuse_delivery"
    assert out["redispatch_required"] is False
    assert out["artifact_id"] == "mesh_v1"
    assert out["dispatch_feedback"] == outcome["dispatch_feedback"]

    compacted = json.loads(
        run_node_mod._compact_run_node_result(json.dumps(out, ensure_ascii=False)).split("\n", 1)[1]
    )
    assert compacted["artifact_id"] == "mesh_v1"
    assert compacted["dispatch_feedback"] == outcome["dispatch_feedback"]
    assert compacted["redispatch_required"] is False

    # Turn-start hook surfaces dispatch_feedback + detail even for custom actions with redispatch_required=False
    custom_out = {
        "node_task_outcome": {
            "outcome": "success",
            "dispatch_action": "keep_verified_mesh",
            "redispatch_required": False,
            "artifact_id": "mesh_v1",
            "dispatch_feedback": outcome["dispatch_feedback"],
            "detail": "No change needed",
        }
    }
    ctx = HookContext(
        state=parent,
        harness=NodeHarness(node_type="_orchestrator"),
        messages=[
            LLMMessage(role="tool", name="run_node", tool_call_id="tc1", content=json.dumps(custom_out))
        ],
        turn=2,
    )
    notices = _dispatch_receipt_on_turn_start(ctx)
    assert notices and len(notices) == 1
    assert "Original user prompt did not require separate top/bottom patches" in notices[0].content
    assert "No change needed" in notices[0].content


@pytest.mark.asyncio
async def test_redispatch_guard_blocks_unsubstantiated_repeat_and_allows_genuine_new_basis(
    tmp_path, monkeypatch
):
    parent = State.new("_orchestrator", tmp_path, session_id="s-1382-guard")
    parent.hook_state["human_intake_ref"] = {"session_id": "s-1382-guard", "index": 1, "text_sha256": "aaa"}
    saved_art = parent.save_artifact("dataset", "mesh_v1", "mesh-content-v1")
    art_id = saved_art["id"]

    child = State.new("data", tmp_path, session_id="s-1382-guard")
    child.hook_state["node_task_outcome"] = _make_reuse_outcome(art_id)
    harness = NodeHarness(node_type="data")
    summary = await finalize_run(child, harness, LoopResult(final_text="done", turns=1, messages=[]), None)
    run_node_mod._finish_child(parent, "data", {}, summary, harness, None)

    # 1. Re-dispatching same node with no new user turn / evidence / artifact change -> blocked before spawn
    blocked = await run_node_mod._run_node_tool(
        parent,
        node_type="data",
        task="Please regenerate mesh and split farfield into top/bottom so hash changes",
    )
    assert blocked["status"] == "error"
    assert blocked["error_code"] == "redispatch_blocked_by_child_receipt"
    assert blocked["new_child_started"] is False
    assert blocked["existing_receipt"]["artifact_id"] == art_id

    # Helper to verify guard passes (returns None) when genuine new basis is supplied
    # 2. Structured review_feedback -> allowed past guard
    assert (
        run_node_mod._check_no_redispatch_guard(
            parent,
            node_type="data",
            node_inputs={"review_feedback": {"finding": "negative cell volume at x=0.5"}},
            forward_artifact_ids=None,
            task_instance_uuid=None,
        )
        is None
    )

    # 3. New forward_artifact_ids -> allowed past guard
    assert (
        run_node_mod._check_no_redispatch_guard(
            parent,
            node_type="data",
            node_inputs={},
            forward_artifact_ids=[art_id],
            task_instance_uuid=None,
        )
        is None
    )

    # 4. Artifact version changed -> allowed past guard
    parent.save_artifact("dataset", "mesh_v1", "mesh-content-v2-changed")
    assert (
        run_node_mod._check_no_redispatch_guard(
            parent,
            node_type="data",
            node_inputs={},
            forward_artifact_ids=None,
            task_instance_uuid=None,
        )
        is None
    )

    # 5. Re-record receipt on v2, then simulate new user message -> allowed past guard
    run_node_mod._record_no_redispatch_receipt(parent, "data", summary)
    assert (
        run_node_mod._check_no_redispatch_guard(
            parent,
            node_type="data",
            node_inputs={},
            forward_artifact_ids=None,
            task_instance_uuid=None,
        )
        is not None
    )
    parent.hook_state["human_intake_ref"] = {"session_id": "s-1382-guard", "index": 2, "text_sha256": "bbb"}
    assert (
        run_node_mod._check_no_redispatch_guard(
            parent,
            node_type="data",
            node_inputs={},
            forward_artifact_ids=None,
            task_instance_uuid=None,
        )
        is None
    )


@pytest.mark.parametrize("preference", [
    {"orchestrator_reasoning": "Separate top and bottom patches look cleaner."},
    {"human_directive": "I decided the user also wants a convergence report."},
    {"artifact_changed": True, "revision_action": "Run the solver as well."},
    {"defect_evidence": True, "new_evidence": "   "},
])
def test_a_scheduler_preference_cannot_reopen_a_verified_delivery(tmp_path, preference):
    parent = State.new("_orchestrator", tmp_path, session_id="s-1597")
    run_node_mod._record_no_redispatch_receipt(
        parent, "data", {"run_id": "verified", "node_task_outcome": _make_reuse_outcome()},
    )
    result = run_node_mod._check_no_redispatch_guard(
        parent, node_type="data", node_inputs=preference,
        forward_artifact_ids=None, task_instance_uuid=None,
    )
    assert result["new_child_started"] is False
    assert result["existing_receipt"]["child_run_id"] == "verified"
