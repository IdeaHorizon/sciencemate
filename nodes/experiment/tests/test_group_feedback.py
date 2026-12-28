"""Coverage of optional observation groups survives a successful handoff."""
import pytest

from core.task_outcome import _findings, task_outcome
from nodes.experiment.tests.test_finish_claim_integration import _bound_state, _close, _methods, _produce_result
from nodes.experiment.tests.test_sealed_finish_findings import _reply
from nodes.experiment.tools import delivery_report, finish_findings


def _report(plan, checks=()):
    return {
        "delivery": {"outcome": "success", "scope": "operation", "summary": "Delivered",
                     "formal_input": {"status": "none"}, "gaps": [], "contradictions": []},
        "evaluation": {"task_verification": plan, "checks": list(checks)},
        "actions": [], "jobs": [],
    }


def test_skipped_groups_are_visible_even_when_every_executed_check_passed():
    error = "verification[1].checks[0].agree is misplaced. Untrusted payload."
    plan = {"submitted_groups": 3, "requirements": [{}, {}],
            "skipped_groups": [{"index": 1, "reason": error}], "issues": [error]}
    observation = {"source": "model_interpretation", "passed": True}
    clean = _report(plan, [observation, observation, {**observation, "applicable": False},
                           {"required": True, "passed": True}])
    counts = finish_findings.evidence_counts(clean["evaluation"])
    assert counts == {"invalid_methods": 1, "submitted_groups": 3, "accepted_groups": 2,
                      "skipped_groups": 1, "executed_checks": 3}
    notice = finish_findings.verification_notice(counts)
    assert "申报 3 组" in notice and "跳过 1 组" in notice and "3 项" in notice
    intro, _ = delivery_report.reader_intro(None, clean, [])
    assert notice in intro and intro.index(notice) < intro.index("Delivered")
    details = "\n".join(delivery_report.engineering(clean))
    assert notice in details and "verification[1].checks[0]" in details and "task_verification" in details
    assert "Untrusted payload" not in details
    assert "补充核查通过 2/2 项" in details


def test_executed_checks_count_observed_evaluations_not_plans_or_refusals():
    plan = {"submitted_groups": 1, "requirements": [{}], "checks": [{}] * 8}
    optional = {"source": "model_interpretation", "passed": False}
    checks = [{**optional, "evidence": {"executed": flag, "command": "check"}}
              for flag in (True, False, None)]
    checks += [{**optional, "evidence": {"path": "missing"}}, {"required": True, "passed": True},
               {**optional, "evidence": {"command": "no receipt"}}]
    evaluation = _report(plan, checks)["evaluation"]
    assert finish_findings.verification_counts(evaluation) == {
        "submitted_groups": 1, "accepted_groups": 1, "skipped_groups": 0, "executed_checks": 2}
    assert finish_findings.evidence_counts(evaluation) == {"failed_checks": 5}
    assert not finish_findings.verification_notice(finish_findings.verification_counts(evaluation))


def test_whole_request_rejection_preserves_denominator_inside_core_limits():
    evaluation = _report({"submitted_groups": 101, "requirements": [], "issues": ["limit exceeded"]},
                         [{"source": "model_interpretation", "passed": False,
                           "evidence": {"executed": False}}])["evaluation"]
    evaluation.update(
        unlocated_declarations=[1], report_copy={"status": "not_included"},
        support_files=[{"status": "unavailable"}],
        claim_evidence={"items": [{"status": status} for status in (
            "conflicting", "trigger_unknown", "missing_branch_evidence", "unverified")]},
    )
    counts = finish_findings.evidence_counts(evaluation)
    facts = _findings(None, {"counts": {**counts, "gaps": 0, "contradictions": 0, "limitations": 2},
                             "example": finish_findings.evidence_notice(counts)})
    assert facts["counts"]["accepted_groups"] == facts["counts"]["executed_checks"] == 0
    assert facts["counts"]["skipped_groups"] == 101
    assert "跳过 101 组" in facts["example"] and "冲突" in facts["example"]
    projected = finish_findings.handoff_counts({}, counts, 3)
    receipt = _findings(None, {"counts": projected})
    assert receipt["counts"]["verification_concerns"] == 3
    assert receipt["counts"]["skipped_groups"] == 101
    assert counts["invalid_methods"] == 1


def test_old_receipt_does_not_invent_coverage_from_one_error():
    evaluation = _report({"requirements": [], "issues": ["one legacy error"]})["evaluation"]
    assert finish_findings.verification_counts(evaluation) == {}
    assert finish_findings.evidence_counts(evaluation) == {"invalid_methods": 1}
    assert not finish_findings.verification_notice({})


@pytest.mark.parametrize("accepted", [0, 1])
def test_successful_finish_discloses_skips_to_parent_and_reader(tmp_path, accepted):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    malformed = {"requirement": "Compare a different field", "checks": [
        {"kind": "file", "path": str(path), "json_value": "/unrelated", "agree": True}]}
    request = [malformed, *_methods(path)[:accepted]]
    receipt = _close(state, request)
    assert receipt["status"] == "success" and receipt["outcome"] == "success"
    findings = task_outcome(state)["findings"]
    assert findings["counts"]["submitted_groups"] == accepted + 1
    assert findings["counts"]["accepted_groups"] == findings["counts"]["executed_checks"] == accepted
    assert findings["counts"]["skipped_groups"] == 1
    notice = finish_findings.verification_notice(findings["counts"])
    assert notice in findings["example"] and notice in _reply(state, receipt)[:200]
    report = state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"]
    assert notice in report[:200] and "verification[0]" in report
    assert findings["detail_ref"]["field"] == "/evaluation"
