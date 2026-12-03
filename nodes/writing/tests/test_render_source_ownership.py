"""Real source edits remain authoritative through rendering and recovery."""
import asyncio
from pathlib import Path

from core.state import State
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_render
from nodes.writing.tools.w_brief import load_brief
from nodes.writing.tools.w_common import load_genre, manuscript_dir, paper_dir, write_json


def test_edited_main_is_not_silently_replaced_but_explicit_rebuild_works(tmp_path):
    state = _state(tmp_path)
    brief = load_brief(state)
    genre = load_genre(brief["genre"])
    main = w_render._assemble(state, brief, genre, rebuild_main=True)
    authored = main.read_text() + "\n% Author's deliberate layout correction\n"
    main.write_text(authored)
    changed_brief = {**brief, "title": "New title for a rebuilt template"}
    w_render._assemble(state, changed_brief, genre)
    assert main.read_text() == authored
    assert state.hook_state["writing_main_source_mode"] == "author"
    w_render._assemble(state, changed_brief, genre, rebuild_main=True)
    assert "New title for a rebuilt template" in main.read_text()
    assert "Author's deliberate" not in main.read_text()


def test_untouched_generated_main_updates_after_a_new_worker(tmp_path):
    state = _state(tmp_path)
    brief = load_brief(state)
    genre = load_genre(brief["genre"])
    main = w_render._assemble(state, brief, genre, rebuild_main=True)
    write_json(state, paper_dir(state) / "render_report.json", {
        "generated_main_sha256": state.hook_state["writing_generated_main_sha256"]})
    resumed = State(run_id="new-author", node_type="writing", root=tmp_path / "new-run",
                    project_worktree=state.project_worktree, workspace_root=state.workspace_root)
    w_render._assemble(resumed, {**brief, "title": "Updated brief"}, genre)
    assert "Updated brief" in main.read_text()
    assert resumed.hook_state["writing_main_source_mode"] == "generated"


def test_local_figure_edit_survives_external_refresh_until_explicitly_requested(tmp_path):
    state = _state(tmp_path)
    original_figures = sorted((Path(state.project_worktree) / "figures").glob("*.pdf"))
    source, other = original_figures[:2]
    destination = manuscript_dir(state) / "figures" / source.name
    outline = {"figures": [{"source": source.name}]}
    asyncio.run(w_render._stage_figures(state, outline))
    author_bytes = other.read_bytes()
    destination.write_bytes(author_bytes)
    source.write_bytes(source.read_bytes() + b"\n% Updated external figure\n")
    result = asyncio.run(w_render._stage_figures(state, outline))
    assert destination.read_bytes() == author_bytes
    assert destination.name in result["preserved_author_figures"]
    asyncio.run(w_render._stage_figures(state, outline, refresh_figures=True))
    assert destination.read_bytes() == source.read_bytes()


def test_table_fitting_does_not_modify_source_without_opt_in(tmp_path):
    state = _state(tmp_path)
    brief = load_brief(state)
    genre = load_genre(brief["genre"])
    table = manuscript_dir(state) / "sections" / "results.tex"
    authored = r"\begin{tabular}{ll}a & b\\\end{tabular}"
    table.write_text(authored)
    w_render._assemble(state, brief, genre, rebuild_main=True)
    assert table.read_text() == authored
    w_render._assemble(state, brief, genre, auto_layout=True)
    assert r"\begin{adjustbox}" in table.read_text()
