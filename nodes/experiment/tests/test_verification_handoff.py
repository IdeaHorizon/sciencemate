"""Partial hand-in should allow a caller to check originals without restarting work."""

import pytest

from core.task_outcome import task_outcome
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_natural_task_verification import _run, _state
from nodes.experiment.tests.test_sealed_finish_findings import _reply
from nodes.experiment.tools import delivery_transaction, finish, finish_findings, ledger


def test_failed_action_and_checker_survive_handoff_and_replay(tmp_path, monkeypatch):
    state = _state(tmp_path, task="Run the solver once and independently compare the values.")
    led = ledger.open_ledger(state, write=True)
    led.append("action_started", action_id="first", tool="safe_run_bash", effect_class="experiment")
    led.append("action_settled", action_id="first", state="settled", exit_code=2)
    path = _produce(state, led, "build/data.json", b'{"value":7}')
    calls = []

    async def checker(_state, method):
        calls.append(method["command"])
        return {"executed": True, "exit_code": 1, "stderr_tail": "UNTRUSTED_PAYLOAD_TEXT",
                "execution_profile": {"writable_roots": ["scratch"], "read_only_roots": ["build"]}}

    monkeypatch.setattr(finish, "_check_runner", checker)
    request = dict(outcome="success", summary="Solver returned.", deliverables=[{"path": str(path)}],
                   verification=[{"requirement": "Compare values", "purpose": "support", "checks": [
                       {"kind": "file", "path": str(path), "json_equals": {"/value": 7}},
                       {"kind": "check", "command": "python compare.py"}]}])
    receipt = _run(finish._finish_for_model(state, **request))
    assert receipt["outcome"] == "partial"
    assert receipt["evidence_scope"]["claims_unconfirmed"] == 2
    parent = task_outcome(state)["findings"]
    assert "task_verification_1" in parent["example"] and "不重跑" in parent["example"]
    assert parent["detail_ref"]["field"] == "/evaluation"
    assert parent["detail_ref"]["artifact_id"] == receipt["artifact_ids"]["clean_results"]
    assert "pending" not in parent
    reply = _reply(state, receipt)
    again = _run(finish._finish_for_model(state, **request))
    assert again["reused_manifest"] and again["revision"] == receipt["revision"]
    assert task_outcome(state)["findings"] == parent
    assert _reply(state, again) == reply
    assert calls == ["python compare.py"]
    for text in (reply, receipt["next_action"], again["next_action"]):
        assert "raw_results.ledger_records" in text and "不重跑" in text
        assert "existing_results_only" in text
        assert "task_verification_1" in text and "退出码 1" in text and "TMPDIR" in text
        assert "UNTRUSTED_PAYLOAD_TEXT" not in text
    assert "UNTRUSTED_PAYLOAD_TEXT" in delivery_transaction.read_manifest(state)["artifacts"]["clean_results"]["content"]
    # One successful field check still cannot clear a separate failed run.
    request["verification"][0]["checks"].pop()
    revised = _run(finish._finish_for_model(state, **request))
    assert revised["revision"] == 2 and revised["outcome"] == "partial"
    assert "task_verification_1" not in revised["next_action"]
    assert path.read_bytes() == b'{"value":7}'
    assert calls == ["python compare.py"]


def test_checker_correction_only_reuses_original(tmp_path, monkeypatch):
    state = _state(tmp_path, task="Record an observation and verify it.")
    led = ledger.open_ledger(state, write=True)
    path = _produce(state, led, "build/data.json", b'{"value":7}')
    calls = []

    async def unavailable(_state, method):
        calls.append(method["command"])
        return {"executed": False, "exit_code": None, "error": "not launched"}

    monkeypatch.setattr(finish, "_check_runner", unavailable)

    def deliver(check):
        return _run(finish._finish_for_model(
            state, outcome="success", summary="Observed.", deliverables=[{"path": str(path)}],
            verification=[{"requirement": "Verify value", "purpose": "support", "checks": [check]}]))

    first = deliver({"kind": "check", "command": "python check.py"})
    assert first["outcome"] == "partial"
    assert "未启动" in _reply(state, first) and "退出码 None" not in first["next_action"]
    field = {"kind": "file", "path": str(path)}
    wrong = deliver({**field, "json_equals": {"/value": 8}})
    assert wrong["outcome"] == "partial"
    corrected = deliver({**field, "json_equals": {"/value": 7}})
    assert corrected["revision"] == 3 and corrected["outcome"] == "success"
    assert "task_verification_0" not in corrected["next_action"]
    assert path.read_bytes() == b'{"value":7}'
    assert calls == ["python check.py"]
    assert sum(r.get("tool") == "safe_run_bash" and r["kind"] == "action_started"
               for r in ledger.open_ledger(state).records()) == 1


@pytest.mark.parametrize("evidence,label", [
    ({"executed": True, "exit_code": 0, "marker_found": False}, "未匹配输出标记"),
    ({"executed": True, "exit_code": None}, "已启动，未确认退出码"),
    ({"executed": None}, "启动状态未知"),
])
def test_handoff_bounds_examples_and_keeps_observations_separate(evidence, label):
    names = [f"task_verification_{i}" for i in range(10)]
    evaluation = {
        "evidence_scope": {"concerns": [
            {"requirement_index": 0, "reason": "check_not_verified", "limits_claim": False},
            {"requirement_index": 1, "reason": "check_not_verified", "limits_claim": True},
        ]},
        "task_verification": {"requirements": [{"check_names": names[:1]}, {"check_names": names[1:]}]},
        "checks": [{"name": name, "passed": False, "gap": "check_failed", "evidence": evidence}
                   for name in names],
    }
    text = finish_findings.verification_followup(evaluation)
    assert text.count(label) == 3 and "等 9 项" in text and "第 2 组" in text
    assert "task_verification_0" not in text and "TMPDIR" not in text
    evaluation["evidence_scope"]["concerns"].pop()
    assert not finish_findings.verification_followup(evaluation)


def test_only_failed_execution_keeps_the_exit_gap():
    evaluation = {"evidence_scope": {"concerns": [
        {"reason": "only_failed_executions", "limits_claim": True}]}}
    text = finish_findings.verification_followup(evaluation)
    assert "不重跑" in text and "raw_results.ledger_records" in text
    assert "不能证明程序正常退出" in text and "existing_results_only" not in text


@pytest.mark.parametrize("prefix", [0, 1, 12])
def test_mixed_concern_keeps_submitted_position_and_collision_suffix(prefix):
    name = "task_verification_0__"
    group = {"check_names": [name], "purpose": "support"}
    evaluation = {
        "evidence_scope": {"concerns": [
            {"requirement_index": 1, "reason": "field_mismatch", "limits_claim": True}]},
        "task_verification": {
            "requirements": [{"check_names": []}, group],
            "skipped_groups": [{"index": i + 1} for i in range(prefix)] + [{"index": prefix + 2}]},
        "checks": [{"name": name, "passed": False, "gap": "check_failed",
                    "evidence": {"executed": True, "exit_code": 8}}],
    }
    text = finish_findings.verification_followup(evaluation)
    assert f"第 {prefix + 2} 组 {name}（退出码 8）" in text and "字段与预期不符" in text
    group.pop("purpose")
    assert not finish_findings.verification_followup(evaluation)
    group["purpose"] = "support"
    evaluation["checks"][0]["name"] = group["check_names"][0] = "task_verification_0_payload"
    assert not finish_findings.verification_followup(evaluation)
