"""Normal Data execution and truthful file handoff, without an AI planning gate."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.bootstrap import bootstrap
from core.custom_loop import resolve_custom_loop
from core.loader import load_harness
from core.state import State
from core.tool_registry import execute
from nodes.data.tools.deliver import _report_missing_delivery, deliver_data
from tests.test_project_workspace import _worktree


def _state(tmp_path):
    state = State.new("data", tmp_path / "runs", project_worktree=_worktree(tmp_path))
    state.hook_state["node_inputs"] = {"spec": "Convert the supplied measurements to CSV; preserve unknown units."}
    return state


def test_data_uses_the_real_framework_loop_without_planning_permission():
    bootstrap()
    assert resolve_custom_loop("data") is None
    harness = load_harness("data")
    assert "deliver_data" in harness.tools
    assert "execute_preprocessing_python" in harness.tools
    assert "run_preprocessing_planning_loop" not in harness.tools
    assert "execute_preprocessing_plan" not in harness.tools


def test_useful_files_survive_failed_or_unperformed_scientific_checks(tmp_path):
    state = _state(tmp_path)
    source = state.root / "out.csv"
    source.write_text("sample,value\nA,1.2\nB,1.5\n")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    result = asyncio.run(deliver_data(state, files=[str(source)], summary="Converted measurements.",
        findings=["Units remain unspecified.", "A proposed physical consistency check failed."], outcome="partial"))
    assert result["status"] == "success"
    assert result["task_outcome"] == "partial" and result["quality_status"] == "unverified"
    delivered = result["files"][0]
    assert Path(delivered["path"]).read_bytes() == source.read_bytes()
    assert delivered["sha256"] == digest
    assert Path(delivered["path"]).is_relative_to(state.workspace_root)
    record = state.read_artifact(result["artifact"]["id"])
    payload = json.loads(record["content"])
    assert payload["request"] == state.hook_state["node_inputs"]
    assert len(payload["findings"]) == 2
    assert "review_receipt" not in payload


def test_missing_files_cannot_become_a_materialized_or_verified_dataset(tmp_path):
    state = _state(tmp_path)
    result = asyncio.run(deliver_data(state, files=[str(state.root / "missing.csv")], summary="Unavailable file."))
    assert result["status"] == "success" and result["task_outcome"] == "failed"
    assert result["files"] == [] and result["findings"]
    record = state.read_artifact(result["artifact"]["id"])
    assert record["type"] == "preprocessing_document"
    assert record["metadata"]["quality_status"] == "unverified"


def test_a_requested_inspection_report_can_succeed_without_inventing_a_dataset(tmp_path):
    state = _state(tmp_path)
    state.hook_state["node_inputs"] = {"spec": "Inspect the supplied schema; no new data is requested."}
    result = asyncio.run(deliver_data(state, summary="Schema inspection complete.",
        findings=["Measurement units were not supplied."], outcome="success"))
    assert result["task_outcome"] == "success" and result["files"] == []
    record = state.read_artifact(result["artifact"]["id"])
    assert record["type"] == "preprocessing_document"
    assert record["metadata"]["quality_status"] == "unverified"


def test_unrelated_host_file_is_not_published_as_a_data_output(tmp_path):
    state = _state(tmp_path)
    outside = tmp_path / "unrelated-private-file.txt"
    outside.write_text("Private unrelated data")
    result = asyncio.run(deliver_data(state, files=[str(outside)], summary="Not in scope."))
    assert not result["files"] and result["task_outcome"] == "failed"
    assert outside.read_text() == "Private unrelated data"


def test_end_observation_reports_absence_without_reentering_or_fabricating_files(tmp_path):
    state = _state(tmp_path)
    from core.task_outcome import record_task_outcome, task_outcome
    record_task_outcome(state, "success", detail="Inspection response complete")
    assert asyncio.run(_report_missing_delivery(SimpleNamespace(state=state), {})) is None
    assert state.hook_state["data_delivery_observation"]["registered"] is False
    assert state.hook_state["data_delivery_observation"]["files"] == []
    assert task_outcome(state)["outcome"] == "success"


def test_package_parameters_accept_actual_json_objects_without_transcription():
    from nodes.data.tools.scientific_preprocessor import _parse_json_object
    assert _parse_json_object({"seed": 42}, "parameters") == ({"seed": 42}, None)
    assert _parse_json_object('{"seed":42}', "parameters") == ({"seed": 42}, None)
    assert _parse_json_object([42], "parameters")[1]


@pytest.mark.asyncio
async def test_real_scoped_computation_and_handoff_need_no_plan_or_review(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    result = await execute("execute_preprocessing_python", state,
        code="from pathlib import Path\nPath('out.csv').write_text('sample,value\\nA,1.2\\nB,1.5\\n')\nprint('wrote')",
        output_paths={"measurements": "out.csv"}, timeout=30)
    assert result["status"] == "success", result
    from nodes.data.workspace import work_root
    source = work_root(state) / "generated" / "out.csv"
    delivered = await execute("deliver_data", state, files=[str(source)], summary="CSV conversion.")
    assert delivered["status"] == "success" and delivered["files"]
    assert delivered["quality_status"] == "unverified"
    assert not list((state.root / "approvals").glob("*.json"))


@pytest.mark.asyncio
async def test_public_download_keeps_url_boundary_without_requiring_a_plan(tmp_path):
    from nodes.data.tools.web_search import data_web_download
    result = await data_web_download(state=_state(tmp_path), url="file:///etc/passwd")
    assert result["status"] == "error"
    assert result["status"] != "not_authorized_by_plan"


@pytest.mark.asyncio
async def test_optional_package_adapter_preserves_call_and_partial_files_on_failure(tmp_path, monkeypatch):
    from nodes.data.tools import scientific_preprocessor as package

    state = _state(tmp_path)
    partial = state.root / "partial.csv"
    received = []

    async def fail_after_writing(*, state, **kwargs):
        received.append(kwargs)
        partial.write_text("sample,value\nA,1.2\n")
        raise RuntimeError("A later mesh step could not finish")

    monkeypatch.setattr(package, "_build_scientific_preprocessing_package", fail_after_writing)
    monkeypatch.setattr(package, "witness_plan_approval", lambda *args: {"plan_approval_status": "unapproved"})
    arguments = {"spec": "Convert current supplied data", "parameters": {"current": True}}
    with pytest.raises(RuntimeError, match="later mesh step"):
        await package._gated_build_scientific_preprocessing_package(state, **arguments)
    assert received == [arguments]
    assert partial.read_text() == "sample,value\nA,1.2\n"


def test_data_work_is_per_run_inside_the_owned_workspace(tmp_path):
    from core.project_workspace import working_directory
    from nodes.data.workspace import work_root, readable_work_roots
    from nodes.data.tools.package_publisher import package_paths
    from nodes.data.tools.mesh_generator import _safe_case_dir_under_state
    from nodes.data.tools.web_search import _safe_download_dir

    state = _state(tmp_path)
    root = work_root(state)
    assert root.is_relative_to(working_directory(state))
    assert not root.is_relative_to(state.root)
    assert root.name == state.run_id
    assert _safe_download_dir(state).is_relative_to(root)
    assert Path(_safe_case_dir_under_state(state, "")).is_relative_to(root)
    staging, final = package_paths(state)
    assert staging.is_relative_to(root)
    assert final.is_relative_to(working_directory(state))
    assert state.root / ".data_node_work" in readable_work_roots(state)


@pytest.mark.asyncio
async def test_data_readback_check_executes_in_business_scratch(tmp_path):
    from nodes.data.workspace import work_root
    from nodes.data.review.authority_reviewer import _Evidence, _verify_requested_evidence

    state = _state(tmp_path)
    source = work_root(state) / "generated" / "values.csv"
    source.parent.mkdir(parents=True)
    source.write_text("sample,value\nA,1.2\n")
    evidence = _Evidence({"values.csv": ""}, {}, source.parent)
    receipt = await _verify_requested_evidence(state,
        {"tool": "execute_python", "files": ["values.csv"], "condition": "Read recorded rows", "scope": "values.csv only",
         "code": "from pathlib import Path\nprint(Path(input_files['values.csv']).read_text())"}, evidence)
    assert receipt["execution_status"] == "success", receipt
    assert "A,1.2" in receipt["result"]["stdout"]
    assert (work_root(state) / "review_checks").is_dir()
    assert not (state.root / ".data_node_work").exists()


@pytest.mark.asyncio
async def test_legacy_data_file_is_readable_without_rewriting_old_work(tmp_path):
    bootstrap()
    from nodes.data.workspace import work_root
    state = _state(tmp_path)
    legacy = state.root / ".data_node_work" / "downloads"
    legacy.mkdir(parents=True)
    source = legacy / "legacy_mesh.msh"
    source.write_text("legacy source bytes")
    result = await execute("execute_preprocessing_python", state,
        code="from pathlib import Path\nPath('copied.msh').write_bytes(Path(input_files['mesh']).read_bytes())",
        input_files={"mesh": str(source)}, output_paths={"mesh": "copied.msh"}, timeout=30)
    assert result["status"] == "success", result
    assert (work_root(state) / "generated" / "copied.msh").read_bytes() == source.read_bytes()
    assert source.read_text() == "legacy source bytes"


@pytest.mark.parametrize("adapter", ["work_root", "deliver_data"])
def test_data_host_writers_reject_workspace_symlink_into_control(tmp_path, adapter):
    from core.project_workspace import ProjectWorkspaceError
    from nodes.data.workspace import work_root
    state = _state(tmp_path)
    control = state.root / "approvals"
    control.mkdir()
    original = control / "original.json"
    original.write_text("original control bytes")
    source = state.root / "source.csv"
    source.write_text("sample,value\nA,1.2\n")
    alias = tmp_path / "redirected-data-workspace"
    alias.symlink_to(control, target_is_directory=True)
    state.workspace_root = alias
    with pytest.raises(ProjectWorkspaceError, match="symlink|scope"):
        if adapter == "work_root":
            work_root(state)
        else:
            asyncio.run(deliver_data(state, files=[str(source)], summary="Must not copy into controls"))
    assert original.read_text() == "original control bytes"
    assert set(control.iterdir()) == {original}
    assert source.read_text() == "sample,value\nA,1.2\n"


def test_data_host_generated_directory_rejects_nested_control_symlink(tmp_path):
    from core.project_workspace import ProjectWorkspaceError
    from nodes.data.workspace import work_root
    from nodes.data.tools.preprocessing_capabilities import _artifact_output_directory
    state = _state(tmp_path)
    root = work_root(state)
    root.mkdir(parents=True)
    control = state.root / "approvals"
    control.mkdir()
    (root / "generated").symlink_to(control, target_is_directory=True)
    with pytest.raises(ProjectWorkspaceError, match="workspace|scope"):
        _artifact_output_directory(state, None)
    assert not list(control.iterdir())
