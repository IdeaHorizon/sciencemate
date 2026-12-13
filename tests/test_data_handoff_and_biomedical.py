"""Regression tests for #1189 and #1096: data_handoff.v1, biomedical assets, caller precedence & retry unlock."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from pathlib import Path

from core.state import State
from nodes.data import data_agent_loop
from nodes.data.tools import biomedical_assets, deliver, discipline_identifier, scientific_assets
from nodes.experiment.tools import contract_audit, dataset_checks
from shared.lib import data_handoff_contract as dhc


def test_data_handoff_envelope_and_mechanical_receipt_verification():
    envelope = dhc.build_request_envelope(
        spec_id="data_request__abc",
        spec_revision=2,
        dispatch_id="data_request__abc:r2:att_1",
        attempt_id="att_1",
        request_sha256="a" * 64,
        purpose="Prepare scRNA-seq cohort",
        required_assets=[
            {"name": "cohort.h5ad", "format": "h5ad", "purpose": "counts", "materialization_owner": "data"},
            {"name": "runtime_cache.bin", "format": "bin", "purpose": "cache", "materialization_owner": "experiment_runtime"},
        ],
    )
    # Non-materialized request claiming dataset_materialized with zero files is mechanically downgraded!
    downgraded = dhc.build_delivery_receipt(
        envelope=envelope,
        child_run_id="data-run-1",
        outcome="success",
        files=[],
        requested_delivery_kind="dataset_materialized",
        summary="Acquisition plan only",
    )
    assert downgraded["delivery_kind"] == "schema_only"
    assert downgraded["satisfies_formal_spec"] is False
    errs = dhc.verify_delivery_receipt(envelope, downgraded, expected_child_run_id="data-run-1")
    assert any("not_materialized" in e for e in errs)

    # Genuine materialized file passes verification.
    materialized = dhc.build_delivery_receipt(
        envelope=envelope,
        child_run_id="data-run-1",
        outcome="success",
        files=[{"path": "/tmp/cohort.h5ad", "sha256": "b" * 64}],
        requested_delivery_kind="dataset_materialized",
    )
    assert materialized["delivery_kind"] == "dataset_materialized"
    assert materialized["satisfies_formal_spec"] is True
    assert dhc.verify_delivery_receipt(envelope, materialized, expected_child_run_id="data-run-1") == []


def test_biomedical_asset_inspectors_and_discipline_detection(tmp_path: Path):
    fq = tmp_path / "reads.fastq.gz"
    with gzip.open(fq, "wt", encoding="utf-8") as fh:
        fh.write("@read1\nACGTACGT\n+\nIIIIIIII\n@read2\nTGCATGCA\n+\nHHHHHHHH\n")
    fq_res = scientific_assets.inspect_scientific_asset_path(fq)
    assert fq_res["format"] == "fastq"
    assert fq_res["metadata"]["readable"] is True
    assert fq_res["metadata"]["sampled_reads"] == 2

    vcf = tmp_path / "variants.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\nchr1\t100\t.\tA\tG\t99\tPASS\t.\tGT\t0/1\t1/1\n", encoding="utf-8")
    vcf_res = scientific_assets.inspect_scientific_asset_path(vcf)
    assert vcf_res["format"] == "vcf"
    assert vcf_res["metadata"]["sample_count"] == 2
    assert vcf_res["metadata"]["sampled_variants"] == 1

    h5ad = tmp_path / "atlas.h5ad"
    h5ad.write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 64)
    h5_res = scientific_assets.inspect_scientific_asset_path(h5ad)
    assert h5_res["format"] == "single_cell_matrix"
    assert h5_res["metadata"]["hdf5_signature_valid"] is True

    clin = tmp_path / "clinical.csv"
    clin.write_text("patient_id,cohort,os_months\nP1,A,24.5\nP2,B,12.0\n", encoding="utf-8")
    clin_res = scientific_assets.inspect_scientific_asset_path(clin)
    assert clin_res["metadata"]["domain_hint"] == "biomedical"

    assert discipline_identifier.discipline_from_solver("Scanpy single-cell analysis") == "biomedical"
    assert "biomedical" in discipline_identifier.DISCIPLINE_REGISTRY


def test_dataset_checks_respects_materialization_owner_and_handoff_receipt(tmp_path: Path):
    f = tmp_path / "cohort.csv"
    raw = b"patient_id,value\nP1,1\n"
    f.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    record = {
        "id": "dataset__1",
        "type": "dataset",
        "metadata": {"record": "data_file_delivery", "schema_version": 1},
        "content": json.dumps({
            "record": "data_file_delivery",
            "files": [{"path": str(f), "source_path": "cohort.csv", "sha256": sha, "bytes": len(raw)}],
            "task_outcome": "success",
            "data_handoff": {
                "schema_version": "data_handoff.v1",
                "delivery_kind": "dataset_materialized",
                "satisfies_formal_spec": True,
            },
        }),
    }
    checked = dataset_checks.inspect_dataset_package(
        record,
        required_assets=[
            {"name": "cohort.csv", "format": "csv", "purpose": "table", "materialization_owner": "data"},
            {"name": "sim_output.dat", "format": "dat", "purpose": "runtime", "materialization_owner": "experiment_runtime"},
        ],
    )
    assert checked["passed"] is True
    assert checked["missing_requested_assets"] == []
    assert checked["external_owner_assets"] == [{"name": "sim_output.dat", "materialization_owner": "experiment_runtime"}]

    # Non-materialized handoff must fail inspection even if a file was attached!
    record_partial = {
        "id": "dataset__2",
        "type": "dataset",
        "metadata": {"record": "data_file_delivery", "schema_version": 1},
        "content": json.dumps({
            "record": "data_file_delivery",
            "files": [{"path": str(f), "source_path": "cohort.csv", "sha256": sha, "bytes": len(raw)}],
            "task_outcome": "partial",
            "data_handoff": {
                "schema_version": "data_handoff.v1",
                "spec_id": "data_request__1",
                "delivery_kind": "partial_dataset",
                "satisfies_formal_spec": False,
            },
        }),
    }
    checked_partial = dataset_checks.inspect_dataset_package(
        record_partial,
        required_assets=[{"name": "cohort.csv", "format": "csv", "purpose": "table"}],
    )
    assert checked_partial["passed"] is False
    assert any("handoff_not_materialized" in m for m in checked_partial["missing_dataset_fields"])


def test_data_v3_non_materialized_delivery_accepted_as_recoverable_report(tmp_path: Path):
    data_state = State(run_id="data-run-99", node_type="data", root=tmp_path / "data-run-99")
    envelope = dhc.build_request_envelope(
        spec_id="data_request__xyz",
        spec_revision=1,
        dispatch_id="data_request__xyz:r1:att_1",
        attempt_id="att_1",
        request_sha256="c" * 64,
        purpose="Acquire RNA-seq reads",
        required_assets=[{"name": "reads.fastq.gz", "format": "fastq.gz", "purpose": "reads"}],
    )
    data_state.hook_state["node_inputs"] = {"handoff_envelope": envelope}

    res = asyncio.run(
        deliver.deliver_data(
            data_state,
            files=[],
            summary="Provided acquisition plan for controlled-access dbGaP dataset",
            outcome="success",
            delivery_kind="acquisition_plan",
        )
    )
    assert res["delivery_kind"] == "acquisition_plan"
    assert res["satisfies_formal_spec"] is False
    assert res["task_outcome"] == "failed"

    saved_art = data_state.read_artifact(res["artifact"]["id"])
    assert saved_art["type"] == "preprocessing_document"
    # Experiment's _data_blocked_report_errors MUST accept Data v3.0 non-materialized delivery so retry unlocks!
    errors = contract_audit._data_blocked_report_errors(saved_art, "data-run-99")
    assert errors == []


def test_data_agent_loop_typed_caller_request_precedes_chat_intake(tmp_path: Path):
    from core.llm import LLMMessage

    state = State(run_id="data-1", node_type="data", root=tmp_path / "run", project_root=tmp_path)
    envelope = dhc.build_request_envelope(
        spec_id="data_request__1",
        spec_revision=1,
        dispatch_id="d1",
        attempt_id="att_1",
        request_sha256="d" * 64,
        purpose="Prepare solver mesh",
        request_kind="preprocessing_service_request",
        required_assets=[{"name": "mesh.msh", "format": "msh", "purpose": "CFD mesh"}],
    )
    state.hook_state["node_inputs"] = {
        "request_kind": "preprocessing_service_request",
        "handoff_envelope": envelope,
        "required_assets": [{"name": "mesh.msh", "format": "msh", "purpose": "CFD mesh"}],
    }
    ctx = data_agent_loop._build_service_task_context(
        state,
        messages=[LLMMessage(role="user", content="Some unrelated earlier chat message")],
    )
    assert ctx["request_source"] == "structured_data_request"
    assert ctx["node_inputs"]["handoff_envelope"]["spec_id"] == "data_request__1"
