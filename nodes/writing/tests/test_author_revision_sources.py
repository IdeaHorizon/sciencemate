"""Source comparison is reading context, independent of author scope and export."""
import asyncio
import hashlib
import json
from types import SimpleNamespace
import zipfile

import pytest

from core.artifact_capabilities import save_typed_artifact
from core.loop_hooks import HookContext
from core.review_revision import native_critique
from core.state import State
from nodes.writing.hooks import _current_working_context
from nodes.writing.tests.test_claim_context import _state
from nodes.writing.tools.w_argument_context import _read_argument_context
from nodes.writing.work_owner import author_for_review
from shared.lib.scientific_assessments import for_caller


@pytest.mark.parametrize("archived", (False, True))
def test_edit_to_summary_exposes_carried_table_numbers_caption_provenance_and_text(tmp_path, archived):
    state, paper, manuscript = _state(tmp_path)
    baseline = (r"\documentclass{article}\begin{document}" "\n\n"
                r"\begin{abstract}Claim before checking the specimen.\end{abstract}" "\n\n"
                r"\begin{table}\caption{Uncertainty from repeated specimens.}\label{tab:batch}" "\n"
                r"\begin{tabular}{cc}" "\n" r"Batch & Response \\" "\n"
                r"A & $0.24\pm0.06$ \\" "\n" r"A & $0.24\pm0.06$ \\" "\n"
                r"\end{tabular}\end{table}" "\n\n"
                "This estimate uses independently handled specimens over the entire measurement interval.\n\n"
                r"\end{document}")
    original = state.project_worktree / "sources" / "supplied"
    original.mkdir()
    (original / "main.tex").write_text(baseline)
    if archived:
        archive = original.with_suffix(".zip")
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("wrapped/main.tex", baseline)
        (paper / "manuscript_project.json").write_text(json.dumps({
            "working_root": "paper/manuscript", "main_tex": "main.tex", "imported_from": "sources/supplied.zip",
            "import_kind": "zip"}))
    else:
        state.hook_state["node_inputs"] = {"writing_work": {"material_paths": ["sources/supplied"]}}
    main = manuscript / "main.tex"
    main.write_text(baseline.replace("before checking", "after checking").replace(
        "Uncertainty from repeated specimens.", "Uncertainty from the fitted slope."))
    hook = _current_working_context(HookContext(SimpleNamespace(), state, [], 1)).content
    assert "Uncertainty from repeated specimens." in hook and "Uncertainty from the fitted slope." in hook
    assert r'"identical_numeric_lines": 2' in hook and "independently handled specimens" in hook
    page = asyncio.run(_read_argument_context(state, revision_offset=0))
    assert page["passages"] and "supplied" in page["passages"][0]["earlier_path"]
    main.write_text(main.read_text().replace("0.24", "0.47"))
    changed = asyncio.run(_read_argument_context(state, revision_offset=0, expected_revision=page["revision"]))
    assert changed["status"] == "changed"
    assert "identical_numeric_lines" not in _current_working_context(HookContext(SimpleNamespace(), state, [], 2)).content


def test_coordinator_review_and_selected_sibling_assessment_reach_the_original_author(tmp_path):
    from nodes.writing.tests.test_project_native_review import _bound_author
    author = _bound_author(tmp_path)
    author.session_id = "author-session"
    parent = State.new("orchestrator", author.root.parent, project_id=author.project_id,
                       session_id=author.session_id, project_worktree=author.project_worktree)
    author.parent_run_id = parent.run_id
    author.append_transcript("side_effect_contract_declared")
    author.append_transcript("run_start", node_type="writing", parent_run_id=parent.run_id)
    scope = {"session_id": author.session_id, "project_id": author.project_id, "manuscript_path": "paper/manuscript"}
    saved = author.save_artifact("manuscript", "deposited", "Frozen specimen study", metadata={"manuscript_scope": scope})
    specimen = author.read_artifact(saved["id"])
    subject = {k: specimen[k] for k in ("content_hash", "version")}
    subject["artifact_id"] = saved["id"]
    opinion = {"_composed_by": "compose_review_critique", "review_subject": subject,
               "manuscript_scope": scope, "concerns": [{"severity": "major", "title": "Check specimen pairing"},
                   {"severity": "major", "title": "Earlier objection to batch order",
                    "revision_disposition": "unverified", "unassessed_in_current_review": True}]}
    reviewer = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                         session_id=author.session_id, project_worktree=author.project_worktree)
    opinion_id = save_typed_artifact(reviewer, artifact_type="review_critique", name="project_opinion",
        content=json.dumps(opinion), metadata={"source_node_type": "_project", "manuscript_scope": scope,
        "review_subject": subject, "artifact_under_review": saved["id"]})["id"]
    analysis = State.new("analysis", author.root.parent, project_id=author.project_id,
                         session_id=author.session_id, project_worktree=author.project_worktree)
    analysis.append_transcript("run_start", node_type="analysis", parent_run_id=parent.run_id)
    source = author.project_worktree / "sources" / "batch_units.csv"
    source.parent.mkdir(exist_ok=True)
    source.write_text("batch,specimens\nD,1\n")
    meta = {"record": "scientific_assessment", "session_id": author.session_id, "parent_run_id": parent.run_id,
            "disposition": "revise", "evidence_observations": [{"path": str(source),
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}]}
    assessment = analysis.save_artifact("analysis_report", "batch_assessment", "The unit is a specimen pair.", metadata=meta)
    analysis.save_artifact("analysis_report", "unrelated", "Other project commentary.", metadata=meta)
    delta = {"revision_action": {"critique_id": opinion_id, "version": 1}, "task": f"Apply plan/{assessment['id']}.md"}
    author.hook_state["node_inputs"] = {"writing_revision_delta": delta}
    with pytest.raises(ValueError):
        native_critique(author, opinion_id)
    assert author_for_review(parent, delta["revision_action"]) == author.run_id
    assert not for_caller(author)
    author.hook_state["forwarded_input_ids"] = [assessment["id"]]
    another_task = {"task": "A different assignment"}
    assert not for_caller(author, revision_delta=another_task)
    current = {**another_task, "selected_input_ids": [assessment["id"]]}
    assert [a["artifact_id"] for a in for_caller(author, revision_delta=current)] == [assessment["id"]]
    assert [a["artifact_id"] for a in for_caller(author, revision_delta=delta)] == [assessment["id"]]
    content = _current_working_context(HookContext(SimpleNamespace(), author, [], 1)).content
    assert "Check specimen pairing" in content and "The unit is a specimen pair." in content
    assert "batch,specimens" in content and "Other project commentary" not in content
    from nodes.writing.revision_context import author_revision_context
    from nodes.writing.tools.w_project import project_spec
    current_review = author_revision_context(author, [], project_spec(author))["review"]
    assert current_review["unassessed_previous_count"] == 1
    current, historical = current_review["findings"]
    assert current["title"] == "Check specimen pairing" and current["index"] == 0
    assert historical["index"] == 1 and historical["unassessed_in_current_review"] is True
    assert historical["revision_disposition"] == "unverified"
    from nodes.writing.tools.w_deliver import _submit_manuscript
    exported = asyncio.run(_submit_manuscript(author, source_only=True))
    assert exported["status"] == "success", exported
    metadata = author.read_artifact(exported["artifact"]["id"])["metadata"]
    assert [v["artifact_id"] for v in metadata["scientific_assessments"]] == [assessment["id"]]
    assert metadata["scientific_assessment_approval_implied"] is False
    source.write_text("later unreviewed measurements")
    refreshed = _current_working_context(HookContext(SimpleNamespace(), author, [], 2)).content
    assert "unavailable or changed" in refreshed and "later unreviewed measurements" not in refreshed
    from shared.lib.scientific_assessments import named_analysis_reports
    paper = analysis.save_artifact("analysis_report", "new_measurement_definition", "The two estimands differ.")
    task = {"task": "Read plan/" + paper["id"] + ".md and revise the manuscript."}
    reports = named_analysis_reports(author, task)
    assert [r["artifact_id"] for r in reports] == [paper["id"]]
    assert reports[0]["content_hash"] == author.read_artifact(paper["id"])["content_hash"]
    assert not named_analysis_reports(author, {"task": "Read " + paper["id"] + "_old.md"})
    late_decision = "Only the final part states what would falsify the central claim."
    long_body = "Evidence and derivation. " * 190 + late_decision
    consequences = ["Compare each observed pair. " * 50, "Revise the table.", "Revise the caption.", "Withdraw the abstract claim."]
    analysis.save_artifact("analysis_report", "batch_assessment", long_body,
                           metadata={**meta, "manuscript_implications": consequences})
    selected_v2 = {**delta, "task": f"Use {assessment['id']} v2."}
    author.hook_state["node_inputs"] = {"writing_revision_delta": selected_v2}
    active = _current_working_context(HookContext(SimpleNamespace(), author, [], 3)).content
    assert late_decision in active and all(text in active for text in consequences)
    # A later deposit cannot replace the explicitly assigned historical judgment.
    pinned = {**delta, "task": f"Use {assessment['id']}@1."}
    assert named_analysis_reports(author, pinned)[0]["version"] == 1
    answers = for_caller(author, revision_delta=pinned)
    assert len(answers) == 1 and answers[0]["version"] == 1
    assert answers[0]["reasoning_excerpt"] == "The unit is a specimen pair."
    missing = {**delta, "task": f"Use {assessment['id']} v88."}
    assert not named_analysis_reports(author, missing) and not for_caller(author, revision_delta=missing)
    # The current session's explicit input survives a lossy coordinator handoff.
    from core.research_intake import record_intake
    author.project_root = tmp_path / "human-intake"
    author.project_root.mkdir()
    record_intake(author.project_root, f"Use {assessment['id']} v1 for this revision.", session_id=author.session_id)
    abbreviated = {"task": "Address the latest same-manuscript review."}
    restored, = for_caller(author, revision_delta=abbreviated)
    assert restored["version"] == 1 and restored["assignment"] == "session_user_named_sibling_assessment"
    assert named_analysis_reports(author, selected_v2)[0]["version"] == 1
    author.hook_state["node_inputs"] = {"writing_revision_delta": abbreviated}
    current_view = _current_working_context(HookContext(SimpleNamespace(), author, [], 4)).content
    assert "The unit is a specimen pair." in current_view
    record_intake(author.project_root, "Now work on the figures alone.", session_id=author.session_id)
    assert not for_caller(author, revision_delta=abbreviated)
    author.session_id = "other-session"
    assert not named_analysis_reports(author, task)
    assert not for_caller(author, revision_delta=delta)
    with pytest.raises(ValueError):
        native_critique(author, opinion_id, allow_project_manuscript=True)


@pytest.mark.asyncio
async def test_generic_compaction_retains_original_table_and_working_line(tmp_path):
    from dataclasses import replace
    from shutil import copytree
    from core import summarizer
    from core.llm import LLMMessage, framework_notice_body
    from core.loader import load_harness
    from core.loop_hooks import get_loop_hook, run_on_turn_start
    from nodes.writing.tests.test_source_context_compaction import ArithmeticOnlySummary

    state, paper, manuscript = _state(tmp_path)
    copytree(manuscript, state.project_worktree / "sources" / "original")
    (manuscript / "main.tex").write_text((manuscript / "main.tex").read_text().replace(
        "seven independent batches", "one pooled batch"))
    state.hook_state["node_inputs"] = {"writing_work": {"material_paths": ["sources/original"]}}
    harness = load_harness("writing")
    harness.summarizer = replace(harness.summarizer, strategy="llm", keep_last_n_turns=2)
    messages = [LLMMessage(role="system", content="Scientific author"), LLMMessage(role="user", content="Revise the paper.")]
    messages.extend(LLMMessage(role="assistant", content="Processing other paragraphs. " * 1800) for _ in range(10))
    messages.extend(await run_on_turn_start([get_loop_hook("writing_current_context")], HookContext(harness, state, messages, 11)))
    result = await summarizer.run_summarizer(harness, state, messages, ArithmeticOnlySummary(),
                                            11, summarizer.estimate_tokens(messages))
    assert len(result) < len(messages)
    preserved = next(framework_notice_body(m) for m in result if m.context_slot == "writing_current_context")
    assert '"line":' in preserved and "sources/original/main.tex" in preserved
    assert "Observed values" in preserved and "Author revision sources" in preserved
