"""Exercise direct Experiment → Data returns and their actual input admission."""
import asyncio
import hashlib
import json

import pytest

from core.state import State
from nodes.data.tools.deliver import deliver_data
from nodes.experiment.tools import contract_audit as audit
from nodes.experiment.tools.input_admission import check_consumed_input
from nodes.experiment.tools.preprocessing_boundary import _run_accounting
from test_blocked_operation_closure import _mark_child_terminal
from test_v3_data_handoff_without_a_scope import _v3_state


SOURCE = "https://example.org/observations/missing.csv"


def _sha(body):
    return hashlib.sha256(body).hexdigest()


def _start(tmp_path, monkeypatch, *, partial=False, paused=False, policy=None,
           returned_source_file=False, terminal_status="completed"):
    def prereg(state):
        saved = state.save_artifact("pre_registration", "source", "# Exact protocol\n",
                                    metadata={"execution_mode": "scientific",
                                              "expected_params": {"fold": 2},
                                              **({"input_delivery_policy": policy} if policy else {})})
        state.mark_frozen(saved["id"])
        return {"kind": "bound", "artifact_id": saved["id"], "version": 1,
                "content_hash": _sha(b"# Exact protocol\n")}

    state = _v3_state(tmp_path, prereg_assignment=prereg)
    contract = audit.load_run_contract(state)
    required = [{"name": "missing.csv", "format": "CSV", "purpose": "original observations",
                 "acquisition_reference": {"source_locator": SOURCE}}]
    if partial:
        required.append({"name": "existing.csv", "format": "CSV", "purpose": "existing observations"})
    validated = asyncio.run(audit._validate_data_request_spec(state, json.dumps({
        "request_kind": "formal_input_preparation",
        "source_prereg_artifact_id": contract["prereg_artifact_id"],
        "scientific_parameters": "frozen_prereg_only",
        "required_assets": required,
        "acceptance": dict.fromkeys(("file_exists", "schema", "units", "manifest_lineage"), True),
    })))
    assert validated["status"] == "success", validated
    calls = []
    child = State.new("data", state.root.parent)
    child.append_transcript("run_start", node_type="data", parent_run_id=state.run_id)
    files = []
    if partial:
        source = child.root / "existing.csv"
        source.write_bytes(b"x\n1\n")
        files.append(str(source))
    if returned_source_file:
        source = child.root / "missing.csv"
        source.write_bytes(b"x\n2\n")
        files.append(str(source))
    material = asyncio.run(deliver_data(
        child, files=files, outcome="partial" if partial else "failed",
        summary="Use the original public endpoint and parse the CSV header.",
    ))
    assert material["status"] == "success", material
    aid = material["artifact"]["id"]

    async def dispatch(**kwargs):
        calls.append(kwargs)
        if not paused:
            _mark_child_terminal(state, child.run_id, status=terminal_status, artifact_ids=[aid])
        return {"status": "pause" if paused else "success",
                "child_status": "paused" if paused else terminal_status, "child_node_type": "data",
                "child_run_id": child.run_id, "all_child_artifacts": [{"id": aid}]}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", dispatch)
    sid = validated["spec_id"]
    result = asyncio.run(audit._dispatch_data_request(state, sid, user_note="Get declared observations"))
    return state, sid, child.run_id, aid, result, calls


def _prepare(state, sid, child_id, *, partial=False, source=SOURCE, exact_urls=True):
    package = state.root / "continued-inputs"
    package.mkdir()
    payloads = {"missing.csv": b"x\n2\n"}
    if partial:
        payloads["existing.csv"] = b"x\n1\n"
    manifest = package / "manifest.json"
    rows = []
    for name, body in payloads.items():
        (package / name).write_bytes(body)
        rows.append({"path": name, "sha256": _sha(body)})
    manifest.write_text(json.dumps({"files": rows}), encoding="utf-8")
    # Represents the receipt emitted by a successful managed fetch_resource.
    state.append_transcript("resource_acquisition_completed", status="success", kind="file",
                            url=source, final_url=source, public_urls_exact=exact_urls,
                            sha256=_sha(payloads["missing.csv"]),
                            destination=str(package / "missing.csv"))
    contract = audit.load_run_contract(state)
    record = state.save_artifact("experiment_fallback_inputs", "continued", json.dumps({
        "generation_mode": "experiment_data_continuation",
        "spec_id": sid, "data_run_id": child_id,
        "source_prereg_artifact_id": contract["prereg_artifact_id"],
        "source_prereg_version": contract["prereg_version"],
        "source_prereg_content_hash": contract["prereg_content_hash"],
        "scientific_params": {"fold": 2},
        "package_dir": str(package), "manifest_path": str(manifest),
        "manifest_sha256": _sha(manifest.read_bytes()),
    }))
    return record["id"], package


@pytest.mark.parametrize("partial,paused,terminal_status", [
    (False, False, "completed"), (False, True, "completed"),
    (True, False, "completed"), (True, True, "completed"), (True, False, "error"),
])
def test_use_guidance_or_partial_files_then_consume_same_source(
    tmp_path, monkeypatch, partial, paused, terminal_status,
):
    state, sid, child_id, aid, result, calls = _start(
        tmp_path, monkeypatch, partial=partial, paused=paused, terminal_status=terminal_status,
    )
    if paused:
        blocked = asyncio.run(audit._reconcile_data_dispatch(state, sid))
        assert blocked["error"] == "data_dispatch_paused_child_not_terminal"
        _mark_child_terminal(state, child_id, status=terminal_status, artifact_ids=[aid])
        result = asyncio.run(audit._reconcile_data_dispatch(state, sid))
        assert result["status"] == "success", result
        repeated = asyncio.run(audit._reconcile_data_dispatch(state, sid))
        assert repeated["already_reconciled"]
    handoff = result["data_handoff"]
    assert handoff["child_status"] == terminal_status
    if partial:
        assert handoff["datasets"][aid]["missing_assets"] == ["missing.csv"]
        assert set(handoff["datasets"][aid]["file_bindings"]) == {"existing.csv"}
    else:
        assert handoff["guidance_artifact_ids"] == [aid]
        assert not handoff["datasets"]

    package_id, package = _prepare(state, sid, child_id, partial=partial)
    verified = asyncio.run(audit._verify_experiment_fallback_inputs(state, package_id, sid))
    assert verified["passed"], verified
    assert verified["provider"] == "experiment_data_continuation"
    assert verified["execution_precondition_unmet"] is False
    assert "verified_experiment_data_continuation" in _run_accounting(state)
    assert "verified_data_delivery" not in _run_accounting(state)
    assert check_consumed_input(state, runner="safe_execute_python",
                                input_package_bindings={sid: package_id}) is None
    repeat = asyncio.run(audit._dispatch_data_request(state, sid, user_note="duplicate"))
    assert repeat["status"] == "error"
    assert len(calls) == 1

    (package / "missing.csv").write_bytes(b"x\n3\n")
    denied = check_consumed_input(state, runner="safe_execute_python",
                                  input_package_bindings={sid: package_id})
    assert denied["error_code"] == "formal_input_not_ready"
    assert not denied["payload_spawned"]


@pytest.mark.parametrize("case", [
    "different_source", "same_name_wrong_source", "sanitized_url",
    "data_only", "unconfirmed_child", "wrong_child", "foreign_summary",
])
def test_continuation_keeps_source_policy_and_child_binding(tmp_path, monkeypatch, case):
    policy = {"mode": "data_only", "experiment_fallback_permitted": False} if case == "data_only" else None
    state, sid, child_id, _, _, calls = _start(
        tmp_path, monkeypatch, policy=policy, returned_source_file=case == "same_name_wrong_source",
    )
    package_id, _ = _prepare(
        state, sid, "another-child" if case == "wrong_child" else child_id,
        source=("https://example.org/other.csv"
                if case in {"different_source", "same_name_wrong_source"} else SOURCE),
        exact_urls=case != "sanitized_url",
    )
    if case == "unconfirmed_child":
        with (state.root.parent / child_id / "transcript.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "run_start", "node_type": "data",
                                     "parent_run_id": state.run_id}) + "\n")
    if case == "foreign_summary":
        summary_path = state.root.parent / child_id / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["run_id"] = "another-child"
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
    result = asyncio.run(audit._verify_experiment_fallback_inputs(state, package_id, sid))
    assert not result["passed"], result
    assert {
        "different_source": "continuation_asset_source_unverified:missing.csv",
        "same_name_wrong_source": "continuation_asset_source_unverified:missing.csv",
        "sanitized_url": "continuation_asset_source_unverified:missing.csv",
        "data_only": "input_delivery_policy_does_not_allow_experiment_completion",
        "unconfirmed_child": "data_child_terminal_receipt_unconfirmed",
        "wrong_child": "continuation_data_run_mismatch",
        "foreign_summary": "data_child_terminal_receipt_unconfirmed",
    }[case] in result["errors"]
    assert len(calls) == 1
