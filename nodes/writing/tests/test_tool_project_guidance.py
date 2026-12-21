"""Production-discovered tool dispatch contracts, not paper quality evaluation."""
from __future__ import annotations

import asyncio
import hashlib

import pytest

from core.bootstrap import bootstrap
from core.loader import load_harness
from core.tool_registry import execute, get_tool, list_tools_for_node
from nodes.writing.tests.test_author_sources import _source, _state
from nodes.writing.tools.w_brief import load_brief
from nodes.writing.tools.w_common import paper_dir


def test_author_can_reuse_or_request_figures_but_has_no_script_runner(tmp_path, monkeypatch):
    bootstrap()
    harness = load_harness("writing")
    tools = {t.name for t in list_tools_for_node("writing", harness.tools)}
    assert {"read_writing_source", "copy_source_figure", "request_figures",
            "publish_reading_preview", "consult_scientific_evidence"} <= tools
    assert tools.isdisjoint({"execute_python", "run_bash", "run_node"})
    state = _state(tmp_path)
    calls = []

    async def dispatch(caller_state, *, node_type, node_inputs, forward_artifact_ids):
        assert caller_state is state
        calls.append((node_type, node_inputs, forward_artifact_ids))
        return {"status": "success", "child_run_id": "analysis-run"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", dispatch)
    rejected = asyncio.run(execute(
        "consult_scientific_evidence", state, question="Check which tools are installed",
    ))
    missing = asyncio.run(execute(
        "consult_scientific_evidence", state, question="Recheck a result",
        evidence_path="sources/missing.csv",
    ))
    assert rejected["status"] == missing["status"] == "error"
    assert not rejected.get("child_run_id") and not missing.get("child_run_id")
    assert not calls

    source = _source(state, "sources/results.csv", "group,count\ncontrol,3\n")
    question = "Does the control count in the paper match the original result?"
    result = asyncio.run(execute(
        "consult_scientific_evidence", state, question=question, evidence_path="sources/results.csv",
    ))
    assert result["status"] == "unavailable" and result["child_run_id"] == "analysis-run"
    assert result["child_execution_status"] == "success" and result["assessment_status"] == "no_recorded_assessment"
    assert calls == [("analysis", {
        "task": question,
        "return_artifact": "scientific_assessment",
        "evidence_path": str(source.resolve()),
    }, [])]


def _native_source(state, name="existing"):
    source = paper_dir(state) / name
    (source / "tex").mkdir(parents=True)
    (source / "tex" / "entry.tex").write_text(
        r"\documentclass{article}\begin{document}\input{result}\end{document}")
    (source / "result.tex").write_text("Original source passage.")
    (source / "custom.sty").write_text("% Original macro file.\n")
    return source


def _source_hashes(source):
    return {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source.rglob("*") if path.is_file()}


@pytest.mark.parametrize("argument", ["source_path", "source_dir"])
def test_either_advertised_source_argument_passes_real_dispatch(tmp_path, argument):
    bootstrap()
    state = _state(tmp_path)
    source = _native_source(state)
    before = _source_hashes(source)
    result = asyncio.run(execute("configure_manuscript_project", state,
                                **{argument: str(source)}, main_tex="tex/entry.tex"))
    assert result["status"] == "success", result
    assert result["working_root"] == "paper/existing" and not result["copied"]
    assert _source_hashes(source) == before
    assert not (paper_dir(state) / "manuscript").exists()


def test_dispatch_rejects_absent_or_conflicting_aliases_without_writing_descriptor(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    first, second = _native_source(state, "first"), _native_source(state, "second")
    before = (_source_hashes(first), _source_hashes(second))
    absent = asyncio.run(execute("configure_manuscript_project", state))
    conflict = asyncio.run(execute("configure_manuscript_project", state,
                                  source_path=str(first), source_dir=str(second)))
    assert absent["status"] == "error" and "source_dir" in absent["error"]
    assert conflict["status"] == "error" and "different inputs" in conflict["error"]
    assert not (paper_dir(state) / "manuscript_project.json").exists()
    assert (_source_hashes(first), _source_hashes(second)) == before


def test_dispatch_accepts_matching_aliases_resolving_to_the_same_project(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    source = _native_source(state)
    result = asyncio.run(execute("configure_manuscript_project", state,
                                source_path=str(source), source_dir="paper/existing"))
    assert result["status"] == "success", result
    assert result["build_route"]["engine"] == result["engine"] and not result["build_route"]["compiled"]


@pytest.mark.parametrize("pdf_available", [True, False])
def test_brief_returns_actual_native_entry_without_scaffold_migration(tmp_path, monkeypatch, pdf_available):
    bootstrap()
    original_request = "Revise the existing manuscript and preserve the supplied scientific scope."
    state = _state(tmp_path, {"research_question": original_request})
    source = _native_source(state)
    selected = asyncio.run(execute("configure_manuscript_project", state, source_dir=str(source)))
    assert selected["status"] == "success", selected
    before = _source_hashes(source)

    async def measured(_state=None, *, timeout=900):
        pytest.fail("Saving a brief must not execute a PDF preflight")

    monkeypatch.setattr("shared.lib.pdf_toolchain.ensure_measured", measured)
    monkeypatch.setattr("shared.lib.pdf_toolchain.read_record", lambda: {"works": pdf_available})
    result = asyncio.run(execute("write_brief", state, genre="nature_article", title="A supported argument",
                                must_haves=["Preserve the actual study scope."],
                                required_questions=[{"id": "Q1", "text": "What does the supplied evidence support?"}]))
    assert result["status"] == "success", result
    assert result["manuscript_project"]["mode"] == "native"
    assert result["manuscript_project"]["working_root"] == "paper/existing"
    assert result["entry_path"] == "paper/existing/tex/entry.tex"
    assert result["entry_path"] in result["next"]
    assert "manuscript/sections" not in result["next"]
    assert "Not checked" in result["pdf_toolchain"]
    assert result["brief"]["source_request"] == original_request
    assert result["brief"]["must_haves"][0] == {
        "id": "R1", "text": "Preserve the actual study scope.", "check": "referee"}
    assert _source_hashes(source) == before
    assert not (paper_dir(state) / "manuscript").exists()


def test_brief_schema_exposes_actual_genres_and_distinguishes_variant_choices(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    schema = get_tool("write_brief").parameters_schema
    assert "nature_article" in schema["properties"]["genre"]["enum"]
    assert "nature_article: results_first, imrad, author_chapters" in schema["properties"]["structure_variant"]["description"]
    result = asyncio.run(execute("write_brief", state, genre="nature_article", title="Working title",
                                structure_variant="nature_article"))
    assert result["status"] == "error"
    assert result["available_structure_variants"] == ["results_first", "imrad", "author_chapters"]
    assert not (paper_dir(state) / "brief.yaml").exists()


@pytest.mark.parametrize("requirements", [
    ["Keep the original qualification.", {"id": "R2"}],
    ["Keep the original qualification.", {"text": "   "}],
    ["Keep the original qualification.", 7],
    ["Keep the original qualification.", ""],
    {"R1": "Keep the original qualification."},
])
def test_invalid_requirements_are_returned_without_dropping_them_or_replacing_a_brief(tmp_path, requirements):
    bootstrap()
    state = _state(tmp_path)
    saved = asyncio.run(execute("write_brief", state, genre="sci_article_en", title="Original brief",
                               must_haves=["Retain uncertainty."]))
    assert saved["status"] == "success", saved
    path = paper_dir(state) / "brief.yaml"
    original_bytes = path.read_bytes()
    result = asyncio.run(execute("write_brief", state, genre="sci_article_en", title="Replacement",
                                must_haves=requirements))
    assert result["status"] == "error", result
    assert result["submitted_requirements"] == requirements
    assert path.read_bytes() == original_bytes
    assert load_brief(state)["title"] == "Original brief"
