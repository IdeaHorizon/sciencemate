"""An exploratory measurement can change an interpretation, never a formal gate."""

import asyncio
import json

import pytest

from core import child_dispatch, obligations, study_feedback
from core.agent_loop import _persist_messages_checkpoint
from core.formal_study import dispatch_inputs
from core.llm import LLMMessage
from core.planned_task_proposal import ProposalPending
from core.research_intake import record_human_input
from core.tool_registry import execute
from nodes.analysis.assessment_window import returned_study_context
from shared.lib.study_comparison import bind_comparison, record_return
from shared.tools import run_node
from tests import test_planned_task_proposals
from tests.test_planned_task_proposals import sources
from tests.test_study_feedback import _run, _study

project = test_planned_task_proposals.project


def _comparison(source):
    return {
        "source": {"artifact_id": source},
        "question_ids": ["Q1"],
        "decision_rule": "If the effect reverses at equal utility, reconsider the mechanism.",
        "scope_limit": "A missing matched pair cannot establish equivalence.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["_orchestrator", "analysis"])
async def test_diagnostic_survives_restart_and_cannot_release_a_formal_dependency(
    project, monkeypatch, caller
):
    parent, _, tasks = await _study(project, start=False)
    origin = _run(parent, caller)
    origin.hook_state["_callable_nodes"] = ["experiment"]
    source = tasks["gate"]["planned_task"]["prereg"]["artifact_id"]
    rule = _comparison(source)
    issued = []

    async def measure(host, node, arguments):
        assert not issued
        child = _run(host, node)
        issued.append(child)
        child.hook_state["node_inputs"] = arguments["node_inputs"]
        assert arguments["node_inputs"]["study_comparison"]["source"]["version"] == 1
        assert "formal_test" not in arguments["node_inputs"]
        child.save_artifact("raw_results", "budget", "P1b failed. P1d failed.")
        return {
            "status": "completed",
            "run_id": child.run_id,
            "state_dir": str(child.root),
            "artifacts": child.list_artifacts(own_only=True),
        }

    monkeypatch.setattr(run_node, "_execute_with_infra_retry", measure)
    out = await run_node._run_node_tool(
        origin,
        "experiment",
        task="Compare the utility budgets",
        node_inputs={"study_comparison": rule},
    )
    receipt = out["study_comparison_result"]
    assert bool(origin.hook_state.get("_study_returned")) == (caller == "_orchestrator")
    assert receipt["comparison_kind"] == "diagnostic" and receipt["test_id"] is None
    assert receipt["returned_artifacts"][0]["artifact_id"] == "raw_results__budget"
    dispatch = receipt["dispatch_id"]
    assert receipt["evidence_use"] == "diagnostic"
    assert receipt["question_ids"] == ["Q1"]
    assert "declaration" not in receipt
    recovered = _run(parent, "_orchestrator")
    (pending,) = [o for o in obligations.collect(recovered) if o.kind == "study_return"]
    assert pending.extra["study_return"]["dispatch_id"] == dispatch
    assert pending.extra["study_return"]["parent_run_id"] == origin.run_id
    assert "探索性诊断" in pending.what and "省略 study_action" in pending.discharge_hint
    assert pending.owed_by == "analysis" and not pending.blocking
    retry = await run_node._run_child_dispatch(
        origin,
        "experiment",
        issued[0].hook_state["node_inputs"],
        None,
        None,
        {"node_type": "experiment"},
        None,
        dispatch,
    )
    assert retry["recovered"] and retry["study_comparison_result"] == receipt and len(issued) == 1
    analyst = _run(parent, "analysis")
    args = dict(
        study_dispatch_id=dispatch,
        assessment="Budget predictions failed. Reconsider the mechanism.",
        disposition="revise",
        basis="supplemented_evidence",
    )
    for action in ("continue", "retry"):
        rejected = await execute(
            "report_scientific_assessment", analyst, study_action=action, **args
        )
        assert rejected["status"] == "error"
    other = _run(parent, "analysis", session="unrelated")
    assert (await execute("report_scientific_assessment", other, **args))["status"] == "error"
    assert (await execute("report_scientific_assessment", analyst, provisional=True, **args))[
        "status"
    ] == "success"
    assert next(study_feedback.study_status(parent))["owed_by"] == "analysis"
    opinion = await execute("report_scientific_assessment", analyst, **args)
    assert opinion["status"] == "success", opinion
    assert (await execute("report_scientific_assessment", analyst, **args))["reused"]
    (row,) = study_feedback.study_status(recovered)
    assert row["owed_by"] is None and row["action"] == "exploratory" and not row["decision_history"]
    assert row["assessment"]["artifact_id"] == opinion["id"]
    assert row["sources_current"] and row["evidence_use"] == "diagnostic"
    assert "owed_by" not in study_feedback.review_bindings(parent)[0]
    with pytest.raises(ProposalPending, match="prerequisite"):
        dispatch_inputs(recovered, tasks["matrix"], {}, {})
    assert dispatch_inputs(recovered, tasks["gate"], {}, {})["test_id"] == "gate"
    issued[0].save_artifact("raw_results", "budget", "Corrected denominator.")
    assert (await execute("report_scientific_assessment", analyst, **args))["reused"]
    assert next(study_feedback.study_status(recovered))["owed_by"] == "analysis"
    assert study_feedback.review_bindings(parent)[0]["owed_by"] == "analysis"
    decision = await execute(
        "report_scientific_assessment",
        analyst,
        **{**args, "assessment": "The denominator changed. Exclude the previous result."},
    )
    assert decision["status"] == "success"
    (revised,) = study_feedback.study_status(parent)
    assert revised["owed_by"] is None and len(revised["decision_history"]) == 1
    assert revised["evidence_use"] == "diagnostic" and not revised["sources_current"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["same", "amended", "unreadable", "recovered", "ready", "paused", "blocked", "ended", "completed", "running"])
async def test_unplanned_pair_reaches_analysis_without_a_retroactive_test(
    project, monkeypatch, scope
):
    from core.result_review import _assignment

    parent, _ = project
    parent.session_id = "budget-probe"
    parent.hook_state["_callable_nodes"] = ["experiment"]
    inputs = {
        "purpose": "diagnose",
        "task": "Recalculate matched endpoints.",
        "task_constraints": {"new_experiment_execution": True},
    }
    record_human_input(parent, "Compare the orders.")
    goal = parent.root.parent / "science_goal.json"
    if scope == "unreadable":
        goal.write_text("damaged goal")
    else:
        goal.write_text(json.dumps({"session_id": parent.session_id, "goal_id": "old",
                                    "goal": "" if scope in {"ready", "paused"} else "Prior study",
                                    "status": scope}))
    assert study_feedback.available_goal_digest(parent)
    original = study_feedback.available_goal_digest(parent)
    call = {
        "id": "recalculate",
        "type": "function",
        "function": {
            "name": "run_node",
            "arguments": json.dumps({"node_type": "experiment", "node_inputs": inputs}),
        },
    }
    parent.hook_state["_current_tool_call_id_being_executed"] = call["id"]
    _persist_messages_checkpoint(parent, [LLMMessage(role="assistant", tool_calls=[call])], turn=1)
    issued = []

    async def measure(host, node, arguments):
        child = _run(host, node)
        child.hook_state["node_inputs"] = arguments["node_inputs"]
        assert "study_comparison" not in arguments["node_inputs"]
        assert "study_goal_digest" not in arguments["node_inputs"]
        dispatch = child_dispatch.checkpoint(host)["child_dispatches"][
            arguments["parent_dispatch_id"]
        ]
        assert dispatch.get("study_goal_digest") == original
        if scope == "amended":
            record_human_input(host, "Stop the research and summarize the assumptions only.")
        elif scope == "unreadable":
            goal.unlink()
        child.save_artifact("raw_results", "matched", "Raw observations.")
        child.save_artifact("clean_results", "matched", "P1b failed. P1d failed.")
        summary = {
            "status": "completed",
            "run_id": child.run_id,
            "state_dir": str(child.root),
            "child_obligation_effect": {
                "source_receipt": {"scope": "unknown", "outcome": "success"},
                "upstream_goal_effect": "operational_subtask_only",
            },
            "artifacts": child.list_artifacts(own_only=True),
        }
        issued.append(summary)
        if scope == "recovered":
            child_dispatch.bind(host, dispatch["dispatch_id"], child)
            child.append_transcript(
                "run_start",
                node_type=node,
                parent_run_id=host.run_id,
                parent_dispatch_id=dispatch["dispatch_id"],
            )
            child.write_summary(summary)
            child.append_transcript("run_end", status="completed")
            raise asyncio.CancelledError("Parent interrupted after child completion")
        return summary

    monkeypatch.setattr(run_node, "_execute_with_infra_retry", measure)
    if scope == "recovered":
        with pytest.raises(asyncio.CancelledError):
            await run_node._run_node_tool(parent, "experiment", node_inputs=inputs)
        record_human_input(parent, "New scope. Review old data only when requested.")
        (dispatch,) = child_dispatch.checkpoint(parent)["child_dispatches"].values()
        out = await run_node._resume_child_dispatch(parent, dispatch)
    else:
        out = await run_node._run_node_tool(parent, "experiment", node_inputs=inputs)
    assert "study_comparison_result" in out, out
    receipt = out["study_comparison_result"]
    assert receipt["evidence_use"] == "diagnostic" and receipt["test_id"] is None
    assert receipt["comparison"]["inferred_after_return"] is True
    assert receipt["comparison"]["source"]["artifact_id"] == "clean_results__matched"
    assert len(receipt["returned_artifacts"]) == 2
    assert parent.hook_state.pop("_study_returned") is True
    (row,) = study_feedback.study_status(parent)
    assert row["goal_digest"] == original
    assert row["owed_by"] == "analysis"
    assert row["dispatch_id"] == receipt["dispatch_id"]
    assert not _assignment(_run(parent, "_orchestrator"))
    (summary,) = issued
    kinds = {"raw_results", "clean_results"}
    assert (
        record_return(parent, "experiment", inputs, summary, row["dispatch_id"], kinds) == receipt
    )
    assert _assignment(parent) == ([] if scope in {"amended", "recovered"} else [row])
    operation = {**summary, "child_obligation_effect": {"source_receipt": {"scope": "operation"}}}
    assert record_return(parent, "experiment", inputs, operation, "setup", kinds) is None
    assert (
        record_return(
            parent,
            "experiment",
            inputs,
            {**summary, "artifacts": summary["artifacts"][:1]},
            "single",
            kinds,
        )
        is None
    )
    assert list(study_feedback.study_status(parent)) == [row]


def test_diagnostic_exact_question_and_reservation_are_immutable(project):
    host, author = project
    rule = _comparison(sources(author)[0])
    for questions in (["Q2"], ["Q1", "Q1"], "Q1", []):
        with pytest.raises(ValueError):
            bind_comparison(host, {**rule, "question_ids": questions})
    bound = bind_comparison(host, rule)
    study_feedback.reserve_dispatch(
        host, {"node_type": "observation"}, "dispatch", diagnostic=bound
    )
    changed = {**bound, "decision_rule": "Revised after seeing data"}
    with pytest.raises(ProposalPending, match="another assignment"):
        study_feedback.reserve_dispatch(
            host, {"node_type": "observation"}, "dispatch", diagnostic=changed
        )
    with pytest.raises(ProposalPending, match="selected parent"):
        record_return(
            host,
            "observation",
            {"study_comparison": changed},
            {"status": "completed", "run_id": "child"},
            "dispatch",
            set(),
        )
    assert (
        record_return(host, "experiment", {"task": "Install tools"}, {}, "ordinary", set()) is None
    )
    assert not list(study_feedback.study_status(host))


def test_pending_context_indexes_all_returns_even_after_a_large_first_report(project):
    parent, author = project
    comparison = bind_comparison(parent, _comparison(sources(author)[0]))
    count = 10
    for number in range(count):
        dispatch = f"comparison-{number}"
        study_feedback.reserve_dispatch(
            parent, {"node_type": "observation"}, dispatch, diagnostic=comparison
        )
        record_return(
            parent,
            "observation",
            {"study_comparison": comparison},
            {"status": "completed", "run_id": f"child-{number}"},
            dispatch,
            set(),
        )
    rows = list(study_feedback.study_status(parent))
    rows[0]["reason"] = "A" * 15000
    context = study_feedback.pending_study_context(parent, rows)
    index = json.loads(context.split("\n", 1)[1])
    assert {item["dispatch_id"] for item in index} == {f"comparison-{n}" for n in range(count)}
    assert all(r["comparison_kind"] == "diagnostic" for r in index)
    analyst = _run(parent, "analysis")
    (message,) = returned_study_context(analyst)
    assert study_feedback.pending_study_context(parent) in message.content
    assert returned_study_context(analyst) == []
    assert study_feedback.pending_study_context(parent, []) == ""
