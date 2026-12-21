"""Partial findings survive the same foreground, saved and background handoff (#1630)."""
import json

import pytest

from core.agent_loop import LoopResult
from core.executor import finalize_run
from core.harness import NodeHarness
from core.state import State
from core.task_outcome import record_task_outcome
from shared.tools.run_node import _compact_run_node_result, _finish_child, _report_background_done


def _report(child, summary, aid):
    return record_task_outcome(child, "partial", detail=summary, findings={
        "counts": {"declared": 17, "verified": 5, "missing": 12},
        "artifact_id": aid, "field": "/delivery/gaps",
        "example": "result-05.txt", "pending": "Check missing outputs",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [1, 5000])
async def test_findings_do_not_depend_on_summary_length(tmp_path, length):
    parent = State.new("_orchestrator", tmp_path)
    child = State.new("experiment", tmp_path)
    gaps = [f"result-{i:02}.txt" for i in range(5, 17)]
    data = json.dumps({"delivery": {"gaps": gaps}})
    aid = child.save_artifact("clean_results", "results", data)["id"]
    _report(child, "a" * length, aid)
    harness = NodeHarness(node_type="experiment")
    summary = await finalize_run(
        child, harness, LoopResult(final_text="a" * length, turns=1, messages=[]), None)
    saved = json.loads((child.root / "summary.json").read_text())
    assert summary["node_task_outcome"] == saved["node_task_outcome"]
    result = _finish_child(parent, "experiment", {}, saved, harness, None)
    record = result["node_task_outcome"]
    assert record["outcome"] == "partial" and result["status"] == "incomplete"
    info = record["findings"]
    assert info["version"] == 1
    assert info["counts"] == {"declared": 17, "verified": 5, "missing": 12}
    ref = info["detail_ref"]
    assert ref["run_id"] == child.run_id and ref["field"] == "/delivery/gaps"
    actual = parent.read_artifact(ref["artifact_id"])
    assert ref["content_hash"] == actual["content_hash"]
    assert json.loads(actual["content"])["delivery"]["gaps"] == gaps
    compact = json.loads(_compact_run_node_result(json.dumps(result)).split("\n", 1)[1])
    assert compact["node_task_outcome"] == record
    _report_background_done(parent, "experiment", saved, result)
    notice = parent.hook_state["injected_messages"][-1]["content"]
    receipt = json.loads(notice.split("[节点结构化回执] ", 1)[1])
    assert receipt == {"outcome": "partial", "findings": info}
    large = {**result, "dispatch_feedback": "z" * 5000}
    _report_background_done(parent, "experiment", saved, large)
    notice = parent.hook_state["injected_messages"][-1]["content"]
    brief = json.loads(notice.split("[节点结构化回执] ", 1)[1])
    assert brief["incomplete_handoff"] and brief["findings"]["detail_ref"] == ref


def test_no_cross_child_reference_and_no_stale_delivery(tmp_path):
    parent = State.new("_orchestrator", tmp_path)
    harness = NodeHarness(node_type="experiment")
    for i in range(3):
        child = State.new("experiment", tmp_path)
        data = json.dumps({"delivery": {"gaps": [i]}})
        aid = child.save_artifact("clean_results", "same", data)["id"]
        record = _report(child, "same summary", aid)
        if i == 2:
            child.save_artifact("clean_results", "same", '{"delivery":{"gaps":[]}}')
        result = _finish_child(parent, "experiment", {}, {
            "status": "incomplete", "state_dir": str(child.root),
            "artifacts": child.list_artifacts(),
            "run_id": child.run_id, "node_type": "experiment", "node_task_outcome": record,
        }, harness, None)
        report = result["node_task_outcome"]["findings"]
        if i == 2:
            assert report["detail_error"] == "unavailable_to_parent"
            assert "detail_ref" not in report
        else:
            ref = report["detail_ref"]
            assert parent.read_artifact(ref["artifact_id"])["content"] == data
            if i:
                assert ref["artifact_id"] != aid


def test_detail_failure_does_not_hide_counts_or_expose_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "do-not-echo-this-key")
    state = State.new("data", tmp_path)
    for aid in ("missing", None, state.save_artifact("clean_results", "x", "{}")["id"]):
        record = record_task_outcome(state, "partial", findings={
            "counts": {"missing": 12}, "artifact_id": aid, "field": "/delivery/gaps",
            "example": "do-not-echo-this-key" * 100,
        })
        info = record["findings"]
        assert "detail_error" in info and "detail_ref" not in info
        assert info["counts"]["missing"] == 12 and len(info["example"]) <= 160
        assert "do-not-echo" not in json.dumps(record)
    assert "do-not-echo" not in state.transcript_path.read_text()
    assert record_task_outcome(state, "success") == {"outcome": "success", "detail": ""}


def test_constrained_view_keeps_counts_and_reference_before_long_prose(tmp_path):
    from core.bootstrap import bootstrap
    from core.structured_results import handoff_view, policy_for

    bootstrap()
    child = State.new("experiment", tmp_path)
    aid = child.save_artifact("clean_results", "results", '{"delivery":{"gaps":[1]}}')["id"]
    outcome = _report(child, "长" * 1200, aid)
    result = {"status": "incomplete", "node_task_outcome": outcome,
              "final_text_preview": "长" * 500}
    view = handoff_view(result, policy_for("run_node"), "r1", 960)
    preview = view["decision_preview"]
    for field in ("counts", "detail_ref"):
        assert preview["/node_task_outcome/findings/" + field] == outcome["findings"][field]
    assert "node_task_outcome" in view["read_fields"] and view["result_ref"] == "r1"


def test_bound_project_uses_the_original_readable_record(tmp_path, mem_worktree):
    parent = State.new("_orchestrator", tmp_path, project_id="p", project_worktree=mem_worktree)
    child = State.new("experiment", tmp_path, project_id="p", project_worktree=mem_worktree)
    aid = child.save_artifact("clean_results", "results", '{"delivery":{"gaps":[1]}}')["id"]
    report = _report(child, "partial", aid)
    result = _finish_child(parent, "experiment", {}, {
        "status": "incomplete", "state_dir": str(child.root), "artifacts": child.list_artifacts(),
        "run_id": child.run_id, "node_type": child.node_type, "node_task_outcome": report,
    }, NodeHarness(node_type="experiment"), None)
    ref = result["node_task_outcome"]["findings"]["detail_ref"]
    assert ref["artifact_id"] == aid
    assert parent.read_artifact(aid)["content_hash"] == ref["content_hash"]
