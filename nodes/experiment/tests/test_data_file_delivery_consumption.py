"""Real ordinary Data publication can be consumed without legacy review paperwork."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from core.state import State
from nodes.data.tools.deliver import deliver_data
from nodes.experiment.tests.test_input_delivery_lifecycle import _service_spec
from nodes.experiment.tools import contract_audit, input_delivery
from nodes.experiment.tools.dataset_checks import inspect_dataset_package
from tests.test_project_workspace import _worktree


def _delivered(tmp_path):
    worktree = _worktree(tmp_path)
    producer = State.new("data", tmp_path / "runs", project_worktree=worktree)
    source = producer.root / "original" / "input.dat"
    source.parent.mkdir()
    source.write_text("sample,value\nA,1.2\n")
    producer.hook_state["node_inputs"] = {"spec": "Convert measurements; units remain unknown"}
    result = asyncio.run(deliver_data(producer, files=[str(source)], summary="Available measurements",
                                    findings=["Units unknown", "Physical consistency check failed"], outcome="partial"))
    record = producer.read_artifact(result["artifact"]["id"])
    consumer = State.new("experiment", tmp_path / "runs", project_worktree=worktree)
    return consumer, record, result


def test_real_data_inventory_matches_original_name_and_preserves_scientific_unknown(tmp_path):
    _, record, delivered = _delivered(tmp_path)
    assert "lineage" not in record["metadata"] and "downstream_contract" not in record["metadata"]
    checked = inspect_dataset_package(record, required_assets=[{"name": "input.dat"}])
    assert checked["passed"] is True, checked
    assert checked["file_bindings"]["input.dat"] == delivered["files"][0]["path"]
    assert checked["files"][0]["hash_matches"] is True
    assert checked["quality_status"] == "unverified"
    assert checked["scientific_verification"] == "not_performed"
    assert checked["task_fit"] == "not_evaluated"
    assert checked["producer_task_outcome"] == "partial"
    assert "Physical consistency check failed" in checked["findings"]


def test_real_data_delivery_passes_registered_consumer_without_fake_scientific_certificate(tmp_path):
    consumer, record, delivered = _delivered(tmp_path)
    artifact_id = delivered["artifact"]["id"]
    selected = consumer.read_artifact(artifact_id)
    assert selected is not None
    request = asyncio.run(contract_audit._validate_data_request_spec(consumer, _service_spec("input.dat")))
    assert request["status"] == "success", request
    checked = asyncio.run(contract_audit._verify_dataset_consumption(consumer, artifact_id, request["spec_id"]))
    assert checked["status"] == "success", checked
    assert checked["scientific_verification"] == "not_performed"
    delivery = input_delivery.load_input_delivery_ledger(consumer)["specs"][request["spec_id"]]["delivery"]
    assert delivery["verification_kind"] == "file_identity_and_requested_names"
    assert delivery["quality_status"] == "unverified"
    assert delivery["file_bindings"]["input.dat"] == checked["file_bindings"]["input.dat"]
    audit = contract_audit.audit_input_delivery_for_execution(consumer, artifact_id)
    assert audit["passed"] is True, audit
    assert audit["package_checks"][request["spec_id"]]["scientific_verification"] == "not_performed"


@pytest.mark.parametrize("defect", ["missing", "changed"])
def test_actual_missing_or_changed_bytes_cannot_be_consumed(tmp_path, defect):
    _, record, delivered = _delivered(tmp_path)
    path = Path(delivered["files"][0]["path"])
    if defect == "missing":
        path.unlink()
    else:
        path.write_text("different measurements")
    checked = inspect_dataset_package(record, required_assets=[{"name": "input.dat"}])
    assert checked["passed"] is False
    assert checked["missing_dataset_fields"]
    assert checked["file_bindings"] == {}
    assert checked["scientific_verification"] == "not_performed"


def test_missing_requested_original_name_is_a_real_asset_gap(tmp_path):
    _, record, _ = _delivered(tmp_path)
    checked = inspect_dataset_package(record, required_assets=[{"name": "other.dat"}])
    assert checked["passed"] is False
    assert checked["missing_requested_assets"] == ["other.dat"]


@pytest.mark.parametrize("correct", [False, True])
def test_request_pin_is_independent_of_data_publisher_hash(tmp_path, correct):
    state, _, delivered = _delivered(tmp_path)
    spec = json.loads(_service_spec("input.dat"))
    digest = hashlib.sha256(Path(delivered["files"][0]["path"]).read_bytes()).hexdigest()
    spec["required_assets"][0]["acquisition_reference"] = {
        "expected_sha256": digest if correct else "a" * 64,
    }
    request = asyncio.run(contract_audit._validate_data_request_spec(state, json.dumps(spec)))
    assert request["status"] == "success", request
    checked = asyncio.run(contract_audit._verify_dataset_consumption(
        state, delivered["artifact"]["id"], request["spec_id"]))
    assert checked["files"][0]["hash_matches"]
    assert checked["passed"] is correct
    if not correct:
        assert "input.dat" not in checked["file_bindings"]
        assert checked["conflicting_requested_assets"] == ["input.dat"]
        assert "requested_sha256_mismatch:input.dat" in checked["missing_dataset_fields"]


def test_manifest_is_supplementary_to_the_immutable_artifact_file_inventory(tmp_path):
    _, record, delivered = _delivered(tmp_path)
    Path(delivered["manifest_path"]).unlink()
    checked = inspect_dataset_package(record, required_assets=[{"name": "input.dat"}])
    assert checked["passed"] is True, checked
    assert checked["quality_status"] == "unverified"


def test_real_experiment_action_reads_the_actual_delivered_bytes(tmp_path):
    import shlex
    from core.project_workspace import working_directory
    from nodes.experiment.tools import run_bootstrap, safe_bash, ledger

    consumer, _, delivered = _delivered(tmp_path)
    consumer.hook_state["node_inputs"] = {
        "prereg_assignment": {"kind": "none", "reason": "local preparation"},
        "scope": "operation", "operation_category": "toolchain_build",
        "requested_work": "read and copy the supplied measurements", "required_outputs": [],
    }
    asyncio.run(run_bootstrap.establish(consumer))
    source = delivered["files"][0]["path"]
    result = asyncio.run(safe_bash._safe_run_bash(consumer,
        cmd=f"cp {shlex.quote(source)} consumed.csv", timeout=20,
        input_package_artifact_id=delivered["artifact"]["id"]))
    assert result["status"] == "success", result
    action = next(row for row in ledger.open_ledger(consumer).records() if row.get("kind") == "action_started")
    assert (Path(action["work_root"]) / "consumed.csv").read_bytes() == Path(source).read_bytes()
    assert input_delivery.active_input_delivery_entries(consumer) == {}
