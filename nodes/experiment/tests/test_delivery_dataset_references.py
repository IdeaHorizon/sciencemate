"""Input references follow the producing action, never a later rerun or the latest ledger."""
import asyncio
import json
import shlex

import pytest

from core.project_workspace import working_directory
from nodes.experiment.tests.test_060_action_input_admission import (
    _deliver_verified_input, _service_spec, _v3_state,
)
from nodes.experiment.tools import contract_audit, finish, safe_bash


def _entry(relationship="content_producer", status="verified"):
    return {
        "action_id": "calculation", "relationship": relationship,
        "input_verification": {
            "status": status, "source": "tool_entry_preflight",
            "audit": {
                "passed": True, "inspection_kind": "registered_dataset_current_structure",
                "input_package_bindings": {"request": "dataset__selected"},
                "package_checks": {"request": {
                    "passed": True, "dataset_artifact_id": "dataset__selected", "spec_id": "request",
                    "artifact_identity": {"id": "dataset__selected", "version": 2, "content_hash": "a" * 64},
                }},
            },
        },
    }


def test_only_original_producers_can_report_their_own_dataset_selection():
    first = _entry(status="not_selected")
    retry = _entry(relationship="identity_modifier")
    assert finish._dataset_input_references([first, retry, {}]) == []
    expected = {"action_id": "calculation", "spec_id": "request",
                "dataset_artifact_id": "dataset__selected", "verification": "verified",
                "version": 2, "content_hash": "a" * 64}
    assert finish._dataset_input_references([_entry(), retry]) == [expected]


def test_ordinary_input_stays_a_structure_check_without_a_formal_request():
    item = _entry(status="structure_checked")
    item["input_verification"]["audit"] = {
        "passed": True, "inspection_kind": "ordinary_dataset_structure",
        "package_checks": {"dataset__old": {
            "passed": True, "artifact_id": "dataset__old",
            "artifact_identity": {"artifact_id": "dataset__old", "version": 3},
        }},
    }
    ref, = finish._dataset_input_references([item])
    assert ref["verification"] == "structure_checked" and "spec_id" not in ref
    assert ref["dataset_artifact_id"] == "dataset__old"


@pytest.mark.parametrize("defect", ["failed", "unchecked", "foreign", "wrong_request", "different_selection"])
def test_inconsistent_evidence_never_becomes_a_dataset_reference(defect):
    item = _entry()
    audit = item["input_verification"]["audit"]
    check = audit["package_checks"]["request"]
    if defect == "failed":
        audit["passed"] = False
    elif defect == "unchecked":
        check["passed"] = False
    elif defect == "foreign":
        check["artifact_identity"]["id"] = "dataset__other"
    elif defect == "wrong_request":
        check["spec_id"] = "other"
    else:
        audit["input_package_bindings"]["request"] = "dataset__other"
    assert finish._dataset_input_references([item]) == []


def test_first_bound_calculation_reports_input_separately_and_replays_receipt(tmp_path):
    state = _v3_state(tmp_path)
    work = working_directory(state)
    sid = asyncio.run(contract_audit._validate_data_request_spec(
        state, _service_spec("input.txt", purpose="Use the prepared text as input."),
    ))["spec_id"]
    aid = _deliver_verified_input(work, state, spec_id=sid, asset_name="input.txt")
    source = work / "verified-input-package" / "input.txt"
    out = work / "runtime" / "result.txt"
    command = f"wc -c < {shlex.quote(str(source))} > {shlex.quote(str(out))}"
    ran = asyncio.run(safe_bash._safe_run_bash(
        state, cmd=command, timeout=20, input_package_bindings={sid: aid},
    ))
    assert ran["status"] == "success", ran
    assert int(out.read_text()) == len(source.read_bytes())
    args = dict(outcome="success", summary="Counted the bytes.", deliverables=[{"path": str(out)}])
    foreign = work / "runtime" / "unattributed.txt"
    foreign.write_bytes(source.read_bytes())
    invalid = {**args, "deliverables": [*args["deliverables"], {"path": str(foreign)}]}
    refused = asyncio.run(finish._finish(state, **invalid))
    assert refused["status"] == "success_unsupported"
    assert any(g["gap"] == "unattributed" for g in refused["gaps"])
    result = asyncio.run(finish._finish_for_model(state, **args))
    assert result["status"] == "success", result
    raw, clean = (json.loads(state.read_artifact(result["artifact_ids"][k])["content"])
                  for k in ("raw_results", "clean_results"))
    assert raw["declared_deliverables"] == args["deliverables"]
    ref, = clean["evaluation"]["dataset_input_references"]
    assert ref["dataset_artifact_id"] == aid and ref["spec_id"] == sid
    assert ref["content_hash"] == state.read_artifact(aid)["content_hash"]
    assert ref["action_id"] in {a["action_id"] for a in clean["evaluation"]["execution_lineage"]
                                if a["relationship"] == "content_producer"}
    assert result["dataset_inputs"]["examples"] == [ref]
    for key in ("details_artifact", "details_version", "details_sha256"):
        assert result["dataset_inputs"][key] == result["verification_observations"][key]
    replay = asyncio.run(finish._finish_for_model(state, **args))
    assert replay["dataset_inputs"] == result["dataset_inputs"]
    assert replay["artifact_ids"] == result["artifact_ids"]
