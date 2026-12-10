"""Native author/reviewer lifecycles for a scientific assignment distinct from a signed minor review."""
import hashlib
import json
from pathlib import Path

import pytest

from core.state import State
from core.tool_registry import execute
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_complete_work_owner_loop import response
from nodes.writing.tools.w_common import manuscript_dir
from nodes.writing.tools.w_referee import _referee_review


class Reader:
    model = "scripted-review-lifecycle"

    def __init__(self):
        self.subject = None

    async def chat(self, messages, **kwargs):
        if self.subject is None:
            last = next((m for m in reversed(messages) if m.role == "tool" and m.name == "read_argument_context"), None)
            if last is None:
                return response("read_argument_context", {}, call_id="read-current-subject")
            record = json.loads(last.content)
            self.subject = record["subject"]
        return response("submit_scientific_review", {"review": {
            "summary": "Minor punctuation in the table caption.",
            "concerns": [{"severity": "minor", "title": "C1 punctuation", "description": "Correct the caption punctuation."}]}},
            call_id="deposit-native-review")


@pytest.fixture
def study(tmp_path):
    author = _bound_author(tmp_path)
    author.session_id = "assigned-judgment-session"
    parent = State.new("orchestrator", author.root.parent, session_id=author.session_id,
                       project_id=author.project_id, project_worktree=author.project_worktree)
    author.parent_run_id = parent.run_id
    author.append_transcript("run_start", node_type="writing", parent_run_id=parent.run_id)
    analysis = State.new("analysis", author.root.parent, session_id=author.session_id,
                         project_id=author.project_id, project_worktree=author.project_worktree)
    analysis.append_transcript("run_start", node_type="analysis", parent_run_id=parent.run_id)
    path = manuscript_dir(author) / "sections" / "results.tex"
    claim = "One detected specimen is compatible with two specimens being present."
    path.write_text(claim + "\nCaption reads: two specimens,\n")
    evidence = author.project_worktree / "sources" / "specimens.csv"
    evidence.write_text("specimen,detected\na,yes\nb,no\n")
    meta = {"record": "scientific_assessment", "session_id": author.session_id, "parent_run_id": parent.run_id,
            "disposition": "revise", "question": "Does the detector count identify the number present?",
            "manuscript_implications": ["Reconsider the inference from count to abundance."]}
    report = analysis.save_artifact("analysis_report", "detection", "Only one detected. This is a lower bound; "
        "however, the recommended conclusion also treats the count as an upper bound.", metadata=meta)
    saved = author.read_artifact(report["id"])
    pin = {"artifact_id": report["id"], "version": saved["version"], "content_hash": saved["content_hash"]}
    return author, path, claim, evidence, pin, analysis, meta


@pytest.mark.asyncio
async def test_signed_minor_comment_is_distinct_from_counterexample_and_rebuttal(study, monkeypatch):
    author, path, claim, evidence, pin, _, _ = study
    def reader():
        instance = Reader()
        monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: instance)
        return instance
    reader()
    previous = await _referee_review(author, source_only=True)
    assert previous["status"] == "success" and previous["concerns"][0]["title"] == "C1 punctuation"
    author.hook_state["node_inputs"] = {"writing_revision_delta": {"task": "Apply the versioned judgment.",
        "revision_action": {"critique_id": previous["critique_artifact_id"], "version": 1},
        "scientific_assessment_refs": [pin]}}
    # The author fixes the actual reviewer's C1 only. The separate scientific task is still open.
    path.write_text(path.read_text().replace("specimens,", "specimens."))
    first = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True)
    assert first["status"] == "success" and Path(first["source_bundle_path"]).is_file()
    assert first["open_scientific_assignments"] == [pin] and first["writing_segment_complete"] is False
    obs, = first["scientific_assignment_responses"]
    assert obs["response_status"] == "unassessed" and "author_record" not in obs
    repeat = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True)
    assert repeat["writing_segment_complete"] is True and repeat["artifact"]["version"] == first["artifact"]["version"]
    argument = {**pin, "action": "no_change", "reasoning": "A missed specimen makes the upper-bound interpretation false. "
                "The same corrected source already states the compatible alternative. Retain the sentence.",
                "passages": [{"path": path.relative_to(author.project_worktree).as_posix(), "quote": claim}],
                "evidence": [{"path": "sources/specimens.csv", "quote": "a,yes\nb,no"}]}
    result = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True,
                           scientific_responses=[argument])
    assert result["writing_segment_complete"] and result["content_revision"] == first["content_revision"]
    row, = result["scientific_assignment_responses"]
    assert {k: row[k] for k in pin} == pin and row["reported_action"] == "no_change"
    assert row["response_status"] == "located_author_argument" and row["locations"][0]["line"] == 1
    archived = Path(row["author_record"]["path"]).read_bytes()
    assert hashlib.sha256(archived).hexdigest() == row["author_record"]["sha256"]
    actual = json.loads(archived)
    assert actual["reasoning"] == argument["reasoning"] and actual["evidence"][0]["quote"] == "a,yes\nb,no"
    assert actual["evidence"][0]["file_sha256"].endswith(hashlib.sha256(evidence.read_bytes()).hexdigest())
    assert actual["passages"][0]["quote"] == claim and actual["source_revision"] == row["source_revision"]
    followup = reader()
    reviewed = await _referee_review(author, source_only=True)
    assert reviewed["status"] == "success", reviewed
    guidance, = followup.subject["scientific_revision_scope"]
    assert guidance == {"assessment_content_hash": pin["content_hash"], "assessment_version": pin["version"],
                        "author_response_recorded": True, "author_argument_located": True, "author_reports_open_question": False,
                        "manuscript_locations": [{"path": path.relative_to(author.project_worktree).as_posix(), "line": 1, "end_line": 1}]}
    blind = reader()
    fresh = await _referee_review(author, source_only=True, scope="focused", focus="Read the full argument independently.",
                                  fresh_review=True)
    assert fresh["status"] == "success" and "scientific_revision_scope" not in blind.subject
    # A changed external source cannot silently keep the binding valid on the old manuscript bytes.
    evidence.write_text(evidence.read_text() + "c,no\n")
    stale = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True)
    changed, = stale["scientific_assignment_responses"]
    assert changed["response_status"] == "unassessed" and changed["binding_errors"] and stale["writing_segment_complete"]
    assert "scientific_approval" not in changed


@pytest.mark.asyncio
async def test_new_version_wrong_quote_and_unresolved_do_not_inherit_a_reply(study):
    author, path, claim, _, pin, analysis, meta = study
    delta = {"scientific_assessment_refs": [pin]}
    author.hook_state["node_inputs"] = {"writing_revision_delta": delta}
    incorrect = {**pin, "action": "revised", "reasoning": "I corrected the sentence.",
                 "passages": [{"path": str(path), "quote": "An invented passage"}], "evidence": []}
    result = await execute("submit_manuscript", author, source_only=True, scientific_responses=[incorrect])
    first, = result["scientific_assignment_responses"]
    assert first["response_status"] == "unassessed" and first["binding_errors"]
    assert "open_scientific_assignments" not in result and not result["writing_segment_complete"]
    analysis.save_artifact("analysis_report", "detection", "This question remains open.", metadata=meta)
    latest = author.read_artifact(pin["artifact_id"])
    updated = {**pin, "version": latest["version"], "content_hash": latest["content_hash"]}
    delta["scientific_assessment_refs"] = [updated]
    wrong = await execute("submit_manuscript", author, source_only=True, scientific_responses=[incorrect])
    assert wrong["unmatched_scientific_responses"] == 1
    still_open, = wrong["scientific_assignment_responses"]
    assert still_open["version"] == 2 and "author_record" not in still_open
    open_reply = {**updated, "action": "unresolved", "reasoning": "The sampling process has no available calibration."}
    pending = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True,
                            scientific_responses=[open_reply])
    answer, = pending["scientific_assignment_responses"]
    assert pending["writing_segment_complete"] and answer["response_status"] == "unassessed" and answer["reported_action"] == "unresolved"
    author.hook_state["node_inputs"] = {"task": "Only check punctuation."}
    other = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True)
    assert other["writing_segment_complete"] and "scientific_assignment_responses" not in other


@pytest.mark.asyncio
async def test_source_and_pdf_bindings_of_unchanged_editable_project_keep_original_reply(study):
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools.w_deliver import registered_render
    from nodes.writing.tools.w_project import review_source_manifest

    author, path, claim, _, pin, _, _ = study
    author.hook_state["node_inputs"] = {"writing_revision_delta": {"scientific_assessment_refs": [pin]}}
    render = _rendered(author)
    assert render["source_revision"] != review_source_manifest(author)["revision"]
    reply = {**pin, "action": "no_change", "reasoning": "The undetected observation supplies a counterexample.",
             "passages": [{"path": str(path), "quote": claim}],
             "evidence": [{"path": "sources/specimens.csv", "quote": "b,no"}]}
    source = await execute("submit_manuscript", author, source_only=True, scientific_responses=[reply])
    first, = source["scientific_assignment_responses"]
    assert first["response_status"] == "located_author_argument"
    compiled = await execute("submit_manuscript", author)
    assert compiled["delivery_format"] == "pdf" and Path(compiled["pdf_path"]).is_file()
    current, = compiled["scientific_assignment_responses"]
    assert current["source_revision"] == render["source_revision"]
    assert current["response_source_revision"] == first["source_revision"]
    assert current["author_record"] == first["author_record"] and current["response_status"] == "located_author_argument"
    assert registered_render(author, render)["artifact"]["id"] == compiled["artifact"]["id"]
    # Additional claims in the same paper are a real text change, even though the quoted sentence is identical.
    path.write_text(path.read_text() + "\nA new generalization is proposed.\n")
    later = await execute("submit_manuscript", author, source_only=True)
    outstanding, = later["scientific_assignment_responses"]
    assert outstanding["response_status"] == "unassessed" and "author_record" not in outstanding


@pytest.mark.asyncio
async def test_managed_checkpoint_returns_science_to_author_before_handoff(study):
    from nodes.writing.tools.w_deliver import _submit_manuscript
    author, _, _, _, pin, _, _ = study
    author.hook_state.update(node_inputs={"scientific_assessment_refs": [pin]},
                             _node_work_segment={"stage": "final_repair:2:1"})
    automated = await _submit_manuscript(author, source_only=True)
    assert "open_scientific_assignments" not in automated
    visible = await execute("submit_manuscript", author, source_only=True)
    assert visible["open_scientific_assignments"] == [pin] and not visible["writing_segment_complete"]
    finished = await execute("submit_manuscript", author, source_only=True, finish_author_segment=True)
    assert finished["writing_segment_complete"] and "open_scientific_assignments" not in finished


def test_current_consultation_survives_author_recovery_with_full_scientific_reasoning(study):
    from nodes.writing.agent_loop import _assessment_view
    from shared.lib.scientific_assessments import for_author_revision
    author, _, _, _, _, _, meta = study
    child = State.new("analysis", author.root.parent, session_id=author.session_id,
                      project_id=author.project_id, project_worktree=author.project_worktree)
    child.append_transcript("run_start", node_type="analysis", parent_run_id=author.run_id)
    tail = "The two explanations imply different actions despite giving the same observed count."
    reason = "Method and scope. " * 80 + tail
    row = child.save_artifact("analysis_report", "counterexample", reason,
                              metadata={**meta, "parent_run_id": author.run_id, "author_declared_provisional": True})
    record = author.read_artifact(row["id"])
    pin = {"artifact_id": row["id"], "version": record["version"], "content_hash": record["content_hash"],
           "analysis_run_id": child.run_id}
    assessment = {"assessment_record": pin, "assessment_status": "recorded", "child_run_id": child.run_id,
                  "final_text_preview": "Preliminary chat message", "summary": "x" * 6000, "author_declared_provisional": True}
    (author.root / "writing_execution.json").write_text(json.dumps({"stage": "final_repair", "final_assessment": assessment}))
    assigned = [a for a in for_author_revision(author) if a.get("assignment")]
    assert len(assigned) == 1 and assigned[0]["assignment"] == "current_author_consultation"
    assert tail in assigned[0]["reasoning_excerpt"]
    view = _assessment_view(assessment, state=author)
    assert tail in json.dumps(view["analysis_opinion"]) and view["author_declared_provisional"]
    assert "final_text_preview" not in view
    assert "analysis_opinion" not in _assessment_view({**assessment, "child_run_id": author.run_id}, state=author)
