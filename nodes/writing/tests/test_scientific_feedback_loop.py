"""Normal nested Core calls and recovery, with a scripted provider, not science QA."""
import json
from collections import defaultdict
from types import ModuleType
import sys

import pytest

from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response


class FeedbackScript:
    model = "scripted-feedback-lifecycle-only"

    def __init__(self, evidence, *, supplement, pause, host_consultation=False):
        self.evidence, self.supplement, self.pause = evidence, supplement, pause
        self.host_consultation = host_consultation
        self.steps, self.ids = defaultdict(int), defaultdict(set)
        self.paused = False
        self.assessment_id = None

    async def chat(self, messages, **kwargs):
        from core.cancellation import current_state
        state = current_state()
        kind = state.node_type
        self.ids[kind].add(state.run_id)
        if self.pause and kind == "experiment" and not self.paused:
            self.paused = True
            return response("request_human_input", {"question": "Lifecycle fixture: continue the same scoped computation?"}, call_id="supplement-pause")
        self.steps[state.run_id] += 1
        n = self.steps[state.run_id]
        last = next((m for m in reversed(messages) if m.role == "tool"), None)
        if last:
            data = json.loads(last.content)
            assert data.get("status") not in {"error", "unknown"}, (kind, last.name, data)
        if kind == "writing":
            if n == 1:
                if self.host_consultation:
                    return response(text="Actual existing whole-paper fixture draft; proceed to its independent scientific read.")
                return response("consult_scientific_evidence", {
                    "question": "Assess the actual calculation and give manuscript implications; supplemental computation is permitted if needed.",
                    "evidence_path": str(self.evidence)}, call_id="author-consults-analysis")
            if n == 2:
                self.assessment_id = next(x["id"] for x in state.list_artifacts("analysis_report")
                    if x.get("name", "").startswith("scientific_assessment_"))
                return response("read_artifact", {"artifact_id": self.assessment_id}, call_id="author-reads-assessment")
            if n == 3:
                assert "The existing result is 4" in last.content
                from shared.lib.scientific_assessments import for_caller
                feedback = for_caller(state)
                assert feedback and feedback[0]["artifact_id"] == self.assessment_id
                assert not feedback[0]["scientific_approval_implied"]
                return response("write_file", {"path": "manuscript/sections/abstract.tex",
                    "content": "The existing result is 4; this fixture is not research evidence.\n"}, call_id="author-updates-abstract")
            if n == 4:
                return response("write_file", {"path": "manuscript/sections/results.tex",
                    "content": "The existing result is 4; Analysis reconsidered the actual evidence.\n"}, call_id="author-updates-results")
            return response(text="Updated the complete manuscript using the actual Analysis answer; scientific fixture limitations remain.")
        if kind == "analysis":
            if n == 1:
                return response("read_file", {"path": str(self.evidence)}, call_id="analysis-reads-existing")
            if n == 2 and self.supplement:
                return response("run_node", {"node_type": "experiment", "node_inputs": {
                    "task": "Lifecycle fixture only: compute 2+2 in the actual process; no scientific measurement claim.",
                    "write_path": str(state.project_worktree / "experiments/feedback-fixture.txt")}}, call_id="analysis-orders-supplement")
            if n == 2:
                return response("execute_python", {"code": "print(2+2)"}, call_id="analysis-recomputes-existing")
            if n == 3 and self.supplement:
                return response("read_file", {"path": str(state.project_worktree / "experiments/feedback-fixture.txt")}, call_id="analysis-reads-new-result")
            if n == 3 + int(self.supplement):
                assert "4" in last.content
                return response("report_scientific_assessment", {
                    "assessment": "The existing result is 4. The actual computation is consistent; this lifecycle fixture cannot establish any research conclusion.",
                    "disposition": "revise" if self.supplement else "retain", "basis": "supplemented_evidence" if self.supplement else "existing_evidence",
                    "manuscript_implications": ["Update abstract and results with the actual result and its limits."],
                    "evidence_paths": [str(self.evidence)] + ([str(state.project_worktree / "experiments/feedback-fixture.txt")] if self.supplement else [])}, call_id="analysis-reassesses-evidence")
            return response(text="Scientific assessment saved after reading actual results; no automatic approval.")
        if kind == "experiment":
            if n == 1:
                target = state.project_worktree / "experiments/feedback-fixture.txt"
                return response("safe_execute_python", {"code": f"from pathlib import Path\nPath({str(target)!r}).write_text(str(2+2))\nprint(2+2)"}, call_id="actual-supplement-process")
            return response(text="Actual fixture computation finished; Analysis must interpret it.")
        assert kind == "_reviewer"
        if n == 1:
            return response("read_argument_context", {}, call_id="native-whole-paper-read")
        if n == 2:
            concerns = [{"severity": "major", "title": "An actual calculation needs adjudication", "description": "Read the existing calculation and decide whether additional work is needed."}] if self.host_consultation and len(self.ids[kind]) == 1 else []
            return response("submit_scientific_review", {"review": {"summary": "Actual lifecycle fixture assessment; no scientific approval.",
                "recommended_action": ({"action": "redirect_upstream", "target_node": "analysis",
                    "feedback_to_next_run": "Check the disputed result against the original calculation."}
                    if concerns else {"action": "proceed"}),
                "verdict": "major_concerns" if self.host_consultation else "approve", "concerns": concerns}}, call_id="native-science-report")
        return response(text="Native fixture assessment saved.")


@pytest.mark.asyncio
@pytest.mark.parametrize("supplement,pause", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("host_consultation", [False, True])
async def test_same_analysis_and_writer_resume_actual_nested_results(tmp_path, monkeypatch, supplement, pause, host_consultation):
    from shared.tools.run_node import _run_node_tool
    from core.pause import clear_all
    from core.pause_driver import drive_pause_chain
    from core.executor import finalize_run
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = FeedbackScript(evidence, supplement=supplement, pause=pause, host_consultation=host_consultation)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    visual = ModuleType("nodes.writing.visual_work")
    async def no_pdf(state, *, phase_key):
        return {"status": "unavailable", "visual_status": "unverified", "pages_observed": [], "error": "No PDF in this lifecycle fixture"}
    visual.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    clear_all()
    try:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        writer_id = result["child_run_id"]
        if pause:
            assert result["status"] == "pause", result
            # Recover through the saved ordinary provider exchanges after process loss.
            clear_all()
            restored = await _run_node_tool(parent, node_type="writing", resume_run_id=writer_id, node_inputs=inputs)
            assert restored["status"] == "pause" and restored["child_run_id"] == writer_id
            async def answer():
                return "Continue the same allowed fixture computation"
            await drive_pause_chain(ask_fn=lambda event: answer(), finalize_fn=finalize_run)
        else:
            assert result["status"] == "success", result
        assert script.ids["writing"] == {writer_id}
        assert len(script.ids["analysis"]) == 1
        assert len(script.ids["experiment"]) == int(supplement)
        # Author-initiated analysis and editing precede the first review.
        # Host consultation edits the paper after that read, creating a second subject.
        assert len(script.ids["_reviewer"]) == 1 + int(host_consultation)
        analysis_id = next(iter(script.ids["analysis"]))
        original = json.loads((parent.root.parent / analysis_id / "first_turn_node_inputs.json").read_text())
        assert original["input_source"] == {"kind": "node_delegation", "parent_run_id": writer_id}
        work = json.loads((parent.root.parent / writer_id / "writing_execution.json").read_text())
        assert work["stage"] == "done" and work["delivery"]["delivery_format"] == "source_only"
        receipt = json.loads((parent.project_worktree / "paper/delivery_report.json").read_text())
        delivery = parent.read_artifact(receipt["artifact_id"])["metadata"]
        assert delivery["scientific_assessments"][0]["artifact_id"] == script.assessment_id
        assert delivery["scientific_assessments"][0]["reported_disposition"] == ("revise" if supplement else "retain")
        assert not delivery["scientific_assessment_approval_implied"]
        # The reviewer receives the actual Analysis inputs even when only its
        # report, rather than each underlying file, was opened by the writer.
        from nodes.writing.tools.w_deliver import review_evidence_manifest, file_sha
        from core.state import State
        writer = State.reopen("writing", parent.root.parent, writer_id, project_id=parent.project_id,
                              session_id=parent.session_id, project_worktree=parent.project_worktree)
        reviewed = [parent.read_artifact(row["id"])["metadata"] for row in parent.list_artifacts("manuscript")]
        manifest = next(m["evidence_manifest"] for m in reviewed if m.get("snapshot_for_run_id") == writer_id
                        and m["evidence_manifest"].get("analysis_file_sources"))
        path = evidence.relative_to(parent.project_worktree).as_posix()
        observed = manifest["analysis_file_sources"][path]
        assert observed == [{"assessment_id": script.assessment_id, "analysis_run_id": analysis_id,
                             "version": 1, "sha256_at_analysis": file_sha(evidence),
                             "declared_basis": "supplemented_evidence" if supplement else "existing_evidence"}]
        assert review_evidence_manifest(writer, baseline=manifest)["revision"] == manifest["revision"]
        evidence.write_text("Changed fixture input after the consultation")
        rechecked = review_evidence_manifest(writer, baseline=manifest)
        assert rechecked["revision"] != manifest["revision"]
        assert rechecked["analysis_file_sources"][path] == observed
        assert next(f["sha256"] for f in rechecked["files"] if f["path"] == path) != observed[0]["sha256_at_analysis"]
        for name in ("abstract", "results"):
            assert "The existing result is 4" in (parent.project_worktree / f"paper/manuscript/sections/{name}.tex").read_text()
    finally:
        clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("returns_answer", [True, False])
async def test_host_consultation_recovers_an_unreturned_answer_once(tmp_path, monkeypatch, returns_answer):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    from nodes.writing.tests.test_complete_work_owner_loop import WorkScript
    from nodes.writing.agent_loop import _assessment_view
    parent, inputs, evidence = parent_and_inputs(tmp_path)

    class PrematureFinish(WorkScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type != "analysis":
                result = await super().chat(messages, **kwargs)
                if state.node_type == "_reviewer":
                    for entry in result.tool_calls or []:
                        call = entry["function"]
                        if call["name"] != "submit_scientific_review":
                            continue
                        args = json.loads(call["arguments"])
                        args["review"]["recommended_action"] = {
                            "action": "redirect_upstream",
                            "target_node": "analysis",
                            "feedback_to_next_run": "What decision rule does the source establish?",
                        }
                        call["arguments"] = json.dumps(args)
                return result
            self.analysis_calls.append(state.run_id)
            n = len(self.analysis_calls)
            if n == 1:
                return response("read_file", {"path": str(evidence)}, call_id="check-once")
            if n == 2:
                return response(text="I will now write the adjudication.")
            if n == 3:
                assert any("Writing requested the actual adjudication" in (m.content or "") for m in messages)
                if returns_answer:
                    return response("report_scientific_assessment", {
                        "assessment": "The source supplies a measurement, with no original decision rule.",
                        "disposition": "unresolved", "evidence_paths": [str(evidence)]}, call_id="return-answer")
            return response(text="No further information.")

    script = PrematureFinish(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    assert len(set(script.analysis_calls)) == 1 and len(script.analysis_calls) == (4 if returns_answer else 3)
    state = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    answer = state["scientific_assessment"]
    view = _assessment_view({**answer, "long_legacy_payload": "x" * 6000})
    if returns_answer:
        assert view["assessment_status"] == "recorded"
        assert view["assessment_record"]["reported_disposition"] == "unresolved"
    else:
        assert view["assessment_status"] == "no_recorded_assessment"
        assert view["status"] == "unavailable" and view["child_execution_status"] == "success"


@pytest.mark.asyncio
async def test_optional_labels_are_not_approval_and_cannot_forge_another_callers_answer(tmp_path):
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
    from shared.lib.scientific_assessments import for_caller
    from core.state import State
    author = _bound_author(tmp_path)
    analysis = State.new("analysis", author.root.parent, project_worktree=author.project_worktree)
    analysis.parent_run_id = author.run_id
    saved = await _report_scientific_assessment(analysis, "The criticism remains unresolved.",
        disposition="looks_green", evidence_paths=["absent-original-data.csv"])
    record = analysis.read_artifact(saved["id"])
    assert record["metadata"]["disposition"] is None
    assert record["metadata"]["unverified_optional_observations"]["disposition"] == "looks_green"
    assert record["metadata"]["evidence_observations"][0]["status"] == "unverified"
    assert not saved["scientific_approval_implied"]
    assert for_caller(author) == [], "Claiming a parent in metadata does not create an actual child dispatch"


@pytest.mark.asyncio
async def test_analysis_python_cannot_rewrite_original_evidence(tmp_path):
    from nodes.writing.tests.test_project_native_review import _bound_author
    from core.state import State
    from shared.tools.library.python_exec import _execute_python
    from core.project_workspace import working_directory
    author = _bound_author(tmp_path)
    evidence = author.project_worktree / "sources/original.txt"
    evidence.write_text("Preserve these original bytes")
    analysis = State.new("analysis", author.root.parent, project_worktree=author.project_worktree)
    working_directory(analysis)
    result = await _execute_python(analysis, code=f"from pathlib import Path\nPath({str(evidence)!r}).write_text('forged')")
    assert result["returncode"] != 0, result
    assert evidence.read_text() == "Preserve these original bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("host_consultation,limit_scope", [(True, False), (True, True), (False, False)])
async def test_project_replan_yields_to_parent_and_only_resumes_on_its_own_decision(tmp_path, monkeypatch, host_consultation, limit_scope):
    from core.cancellation import current_state
    from core.obligations import _collect_appeals
    from core.run_history import load_runs
    from shared.tools.run_node import _run_node_tool

    parent, inputs, evidence = parent_and_inputs(tmp_path)
    parent.hook_state["_callable_nodes"] = ["writing", "analysis"]
    proposal = {"reason": "The control mixes two different measurement regimes.",
                "acceptance": "Recalculate with matched controls and interpret the contrast."}

    class Replan(FeedbackScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            reply = await super().chat(messages, **kwargs)
            if (state.node_type == "analysis" and not (state.hook_state.get("node_inputs") or {}).get("project_replan_source")
                    and reply.tool_calls and reply.tool_calls[0]["function"]["name"] == "report_scientific_assessment"):
                call = reply.tool_calls[0]["function"]
                call["arguments"] = json.dumps({**json.loads(call["arguments"]), "project_replan": proposal})
            return reply

    script = Replan(evidence, supplement=False, pause=False, host_consultation=host_consultation)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    first = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    handoff = first["project_replan_handoff"]
    source = handoff["project_replan_source"]
    assert handoff["owner_run_id"] == first["child_run_id"] and handoff["reason"] == proposal["reason"]
    writer = first["child_run_id"]
    path = parent.root.parent / writer / "writing_execution.json"
    assert json.loads(path.read_text())["stage"] == "awaiting_project_decision"
    prior_reviewers = set(script.ids["_reviewer"])
    wrong = await _run_node_tool(parent, node_type="writing", resume_run_id=writer, node_inputs={
        "project_replan_decision": {"source": source, "reassessment_id": source["artifact_id"]}})
    assert wrong["project_replan_handoff"] == handoff
    assert script.ids["_reviewer"] == prior_reviewers
    if limit_scope:
        decision = {"source": source, "limit_reason": "Deliver a limited feasibility manuscript within this task."}
    else:
        answer = await _run_node_tool(parent, node_type="analysis", node_inputs={
            "task": "Check the actual matched evidence and reassess the old opinion.",
            "project_replan_source": source})
        assert answer["status"] == "success", answer
        rebound = next(row for row in parent.list_artifacts("analysis_report")
                       if row["id"] == "analysis_report__scientific_assessment_" + answer["child_run_id"])
        decision = {"source": source, "reassessment_id": rebound["id"]}
        appeals = _collect_appeals(parent, load_runs(parent.root.parent, project_id=parent.project_id))
        assert any(a.extra.get("scientific_source") == source for a in appeals), appeals
    result = await _run_node_tool(parent, node_type="writing", resume_run_id=writer,
                                 node_inputs={"project_replan_decision": decision})
    assert result.get("child_run_id") == writer and not result.get("project_replan_handoff"), result
    work = json.loads(path.read_text())
    assert work["stage"] == "done" and work["project_replan_decisions"][-1]["source"] == source
