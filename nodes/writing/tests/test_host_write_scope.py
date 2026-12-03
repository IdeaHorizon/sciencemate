"""Writing host helpers obey the existing Core output domain, without new gates."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import zipfile

import pytest

from core.project_workspace import resolve_tool_path, working_directory
from core.review_revision import _write_once
from core.sandbox import manifest_for
from core.state import State
from nodes.writing.tools import w_common, w_deliver, w_project


def state_at(tmp_path):
    project = tmp_path / "project"
    paper = project / "paper"
    paper.mkdir(parents=True)
    root = tmp_path / "runtime"
    root.mkdir()
    return State(run_id="host-scope", node_type="writing", root=root,
                 project_worktree=project, workspace_root=paper)


def _protected(state, tmp_path, boundary):
    if boundary == "control":
        destination = state.root / "ledger"
    elif boundary == "sibling":
        destination = state.project_worktree / "experiments"
    elif boundary == "outside":
        destination = tmp_path / "outside"
    else:
        destination = state.workspace_root / "protected"
    destination.mkdir(parents=True)
    if boundary == "readonly":
        manifest_for(state, writable_roots=[state.workspace_root], readonly_roots=[destination])
    elif boundary in {"immutable", "container"}:
        role = "source_baseline_root" if boundary == "immutable" else "experiment_root"
        state.hook_state["path_roles"] = {role: str(destination)}
    return destination


def _invoke(writer, state, target, source):
    if writer == "text":
        return w_common.write_text(state, target, "changed")
    if writer == "bytes":
        return w_common.write_bytes(state, target, b"changed")
    if writer == "json":
        return w_common.write_json(state, target, {"changed": True})
    if writer == "yaml":
        return w_common.write_yaml(state, target, {"changed": True})
    if writer == "copy":
        return w_common.copy_file(state, source, target)
    if writer == "snapshot":
        return _write_once(state, target, b"changed")
    return w_common.ensure_directory(state, target)


@pytest.mark.parametrize("writer", ["text", "bytes", "json", "yaml", "copy", "snapshot", "directory"])
@pytest.mark.parametrize("boundary", ["outside", "control", "sibling", "readonly", "immutable", "container"])
def test_host_writes_cannot_follow_an_alias_outside_the_existing_domain(tmp_path, writer, boundary):
    state = state_at(tmp_path)
    protected = _protected(state, tmp_path, boundary)
    victim = protected / "victim.txt"
    victim.write_text("original")
    source = state.workspace_root / "source.txt"
    source.write_text("changed")
    alias = state.workspace_root / "redirect"
    alias.symlink_to(protected, target_is_directory=True)
    for target in (alias / "victim.txt", alias / "uncreated" / "deeper" / "output.txt"):
        with pytest.raises((RuntimeError, OSError, ValueError)):
            _invoke(writer, state, target, source)
    assert victim.read_text() == "original"
    assert not (protected / "uncreated").exists()


def test_read_navigation_does_not_create_scaffolds_through_a_symlink(tmp_path):
    state = state_at(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (state.workspace_root / "manuscript").symlink_to(outside, target_is_directory=True)
    assert w_common.manuscript_dir(state) == outside
    assert list(outside.iterdir()) == []


def test_uncreated_workspace_below_a_redirected_ancestor_is_never_created(tmp_path):
    state = state_at(tmp_path)
    paper = state.workspace_root
    paper.rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    paper.symlink_to(outside, target_is_directory=True)
    state.workspace_root = paper / "uncreated"
    assert w_common.paper_dir(state) == paper / "uncreated"
    assert w_common.manuscript_dir(state) == outside / "uncreated" / "manuscript"
    assert list(outside.iterdir()) == []
    with pytest.raises((RuntimeError, OSError, ValueError)):
        resolve_tool_path(state, "notes/output.md", write=True)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        w_common.write_json(state, paper / "uncreated" / "output.json", {})
    assert list(outside.iterdir()) == []


def test_working_directory_keeps_default_creation_for_existing_callers(tmp_path):
    state = state_at(tmp_path)
    state.workspace_root = state.workspace_root / "new-owned-work"
    assert not state.workspace_root.exists()
    assert working_directory(state, create=False) == state.workspace_root
    assert not state.workspace_root.exists()
    assert working_directory(state) == state.workspace_root
    assert state.workspace_root.is_dir()


def test_author_notes_cannot_overwrite_runtime_control_through_a_leaf_symlink(tmp_path):
    state = state_at(tmp_path)
    control = state.root / "original.json"
    control.write_text("original")
    notes = state.workspace_root / "author_notes.md"
    notes.symlink_to(control)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        asyncio.run(w_deliver._write_author_notes(state, markdown="host write"))
    assert control.read_text() == "original"


def test_source_bundle_rejects_a_protected_target_before_allocating_a_zip(tmp_path):
    state = state_at(tmp_path)
    source = state.workspace_root / "manuscript" / "main.tex"
    source.parent.mkdir()
    source.write_text(r"\documentclass{article}Real source")
    original = state.root / "original.zip"
    original.write_bytes(b"original")
    target = state.workspace_root / "manuscript-source.zip"
    target.symlink_to(original)
    manifest = {"files": [{"path": "paper/manuscript/main.tex",
                           "sha256": "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()}]}
    with pytest.raises((RuntimeError, OSError, ValueError)):
        w_deliver._source_bundle(state, manifest)
    assert original.read_bytes() == b"original" and target.is_symlink()
    assert not list(state.workspace_root.glob(".manuscript-source-*.zip"))


@pytest.mark.parametrize("boundary", ["outside", "control", "readonly"])
def test_project_import_cannot_write_a_protected_working_root(tmp_path, boundary):
    state = state_at(tmp_path)
    source = state.project_worktree / "source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("main.tex", r"\documentclass{article}Real author project")
    if boundary == "readonly":
        protected = state.workspace_root / "native-project"
        protected.mkdir()
        manifest_for(state, writable_roots=[state.workspace_root], readonly_roots=[protected])
    else:
        paper = state.workspace_root
        paper.rmdir()
        protected = (tmp_path / "outside") if boundary == "outside" else state.root / "ledger"
        protected.mkdir(exist_ok=True)
        paper.symlink_to(protected, target_is_directory=True)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "error", result
    assert not (protected / "native-project").exists()
    assert not list(protected.glob("manuscript-import-*"))
    assert not (protected / "manuscript_project.json").exists()


def test_native_import_and_state_aware_writers_keep_ordinary_author_working(tmp_path):
    state = state_at(tmp_path)
    source = state.project_worktree / "source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("tex/main.tex", r"\documentclass{article}Real source")
        archive.writestr("results/data.csv", "x,y\n1,2\n")
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "success", result
    root = w_common.manuscript_dir(state)
    assert (root / "results/data.csv").read_text() == "x,y\n1,2\n"
    assert not (root / "sections").exists()
    for writer in ["text", "bytes", "json", "yaml", "copy", "snapshot", "directory"]:
        target = root / "normal" / writer
        _invoke(writer, state, target, root / "results/data.csv")
        assert target.exists()
    result = asyncio.run(w_deliver._write_author_notes(state, markdown="Real author notes"))
    assert result["status"] == "success"


def test_project_descriptor_symlink_is_rejected_before_importing_any_files(tmp_path):
    state = state_at(tmp_path)
    source = state.project_worktree / "source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("main.tex", r"\documentclass{article}Real source")
    victim = state.root / "protected.json"
    victim.write_text("original control bytes")
    (state.workspace_root / "manuscript_project.json").symlink_to(victim)
    result = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(source)))
    assert result["status"] == "error", result
    assert victim.read_text() == "original control bytes"
    assert not (state.workspace_root / "native-project").exists()
    assert not list(state.workspace_root.glob("manuscript-import-*"))


@pytest.mark.parametrize("mode", ["scratch", "degenerate"])
def test_pure_working_directory_fallback_does_not_allocate_any_runtime_tree(tmp_path, mode):
    state = state_at(tmp_path)
    if mode == "scratch":
        state.node_type = "_orchestrator"
        expected = state.root / "scratch"
    else:
        state.workspace_root = state.root
        expected = state.root / "work"
    assert working_directory(state, create=False) == expected
    assert not expected.exists()
    assert w_common.paper_dir(state) == expected
    assert not expected.exists()
