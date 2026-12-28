"""Specialist host adapters must respect the same originals as generic writes."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from core import materials, paths
from core.project_workspace import ProjectWorkspaceError, run_scratch_directory
from core.side_effect_contract import declare_read_only
from core.tool_registry import execute
from tests.test_read_only_project_originals import _state, project  # noqa: F401


def test_plan_uses_a_readable_private_revision_instead_of_overwriting_an_existing_draft(project):
    from nodes.analysis.tools.artifact_staging import draft_path, read_selected_draft, stage_draft

    state = _state(project, "analysis")
    old = paths.analysis_drafts_dir(state, create=True) / "research_plan.md"
    old.write_text("original")
    declare_read_only(state)
    draft = stage_draft(state, "research_plan", "plan v1")
    stage_draft(state, "research_plan", "plan v2")
    assert read_selected_draft(state, draft["staged_file"]) == "plan v1"
    assert draft_path(state, "research_plan").is_relative_to(run_scratch_directory(state))
    assert draft_path(state, "research_plan").read_text() == "plan v2"
    assert old.read_text() == "original"
    assert list(old.parent.iterdir()) == [old]
    with pytest.raises(ValueError):
        stage_draft(state, "../escape", "bad")


def test_data_private_calculations_and_cleanup_never_touch_project_sources(project):
    from nodes.data.tools.coordinate_profile import build_coordinate_profile
    from nodes.data.tools.package_publisher import (
        cleanup_generated_workspaces, publish_dataset_delivery, save_failed_review,
    )
    from nodes.data.workspace import work_root

    state = _state(project)
    old = state.workspace_root / "data_preprocessing/derived_geometry/closed_profile.dat"
    old.parent.mkdir(parents=True)
    old.write_text("user profile")
    original = work_root(state) / "original.csv"
    original.parent.mkdir(parents=True)
    original.write_text("user data")
    declare_read_only(state)
    result = asyncio.run(build_coordinate_profile(state=state, coordinate_text="0 0\n1 0\n0.5 1\n"))
    profile = Path(result["coordinate_profile_path"])
    assert profile.is_relative_to(run_scratch_directory(state)) and "0.5 1" in profile.read_text()
    staging = work_root(state)
    staging.mkdir(parents=True)
    review = save_failed_review(state, staging, {"status": "failed"})
    assert review.is_file() and review.is_relative_to(run_scratch_directory(state))
    with pytest.raises(ProjectWorkspaceError):
        publish_dataset_delivery(state, staging=staging, final=old.parent,
                                 artifact_name="sample", content={})
    assert cleanup_generated_workspaces(state) == [str(staging)]
    assert original.read_text() == "user data"
    assert old.read_text() == "user profile"


def test_data_cleanup_does_not_follow_an_alias_even_within_its_workspace(project):
    from nodes.data.tools.package_publisher import cleanup_generated_workspaces
    from nodes.data.workspace import work_root

    state = _state(project)
    root = work_root(state)
    root.parent.mkdir(parents=True)
    original = state.workspace_root / "original"
    original.mkdir()
    root.symlink_to(original, target_is_directory=True)
    with pytest.raises(ProjectWorkspaceError):
        cleanup_generated_workspaces(state)
    assert original.is_dir()


@pytest.mark.parametrize("kind", ["runtime/logs", "repro"])
def test_experiment_run_outputs_are_isolated_but_other_nodes_can_still_query_paths(project, kind):
    from nodes.experiment.tools.path_roles import experiment_output_dir

    state = _state(project, "experiment")
    old = experiment_output_dir(state, kind, create=True) / "commands.jsonl"
    old.write_text("old")
    declare_read_only(state)
    new = experiment_output_dir(state, kind, create=True)
    assert new.is_relative_to(run_scratch_directory(state))
    (new / old.name).write_text("new")
    assert experiment_output_dir(state, kind) == new
    assert old.read_text() == "old"
    reader = _state(project, "writing")
    declare_read_only(reader)
    assert experiment_output_dir(reader, kind) == old.parent


@pytest.mark.parametrize("protected", [False, True])
def test_extraction_preserves_existing_siblings_and_frames_private_materials(project, protected):
    from shared.tools.library.materials_extract import extract_material, extracted_dir

    state = _state(project)
    source = materials.materials_dir(project) / "evidence.zip"
    source.parent.mkdir(exist_ok=True)
    with ZipFile(source, "w") as archive:
        archive.writestr("sample.csv", "observations")
        archive.writestr("data/C:/invalid.csv", "unsafe")
    target = extracted_dir(project, source.name)
    previous = target.with_suffix(".extracted.partial") / "original"
    previous.parent.mkdir()
    previous.write_text("keep")
    if protected:
        declare_read_only(state)
    result = asyncio.run(extract_material(state=state, name=source.name))
    assert result["status"] == "success" and result["files"] == 1, result
    path = project / result["path"]
    assert path.is_relative_to(run_scratch_directory(state)) == protected
    assert previous.read_text() == "keep"
    assert target.exists() != protected
    assert asyncio.run(extract_material(state=state, name=source.name))["already_extracted"]
    read = asyncio.run(execute("read_file", state, path=str(path / "sample.csv")))
    assert read["provenance"]["via"] == "resources"
    assert read["provenance"]["source"].endswith("evidence.zip.extracted/sample.csv")


@pytest.mark.parametrize("kind", ["text", "bytes", "copy"])
def test_writing_new_evidence_cannot_replace_a_file_created_after_resolution(project, monkeypatch, kind):
    from nodes.writing.tools import w_common

    state = _state(project, "writing")
    declare_read_only(state)
    target = state.workspace_root / "review.txt"
    check = w_common.checked_write_path

    def concurrent_writer(*args, **kwargs):
        path = check(*args, **kwargs)
        path.write_text("original")
        return path

    monkeypatch.setattr(w_common, "checked_write_path", concurrent_writer)
    with pytest.raises(FileExistsError):
        if kind == "copy":
            w_common.copy_file(state, state.workspace_root / "main.tex", target)
        elif kind == "text":
            w_common.write_text(state, target, "new")
        else:
            w_common.write_bytes(state, target, b"new")
    assert target.read_text() == "original"


def test_figure_replay_is_immutable_and_cannot_be_redirected(project):
    from nodes.postprocess.tools.figure import _store_frozen_source, VisualContractError

    state = _state(project, "postprocess")
    target = state.workspace_root / "figure_src/run.py"
    _store_frozen_source(state, target, b"prior")
    _store_frozen_source(state, target, b"prior")
    with pytest.raises(VisualContractError):
        _store_frozen_source(state, target, b"modified")
    alias = target.with_name("alias.py")
    alias.symlink_to(target)
    with pytest.raises(VisualContractError):
        _store_frozen_source(state, alias, b"new")
    assert target.read_bytes() == b"prior"


@pytest.mark.parametrize("alias", ["symlink", "hardlink", "read_only"])
def test_reproduction_evidence_rejects_linked_or_protected_targets(project, alias):
    from nodes.experiment.tools.path_roles import experiment_output_dir
    from nodes.experiment.tools.repro_snapshot import _write_rerun_script

    state = _state(project, "experiment")
    declare_read_only(state)
    original = project / "data/raw.csv"
    target = experiment_output_dir(state, "repro", create=True) / "rerun.sh"
    if alias == "symlink":
        target.symlink_to(original)
    elif alias == "hardlink":
        target.hardlink_to(original)
    else:
        target.write_text("readonly")
        target.chmod(0o444)
    with pytest.raises(ProjectWorkspaceError):
        _write_rerun_script(target, [], [])
    assert original.read_text() == "original\n"
    if alias == "read_only":
        assert target.read_text() == "readonly"


def test_mesh_ingest_never_replaces_a_project_directory_through_an_alias(project):
    from nodes.data.tools.package_publisher import stage_runtime_mesh_asset
    from nodes.data.tools.web_search import _extract_mesh_archive
    from nodes.data.workspace import work_root

    state = _state(project)
    declare_read_only(state)
    stage = work_root(state)
    stage.mkdir(parents=True)
    original = project / "data/raw.csv"
    archive = stage / "mesh.zip"
    with ZipFile(archive, "w") as zipfile:
        zipfile.writestr("raw.csv", "new")
    (stage / "mesh").symlink_to(original.parent, target_is_directory=True)
    with pytest.raises(ProjectWorkspaceError):
        _extract_mesh_archive(archive)
    (stage / "constant").mkdir()
    (stage / "constant/polyMesh").symlink_to(original.parent, target_is_directory=True)
    with pytest.raises(ProjectWorkspaceError):
        stage_runtime_mesh_asset({"polyMesh_dir": str(project / "paper")}, stage)
    assert original.read_text() == "original\n"


@pytest.mark.parametrize("tool", ["bash", "python"])
def test_experiment_can_run_and_log_in_private_work_without_a_project_write_grant(
    project, monkeypatch, tool,
):
    from core import isolation
    from nodes.experiment.tools import safe_bash
    from nodes.experiment.tools.path_roles import experiment_output_dir
    from nodes.experiment.tools.run_contract import _classify_experiment_scope

    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        pytest.skip("requires a native sandbox")
    native = "darwin" if sys.platform == "darwin" else "linux"
    monkeypatch.setenv(isolation.EXECUTOR_ENV, native)
    isolation._reset_for_tests()
    try:
        if isolation.Invariant.WRITE_BOUNDARY not in isolation.select_backend(native).capabilities():
            pytest.skip("native write isolation unavailable")
        state = _state(project, "experiment")
        old = experiment_output_dir(state, "runtime", create=True) / "sample.csv"
        old.write_text("original")
        declare_read_only(state)
        state.hook_state["node_inputs"] = {
            "experiment_focus": "Verify isolated shell output", "stage": "diagnostic",
            "prereg_assignment": {"kind": "none", "reason": "Local boundary check."},
        }
        scope = asyncio.run(_classify_experiment_scope(
            state, scope="operation", operation_category="other", reason="Check private logs."))
        assert scope["status"] == "success", scope
        if tool == "bash":
            result = asyncio.run(safe_bash._safe_run_bash(state, "printf 42 > sample.csv", timeout=30))
        else:
            result = asyncio.run(safe_bash._safe_execute_python(
                state, "from pathlib import Path\nPath('sample.csv').write_text('42')", timeout=30))
        assert result["status"] == "success", result
        work = Path(result["workdir"])
        assert work.is_relative_to(run_scratch_directory(state))
        assert (work / old.name).read_text() == "42"
        assert Path(result["log_path"]).is_relative_to(work)
        assert old.read_text() == "original"
        assert safe_bash._classify_write_path(state.root / "transcript.jsonl", state)[0] != "safe"
    finally:
        isolation._reset_for_tests()
