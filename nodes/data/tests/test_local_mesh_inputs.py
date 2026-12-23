"""Keep explicit mesh inputs identifiable across Data tool calls."""

from pathlib import Path

import pytest

from core.project_workspace import working_directory
from core.state import State
from nodes.data.tools.scientific_mesh import _resolve_mesh_path, prepare_scientific_mesh
from nodes.data.workspace import generated_root


@pytest.mark.asyncio
async def test_missing_explicit_file_is_not_replaced_by_pending_geometry(tmp_path):
    state = State.new("data", tmp_path / "runs")
    other = state.root / "other.step"
    other.touch()
    pending = {"path": str(other)}
    state.hook_state["scientific_mesh_pending_asset_evaluation"] = pending
    result = await prepare_scientific_mesh(state=state, parameters={"geometry_file": "missing.step"})
    assert result["status"] == "needs_revision"
    assert "missing.step" in result["error"]
    assert state.hook_state["scientific_mesh_pending_asset_evaluation"] == pending


@pytest.mark.asyncio
async def test_generated_file_requires_exact_path_if_workspace_name_collides(tmp_path):
    state = State.new("data", tmp_path / "runs")
    mesh = generated_root(state) / "body.msh"
    mesh.parent.mkdir(parents=True, exist_ok=True)
    mesh.touch()
    assert _resolve_mesh_path(state, mesh.name) == mesh.resolve()
    (working_directory(state) / mesh.name).touch()
    result = await prepare_scientific_mesh(state=state, operation="convert", coordinate_files=[mesh.name])
    assert result["status"] == "needs_revision"
    assert "Ambiguous" in result["error"] and mesh.name in result["error"]
    assert _resolve_mesh_path(state, mesh) == mesh.resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize("minimum, expected", [(2, "pass"), (3, "fail")])
async def test_convert_reads_generated_mesh_and_honors_review(tmp_path, minimum, expected):
    state = State.new("data", tmp_path / "runs")
    source = generated_root(state) / "square.msh"
    source.parent.mkdir(parents=True, exist_ok=True)
    # A unit square with two triangles. Reading MSH2 needs no external solver.
    source.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n4\n1 0 0 0\n2 1 0 0\n3 0 1 0\n4 1 1 0\n$EndNodes\n"
        "$Elements\n2\n1 2 2 1 1 1 2 3\n2 2 2 1 1 2 4 3\n$EndElements\n",
        encoding="ascii",
    )
    result = await prepare_scientific_mesh(
        state=state, operation="convert", coordinate_files=[source.name],
        parameters={"mesh_dimension": 2, "min_2d_elements": minimum,
                    "convert_to_openfoam": False, "write_tecplot": False},
    )
    assert result["mesh_review"]["status"] == expected
    assert Path(result["geometry_file"]) == source.resolve()
    if expected == "pass":
        assert result["status"] == "success" and result["deliverable_valid"]
        assert Path(result["mesh_file"]).read_bytes() == source.read_bytes()
    else:
        assert result["status"] == "error" and not result["deliverable_valid"]
        assert result["mesh_file"] is None
        assert result["diagnostic_assets"]


@pytest.mark.asyncio
async def test_profile_requires_coordinates_not_a_geometry_asset(tmp_path):
    state = State.new("data", tmp_path / "runs")
    solid = state.root / "body.step"
    solid.touch()
    result = await prepare_scientific_mesh(state=state, operation="build_profile", coordinate_files=[solid])
    assert result["status"] == "error"
    assert "XY" in result["error"] and solid.name in result["error"]


@pytest.mark.asyncio
async def test_absolute_mesh_input_respects_project_read_scope(tmp_path):
    state = State.new("data", tmp_path / "runs")
    project = tmp_path / "project"
    project.mkdir()
    state.project_worktree = project
    outside = tmp_path / "outside.step"
    outside.touch()
    result = await prepare_scientific_mesh(state=state, parameters={"geometry_file": str(outside)})
    assert result["status"] == "needs_revision"
    assert outside.name in result["error"]
