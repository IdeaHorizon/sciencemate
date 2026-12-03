"""Workflow history has no authority to seize another turn or require a card."""
from types import SimpleNamespace

from core.closure import open_post_node_flows
from core.loop_hooks import get_loop_hook
import core.loop_hooks_builtin


def test_legacy_reminder_name_is_readable_but_cannot_issue_new_instructions():
    hook = get_loop_hook("post_node_review_flow_reminder")
    assert hook is not None
    assert hook.on_turn_start is None
    assert hook.on_before_finish is None


def test_old_automatic_stall_counters_never_become_a_user_pause():
    entries = [{"decision_state": "pending", "review_state": "failed_awaiting_human",
                "flow_stall_rounds": 999},
               {"decision_state": "deferred_to_analysis", "flow_stall_rounds": 999}]
    state = SimpleNamespace(hook_state={"pending_post_node_flow": entries})
    assert open_post_node_flows(state) == ()


def test_real_already_presented_user_choice_is_preserved_without_replaying_it():
    entry = {"decision_state": "awaiting_human", "flow_stall_rounds": 999}
    state = SimpleNamespace(hook_state={"pending_post_node_flow": [entry]})
    assert open_post_node_flows(state) == (entry,)
    assert entry["decision_state"] == "awaiting_human"
