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
                }}, call_id=f"opinion-{len(reviewers)}-{step}")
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
                if stage == "final_repair":
                    editorial = [m.content for m in messages
                                 if (m.context_slot or "").startswith("writing-article-edit:final_repair:")]
                    assert len(editorial) == 1 and "Every count changed." in editorial[0]
                    assert "inference_checks" in editorial[0]
                sections.append(stage)
                path = manuscript_dir(state) / "sections" / "results.tex"
                passage = "The final fixture count is four." if stage == "final_repair" else "Every count changed."
                return response("write_file", {"path": str(path), "content": passage}, call_id=stage)
            if stage == "author_revision":
                views = [m.content for m in messages if m.context_slot == "writing_current_context"]
                assert len(views) == 1 and "Live manuscript comparisons" in views[0]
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


@pytest.mark.asyncio
@pytest.mark.parametrize("layout_change", ["none", "pagination", "pagination_full", "science", "science_with_objection"])
async def test_stable_revised_argument_is_independently_read_before_any_serial_page_work(tmp_path, monkeypatch, layout_change):
    from core.review_revision import native_critique
    parent, inputs, _ = parent_and_inputs(tmp_path)
    if layout_change == "pagination_full":
        inputs["writing_work"]["final_review_scope"] = "full"
    reviewers, visuals, edits = [], [], set()
    submissions = Counter()

    class Provider:
        model = "fixture-provider-review-order"

        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type == "_reviewer":
                # The initial assessment and the final review share one reviewer run.
                submissions[state.run_id] += 1
                if submissions[state.run_id] == 1:
                    reviewers.append(state.run_id)
                else:
                    assert submissions[state.run_id] == 2
                    last = next(m for m in reversed(messages) if m.role == "tool")
                    assert json.loads(last.content)["phase"] == "independent_assessment_saved"
                new_objection = layout_change == "science_with_objection" and len(reviewers) == 3
                return response("submit_scientific_review", {"review": {
                    "summary": "Fixture independent opinion of the supplied argument; pixels unchecked.",
                    "concerns": [{"severity": "major", "title": "Reversed effect",
                                  "description": "The edited sign conflicts with the measured count."}] if new_objection else [],
                    "recommended_action": {"action": "redirect_upstream", "target_node": "analysis",
                                           "feedback_to_next_run": "Does the measured count support the edited sign?"}
                    if new_objection else {"action": "proceed"},
                    "unverified_checks": ["No pixel inspection."]}}, call_id=f"review-{len(reviewers)}-{submissions[state.run_id]}")
            if state.node_type == "analysis":
                if not state.list_artifacts("analysis_report", own_only=True):
                    return response("report_scientific_assessment", {"assessment": "The count provides no sign.",
                        "disposition": "revise", "basis": "existing_evidence"}, call_id="layout-assessment")
                return response(text="Assessment recorded.")
            stage = json.loads((state.root / "writing_execution.json").read_text())["stage"]
            path = manuscript_dir(state) / "sections/results.tex"
            if stage == "author_revision" and stage not in edits:
                edits.add(stage)
                return response("write_file", {"path": str(path), "content": "Stable revised count of four.\n"},
                                call_id="revised-count")
            if stage == "final_repair" and stage not in edits:
                edits.add(stage)
                return response("write_file", {"path": str(path), "content": "Count four; sign is unknown.\n"},
                                call_id="actual-layout-science-repair")
            if stage == "layout_revision" and stage not in edits and layout_change != "none":
                edits.add(stage)
                text = path.read_text() + (r"\newpage" if layout_change.startswith("pagination") else "The effect reverses.") + "\n"
                return response("write_file", {"path": str(path), "content": text}, call_id="layout-change")
            return response(text="Actual fixture work saved.")

    async def serial_visual(state, *, phase_key):
        # Inspect the saved independent result at the moment a potentially slow visual begins.
        work = json.loads((state.root / "writing_execution.json").read_text())
        opinion = work["final_scientific_read"]
        _, native = native_critique(state, opinion["critique_artifact_id"])
        assert native["review_subject"]["artifact_id"] == opinion["subject_artifact_id"]
        visuals.append((phase_key, opinion["reviewer_run_id"]))
        return {"status": "unavailable", "visual_status": "unverified", "pages_observed": [],
                "pages_unobserved": [1, 2], "error": "Fixture page service unavailable"}

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: Provider())
    monkeypatch.setattr("nodes.writing.visual_work.inspect_final_document", serial_visual)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    work = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    if layout_change == "science_with_objection":
        assert work["final_assessment"]["child_run_id"] and "final_repair" in edits
    assert len(set(reviewers)) == {"science": 3, "science_with_objection": 4, "pagination_full": 3}.get(layout_change, 2)
    assert visuals == [("final_document:0", reviewers[1]), ("final_document_after_layout:0", reviewers[-1])]
    assert work["final_visual_after_layout"]["pages_unobserved"] == [1, 2]
    assert work["layout_scientific_scope"]["needs_read"] == (layout_change.startswith("science") or layout_change == "pagination_full")
    if layout_change == "pagination":
        assert work["delivery"]["review_summary"]["binding"] == "unverified"
        historical = work["delivery"]["review_summary"]["earlier_scientific_opinion"]
        assert historical["review_subject"]["artifact_id"] == work["final_scientific_read"]["subject_artifact_id"]
        assert work["layout_scientific_scope"]["reason"] == "only standalone pagination commands changed"
        assert work["layout_scientific_scope"]["reviewed_source_revision"] != work["layout_scientific_scope"]["current_source_revision"]


def test_same_sources_with_different_printed_scientific_text_need_another_read(tmp_path, monkeypatch):
    import asyncio
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_author_delivery import _rendered, _native_reviewer
    from nodes.writing.tools import w_deliver, w_referee
    from nodes.writing.tools.w_common import paper_dir, write_json
    from nodes.writing.tools.w_visual_science_scope import layout_review_scope

    author = _bound_author(tmp_path)
    _rendered(author)
    _native_reviewer(author, monkeypatch, visual=False)
    review = asyncio.run(w_referee._referee_review(author))
    assert review["status"] == "success", review
    assert not layout_review_scope(author, review, exact=True)["needs_read"]
    paper = paper_dir(author)

    pdf = paper / "manuscript.pdf"
    pdf.write_bytes(b"%PDF-1.4 changed fixture render")
    write_json(author, paper / "render_report.json", {"status":"success", "pdf_path":str(pdf), "pages":1,
                                                     **w_deliver.capture_render_binding(author, pdf)})
    assert not layout_review_scope(author, review)["needs_read"]
    assert layout_review_scope(author, review, exact=True)["needs_read"]
    (paper / "pages.txt").write_text("Different computed count for the same sources.")
    write_json(author, paper / "render_report.json", {"status":"success", "pdf_path":str(pdf), "pages":1,
                                                     **w_deliver.capture_render_binding(author, pdf)})
    scope = layout_review_scope(author, review)
    assert scope["needs_read"] and scope["reason"] == "printed content changed across layout revisions"
    assert scope["reviewed_source_revision"] == scope["current_source_revision"]
