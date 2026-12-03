"""Source/context/recovery contracts; these fixtures do not evaluate paper quality."""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import zipfile
from types import SimpleNamespace

from core.state import State
from nodes.writing.tools import w_author, w_deliver
from nodes.writing.tools.w_claims import build_final_claim_targets, read_claim_context


def _state(tmp_path):
    workspace = tmp_path / "project"
    paper = workspace / "paper"
    manuscript = paper / "manuscript"
    manuscript.mkdir(parents=True)
    state = State(run_id="author", node_type="writing", root=tmp_path / "runs" / "author",
                  project_worktree=workspace, workspace_root=paper)
    (manuscript / "main.tex").write_text(
        "\\documentclass{article}\n\\title{Measured \\emph{response}}\n"
        "% \\caption{Commented content is not a figure claim}\n"
        "\\begin{document}\n\\maketitle\n"
        "\\begin{abstract}The comparison uses seven independent batches.\\end{abstract}\n"
        "\\section{Results}\nThe response differs between the two supplied groups.\n\n"
        "\\begin{figure}\\caption{Ratio, with \\textbf{units} and 10\\% missing.}\\end{figure}\n"
        "\\begin{table}\\caption{Observed values}\\begin{tabular}{cc}Group & Value\\\\ A & 7\\end{tabular}\\end{table}\n"
        "\\section{Conclusion}\nThe inference is bounded to the observed conditions.\n\\end{document}\n")
    (paper / "argument.md").write_text("Current question: what changed between groups?")
    (workspace / "sources").mkdir()
    (workspace / "sources" / "records.csv").write_text("group,n\nA,7\nB,11\n")
    (paper / "analysis").mkdir()
    (paper / "analysis" / "result.txt").write_text("Comparison uses 7 and 11 observed batches; no replication inferred.")
    return state, paper, manuscript


def test_first_author_turn_can_inspect_context_before_any_scaffold_exists(tmp_path):
    from core.loop_hooks import HookContext
    from nodes.writing.hooks import _current_working_context

    workspace = tmp_path / "project"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    state = State(run_id="new-author", node_type="writing", root=tmp_path / "runs" / "new-author",
                  project_worktree=workspace, workspace_root=paper)
    assert build_final_claim_targets(state) == []
    message = _current_working_context(HookContext(SimpleNamespace(), state, [], 1))
    assert "Current Writing workspace" in message.content
    assert not (paper / "manuscript").exists()


def test_source_qualifications_survive_compact_author_context_and_follow_source_edits(tmp_path):
    from core.loop_hooks import HookContext
    from nodes.writing.hooks import _current_working_context

    state, paper, _ = _state(tmp_path)
    records = paper.parent / "sources"
    plan = records / "protocol.md"
    plan.write_text("# External cohort\nStatus: design draft; enrollment has not opened.")
    (records / "other_protocol.md").write_text("# Pilot cohort\nRegistered for the historical pilot only.")
    state.files_read.add(str(plan))
    state.hook_state["writing_research_guidance"] = ["x" * 30000]
    ctx = HookContext(SimpleNamespace(), state, [], 9)
    initial = _current_working_context(ctx).content
    assert "design draft; enrollment has not opened" in initial
    assert "Registered for the historical pilot only" in initial
    assert "study_record_openings" in initial and "context_truncated" in initial
    plan.write_text("# External cohort\nAmendment: the recruitment window changed.")
    refreshed = _current_working_context(ctx).content
    assert "the recruitment window changed" in refreshed
    assert "design draft; enrollment has not opened" not in refreshed


def test_targets_are_current_source_locations_not_a_fact_ledger(tmp_path):
    state, _, manuscript = _state(tmp_path)
    targets = build_final_claim_targets(state)
    kinds = {row["location"]["kind"] for row in targets}
    assert {"title", "abstract", "result_or_interpretation", "conclusion", "caption", "table"} <= kinds
    assert not any("Commented content" in row["text"] for row in targets)
    assert any(r"\textbf{units}" in row["text"] for row in targets if row["location"]["kind"] == "caption")
    for row in targets:
        source = state.project_worktree / row["location"]["path"]
        raw = source.read_bytes()
        assert row["source_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        assert source.read_text()[row["location"]["start_char"]:row["location"]["end_char"]] == row["text"]
    old = {row["id"] for row in targets}
    main = manuscript / "main.tex"
    main.write_text(main.read_text().replace("seven independent batches", "the supplied batches"))
    new = {row["id"] for row in build_final_claim_targets(state)}
    assert old != new
    assert old & new  # Unchanged target identities remain stable.


def test_author_and_analysis_read_cited_revision_and_can_choose_independent_evidence(tmp_path):
    from core.research_workspace import observe_review
    state, paper, _ = _state(tmp_path)
    raw = state.project_worktree / "sources/records.csv"
    fig = paper / "figure.png"
    fig.write_bytes(b"figure referenced for visual inspection only")
    def reference(path, location):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "location": location}
    refs = [reference(raw, "lines 2-3"), reference(fig, "panel B")]
    keys = observe_review(state, "receipt", "version", {"concerns": [{"concern_id": "A", "references": refs}]})
    for role in ("research", "analysis"):
        state.node_type = role
        result = read_claim_context(state, issue_key=keys["A"])
        assert result["status"] == "success" and result["targets"] and not result["reading_errors"]
        assert result["evidence"][0]["content"] == "A,7\nB,11\n"
        assert result["visual_sources"][0]["location"] == "panel B"
        independent = read_claim_context(state, issue_key=keys["A"], evidence=[str(paper / "analysis/result.txt")])
        assert [row["path"] for row in independent["evidence"]] == ["paper/analysis/result.txt"]
    raw.write_text("A changed version\n")
    changed = read_claim_context(state, issue_key=keys["A"])
    assert not changed["evidence"]
    original = changed["issue"]["references"][0]
    assert original["sha256"] == refs[0]["sha256"] and original["current_sha256"] != original["sha256"]
    state.node_type = "_reviewer"
    assert read_claim_context(state, issue_key=keys["A"])["status"] == "error"


def test_current_prose_sources_and_calculations_are_read_together(tmp_path):
    state, paper, _ = _state(tmp_path)
    source = state.project_worktree / "sources" / "records.csv"
    result = read_claim_context(state, question="Which denominator does the sentence use?",
                                evidence=[{"path": str(source)}],
                                calculations=[{"path": str(paper / "analysis" / "result.txt")}])
    assert result["status"] == "success" and result["targets"]
    assert "A,7" in result["evidence"][0]["content"]
    assert "11 observed" in result["calculations"][0]["content"]
    assert result["evidence"][0]["source_kind"] == "unclassified_source"
    assert state.hook_state["writing_calculation_paths"] == ["paper/analysis/result.txt"]
    source.write_text("group,n\nA,8\nB,11\n")
    refreshed = asyncio.run(w_author._load_writing_guidance(state, refresh_context=True))
    assert "A,8" in refreshed["current_claim_context"]["evidence"][0]["content"]
    assert "Current question" in refreshed["working_argument"]["content"]


def test_nonstandard_discovery_headings_and_naked_inputs_have_body_targets(tmp_path):
    state, _, manuscript = _state(tmp_path)
    main = manuscript / "main.tex"
    main.write_text(r"\documentclass{article}\title{Transport}\begin{document}"
                    r"\section*{Coherent transport persists at room temperature}"
                    r"The response changes by 37\% across 11 batches.\input{findings}"
                    r"\begin{thebibliography}{9}\bibitem{x}Reference-only sentence."
                    r"\end{thebibliography}\end{document}")
    (manuscript / "findings.tex").write_text("A naked input contains a separate numerical inference.")
    targets = build_final_claim_targets(state)
    assert any("37" in row["text"] and row["location"]["kind"] == "body_passage" for row in targets)
    assert any("separate numerical inference" in row["text"] for row in targets)
    assert not any("Reference-only sentence" in row["text"] for row in targets)
    main.write_text(r"\documentclass{article}\begin{document}A letter without a title reports a result.\end{document}")
    assert any("letter without a title" in row["text"] for row in build_final_claim_targets(state))


def test_context_rejects_outside_project_and_exposes_pagination(tmp_path):
    state, _, _ = _state(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("not project evidence")
    source = state.project_worktree / "sources" / "long.md"
    source.write_text("first\n" + "x" * 2400 + "last")
    result = read_claim_context(state, evidence=[{"path": str(outside)}, {"path": str(source), "max_chars": 1000}])
    assert len(result["reading_errors"]) == 1
    assert result["evidence"][0]["truncated"] and result["evidence"][0]["next_offset"] == 1000
    assert "not project evidence" not in json.dumps(result)


def test_core_authorized_paper_library_is_read_and_bound_as_evidence(tmp_path, monkeypatch):
    state, _, _ = _state(tmp_path)
    papers = tmp_path / "shared-library" / "papers"
    papers.mkdir(parents=True)
    source = papers / "original.txt"
    source.write_text("Original library evidence")
    monkeypatch.setattr("core.paths.literature_papers_dir", lambda: papers)
    result = read_claim_context(state, evidence=[{"path": str(source)}])
    assert result["status"] == "success" and not result["reading_errors"]
    assert result["evidence"][0]["path"] == str(source)
    assert result["evidence"][0]["content"] == "Original library evidence"
    read = asyncio.run(w_author._read_writing_source(state, str(source)))
    assert read["status"] == "success" and read["content"] == "Original library evidence"
    before = w_deliver.review_evidence_manifest(state)
    assert any(row["path"] == str(source) for row in before["files"])
    source.write_text("Changed library evidence")
    assert w_deliver.review_evidence_manifest(state, before)["revision"] != before["revision"]
    forbidden = papers.parent / "credentials.json"
    forbidden.write_text("unrelated private configuration")
    assert asyncio.run(w_author._read_writing_source(state, str(forbidden)))["status"] == "error"


def test_source_extraction_hashes_the_exact_bytes_extracted(tmp_path, monkeypatch):
    state, _, _ = _state(tmp_path)
    source = state.project_worktree / "sources" / "draft.md"
    source.write_text("first original bytes")
    original = w_author.source_text

    def raced(path, *, raw=None):
        path.write_text("a concurrent different file")
        return original(path, raw=raw)

    monkeypatch.setattr(w_author, "source_text", raced)
    result = asyncio.run(w_author._read_writing_source(state, str(source)))
    assert result["content"] == "first original bytes"
    assert result["sha256"] == hashlib.sha256(b"first original bytes").hexdigest()


def test_compile_and_review_evidence_versions_have_different_purposes(tmp_path):
    state, paper, _ = _state(tmp_path)
    source = state.project_worktree / "sources" / "records.csv"
    state.files_read.add(str(source))
    compile_before = w_deliver.manuscript_revision(state)
    evidence_before = w_deliver.review_evidence_manifest(state)
    (paper / "argument.md").write_text("A revised plan, not a compiled source.")
    (paper / "analysis" / "unread_result.txt").write_text("Unconsulted analysis.")
    assert w_deliver.manuscript_revision(state) == compile_before
    source.write_text("group,n\nA,9\nB,11\n")
    assert w_deliver.manuscript_revision(state) == compile_before
    assert w_deliver.review_evidence_manifest(state, evidence_before)["revision"] != evidence_before["revision"]
    source.write_text("group,n\nA,7\nB,11\n")
    unrelated = state.project_worktree / "sources" / "unrelated.txt"
    unrelated.write_text("Unrelated material newly opened.")
    state.files_read.add(str(unrelated))
    assert w_deliver.review_evidence_manifest(state, evidence_before)["revision"] == evidence_before["revision"]
    source.unlink()
    assert w_deliver.review_evidence_manifest(state, evidence_before)["revision"] != evidence_before["revision"]


def test_source_package_preserves_unused_editable_assets_without_invalidating_pdf(tmp_path):
    state, _, manuscript = _state(tmp_path)
    (manuscript / "make_plot.py").write_text("# Original editable plotting source\n")
    (manuscript / "unused.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (manuscript / "README.md").write_text("Original build instructions")
    manifest = w_deliver.manuscript_revision(state)
    bundle = w_deliver._source_bundle(state, manifest)
    with zipfile.ZipFile(bundle) as archive:
        assert archive.read("README.md") == b"Original build instructions"
        assert archive.read("unused.svg").startswith(b"<svg")
        assert archive.read("make_plot.py").startswith(b"# Original")
    assert state.hook_state["writing_last_source_bundle_manifest"]["purpose"] == "editable_project_package"


def test_named_working_context_reloads_current_files_after_real_checkpoint(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint
    from core.loop_hooks import HookContext, get_loop_hook, run_on_turn_start
    import nodes.writing.hooks  # noqa: F401

    state, paper, _ = _state(tmp_path)
    source = state.project_worktree / "sources" / "records.csv"
    main = paper / "manuscript" / "main.tex"
    read_claim_context(state, targets=[{"path": str(main), "start_line": 8, "end_line": 8}],
                       evidence=[{"path": str(source)}])
    messages = []
    hook = get_loop_hook("writing_current_context")
    ctx = HookContext(SimpleNamespace(), state, messages, 1)
    messages.extend(asyncio.run(run_on_turn_start([hook], ctx)))
    _persist_messages_checkpoint(state, messages, turn=1)
    subprocess.run(["git", "init", "-q", str(state.project_worktree)], check=True)
    subprocess.run(["git", "-C", str(state.project_worktree), "-c", "user.name=Contract Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-q", "--allow-empty", "-m", "Fixture root"], check=True)
    restored = State.reopen("writing", state.root.parent, state.run_id, project_worktree=state.project_worktree)
    restored_messages, _ = load_messages_checkpoint(restored)
    (paper / "argument.md").write_text("New current argument after recovery.")
    source.write_text("group,n\nA,10\nB,11\n")
    main.write_text(main.read_text().replace("The response differs between the two supplied groups.", "ACTIVE_REVISED_FINDING after recovery."))
    ctx = HookContext(SimpleNamespace(), restored, restored_messages, 2)
    restored_messages.extend(asyncio.run(run_on_turn_start([hook], ctx)))
    slots = [m for m in restored_messages if m.context_slot == "writing_current_context"]
    assert len(slots) == 1
    assert "New current argument after recovery" in slots[0].content
    assert "A,10" in slots[0].content
    assert "A,7" not in slots[0].content
    assert "ACTIVE_REVISED_FINDING" in slots[0].content


def test_working_context_is_bounded_even_with_long_native_concerns(tmp_path):
    from core.loop_hooks import HookContext
    from nodes.writing.hooks import _current_working_context

    state, paper, _ = _state(tmp_path)
    (paper / "referee_report.json").write_text(json.dumps({"concerns": [
        {"id": str(i), "concern": "z" * 100000, "location": "large location " * 10000,
         "description": "very long concern " * 10000, "rationale": "x" * 100000}
        for i in range(100)]}))
    message = _current_working_context(HookContext(SimpleNamespace(), state, [], 1))
    assert len(message.content) < 29000
    assert '"context_truncated": true' in message.content


def test_compiled_proposition_readback_survives_a_cosmetic_edit_and_does_not_certify_a_rewrite(tmp_path):
    from nodes.writing.tools.w_claims import revision_claim_readback

    state, _, manuscript = _state(tmp_path)
    path = manuscript / "main.tex"
    original = path.read_text().replace(r"\end{document}", r"""
\begin{proposition}Every map in the class is injective.\end{proposition}
\begin{proof}The identity map is injective.\end{proof}
\end{document}""")
    path.write_text(original)
    before = build_final_claim_targets(state)
    prop = next(r for r in before if r["location"]["kind"] == "formal_statement")
    assert "Every map" in prop["text"] and "identity map" not in prop["text"]
    checks = [{"target_id": prop["target_id"], "target_sha256": prop["sha256"],
               "status": "contradicted", "rationale": "The example does not establish the quantified claim."}]
    path.write_text("% Different byline comment\n" + original)
    first = revision_claim_readback(build_final_claim_targets(state), before, checks)
    assert first["unchanged_disputed"][0]["target_id"] == prop["target_id"]
    assert first["unchanged_formal_statements"][0]["location"]["start_line"] == prop["location"]["start_line"] + 1
    path.write_text(original.replace("Every map in the class", "The identity map"))
    edited = revision_claim_readback(build_final_claim_targets(state), before, checks)
    assert edited["unchanged_disputed"] == [] and "resolved" not in edited
    unmatched, = edited["prior_disputed_without_exact_match"]
    assert unmatched["target_id"] == prop["target_id"] and unmatched["prior_rationale"] == checks[0]["rationale"]
    assert "Every map" in unmatched["prior_excerpt"]

def test_author_retry_shows_actual_noop_until_a_visible_response(tmp_path):
    from core.llm import LLMResponse
    from core.loop_hooks import HookContext, get_loop_hook
    import nodes.writing.hooks  # Register the normal Writing hooks.

    state, _, _ = _state(tmp_path)
    state.root.mkdir(parents=True, exist_ok=True)
    state.hook_state["_node_work_owner"] = {"request_identity": "owner"}
    (state.root / "writing_execution.json").write_text(json.dumps({
        "owner_digest": "owner", "run_id": state.run_id, "stage": "author_draft"}))
    ctx = HookContext(SimpleNamespace(), state, [], 4)
    hook = get_loop_hook("writing_current_context")
    response = LLMResponse(content=None, reasoning_content="unpublished reasoning",
                           tool_calls=[], finish_reason="stop", usage={})
    hook.on_llm_response(ctx, response)
    current = hook.on_turn_start(ctx).content
    assert "No manuscript edit occurred" in current and "unpublished reasoning" not in current
    hook.on_llm_response(ctx, LLMResponse(content="A visible response", tool_calls=[], finish_reason="stop", usage={}))
    assert "No manuscript edit occurred" not in hook.on_turn_start(ctx).content


def test_saved_table_from_author_calculation_is_addressable_without_claiming_it_was_read(tmp_path):
    from nodes.writing.tools.w_deliver import review_evidence_manifest

    state, paper, _ = _state(tmp_path)
    analysis = paper / "analysis"
    analysis.mkdir(exist_ok=True)
    table = analysis / "result_groups.csv"
    table.write_text("group,count\nA,3\nB,7\n")
    evidence = review_evidence_manifest(state)
    path = "paper/analysis/result_groups.csv"
    assert evidence["saved_calculation_outputs"] == [path]
    assert path not in state.hook_state.get("writing_evidence_paths", [])
    assert any(row["path"] == path and row["sha256"] for row in evidence["files"])
    (analysis / "later.tsv").write_text("new\n")
    assert review_evidence_manifest(state, evidence) == evidence
    table.write_text("group,count\nA,4\nB,7\n")
    assert review_evidence_manifest(state, evidence)["revision"] != evidence["revision"]
def test_archive_member_reader_rejects_ambiguous_or_absent_source(tmp_path):
    import pytest
    state, _, _ = _state(tmp_path)
    archive = state.project_worktree / "sources/study.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("result", "first")
        with pytest.warns(UserWarning):
            stream.writestr("result", "second")
        stream.writestr("config/.env", "value")
    for member in ("missing", "result", "config/.env"):
        result = read_claim_context(state, evidence=[{"path": str(archive), "member": member}])
        assert result["reading_errors"] and not result["evidence"]
    result = asyncio.run(w_author._read_writing_source(state, str(archive), member="missing"))
    assert result["status"] == "error"


def test_nested_raw_file_and_index_are_read_without_extracting_or_following_links(tmp_path):
    import hashlib
    import io
    import tarfile
    state, _, _ = _state(tmp_path)
    archive = state.project_worktree / "sources/campaign.zip"
    inner = io.BytesIO()
    body = b"bias,current\n0,0\n1,0.01\n"
    with tarfile.open(fileobj=inner, mode="w") as writer:
        csv = tarfile.TarInfo("run/measurements.csv")
        csv.size = len(body)
        writer.addfile(csv, io.BytesIO(body))
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/outside"
        writer.addfile(link)
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("curves.tar", inner.getvalue())
    listing = asyncio.run(w_author._read_writing_source(state, str(archive), member="curves.tar"))
    assert listing["extraction"] == "tar_index" and json.loads(listing["content"]) == "run/measurements.csv"
    chain = ["curves.tar", "run/measurements.csv"]
    item = read_claim_context(state, evidence=[{"path": str(archive), "member": chain, "start_line": 3}])["evidence"][0]
    assert item["member"] == chain and item["content"] == "1,0.01\n"
    assert item["member_sha256"] == hashlib.sha256(body).hexdigest()
    assert item["_source_observations"][0]["member"] == chain
    assert not (archive.parent / "curves.tar").exists()
    assert not read_claim_context(state, evidence=[{"path": str(archive), "member": ["curves.tar", "link"]}])["evidence"]


def test_small_archived_table_observation_covers_records_beyond_text_excerpt(tmp_path):
    from pathlib import Path
    from shared.lib.source_text import tabular_observation

    state, _, _ = _state(tmp_path)
    src = state.project_worktree / "sources/records.zip"
    data = 'design,setting,comment\r\n' + 'A,1,"a,b"\r\n'*150 + 'A,1.0,\r\n'
    with zipfile.ZipFile(src, 'w') as z:
        z.writestr('setup.csv', data)
    result = asyncio.run(w_author._read_writing_source(state, str(src), member='setup.csv', max_chars=1000))
    assert result['truncated']
    table = result['recorded_table']
    assert table['data_records'] == 151
    assert [f['distinct_nonempty_strings'] for f in table['fields']] == [1, 2, 1]
    assert table['fields'][-1]['empty'] == 1
    assert tabular_observation(Path("bad.csv"), 'a,b\n1\n') is None
    assert tabular_observation(Path("t.tsv"), 'x\ty\n1\t"a\nb"\n')['data_records'] == 1
