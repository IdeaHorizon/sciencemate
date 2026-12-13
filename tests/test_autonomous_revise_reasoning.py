"""Autonomous REVISE keeps orchestrator_reasoning separate from human_note (#1503)."""

from __future__ import annotations

import pytest

from core import context_engine, pause_driver
from core.decision_offer import Choice, Offer, PAUSE_OFFER_KEY
from core.state import State
from nodes.experiment.tools import run_bootstrap
from shared.tools.library import decision_package


def _seed_flow(state: State, *, review_feedback: str = "minor wording tweak") -> tuple[dict, dict]:
    offer = Offer(
        decision_id="decision:run_exp_1:1",
        kind="decision_package",
        question="How should we proceed?",
        choices=(
            Choice(id="proceed", label="Proceed"),
            Choice(id="revise", label="Revise"),
            Choice(id="abort", label="Abort"),
        ),
        recommended_id="revise",
    ).to_pause_payload()
    pause_payload = {
        **offer,
        PAUSE_OFFER_KEY: offer,
        "metadata": {
            "type": "decision_package",
            "producing_run_id": "run_exp_1",
            "decision_id": "decision:run_exp_1:1",
            "offer_id": offer["offer_id"],
        },
    }
    entry = {
        "producing_node": "experiment",
        "producing_run_id": "run_exp_1",
        "artifact_ids": ["experiment_log__arc"],
        "producing_node_inputs": {"experiment_spec": {"task": "verify ARC stark map"}},
        "review_state": "done",
        "review_critique_artifact_id": "review_critique__1",
        "decision_state": "pending",
        "decision_id": "decision:run_exp_1:1",
        "decision_offer": offer,
        "recommended_feedback": review_feedback,
    }
    state.hook_state["pending_post_node_flow"] = [entry]
    return entry, pause_payload


@pytest.mark.asyncio
async def test_autonomous_revise_propagates_orchestrator_reasoning_without_spoofing_human(
    tmp_path, monkeypatch
):
    state = State.new("_orchestrator", tmp_path, session_id="s-1503")
    entry, pause_payload = _seed_flow(state)

    unit_fix = "StarkMap.diagonalise expects V/m (not V/cm) and calc.y outputs GHz (not cm^-1)."
    updated = decision_package.record_decision_answer(
        state,
        pause_payload,
        {"offer_id": pause_payload["offer_id"], "choice_id": "revise", "note": unit_fix},
        decided_by="orchestrator",
    )
    assert updated is entry
    assert entry["orchestrator_reasoning"] == unit_fix
    assert not entry.get("human_note")

    captured: list[dict] = []

    async def fake_run_node(st, node_type, *, node_inputs=None, **_kwargs):
        captured.append({"node_type": node_type, "node_inputs": dict(node_inputs or {})})
        return {"status": "success", "child_run_id": "run_exp_2"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", fake_run_node)
    result = await pause_driver.execute_authorized_action(state, entry)
    assert result["status"] == "success", result
    assert len(captured) == 1
    dispatched = captured[0]["node_inputs"]
    assert dispatched["orchestrator_reasoning"] == unit_fix
    assert dispatched["human_directive"] == ""
    assert unit_fix in dispatched["reviewer_feedback"]
    assert "非用户直接指令" in dispatched["reviewer_feedback"]
    assert "minor wording tweak" in dispatched["reviewer_feedback"]

    rendered = context_engine.render_node_inputs(dispatched)
    assert "### 本轮返修要求" in rendered
    assert unit_fix in rendered
    assert "orchestrator_reasoning" in rendered

    child_state = State.new("experiment", tmp_path, session_id="s-1503")
    child_state.hook_state["node_inputs"] = dispatched
    page = run_bootstrap.one_page(child_state, {"obligations": {}})
    assert unit_fix in page
    assert "编排方返修依据（非用户指令）" in page


@pytest.mark.asyncio
async def test_human_note_clears_stale_orchestrator_reasoning_and_sets_human_directive(
    tmp_path, monkeypatch
):
    state = State.new("_orchestrator", tmp_path, session_id="s-1503-human")
    entry, pause_payload = _seed_flow(state)
    entry["orchestrator_reasoning"] = "stale orchestrator note"

    updated = decision_package.record_decision_answer(
        state,
        pause_payload,
        {
            "offer_id": pause_payload["offer_id"],
            "choice_id": "revise",
            "note": "Please fix the x-axis range to 0..500 V/m.",
        },
        decided_by="human",
    )
    assert updated is entry
    assert entry["human_note"] == "Please fix the x-axis range to 0..500 V/m."
    assert not entry.get("orchestrator_reasoning")

    captured: list[dict] = []

    async def fake_run_node(st, node_type, *, node_inputs=None, **_kwargs):
        captured.append(dict(node_inputs or {}))
        return {"status": "success", "child_run_id": "run_exp_3"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", fake_run_node)
    result = await pause_driver.execute_authorized_action(state, entry)
    assert result["status"] == "success", result
    dispatched = captured[0]
    assert dispatched["human_directive"] == "Please fix the x-axis range to 0..500 V/m."
    assert "orchestrator_reasoning" not in dispatched
    assert "课题负责人的直接指示" in dispatched["reviewer_feedback"]


@pytest.mark.asyncio
async def test_empty_reasoning_preserves_reviewer_feedback_only(tmp_path, monkeypatch):
    state = State.new("_orchestrator", tmp_path, session_id="s-1503-empty")
    entry, pause_payload = _seed_flow(state, review_feedback="Fix citation year in Table 1.")

    updated = decision_package.record_decision_answer(
        state,
        pause_payload,
        {"offer_id": pause_payload["offer_id"], "choice_id": "revise", "note": ""},
        decided_by="orchestrator",
    )
    assert updated is entry

    captured: list[dict] = []

    async def fake_run_node(st, node_type, *, node_inputs=None, **_kwargs):
        captured.append(dict(node_inputs or {}))
        return {"status": "success", "child_run_id": "run_exp_4"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", fake_run_node)
    result = await pause_driver.execute_authorized_action(state, entry)
    assert result["status"] == "success", result
    dispatched = captured[0]
    assert dispatched["reviewer_feedback"] == "Fix citation year in Table 1."
    assert "orchestrator_reasoning" not in dispatched
    assert dispatched["human_directive"] == ""
