"""Source/native lifecycle contracts, not scientific quality measurements."""
import asyncio
import json
from pathlib import Path

import pytest

from core.llm import LLMResponse
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tools import w_deliver, w_project, w_referee
from nodes.writing.tools.w_common import manuscript_dir, paper_dir, read_json


class SourceReviewer:
    model = "scripted-source-lifecycle-only"

    def __init__(self, author):
        self.author, self.step = author, 0
        self.manuscript_excerpt = ""

    async def chat(self, messages, **kwargs):
        last = next((m for m in reversed(messages) if m.role == "tool"), None)
        result = json.loads(last.content) if last else {}
        page = result.get("result_page", result)
        if last and page.get("result_ref") and last.name in {"read_argument_context", "read_tool_result"}:
            assert result["status"] == "success" and page["field"] == "manuscript"
            self.manuscript_excerpt += page["content"]
            if "SOURCE_ONLY_FINAL_FRAGMENT" not in self.manuscript_excerpt and page["next_offset"] is not None:
                offset = page["next_offset"]
                return LLMResponse(content="", tool_calls=[{"id": f"source-page-{offset}", "type": "function",
                    "function": {"name": "read_tool_result", "arguments": json.dumps({
                        "result_ref": page["result_ref"], "field": "manuscript", "offset": offset,
                    })}}], finish_reason="tool_calls", usage={"total_tokens": 1})
        self.step += 1
        if self.step == 1:
            name, arguments = "read_argument_context", {"max_chars": 60000}
        elif self.step == 2:
            assert result["status"] == "success", result
            source = self.manuscript_excerpt or "".join(row["content"] for row in result["manuscript"])
            assert "SOURCE_ONLY_FINAL_FRAGMENT" in source
            name, arguments = "inspect_manuscript", {}
        elif self.step == 3 or (self.step == 4 and result.get("phase") == "independent_assessment_saved"):
            if self.step == 3:
                assert result["status"] != "success", result
            else:
                assert result["status"] == "success" and "artifact_id" not in result
                assert result["prior_concern_count"] >= 1
            name, arguments = "submit_scientific_review", {"review": {
                "summary": "Actual source lifecycle opinion; no PDF or pixel observation.",
                "concerns": [{"severity": "major", "title": "Unverified comparison", "description": "Evidence is needed to establish the comparison."}],
                "review_scope": {"legacy_unknown": "preserve this original value"}}}
        else:
            assert result["status"] == "success", result
            return LLMResponse(content="Source opinion recorded.", tool_calls=[], finish_reason="stop", usage={})
        return LLMResponse(content="", tool_calls=[{"id": f"source-review-{self.step}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}], finish_reason="tool_calls", usage={})


@pytest.mark.parametrize("historical_pdf", [False, True, "broken_optional_reports", "new_source_after_recorder"])
def test_default_native_source_review_without_current_pdf_preserves_opinion_and_export(tmp_path, monkeypatch, historical_pdf):
    author = _bound_author(tmp_path)
    if historical_pdf is True:
        _rendered(author)
    fragment = manuscript_dir(author) / "sections/results.tex"
    if historical_pdf == "new_source_after_recorder":
        before = w_project.compile_source_snapshot(author)
        w_project.capture_compilation_inputs(author, {"project_dependencies": {
            "mode": "tex_recorder", "files": [{"path": "sections/results.tex",
                "sha256": before["sections/results.tex"]}]}}, before)
        fragment = manuscript_dir(author) / "sections/new_methods.tex"
    fragment.write_text((fragment.read_text() if fragment.is_file() else "") + "\nSOURCE_ONLY_FINAL_FRAGMENT\n")
    historical = (paper_dir(author) / "manuscript.pdf").read_bytes() if historical_pdf is True else None
    if historical_pdf == "broken_optional_reports":
        for name, value in {"render_report.json": "{broken", "referee_report.json": "{old broken",
                            "brief.yaml": "[invalid yaml", "outline.yaml": "- wrong mapping"}.items():
            (paper_dir(author) / name).write_text(value)
    script = SourceReviewer(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = asyncio.run(w_referee._referee_review(author, scope="focused"))
    assert result["status"] == "success", result
    assert script.step == 3  # actual save returns without another reviewer model stop
    subject = author.read_artifact(result["subject_artifact_id"])
    meta = subject["metadata"]
    assert not any(key in meta for key in ("pdf_path", "pdf_sha256", "pages", "pages_path", "render_binding"))
    assert meta["source_manifest"]["dependency_mode"] == "review_source_tree"
    if historical_pdf == "new_source_after_recorder":
        assert any(row["path"].endswith("sections/new_methods.tex") for row in meta["source_manifest"]["files"])
        assert "sections/new_methods.tex" not in read_json(paper_dir(author) / "compilation_inputs.json")["paths"]
    if historical_pdf == "broken_optional_reports":
        assert meta["brief"]["observation_error"] and meta["outline"]["observation_error"]
        assert meta["render_observation"]["observation_error"]
    assert result["review_subject"]["pdf_variant_sha256"] == {}
    assert result["review_request"]["kind"] == "focused"
    assert result["unbound_observations"] and result["concerns"][0]["severity"] == "major"
    assert result["visual_review"] == "unverified" and result["visual_pages_seen"] == []
    assert not asyncio.run(w_deliver.review_binding_errors(author, result, {}))
    for row in meta["source_snapshots"]:
        original = author.project_worktree / row["path"]
        assert Path(row["snapshot_path"]).read_bytes() == original.read_bytes()
    delivered = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert delivered["status"] == "success", delivered
    saved = author.read_artifact(delivered["artifact"]["id"])["metadata"]
    assert saved["review_status"] == "bound" and saved["review_subject_mode"] == "source_only"
    assert saved["native_review"]["artifact_id"] == result["critique_artifact_id"]
    assert saved["review_request"]["kind"] == "focused"
    assert saved["pdf_path"] is None and saved["visual_review"] == "unverified" and not saved["referee_pdf_matches"]
    assert any("critical/major" in gap for gap in delivered["known_gaps"])
    if historical_pdf is True:
        assert (paper_dir(author) / "manuscript.pdf").read_bytes() == historical


def test_source_reuse_and_later_compiler_manifest_do_not_invent_a_new_review(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    calls = _native_reviewer(author, monkeypatch, concern="major", claims=False, visual=False)
    first = asyncio.run(w_referee._referee_review(author, source_only=True))
    assert first["status"] == "success", first
    source = manuscript_dir(author)
    # A real recorder may become available after source review. Its smaller
    # dependency set alone does not invalidate unchanged reviewed bytes.
    before = w_project.compile_source_snapshot(author)
    w_project.capture_compilation_inputs(author, {"project_dependencies": {
        "mode": "tex_recorder", "files": [{"path": "sections/results.tex", "sha256": before["sections/results.tex"]}]}}, before)
    assert not asyncio.run(w_deliver.review_binding_errors(author, first, {}))
    reused = asyncio.run(w_referee._referee_review(author, source_only=True))
    assert reused["reused_existing_observation"] and len(calls) == 1
    (source / "sections/results.tex").write_text("Changed after actual opinion")
    assert asyncio.run(w_deliver.review_binding_errors(author, first, {}))
    exported = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert exported["status"] == "success"
    assert author.read_artifact(exported["artifact"]["id"])["metadata"]["review_status"] == "unverified"


def test_explicit_pdf_requires_current_render_and_does_not_reuse_source_opinion(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    calls = _native_reviewer(author, monkeypatch, claims=False, visual=False)
    assert asyncio.run(w_referee._referee_review(author, mode="pdf"))["status"] == "error"
    assert not calls
    first = asyncio.run(w_referee._referee_review(author, source_only=True))
    _rendered(author)
    next_calls = _native_reviewer(author, monkeypatch, claims=False, visual=False,
                                  child_id="pdf_reviewer", critique_name="pdf_review")
    pdf = asyncio.run(w_referee._referee_review(author))
    assert pdf["status"] == "success", pdf
    assert len(calls) == len(next_calls) == 1 and pdf["subject_artifact_id"] != first["subject_artifact_id"]
    assert not pdf.get("reused_existing_observation")


def test_source_capture_race_does_not_start_reviewer(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    calls = _native_reviewer(author, monkeypatch, claims=False, visual=False)
    from core import review_revision
    original = review_revision._write_once
    changed = False

    def capture(state, path, content):
        nonlocal changed
        original(state, path, content)
        if not changed:
            changed = True
            fragment = manuscript_dir(author) / "sections/results.tex"
            fragment.write_text("Actual concurrent source change")

    monkeypatch.setattr(review_revision, "_write_once", capture)
    result = asyncio.run(w_referee._referee_review(author, source_only=True))
    assert result["status"] == "error" and not calls


@pytest.mark.asyncio
async def test_source_opinion_saved_before_receipt_is_recovered_once_with_old_major_intact(tmp_path, monkeypatch):
    from core import child_dispatch
    from core.agent_loop import load_messages_checkpoint
    from core.pause import clear_all
    from core.state import State
    from nodes.writing.tests.test_review_pause_continuation import _paused_review, _finish_child_only, CALL_ID, _events

    parent, _, child_id, attempt, _, reviewer = await _paused_review(
        tmp_path, monkeypatch, with_rebuttal=True, source_only=True)
    await _finish_child_only(child_id)
    turns = reviewer.turns
    clear_all()
    try:
        for _ in range(2):
            reopened = State.reopen("writing", parent.root.parent, parent.run_id,
                session_id="review-session", project_worktree=parent.project_worktree)
            load_messages_checkpoint(reopened)
            restored = await child_dispatch.restore_paused_child(reopened, CALL_ID, child_id)
            receipt = restored["result"]
            assert receipt["status"] == "success", receipt
            assert receipt["subject_artifact_id"] == attempt["subject_artifact_id"]
            assert receipt["review_subject"]["pdf_variant_sha256"] == {}
            assert attempt["revision_context"]["required_concern_ids"]
            assert receipt["revision_review"]["assessments"]
            assert receipt["visual_review"] == "unverified"
            assert len(_events(reopened, "subagent_call_start")) == 1
        assert reviewer.turns == turns
        fragment = manuscript_dir(reopened) / "sections/results.tex"
        fragment.write_text(fragment.read_text() + "\nEdited after original source opinion")
        later = await child_dispatch.restore_paused_child(reopened, CALL_ID, child_id)
        assert later["result"]["status"] == "error"
        assert later["result"]["critique_artifact_id"] == receipt["critique_artifact_id"]
    finally:
        clear_all()
