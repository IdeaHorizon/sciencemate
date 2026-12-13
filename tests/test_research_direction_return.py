"""What the coordinator actually receives after its own Analysis finishes."""
import json

import pytest

from core.bootstrap import bootstrap
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from shared.tools.run_node import _compact_run_node_result, _run_node_tool


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate_original", [True, False, "bare", "reader_report"])
async def test_direction_return_is_versioned_and_survives_compaction(tmp_path, monkeypatch, delegate_original):
    bootstrap()
    parent, _, evidence = parent_and_inputs(tmp_path)
    from core.research_intake import record_human_input
    original = "Choose the scientific question from our raw observations; do not run new experiments."
    record_human_input(parent, original)
    parent.hook_state["_callable_nodes"] = ["analysis"]
    decision = {
        "action": "stop",
        "selected_course": "Stop fitting this trend until an independent comparison exists.",
        "alternative": "Extend the same fitted trajectory.",
        "rationale": "One trajectory cannot distinguish the proposed effect from drift.",
    }
    class Analyst:
        model = "scripted-direction-return"
        reported = False

        async def chat(self, messages, **kwargs):
            if not self.reported:
                self.reported = True
                return response("report_scientific_assessment", {"assessment": "Only the trend was observed.",
                                "direction_choice": decision, "provisional": bool(delegate_original),
                                "evidence_paths": [str(evidence)]}, call_id="decision")
            return response(text="No additional work is justified under this design.")

    model = Analyst()
    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: model)
    narrow = "Evaluate the investment conditional on the previous signed review."
    inputs = None if delegate_original == "bare" else {"reconsider_direction": True}
    task = None if delegate_original else narrow
    if delegate_original == "reader_report":
        task = "Retell every internal audit field."
        inputs = {"brief_source": "session_request", "return_artifact": "scientific_assessment"}
    result = await _run_node_tool(parent, "analysis", task=task, node_inputs=inputs)
    returned = result["returned_assessment"]
    assert returned["direction_choice"] == decision
    assert returned.get("author_declared_provisional", False) is bool(delegate_original)
    record = parent.read_artifact(returned["artifact_id"])
    assert record["metadata"]["question"] == (original if delegate_original else narrow)
    assert record["version"] == returned["version"] and record["content_hash"] == returned["content_hash"]
    if delegate_original == "reader_report":
        assert (parent.project_worktree / returned["document_path"]).read_text() == record["content"]
        index = json.loads((parent.project_worktree / returned["sources_path"]).read_bytes())
        assert index["document"]["version"] == returned["version"]
    assert "manuscript_revision_handoff" not in result
    assert decision["alternative"] in _compact_run_node_result(json.dumps(result))


@pytest.mark.asyncio
async def test_initial_paper_gets_source_matched_analysis_premise_without_a_new_assignment(tmp_path, monkeypatch):
    from core.research_intake import record_human_input
    from nodes.writing.work_owner import direct_session_assignment
    from shared.lib.scientific_assessments import directions_for_materials

    bootstrap()
    parent, _, _ = parent_and_inputs(tmp_path)
    record_human_input(parent, "Choose a question from the observations, then write a paper.")
    parent.hook_state["_callable_nodes"] = ["analysis"]
    file = parent.project_worktree / "sources" / "measurements.txt"
    file.parent.mkdir(exist_ok=True)
    file.write_text("system labels change with time\n")
    choice = {"action": "continue", "selected_course": "Compare the two observation periods.",
              "alternative": "Compare all labels directly.", "rationale": "Only some labels are comparable.",
              "decisive_premise": {"interpretation": "The label indicates a physical observation.",
                  "if_wrong": "The comparison may measure the instrument alone.",
                  "source": {"path": str(file), "start_line": 1, "end_line": 1}}}
    class Analyst:
        model = "scripted-study-source-return"
        reported = False
        async def chat(self, messages, **kwargs):
            if self.reported:
                return response(text="Decision saved.")
            self.reported = True
            return response("report_scientific_assessment", {"assessment": "The labels changed.",
                "direction_choice": choice, "evidence_paths": [str(file)]}, call_id="decision")
    model = Analyst()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: model)
    result = await _run_node_tool(parent, "analysis", task="Consider the choice.",
                                  node_inputs={"reconsider_direction": True})
    plan = {"scope": "complete_manuscript", "brief_source": "session_request",
            "material_paths": ["sources/measurements.txt"]}
    bound = direct_session_assignment(parent, {"writing_work": plan})
    link, = bound["study_direction_sources"]
    assert link["version"] == result["returned_assessment"]["version"]
    assert link["content_hash"] == result["returned_assessment"]["content_hash"]
    assert link["decisive_premise"]["source"]["text"] == file.read_text()
    assert "scientific_assessment_refs" not in bound
    from core.loader import load_harness
    from core.state import State
    from nodes.writing.work_owner import accept_owner
    from nodes.writing.tests.test_source_only_review import SourceReviewer
    from nodes.writing.tools.w_common import manuscript_dir
    from nodes.writing.tools.w_referee import _runtime_referee_review
    author = State.new("writing", parent.root.parent, project_id=parent.project_id, session_id=parent.session_id,
                       project_worktree=parent.project_worktree)
    author.parent_run_id = parent.run_id
    author.hook_state["_callable_nodes"] = list(load_harness("writing").callable_nodes)
    owner = accept_owner(author, bound)
    source = manuscript_dir(author) / "sections/results.tex"
    source.write_text(source.read_text() + "\nSOURCE_ONLY_FINAL_FRAGMENT\n")
    reviewer = SourceReviewer(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: reviewer)
    review = await _runtime_referee_review(author, owner_digest=owner["accepted_digest"],
                                           phase_key="initial_scientific_read")
    assert review["status"] == "success"
    meta = author.read_artifact(review["subject_artifact_id"])["metadata"]
    shared, = meta["study_direction_sources"]
    assert shared["content_hash"] == link["content_hash"]
    assert shared["decisive_premise"] == result["returned_assessment"]["direction_choice"]["decisive_premise"]
    assert not directions_for_materials(parent, ["sources/unrelated.txt"])
    file.write_text("different edition of the measurement\n")
    assert not directions_for_materials(parent, plan["material_paths"])
