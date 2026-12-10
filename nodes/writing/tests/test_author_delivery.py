"""Regression cases from the author/reviewer/delivery boundaries, using real paper fixtures."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.state import State
from nodes.writing.completion import writing_delivery_observations
from nodes.writing.tools import w_deliver, w_referee, w_render
from nodes.writing.tools.w_common import paper_dir, read_json, write_json
from nodes.writing.tests.test_w_rebuild import _state


def _rendered(st, pages_text="Fixture page 1\fFixture page 2"):
    from nodes.writing.tools.w_brief import load_brief
    from nodes.writing.tools.w_common import load_genre

    paper = paper_dir(st)
    brief = load_brief(st)
    w_render._assemble(st, brief, load_genre(brief["genre"]))
    pdf = paper / "manuscript.pdf"
    pdf.write_bytes(b"%PDF-1.4 fixture")
    (paper / "pages.txt").write_text(pages_text, encoding="utf-8")
    render = {"status": "success", "pdf_path": str(pdf), "pages": pages_text.count("\f") + 1,
              "hard_lines": {"passed": True}, **w_deliver.capture_render_binding(st, pdf)}
    write_json(st, paper / "render_report.json", render)
    (paper / "author_notes.md").write_text("\n\n".join("## " + s + "\n无" for s in w_deliver.NOTES_SECTIONS), encoding="utf-8")
    return render


def _fixture_scoped_review_actions(subject_id, subject):
    """Script explicit review findings for binding fixtures, never quality evidence."""
    metadata = subject.get("metadata") or {}
    reference = [{"artifact_id": subject_id, "location": "Current fixture subject, lifecycle contract only"}]
    actions = []
    targets = metadata.get("final_claim_targets") or []
    if targets:
        actions.append({"action": "record_claim_checks", "artifact_under_review": subject_id,
            "claim_checks": [{"target_id": row.get("target_id") or row["id"], "status": "supported",
                "rationale": "Scripted binding fixture finding, not a scientific verification or a quality evaluation.",
                "references": reference} for row in targets]})
    required = (metadata.get("revision_context") or {}).get("required_concern_ids") or []
    if required:
        actions.append({"action": "record_revision_assessments", "artifact_under_review": subject_id,
            "revision_assessments": [{"prior_concern_id": identifier, "disposition": "resolved",
                "rationale": "Scripted fixture revision outcome used solely to exercise native identity and delivery contracts.",
                "references": reference} for identifier in required]})
    return actions


def _native_reviewer(st, monkeypatch, *, verdict="approve", concern=None, score=4, mutate=None, unverified=None, borrowed=None, visual=True, claims=True, child_id="reviewer", critique_name="fixture_review"):
    """Script lifecycle facts through the native builder, never quality evidence.

    The pixel-sending tool has its own wire tests. These explicitly scripted
    visual receipts only isolate delivery's native-credential consistency rules.
    """
    calls = []

    async def dispatch(state, **kwargs):
        from nodes._reviewer.tools.critique_builder import _compose_review_critique as compose
        calls.append(kwargs)
        child = State(run_id=child_id, node_type="_reviewer", root=st.root.parent / child_id,
                      project_worktree=st.project_worktree,
                      workspace_records_dir=(st.project_worktree / "reviews" / "fixture-reviewer"
                                             if st.workspace_records_dir is not None else None))
        if borrowed:
            child.append_transcript("tool_result", name="read_file", content=json.dumps({
                "status": "success", "path": str(borrowed), "content": borrowed.read_text()}))
        local_read = child.read_artifact
        child.read_artifact = lambda artifact_id: st.read_artifact(artifact_id) or local_read(artifact_id)
        await compose(child, "set_verdict", verdict=verdict, confidence=0.9, summary="Concrete fixture review", unverified_checks=unverified or [])
        if score is not None:
            await compose(child, "set_scores", scores={k: score for k in w_deliver.SCORE_DIMENSIONS})
        if concern:
            await compose(child, "add_concern", severity=concern, title="Unsupported claim", description="Section 2 claim has no supporting experiment")
        await compose(child, "set_recommended_action", recommended_action="proceed")
        subject_id = kwargs["node_inputs"]["artifact_id"]
        subject = child.read_artifact(subject_id)
        if visual:
            metadata = subject["metadata"]
            child.hook_state["visual_source_inspections"] = [{
                "completed": True, "visual_status": "observed", "source_path": metadata["pdf_path"],
                "wire_request_sha256": "scripted-contract-fixture-not-a-production-model-request",
                "source_sha256": metadata["pdf_sha256"].removeprefix("sha256:"),
                "images": [{"page": page, "crop": None} for page in range(1, metadata["pages"] + 1)],
                "observations": "Scripted contract fixture; not a real visual inspection or writing-quality result.",
                "origin": "scripted_contract_fixture"}]
        for action in (_fixture_scoped_review_actions(subject_id, child.read_artifact(subject_id)) if claims else []):
            result = await compose(child, **action)
            assert result["status"] == "success", result
        saved = await compose(child, "finalize", name=critique_name, source_node_type="writing", artifact_under_review=kwargs["node_inputs"]["artifact_id"])
        assert saved["status"] == "success", saved
        if mutate:
            mutate()
        return {"status": "success", "child_run_id": child_id, "all_child_artifacts": [{"id": saved["artifact_id"], "type": "review_critique"}]}

    monkeypatch.setattr(w_referee, "_run_node_tool", dispatch)
    return calls


def _completion(st):
    return asyncio.run(writing_delivery_observations(st))


def test_english_author_notes_do_not_block_a_genuinely_reviewed_submission(tmp_path, monkeypatch):
    st = _state(tmp_path)
    _rendered(st)
    _native_reviewer(st, monkeypatch)
    review = asyncio.run(w_referee._referee_review(st))
    assert not review["review_observations"]
    notes = asyncio.run(w_deliver._write_author_notes(st, markdown=(
        "## Sources and author confirmations\nThis fixture uses the supplied source packet.\n"
        "## Review and limitations\nNo new experiments were performed. Review scope remains explicit.\n"
        "## AI assistance\nThe author used the normal agent workflow.\n")))
    assert notes["status"] == "success" and notes["missing_sections"]
    result = asyncio.run(w_deliver._submit_manuscript(st))
    assert result["status"] == "success" and result["quality_status"] == "draft"
    assert asyncio.run(w_deliver._write_author_notes(st, markdown="  "))["status"] == "error"


def test_revision_tracks_sources_figures_bibliography_and_consulted_evidence(tmp_path):
    st = _state(tmp_path)
    mdir = paper_dir(st) / "manuscript"
    evidence = st.project_worktree / "results" / "measurements.json"
    evidence.parent.mkdir()
    evidence.write_text('{"effect":1}')
    st.files_read.add(str(evidence))  # standard read_file's authoritative read set
    local_data = mdir / "data" / "table.csv"
    local_data.parent.mkdir(exist_ok=True)
    local_data.write_text("group,value\ncontrol,1\n")
    local_image = mdir / "inlined_plot.png"
    local_image.write_bytes(b"fixture local image")
    custom_data = mdir / "data" / "measurement.custom"
    custom_data.write_bytes(b"custom scientific input")
    derived = paper_dir(st) / "analysis" / "checked_result.json"
    derived.parent.mkdir()
    derived.write_text('{"derived_effect": 1}')
    st.files_read.add(str(derived))
    paper_evidence = paper_dir(st) / "archive" / "measurements.json"
    paper_evidence.parent.mkdir()
    paper_evidence.write_text('{"archived_measurement": 2}')
    st.files_read.add(str(paper_evidence))
    original = w_deliver.manuscript_revision(st)["revision"]
    original_evidence = w_deliver.review_evidence_manifest(st)
    st.files_read.clear()  # resume restores hooks, not generic read-before-edit memory
    assert w_deliver.manuscript_revision(st)["revision"] == original
    (mdir / "main.aux").write_text("compiler noise")
    (paper_dir(st) / "author_notes.md").write_text("Notes do not enter the PDF")
    (st.project_worktree / "unread.txt").write_text("unread")
    assert w_deliver.manuscript_revision(st)["revision"] == original
    for p in [next((mdir / "sections").glob("*.tex")), mdir / "refs.bib",
              next((mdir / "figures").glob("*")), local_data, local_image, custom_data]:
        before = p.read_bytes()
        p.write_bytes(before + b"\nchanged")
        assert w_deliver.manuscript_revision(st)["revision"] != original
        p.write_bytes(before)
    for p in [derived, paper_evidence, evidence]:
        before = p.read_bytes()
        p.write_bytes(before + b"\nchanged")
        assert w_deliver.manuscript_revision(st)["revision"] == original
        assert w_deliver.review_evidence_manifest(st, original_evidence)["revision"] != original_evidence["revision"]
        p.write_bytes(before)
    evidence.unlink()
    assert w_deliver.manuscript_revision(st)["revision"] == original
    assert w_deliver.review_evidence_manifest(st, original_evidence)["revision"] != original_evidence["revision"]


@pytest.mark.parametrize("changed", ["source", "pdf", "pages", "evidence"])
def test_read_pages_rejects_stale_version(tmp_path, changed):
    st = _state(tmp_path)
    evidence = st.project_worktree / "evidence.json"
    evidence.write_text("{}"); st.files_read.add(str(evidence))
    _rendered(st)
    original_evidence = w_deliver.review_evidence_manifest(st)
    assert asyncio.run(w_render._read_pages(st))["status"] == "success"
    path = {"source": next((paper_dir(st) / "manuscript" / "sections").glob("*.tex")),
            "pdf": paper_dir(st) / "manuscript.pdf", "pages": paper_dir(st) / "pages.txt", "evidence": evidence}[changed]
    path.write_bytes(path.read_bytes() + b"changed")
    assert asyncio.run(w_render._read_pages(st))["status"] == ("success" if changed == "evidence" else "error")
    if changed == "evidence":
        assert w_deliver.review_evidence_manifest(st, original_evidence)["revision"] != original_evidence["revision"]


def test_read_pages_has_an_end_and_never_claims_to_see_layout(tmp_path):
    st = _state(tmp_path)
    last = "实验结果 αβ\n" * 400
    render = _rendered(st, "first\fsecond\fthird\ffourth\f" + last)

    def read(**kwargs):
        return asyncio.run(w_render._read_pages(st, max_chars=2000, **kwargs))

    first = read(pages=[5])
    assert first["truncated"] and first["next_offset"] == len(first["text"]) == 2000
    tail = read(pages=[5], offset=first["next_offset"])
    assert first["text"] + tail["text"] == f"===== 第 5 页 =====\n{last}"
    assert tail["pages"] == [5] and tail["n_pages"] == 5
    assert not tail["truncated"] and tail["next_offset"] is None
    assert tail["pdf_sha256"] == render["pdf_sha256"] and tail["visual_review"] == "unverified"
    assert read(pages=[5, 6])["status"] == "error"


def test_staging_refreshes_same_named_source_figure_and_registers_dependency(tmp_path):
    st = _state(tmp_path)
    source = next((st.project_worktree / "figures").glob("*.pdf"))
    outline = {"figures": [{"file": source.name}]}
    asyncio.run(w_render._stage_figures(st, outline))
    dst = paper_dir(st) / "manuscript" / "figures" / source.name
    assert dst.read_bytes() == source.read_bytes()
    before = w_deliver.manuscript_revision(st)["revision"]
    evidence_before = w_deliver.review_evidence_manifest(st)
    source.write_bytes(source.read_bytes() + b"\n% source revised")
    assert w_deliver.manuscript_revision(st)["revision"] == before
    assert w_deliver.review_evidence_manifest(st, evidence_before)["revision"] != evidence_before["revision"]
    asyncio.run(w_render._stage_figures(st, outline, refresh_figures=True))
    assert dst.read_bytes() == source.read_bytes()
    assert str(source.resolve()) in st.hook_state["writing_figure_source_paths"]


def test_native_review_binds_real_snapshot_and_ready_delivery(tmp_path, monkeypatch):
    st = _state(tmp_path)
    render = _rendered(st)
    calls = _native_reviewer(st, monkeypatch)
    review = asyncio.run(w_referee._referee_review(st, focus="Check the effect size"))
    assert review["status"] == "success", review
    assert not review["review_observations"]
    assert calls[0]["node_type"] == "_reviewer"
    snapshot = st.read_artifact(calls[0]["node_inputs"]["artifact_id"])
    assert snapshot["metadata"]["deliverable"] is False
    assert snapshot["metadata"]["bibliography_verification"]
    assert snapshot["metadata"]["source_revision"] == render["source_revision"]
    result = asyncio.run(w_deliver._submit_manuscript(st))
    assert result["status"] == "success", result
    assert result["quality_status"] == "draft"
    decision = _completion(st)
    assert not decision["observations"] and "task_outcome" not in decision
    section = next((paper_dir(st) / "manuscript" / "sections").glob("*.tex"))
    section.write_bytes(section.read_bytes() + b"\n% edited after submission")
    assert _completion(st)["observations"]


@pytest.mark.parametrize("concern", ["critical", "major"])
def test_favourable_verdict_cannot_erase_consequential_concerns(tmp_path, monkeypatch, concern):
    st = _state(tmp_path); _rendered(st)
    _native_reviewer(st, monkeypatch, concern=concern)
    review = asyncio.run(w_referee._referee_review(st))
    assert review["status"] == "success" and review["review_observations"]
    assert asyncio.run(w_deliver._submit_manuscript(st))["status"] == "success"
    draft = asyncio.run(w_deliver._submit_manuscript(st, quality_status="needs_research", reason="The key comparison has not been run"))
    assert draft["status"] == "success" and "task_outcome" not in draft
    assert draft["known_gaps"]
    assert "task_outcome" not in _completion(st)


def test_low_scores_are_not_truth_and_missing_actual_vision_remains_draft(tmp_path, monkeypatch):
    st = _state(tmp_path); _rendered(st)
    _native_reviewer(st, monkeypatch, verdict="approve_with_revisions", score=2, visual=False,
                     unverified=["No visual page input was available; figure legibility was not inspected"])
    review = asyncio.run(w_referee._referee_review(st))
    assert review["status"] == "success" and not review["review_observations"]
    assert review["unverified_checks"] and review["visual_review"] == "unverified"
    result = asyncio.run(w_deliver._submit_manuscript(st))
    assert result["status"] == "success" and any("unverified" in gap for gap in result["known_gaps"])
    result = asyncio.run(w_deliver._submit_manuscript(st, quality_status="draft", reason="Current PDF has not been visually inspected"))
    assert result["status"] == "success" and result["quality_status"] == "draft"
    delivered = st.read_artifact(result["artifact"]["id"])
    assert delivered["metadata"]["referee_scores"]["writing_quality"] == 2


@pytest.mark.parametrize("score", [0, 6, 3.5, True, "4"])
def test_review_score_must_be_a_one_to_five_integer(score):
    report = {"native_verdict": "approve", "scores": {k: 4 for k in w_deliver.SCORE_DIMENSIONS},
              "recommended_action": {"action": "proceed"}}
    report["scores"]["writing_quality"] = score
    assert any("writing_quality" in problem for problem in w_deliver.review_consistency(report))


def test_reviewer_additional_sources_are_observations_without_a_read_ritual_gate(tmp_path, monkeypatch):
    st = _state(tmp_path)
    evidence = st.project_worktree / "new_measurements.json"
    evidence.write_text('{"effect": 3}')
    _rendered(st)
    _native_reviewer(st, monkeypatch, borrowed=evidence)
    review = asyncio.run(w_referee._referee_review(st))
    assert review["status"] == "success" and review["reviewer_additional_sources"][0]["path"] == evidence.name
    assert "after review" in review["reviewer_additional_sources"][0]["limitation"]
    assert evidence.name not in st.hook_state.get("writing_evidence_paths", [])
    assert str(evidence) not in st.files_read
    assert asyncio.run(w_deliver._submit_manuscript(st))["status"] == "success"
    st.files_read.add(str(evidence))  # author's explicit read, not the reviewer's
    _rendered(st)
    review = asyncio.run(w_referee._referee_review(st))
    assert review["status"] == "success" and not review["reviewer_additional_sources"]


def test_reviewer_has_real_original_source_reader():
    from core.loader import load_harness
    assert "read_writing_source" in load_harness("_reviewer").tools


def test_reviewer_author_documents_and_project_readme_are_not_borrowed_science(tmp_path):
    st = _state(tmp_path); render = _rendered(st)
    child = State(run_id="reviewer", node_type="_reviewer", root=st.root.parent / "reviewer")
    paths = [paper_dir(st) / "author_notes.md", paper_dir(st) / "pages.txt", paper_dir(st) / "brief.yaml",
             st.project_worktree / "README.md"]
    paths[-1].write_text("Project navigation")
    for path in paths:
        child.append_transcript("tool_result", name="read_file", content=json.dumps({"status": "success", "path": str(path)}))
    assert not w_deliver.reviewer_source_audit(st, "reviewer", render["source_manifest"])


def test_native_pause_bubbles_then_collects_original_child_without_new_dispatch(tmp_path, monkeypatch):
    st = _state(tmp_path); _rendered(st)
    st.hook_state["_current_tool_call_id_being_executed"] = "review-call"
    native_calls = _native_reviewer(st, monkeypatch)
    complete_native = w_referee._run_node_tool
    launches = []

    async def pause_once(state, **kwargs):
        launches.append(kwargs)
        return {"status": "pause", "child_run_id": "reviewer", "child_node_type": "_reviewer",
                "pause_event": {"question": "Clarify the intended scope"}}

    monkeypatch.setattr(w_referee, "_run_node_tool", pause_once)
    result = asyncio.run(w_referee._referee_review(st))
    assert result["status"] == "pause"
    attempt = st.hook_state["writing_active_review"]
    assert read_json(paper_dir(st) / "referee_report.json")["status"] == "pending"
    assert asyncio.run(w_referee._referee_review(st))["status"] == "pause"
    assert len(launches) == 1
    finished = asyncio.run(complete_native(st, node_type="_reviewer", node_inputs=attempt["node_inputs"],
                                          forward_artifact_ids=[attempt["subject_artifact_id"]]))
    summary = st.root.parent / "reviewer" / "summary.json"
    summary.parent.mkdir(parents=True, exist_ok=True)
    summary.write_text(json.dumps({"status": "completed", "artifacts": finished["all_child_artifacts"]}))
    collected = asyncio.run(w_referee._referee_review(st))
    assert collected["status"] == "success" and collected["subject_artifact_id"] == attempt["subject_artifact_id"]
    assert len(launches) == 1 and len(native_calls) == 1
    assert "writing_active_review" not in st.hook_state


def test_interrupted_dispatch_reuses_same_subject_on_same_tool_call(tmp_path, monkeypatch):
    st = _state(tmp_path); _rendered(st)
    st.hook_state["_current_tool_call_id_being_executed"] = "review-call"
    calls = _native_reviewer(st, monkeypatch)
    complete_native = w_referee._run_node_tool

    async def interrupt(state, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(w_referee, "_run_node_tool", interrupt)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(w_referee._referee_review(st))
    original = st.hook_state["writing_active_review"]["subject_artifact_id"]
    monkeypatch.setattr(w_referee, "_run_node_tool", complete_native)
    result = asyncio.run(w_referee._referee_review(st))
    assert result["status"] == "success" and result["subject_artifact_id"] == original
    assert calls[0]["node_inputs"]["artifact_id"] == original
    assert st.hook_state["writing_referee_rounds"] == 1


def test_editing_local_report_cannot_forge_native_approval(tmp_path, monkeypatch):
    st = _state(tmp_path); _rendered(st)
    _native_reviewer(st, monkeypatch, verdict="block", concern="critical")
    asyncio.run(w_referee._referee_review(st))
    path = paper_dir(st) / "referee_report.json"
    report = read_json(path)
    report.update(native_verdict="approve", concerns=[], comments=[])
    write_json(st, path, report)
    result = asyncio.run(w_deliver._submit_manuscript(st))
    assert result["status"] == "success"
    metadata = st.read_artifact(result["artifact"]["id"])["metadata"]
    assert metadata["review_status"] == "unverified" and "native_review" not in metadata
    assert any("原生凭证不一致" in gap for gap in result["known_gaps"])


def test_native_review_rejects_edit_during_child_run_and_has_no_three_round_limit(tmp_path, monkeypatch):
    st = _state(tmp_path); _rendered(st)
    st.hook_state["writing_referee_rounds"] = 3
    p = next((paper_dir(st) / "manuscript" / "sections").glob("*.tex"))
    _native_reviewer(st, monkeypatch, mutate=lambda: p.write_bytes(p.read_bytes() + b"changed"))
    result = asyncio.run(w_referee._referee_review(st))
    assert result["round"] == 4 and result["status"] == "error"


def test_paper_files_and_forged_delivery_json_do_not_complete_task(tmp_path):
    from core.project_workspace import ProjectWorkspaceError
    st = _state(tmp_path); _rendered(st)
    report = paper_dir(st) / "delivery_report.json"
    claimed = {"quality_status": "ready", "task_outcome": "success"}
    with pytest.raises(ProjectWorkspaceError):
        write_json(st, report, claimed)
    # Imported historical workspaces can already contain such a file.
    report.write_text(json.dumps(claimed))
    assert _completion(st)["observations"]
    result = asyncio.run(w_deliver._submit_manuscript(st, force=True, reason="Independent review not yet completed"))
    assert result["status"] == "success" and result["quality_status"] == "draft"
    assert "task_outcome" not in _completion(st)


def test_svg_staging_reconverts_when_same_named_source_changes(tmp_path, monkeypatch):
    st = _state(tmp_path)
    source = st.project_worktree / "figures" / "new_diagnostic.svg"
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg"><text>first</text></svg>')
    calls = []

    async def convert(state, src, dst):
        calls.append(src.read_bytes())
        dst.write_bytes(b"%PDF-" + src.read_bytes())
        return {"status": "success"}

    monkeypatch.setattr(w_render, "_convert_svg", convert)
    outline = {"figures": [{"file": source.name}]}
    asyncio.run(w_render._stage_figures(st, outline))
    asyncio.run(w_render._stage_figures(st, outline))
    assert len(calls) == 1
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg"><text>revised</text></svg>')
    asyncio.run(w_render._stage_figures(st, outline))
    assert len(calls) == 2 and calls[1] != calls[0]


def test_assembly_preserves_declared_order_and_custom_parts(tmp_path):
    from nodes.writing.tools.w_common import load_genre, write_yaml
    from nodes.writing.tools.w_brief import load_brief
    st = _state(tmp_path)
    mdir = paper_dir(st) / "manuscript"
    (mdir / "sections" / "mechanism.tex").write_text("\\section{Mechanism}\nEvidence")
    write_yaml(st, paper_dir(st) / "outline.yaml", {"parts": [{"id": x} for x in ["abstract", "mechanism", "results", "introduction"]]})
    main = w_render._assemble(st, load_brief(st), load_genre(load_brief(st)["genre"])).read_text()
    assert main.index("sections/mechanism") < main.index("sections/results") < main.index("sections/introduction")
    write_yaml(st, paper_dir(st) / "outline.yaml", {"parts": [{"id": "../../escape"}]})
    with pytest.raises(ValueError, match="不安全"):
        w_render._assemble(st, load_brief(st), load_genre(load_brief(st)["genre"]))


@pytest.mark.parametrize("edit_during_compile", [False, True])
def test_render_binds_normalized_sources_and_rejects_compile_races(tmp_path, monkeypatch, edit_during_compile):
    from shared.tools.library import latex
    st = _state(tmp_path)

    async def compile_pdf(state, **kwargs):
        assert (paper_dir(state) / "manuscript" / "main.tex").is_file()
        if edit_during_compile:
            section = next((paper_dir(state) / "manuscript" / "sections").glob("*.tex"))
            section.write_bytes(section.read_bytes() + b"\n% concurrent author edit")
        output = state.root / "compiled.pdf"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"%PDF-1.4 fixture")
        return {"status": "success", "pdf_path": str(output)}

    monkeypatch.setattr(latex, "_compile_latex", compile_pdf)
    monkeypatch.setattr(w_render, "_pdf_pages", lambda pdf: ["Rendered fixture"])
    monkeypatch.setattr(w_render, "hard_lines", lambda *a: {"passed": True})
    result = asyncio.run(w_render._render_manuscript(st))
    assert result["status"] == ("error" if edit_during_compile else "success")
    if not edit_during_compile:
        assert result["source_revision"] == w_deliver.manuscript_revision(st)["revision"]
        assert not w_deliver.render_freshness(st, result)
        assert result["render_run_id"] == st.run_id
        observed = _completion(st)
        assert observed["registration"] is None  # no submit operation was needed
        assert any(item["kind"] == "source" for item in observed["available_files"])
        assert any(item["kind"] == "pdf" and item["basis"] == "current_render"
                   and item["sha256"] == result["pdf_sha256"] for item in observed["available_files"])


@pytest.mark.parametrize("genre,minimum", [("sci_article_en", 0), ("nature_article", 0), ("sci_article_zh", 0)])
def test_empty_bibliography_obeys_declared_minimum_and_citation_closure(tmp_path, genre, minimum):
    from nodes.writing.tools.w_common import write_yaml
    from nodes.writing.tools.w_brief import load_brief
    st = _state(tmp_path)
    brief = load_brief(st); brief["genre"] = genre
    write_yaml(st, paper_dir(st) / "brief.yaml", brief)
    mdir = paper_dir(st) / "manuscript"
    (mdir / "refs.bib").write_text("")
    for section in (mdir / "sections").glob("*.tex"):
        section.write_text("No citations in this narrow working draft.")
    result = w_render.hard_lines(st, ["Working draft"], "")["H5_bibliography"]
    assert result["minimum_entries"] == minimum
    assert result["passed"]  # Reference quotas are advisory, not citation validity.
    (mdir / "sections" / "results.tex").write_text(r"An unsupported citation \cite{missing}.")
    result = w_render.hard_lines(st, ["Working draft"], "")["H5_bibliography"]
    assert not result["passed"] and result["unknown_cites"] == ["missing"]


@pytest.mark.parametrize("quality", ["draft", "needs_research"])
def test_real_failed_render_can_deliver_explicit_source_only_without_reusing_old_pdf(tmp_path, monkeypatch, quality):
    from shared.tools.library import latex
    st = _state(tmp_path)
    old_render = _rendered(st)

    async def unavailable(*args, **kwargs):
        return {"status": "error", "error": "Compiler unavailable in this environment",
                "error_code": "toolchain_missing", "latex_errors": [], "recovery": "Deliver a labelled source draft"}

    monkeypatch.setattr(latex, "_compile_latex", unavailable)
    failed = asyncio.run(w_render._render_manuscript(st))
    assert failed["status"] == "error" and failed["error_code"] == "toolchain_missing"
    assert asyncio.run(w_deliver._submit_manuscript(st, quality_status="ready"))["delivery_format"] == "source_only"
    result = asyncio.run(w_deliver._submit_manuscript(st, quality_status=quality, source_only=True,
                         reason="The LaTeX compiler is unavailable; this is an unrendered source handoff"))
    assert result["status"] == "success" and result["delivery_format"] == "source_only"
    assert result["pdf_path"] is None and "task_outcome" not in result
    record = st.read_artifact(result["artifact"]["id"])
    metadata = record["metadata"]
    assert metadata["pdf_path"] is None and metadata["pdf_sha256"] is None
    assert metadata["referee_verdict"] is None and metadata["critique_artifact_id"] is None
    assert metadata["render_status"] == "error" and "unavailable" in metadata["render_error"]
    assert read_json(paper_dir(st) / "render_report.json")["status"] == "error"
    assert Path(old_render["pdf_path"]).is_file()  # exists, but explicitly not handed off
    decision = _completion(st)
    assert not decision["observations"] and "task_outcome" not in decision
    assert decision["pdf_sha256"] is None


@pytest.mark.parametrize("changed", ["source", "evidence", "notes"])
def test_source_only_completion_still_requires_current_sources_dependencies_and_notes(tmp_path, changed):
    st = _state(tmp_path); _rendered(st)
    evidence = st.project_worktree / "measurements.json"
    evidence.write_text('{"n": 1}'); st.files_read.add(str(evidence))
    write_json(st, paper_dir(st) / "render_report.json", {"status": "error", "error": "Compiler unavailable"})
    result = asyncio.run(w_deliver._submit_manuscript(st, quality_status="draft", source_only=True, reason="Source draft"))
    assert result["status"] == "success" and not _completion(st)["observations"]
    path = {"source": next((paper_dir(st) / "manuscript" / "sections").glob("*.tex")),
            "evidence": evidence, "notes": paper_dir(st) / "author_notes.md"}[changed]
    path.write_bytes(path.read_bytes() + b"\nchanged")
    assert bool(_completion(st)["observations"]) == (changed != "evidence")


def test_source_only_requires_nonempty_actual_latex_and_explicit_quality_reason(tmp_path):
    st = _state(tmp_path); _rendered(st)
    assert asyncio.run(w_deliver._submit_manuscript(st, source_only=True))["status"] == "success"
    assert asyncio.run(w_deliver._submit_manuscript(st, quality_status="draft", source_only=True))["status"] == "success"
    for path in (paper_dir(st) / "manuscript").rglob("*.tex"):
        path.write_text("")
    result = asyncio.run(w_deliver._submit_manuscript(st, quality_status="draft", source_only=True, reason="Unrendered"))
    assert result["status"] == "error" and "nonempty LaTeX" in result["error"]



def test_grade_only_does_not_report_a_requested_escalation():
    opinion = {"verdict": "major_concerns", "concerns": [], "recommended_action": {}}
    assert w_deliver.review_consistency(opinion) == ["独立审读结论是 major_concerns"]
    for action in ("redirect_upstream", "escalate_to_human", "abort"):
        assert any("介入" in issue for issue in w_deliver.review_consistency(
            {**opinion, "recommended_action": {"action": action}}))


def test_locate_printed_claims_uses_case_insensitive_literals_across_line_breaks(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    from nodes.writing.tools.w_common import paper_dir
    folder = paper_dir(state)
    text = "Method 1.37% versus 1x37%.\nThe effect\nsize was small.\fLast page repeats 1.37% twice: 1.37%."
    (folder / "pages.txt").write_text(text)
    from nodes.writing.tools.w_deliver import file_sha
    report = json.loads((folder / "render_report.json").read_text())
    report["pages_sha256"] = file_sha(folder / "pages.txt")
    (folder / "render_report.json").write_text(json.dumps(report))
    result = asyncio.run(w_render._read_pages(state, phrases=["1.37%", "effect size", "absent"]))
    assert result["status"] == "success" and result["pdf_sha256"] == report["pdf_sha256"]
    first, second, absent = result["matches"]
    assert first["pages"] == [{"page": 1, "count": 1}, {"page": 2, "count": 2}]
    assert second["sample_passages"][0]["page"] == 1 and not absent["pages"]
    assert result["visual_review"] == "unverified"
    (folder / "pages.txt").write_text("Stale text")
    assert asyncio.run(w_render._read_pages(state, phrases=["stale"]))["status"] == "error"
