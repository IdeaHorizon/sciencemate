"""The real figure executor writes business outputs while runtime state is RO."""
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.project_workspace import working_directory
from core.state import State
from core.tool_registry import execute


@pytest.mark.asyncio
async def test_real_render_uses_owned_workspace_and_runtime_owned_preparation(tmp_path, monkeypatch):
    from core import model_roles
    from core.sandbox import model_tool_roots, model_path_is_writable
    monkeypatch.delenv("HARNESS_MODEL_ROLES", raising=False)
    model_roles.install_from_environment(force=True)
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    workspace = working_directory(state)
    work = workspace / "work"
    work.mkdir()
    (work / "plot.py").write_text(
        "from PIL import Image, ImageDraw\n"
        "image = Image.new('RGB', (160, 100), 'white')\n"
        "ImageDraw.Draw(image).line([(10,90),(150,10)], fill='black', width=3)\n"
        "image.save('figure.png')\n")
    result = await execute("render_figure", state,
        output_name="scoped", caption="A real line drawing", alt_text="A line",
        code="import subprocess, sys\nsubprocess.run([sys.executable, 'work/plot.py'], check=True)\n",
        output_files=["figure.png"], source_artifact_ids=[])
    assert result["status"] == "success", result
    assert (workspace / "figure.png").is_file()
    assert list((state.root / "figure_preparations").glob("*.json"))
    writable, readonly = model_tool_roots(state)
    assert state.root.resolve() in readonly and state.root.resolve() not in writable
    assert model_path_is_writable(state, workspace / "figure.png")
    assert not model_path_is_writable(state, state.root / "figure_preparations" / "receipt.json")
    assert Path(result["files"][0]["absolute_path"]).read_bytes() == (workspace / "figure.png").read_bytes()


@pytest.mark.parametrize("route", ["render_figure", "render_illustration"])
@pytest.mark.asyncio
async def test_host_figure_writer_rejects_workspace_symlink_into_control(tmp_path, route):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    control = state.root / "approvals"
    control.mkdir()
    original = control / "original.json"
    original.write_text("original control bytes")
    alias = tmp_path / "redirected-figure-workspace"
    alias.symlink_to(control, target_is_directory=True)
    state.workspace_root = alias
    args = ({"output_name": "scoped", "caption": "Draft", "alt_text": "Draft",
             "code": "print('unused')", "output_files": ["figure.png"], "source_artifact_ids": []}
            if route == "render_figure" else
            {"request_id": "draft", "svg_text": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"/>'})
    result = await execute(route, state, **args)
    assert result["status"] == "error", result
    assert original.read_text() == "original control bytes"
    assert set(control.iterdir()) == {original}
