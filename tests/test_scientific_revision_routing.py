"""Production coordinator handoff for an actionable native Analysis opinion."""
import asyncio
import json

from unittest.mock import patch

import pytest

from core.loop_hooks_builtin import _situation_router_on_turn_start
from core.research_intake import record_intake
from core.state import State
from nodes.writing.tests.test_project_native_review import _bound_author
from shared.lib.scientific_assessments import manuscript_revision_handoff, offer_revision_before_review
from shared.tools.run_node import _run_node_tool
from tests.test_situation_router import make_ctx


@pytest.fixture
def study(tmp_path):
    author = _bound_author(tmp_path)
    author.session_id = "study"
    options = dict(project_id=author.project_id, session_id="study", project_worktree=author.project_worktree)
    parent = State.new("_orchestrator", author.root.parent, **options)
    parent.project_root = tmp_path / "intake"
    parent.project_root.mkdir()
    parent.hook_state["_callable_nodes"] = ["*"]
    analysis = State.new("analysis", author.root.parent, **options)
    for child in (author, analysis):
        child.parent_run_id = parent.run_id
        child.append_transcript("run_start", node_type=child.node_type, parent_run_id=parent.run_id)
    paper = author.save_artifact("manuscript", "p", "An inference about the intervention.")["id"]
    meta = {"record": "scientific_assessment", "session_id": "study", "parent_run_id": parent.run_id,
            "disposition": "revise", "manuscript_implications": ["The control failed to discriminate causes."]}
    report = analysis.save_artifact("analysis_report", "control", "Secret alternative explanation.", metadata=meta)["id"]
    record_intake(parent.project_root, f"Resume {author.run_id} with {report}@1. Then review the changed paper.",
                  session_id="study")
    return parent, author, analysis, paper, report, meta


def test_route_and_one_time_offer_precede_dispatch_without_exposing_scientific_answer(study):
    parent, author, analysis, paper, report, meta = study
    # Current user pinned v1, even though v2 has since arrived.
    analysis.save_artifact("analysis_report", "control", "Superseding different judgment.", metadata=meta)
    author.save_artifact("manuscript", "for_review", "Independent inspection of the same paper.",
                         metadata={"quality_status": "review_snapshot"})
    handoff = manuscript_revision_handoff(parent)
    assert handoff["author_dispatch"]["resume_run_id"] == author.run_id
    assert handoff["assessment_sources"][0]["version"] == 1
    assert report + "@1" in handoff["author_dispatch"]["task"]
    first = _situation_router_on_turn_start(make_ctx(parent))
    assert report in first[0].content and "Secret" not in first[0].content

    args = {"artifact_id": paper, "task": "Independently assess the manuscript."}
    notice = asyncio.run(_run_node_tool(parent, "_reviewer", node_inputs=args))
    assert notice["manuscript_revision_handoff"] == handoff and not notice["review_started"]
    assert not parent.hook_state.get("_dispatched_any_child")
    assert offer_revision_before_review(parent, args)["review_started"] is False
    # The exact current version says nothing about whether the author should wait.
    args.update(review_timing="current_subject", review_subject=handoff["manuscript"])
    again = asyncio.run(_run_node_tool(parent, "_reviewer", node_inputs=args))
    assert again["manuscript_revision_handoff"]["author_run_id"] == author.run_id
    prior_reviewer = State.new("_reviewer", parent.root.parent, project_id=author.project_id,
                               session_id=parent.session_id, project_worktree=author.project_worktree)
    prior_reviewer.parent_run_id = parent.run_id
    prior_reviewer.append_transcript("run_start", node_type="_reviewer", parent_run_id=parent.run_id)
    prior_reviewer.append_transcript("run_end", status="incomplete")
    continued = asyncio.run(_run_node_tool(parent, "_reviewer", node_inputs=args,
                                           resume_run_id=prior_reviewer.run_id))
    assert continued["manuscript_revision_handoff"] == handoff and not continued["review_started"]


@pytest.mark.parametrize("sequence,read_only,author_waits", [
    ("review_only", False, False), ("before_revision", False, True), (None, True, False),
])
def test_intentional_review_now_proceeds_without_attaching_answer(study, sequence, read_only, author_waits):
    parent, author, _, paper, _, _ = study
    inputs = {"artifact_id": paper, "task": "Blind review first.", "review_timing": "current_subject",
              "review_waiting_author": "invented", "review_waiting_dispatch_id": "invented"}
    if sequence:
        inputs["review_sequence"] = sequence
    with patch("core.executor.execute_node", side_effect=ValueError("Review now")) as actual:
        with pytest.raises(ValueError, match="Review now"):
            asyncio.run(_run_node_tool(parent, "_reviewer", node_inputs=inputs, read_only=read_only))
    assert actual.call_count == 1 and "last_pending_manuscript_revision_offer" not in parent.hook_state
    child = actual.call_args.kwargs
    sent = child["node_inputs"]
    assert "Secret" not in str(sent) and "assessment_sources" not in sent
    assert sent.get("review_waiting_author") == (author.run_id if author_waits else None)
    assert sent.get("review_waiting_dispatch_id") == (child["parent_dispatch_id"] if author_waits else None)
    if author_waits:
        assert sent["review_subject"] == manuscript_revision_handoff(parent)["manuscript"]


def test_public_stage_returns_to_exact_author_through_parent_tool_result(study):
    from core.bootstrap import bootstrap
    from core.harness import NodeHarness
    from core.loop_hooks import HookContext, get_loop_hook, run_on_turn_end
    from core.tool_registry import execute
    from shared.tools.run_node import _finish_child
    parent, author, _, paper, _, _ = study
    bootstrap()
    pin = manuscript_revision_handoff(parent)["manuscript"]
    inputs = {"artifact_id":paper, "review_subject":pin, "review_sequence":"before_revision",
              "review_waiting_author":author.run_id,"review_waiting_dispatch_id":"real-dispatch"}
    reviewer = State.new("_reviewer", parent.root.parent, session_id=parent.session_id,
                         project_id=parent.project_id, project_worktree=parent.project_worktree)
    reviewer.parent_run_id, reviewer.parent_dispatch_id = parent.run_id, "real-dispatch"
    reviewer.hook_state["node_inputs"] = inputs
    result = asyncio.run(execute("record_manuscript_finding", reviewer, key="control", text="The treatments are confounded.",
                                 ready_for_author=True, unchecked_scope="The supplemental images have not been examined."))
    ctx=HookContext(NodeHarness(node_type="_reviewer"),reviewer,[],4,[{"name":"record_manuscript_finding","result":result}])
    asyncio.run(run_on_turn_end([get_loop_hook("reviewer_critique_lands")],ctx))
    outcome=reviewer.hook_state["node_task_outcome"]
    assert outcome["reported_by"] == "reviewer_before_revision"
    summary={"status":"incomplete","run_id":reviewer.run_id,"node_task_outcome":outcome,"artifacts":[]}
    returned=_finish_child(parent,"_reviewer",inputs,summary,ctx.harness,None,
                          dispatch_id="real-dispatch")
    stage=returned["review_stage_handoff"]
    assert returned["review_status"] == "scoped_finding_returned"
    assert stage["author_dispatch"]["resume_run_id"] == author.run_id
    assert not stage["complete_review"] and "supplemental images" in stage["unchecked_scope"]
    assert stage["subject"]["content_hash"] == pin["content_hash"]
    assert stage["finding"]["text"] in stage["author_dispatch"]["task"]
    assert stage["author_dispatch"]["node_inputs"]["review_stage_finding"]["finding"] == stage["finding"]
    from shared.lib.scientific_assessments import returned_review_stage
    assert returned_review_stage(parent,inputs,reviewer.run_id,"a-different-dispatch") is None
    author.save_artifact("manuscript","p","Updated scientific paper.")
    assert returned_review_stage(parent,inputs,reviewer.run_id,"real-dispatch") is None


def test_deposited_scientific_input_or_another_requested_version_does_not_requeue_author(study):
    parent, author, _, paper, _, _ = study
    handoff = manuscript_revision_handoff(parent)
    another = {**handoff["manuscript"], "version": 8}
    assert offer_revision_before_review(parent, {"artifact_id": paper, "review_subject": another}) is None
    author.save_artifact("manuscript", "p", "Rebuttal with an independent control.",
                         metadata={"scientific_assessments": handoff["assessment_sources"]})
    assert manuscript_revision_handoff(parent)["assessment_sources"] == handoff["assessment_sources"]
    parent.hook_state["dispatched_scientific_revision"] = handoff["assignment"]
    assert manuscript_revision_handoff(parent) is None
    parent.submission_id = "new-explicit-request"
    assert manuscript_revision_handoff(parent)["author_run_id"] == author.run_id


def test_scope_ambiguity_and_project_escalation_are_not_author_work(study):
    parent, author, analysis, paper, report, meta = study
    record_intake(parent.project_root, "Read about something else.", session_id="study")
    assert manuscript_revision_handoff(parent) is None
    def reference():
        rec = analysis.read_artifact(report)
        return {"artifact_id": report, "version": rec["version"], "content_hash": rec["content_hash"]}

    assert manuscript_revision_handoff(parent, returned_assessment=reference()) is None
    meta["manuscript_artifact_id"] = paper
    analysis.save_artifact("analysis_report", "control", "Bound to paper.", metadata=meta)
    selected = reference()
    assert manuscript_revision_handoff(parent, returned_assessment=selected)["assessment_sources"][0]["version"] == 2
    assert manuscript_revision_handoff(parent, returned_assessment={**selected, "content_hash": "wrong"}) is None
    analysis.save_artifact("analysis_report", "control", "Redesign the study.", metadata={**meta, "project_replan": {"reason": "Change experiment."}})
    assert manuscript_revision_handoff(parent, returned_assessment=reference()) is None
    assert manuscript_revision_handoff(parent, returned_assessment=selected)["assessment_sources"] == [selected]
    record_intake(parent.project_root, f"Use {report}@1 with {author.run_id}.", session_id="study")
    author.save_artifact("manuscript", "second_paper", "A separate article on another topic.")
    assert manuscript_revision_handoff(parent) is None


def test_followup_and_original_human_reference_survive_to_author_and_delivery(study):
    from nodes.writing.tools.w_deliver import _submit_manuscript
    from shared.lib.scientific_assessments import for_author_revision, named_analysis_reports

    parent, author, analysis, paper, report, meta = study
    author.project_root = parent.project_root
    analysis.save_artifact("analysis_report", "control", "The measured control now distinguishes the causes.",
                           metadata={**meta, "manuscript_artifact_id": paper})
    current = analysis.read_artifact(report)
    reference = {"artifact_id": report, "version": 2, "content_hash": current["content_hash"]}
    handoff = manuscript_revision_handoff(parent, returned_assessment=reference)["author_dispatch"]
    delta = {**handoff["node_inputs"], "task": handoff["task"]}
    author.hook_state["node_inputs"] = {"writing_revision_delta": delta}
    # A later deposit cannot change either version of the two independent selections.
    analysis.save_artifact("analysis_report", "control", "Unassigned v3.", metadata=meta)
    sources = for_author_revision(author)
    assert [(r["version"], r["assignment"]) for r in sources] == [
        (2, "coordinator_versioned_sibling_assessment"), (1, "session_user_named_sibling_assessment")]
    assert sources[0]["reasoning_excerpt"] == current["content"]
    assert [r["version"] for r in named_analysis_reports(author, delta)] == [2, 1]
    delivered = asyncio.run(_submit_manuscript(author, source_only=True))
    assert delivered["status"] == "success", delivered
    metadata = author.read_artifact(delivered["artifact"]["id"])["metadata"]
    assert [(r["artifact_id"], r["version"]) for r in metadata["scientific_assessments"]] == [(report, 2), (report, 1)]

    broken = {**delta, "scientific_assessment_refs": [{**reference, "content_hash": "invalid"}]}
    assert [r["version"] for r in named_analysis_reports(author, broken)] == [1]
    assert [r["version"] for r in named_analysis_reports(author, {"task": f"Use {report}@2."})] == [1]

    from shared.lib.scientific_assessments import record_author_revision_dispatch
    record_author_revision_dispatch(parent, author.run_id, delta, "dispatch-controlled-comparison")
    receipt = parent.hook_state["dispatched_scientific_revision"]
    assert [r["version"] for r in receipt["sources"]] == [2, 1]
    assert manuscript_revision_handoff(parent) is None
    assert manuscript_revision_handoff(parent, returned_assessment=reference) is None
    parent.submission_id = "another-submission"
    record_intake(parent.project_root, f"Compare {report}@1 and {report}@2 with {author.run_id}.", session_id="study")
    assert [r["version"] for r in named_analysis_reports(author, {"task": "Read both."})] == [1, 2]
    assert manuscript_revision_handoff(parent) is None


def test_consultation_phase_recovers_only_its_returned_opinion(study):
    from nodes.writing.scientific_consultation import _returned_assessment

    parent, author, sibling, _, _, meta = study
    analysis = State.new("analysis", parent.root.parent, session_id=author.session_id,
                         project_id=author.project_id, project_worktree=author.project_worktree)
    analysis.parent_run_id = author.run_id
    analysis.append_transcript("run_start", node_type="analysis", parent_run_id=author.run_id)
    owned = {**meta, "parent_run_id": author.run_id}
    report = analysis.save_artifact("analysis_report", "consult", "Initial judgment.", metadata=owned)["id"]
    first = analysis.read_artifact(report)
    ref = {"artifact_id": report, "version": 1, "content_hash": first["content_hash"]}
    result = {"status": "success", "child_run_id": analysis.run_id, "returned_assessment": ref}
    analysis.save_artifact("analysis_report", "consult", "Subsequent opposite judgment.",
                           metadata={**owned, "disposition": "retain", "direction_choice": {"action": "continue"}})
    recovered = _returned_assessment(author, result, requested=True)
    assert recovered["assessment_record"]["version"] == 1
    (author.root / "writing_execution.json").write_text(json.dumps({"scientific_assessment": recovered}))
    from shared.lib.scientific_assessments import for_author_revision
    assert [(r["version"], r["reasoning_excerpt"]) for r in for_author_revision(author)] == [(1, "Initial judgment.")]
    assert recovered["assessment_record"]["reported_disposition"] == "revise" and "direction_choice" not in recovered
    assert _returned_assessment(author, {**result, "returned_assessment": {**ref, "content_hash": "changed"}},
                                requested=True)["status"] == "unavailable"
    assert _returned_assessment(author, {**result, "child_run_id": sibling.run_id}, requested=True)["status"] == "unavailable"
    assert _returned_assessment(author, {"status": "success", "child_run_id": analysis.run_id}, requested=True)["status"] == "unavailable"


@pytest.mark.asyncio
async def test_finding_is_scoped_to_a_delivered_message_and_its_exact_report_version(study):
    from core.context_engine import render_node_inputs
    from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
    parent, author, analysis, paper, report, _ = study
    analysis.hook_state["delivered_research_messages"] = {"current": {
        "dispatch_id": analysis.parent_dispatch_id, "text": "How much remains after removing the trend?"}, "old": "previous"}
    analysis.hook_state["node_inputs"] = {"research_question": "Does memory improve the trend baseline?"}
    async def save(message):
        return await _report_scientific_assessment(analysis, "Held-out scores are 0.820 and 0.824.",
            finding="Memory adds 0.004 on this comparison.", responds_to_message_id=message,
            artifact_ids=[paper], manuscript_implications=["Revisit the abstract and Figure 3."])
    first = await save("old")
    assert "responds_to_message_id" not in analysis.read_artifact(first["id"])["metadata"]
    updated = await save("current")
    assert (await save("current"))["version"] == updated["version"]
    record = analysis.read_artifact(updated["id"])
    pin = {"artifact_id": updated["id"], "version": updated["version"], "content_hash": record["content_hash"]}
    assert record["metadata"]["responds_to_message_id"] == "current"
    assert "reassesses_project_replan" not in record["metadata"]
    from nodes.analysis.tools.scientific_assessment import current_assessment_record
    assert current_assessment_record(analysis)["version"] == updated["version"]
    from core.agent_loop import LoopResult
    from core.executor import _prepare_final_summary
    from core.loader import load_harness
    from shared.tools.run_node import _finish_child
    harness = load_harness("analysis")
    summary = await _prepare_final_summary(analysis, harness, LoopResult("Audit receipt", 1),
                                           depth=1, sub_run_id=analysis.run_id)
    returned = _finish_child(parent, "analysis", {}, summary, harness, None, dispatch_id=analysis.parent_dispatch_id)
    assert returned["returned_assessment"]["responds_to_message_id"] == "current"
    assert returned["final_text_preview"] == record["metadata"]["finding"]
    from shared.lib.scientific_assessments import pin_selected_assessments
    args = pin_selected_assessments(parent, [updated["id"]], {})
    assert args == {"scientific_assessment_refs": [pin]}
    older = {"writing_revision_delta": {"scientific_assessment_refs": [{**pin, "version": 1}]}}
    assert pin_selected_assessments(parent, [updated["id"]], older) == older
    assert "Memory adds 0.004" in render_node_inputs(args, state=author)
    reviewer = State.new("_reviewer", parent.root.parent, project_id=author.project_id, session_id="study",
                         project_worktree=author.project_worktree)
    independent = render_node_inputs(args, state=reviewer)
    assert record["metadata"]["user_question"] in independent
    assert paper in independent and "Memory adds 0.004" not in independent
    assert "无法核实" in render_node_inputs({"scientific_assessment_refs": [{**pin, "version": 33}]}, state=author)


@pytest.mark.asyncio
async def test_short_finding_links_existing_report_without_copying_it(study):
    from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
    _, _, analysis, *_ = study
    path = analysis.project_worktree / "plan" / "comparison.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("Detailed comparison and its scope.")
    result = await _report_scientific_assessment(analysis, finding="The paired difference remains unresolved.",
                                                 evidence_paths=[str(path)], provisional=True)
    rec = analysis.read_artifact(result["id"])
    assert rec["content"].endswith(rec["metadata"]["finding"])
    assert path.read_text() not in rec["content"]
    assert rec["metadata"]["evidence_observations"][0]["status"] == "available"
    assert (await _report_scientific_assessment(analysis))["status"] == "error"
