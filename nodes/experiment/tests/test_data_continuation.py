"""Exercise direct Experiment → Data returns and their actual input admission."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path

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
           returned_source_file=False, terminal_status="completed", pinned=False,
           delivery_kind=None, summary="Use the original public endpoint and parse the CSV header.",
           foreign_spec=False):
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
    if pinned:
        required[0]["acquisition_reference"]["expected_sha256"] = _sha(b"x\n2\n")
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
    child.hook_state["node_inputs"] = validated["dispatch_node_inputs"]
    if foreign_spec:
        child.hook_state["node_inputs"]["handoff_envelope"]["spec_id"] = "foreign-spec"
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
        summary=summary, delivery_kind=delivery_kind,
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


def _prepare(state, sid, child_id, *, partial=False, source=SOURCE, exact_urls=True,
             missing_body=b"x\n2\n"):
    package = state.root / "continued-inputs"
    package.mkdir()
    payloads = {"missing.csv": missing_body}
    if partial:
        payloads["existing.csv"] = b"x\n1\n"
    manifest = package / "manifest.json"
    rows = []
    for name, body in payloads.items():
        (package / name).write_bytes(body)
        rows.append({"path": name, "sha256": _sha(body)})
    manifest.write_text(json.dumps({"files": rows}), encoding="utf-8")
    if source is not None:
        # Unit fixture only. The managed fetch test below uses the real receipt.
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
    assert verified["source_evidence"]["missing.csv"] == "exact_managed_fetch"
    if partial:
        assert verified["source_evidence"]["existing.csv"] == "data_bytes"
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


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_handoff_preserves_instructions_and_only_plans_gaps(tmp_path, monkeypatch, paused, partial):
    state, sid, child_id, aid, result, calls = _start(
        tmp_path, monkeypatch, partial=partial, paused=paused)
    if paused:
        assert "data_handoff" not in result
        _mark_child_terminal(state, child_id, status="completed", artifact_ids=[aid])
        result = asyncio.run(audit._reconcile_data_dispatch(state, sid))
    handoff = result["data_handoff"]
    assert "parse the CSV header" in handoff["guidance_preview"]
    assert handoff["recovery"]["needs_exact_source"] == ["missing.csv"]
    assert handoff["recovery"].get("retain", []) == (["existing.csv"] if partial else [])
    assert "verify" in handoff["next_step"].lower()
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["partial_dataset", "schema_only", "acquisition_plan",
                                  "needs_input", "externally_blocked"])
def test_data_method_and_partial_reports_are_not_internal_failures(tmp_path, monkeypatch, kind):
    state, sid, child_id, aid, result, calls = _start(
        tmp_path, monkeypatch, partial=kind == "partial_dataset", delivery_kind=kind,
        summary="Read units first. https://host.invalid/obs?signature=private-query")
    handoff = result["data_handoff"]
    assert "Read units first" in handoff["guidance_preview"]
    assert "private-query" not in handoff["guidance_preview"]
    recorded = asyncio.run(audit._record_data_delivery_outcome(
        state, sid, data_run_id=child_id, blocked_report_id=aid))
    assert recorded["outcome"] == "recoverable", recorded
    assert recorded["data_terminally_blocked"] is False
    assert "failure_class" not in recorded
    assert recorded["detail"]["delivery_kind"] == kind
    assert "private-query" not in json.dumps(recorded)
    if kind in {"needs_input", "externally_blocked"}:
        assert recorded["data_status"] == kind
    assert len(calls) == 1


def test_mirror_bytes_need_independent_identity_even_after_resume(tmp_path, monkeypatch):
    state, sid, child_id, _, result, calls = _start(tmp_path, monkeypatch, pinned=True)
    assert result["data_handoff"]["recovery"]["pinned_sha256"] == ["missing.csv"]
    aid, path = _prepare(state, sid, child_id, source="https://mirror.example.org/v1/data.csv")
    verified = asyncio.run(audit._verify_experiment_fallback_inputs(state, aid, sid))
    assert verified["passed"]
    assert verified["source_evidence"] == {"missing.csv": "request_sha256"}
    assert check_consumed_input(state, runner="safe_execute_python",
                                input_package_bindings={sid: aid}) is None
    (path / "missing.csv").write_bytes(b"x\n5\n")
    assert check_consumed_input(state, runner="safe_execute_python",
                                input_package_bindings={sid: aid})["error_code"] == "formal_input_not_ready"
    assert len(calls) == 1


@pytest.mark.parametrize("mirror,pinned,accepted", [
    (False, False, True), (True, True, True), (True, False, False),
])
def test_managed_fetch_and_partial_delivery_share_the_original_request(
    tmp_path, monkeypatch, mirror, pinned, accepted,
):
    """Real dispatch receipt, provider, acquisition tool and admission. No network or LLM."""
    from nodes.experiment.tools import resource_fetch

    monkeypatch.setenv("HARNESS_SANDBOX_EGRESS_ALLOWLIST", "example.org,mirror.example.org")
    state, sid, child_id, _, _, children = _start(tmp_path, monkeypatch, pinned=pinned, partial=True)
    calls = []
    body = b"x\n2\n"

    async def download(*args, **kwargs):
        calls.append(args[-1])
        if mirror and args[-1] == SOURCE:
            return "done", 22, b'{"http_code":404}', b""
        (Path(kwargs["writable_roots"][0]) / "download").write_bytes(body)
        return "done", 0, b'{"http_code":200}', b""

    monkeypatch.setattr(resource_fetch, "spawn_and_wait", download)
    fetched = asyncio.run(resource_fetch._fetch_resource(state, url=SOURCE, destination="missing.csv"))
    if mirror:
        assert fetched["error_code"] == "http_not_found", fetched
        assert not fetched["retryable"]
        fetched = asyncio.run(resource_fetch._fetch_resource(
            state, url="https://mirror.example.org/v1/missing.csv", destination="missing.csv"))
    assert fetched["status"] == "success", fetched
    assert calls.count(SOURCE) == 1 and len(children) == 1
    aid, _ = _prepare(state, sid, child_id, partial=True, source=None,
                      missing_body=Path(fetched["destination"]).read_bytes())
    verified = asyncio.run(audit._verify_experiment_fallback_inputs(state, aid, sid))
    assert verified["passed"] is accepted, verified
    if accepted:
        assert verified["source_evidence"] == {
            "existing.csv": "data_bytes",
            "missing.csv": "request_sha256" if mirror else "exact_managed_fetch",
        }
        assert check_consumed_input(state, runner="safe_execute_python",
                                    input_package_bindings={sid: aid}) is None
    else:
        assert "continuation_asset_source_unverified:missing.csv" in verified["errors"]


def test_wrong_mirror_bytes_rejected_even_with_consistent_local_manifest(tmp_path, monkeypatch):
    state, sid, child_id, _, _, _ = _start(tmp_path, monkeypatch, pinned=True)
    aid, _ = _prepare(state, sid, child_id, source="https://mirror.example.org/missing.csv",
                      missing_body=b"x\n5\n")
    verified = asyncio.run(audit._verify_experiment_fallback_inputs(state, aid, sid))
    assert not verified["passed"]
    assert verified["errors"] == ["continuation_asset_source_unverified:missing.csv"]
    assert "source_evidence" not in verified


def test_complete_filenames_with_wrong_pinned_bytes_do_not_short_circuit(tmp_path, monkeypatch):
    state, sid, child_id, aid, _, _ = _start(tmp_path, monkeypatch, returned_source_file=True)
    entry = audit.load_input_delivery_ledger(state)["specs"][sid]
    request = entry["request"]
    request["required_assets"][0]["acquisition_reference"]["expected_sha256"] = "a" * 64
    handoff = audit._describe_data_handoff(
        state, entry["delivery"]["data_dispatch_receipt"],
        audit._child_run_terminal_summary(state, child_id), request)
    assert not handoff["datasets"][aid]["mechanical_check_passed"]
    assert handoff["recovery"] == {"review_conflict": ["missing.csv"]}
    assert "do not dispatch" in handoff["next_step"]


def test_partial_package_from_wrong_request_cannot_supply_missing_proof(tmp_path, monkeypatch):
    state, sid, child_id, aid, result, _ = _start(tmp_path, monkeypatch, partial=True, foreign_spec=True)
    package_id, _ = _prepare(state, sid, child_id, partial=True)
    checked = asyncio.run(audit._verify_experiment_fallback_inputs(state, package_id, sid))
    assert not checked["passed"]
    assert "continuation_asset_source_unverified:existing.csv" in checked["errors"]
    handoff = result["data_handoff"]
    assert "retain" not in handoff["recovery"]
    assert "data_handoff_spec_id_mismatch" in handoff["datasets"][aid]["handoff_errors"]


@pytest.mark.parametrize("echo", [None, "invalid", {}])
@pytest.mark.parametrize("whole", [True, False], ids=["named_files", "reuse"])
def test_damaged_receipt_cannot_promote_partial_bytes(tmp_path, monkeypatch, echo, whole):
    state, sid, child, aid, _, _ = _start(
        tmp_path, monkeypatch, partial=True, returned_source_file=whole,
        delivery_kind="partial_dataset")
    read = audit._read_child_run_artifact
    record = copy.deepcopy(read(state, child, aid))
    payload = json.loads(record["content"])
    for view in (record["metadata"], payload):
        assert view.pop("data_handoff")["delivery_kind"] == "partial_dataset"
        if echo is not None:
            view["data_handoff"] = echo
    record["content"] = json.dumps(payload)

    def observed(s, c, a, *args, **kwargs):
        return record if (c, a) == (child, aid) else read(s, c, a, *args, **kwargs)

    monkeypatch.setattr(audit, "_read_child_run_artifact", observed)
    if whole:
        checked = asyncio.run(audit._verify_dataset_consumption(state, aid, sid))
        assert checked.get("handoff_errors")
        assert not checked["file_bindings"]
    else:
        package, folder = _prepare(state, sid, child, partial=True)
        checked = asyncio.run(audit._verify_experiment_fallback_inputs(state, package, sid))
        assert "continuation_asset_source_unverified:existing.csv" in checked["errors"]
        assert (folder / "existing.csv").read_bytes() == b"x\n1\n"
        assert check_consumed_input(state, runner="safe_execute_python",
                                    input_package_bindings={sid: package}) is not None
    assert not checked["passed"]
    assert audit.load_input_delivery_ledger(state)["specs"][sid]["delivery"].get("verified") is not True


def test_handoff_preview_removes_non_http_credentials():
    assert "private" not in audit._guidance_preview("Use ftp://name:private@host/data?sig=private")


def test_no_implicit_permission_to_change_provider_or_source(tmp_path, monkeypatch):
    policy = {"mode": "data_only", "experiment_fallback_permitted": False}
    _, _, _, _, result, _ = _start(tmp_path, monkeypatch, policy=policy, pinned=True)
    handoff = result["data_handoff"]
    assert handoff["recovery"] == {"data_required": ["missing.csv"]}
    assert "report_blocker" in handoff["next_step"]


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
    if case in {"different_source", "same_name_wrong_source", "sanitized_url"}:
        assert "report_blocker" in result["next_step"]
        assert "analysis" in result["next_step"]
        assert "source_evidence" not in result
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
