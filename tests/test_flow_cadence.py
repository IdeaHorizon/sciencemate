"""Old cadence declarations are readable metadata, not an execution chain."""
from core.harness import NodeHarness
from core.closure import open_post_node_flows
from types import SimpleNamespace
import pytest


@pytest.mark.parametrize("cadence", ["full", "review_only", "review_curate", "none"])
def test_cadence_never_creates_new_mandatory_review_or_decision(cadence):
    harness = NodeHarness(node_type="analysis", post_run_flow=cadence)
    assert not harness.owes_post_node_review
    assert not harness.owes_post_node_flow
    assert not harness.defers_decision_to_analysis


def test_automatic_pending_and_deferred_history_never_become_outstanding_user_choices():
    entries = [{"decision_state": phase} for phase in
               ("pending", "deferred_to_analysis", "done", "aborted")]
    state = SimpleNamespace(hook_state={"pending_post_node_flow": entries})
    assert open_post_node_flows(state) == ()


def test_already_issued_user_pause_and_accepted_action_remain_visible():
    entries = [{"decision_state": phase} for phase in
               ("awaiting_human", "awaiting_manual_edit", "action_authorized", "action_in_progress")]
    state = SimpleNamespace(hook_state={"pending_post_node_flow": entries})
    assert open_post_node_flows(state) == tuple(entries)
