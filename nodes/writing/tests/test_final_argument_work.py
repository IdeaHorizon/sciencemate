"""Exercise changed and unchanged final subjects through the normal owner loop."""
import json
from collections import Counter

import pytest

from core.cancellation import current_state
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from nodes.writing.tools.w_common import manuscript_dir
from shared.tools.run_node import _run_node_tool


def test_request_identity_tracks_changed_source_and_evidence_even_with_the_same_words(tmp_path):
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.work_owner import revision_action_stamp
    state = _bound_author(tmp_path)
    source = manuscript_dir(state) / "sections/results.tex"
    material = state.project_worktree / "sources" / "counts.csv"
    material.parent.mkdir(exist_ok=True)
    material.write_text("count\n4\n")
    state.hook_state["writing_evidence_paths"] = [str(material)]
    delta = {"task": "Verify the count and update the paper."}
    first = revision_action_stamp(state, delta)
    assert first and revision_action_stamp(state, delta) == first
    source.write_text(source.read_text() + "\nA changed inference.\n")
    second = revision_action_stamp(state, delta)
    assert second and second != first
    material.write_text("count\n5\n")
    third = revision_action_stamp(state, delta)
    assert third and third != second


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_analysis", [False, True])
async def test_new_objection_after_revision_gets_author_repair_and_only_requested_analysis(tmp_path, monkeypatch, needs_analysis):
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    counts = Counter()
    reviewers = []
    sections = []

    class Provider:
        model = "scientific-workflow-regression"

        async def chat(self, messages, **kwargs):
            state = current_state()
            counts[state.run_id] += 1
            step = counts[state.run_id]
            if state.node_type == "_reviewer":
                if step == 1:
                    reviewers.append(state.run_id)
                    return response("read_argument_context", {}, call_id=f"read-{len(reviewers)}")
                objection = len(reviewers) == 2
                return response("submit_scientific_review", {"review": {
                    "verdict": "major_concerns" if objection else "approve",
                    "summary": "The final paragraph needs the actual evidence." if objection else "Fixture opinion.",
                    "recommended_action": ({"action": "redirect_upstream", "target_node": "analysis",
                        "feedback_to_next_run": "Recompute the count under the eligibility rule."}
                        if needs_analysis and objection else {"action": "revise" if objection else "proceed"}),
                    "concerns": [{"title": "Check final inference", "severity": "major",
                                  "description": "Read the actual count before changing the final paragraph."}] if objection else []
                }}, call_id=f"opinion-{len(reviewers)}")
            if state.node_type == "analysis":
                if step == 1:
                    return response("report_scientific_assessment", {
                        "assessment": "The fixture records four.", "disposition": "revise", "basis": "existing_evidence",
                        "evidence_paths": [str(evidence)], "manuscript_implications": ["Use the actual count."]},
                        call_id="assess-count")
                return response(text="Existing evidence was sufficient.")
            work = json.loads((state.root / "writing_execution.json").read_text())
            stage = work["stage"]
            if stage in {"author_revision", "final_repair"} and stage not in sections:
                sections.append(stage)
                path = manuscript_dir(state) / "sections" / "results.tex"
                passage = "The final fixture count is four." if stage == "final_repair" else "The count changed."
                return response("write_file", {"path": str(path), "content": passage}, call_id=stage)
            return response(text="Finished the requested work.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Provider())
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    work = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    assert sections == ["author_revision", "final_repair"]
    assert len(set(reviewers)) == 3
    assert work["stage"] == "done" and work["final_scientific_read"]["reviewer_run_id"] == reviewers[-1]
    assert work["scientific_read"]["review_incomplete"]
    assert work["final_scientific_read"]["review_request"]["kind"] == "full"
    assert work["final_scientific_read"]["review_request"]["revision_delta"]["compilation_inputs"]
    if needs_analysis:
        assert work["final_assessment"]["child_run_id"] in counts
    else:
        assert "final_assessment" not in work
    assert work["delivery"]["review_summary"]["reviewer_run_id"] == reviewers[-1]
    from nodes.writing.work_owner import author_for_review
    final = work["final_scientific_read"]
    assert author_for_review(parent, {"critique_id": final["critique_artifact_id"]}) == result["child_run_id"]
