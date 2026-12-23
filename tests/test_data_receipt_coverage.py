"""Exercise the Data writer, shared receipt and Experiment reader together (#1689)."""
import json
from pathlib import Path

import pytest

from core.project_workspace import working_directory
from core.state import State
from nodes.data.tools.deliver import deliver_data
from nodes.experiment.tools.dataset_checks import inspect_dataset_package
from shared.lib import data_handoff_contract as contract


def request(names, *, owner="data", kind="formal_input_preparation"):
    assets = [
        {"name": name, "format": "csv", "purpose": "table",
         "materialization_owner": owner if name == "B.csv" else "data"}
        for name in names
    ]
    return contract.build_request_envelope(
        spec_id="data_request__tables", spec_revision=1, dispatch_id="tables:r1",
        attempt_id="attempt1", request_sha256=contract.canonical_digest(assets),
        request_kind=kind, required_assets=assets,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("declared", "owner", "kind", "complete", "missing"), [
    (["A.csv"], "data", None, False, 1),
    (["A.csv", "B.csv"], "data", None, False, 1),
    (["A.csv", "A.csv"], "data", "dataset_materialized", False, 1),
    (["A.csv", "B.csv"], "data", "dataset_materialized", True, 0),
    (["A.csv"], "external_user", None, True, 0),
    (["A.csv"], "experiment_runtime", None, True, 0),
    (["plan.md"], "data", "acquisition_plan", False, 2),
    (["plan.md", "code.zip"], "data", None, False, 2),
])
async def test_required_files_drive_all_published_results(
    tmp_path, declared, owner, kind, complete, missing,
):
    state = State(run_id="tables", node_type="data", root=tmp_path / "tables")
    envelope = request(["A.csv", "B.csv"], owner=owner)
    state.hook_state["node_inputs"] = {"handoff_envelope": envelope}
    root = working_directory(state)
    for name in declared:
        if name != "B.csv" or complete:
            (root / name).write_text("value\n1\n")
    result = await deliver_data(state, files=declared, delivery_kind=kind)
    receipt = result["data_handoff"]
    assert result["task_outcome"] == ("success" if complete else "partial")
    assert receipt["missing_file_count"] == missing
    assert receipt["satisfies_formal_spec"] is complete
    assert receipt["delivery_kind"] == (
        "dataset_materialized" if complete else
        "acquisition_plan" if kind == "acquisition_plan" else "partial_dataset"
    )
    assert bool(contract.verify_delivery_receipt(envelope, receipt)) is not complete
    record = state.read_artifact(result["artifact"]["id"])
    assert record["metadata"]["delivery_complete"] is complete
    manifest = json.loads(Path(result["manifest_path"]).read_text())
    assert receipt == manifest["data_handoff"] == record["metadata"]["data_handoff"]
    assert json.loads(record["content"])["data_handoff"] == receipt
    checked = inspect_dataset_package(record, required_assets=envelope["required_assets"])
    assert checked["passed"] is complete


def test_receipt_requires_unambiguous_relative_paths_and_unique_file_identity():
    files = [{"source_path": f"C:/data/{folder}/A.csv", "path": f"out/{folder}_A.csv",
              "sha256": folder * 64} for folder in ("a", "b")]

    def build(envelope, rows=files):
        return contract.build_delivery_receipt(
            envelope=envelope, files=rows, child_run_id="child", outcome="success",
        )

    assert not build(request(["A.csv"]))["satisfies_formal_spec"]
    env = request(["a/A.csv", "b\\A.csv"])
    receipt = build(env)
    assert receipt["satisfies_formal_spec"]
    assert contract.verify_delivery_receipt(env, receipt) == []
    assert not build(env, [files[0], files[0]])["satisfies_formal_spec"]
    assert not build(request(["a/A.csv", "A.csv"]), files[:1])["satisfies_formal_spec"]
    assert not build(request(["A.csv"], kind="read_only"), files[:1])["satisfies_formal_spec"]
    assert build(None)["delivery_kind"] == "dataset_materialized"
    assert build(None, [])["delivery_kind"] == "schema_only"
    receipt["asset_coverage"].pop()
    assert contract.verify_delivery_receipt(env, receipt)
    receipt.pop("asset_coverage")
    assert contract.verify_delivery_receipt(env, receipt)
