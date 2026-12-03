"""Direct adapters preserve real process uncertainty without Core's overlay."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from core import paths
from core.conversation_store import tool_result_is_unconfirmed
from core.project_workspace import working_directory
from core.state import State
from shared.lib import process_control
from shared.tools import builtin
from shared.tools.library import latex

TEX = r"\documentclass{article}\begin{document}A bounded compiler result.\end{document}"
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect x="10" y="10" width="80" height="80"/></svg>'


def _uncertain_cleanup(monkeypatch, *, at=1):
    original = process_control.ProcessTree.settle
    observed = []
    def settle(tree, *, grace_s=1.0):
        result = original(tree, grace_s=grace_s)
        observed.append(result)
        if len(observed) == at:
            return {**result, "cleanup_confirmed": False,
                    "errors": [*result.get("errors", []), "injected_cleanup_observation_unavailable"]}
        return result
    monkeypatch.setattr(process_control.ProcessTree, "settle", settle)
    return observed


def _assert_unknown(result):
    assert result["status"] == "unknown" and tool_result_is_unconfirmed(result), result
    assert result["execution_outcome"] == "unconfirmed" and not result["safe_to_retry"]
    assert result["returncode"] is None
    assert result["process_tree_receipt"]["cleanup_confirmed"] is False


@pytest.mark.asyncio
async def test_direct_native_bash_does_not_call_unconfirmed_cleanup_done(tmp_path, monkeypatch):
    state = State.new("postprocess", tmp_path / "runs")
    observed = _uncertain_cleanup(monkeypatch)
    result = await builtin._run_bash(state, "printf 'payload-ran\\n'", timeout=30)
    _assert_unknown(result)
    assert "payload-ran" in result["stdout_tail"] and len(observed) == 1
    assert result["process_tree_receipt"]["payload_status"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("compiler", ["latexmk", "pdflatex", "tectonic"])
async def test_direct_compile_unknown_never_falls_back_or_promotes_a_pdf(tmp_path, monkeypatch, compiler):
    binary = shutil.which(compiler)
    if not binary:
        pytest.skip(f"{compiler} is not installed")
    state = State.new("writing", tmp_path / "runs")
    monkeypatch.setattr(latex, "_resolve_compiler", lambda engine="xelatex": (compiler, binary))
    from shared.lib import pdf_toolchain
    async def forbidden(*args, **kwargs):
        pytest.fail("An unconfirmed compiler cannot launch an acquisition or diagnostic fallback")
    monkeypatch.setattr(pdf_toolchain, "acquire_packages", forbidden)
    monkeypatch.setattr(pdf_toolchain, "measure", forbidden)
    observed = _uncertain_cleanup(monkeypatch)
    result = await latex._compile_latex(state, tex_source=TEX, output_name="paper", engine="pdflatex", timeout=30)
    _assert_unknown(result)
    assert len(observed) == 1 and len(result["commands"]) == 1
    assert not list(paths.latex_build_dir(state, output_name="paper").glob("*.pdf"))
    assert not list(paths.latex_build_dir(state, output_name="paper").glob("*.build.json"))
    if compiler != "tectonic":
        assert list(Path(result["workdir"]).glob("*.pdf")), "The real completed compiler wrote only a scratch PDF"


@pytest.mark.asyncio
async def test_direct_tikz_unknown_does_not_finish_or_promote_outputs(tmp_path, monkeypatch):
    binary = shutil.which("pdflatex")
    if not binary:
        pytest.skip("pdflatex is not installed")
    from nodes.postprocess import diagram_compiler
    from nodes.postprocess.tools import figure
    state = State.new("postprocess", tmp_path / "runs")
    work = working_directory(state) / diagram_compiler.TIKZ_WORK_DIR
    work.mkdir()
    (work / "figure.tex").write_text(TEX)
    monkeypatch.setattr(latex, "_resolve_compiler", lambda engine="xelatex": ("pdflatex", binary))
    def forbidden(*args, **kwargs):
        pytest.fail("An unconfirmed PDF must not be promoted to figure outputs")
    monkeypatch.setattr(diagram_compiler, "finish_tikz_outputs", forbidden)
    observed = _uncertain_cleanup(monkeypatch)
    result = await figure._finish_tikz_render(state, working_directory(state), timeout=30)
    _assert_unknown(result)
    assert len(observed) == 1 and (work / "figure.pdf").is_file()
    assert not state.list_artifacts("figure", own_only=True)


@pytest.mark.asyncio
async def test_direct_author_render_unknown_cannot_mint_existing_real_pixels(tmp_path, monkeypatch):
    from nodes.postprocess.tools import figure
    state = State.new("postprocess", tmp_path / "runs")
    observed = _uncertain_cleanup(monkeypatch)
    async def forbidden(*args, **kwargs):
        pytest.fail("An unconfirmed render must not start its witness or a second render")
    from shared.tools.library import visual_source
    monkeypatch.setattr(visual_source, "_observe_visual_source", forbidden)
    result = await figure._render_figure(state, output_name="line", caption="Line", alt_text="Line",
        output_files=["line.png"], source_artifact_ids=[],
        code="from PIL import Image\nImage.new('RGB', (80,60), 'white').save('line.png')\n", timeout=30)
    _assert_unknown(result)
    assert len(observed) == 1 and (working_directory(state) / "line.png").is_file()
    assert not state.list_artifacts("figure", own_only=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["render_svg_png", "trial_render", "render_illustration"])
async def test_direct_svg_adapters_keep_unknown_and_never_mint_or_start_review(tmp_path, monkeypatch, adapter):
    from nodes.postprocess import svg_render
    from nodes.postprocess.tools import illustration
    state = State.new("postprocess", tmp_path / "runs")
    # Isolate renderer availability while keeping the actual Python process,
    # OS wall, output write and real process settlement intact. Cairo itself
    # is not required to exercise this propagation contract.
    monkeypatch.setattr(svg_render, "RENDER_REQUIREMENTS", [])
    monkeypatch.setattr(svg_render, "_render_script", lambda svg, out, width:
        f"from PIL import Image\nImage.new('RGB',(80,60),'white').save({str(out)!r})\n")
    async def forbidden(*args, **kwargs):
        pytest.fail("An unconfirmed raster must not start a review or mint an artifact")
    from shared.tools.library import visual_source
    monkeypatch.setattr(visual_source, "_observe_visual_source", forbidden)
    observed = _uncertain_cleanup(monkeypatch)
    target = working_directory(state) / "preview.png"
    if adapter == "render_illustration":
        result = await illustration._render_illustration(state, request_id="draft", svg_text=SVG, timeout=30)
    else:
        result = await getattr(svg_render, adapter)(state, SVG, target, timeout=30)
    _assert_unknown(result)
    assert len(observed) == 1
    assert list(working_directory(state).rglob("*.png")), "A real raster was written before uncertainty"
    assert not state.list_artifacts("figure", own_only=True)


def _minimal_toolchain_samples(monkeypatch):
    binary = shutil.which("pdflatex")
    if not binary:
        pytest.skip("pdflatex is not installed")
    from shared.lib import pdf_toolchain
    monkeypatch.setattr(latex, "_resolve_compiler", lambda engine="xelatex": ("pdflatex", binary))
    def samples(work):
        for name in pdf_toolchain.ACQUISITION_PROBES:
            (work / name).write_text(TEX)
    monkeypatch.setattr(pdf_toolchain, "_write_samples", samples)
    return pdf_toolchain


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["acquire_packages", "measure"])
async def test_direct_toolchain_unknown_stops_samples_retains_staging_and_never_records_broken(tmp_path, monkeypatch, action):
    toolchain = _minimal_toolchain_samples(monkeypatch)
    state = State.new("writing", tmp_path / "runs")
    def forbidden(*args, **kwargs):
        pytest.fail("Physical uncertainty must not be cached as a broken toolchain")
    monkeypatch.setattr(toolchain, "_write_record", forbidden)
    observed = _uncertain_cleanup(monkeypatch)
    result = await getattr(toolchain, action)(state)
    assert len(observed) == 1
    if action == "acquire_packages":
        assert isinstance(result, latex.CompileRun) and result.status == "unknown"
        staging = Path(result.workdir)
    else:
        _assert_unknown(result)
        assert result["works"] is None
        assert "尚未确认" in toolchain.describe(result) and "不可用" not in toolchain.describe(result)
        staging = Path(result["staging_path"])
    assert staging.is_dir() and (staging / "probe.tex").is_file()
    # The injected uncertainty happened after the real test process was
    # actually cleaned. Only now may this test remove its own retained files.
    shutil.rmtree(staging.parent if action == "acquire_packages" else staging)


@pytest.mark.asyncio
async def test_direct_compile_keeps_unknown_from_its_actual_diagnostic_process(tmp_path, monkeypatch):
    toolchain = _minimal_toolchain_samples(monkeypatch)
    original = latex.run_tex
    async def manuscript_has_a_known_failure(state, directory, name, engine, timeout, **kwargs):
        if name == "paper.tex":
            return latex.CompileRun("done", 1, [["manuscript-compiler"]], b"", b"known non-TeX failure", "pdflatex", "pdflatex", str(directory))
        return await original(state, directory, name, engine, timeout, **kwargs)
    monkeypatch.setattr(latex, "run_tex", manuscript_has_a_known_failure)
    def forbidden(*args, **kwargs):
        pytest.fail("An unknown diagnostic must not be written as a broken toolchain")
    monkeypatch.setattr(toolchain, "_write_record", forbidden)
    observed = _uncertain_cleanup(monkeypatch)
    state = State.new("writing", tmp_path / "runs")
    result = await latex._compile_latex(state, tex_source=TEX, output_name="paper", engine="pdflatex", timeout=30)
    _assert_unknown(result)
    assert len(observed) == 1 and result["works"] is None
    staging = Path(result["staging_path"])
    assert staging.is_dir() and not list(paths.latex_build_dir(state, output_name="paper").glob("*.pdf"))
    shutil.rmtree(staging)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["run_tex", "measure"])
async def test_acquisition_unknown_is_not_recompiled_as_the_manuscript(tmp_path, monkeypatch, caller):
    toolchain = _minimal_toolchain_samples(monkeypatch)
    state = State.new("writing", tmp_path / "runs")
    observed = _uncertain_cleanup(monkeypatch)
    original_acquire = toolchain.acquire_packages
    async def acquire_with_actual_compiler(state, **kwargs):
        # The selected normal compiler may lack its cache. Acquisition still
        # uses a real installed engine; only its cleanup observation is denied.
        monkeypatch.setattr(latex, "_resolve_compiler", lambda engine="xelatex": ("pdflatex", shutil.which("pdflatex")))
        return await original_acquire(state, **kwargs)
    monkeypatch.setattr(toolchain, "acquire_packages", acquire_with_actual_compiler)
    real_process = latex._run_process
    commands = []
    async def known_cache_failure_then_actual_process(state, command, cwd, timeout, **kwargs):
        commands.append(command)
        if len(commands) == 1:
            return "done", 1, b"", b"cache not yet populated"
        return await real_process(state, command, cwd, timeout, **kwargs)
    monkeypatch.setattr(latex, "_run_process", known_cache_failure_then_actual_process)
    monkeypatch.setattr(latex, "_resolve_compiler", lambda engine="xelatex": ("tectonic", "tectonic"))
    work = working_directory(state)
    (work / "paper.tex").write_text(TEX)
    if caller == "run_tex":
        run = await latex.run_tex(state, work, "paper.tex", "pdflatex", 30)
        assert run.status == "unknown" and run.commands == commands
        staging = Path(run.workdir)
    else:
        result = await toolchain.measure(state, timeout=30)
        _assert_unknown(result)
        assert result["commands"] == commands
        staging = Path(result["staging_path"])
    assert len(commands) == 2 and len(observed) == 1
    assert staging.is_dir() and staging != work and staging.parent.name.startswith("hf-pdf-acquire-")
    shutil.rmtree(staging.parent)
