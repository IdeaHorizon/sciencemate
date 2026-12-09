"""Scope reduces repeated work while retaining actual unreviewed science and bytes."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import pytest

from core.review_revision import prepare_revision_context, validate_review_references
from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _finish, _reviewer, _scope
from nodes.writing.tools import w_referee
from nodes.writing.tools.w_author import build_final_claim_targets
from nodes.writing.tools.w_common import paper_dir, manuscript_dir, read_json
from nodes.writing.tools.w_deliver import manuscript_content, review_evidence_manifest, review_binding_errors, _submit_manuscript
from nodes.writing.tools.w_review_scope import build_review_request, _file_changes


def test_figure_record_follows_printed_bytes_across_authors(tmp_path, monkeypatch):
    from core.state import State
    from nodes.writing.tools import w_deliver

    author = _bound_author(tmp_path)
    root = author.project_worktree
    specialist = State(run_id="figs", node_type="postprocess", root=tmp_path / "figs",
                       project_worktree=root, workspace_root=root / "figures",
                       workspace_records_dir=root / "figures")
    digest = "sha256:" + hashlib.sha256(b"original plot").hexdigest()
    metadata = {"record": "rendered_figure", "files": [{"path": "figures/original.pdf", "content_hash": digest}]}
    note = specialist.save_artifact("figure", "selected", "Both axes are logarithmic.", metadata=metadata)
    specialist.save_artifact("figure", "other", "Not included.", metadata={
        **metadata, "files": [{"content_hash": "sha256:" + "0" * 64}]})
    manifest = {"dependency_mode": "tex_recorder", "files": [
        {"path": "paper/template/renamed.pdf", "sha256": digest}]}
    monkeypatch.setattr(w_deliver, "manuscript_revision", lambda state: manifest)
    before = review_evidence_manifest(author)
    path = specialist.find_artifact_path(note["id"])
    rel = path.relative_to(root).as_posix()
    assert rel in {row["path"] for row in before["files"]}
    assert not any("figure__other" in row["path"] for row in before["files"])
    fresh = State(run_id="caption", node_type="writing", root=tmp_path / "caption",
                  project_worktree=root, workspace_root=root / "paper", workspace_records_dir=root / "paper")
    for reads in ([str(path)], []):
        fresh.files_read = set(reads)
        assert not _file_changes(before, review_evidence_manifest(fresh))
    specialist.save_artifact("figure", "selected", "Only the vertical axis is logarithmic.", metadata=metadata)
    changed, = _file_changes(before, review_evidence_manifest(fresh))
    assert (changed["path"], changed["change"]) == (rel, "modified")
    manifest["dependency_mode"] = "project_fallback"
    assert rel not in {f["path"] for f in review_evidence_manifest(fresh)["files"]}
    manifest["dependency_mode"] = "tex_recorder"
    manifest["files"].clear()
    removed, = _file_changes(before, review_evidence_manifest(fresh))
    assert (removed["path"], removed["change"]) == (rel, "removed")


@pytest.mark.parametrize("scope,kind", [("auto", "full"), ("focused", "focused")])
def test_actual_reviewer_hint_respects_full_priority_and_explicit_local_task(tmp_path, monkeypatch, scope, kind):
    from shared.tools.builtin import _read_artifact

    author = _bound_author(tmp_path)
    _rendered(author)
    draft = asyncio.run(_submit_manuscript(author, quality_status="draft", reason="Awaiting independent review"))
    calls = _native_reviewer(author, monkeypatch)
    result = asyncio.run(w_referee._referee_review(author, scope=scope,
        focus="Check this one definition", paths=["paper/manuscript/sections/results.tex"]))
    assert result["status"] == "success" and result["review_request"]["kind"] == kind
    assert result["full_scope_opinion_received"] == (kind == "full")
    assert "whole_paper_read" not in result
    hint = calls[0]["node_inputs"]["rubric_hint"]
    # A reviewer following the attachment instruction must land directly on the
    # ZIP this reader receives, without paging through the entire evidence catalog.
    assert 'metadata_key="reader_package"' in hint
    assert "先 read_artifact 读取当前源码快照及 metadata" not in hint
    subject_id = calls[0]["node_inputs"]["artifact_id"]
    window = asyncio.run(_read_artifact(author, subject_id, metadata_key="reader_package"))
    assert window["status"] == "success" and window["next_offset"] is None
    package = json.loads(window["content"])
    assert package["artifact_id"] == draft["artifact"]["id"]
    assert package["sha256"] == draft["reader_package"]["sha256"]
    if kind == "full":
        assert "先用read_argument_context完整读实际冻结稿" in hint
    else:
        assert "先用read_argument_context完整读实际冻结稿" not in hint
        assert "不要求先读无关全文" in hint


def test_missing_historical_manifest_is_unknown_rather_than_all_current_files_new():
    assert _file_changes(None, {"files": [{"path": "actual-data.csv", "sha256": "a" * 64}]}) == []
    assert _file_changes({"files": [{"path": "actual-data.csv", "sha256": "a" * 64}]},
        {"files": [{"path": "actual-data.csv", "sha256": None}]})[0]["change"] == "unavailable"
    assert _file_changes({"observation_status": "unavailable"},
        {"files": [{"path": "actual-data.csv", "sha256": "a" * 64}]}) == []
    unknown = {"files": [{"path": "actual-data.csv", "sha256": None}]}
    assert _file_changes(unknown, unknown)[0]["change"] == "unavailable"
    assert _file_changes({"observation_status": {"invalid": True}, "files": []}, unknown) == []
    assert _file_changes({"files": [{"path": "x", "sha256": {"invalid": True}}]}, unknown) == []


def test_focus_selects_navigation_without_hiding_other_claims_or_requiring_valid_ids(tmp_path):
    author = _bound_author(tmp_path)
    render = _rendered(author)
    targets = build_final_claim_targets(author, render=render)
    path = "paper/manuscript/sections/results.tex"
    request = build_review_request(author, scope="focused", focus="Check the comparison denominator",
        paths=[path, "missing-source.tex", "/outside/secret.tex"], target_ids=["unknown-target"],
        targets=targets, render=render, evidence=review_evidence_manifest(author),
        revision_context=None, snapshot_dir=paper_dir(author) / "review_snapshots" / "scope", content=manuscript_content(author))
    assert request["kind"] == "focused"
    assert request["requested_target_ids"]
    assert all((row["location"]["path"] == path) for row in targets
               if row["target_id"] in request["requested_target_ids"])
    assert request["all_current_target_ids"] == [row["target_id"] for row in targets]
    assert set(request["unmatched_paths"]) == {"missing-source.tex", "/outside/secret.tex"}
    assert request["unmatched_target_ids"] == ["unknown-target"]
    assert request["revision_delta"] is None


def test_real_native_revision_records_exact_source_and_evidence_changes_without_carrying_approval(tmp_path):
    author = _bound_author(tmp_path)
    render = _rendered(author)
    old_source = author.project_worktree / "sources" / "first-reader.txt"
    old_source.write_text("Still present in the project when another reader takes over.")
    author.files_read.add(str(old_source))
    evidence = review_evidence_manifest(author)
    original = manuscript_content(author)
    previous = author.save_artifact("manuscript", "scope_prior", original, metadata={
        "deliverable": False, "pdf_path": render["pdf_path"], "source_revision": render["source_revision"],
        "source_manifest": render["source_manifest"], "evidence_manifest": evidence,
        "manuscript_scope": _scope(author)})
    critique_id, _, _ = _finish(_reviewer(author), previous)
    # Same manuscript, genuinely different previously inspected evidence: a
    # narrow text diff must not hide the need to revisit unchanged conclusions.
    snapshot = paper_dir(author) / "review_snapshots" / "delta"
    context = prepare_revision_context(author, scope=_scope(author), snapshot_dir=snapshot,
                                       previous_critique_id=critique_id)
    original_bytes = old_source.read_bytes()
    old_source.write_text("The verified denominator changed from four to eight.")
    reread = build_review_request(author, focus="", paths=[], target_ids=[],
        targets=build_final_claim_targets(author, render=render), render=render,
        evidence=review_evidence_manifest(author), revision_context=context,
        snapshot_dir=snapshot, content=original)
    assert reread["revision_delta"]["affected_target_ids"] == []
    assert reread["revision_delta"]["prior_evidence_changed_or_unavailable"] == ["sources/first-reader.txt"]
    assert reread["requested_target_ids"] == reread["all_current_target_ids"] != []
    old_source.write_bytes(original_bytes)
    # A real changed source and a newly consulted data file both matter, even
    # when the request selects only the revised conclusion passage.
    section = manuscript_dir(author) / "sections" / "discussion.tex"
    section.write_text(section.read_text() + "\nThe denominator is four independent systems.\n")
    source = author.project_worktree / "sources" / "new-denominator.txt"
    source.write_text("Four systems, not four repeated measurements.\n")
    author.files_read.add(str(source))
    author.files_read.discard(str(old_source))
    author.hook_state["writing_evidence_paths"].remove("sources/first-reader.txt")
    current = _rendered(author)
    current_evidence = review_evidence_manifest(author)
    request = build_review_request(author, focus="Does the revised interpretation use the correct independent unit?",
        paths=["paper/manuscript/sections/discussion.tex"], target_ids=None,
        targets=build_final_claim_targets(author, render=current), render=current, evidence=current_evidence,
        revision_context=context, snapshot_dir=paper_dir(author) / "review_snapshots" / "delta", content=manuscript_content(author))
    delta = request["revision_delta"]
    assert any(row["path"].endswith("discussion.tex") and row["change"] == "modified" for row in delta["compilation_inputs"])
    changes = {r["path"]: r for r in delta["observed_evidence"]}
    assert changes["sources/new-denominator.txt"]["change"] == "newly_observed"
    previous_file = changes["sources/first-reader.txt"]
    assert previous_file["change"] == "not_observed_this_round"
    assert previous_file["before_sha256"] == "sha256:" + hashlib.sha256(old_source.read_bytes()).hexdigest()
    # Dropped from the reading list is not a deletion. If those previously
    # observed bytes really disappear, a focused request must disclose it.
    from nodes.writing.tools.w_review_scope import _changed_or_unavailable_evidence
    assert _changed_or_unavailable_evidence(author, delta["observed_evidence"]) == []
    old_source.unlink()
    assert _changed_or_unavailable_evidence(author, delta["observed_evidence"]) == [previous_file["path"]]
    diff = delta["source_diff"]
    assert hashlib.sha256(Path(diff["path"]).read_bytes()).hexdigest() == diff["sha256"]
    assert "+The denominator is four independent systems." in Path(diff["path"]).read_text()
    # The scope request is bound into the native review but does not fill any
    # scientific checks. A favourable scoped opinion remains incomplete.
    subject = author.save_artifact("manuscript", "scope_current", manuscript_content(author), metadata={
        "deliverable": False, "pdf_path": current["pdf_path"], "source_revision": current["source_revision"],
        "revision_context": context, "review_request": request,
        "final_claim_targets": build_final_claim_targets(author, render=current), "manuscript_scope": _scope(author)})
    _, record, native = _finish(_reviewer(author), subject, "scoped_opinion")
    assert native["review_request"] == request == record["metadata"]["review_request"]
    assert record["metadata"]["review_incomplete"]
    assert native["final_claim_coverage"]["unchecked"]
    assert any("Focused review" in message for message in native["advisories"])
    assert not any(message.startswith("Current final-claim targets not assessed:") for message in native["advisories"])
    assert not validate_review_references(author, native)
    Path(diff["path"]).write_text("Changed immutable delta after the review.\n")
    assert any("frozen revision dialogue" in item for item in validate_review_references(author, native))


def test_normal_dispatch_and_export_preserve_scoped_native_request_and_reject_cache_inflation(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    _rendered(author)
    _native_reviewer(author, monkeypatch)
    result = asyncio.run(w_referee._referee_review(author, scope="focused", focus="Inspect the comparison denominator", paths=["paper/manuscript/sections/results.tex"]))
    assert result["status"] == "success", result
    assert result["review_request"]["kind"] == "focused"
    report = read_json(paper_dir(author) / "referee_report.json")
    render = read_json(paper_dir(author) / "render_report.json")
    assert not asyncio.run(review_binding_errors(author, report, render))
    exported = asyncio.run(_submit_manuscript(author))
    assert exported["status"] == "success", exported
    assert author.read_artifact(exported["artifact"]["id"])["metadata"]["review_request"] == result["review_request"]
    summary = exported["review_summary"]
    assert summary["binding"] == "bound" and summary["requested_scope"] == "focused"
    assert summary["review_incomplete"] == result["review_incomplete"]
    coverage = result.get("final_claim_coverage") or {}
    assert summary["unchecked_targets"] == (len(coverage["unchecked"]) if "unchecked" in coverage else None)
    assert read_json(paper_dir(author) / "delivery_report.json")["review_summary"] == summary
    report["review_request"]["kind"] = "full"
    assert any("review_request" in item for item in asyncio.run(review_binding_errors(author, report, render)))


def test_unchanged_pdf_cannot_extend_attachment_review_to_a_different_zip(tmp_path, monkeypatch):
    from nodes.writing.tools import w_deliver

    author = _bound_author(tmp_path)
    render = _rendered(author)
    # The text attachment is part of the editable reader bundle, but the
    # compiler neither reads it nor changes any printed manuscript page.
    monkeypatch.setattr(w_deliver, "manuscript_revision", lambda _state: render["source_manifest"])
    attachment = manuscript_dir(author) / "reader-only.txt"
    attachment.write_text("Reader supplement", encoding="utf-8")
    reviewed = asyncio.run(_submit_manuscript(author))
    _native_reviewer(author, monkeypatch)
    opinion = asyncio.run(w_referee._referee_review(author))
    assert opinion["status"] == "success"
    same = asyncio.run(_submit_manuscript(author))
    assert same["review_summary"]["reader_package"]["status"] == "bound"
    attachment.unlink()
    changed = asyncio.run(_submit_manuscript(author))
    package = changed["review_summary"]["reader_package"]
    assert changed["build_id"] == same["build_id"]
    assert changed["review_status"] == "bound"
    assert package == {"status": "unverified",
                       "reviewed_sha256": reviewed["reader_package"]["sha256"],
                       "delivered_sha256": changed["reader_package"]["sha256"]}
    assert package["reviewed_sha256"] != package["delivered_sha256"]


def test_unedited_disputed_claim_survives_unrelated_review_until_evidenced_rebuttal(tmp_path):
    from core.tool_registry import execute
    from nodes.writing.tests.test_rebuttable_review import _call
    author = _bound_author(tmp_path)
    render = _rendered(author)
    targets = build_final_claim_targets(author, render=render)
    disputed = next(row for row in targets if row["location"]["path"].endswith("results.tex"))
    snapshot_dir = paper_dir(author) / "review_snapshots" / "followup"
    metadata = {"deliverable": False, "final_claim_targets": targets,
                "source_manifest": render["source_manifest"], "manuscript_scope": _scope(author)}
    subject = author.save_artifact("manuscript", "prior_results", manuscript_content(author), metadata=metadata)
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    finding = {"target_id": disputed["target_id"], "rationale": "The displayed sample and the cited population differ.",
               "status": "contradicted", "references": [{"path": disputed["location"]["path"]}]}
    first = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "Population mismatch", "claim_checks": [finding]}))
    assert first["status"] == "success", first

    def revision(identifier):
        return prepare_revision_context(author, scope=_scope(author), snapshot_dir=snapshot_dir,
                                        previous_critique_id=identifier)

    context = revision(first["artifact_id"])
    request = build_review_request(author, focus="", paths=[], target_ids=[], targets=targets, render=render,
        evidence={}, revision_context=context, snapshot_dir=snapshot_dir, content=manuscript_content(author))
    assert request["revision_delta"]["affected_target_ids"] == []
    assert disputed["target_id"] in request["requested_target_ids"]
    assert request["revision_delta"]["prior_findings"]["unchanged_disputed"][0]["prior_rationale"] == finding["rationale"]
    prior, = context["prior_concerns"]
    assert prior["contradicted_claim"]["target_id"] == disputed["target_id"] and not context["required_concern_ids"]
    # A previously saved v1 subject had no addressable concern for this check.
    # Its immutable dialogue must remain readable under the upgraded host.
    from core.review_revision import subject_context
    legacy_context = {**context, "schema_version": 1, "prior_concerns": []}
    legacy = author.save_artifact("manuscript", "legacy_subject", manuscript_content(author),
                                  metadata={**metadata, "revision_context": legacy_context})
    assert subject_context(author, legacy["id"])[1] == legacy_context
    # A later opinion about different material still permits delivery. The
    # evidence-backed objection retains its exact origin in the next dialogue.
    current = author.save_artifact("manuscript", "same_results", manuscript_content(author),
                                   metadata={**metadata, "revision_context": context})
    second_id, _, _ = _finish(_reviewer(author), current, "other_opinion")
    later = revision(second_id)
    carried, = later["prior_concerns"]
    assert carried["contradicted_claim"] == prior["contradicted_claim"]
    third_scope = build_review_request(author, focus="", paths=[], target_ids=[], targets=targets, render=render,
        evidence={}, revision_context=later, snapshot_dir=snapshot_dir, content=manuscript_content(author))
    assert disputed["target_id"] in third_scope["requested_target_ids"]
    again = author.save_artifact("manuscript", "same_after_recount", manuscript_content(author),
                                 metadata={**metadata, "revision_context": later})
    evidence = author.project_worktree / "sources" / "recount.txt"
    evidence.write_text("Independent recount confirmed the published population.")
    referee = _reviewer(author)
    result = _call(referee, "record_revision_assessments", artifact_under_review=again["id"],
        revision_assessments=[{"prior_concern_id": carried["concern_id"], "disposition": "withdrawn",
                               "rationale": "The recount explains the apparent discrepancy.",
                               "references": [{"path": str(evidence)}]}])
    assert result["status"] == "success", result
    third_id, _, _ = _finish(referee, again, "recount_opinion")
    assert not revision(third_id)["prior_concerns"]


def test_graphic_selection_reaches_caption_and_cross_file_reference(tmp_path):
    author = _bound_author(tmp_path)
    root = author.project_worktree
    directory = manuscript_dir(author)
    directory.mkdir(parents=True, exist_ok=True)
    figure_source = directory / "illustration.tex"
    conclusion = directory / "conclusion.tex"
    figure_source.write_text(r"\begin{figure}\includegraphics*[width=\linewidth]{figure.v2}"
                             r"\caption{Count in the population.}\label{fig:count}\end{figure}")
    conclusion.write_text(r"The population in Fig.~\ref{fig:count} comprises both cohorts.")
    graphic = directory / "figure.v2.png"
    from PIL import Image
    Image.new("RGB", (8, 8)).save(graphic)
    files = [figure_source, conclusion, graphic]
    def render_inputs():
        return {"source_manifest": {"files": [{"path": f.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in files]}}
    render = render_inputs()
    targets = build_final_claim_targets(author, render=render)
    path = graphic.relative_to(root).as_posix()
    linked = [row for row in targets if path in row.get("figure_inputs", [])]
    assert {row["location"]["kind"] for row in linked} >= {"caption", "conclusion"}
    request = build_review_request(author, scope="focused", focus="", paths=[path], target_ids=[],
        targets=targets, render=render, evidence={}, revision_context=None,
        snapshot_dir=paper_dir(author) / "review_snapshots", content="")
    assert not request["unmatched_paths"]
    assert set(request["requested_target_ids"]) == {row["target_id"] for row in linked}
    previous = author.save_artifact("manuscript", "figure_subject", figure_source.read_text(),
        metadata={"deliverable": False, "source_manifest": render["source_manifest"], "manuscript_scope": _scope(author)})
    critique_id, _, _ = _finish(_reviewer(author), previous)
    snapshot = paper_dir(author) / "review_snapshots" / "graphic-only"
    context = prepare_revision_context(author, scope=_scope(author), snapshot_dir=snapshot, previous_critique_id=critique_id)
    Image.new("RGB", (8, 8), "blue").save(graphic)
    current = render_inputs()
    delta = build_review_request(author, focus="", paths=[], target_ids=[], targets=build_final_claim_targets(author, render=current),
        render=current, evidence={}, revision_context=context, snapshot_dir=snapshot, content=figure_source.read_text())
    assert [row["path"] for row in delta["revision_delta"]["compilation_inputs"]] == [path]
    assert set(delta["requested_target_ids"]) == {row["target_id"] for row in linked}
    # A duplicate basename in the compiler inputs cannot identify which image was used.
    other = directory / "alternative" / graphic.name
    other.parent.mkdir()
    other.write_bytes(graphic.read_bytes())
    render["source_manifest"]["files"].append({"path": other.relative_to(root).as_posix()})
    assert not any(row.get("figure_inputs") for row in build_final_claim_targets(author, render=render))


def test_printed_finding_binds_only_the_reviewers_observed_page_of_this_pdf(tmp_path):
    from core.tool_registry import execute
    author = _bound_author(tmp_path)
    render = _rendered(author)
    targets = build_final_claim_targets(author, render=render)
    subject = author.save_artifact("manuscript", "printed_subject", manuscript_content(author), metadata={
        "deliverable": False, "pdf_sha256": render["pdf_sha256"], "pdf_path": render["pdf_path"],
        "final_claim_targets": targets, "manuscript_scope": _scope(author)})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    inspection = {"completed": True, "visual_status": "observed", "inspection_id": "actual-page-inspection",
                  "wire_request_sha256": "a" * 64, "source_sha256": render["pdf_sha256"],
                  "images": [{"page": 1, "crop": [0, 0, 1, 0.5], "pixel_sha256": "b" * 64}]}
    reviewer.hook_state["visual_source_inspections"] = [inspection]
    evidence = {"inspection_id": inspection["inspection_id"], "page": 1}
    finding = {"target_id": targets[0]["target_id"], "rationale": "The printed heading matches this source passage.",
               "status": "supported", "references": [{"path": targets[0]["location"]["path"]}], "printed_evidence": evidence}
    from core.review_revision import claim_check
    for invalid in ({"page": 2}, {"inspection_id": "different"}):
        with pytest.raises(ValueError, match="No observed pixels"):
            claim_check(reviewer, subject["id"], {**finding, "printed_evidence": {**evidence, **invalid}})
    inspection["source_sha256"] = "c" * 64
    with pytest.raises(ValueError, match="No observed pixels"):
        claim_check(reviewer, subject["id"], finding)
    inspection["source_sha256"] = render["pdf_sha256"]
    with pytest.raises(ValueError, match="actual source"):
        claim_check(reviewer, subject["id"], {**finding, "references": []})
    # Report the real observation through the normal one-call reviewer entry.
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "I compared the rendered heading with the selected source.", "claim_checks": [finding]}))
    assert result["status"] == "success", result
    import json
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert native["final_claim_checks"][0]["printed_evidence"]["images"] == inspection["images"]
