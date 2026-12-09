"""Shared interfaces retain native Writing inputs and physical execution truth."""
from pathlib import Path

import pytest
from PIL import Image

from core import model_roles
from core.conversation_store import tool_result_is_unconfirmed
from core.state import State
from core.project_workspace import working_directory
from shared.lib import process_control, pdf_toolchain
from shared.tools.library import latex, visual_source


@pytest.mark.asyncio
async def test_real_visual_conversion_unknown_never_calls_the_model(tmp_path, monkeypatch):
    state = State.new("writing", tmp_path / "runs")
    source = working_directory(state) / "visible.png"
    Image.new("RGB", (20, 10), "red").save(source)
    binding = model_roles.RoleBinding(role="visual_review", provider="openai_compatible",
        model="never-called", base_url="https://vision.invalid/v1")
    monkeypatch.setattr(model_roles, "resolve", lambda role: binding)
    original = process_control.ProcessTree.settle
    settlements = []
    def uncertain(tree, *, grace_s=1.0):
        result = original(tree, grace_s=grace_s)
        settlements.append(result)
        return {**result, "cleanup_confirmed": False,
                "errors": [*result.get("errors", []), "injected_conversion_cleanup_uncertainty"]}
    monkeypatch.setattr(process_control.ProcessTree, "settle", uncertain)
    async def forbidden(*args, **kwargs):
        pytest.fail("Vision must not start after an unconfirmed converter")
    monkeypatch.setattr(visual_source.LLMClient, "chat", forbidden)
    result = await visual_source._inspect_visual_source(state, str(source), "Read the field")
    assert tool_result_is_unconfirmed(result) and result["status"] == "unknown", result
    assert result["visual_status"] == "not_sent" and not result["completed"]
    assert result["process_tree_receipt"]["cleanup_confirmed"] is False
    assert len(settlements) == 1
    assert (Path(result["conversion_path"]) / "image-1.png").is_file()
    assert not list((state.root / "visual_inspections").glob("*/result.json"))


@pytest.mark.asyncio
async def test_cancelled_compile_never_runs_diagnostics_or_promotes(tmp_path, monkeypatch):
    state = State.new("writing", tmp_path / "runs")
    async def cancelled(*args, **kwargs):
        return latex.CompileRun("cancelled", None, [["cancelled-tex"]], b"", b"", "latexmk", "latexmk")
    async def forbidden(*args, **kwargs):
        pytest.fail("Cancelled compile must not start a diagnostic or another sample")
    monkeypatch.setattr(latex, "run_tex", cancelled)
    monkeypatch.setattr(pdf_toolchain, "measure", forbidden)
    result = await latex._compile_latex(state, tex_source="document", output_name="cancelled")
    assert result["status"] == "cancelled" and result["returncode"] is None
    assert "pdf_path" not in result and not state.list_artifacts("latex_build_receipt", own_only=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("compiler", ["latexmk", "tectonic"])
async def test_cancelled_toolchain_measurement_is_not_cached_broken(tmp_path, monkeypatch, compiler):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "afs"))
    state = State.new("writing", tmp_path / "runs")
    monkeypatch.setattr(pdf_toolchain, "identity", lambda *_: {"compiler": compiler})
    runs = []
    async def cancelled(*args, **kwargs):
        runs.append(args)
        return latex.CompileRun("cancelled", None, [[compiler]], b"", b"", compiler, compiler)
    monkeypatch.setattr(latex, "run_tex", cancelled)
    async def forbidden(*args, **kwargs):
        pytest.fail("Cancelled measurement cannot acquire packages")
    monkeypatch.setattr(pdf_toolchain, "acquire_packages", forbidden)
    result = await pdf_toolchain.measure(state)
    assert result["status"] == "cancelled" and result["works"] is None
    assert len(runs) == 1 and pdf_toolchain.read_record() is None


@pytest.mark.asyncio
async def test_native_build_hashes_the_staged_inputs_before_author_edits(tmp_path, monkeypatch):
    import hashlib
    import json
    state = State.new("writing", tmp_path / "runs")
    source = working_directory(state) / "native"
    source.mkdir()
    main = source / "main.tex"
    original = "Author input supplied to this compiler"
    main.write_text(original)
    async def compiler(_state, cwd, name, engine, timeout, **options):
        assert options["recorder"] is True
        assert (cwd / name).read_text() == original
        main.write_text("Author edit made during the compile")
        (cwd / "main.pdf").write_bytes(b"%PDF-1.4\nreal staged output")
        (cwd / "main.fls").write_text("INPUT main.tex\nOUTPUT main.aux\n")
        return latex.CompileRun("done", 0, [["compiler", name]], b"", b"", "latexmk", "latexmk")
    monkeypatch.setattr(latex, "run_tex", compiler)
    result = await latex._compile_latex(state, source_dir=str(source), main_tex="main.tex",
                                        project_cwd="root", record_dependencies=True)
    assert result["status"] == "success", result
    record = json.loads(Path(result["build_provenance_path"]).read_text())
    digest = hashlib.sha256(original.encode()).hexdigest()
    assert record["main_tex_sha256"] == digest
    assert result["project_dependencies"]["files"] == [{"path": "main.tex", "sha256": "sha256:" + digest}]
    assert main.read_text() == "Author edit made during the compile"
