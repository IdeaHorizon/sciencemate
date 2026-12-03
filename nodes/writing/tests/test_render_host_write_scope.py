"""Writing's host adapters and fixed converter share the real Core write domain."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from core.project_workspace import resolve_tool_path
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_host_write_scope import state_at
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_bib, w_draft, w_referee, w_render
from nodes.writing.tools.w_brief import load_brief
from nodes.writing.tools.w_common import load_genre, manuscript_dir, paper_dir, write_yaml


def _control_alias(state, alias, content=b"original control bytes"):
    target = state.root / "ledger" / alias.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    alias.parent.mkdir(parents=True, exist_ok=True)
    if alias.is_file():
        alias.unlink()
    alias.symlink_to(target)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        resolve_tool_path(state, str(alias), write=True)
    return target


@pytest.mark.requires_symlink
def test_explicit_scaffold_rebuild_cannot_overwrite_a_control_alias(tmp_path):
    state = _state(tmp_path)
    target = _control_alias(state, manuscript_dir(state) / "main.tex")
    before = target.read_bytes()
    with pytest.raises((ValueError, OSError, RuntimeError)):
        w_render._assemble(state, load_brief(state), load_genre(load_brief(state)["genre"]), rebuild_main=True)
    assert target.read_bytes() == before


@pytest.mark.requires_symlink
def test_bibliography_cache_refusal_precedes_network_and_actual_source_mutation(tmp_path, monkeypatch):
    state = _state(tmp_path)
    target = _control_alias(state, manuscript_dir(state) / "bib_check.json")
    refs = manuscript_dir(state) / "refs.bib"
    before = refs.read_bytes()

    async def no_network(*args, **kwargs):
        pytest.fail("An unauthorized destination must be refused before identity lookups")

    monkeypatch.setattr(w_bib, "resolve_reference", no_network)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        asyncio.run(w_bib._write_bibliography(state, '@article{x,title={Actual edit},year={2026}}'))
    assert target.read_bytes() == b"original control bytes" and refs.read_bytes() == before


@pytest.mark.requires_symlink
def test_review_snapshot_directory_cannot_redirect_into_run_control(tmp_path, monkeypatch):
    state = _state(tmp_path)
    render = _rendered(state)
    directory = paper_dir(state) / "review_snapshots" / (
        render["source_revision"].removeprefix("sha256:")[:16] + "-" + render["pdf_sha256"].removeprefix("sha256:")[:16])
    protected = state.root / "ledger"
    protected.mkdir(parents=True, exist_ok=True)
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.symlink_to(protected, target_is_directory=True)

    async def no_model(*args, **kwargs):
        pytest.fail("No reviewer dispatch before snapshot target authority is established")

    monkeypatch.setattr(w_referee, "_run_node_tool", no_model)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        asyncio.run(w_referee._referee_review(state))
    assert list(protected.iterdir()) == []


@pytest.mark.requires_symlink
def test_legacy_section_writer_cannot_override_the_same_real_boundary(tmp_path, monkeypatch):
    state = _state(tmp_path)
    target = _control_alias(state, manuscript_dir(state) / "sections/abstract.tex")

    async def no_model(*args, **kwargs):
        pytest.fail("Legacy writer has no special write authority or reason to spend a model call")

    monkeypatch.setattr(w_draft, "bounded_llm", no_model)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        asyncio.run(w_draft._draft_section(state, part="abstract"))
    assert target.read_bytes() == b"original control bytes"


@pytest.mark.requires_symlink
def test_svg_converter_refuses_an_out_of_domain_target_before_launch(tmp_path, monkeypatch):
    from shared.lib import cancellable_subprocess
    state = state_at(tmp_path)
    source = state.workspace_root / "plot.svg"
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20"/></svg>')
    destination = state.workspace_root / "plot.pdf"
    target = _control_alias(state, destination)

    async def no_launch(*args, **kwargs):
        pytest.fail("A fixed converter cannot launch with an unauthorized destination")

    monkeypatch.setattr(cancellable_subprocess, "spawn_and_wait", no_launch)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        asyncio.run(w_render._convert_svg(state, source, destination))
    assert target.read_bytes() == b"original control bytes"


@pytest.mark.skipif(not shutil.which("rsvg-convert") and not shutil.which("inkscape"), reason="No installed SVG converter")
def test_real_svg_converter_runs_within_the_output_wall_and_writes_a_pdf(tmp_path):
    state = state_at(tmp_path)
    source = state.workspace_root / "plot.svg"
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect x="2" y="3" width="20" height="15" fill="blue"/></svg>')
    destination = state.workspace_root / "figures/plot.pdf"
    result = asyncio.run(w_render._convert_svg(state, source, destination))
    assert result["status"] == "success", result
    assert destination.read_bytes().startswith(b"%PDF-")
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert any(event.get("event") == "isolation_enforcement" for event in events)
    assert any(event.get("event") == "process_tree_settlement" for event in events)


def test_svg_process_unknown_keeps_the_receipt_and_never_tries_another_converter(tmp_path, monkeypatch):
    from shared.lib import cancellable_subprocess
    state = state_at(tmp_path)
    source = state.workspace_root / "plot.svg"
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
    destination = state.workspace_root / "figures/plot.pdf"
    receipt = {"run_id": state.run_id, "owner": {"tool_call_id": "original-conversion"}, "safe_to_retry": False}
    launches = []

    async def unknown(*args, **kwargs):
        launches.append((args, kwargs))
        return "unknown", None, b"", ("HARNESS_PROCESS_TREE_UNCONFIRMED " + json.dumps(receipt)).encode()

    monkeypatch.setattr(cancellable_subprocess, "spawn_and_wait", unknown)
    monkeypatch.setattr(w_render.shutil, "which", lambda name: "/usr/bin/true")
    result = asyncio.run(w_render._convert_svg(state, source, destination))
    assert result["status"] == result["outcome"] == "unknown"
    assert result["do_not_resubmit"] and not result["safe_to_retry"]
    assert result["process_tree_receipt"] == receipt and len(launches) == 1
    assert launches[0][1]["writable_roots"] == [destination.parent]
    assert state.root.resolve() in launches[0][1]["readonly_roots"]
    assert not destination.exists()


@pytest.mark.parametrize("status", ["unknown", "cancelled", "pause"])
def test_converter_unsettled_owner_stops_staging_and_latex_without_minting_a_report(tmp_path, monkeypatch, status):
    from shared.tools.library import latex
    state = _state(tmp_path)
    source = state.project_worktree / "figures/pending-plot.svg"
    source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
    outline = {"figures": [{"source": source.name}]}
    write_yaml(state, paper_dir(state) / "outline.yaml", outline)
    outcome = {"status": status, "owner": {"tool_call_id": "original-conversion", "run_id": state.run_id}}
    if status == "unknown":
        outcome.update(outcome="unknown", do_not_resubmit=True, safe_to_retry=False)

    async def unsettled(*args, **kwargs):
        return outcome

    async def no_compile(*args, **kwargs):
        pytest.fail("Unknown/cancelled conversion must not be followed by compilation")

    monkeypatch.setattr(w_render, "_convert_svg", unsettled)
    monkeypatch.setattr(latex, "_compile_latex", no_compile)
    report = paper_dir(state) / "render_report.json"
    before = report.read_bytes() if report.is_file() else None
    assert asyncio.run(w_render._render_manuscript(state)) is outcome
    assert (report.read_bytes() if report.is_file() else None) == before
    assert not (manuscript_dir(state) / "main.tex").exists()


@pytest.mark.parametrize("status", ["unknown", "cancelled"])
def test_referee_preserves_the_child_runtime_owner_instead_of_fabricating_a_failed_review(tmp_path, monkeypatch, status):
    state = _state(tmp_path)
    _rendered(state)
    outcome = {"status": status, "child_run_id": "original-child",
               "owner": {"tool_call_id": "original-child-dispatch"}}
    if status == "unknown":
        outcome.update(outcome="unknown", do_not_resubmit=True, safe_to_retry=False)

    async def child_result(*args, **kwargs):
        return outcome

    monkeypatch.setattr(w_referee, "_run_node_tool", child_result)
    report = paper_dir(state) / "referee_report.json"
    before = report.read_bytes() if report.is_file() else None
    assert asyncio.run(w_referee._referee_review(state)) is outcome
    assert (report.read_bytes() if report.is_file() else None) == before
    assert state.hook_state["writing_active_review"]["child_run_id"] == "original-child"
