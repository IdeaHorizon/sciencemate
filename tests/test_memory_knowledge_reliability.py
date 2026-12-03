"""Scientific conditions survive public writes, delivery and recovery."""
import json

import pytest

from core import memory as M
from core.harness import NodeHarness
from core.loop_hooks import HookContext
from core.loop_hooks_builtin import _memory_delta_on_turn_start, _memory_onboarding_on_turn_start
from core.memory_delivery import onboarding_slice
from core.state import State
from shared.tools.library.kb import write_claim
from shared.tools.library.memory_tools import _memory_note


@pytest.fixture
def state(tmp_path):
    s = State.new("analysis", tmp_path / "runs", project_id="reliability")
    s.project_worktree = tmp_path / "worktree"
    s.project_worktree.mkdir()
    return s


@pytest.mark.asyncio
async def test_different_scientific_conditions_are_not_duplicate_lessons(state):
    a = "Before launching the next simulation on the cluster use timestep 0.005 for low density."
    b = "Before launching the next simulation on the cluster use timestep 0.0005 for high density."
    assert (await _memory_note(state, a))["created"]
    assert (await _memory_note(state, b))["created"]
    assert {e.text for e in M.manual_entries(state)} == {a, b}


@pytest.mark.asyncio
async def test_duplicate_lesson_retains_every_consumer_and_origin(state):
    text = "Preserve the original error and backend identity before changing numerical parameters."
    await _memory_note(state, text, nodes=["experiment"], tools=["run_bash"])
    original = M.manual_entries(state)[0]
    other = State.new("analysis", state.root.parent)
    other.project_worktree = state.project_worktree
    assert not (await _memory_note(other, text, nodes=["analysis"], tools=["execute_python"]))["created"]
    entry = M.manual_entries(other)[0]
    assert entry.entry_id == original.entry_id
    assert entry.revision > original.revision
    assert set(entry.evidence_runs) >= {state.run_id, other.run_id}
    assert set(entry.nodes) == {"experiment", "analysis"}
    assert onboarding_slice(other, "analysis", ["execute_python"])


@pytest.mark.asyncio
async def test_new_lesson_is_delivered_in_an_existing_run_once_per_revision(state):
    h = NodeHarness(node_type="analysis", tools=["execute_python"])
    assert _memory_delta_on_turn_start(HookContext(h, state, [], 1)) is None
    await _memory_note(state, "New observation: check energy drift at the original timestep.")
    messages = _memory_delta_on_turn_start(HookContext(h, state, [], 2))
    assert messages and "original timestep" in messages[0].content
    assert _memory_delta_on_turn_start(HookContext(h, state, [], 3)) is None
    # JSON persistence must retain the delivery watermark across a restart.
    state.hook_state = json.loads(json.dumps(state.hook_state))
    assert _memory_delta_on_turn_start(HookContext(h, state, [], 40)) is None


@pytest.mark.asyncio
async def test_real_harness_tool_names_match_cross_node_lessons(state):
    await _memory_note(state, "Use the declared backend when running numerical Python.",
                       nodes=["experiment"], tools=["execute_python"])
    h = NodeHarness(node_type="analysis", tools=["execute_python"])
    messages = _memory_onboarding_on_turn_start(HookContext(h, state, [], 1))
    assert messages and "declared backend" in messages[0].content


@pytest.mark.asyncio
async def test_claims_bind_every_condition_to_their_evidence(state):
    reports = [state.save_artifact("analysis_report", f"measurement_{i}", f"density={d}, dt={dt}")
               for i, (d, dt) in enumerate([("low", .005), ("high", .0005)])]
    claims = [await write_claim(state, "The integrator was stable in the tested configuration.", "empirical",
        sources=[r["id"]], scope="project", orphan_reason="Controlled numerical evidence",
        scope_dimensions={"dataset": "fluid", "density": d, "timestep": dt})
        for r, (d, dt) in zip(reports, [("low", .005), ("high", .0005)])]
    assert all(c["status"] == "success" for c in claims)
    assert claims[0]["id"] != claims[1]["id"]
    rows = state.list_kb("claims", scope_filter="project")
    assert {r["scope_dimensions"]["density"] for r in rows} == {"low", "high"}
    assert all(len(r["sources"]) == 1 for r in rows)
