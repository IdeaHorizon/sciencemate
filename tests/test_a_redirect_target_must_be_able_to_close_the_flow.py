"""A repair target is runnable, including services; no post-run permit role."""
from __future__ import annotations
import pytest
from core.loader import list_harnesses, node_is_runnable, node_owes_post_node_flow
from core.upstream_routing import upstream_candidates
from shared.tools.library.decision_package import _NORMAL_ACTIONS, record_decision_answer
_seq = iter(range(10_000))

def _recommend(tmp_path, target: str) -> dict:
    """走 reviewer 真正那条路：production 的 compose_review_critique handler。"""
    import asyncio

    from core.state import State
    from nodes._reviewer.tools.critique_builder import _compose_review_critique

    root = tmp_path / f"rev{next(_seq)}"
    root.mkdir(parents=True)
    state = State(run_id="r", node_type="_reviewer", root=root)
    return asyncio.run(_compose_review_critique(
        state, "set_recommended_action",
        recommended_action="redirect_upstream", target_node=target,
        feedback_to_next_run="补齐后重来",
    ))


def _flow_with_a_redirect_recommendation(tmp_path, target: str):
    from core.state import State

    base = tmp_path / f"run{next(_seq)}"
    base.mkdir()
    state = State.new(node_type="_orchestrator", base_dir=base, project_id="p1")
    entry = {
        "producing_node": "writing",
        "producing_run_id": "run-w-1",
        "artifact_ids": ["research_article__x"],
        "review_state": "done",
        "review_critique_artifact_id": "review_critique__c",
        "curator_state": "done",
        "decision_state": "pending",
        "decision_options": list(_NORMAL_ACTIONS),
        "recommended_target_node": target,
    }
    state.hook_state["pending_post_node_flow"] = [entry]
    return state



@pytest.mark.parametrize("target", ["literature", "data", "postprocess", "analysis", "writing"])
def test_review_can_suggest_any_existing_repair_node(tmp_path, target):
    assert _recommend(tmp_path, target)["status"] == "success"
    state = _flow_with_a_redirect_recommendation(tmp_path, target)
    entry = record_decision_answer(state,
        {"type": "decision_package", "producing_run_id": "run-w-1"},
        str(_NORMAL_ACTIONS.index("redirect_upstream") + 1))
    assert entry["decision_state"] == "action_authorized"
    assert entry["authorized_target_node"] == target


def test_nonexistent_target_is_reported_without_changing_the_accepted_decision(tmp_path):
    assert _recommend(tmp_path, "retired_analysis")["status"] == "error"
    state = _flow_with_a_redirect_recommendation(tmp_path, "retired_analysis")
    entry = record_decision_answer(state,
        {"type": "decision_package", "producing_run_id": "run-w-1"},
        str(_NORMAL_ACTIONS.index("redirect_upstream") + 1))
    assert entry["decision_state"] == "awaiting_human"
    assert entry.get("accepted_action") is None


def test_candidates_offer_real_services_and_no_new_node_owes_a_permit():
    assert "literature" in upstream_candidates("writing")
    for node in list_harnesses():
        assert node_is_runnable(node)
        assert not node_owes_post_node_flow(node)
    assert not node_is_runnable("definitely_not_a_node")
