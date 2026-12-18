"""Build/import contracts only. These fixtures do not evaluate paper quality."""
from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import zipfile
from pathlib import Path

import pytest

from core.state import State
from core import paths as core_paths
from nodes.writing.tools import w_project, w_render
from nodes.writing.tools import w_bib
from nodes.writing.tools.w_common import manuscript_dir, paper_dir, write_yaml
from shared.tools.library import latex


def _state(tmp_path: Path) -> State:
    worktree = tmp_path / "project"
    paper = worktree / "paper"
    paper.mkdir(parents=True)
    state = State(run_id="native-project", node_type="writing", root=tmp_path / "runtime",
                  project_worktree=worktree, workspace_root=paper)
    write_yaml(state, paper / "brief.yaml", {"genre": "sci_article_en", "title": "Requested title",
                                     "language": {"body": "en", "figures": "en"}, "must_haves": []})
    return state


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _source_zip(state: State, files: dict[str, str] | None = None) -> Path:
    source = state.project_worktree / "sources" / "original-project.zip"
    source.parent.mkdir()
    files = files or {"tex/article.tex": r"\documentclass{article}\begin{document}\input{parts/results}\end{document}",
                      "parts/results.tex": "An existing complete manuscript.",
                      "assets/supplied.csv": "x,y\n1,2\n", "custom.sty": "% supplied macro file\n"}
    with zipfile.ZipFile(source, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return source


def _configured(state: State) -> Path:
    source = _source_zip(state)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success", result
    return manuscript_dir(state)


def test_imports_original_zip_without_scaffolding_or_overwriting_source(tmp_path):
    from core.llm import framework_notice_body
    from core.loop_hooks import HookContext
    from nodes.writing.hooks import _current_working_context
    from nodes.writing.tools.w_deliver import _submit_manuscript, manuscript_content
    from nodes.writing.tools.w_dossier import _read_dossier

    state = _state(tmp_path)

    def project_view():
        message = _current_working_context(HookContext(None, state, [], 0))
        return json.loads(framework_notice_body(message).partition("\n")[2])["project"]

    source = _source_zip(state)
    before = source.read_bytes()
    before_import = project_view()
    assert before_import["mode"] == "unselected"
    assert "main_tex" not in before_import and "working_root" not in before_import
    index = asyncio.run(_read_dossier(state))["index"]
    assert f"configure_manuscript_project(source_path='sources/{source.name}')" in index
    assert not (paper_dir(state) / "manuscript").exists()
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success" and result["copied"]
    assert result["main_tex"] == "tex/article.tex"
    selected = project_view()
    assert selected["mode"] == "native" and selected["main_exists"]
    assert selected["main_tex"] == result["main_tex"]
    working = manuscript_dir(state)
    assert working == paper_dir(state) / "native-project"
    assert not (working / "sections").exists()
    assert not (working / "main.tex").exists()
    with zipfile.ZipFile(source) as archive:
        assert all((working / name).read_bytes() == archive.read(name) for name in archive.namelist())
    # A reader sees the selected entry and its chapter before any template code.
    exported = asyncio.run(_submit_manuscript(state, source_only=True))
    assert exported["status"] == "success", exported
    saved = state.read_artifact(exported["artifact"]["id"])["content"]
    for view in (manuscript_content(state), saved):
        members = [line for line in view.splitlines() if line.startswith("% === source: ")]
        assert members[:2] == ["% === source: tex/article.tex ===",
                               "% === source: parts/results.tex ==="]
        assert "% === source: custom.sty ===" in members[2:]
    assert source.read_bytes() == before
    assert w_project.manuscript_main(state) == working / "tex/article.tex"
    (working / "parts/results.tex").write_text("Author's actual edit")
    repeated = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert repeated["status"] == "error" and "preserved" in repeated["error"]
    assert (working / "parts/results.tex").read_text() == "Author's actual edit"


def test_absolute_import_destination_preserves_original_and_existing_edits(tmp_path):
    state = _state(tmp_path)
    source = _source_zip(state)
    original = source.read_bytes()
    target = paper_dir(state) / "manuscript"
    result = asyncio.run(w_project._configure_manuscript_project(
        state, source_path=str(source), destination=str(target)))
    assert result["status"] == "success", result
    assert manuscript_dir(state) == target
    edited = target / "parts/results.tex"
    edited.write_text("Existing author revision")
    repeated = asyncio.run(w_project._configure_manuscript_project(
        state, source_path=str(source), destination=str(target)))
    assert repeated["status"] == "error"
    assert edited.read_text() == "Existing author revision"
    assert source.read_bytes() == original


@pytest.mark.parametrize("destination", ["root", "outside", "reserved", "secret", "escape", "raw-secret"])
def test_absolute_destination_rejects_unsafe_paths_before_import(tmp_path, destination):
    state = _state(tmp_path)
    source = _source_zip(state)
    paper = paper_dir(state)
    outside = state.project_worktree / "outside"
    outside.mkdir()
    (paper / "escape").symlink_to(outside, target_is_directory=True)
    (paper / ".ssh").symlink_to(paper / "safe", target_is_directory=True)
    targets = {"root": paper, "outside": outside / "copy", "reserved": paper / "review_snapshots/copy",
               "secret": paper / ".env", "escape": paper / "escape/copy", "raw-secret": paper / ".ssh/copy"}
    before = source.read_bytes()
    result = asyncio.run(w_project._configure_manuscript_project(
        state, source_path=str(source), destination=str(targets[destination])))
    assert result["status"] == "error", result
    assert source.read_bytes() == before
    assert not (outside / "copy").exists()
    assert not (paper / "manuscript_project.json").exists()


def test_absolute_destination_does_not_relax_main_or_archive_paths(tmp_path):
    state = _state(tmp_path)
    source = _source_zip(state)
    result = asyncio.run(w_project._configure_manuscript_project(
        state, source_path=str(source), destination=str(paper_dir(state) / "manuscript"),
        main_tex=str(paper_dir(state) / "tex/article.tex")))
    assert result["status"] == "error"
    with pytest.raises(ValueError):
        w_project._relative("/absolute/archive-entry.tex")


def test_in_scope_project_is_selected_in_place_and_survives_new_state(tmp_path):
    state = _state(tmp_path)
    source = paper_dir(state) / "existing"
    source.mkdir()
    (source / "paper.tex").write_text(r"\documentclass{article}\begin{document}Body\end{document}")
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source), main_tex="paper.tex"))
    assert result["status"] == "success" and not result["copied"]
    resumed = State(run_id="resumed", node_type="writing", root=tmp_path / "resume-runtime",
                    project_worktree=state.project_worktree, workspace_root=state.workspace_root)
    assert manuscript_dir(resumed) == source
    assert w_project.manuscript_main(resumed) == source / "paper.tex"
    assert not (source / "sections").exists()


@pytest.mark.parametrize("alias", [False, True])
def test_native_project_rejects_paper_root_without_changing_original_files(tmp_path, alias):
    state = _state(tmp_path)
    paper = paper_dir(state)
    (paper / "article.tex").write_text(r"\documentclass{article}\begin{document}Original\end{document}")
    (paper / "manuscript.pdf").write_bytes(b"%PDF original research figure")
    (paper / "render_report.json").write_text('{"original":"source data"}')
    before = {path.relative_to(paper).as_posix(): path.read_bytes() for path in paper.rglob("*") if path.is_file()}
    source = paper
    if alias:
        source = state.project_worktree / "paper-alias"
        source.symlink_to(paper, target_is_directory=True)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source), main_tex="article.tex"))
    assert result["status"] == "error" and "paper root" in result["error"]
    assert {path.relative_to(paper).as_posix(): path.read_bytes() for path in paper.rglob("*") if path.is_file()} == before
    assert not (paper / "manuscript_project.json").exists()


@pytest.mark.parametrize("reserved", ["latex_build", "review_snapshots", "rendered"])
def test_framework_output_tree_is_not_a_native_working_root(tmp_path, reserved):
    state = _state(tmp_path)
    source = paper_dir(state) / reserved / "existing"
    source.mkdir(parents=True)
    main = source / "article.tex"
    main.write_text(r"\documentclass{article}Original")
    before = main.read_bytes()
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source), main_tex="article.tex"))
    assert result["status"] == "error" and "output trees" in result["error"]
    assert main.read_bytes() == before and not (paper_dir(state) / "manuscript_project.json").exists()


def test_persisted_native_descriptor_cannot_bypass_paper_root_guard(tmp_path):
    state = _state(tmp_path)
    paper = paper_dir(state)
    (paper / "main.tex").write_text("Original source")
    descriptor = paper / "manuscript_project.json"
    descriptor.write_text(json.dumps({"working_root": "paper", "main_tex": "main.tex", "engine": "auto"}))
    before = {path.name: path.read_bytes() for path in paper.iterdir() if path.is_file()}
    with pytest.raises(ValueError, match="paper root"):
        w_project.configured_project(state)
    assert {path.name: path.read_bytes() for path in paper.iterdir() if path.is_file()} == before


def test_native_editable_tree_keeps_original_notes_hidden_config_and_internal_build_named_directory(tmp_path):
    state = _state(tmp_path)
    original = {"main.tex": r"\documentclass{article}\begin{document}Body\end{document}",
                "README.md": "Original project instructions", "argument.md": "Author's original argument",
                ".latexmkrc": "$pdf_mode = 1;", "latex_build/original.tex": "Actual original source",
                "simulation.log": "Actual research log", "chapter.aux": "old generated auxiliary"}
    source = _source_zip(state, original)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success", result
    working = manuscript_dir(state)
    before = w_project.compile_source_snapshot(state)
    binding = w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": "tex_recorder", "files": [{"path": "main.tex", "sha256": before["main.tex"]}],
        "generated_paths": ["chapter.aux"]}}, before)
    assert not binding["compilation_input_errors"]
    editable = {path.relative_to(working).as_posix(): path.read_text() for path in w_project.project_source_paths(state, include_unused=True)}
    assert editable == {name: body for name, body in original.items() if name != "chapter.aux"}
    assert (working / "chapter.aux").read_text() == original["chapter.aux"]  # filtering never deletes original files


def test_compilation_watch_and_descriptor_are_rechecked_by_core_catalog(tmp_path):
    from core.artifact_delivery import SUBMISSION_FIELD, project_lookup_inventory, source_manifest_revision, submission_receipt, submission_status
    from core.ledger import sha256_text
    state = _state(tmp_path)
    working = _configured(state)
    before = w_project.compile_source_snapshot(state)
    w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": "tex_recorder", "files": [{"path": "tex/article.tex", "sha256": before["tex/article.tex"]}],
        "lookup_basenames": ["article.cls"]}}, before)
    manifest = w_project.compilation_manifest(state)
    assert manifest["revision"] == source_manifest_revision(manifest)
    assert manifest["lookup_inventory"] == project_lookup_inventory(state.project_worktree, manifest["lookup_watch"])
    assert any(item["purpose"] == "project_descriptor" for item in manifest["files"])
    stored = json.loads((paper_dir(state) / "compilation_inputs.json").read_text())
    assert stored["paths"] == ["tex/article.tex"]
    content = "Actual source snapshot"
    meta = {"deliverable": True, "quality_status": "draft", "source_manifest": manifest,
            "source_revision": manifest["revision"]}
    receipt = submission_receipt(state, content, meta)
    record = {"content": content, "content_hash": sha256_text(content), "produced_by_node_type": "writing",
              "metadata": {**meta, SUBMISSION_FIELD: receipt}}
    assert submission_status(record, state.project_worktree)["registered"]
    (working / "article.cls").write_text(r"\LoadClass{article}")
    assert not submission_status(record, state.project_worktree)["registered"]
    (working / "article.cls").unlink()
    assert submission_status(record, state.project_worktree)["registered"]
    descriptor = paper_dir(state) / "manuscript_project.json"
    config = json.loads(descriptor.read_text()); config["engine"] = "lualatex"
    descriptor.write_text(json.dumps(config))
    assert not submission_status(record, state.project_worktree)["registered"]


def _registered_manifest_record(state, manifest):
    from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt
    from core.ledger import sha256_text
    content = "A source snapshot used only to test currency."
    metadata = {"deliverable": True, "quality_status": "draft", "source_manifest": manifest,
                "source_revision": manifest["revision"]}
    return {"content": content, "content_hash": sha256_text(content), "produced_by_node_type": "writing",
            "metadata": {**metadata, SUBMISSION_FIELD: submission_receipt(state, content, metadata)}}


@pytest.mark.parametrize("mode", ["project_fallback", "unknown_recorder_mode"])
@pytest.mark.parametrize("new_file", ["article.cls", "parts/new-findings.tex"])
def test_nonrecorder_manifest_tracks_new_inputs_in_producer_and_core(tmp_path, mode, new_file):
    from core.artifact_delivery import submission_status
    state = _state(tmp_path)
    working = _configured(state)
    before = w_project.compile_source_snapshot(state)
    binding = w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": mode, "files": [{"path": path, "sha256": digest} for path, digest in before.items()]}}, before)
    original = binding["source_manifest"]
    assert original["dependency_mode"] == "project_fallback"
    assert original["lookup_watch"]["all_files"] is True
    record = _registered_manifest_record(state, original)
    assert submission_status(record, state.project_worktree)["registered"]
    added = working / new_file
    added.parent.mkdir(exist_ok=True)
    added.write_text("New local build candidate not present in the fallback snapshot.")
    current = w_project.compilation_manifest(state)
    assert current["revision"] != original["revision"]
    assert any(item["path"].endswith(new_file) for item in current["files"])
    assert not submission_status(record, state.project_worktree)["registered"]
    added.unlink()
    assert submission_status(record, state.project_worktree)["registered"]



@pytest.mark.parametrize("mode", ["project_fallback", "unknown_recorder_mode"])
def test_native_fallback_does_not_admit_framework_notes_or_reports_as_compile_inputs(tmp_path, mode):
    from core.artifact_delivery import submission_status
    state = _state(tmp_path)
    _configured(state)
    before = w_project.compile_source_snapshot(state)
    binding = w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": mode, "files": [{"path": path, "sha256": digest} for path, digest in before.items()]}}, before)
    original = binding["source_manifest"]
    record = _registered_manifest_record(state, original)
    for filename in ["author_notes.md", "argument.md", "render_report.json", "referee_report.json"]:
        (paper_dir(state) / filename).write_text("New operational notes, not a native project input.")
    assert w_project.compilation_manifest(state)["revision"] == original["revision"]
    assert submission_status(record, state.project_worktree)["registered"]
    assert original["dependency_mode"] == "project_fallback"
    assert original["limitations"]


def test_recorded_inputs_keep_unrelated_new_files_out_of_pdf_and_core_currency(tmp_path):
    from core.artifact_delivery import submission_status
    state = _state(tmp_path)
    working = _configured(state)
    before = w_project.compile_source_snapshot(state)
    selected = ["tex/article.tex", "parts/results.tex"]
    binding = w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": "tex_recorder", "files": [{"path": path, "sha256": before[path]} for path in selected]}}, before)
    original = binding["source_manifest"]
    assert original["lookup_watch"]["all_files"] is False
    record = _registered_manifest_record(state, original)
    (working / "unrelated-notes.md").write_text("Unused notes.")
    (working / "parts/unincluded-fragment.tex").write_text("A fragment the recorder did not consume.")
    assert w_project.compilation_manifest(state)["revision"] == original["revision"]
    assert submission_status(record, state.project_worktree)["registered"]


@pytest.mark.parametrize("name", ["../outside.tex", "/absolute.tex", "C:/escape.tex", "dir/../../escape.tex", "dir\\escape.tex"])
def test_zip_rejects_path_escape_without_partial_import(tmp_path, name):
    state = _state(tmp_path)
    source = _source_zip(state, {name: "content", "main.tex": r"\documentclass{article}"})
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "error"
    assert not (paper_dir(state) / "native-project").exists()
    assert not (paper_dir(state) / "manuscript_project.json").exists()


def test_zip_rejects_symlink_and_ambiguous_main(tmp_path):
    state = _state(tmp_path)
    source = _source_zip(state)
    with zipfile.ZipFile(source, "a") as archive:
        link = zipfile.ZipInfo("linked.tex")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "../../outside.tex")
    assert asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))["status"] == "error"
    source.unlink()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("article.tex", r"\documentclass{article}")
        archive.writestr("supplement.tex", r"\documentclass{article}")
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "needs_selection"
    assert result["main_candidates"] == ["article.tex", "supplement.tex"]
    assert not (paper_dir(state) / "native-project").exists()


def test_zip_wrapper_is_kept_while_its_real_project_root_is_selected(tmp_path):
    state = _state(tmp_path)
    source = _source_zip(state, {"wrapper/paper.tex": r"\documentclass{article}\input{parts/result}",
                                 "wrapper/parts/result.tex": "Source body"})
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success" and result["main_tex"] == "paper.tex"
    assert manuscript_dir(state) == paper_dir(state) / "native-project/wrapper"
    assert (manuscript_dir(state) / "parts/result.tex").read_text() == "Source body"


def test_zip_expansion_limit_rejects_high_ratio_payload_without_partial_import(tmp_path):
    state = _state(tmp_path)
    source = state.project_worktree / "oversized.zip"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("main.tex", r"\documentclass{article}")
        archive.writestr("huge.txt", "A" * (2 * 1024 * 1024))
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "error" and "expansion" in result["error"]
    assert not (paper_dir(state) / "native-project").exists()


def test_recorder_manifest_does_not_invalidate_pdf_for_unrelated_work_notes(tmp_path):
    state = _state(tmp_path)
    working = _configured(state)
    before = w_project.compile_source_snapshot(state)
    selected = ["tex/article.tex", "parts/results.tex", "assets/supplied.csv"]
    binding = w_project.capture_compilation_inputs(state, {"project_dependencies": {
        "mode": "tex_recorder", "files": [{"path": p, "sha256": before[p]} for p in selected]}}, before)
    assert not binding["compilation_input_errors"]
    original = binding["source_revision"]
    for path, text in [(paper_dir(state) / "argument.md", "A new working argument"),
                       (paper_dir(state) / "author_notes.md", "An author question"),
                       (paper_dir(state) / "analysis/check.py", "print(1)"),
                       (working / "analysis/check.py", "print(2)"),
                       (working / "author_notes.md", "A local note")]:
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    assert w_project.compilation_manifest(state)["revision"] == original
    for local, body in [("unused_figure.svg", "<svg/>"), ("make_figure.py", "print(3)"), ("README.md", "Project instructions")]:
        (working / local).write_text(body)
    assert w_project.compilation_manifest(state)["revision"] == original
    editable = {path.relative_to(working).as_posix() for path in w_project.project_source_paths(state, include_unused=True)}
    assert {"unused_figure.svg", "make_figure.py", "README.md"} <= editable
    assert {p.relative_to(working).as_posix() for p in w_project.project_tex_sources(state)} == set(selected[:2])
    (working / "assets/supplied.csv").write_text("x,y\n1,3\n")
    assert w_project.compilation_manifest(state)["revision"] != original
    (working / "parts/results.tex").unlink()
    entry = next(x for x in w_project.compilation_manifest(state)["files"] if x["path"].endswith("parts/results.tex"))
    assert entry["sha256"] is None


def test_first_recorder_discovery_is_not_a_race_but_changed_input_is(tmp_path):
    state = _state(tmp_path)
    working = _configured(state)
    before = w_project.compile_source_snapshot(state)
    compiler = {"project_dependencies": {"mode": "tex_recorder", "files": [
        {"path": name, "sha256": before[name]} for name in ["tex/article.tex", "parts/results.tex"]]}}
    assert not w_project.capture_compilation_inputs(state, compiler, before)["compilation_input_errors"]
    (working / "parts/results.tex").write_text("Modified during asynchronous compiler")
    result = w_project.capture_compilation_inputs(state, compiler, before)
    assert result["compilation_input_errors"] == ["Compile input changed while compiling: parts/results.tex"]


def test_heuristics_do_not_turn_into_structural_ready_failures(tmp_path):
    state = _state(tmp_path)
    working = _configured(state)
    (working / "parts/results.tex").write_text(
        r"𝑇 \begin{figure}\includegraphics{same.png}\label{fig:a}\end{figure}"
        r"\begin{figure}\includegraphics{same.png}\label{fig:b}\end{figure}")
    (working / "refs.bib").write_text("@article{unused,title={An unused library entry}}")
    checks = w_render.hard_lines(state, ["Other native title\nAbstract\nBody"], "Overfull \\hbox (25pt too wide)")
    assert checks["passed"] and not checks["blocking_failures"]
    assert checks["H1_title_block"]["passed"] is False
    assert checks["H5_bibliography"]["uncited"] == ["unused"]
    assert checks["H5_bibliography"]["passed"] is True
    assert checks["H11_figure_files_match_outline"]["passed"] is False
    assert checks["H11_figure_files_match_outline"]["blocking"] is False
    assert checks["H10_no_mojibake"]["passed"] is False
    assert checks["H10_no_mojibake"]["blocking"] is False
    broken = w_render.hard_lines(state, ["Native title\nAbstract\nBody"],
                                 "LaTeX Warning: Citation `missing' on page 1 undefined\n")
    assert broken["blocking_failures"] == ["H3_references_resolved"]
    missing_font = w_render.hard_lines(state, ["Native title"], "Missing character: There is no 𝑇 in font Test!")
    assert "H10_no_mojibake" in missing_font["blocking_failures"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd_mode", ["root", "main"])
async def test_shared_compiler_keeps_project_root_cwd_and_records_actual_inputs(tmp_path, monkeypatch, cwd_mode):
    state = _state(tmp_path)
    source = _source_zip(state)
    configured = await w_project._configure_manuscript_project(state, source_path=str(source), project_cwd=cwd_mode)
    assert configured["status"] == "success", configured
    working = manuscript_dir(state)
    (working / "article.pdf").write_bytes(b"%PDF-1.4 stale output")
    (working / "refs.bib").write_text("@article{sample,title={Source}}")
    (working / "simulation.log").write_text("Actual input measurement log")
    (working / "parts/chapter.aux").write_text("Prior generated auxiliary")
    if cwd_mode == "main":
        (working / "tex/article.tex").write_text(r"\documentclass{article}\begin{document}\input{../parts/results}\end{document}")
        (working / "tex/article.pdf").write_bytes(b"%PDF-1.4 stale output")
    observed = {}

    async def compiler(_state, cwd, name, engine, timeout, **kwargs):
        observed.update(cwd=cwd, name=name, engine=engine, options=kwargs)
        assert cwd.name == ("manuscript" if cwd_mode == "root" else "tex")
        assert name == ("tex/article.tex" if cwd_mode == "root" else "article.tex")
        prefix = "" if cwd_mode == "root" else "../"
        assert (cwd / (prefix + "parts/results.tex")).is_file()
        assert not (cwd / "article.pdf").exists()
        (cwd / "article.pdf").write_bytes(b"%PDF-1.4 fresh contract output")
        (cwd / "article.fls").write_text(f"INPUT {name}\nINPUT {prefix}parts/results.tex\nINPUT {prefix}assets/supplied.csv\nINPUT {prefix}simulation.log\nINPUT {prefix}parts/chapter.aux\nINPUT /system/tex/article.cls\nOUTPUT {prefix}parts/chapter.aux\n")
        (cwd / "article.blg").write_text(f"Database file #1: {prefix}refs.bib\n")
        return latex.CompileRun(status="done", returncode=0, commands=[["contract-compiler", name]],
                                stdout=b"", stderr=b"", compiler="latexmk", argv0="latexmk")

    monkeypatch.setattr(latex, "run_tex", compiler)
    result = await latex._compile_latex(state, source_dir=str(working), main_tex="tex/article.tex",
                                        output_name="manuscript", project_cwd=cwd_mode, record_dependencies=True)
    assert result["status"] == "success", result
    assert observed["options"]["recorder"] is True
    assert result["project_cwd"] == cwd_mode
    assert {x["path"] for x in result["project_dependencies"]["files"]} == {
        "tex/article.tex", "parts/results.tex", "assets/supplied.csv", "refs.bib", "simulation.log"}
    assert "parts/chapter.aux" in result["project_dependencies"]["generated_paths"]
    assert result["project_dependencies"]["mode"] == "tex_recorder"
    assert (working / "article.pdf").read_bytes() == b"%PDF-1.4 stale output"
    assert not (working / "sections").exists()


def test_auto_engine_respects_native_unicode_requirements():
    assert latex._select_engine("auto", r"\usepackage{fontspec}")[0] == "xelatex"
    assert latex._select_engine("auto", "% !TEX program = lualatex\n\\documentclass{article}")[0] == "lualatex"
    assert latex._select_engine("pdflatex", r"\usepackage{fontspec}")[0] == "pdflatex"


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["output", "scratch", "symlink"])
async def test_shared_compile_rejects_main_inside_reset_tree_before_any_mutation(tmp_path, monkeypatch, location):
    state = _state(tmp_path)
    outdir = core_paths.latex_build_dir(state, output_name="manuscript")
    scratch = core_paths.latex_scratch_dir(state, output_name="manuscript")
    selected = outdir if location != "scratch" else scratch
    selected.mkdir(parents=True)
    original = selected / "author.tex"
    original.write_text(r"\documentclass{article}Original author's source")
    if location == "symlink":
        source = paper_dir(state) / "source"
        source.mkdir()
        (source / "author.tex").symlink_to(original)
        main = "author.tex"
    else:
        source = selected.parent
        main = original.relative_to(source).as_posix()

    def no_reset(_path):
        raise AssertionError("Unsafe requested main must be rejected before any work/output reset")

    monkeypatch.setattr(latex, "_reset_workdir", no_reset)
    result = await latex._compile_latex(state, source_dir=str(source), main_tex=main, output_name="manuscript")
    assert result["status"] == "error"
    assert original.read_text() == r"\documentclass{article}Original author's source"


def test_native_inline_bibliography_is_read_only_and_never_creates_refs(tmp_path):
    state = _state(tmp_path)
    working = _configured(state)
    source = working / "parts/results.tex"
    source.write_text(r"\cite{known}\begin{thebibliography}{1}\bibitem{known} A. Author, Actual source.\end{thebibliography}")
    original = source.read_bytes()
    read = asyncio.run(w_bib._read_bibliography(state))
    assert read["mode"] == "inline" and read["unchecked"] == ["known"]
    assert "Actual source" in read["entries"][0]["text_excerpt"]
    result = asyncio.run(w_bib._write_bibliography(state, bibtex="@misc{new,title={New}}"))
    assert result["status"] == "needs_selection"
    assert not (working / "refs.bib").exists()
    assert source.read_bytes() == original


def test_native_multi_library_selection_binds_library_set_and_preserves_main(tmp_path, monkeypatch):
    state = _state(tmp_path)
    working = _configured(state)
    (working / "refs").mkdir()
    a, b = working / "refs/a.bib", working / "refs/b.bib"
    a.write_text("@misc{a,title={Source A},url={https://example.org/a}}")
    b.write_text("@misc{b,title={Source B},url={https://example.org/b}}")
    calls = []

    async def resolve(kind, identifier, fields):
        calls.append(identifier)
        return {"status": "resolved", "scope": "bibliographic_identity"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    ambiguous = asyncio.run(w_bib._write_bibliography(state, bibtex=a.read_text()))
    assert ambiguous["status"] == "needs_selection" and len(ambiguous["bib_paths"]) == 2
    main = w_project.manuscript_main(state)
    old_main = main.read_bytes()
    saved = asyncio.run(w_bib._write_bibliography(state, bibtex=a.read_text(), bib_path="refs/a.bib"))
    assert saved["status"] == "success" and len(calls) == 2
    read = asyncio.run(w_bib._read_bibliography(state))
    assert read["input_binding"]["status"] == "current" and set(read["keys"]) == {"a", "b"}
    assert main.read_bytes() == old_main and not (working / "refs.bib").exists()
    cache = paper_dir(state) / "bibliography_check.json"
    before = cache.read_bytes()
    assert json.loads(before)["schema_version"] == 4
    b.write_text(b.read_text() + "\n")
    changed = asyncio.run(w_bib._read_bibliography(state, bib_path="refs/a.bib"))
    assert changed["input_binding"]["status"] == "stale"
    assert changed["unchecked"] == ["a"] and set(changed["keys"]) == {"a"}
    assert cache.read_bytes() == before and len(calls) == 2


def test_bibliography_check_race_does_not_overwrite_native_author_edits(tmp_path, monkeypatch):
    state = _state(tmp_path)
    working = _configured(state)
    path = working / "actual.bib"
    path.write_text("@misc{old,title={Old},url={https://example.org/old}}")

    async def resolve(*args):
        path.write_text("Concurrent author's edit")
        return {"status": "resolved"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    result = asyncio.run(w_bib._write_bibliography(state, bibtex="@misc{new,title={New},url={https://example.org/new}}"))
    assert result["status"] == "error" and "changed" in result["error"]
    assert path.read_text() == "Concurrent author's edit"
    assert not (paper_dir(state) / "bibliography_check.json").exists()


def test_imported_frozen_source_becomes_editable_in_its_own_working_copy(tmp_path):
    state = _state(tmp_path)
    source = state.project_worktree / "sources" / "extracted"
    source.mkdir(parents=True)
    original = source / "main.tex"
    original.write_text(r"\documentclass{article}\begin{document}Frozen study\end{document}")
    original.chmod(0o444)
    before = _sha(original)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success" and result["copied"]
    editable = manuscript_dir(state) / "main.tex"
    assert editable.stat().st_mode & stat.S_IWUSR
    editable.write_text("Actual edited bytes")
    assert not original.stat().st_mode & stat.S_IWUSR and _sha(original) == before


@pytest.mark.parametrize(
    "edit_flat,edit_source", [(True, False), (True, True), (False, True), (False, False)]
)
def test_native_export_preserves_edits_and_reports_body_identity(tmp_path, edit_flat, edit_source):
    from nodes.writing.tools.w_deliver import _submit_manuscript

    state = _state(tmp_path)
    state.workspace_records_dir = paper_dir(state)
    working = _configured(state)
    chapter = working / "parts/results.tex"
    chapter.write_text("ORIGINAL")
    first = asyncio.run(_submit_manuscript(state, source_only=True))
    assert first["status"] == "success"
    aid = first["artifact"]["id"]
    flat = state.find_artifact_path(aid)
    assert flat.parent == paper_dir(state)
    original = flat.read_text()
    assert "ORIGINAL" in original
    archive = Path(first["source_bundle_path"])
    old_sha = _sha(archive)
    saved = state.artifact_head(aid)
    old_receipt = state.hook_state.pop("writing_delivery_receipt")
    if edit_flat:
        # Exercise a Windows editor even when this test runs on POSIX.
        flat.write_text(original.replace("ORIGINAL", "FLAT_EDIT"), newline="\r\n")
        edited = flat.read_bytes()
    if edit_source:
        chapter.write_text("SOURCE_EDIT")
    result = asyncio.run(
        _submit_manuscript(
            state,
            reason="Revision",
            source_only=True,
            quality_status="needs_research",
            finish_author_segment=True,
        )
    )
    assert _sha(archive) == old_sha
    with zipfile.ZipFile(archive) as old:
        assert old.read("parts/results.tex") == b"ORIGINAL"
    if edit_flat:
        assert result["status"] == "error", result
        assert result["registration_status"] == "not_registered" and not result.get(
            "writing_segment_complete"
        )
        assert result["conflict"] == "reading_copy_modified"
        assert result["working_root"] == str(working) and result["reading_copy"] == str(flat)
        assert (
            "parts/results.tex" in result["source_files"]
            and result["main_tex"] == "tex/article.tex"
        )
        assert flat.read_bytes() == edited and b"FLAT_EDIT" in edited
        assert chapter.read_text() == ("SOURCE_EDIT" if edit_source else "ORIGINAL")
        assert state.artifact_head(aid).version == saved.version == old_receipt["artifact_version"]
        assert (
            state.artifact_head(aid).sha256 == saved.sha256 == old_receipt["artifact_content_hash"]
        )
        assert "writing_delivery_receipt" not in state.hook_state
        # The author reconciles the copy into the real chapter, without deleting either file.
        chapter.write_text("FLAT_EDIT")
        result = asyncio.run(_submit_manuscript(state, source_only=True))
    assert result["status"] == "success", result
    updated = state.read_artifact(aid)
    expected = chapter.read_text()
    assert expected in updated["content"] and expected in flat.read_text()
    assert result["reading_copy_changed"] is (edit_flat or edit_source)
    assert (updated["content_hash"] != saved.sha256) is (edit_flat or edit_source)
    assert (result["content_revision"] != first["content_revision"]) is (edit_flat or edit_source)
    assert (
        state.hook_state["writing_delivery_receipt"]["artifact_content_hash"]
        == updated["content_hash"]
    )
    with zipfile.ZipFile(result["source_bundle_path"]) as new:
        assert new.read("parts/results.tex").decode() == expected
    assert _sha(archive) == old_sha
    if not edit_flat and not edit_source:
        assert result["quality_status"] == "needs_research"


def test_export_rechecks_reading_copy_after_packaging(tmp_path, monkeypatch):
    from nodes.writing.tools import w_deliver, w_delivery_snapshot

    state = _state(tmp_path)
    _configured(state)
    first = asyncio.run(w_deliver._submit_manuscript(state, source_only=True))
    aid = first["artifact"]["id"]
    flat = state.find_artifact_path(aid)
    preserve = w_delivery_snapshot.preserve_delivery

    def edit_during_export(*args):
        pair = preserve(*args)
        flat.write_text("late edit")
        return pair

    monkeypatch.setattr(w_delivery_snapshot, "preserve_delivery", edit_during_export)
    result = asyncio.run(w_deliver._submit_manuscript(state, source_only=True, force=True))
    assert result["conflict"] == "reading_copy_modified"
    assert flat.read_text() == "late edit"
    assert state.artifact_head(aid).version == first["artifact"]["version"]
