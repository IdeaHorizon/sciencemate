"""Evidence observed at handoff is neither a new request nor a consumption receipt."""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from core.state import State
from core.project_workspace import working_directory
from core.tool_registry import execute, get_tool
from nodes.data.tools.deliver import deliver_data
from nodes.experiment.tools import contract_audit as audit
from nodes.experiment.tools.input_admission import check_consumed_input
from nodes.experiment.tools.input_delivery import load_input_delivery_ledger
from test_preprocessing_service_request import _service_spec
from test_data_continuation import _prepare, _start
from test_blocked_operation_closure import _mark_child_terminal
from test_v3_data_handoff_without_a_scope import _DATASET_ID, _fake_data_child, _v3_state


def _check(state, aid, names, **kw):
    return asyncio.run(audit._verify_dataset_consumption(
        state, aid, inspect_files=names, **kw))


def _package(state, tmp_path):
    raw = tmp_path / "package"
    raw.mkdir()
    (raw / "A.csv").write_bytes(b"value\n1\n")
    (raw / "manifest.json").write_text("{}", encoding="utf-8")
    return state.save_artifact("dataset", "parent", json.dumps({
        "package_dir": str(raw), "manifest_path": str(raw / "manifest.json"),
        "lineage": [{"op": "supplied"}], "downstream_contract": {"files": ["A.csv", "B.csv"]},
    }))["id"]


def test_parent_coverage_is_read_only_and_refreshed(tmp_path):
    state = State.new("experiment", tmp_path)
    aid = _package(state, tmp_path)
    before = load_input_delivery_ledger(state)
    result = _check(state, aid, ["A.csv", "B.csv"])
    review = result["asset_review"]
    assert review["missing"] == ["B.csv"] and review["matched_count"] == 1
    assert review["check"] == "declared_paths"
    assert result["status"] == "error"
    (tmp_path / "package" / "B.csv").write_bytes(b"value\n2\n")
    fixed = _check(state, aid, ["A.csv", "B.csv"])
    assert fixed["asset_review"]["matched_count"] == 2
    assert fixed["status"] == "success"
    assert fixed["formal_verification"] == "not_performed"
    assert fixed["task_fit"] == "not_evaluated"
    assert "verified" not in fixed and "passed" not in fixed
    assert "input_package_bindings" not in fixed
    assert load_input_delivery_ledger(state) == before


def test_first_consumer_can_reuse_only_a_committed_selection(tmp_path, monkeypatch):
    state = _v3_state(tmp_path)
    calls = _fake_data_child(monkeypatch, state, tmp_path)
    sid = asyncio.run(audit._validate_data_request_spec(state, _service_spec()))["spec_id"]
    asyncio.run(audit._dispatch_data_request(state, sid, user_note="prepare the requested solver mesh"))

    def verify():
        return asyncio.run(audit._verify_dataset_consumption(state, _DATASET_ID, sid))

    def unavailable(*args):
        raise OSError("ledger unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(audit, "save_input_delivery_ledger", unavailable)
        failed = verify()
    assert failed["passed"] is False and "input_package_bindings" not in failed
    result = verify()
    assert result["passed"] is True
    bindings = result["input_package_bindings"]
    assert bindings == {sid: _DATASET_ID} and len(calls) == 1
    assert json.dumps(bindings) in json.dumps(result)[:500]

    observation = {}
    assert check_consumed_input(state, runner="safe_run_bash", input_package_bindings=bindings,
                                observation=observation) is None
    assert observation["status"] == "verified"
    (tmp_path / "package" / "channel.msh").unlink()
    assert check_consumed_input(state, runner="safe_run_bash") is None
    blocked = check_consumed_input(state, runner="safe_run_bash", input_package_bindings=bindings)
    assert blocked["error_code"] == "formal_input_not_ready" and not blocked["payload_spawned"]
    assert "input_package_bindings" not in verify()


def test_partial_data_selection_only_after_verified_continuation(tmp_path, monkeypatch):
    state, sid, child, aid, _, _ = _start(tmp_path, monkeypatch, partial=True)
    partial = asyncio.run(audit._verify_dataset_consumption(state, aid, sid))
    assert not partial["passed"] and "input_package_bindings" not in partial
    package, _ = _prepare(state, sid, child, partial=True)
    result = asyncio.run(audit._verify_experiment_fallback_inputs(state, package, sid))
    assert result["passed"] and result["input_package_bindings"] == {sid: package}
    assert result["provider"] == "experiment_data_continuation"
    assert check_consumed_input(state, runner="safe_execute_python",
                                input_package_bindings=result["input_package_bindings"]) is None


def test_producer_success_cannot_supply_an_omitted_asset(tmp_path):
    state = State.new("experiment", tmp_path / "exp")
    child = State.new("data", tmp_path / "child")
    assets = [{"name": name, "format": "CSV", "purpose": "measurement"} for name in ("A.csv", "B.csv")]
    request = json.loads(_service_spec(required_assets=assets))
    child.hook_state["node_inputs"] = audit._data_dispatch_material("probe", request)["node_inputs"]
    (working_directory(child) / "A.csv").write_bytes(b"value\n1\n")
    result = asyncio.run(deliver_data(child, files=["A.csv"], outcome="success", summary="tables"))
    record = child.read_artifact(result["artifact"]["id"])
    aid = state.save_artifact("dataset", "forwarded", record["content"])["id"]
    check = _check(state, aid, ["A.csv", "B.csv"])
    assert check["status"] == "error" and check["asset_review"]["missing"] == ["B.csv"]
    assert check["asset_review"]["matched_count"] == 1
    assert check["asset_review"]["check"] == "file_hashes_and_names"
    assert check["formal_verification"] == "not_performed"
    # An existing path with different bytes must not keep its earlier match.
    payload = json.loads(record["content"])
    Path(payload["files"][0]["path"]).write_bytes(b"value\n0\n")
    changed = _check(state, aid, ["A.csv"])["asset_review"]
    assert changed["matched_count"] == 0
    assert changed["unverified"] == ["A.csv"] and changed["missing"] == []


def test_unreadable_inventory_is_not_a_claim_of_absence(tmp_path):
    state = State.new("experiment", tmp_path)
    result = _check(state, "dataset__not_visible", ["A.csv"])
    assert result["status"] == "error"
    report = result["asset_review"]
    assert report["unverified"] == ["A.csv"] and not report["missing"]
    assert "dataset_record_missing" in report["issues"]


def test_observing_subset_never_bypasses_pending_formal_request(tmp_path):
    state = State.new("experiment", tmp_path)
    aid = _package(state, tmp_path)
    spec = asyncio.run(audit._validate_data_request_spec(state, _service_spec()))
    sid = spec["spec_id"]
    before = load_input_delivery_ledger(state)
    assert _check(state, aid, ["A.csv"], spec_id=sid)["status"] == "error"
    assert _check(state, aid, ["A.csv"])["formal_verification"] == "not_performed"
    assert load_input_delivery_ledger(state) == before
    current = audit.audit_input_delivery_for_execution(
        state, input_package_bindings={sid: aid}, consumed_only=True)
    assert not current["passed"]


def test_registered_tool_observes_parent_without_promoting_it(tmp_path):
    state = State.new("experiment", tmp_path)
    aid = _package(state, tmp_path)
    tool = get_tool("verify_dataset_consumption")
    assert "inspect_files" in tool.parameters_schema["properties"]
    before = load_input_delivery_ledger(state)
    result = asyncio.run(execute("verify_dataset_consumption", state,
                                 dataset_artifact_id=aid, inspect_files=["A.csv"]))
    assert result["status"] == "success", result
    assert result["inspection_only"] and result["asset_review"]["matched_count"] == 1
    assert load_input_delivery_ledger(state) == before


def test_diagnostic_data_order_preserves_constraints_received_by_data(tmp_path):
    detail = "Measure transfer error on the two specified days, UTC, kelvin. Keep A. No network."
    request = _service_spec(purpose=detail, required_assets=[
        {"name": "A.csv", "format": "CSV", "purpose": "existing control",
         "materialization_owner": "external_user"},
        {"name": "B.csv", "format": "CSV", "purpose": "missing day, UTC, kelvin"},
    ])
    result = asyncio.run(audit._validate_data_request_spec(State.new("experiment", tmp_path), request))
    sent = result["dispatch_node_inputs"]
    assert detail in sent["spec"] and "B.csv" in sent["spec"]
    envelope = sent["handoff_envelope"]
    assert envelope["purpose"] == detail
    assert [a["materialization_owner"] for a in envelope["required_assets"]] == ["external_user", "data"]
    assert envelope["request_sha256"] == result["request_sha256"]


@pytest.mark.parametrize("names", [[], "A.csv", ["../A.csv"], ["A.csv", "A.csv"],
                                   ["./A.csv"], ["a//x.csv"], ["a/./x.csv"],
                                   [r"C:\A.csv"], ["/etc/passwd"], [None], [" "]])
def test_inspection_rejects_unusable_selectors_before_read(tmp_path, names, monkeypatch):
    state = State.new("experiment", tmp_path)
    monkeypatch.setattr(state, "read_artifact", lambda *a: pytest.fail("must not read"))
    result = _check(state, "dataset__input", names)
    assert result["status"] == "error" and result["error"] == "invalid_inspection_selector"


@pytest.mark.parametrize("paused", [False, True])
def test_direct_and_resumed_partial_service_have_same_coverage(tmp_path, monkeypatch, paused):
    state, sid, child, aid, result, calls = _start(tmp_path, monkeypatch, partial=True, paused=paused)
    if paused:
        _mark_child_terminal(state, child, status="completed", artifact_ids=[aid])
        result = asyncio.run(audit._reconcile_data_dispatch(state, sid))
    review = result["data_handoff"]["datasets"][aid]["asset_review"]
    assert review["missing"] == ["missing.csv"] and review["matched_count"] == 1
    assert review["requested_count"] == 2 and len(calls) == 1
    assert not review["mechanical_check_passed"]
    assert review["task_fit"] == "not_evaluated"


@pytest.mark.parametrize("reserved", ["spec", "handoff_envelope"])
def test_data_request_cannot_replace_its_own_generated_inputs(tmp_path, reserved):
    state = State.new("experiment", tmp_path)
    before = load_input_delivery_ledger(state)
    result = asyncio.run(audit._validate_data_request_spec(
        state, _service_spec(**{reserved: "different assignment"})))
    assert result["status"] == "error" and reserved in str(result["errors"])
    assert load_input_delivery_ledger(state) == before


@pytest.mark.parametrize("modern", [False, True])
def test_one_member_cannot_cover_two_selectors_but_two_equal_files_can(tmp_path, modern):
    state = State.new("experiment", tmp_path / "runs")
    names = ["a/x.csv", "b/y.csv"]
    files = []
    for name in names:
        path = tmp_path / name
        path.parent.mkdir()
        path.write_bytes(b"sample")
        files.append({"source_path": name, "path": str(path),
                      "sha256": hashlib.sha256(b"sample").hexdigest()})
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf8")
    payload = ({"record": "data_file_delivery", "schema_version": 1, "files": files}
               if modern else {"package_dir": str(tmp_path), "manifest": str(manifest),
                               "lineage": ["fixture"], "downstream_contract": {"files": names}})
    aid = state.save_artifact("dataset", "fixture", json.dumps(payload))["id"]
    aliases = _check(state, aid, ["a/x.csv", "x.csv"])
    assert aliases["status"] == "error"
    assert aliases["asset_review"]["conflicts"] == ["a/x.csv", "x.csv"]
    assert aliases["asset_review"]["matched_count"] == 0
    assert _check(state, aid, ["a/x.csv"])["status"] == "success"
    both = _check(state, aid, names)
    assert both["status"] == "success" and both["asset_review"]["matched_count"] == 2


@pytest.mark.parametrize("case", ["duplicate_row", "archive_name", "size"])
def test_inventory_cannot_prove_a_match_from_storage_name_or_inconsistent_row(tmp_path, case):
    state = State.new("experiment", tmp_path)
    path = tmp_path / "digest_x.csv"
    path.write_bytes(b"x")
    row = {"source_path": "a/x.csv", "path": str(path), "sha256": hashlib.sha256(b"x").hexdigest(),
           "bytes": 2 if case == "size" else 1}
    payload = {"record": "data_file_delivery", "schema_version": 1,
               "files": [row, row] if case == "duplicate_row" else [row]}
    aid = state.save_artifact("dataset", "fixture", json.dumps(payload))["id"]
    result = _check(state, aid, [path.name if case == "archive_name" else "a/x.csv"])
    assert result["status"] == "error" and result["asset_review"]["matched_count"] == 0


def test_unlisted_members_are_not_probed(tmp_path, monkeypatch):
    state = State.new("experiment", tmp_path)
    aid = _package(state, tmp_path)
    (tmp_path / "package" / "local.csv").write_bytes(b"not listed")
    from nodes.experiment.tools import dataset_checks
    with monkeypatch.context() as patch:
        patch.setattr(dataset_checks.os, "walk", lambda *a, **k: pytest.fail("no search"))
        review = _check(state, aid, ["local.csv", "absent.csv"])["asset_review"]
    assert review["undeclared"] == ["absent.csv", "local.csv"]
    assert review["missing"] == [] and review["matched_count"] == 0


@pytest.mark.parametrize("names", [["a/x", "a\\x"], ["x", "x"], ["a//x"], ["./x"]])
def test_request_names_must_be_unambiguous_before_dispatch(tmp_path, names):
    state = State.new("experiment", tmp_path)
    request = _service_spec(required_assets=[
        {"name": name, "format": "CSV", "purpose": "test"} for name in names])
    result = asyncio.run(audit._validate_data_request_spec(state, request))
    assert result["status"] == "error" and "required_assets" in str(result["errors"])
