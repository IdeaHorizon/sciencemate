"""A delivered manuscript must not freeze the working copy its author edits.

Delivered versions already carry their own immutable copies under
``paper/deliveries/<digest>/inputs/``; the snapshot note says subsequent
working edits do not update them. Freezing the live working root for every
later writing run also froze ``paper/manuscript_project.json`` (it is captured
as a source input), i.e. the only tool that can re-point the working root
(``configure_manuscript_project``) was refused too, so revision deadlocked.
"""
import json
import subprocess

import pytest

from core.bootstrap import bootstrap
from core.ledger import write_record
from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from core.sandbox import model_path_is_writable
from core.state import State


def _project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    paper = root / "paper"
    work = paper / "formatted-manuscript"
    (work / "sections").mkdir(parents=True)
    (work / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}v49\\end{document}\n", encoding="utf-8")
    (work / "sections" / "abstract.tex").write_text("v49 abstract\n", encoding="utf-8")
    imported = paper / "imported_v49"
    imported.mkdir()
    (imported / "main.tex").write_text("archived bytes\n", encoding="utf-8")
    (paper / "manuscript_project.json").write_text(json.dumps({
        "schema_version": 1, "working_root": "paper/formatted-manuscript",
        "main_tex": "main.tex", "engine": "pdflatex", "project_cwd": "root",
        "import_kind": "directory", "source_role": "manuscript",
    }), encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@example.invalid",
                    "-c", "user.name=fixture", "commit", "-qm", "fixture"], check=True)
    return root, paper, work, imported


def _delivered_by_another_run(root, paper, work, imported, *extra):
    sources = [
        {"path": (work / "main.tex").relative_to(root).as_posix()},
        {"path": (work / "sections" / "abstract.tex").relative_to(root).as_posix()},
        {"path": (paper / "manuscript_project.json").relative_to(root).as_posix()},
        {"path": (imported / "main.tex").relative_to(root).as_posix()},
    ]
    sources.extend({"path": path.relative_to(root).as_posix()} for path in extra)
    write_record(
        root, artifact_type="manuscript", name="manuscript",
        content="\\documentclass{article}\\begin{document}v49\\end{document}\n",
        directory="paper",
        metadata={"delivery_snapshot": {"schema_version": 1, "root": "paper/deliveries/abc",
                                       "source_files": sources}},
        produced_by_node_type="writing", produced_by_run_id="run_previous0001",
    )


def test_the_authoring_working_root_stays_writable_after_a_delivery(tmp_path):
    bootstrap()
    root, paper, work, imported = _project(tmp_path)
    _delivered_by_another_run(root, paper, work, imported)
    state = State.new("writing", tmp_path / "runs", project_worktree=root)
    assert model_path_is_writable(state, work / "main.tex") is True
    assert model_path_is_writable(state, work / "sections" / "abstract.tex") is True
    # The descriptor is a framework record: freezing it disables the only tool
    # (configure_manuscript_project) that can re-point the working root.
    assert model_path_is_writable(state, paper / "manuscript_project.json") is True


def test_a_delivered_snapshot_outside_the_working_root_stays_read_only(tmp_path):
    bootstrap()
    root, paper, work, imported = _project(tmp_path)
    _delivered_by_another_run(root, paper, work, imported)
    state = State.new("writing", tmp_path / "runs", project_worktree=root)
    assert model_path_is_writable(state, imported / "main.tex") is False


@pytest.mark.parametrize("value", [
    ".", "paper", "paper/../paper", "paper/latex_build", "paper/rendered",
    "paper/review_snapshots", "paper/deliveries", "outside", "", None,
])
def test_invalid_working_root_does_not_unfreeze_sources(tmp_path, value):
    bootstrap()
    root, paper, work, imported = _project(tmp_path)
    _delivered_by_another_run(root, paper, work, imported)
    descriptor = paper / "manuscript_project.json"
    data = json.loads(descriptor.read_text(encoding="utf-8"))
    descriptor.write_text(json.dumps({**data, "working_root": value}), encoding="utf-8")
    state = State.new("writing", tmp_path / "runs", project_worktree=root)
    for source in (imported / "main.tex", work / "main.tex"):
        with pytest.raises(ProjectWorkspaceError):
            resolve_tool_path(state, str(source), write=True)
    assert model_path_is_writable(state, descriptor)


def test_descriptor_names_inside_an_archive_are_still_frozen(tmp_path):
    bootstrap()
    root, paper, work, imported = _project(tmp_path)
    archived = imported / "manuscript_project.json"
    archived.write_text("{}", encoding="utf-8")
    _delivered_by_another_run(root, paper, work, imported, archived)
    state = State.new("writing", tmp_path / "runs", project_worktree=root)
    assert not model_path_is_writable(state, archived)
    assert model_path_is_writable(state, paper / "manuscript_project.json")


def test_a_symlink_cannot_redirect_the_exception_to_imported_sources(tmp_path):
    bootstrap()
    root, paper, work, imported = _project(tmp_path)
    _delivered_by_another_run(root, paper, work, imported)
    try:
        (paper / "alias").symlink_to(imported, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    descriptor = paper / "manuscript_project.json"
    data = json.loads(descriptor.read_text(encoding="utf-8"))
    descriptor.write_text(json.dumps({**data, "working_root": "paper/alias"}), encoding="utf-8")
    state = State.new("writing", tmp_path / "runs", project_worktree=root)
    assert not model_path_is_writable(state, imported / "main.tex")
