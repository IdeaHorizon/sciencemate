"""Evidence must remain discoverable without relying on the parent's prose preview."""
import asyncio
import json

import pytest

from core.task_outcome import task_outcome
from core import approvals
from core.tool_registry import execute, get_tool
from nodes.experiment.tests.test_finish_claim_integration import _bound_state, _produce
from nodes.experiment.tests.test_sealed_finish_findings import _reply
from nodes.experiment.tools import finish, ledger, report_support
from shared.tools.run_node import _compact_run_node_result


def _handin(state, *, summary="Tables", files=None, methods=None, **args):
    receipt = asyncio.run(finish._finish_for_model(
        state, summary=summary, outcome="partial", deliverables=files, verification=methods, **args))
    assert receipt["status"] == "success", receipt
    records = {kind: state.read_artifact(key)["content"] for kind, key in receipt["artifact_ids"].items()}
    return receipt, json.loads(records["clean_results"]), records["experiment_log"]


@pytest.mark.parametrize("width,next_step", [(1, ""), (950, ""), (24000, "Check the sources.")])
def test_discrepancy_survives_summary_and_compaction(tmp_path, width, next_step):
    state = _bound_state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    paths = [_produce(state, led, f"build/count-{n}.json", json.dumps({"n": n}).encode())
             for n in (0, 19)]
    body = _produce(state, led, "build/notes.md", b"# Notes\n\nRead both tables.")
    files = [{"path": str(p)} for p in paths] + [{"path": str(body), "include_in_log": True}]
    compare = {"requirement": "Two counts agree", "agree": True, "checks": [
        {"kind": "file", "path": str(p), "json_value": "/n"} for p in paths]}
    args = dict(files=files, methods=[compare], summary="长" * width, next_step=next_step)
    receipt, clean, log = _handin(state, **args)
    assert clean["evaluation"]["claim_evidence"]["items"][0]["status"] == "conflicting"
    assert "读数冲突" in log and "补充核查通过 2/2" not in log
    front = _reply(state, receipt)[:500]
    assert "冲突" in front and "offset=" in front
    assert "partial" in log[:500] or "部分交付" in log[:500]
    outcome = task_outcome(state)
    effect = state.hook_state["child_obligation_effect"]
    compressed = _compact_run_node_result(json.dumps({
        "status": "incomplete", "node_task_outcome": outcome, "child_obligation_effect": effect,
        "final_text_preview": front,
    }, ensure_ascii=False))
    packet = json.loads(compressed.split("\n", 1)[1])
    findings = packet["node_task_outcome"]["findings"]
    assert findings["counts"]["claim_conflicts"] == 1
    assert findings["counts"]["contradictions"] == 0
    assert "冲突" in findings["example"]
    ref = findings["detail_ref"]
    clean_id = receipt["artifact_identities"]["clean_results"]
    assert (ref["artifact_id"], ref["version"], ref["content_hash"]) == (
        clean_id["id"], clean_id["version"], clean_id["content_hash"])
    assert ref["field"] == "/evaluation"
    copied = packet["child_obligation_effect"]["source_receipt"]
    assert copied["artifact_identities"] == receipt["artifact_identities"]
    assert copied["report_copy"] == clean["evaluation"]["report_copy"]
    assert next_step == findings.get("pending", "")
    assert _handin(state, **args)[0]["reused_manifest"]
    assert task_outcome(state) == outcome


def test_unlocated_declarations_are_disclosed_without_new_success_criteria(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce(state, ledger.open_ledger(state, write=True), "build/table.csv", b"n\n2\n")
    files = [{"path": str(path)}, {"path": str(path), "note": "same file"}, {"note": "A"}, {"path": ""}]
    receipt, clean, log = _handin(state, files=files)
    assert "缺少路径 2 项" in log
    assert clean["evaluation"]["unlocated_declarations"] == [2, 3]
    assert "交付对象通过 1/1" in log
    assert task_outcome(state)["findings"]["counts"]["unlocated_deliverables"] == 2
    assert receipt["outcome"] == "partial"


def test_recovered_claim_only_delivery_does_not_point_to_a_correction(tmp_path):
    state = _bound_state(tmp_path)
    state._tool_dispatches = {}
    led = ledger.open_ledger(state, write=True)
    paths = [_produce(state, led, f"build/metric-{n}.json", json.dumps({"n": n}).encode())
             for n in (0, 2)]
    args = dict(outcome="partial", summary="Compare counts", verification=[{
        "requirement": "Agree", "agree": True, "checks": [
            {"kind": "file", "path": str(p), "json_value": "/n"} for p in paths]}])

    def invoke(name):
        state._tool_dispatches[name] = f"dispatch-{name}"
        with approvals.invocation(state, "finish", args, call_id=name):
            return asyncio.run(execute("finish", state, **args))

    first = invoke("first")
    _produce(state, led, "build/metric-2.json", b'{"n":0}')
    second = invoke("second")
    recovered = get_tool("finish").interrupted_recovery(args, state=state, tool_call_id="first")["result"]
    assert recovered["artifact_ids"] == first["artifact_ids"] == second["artifact_ids"]
    assert recovered["artifact_identities"] == first["artifact_identities"] != second["artifact_identities"]
    for receipt, expected in ((recovered, "conflicting"), (second, "observed_result")):
        ref = receipt["artifact_identities"]["clean_results"]
        clean = state.artifact_version(ref["id"], ref["version"])
        assert json.loads(clean["content"])["evaluation"]["claim_evidence"]["items"][0]["status"] == expected


def test_revisions_without_a_markdown_copy_keep_exact_versions(tmp_path):
    state = _bound_state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    previous = None
    for n in (2, 3):
        path = _produce(state, led, "build/table.csv", f"n\n{n}\n".encode())
        receipt, _, _ = _handin(state, files=[{"path": str(path)}])
        assert "report_copy" not in receipt
        identities = receipt["artifact_identities"]
        assert state.hook_state["child_obligation_effect"]["source_receipt"]["artifact_identities"] == identities
        assert all(f"{i['id']}  v{i['version']}" in _reply(state, receipt) for i in identities.values())
        if previous:
            assert all(previous[k]["id"] == v["id"] and previous[k]["version"] < v["version"]
                       for k, v in identities.items())
        previous = identities


def test_only_one_attachment_read_when_both_original_bytes_and_log_text_are_selected(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    content = "# 结果\r\n2.5\r\n".encode("utf-8-sig")
    path = _produce(state, ledger.open_ledger(state, write=True), "build/summary.md", content)
    read = report_support.verified_text
    calls = []

    def track(*args):
        calls.append(args[1]["path"])
        text = read(*args)
        monkeypatch.setattr(report_support.content_verification, "observe",
                            lambda *_: pytest.fail("attachment should not reopen the original"))
        return text

    monkeypatch.setattr(report_support, "verified_text", track)
    receipt, clean, log = _handin(state, files=[
        {"path": str(path), "include_in_log": True}, {"path": str(path), "preserve_source": True}])
    assert calls == [str(path)]
    span = clean["evaluation"]["report_copy"]
    assert log[span["start"]:span["end"]] == "# 结果\n2.5\n"
    raw = json.loads(state.read_artifact(receipt["artifact_ids"]["raw_results"])["content"])
    row, = clean["evaluation"]["support_files"]
    assert raw["support_files"][row["sha256"]].encode() == content
    assert row["check_index"] == span["check_index"]
