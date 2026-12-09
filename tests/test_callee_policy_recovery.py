import pytest

from core import callee_policy
from core.conversation_store import restore_snapshot, state_snapshot
from core.harness import NodeHarness
from core.state import State


def harness(nodes):
    return NodeHarness(node_type="writing", version="1.0", system_prompt="Write", callable_nodes=nodes)


def writing_state(tmp_path):
    return State(run_id="writing", node_type="writing", root=tmp_path)


@pytest.mark.parametrize(("restriction", "expected"), [(None, ["_reviewer"]), ([], []), (["postprocess"], [])])
def test_recovery_updates_the_declaration_but_cannot_expand_an_explicit_limit(tmp_path, restriction, expected):
    original = writing_state(tmp_path)
    original._parent_callable_nodes = restriction
    callee_policy.bind(original, harness(["postprocess"]))
    old = state_snapshot(original)

    resumed = writing_state(tmp_path)
    restore_snapshot(resumed, old)
    callee_policy.bind(resumed, harness(["postprocess"]))
    assert resumed.hook_state["_callee_policy"] == old["hook_state"]["_callee_policy"]
    callee_policy.bind(resumed, harness(["_reviewer"]))
    assert callee_policy.effective(resumed) == expected
    assert resumed.hook_state["_callee_policy"]["declaration_sha256"] != old["hook_state"]["_callee_policy"]["declaration_sha256"]


def test_an_unverified_checkpoint_retains_its_limits_and_honors_current_revocations(tmp_path):
    resumed = writing_state(tmp_path)
    restore_snapshot(resumed, {"hook_state": {"_callable_nodes": ["postprocess"]}})
    callee_policy.bind(resumed, harness(["_reviewer"]))
    assert callee_policy.effective(resumed) == []
    assert callee_policy.legacy_migration_blocked(resumed, "_reviewer")
    assert not callee_policy.legacy_migration_blocked(resumed, "postprocess")
    assert "_callable_nodes" not in state_snapshot(resumed)["hook_state"]


def test_a_default_without_a_valid_declaration_cannot_grant_new_authority(tmp_path):
    original = writing_state(tmp_path)
    callee_policy.bind(original, harness(["postprocess"]))
    snapshot = state_snapshot(original)
    snapshot["hook_state"]["_callee_policy"]["declaration_sha256"] = "unverified"

    resumed = writing_state(tmp_path)
    restore_snapshot(resumed, snapshot)
    callee_policy.bind(resumed, harness(["_reviewer"]))
    assert callee_policy.effective(resumed) == []
    assert callee_policy.legacy_migration_blocked(resumed, "_reviewer")
