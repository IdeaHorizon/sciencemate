"""Disputed measurements, delivery receipts and the actual Core reader."""

import json

import pytest

from core.prereg_commitments import declared_measurements, unfulfilled_items
from nodes.experiment.tests.test_finish_claim_integration import _bound_state, _close, _produce
from nodes.experiment.tools import ledger


@pytest.mark.parametrize("sources,trigger", [([321, 0], 0), ([321, 0], 1), ([321, 0, None], 0)])
def test_conflict_survives_missing_source_through_finish_and_core(tmp_path, sources, trigger):
    state = _bound_state(tmp_path)
    writer = ledger.open_ledger(state, write=True)
    files = [_produce(state, writer, f"build/{i}.json",
                      json.dumps({"sample_count": n} if n is not None else {"other": 7}).encode())
             for i, n in enumerate(sources)]
    reads = [{"kind": "file", "path": str(path), "json_value": "/sample_count"} for path in files]
    methods = [
        {"requirement": "Report observed count", "commitment": "sample_count", "checks": [reads[0]]},
        {"requirement": "Cross-check counts", "agree": True, "checks": reads},
        {"requirement": "Report fallback", "when": {"path": str(files[trigger]), "json_value": "/sample_count",
                                                     "below": 200},
         "checks": [{"kind": "file", "path": str(files[0].with_name("fallback.json")), "json_value": "/estimate"}]},
    ]
    result = _close(state, methods, outcome="partial")
    assert result["status"] == "success" and result["outcome"] == "partial"
    assert not declared_measurements(state)
    assert [item["key"] for item in unfulfilled_items(state, "Q1")] == ["sample_count"]
    evaluation = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])["evaluation"]
    claims = evaluation["claim_evidence"]["items"]
    assert [c["status"] for c in claims] == ["conflicting", "conflicting", "trigger_unknown"]
    assert [r["json_value"] for r in claims[1]["observations"]] == [321, 0]
    assert result["claim_observations"]["counts"] == {"conflicting": 2, "trigger_unknown": 1}
    missing = [c for c in evaluation["checks"] if not c["passed"]]
    assert len(missing) == 1 + sources.count(None)
    assert all(c.get("applicable", True) for c in missing)
    assert claims[2]["condition"]["disputed"] is True
    assert len(claims[1].get("unverified_checks", [])) == sources.count(None)
    assert set(claims[1].get("unverified_checks", [])) <= {c["name"] for c in missing}
    log = state.read_artifact(result["artifact_ids"]["experiment_log"])["content"]
    assert "读数冲突" in log and "触发条件未核实" in log and "fallback.json" in log
    if None in sources:
        assert "未核实 · 请求字段 `2.json`" in log
