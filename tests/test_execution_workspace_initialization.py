"""Execution prepares existing authority; navigation never materializes a workspace."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shlex
import sys

import pytest

from core import sandbox
from core.project_workspace import (prepare_execution_directory, resolve_tool_path,
                                    tool_relpath, working_directory)
from core.state import State
from nodes.experiment.tools import safe_bash
from nodes.experiment.tools.path_roles import experiment_output_dir


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "framework-home"))
    return State.new("experiment", tmp_path / "runs")


def test_navigation_does_not_create_the_uninitialized_work_directory(state):
    work = working_directory(state, create=False)
    assert not work.exists()
    assert tool_relpath(state, work / "result.txt") == "result.txt"
    assert resolve_tool_path(state, "result.txt") == work / "result.txt"
    assert working_directory(state, create=False) == work
    assert not work.exists()


def test_execution_prepares_only_the_requested_owned_directory(state):
    work = working_directory(state, create=False)
    target = work / "runtime"
    assert not target.exists()
    assert prepare_execution_directory(state, target) == target
    assert target.is_dir()
    assert not (state.root / "unrelated").exists()


@pytest.mark.parametrize("kind", ["outside", "control", "readonly", "immutable", "container"])
def test_prepare_checks_authority_before_creating_any_target_parent(state, tmp_path, kind):
    work = working_directory(state, create=False)
    base = work / "protected"
    if kind == "outside":
        base = tmp_path / "foreign"
    elif kind == "control":
        base = state.root / "ledger" / "not-owned-work"
    else:
        role = "source_baseline_root" if kind == "immutable" else "run_root"
        state.hook_state["path_roles"] = {role: {
            "path": str(base), "writable": kind != "readonly",
            "container_only": kind == "container"}}
    with pytest.raises((RuntimeError, ValueError, OSError)):
        prepare_execution_directory(state, base / "new" / "child")
    assert not base.exists()


def test_prepare_rejects_a_redirected_owned_ancestor_without_touching_the_target(state, tmp_path):
    work = working_directory(state, create=False)
    outside = tmp_path / "foreign"
    outside.mkdir()
    work.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises((RuntimeError, ValueError, OSError)):
        prepare_execution_directory(state, work / "new")
    assert list(outside.iterdir()) == []


def test_prepare_preserves_an_existing_explicit_Core_resource_grant(state, tmp_path):
    external = tmp_path / "approved-resource"
    external.mkdir()
    manifest = sandbox.SandboxManifest(
        attempt_id="already-approved", run_id=state.run_id,
        mounts=((str(external.resolve()), "rw"),), backend="darwin")
    manifest.validate()
    state.sandbox_manifest = manifest.canonical_payload()
    state.sandbox_manifest_hash = manifest.sha256
    assert prepare_execution_directory(state, external / "new") == external / "new"
    assert (external / "new").is_dir()
    with pytest.raises((RuntimeError, ValueError, OSError)):
        prepare_execution_directory(state, tmp_path / "unapproved-resource" / "new")
    assert not (tmp_path / "unapproved-resource").exists()
    assert state.sandbox_manifest_hash == manifest.sha256


requires_boundary = pytest.mark.skipif(not sandbox.availability()[0], reason="native write boundary unavailable")


@requires_boundary
def test_real_first_execution_initializes_its_owned_cwd_and_returns_payload_output(state):
    work = working_directory(state, create=False)
    assert not work.exists()
    result = asyncio.run(safe_bash._exec_and_log(state, "printf first > result.txt; printf payload-ran", timeout=20))
    assert result["status"] == "success", result
    assert (experiment_output_dir(state, "runtime", create=False) / "result.txt").read_text() == "first"
    assert "payload-ran" in result.get("stdout_tail", "")
    assert work.is_dir()


@requires_boundary
def test_real_prepared_execution_keeps_control_external_and_explicit_readonly_paths_unwritable(state, tmp_path):
    base = working_directory(state, create=False)
    work = prepare_execution_directory(state, experiment_output_dir(state, "runtime", create=False))
    readonly = base / "source"
    readonly.mkdir()
    protected = readonly / "original.txt"
    protected.write_text("original")
    state.hook_state["path_roles"] = {
        "run_root": {"path": str(work), "writable": True},
        "source_baseline_root": {"path": str(readonly), "writable": False}}
    control = state.root / "ledger" / "control.txt"
    outside = tmp_path / "foreign.txt"
    program = "\n".join([
        "from pathlib import Path", "import json", "facts = {}",
        "for label, value in " + repr([("readonly", str(protected)), ("control", str(control)), ("outside", str(outside))]) + ":",
        "    try:", "        Path(value).write_text('tampered')", "        facts[label] = 'written'",
        "    except OSError:", "        facts[label] = 'denied'",
        "Path('result.txt').write_text('normal result')", "print(json.dumps(facts))"])
    result = asyncio.run(safe_bash._exec_and_log(
        state, shlex.join([sys.executable, "-c", program]), timeout=20, cwd=str(work)))
    assert result["status"] == "success", result
    assert json.loads(result["stdout_tail"].strip()) == {"readonly": "denied", "control": "denied", "outside": "denied"}
    assert (work / "result.txt").read_text() == "normal result"
    assert protected.read_text() == "original"
    assert not control.exists() and not outside.exists()
