"""Dispatch is not qualified by guessed research stages or latest-node history."""
import json

import pytest

from tests.test_small_delegation_inputs import parent, execution


@pytest.mark.asyncio
async def test_completed_readonly_data_without_dataset_does_not_create_stage_debt(tmp_path, execution):
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    first = await _run_node_tool(state, node_type="data", task="Inspect the existing file list; no dataset is requested", read_only=True)
    assert first["status"] == "success" and state.list_artifacts("dataset") == []
    second = await _run_node_tool(state, node_type="experiment", task="Read the existing image dimensions")
    assert second["status"] == "success" and len(execution) == 2
    assert not second.get("dispatch_deviations")
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert not any(row["event"] in {"stage_debt", "modality_deviation"} for row in events)


@pytest.mark.asyncio
async def test_new_task_does_not_inherit_an_unrelated_latest_node_failure_as_required_work(tmp_path, execution):
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    first = await _run_node_tool(state, node_type="writing", task="First independent local edit")
    path = state.root.parent / first["child_run_id"] / "summary.json"
    previous = json.loads(path.read_text())
    previous["failed_checks"] = ["Unrelated older issue"]
    path.write_text(json.dumps(previous))
    second = await _run_node_tool(state, node_type="writing", task="A different current local edit")
    assert second["status"] == "success" and len(execution) == 2
    assert execution[-1]["node_inputs"] == {"task": "A different current local edit"}
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert not any(row["event"] == "revision_baseline_injected" for row in events)
