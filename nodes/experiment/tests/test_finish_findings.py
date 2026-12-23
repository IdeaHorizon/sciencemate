"""Views of recorded evidence must neither change nor substitute for verification."""
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from core.llm import LLMMessage
from core.tool_registry import execute
from nodes.experiment import completion_admission
from nodes.experiment.tests.test_060_finish_model_receipt import _state
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tools import capture, delivery_transaction, finish, finish_findings, ledger, run_contract


def _finish(state, outcome, paths):
    return asyncio.run(execute("finish", state, outcome=outcome, summary="Fixture report",
                               deliverables=[{"path": str(p)} for p in paths]))


def _terminal(state, result):
    call = {"id": "end", "type": "function", "function": {"name": "finish", "arguments": "{}"}}
    request = LLMMessage(role="assistant", tool_calls=[call])
    response = LLMMessage(role="tool", tool_call_id="end", name="finish", content=json.dumps(result))
    completion_admission.return_sealed_finish(SimpleNamespace(state=state, messages=[request, response]))
    return state.hook_state.pop("_loop_terminal")["final_text"]


def test_run_manifest_is_one_utf8_byte_sequence(tmp_path):
    state = _state(tmp_path / "中文 空格")
    log = state.root / "result logs" / "实验.txt"
    log.parent.mkdir()
    log.write_bytes(b"no normalization of external bytes\r\n")
    obj = run_contract.create_run_manifest(state, loop_result={"status": "running"},
                                           experiment_log_path=log)
    assert obj["experiment_log"]["path"] == "result logs/实验.txt"
    assert obj["experiment_log"]["sha256"] == hashlib.sha256(log.read_bytes()).hexdigest()
    aid = state.list_artifacts("run_manifest", own_only=True)[0]["id"]
    head = state.artifact_head(aid)
    native = Path(head.metadata["manifest_path"])
    published = state.find_artifact_path(aid)
    expected = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf8")
    assert published.read_bytes() == native.read_bytes() == expected
    assert hashlib.sha256(expected).hexdigest() == head.sha256 == head.metadata["manifest_sha256"]

    def accepted(path):
        return finish._file_evidence(state, [], {"path": str(path)}, allow_input_reference=True)["passed"]

    assert accepted(native) and accepted(published)
    copied = native.parent / "elsewhere" / native.name
    copied.parent.mkdir()
    copied.write_bytes(expected)
    assert not accepted(copied)
    native.write_bytes(expected.replace(b"\n", b"\r\n"))
    assert not accepted(native) and accepted(published)


def test_failed_directory_keeps_all_members_and_visible_next_action(tmp_path):
    state = _state(tmp_path)
    root = state.root / "build"
    _produce(state, ledger.open_ledger(state, write=True), "build/known.txt", b"verified")
    for i in range(48):
        (root / f"out-{i:02d}.txt").write_text("unattributed")
    receipt = _finish(state, "success", [root])
    assert receipt["status"] == "success_unsupported" and receipt["details_truncated"]
    assert "目录" in receipt["next_action"] and "不要" in receipt["next_action"]
    assert not receipt.get("oversized")
    text = json.dumps(receipt, ensure_ascii=False)
    assert len(text) < 6000 and '"next_action"' in text[:300]
    assert receipt["gap_count"] == 1
    sample = receipt["gaps"][0]["evidence"]
    assert sample["member_count"] == 49 and sample["member_gap_count"] == 48
    assert sample["member_gap_reasons"] == {"unattributed": 48}
    assert 0 < len(sample["member_gap_examples"]) < 48
    path = Path(receipt["saved_to"])
    assert path.resolve().is_relative_to(state.root.resolve())
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == receipt["detail_sha256"]
    assert len(raw) == receipt["detail_bytes"]
    evidence = json.loads(raw)["gaps"][0]["evidence"]
    assert len(evidence["members"]) == 49 and len(evidence["member_gaps"]) == 48
    assert not delivery_transaction.read_manifest(state)
    # Check that the actual reader can follow the link with a bounded request.
    response = asyncio.run(execute("read_file", state, path=str(path), offset=0, limit=4))
    assert response.get("status") == "success" and response.get("content"), response


def test_sealed_declared_coverage_survives_reopen_without_rescan(tmp_path, monkeypatch):
    state = _state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    paths = [_produce(state, led, f"build/实测-{i}.txt", b"x") for i in range(5)]
    paths.extend(state.root / f"build/missing-{i}.txt" for i in range(5, 17))
    result = _finish(state, "partial", paths + [paths[0]])
    manifest = delivery_transaction.read_manifest(state)
    assert len(manifest["delivery"]["gaps"]) == 12

    def forbidden(*args, **kwargs):
        raise AssertionError("No source rescan or second artifact fetch while returning a sealed report")

    monkeypatch.setattr(state, "read_artifact", forbidden)
    monkeypatch.setattr(capture, "identity", forbidden)
    monkeypatch.setattr(capture, "snapshot", forbidden)
    text = _terminal(state, result)
    assert "模型申报 17 项" in text and "已核实 5 项" in text and "未核实 12 项" in text
    assert all(p.name in text for p in paths[5:])
    assert "delivery.gaps" in text and result["artifact_ids"]["clean_results"] in text
    assert delivery_transaction.read_manifest(state) == manifest


def test_secret_is_redacted_before_storage_and_storage_failure_has_no_fake_pointer(tmp_path, monkeypatch):
    from core import secrets
    state = _state(tmp_path)
    value = "synthetic-secret-only-for-regression"
    monkeypatch.setattr(secrets, "secret_values", lambda: {value: "TEST_SECRET"})
    result = {"status": "success_unsupported", "next_action": "Review gaps",
              "gaps": [{"gap": "missing", "evidence": {"path": value + "x" * 8000, "password": value}}]}
    reply = finish_findings.failure_receipt(state, result)
    assert value not in json.dumps(reply) and value not in Path(reply["saved_to"]).read_text("utf8")
    monkeypatch.setattr(completion_admission, "_store_observation",
                        lambda *a: {"status": "unavailable", "error_type": "PermissionError"})
    failed = finish_findings.failure_receipt(state, result)
    assert failed["status"] == result["status"] and failed["next_action"] == result["next_action"]
    assert failed["detail_error"] == "PermissionError" and "saved_to" not in failed
    assert failed["details_truncated"] and "未能保存" in failed["note"]


def test_summary_does_not_promote_required_files_or_old_records_to_model_declarations():
    checks = [{"assessment_kind": "delivery_object", "model_declared": False, "passed": True},
              {"assessment_kind": "delivery_object", "passed": False}]

    def sealed():
        raw = json.dumps({"evaluation": {"checks": checks}})
        return {"artifacts": {"clean_results": {"content": raw}}}

    assert finish_findings.declared_summary(sealed()) == ""
    checks.append({"assessment_kind": "delivery_object", "model_declared": True, "passed": False})
    text = finish_findings.declared_summary(sealed())
    assert "模型申报 1 项，已核实 0 项，未核实 1 项" in text


def test_small_failure_keeps_its_evidence_inline_and_empty_success_has_no_gaps(tmp_path):
    state = _state(tmp_path)
    result = _finish(state, "success", [state.root / "not-present.txt"])
    assert result["status"] == "success_unsupported" and "saved_to" not in result
    assert result["gaps"][0]["gap"] == "missing" and result["next_action"]
    assert not delivery_transaction.read_manifest(state)
    closed = _finish(state, "success", [])
    assert closed["status"] == "success" and closed["outcome"] == "success"
    assert "模型申报" not in _terminal(state, closed)


def test_large_sealed_findings_preserve_both_record_locations_and_nonfile_failures():
    gaps = [{"obligation": f"file-{i:02d}", "kind": "delivery_object", "gap": "path_unavailable",
             "evidence": {"path": "long/" * 1000}} for i in range(13)]
    text = "\n".join(finish_findings.sealed_findings_summary({
        "gaps": gaps,
        "contradictions": [{"name": "jobs_unknown", "job": "job-22", "reason": "Unconfirmed exit"}],
    }))
    assert "delivery.gaps" in text and "delivery.contradictions" in text
    assert "file-11" in text and "file-12" not in text and "另有 1 项" in text
    assert "截断" in text and "job-22" in text and "Unconfirmed exit" in text
    assert len(text) < 6000
