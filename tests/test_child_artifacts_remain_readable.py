"""A child's status/output declarations do not hide existing evidence bytes."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import artifact_provenance
from core.bootstrap import bootstrap
from core.loader import load_harness
from core.project_workspace import working_directory
from core.state import State
from core.task_outcome import task_outcome
from core.tool_registry import execute
from shared.tools.run_node import _finish_child


@pytest.mark.asyncio
@pytest.mark.parametrize("status,outcome", [("completed", "success"), ("incomplete", "partial"), ("failed", "failed")])
async def test_actual_data_delivery_with_no_required_types_is_readable_by_parent(
    tmp_path, status, outcome,
):
    bootstrap()
    child = State.new("data", tmp_path / "runs")
    work = working_directory(child)
    work.mkdir(parents=True, exist_ok=True)
    source = work / "measurements.csv"
    source.write_text("x,y\n1,2\n")
    delivered = await execute("deliver_data", child, files=[str(source)],
                              summary="Available measurements; uncertainty remains.",
                              findings=["Error bars have not been measured."], outcome=outcome)
    assert delivered["status"] == "success", delivered
    harness = load_harness("data")
    assert not harness.required_output_artifact_types
    parent = State.new("_orchestrator", tmp_path / "runs")
    summary = {"run_id": child.run_id, "node_type": "data", "status": status,
               "state_dir": str(child.root), "artifacts": child.list_artifacts(),
               "node_task_outcome": task_outcome(child), "turns": 1}
    result = _finish_child(parent, "data", {}, summary, harness, None)
    assert result["child_status"] == status
    assert result["node_task_outcome"]["outcome"] == outcome
    assert len(result["imported_artifacts"]) == 1
    rec = parent.read_artifact(result["imported_artifacts"][0]["id"])
    payload = json.loads(rec["content"])
    assert Path(payload["files"][0]["path"]).read_text() == "x,y\n1,2\n"
    assert payload["findings"] == ["Error bars have not been measured."]
    assert payload["quality_status"] == "unverified" and payload["task_outcome"] == outcome
    assert rec["metadata"]["quality_status"] == "unverified"
    assert rec["metadata"]["handoff_child_status"] == status
    assert rec["metadata"]["handoff_task_outcome"] == outcome
    assert artifact_provenance.true_producer(rec) == ("data", child.run_id)
    assert not parent.hook_state.get("pending_post_node_flow")


@pytest.mark.parametrize("status", ["incomplete", "failed"])
def test_optional_experiment_records_are_visible_without_success_promotion(tmp_path, status):
    child = State.new("experiment", tmp_path / "runs")
    saved = child.save_artifact("raw_results", "available_observation", "unverified raw bytes",
                                metadata={"quality_status": "unverified", "task_outcome": "partial"})
    parent = State.new("_orchestrator", tmp_path / "runs")
    harness = load_harness("experiment")
    assert not harness.required_output_artifact_types and "raw_results" in harness.expected_outputs
    result = _finish_child(parent, "experiment", {}, {
        "run_id": child.run_id, "node_type": "experiment", "status": status,
        "state_dir": str(child.root), "artifacts": [saved],
        "node_task_outcome": {"outcome": "partial"},
    }, harness, None)
    assert result["status"] == status
    rec = parent.read_artifact(result["imported_artifacts"][0]["id"])
    assert rec["content"] == "unverified raw bytes"
    assert rec["metadata"]["quality_status"] == "unverified"
    assert rec["metadata"]["handoff_task_outcome"] == "partial"
    assert artifact_provenance.true_producer(rec) == ("experiment", child.run_id)


def test_summary_cannot_invent_a_missing_child_record(tmp_path):
    child = State.new("data", tmp_path / "runs")
    saved = child.save_artifact("preprocessing_document", "report", "actual report")
    store = child._run_store()
    store.abs_path(store.head(saved["id"])).unlink()
    parent = State.new("_orchestrator", tmp_path / "runs")
    result = _finish_child(parent, "data", {}, {
        "run_id": child.run_id, "node_type": "data", "status": "failed",
        "state_dir": str(child.root), "artifacts": [saved],
    }, load_harness("data"), None)
    assert result["imported_artifacts"] == []
    assert parent.list_artifacts() == []
