"""A comparison is bound to specific scientific gaps before it runs."""

import pytest

from core import study_feedback
from core.continuous_research import MODE
from core.planned_task_proposal import ProposalPending
from core.research_intake import record_human_input
from core.research_state_reader import HEAD_STEM
from nodes.analysis.tools.research_state import _update_research_state
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
from shared.lib.study_comparison import bind_comparison, record_return
from tests import test_planned_task_proposals
from tests.test_study_feedback import _run

project = test_planned_task_proposals.project


def _rule(source=HEAD_STEM):
    return {
        "source": {"artifact_id": source},
        "decision_rule": "Reject the argument if the boundary contribution survives.",
        "scope_limit": "The expansion cannot establish numerical convergence.",
        "issue_ids": ["boundary"],
    }


def _issue(key, question):
    return {
        "id": key,
        "claim": "The observed cancellation persists in the limit.",
        "question": question,
        "question_id": "Q1",
        "role": "critical",
    }


def _session(project):
    host, _ = project
    host.session_id = "primary"
    record_human_input(host, "Investigate the cancellation mechanism.")
    host.hook_state.update(autonomy_mode=MODE, continuous_loop=True)
    analysis = _run(host, "analysis")
    analysis.hook_state["continuous_research_context"] = True
    return host, analysis


async def _register(analysis, **kwargs):
    result = await _update_research_state(
        analysis,
        verdict="continue",
        hypotheses=[{"id": "Q1", "status": "active"}],
        issue_updates=[
            _issue("boundary", "Is a boundary term missing?"),
            _issue("sampling", "Does the numerical result converge?"),
        ],
        **kwargs,
    )
    assert result["status"] == "success", result


@pytest.mark.asyncio
async def test_actual_issue_pins_survive_state_changes_and_return_once(project):
    from core.research_issues import current, fingerprint

    host, analysis = _session(project)
    await _register(analysis)
    comparison = bind_comparison(host, {**_rule(), "issue_pins": {"sampling": "invented"}})
    issues = {row["id"]: row for row in current(host)["issues"]}
    assert comparison["question_ids"] == ["Q1"]
    assert comparison["issue_pins"] == {"boundary": fingerprint(issues["boundary"])}
    assert bind_comparison(analysis, _rule()) == comparison
    study_feedback.reserve_dispatch(host, {"node_type": "derivation"}, "d1", diagnostic=comparison)

    changed = await _update_research_state(
        analysis,
        verdict="continue",
        change_reason="Need another test.",
        issue_updates=[_issue("phase", "Does the phase reverse?")],
    )
    assert changed["status"] == "success"
    with pytest.raises(ValueError, match="exact issues"):
        bind_comparison(host, {**_rule(), "source": comparison["source"], "issue_ids": ["phase"]})

    child = _run(host, "derivation")
    child.hook_state["node_inputs"] = {"study_comparison": comparison}
    child.save_artifact("derivation_log", "boundary", "Boundary contribution cancels.")
    summary = {
        "run_id": child.run_id,
        "status": "completed",
        "artifacts": child.list_artifacts(own_only=True),
    }
    wrong = bind_comparison(host, {**_rule(), "issue_ids": ["sampling"]})
    with pytest.raises(ProposalPending, match="selected parent"):
        record_return(
            host, "derivation", {"study_comparison": wrong}, summary, "d1", {"derivation_log"}
        )
    receipt = record_return(
        host, "derivation", {"study_comparison": comparison}, summary, "d1", {"derivation_log"}
    )
    assert receipt["comparison"] == comparison
    assert receipt["comparison"]["source"]["version"] == 1
    assert receipt["evidence_use"] == "diagnostic"
    assert receipt["returned_artifacts"][0]["artifact_id"] == "derivation_log__boundary"
    assert (
        record_return(
            host, "derivation", {"study_comparison": comparison}, summary, "d1", {"derivation_log"}
        )
        == receipt
    )
    (row,) = study_feedback.study_status(host)
    assert row["comparison"]["issue_ids"] == ["boundary"]
    assert row["goal_digest"] == study_feedback.available_goal_digest(host)


@pytest.mark.asyncio
async def test_issue_bindings_are_explicit_and_scoped_even_with_an_analysis_report_source(project):
    host, analysis = _session(project)
    await _register(analysis)
    report = await _report_scientific_assessment(
        analysis, assessment="Check boundary and sampling."
    )
    rule = _rule(report["id"])
    both = bind_comparison(host, {**rule, "issue_ids": ["boundary", "sampling"]})
    assert both["question_ids"] == ["Q1"]
    assert set(both["issue_pins"]) == {"boundary", "sampling"}
    for overrides in (
        {"question_ids": ["Q2"]},
        {"question_ids": ["Q1", "unknown"]},
        {"issue_ids": []},
        {"issue_ids": ["unknown"]},
        {"issue_ids": ["sampling", "sampling"]},
        {"inferred_after_return": True},
    ):
        with pytest.raises(ValueError):
            bind_comparison(host, {**rule, **overrides})

    other = _run(host, "analysis", session="different")
    other.hook_state["continuous_research_context"] = True
    with pytest.raises(ValueError):
        bind_comparison(other, rule)
    foreign = await _report_scientific_assessment(other, assessment="An unrelated result.")
    with pytest.raises(ValueError, match="session"):
        bind_comparison(host, _rule(foreign["id"]))

    without = {k: v for k, v in rule.items() if k != "issue_ids"}
    unlinked = bind_comparison(host, without)
    assert "issue_ids" not in unlinked and "issue_pins" not in unlinked
    host.hook_state["autonomy_mode"] = "unattended"
    assert bind_comparison(host, rule) == unlinked


@pytest.mark.asyncio
async def test_same_question_under_another_protocol_cannot_take_the_gap(project):
    host, analysis = _session(project)
    first, _ = test_planned_task_proposals.sources(analysis)
    second, _ = test_planned_task_proposals.sources(analysis, "other")
    original = analysis.read_artifact(first)
    await _register(
        analysis,
        protocol_version={
            "artifact_id": first,
            "version": original["version"],
            "sha256": original["content_hash"],
        },
    )
    assert bind_comparison(host, _rule(first))["issue_ids"] == ["boundary"]
    with pytest.raises(ValueError, match="protocol"):
        bind_comparison(host, _rule(second))


@pytest.mark.asyncio
async def test_real_derivation_and_assessment_cannot_close_a_sibling_issue(project, monkeypatch):
    from core import issue_review, research_issues
    from nodes.writing.tests.test_complete_work_owner_loop import response
    from shared.tools.run_node import _run_node_tool
    from tests.test_result_review import commission_assessment

    host, analysis = _session(project)
    host.hook_state["_callable_nodes"] = ["derivation", "analysis"]
    await _register(analysis)

    class Derivation:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response(
                    "save_artifact",
                    {
                        "artifact_type": "derivation_log",
                        "name": "boundary",
                        "content": "At the boundary x=0, x*x=0. Sampling not checked.",
                    },
                    call_id="derive",
                )
            return response(text="The boundary term vanishes at zero.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Derivation())
    out = await _run_node_tool(
        host, "derivation", task="Evaluate x*x for x=0.", node_inputs={"study_comparison": _rule()}
    )
    assert out.get("study_comparison_result"), out
    receipt = out["study_comparison_result"]
    dispatch = receipt["dispatch_id"]
    assert receipt["returned_artifacts"] and receipt["comparison"]["issue_ids"] == ["boundary"]
    issues = research_issues.current(host)["issues"]
    assert set(issue_review.statuses(host, issues).values()) == {"open"}

    def assessment(key):
        return dict(
            assessment="At x=0 the boundary term vanishes.",
            disposition="retain",
            basis="existing_evidence",
            study_dispatch_id=dispatch,
            issue_reviews=[
                dict(
                    issue_id=key,
                    disposition="addressed",
                    dispatch_id=dispatch,
                    basis="The measured boundary contribution is zero.",
                )
            ],
        )

    refusal = await _report_scientific_assessment(analysis, **assessment("sampling"))
    assert refusal["status"] == "error", refusal
    assert next(study_feedback.study_status(host))["owed_by"] == "analysis"

    class Analyst:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("report_scientific_assessment", assessment("boundary"))
            assert self.calls == 2
            return response(text="Only the boundary contribution is settled.")

    await commission_assessment(host, monkeypatch, Analyst(), yield_after_return=True)
    assert issue_review.statuses(host, issues) == {"boundary": "addressed", "sampling": "open"}
    _run(host, "derivation").save_artifact("derivation_log", "boundary", "An untested revision.")
    assert issue_review.statuses(host, issues) == {"boundary": "stale", "sampling": "open"}
