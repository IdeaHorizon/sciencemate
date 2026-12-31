"""A read-only cwd does not implicitly request writes to that directory."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.project_workspace import _git, run_scratch_directory, working_directory
from core.side_effect_contract import declare_read_only
from core.state import State
from nodes.experiment.tools import ledger, run_bootstrap, safe_bash


@pytest.fixture
def scoped(tmp_path):
    project = tmp_path / "原件 project"
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "-c", "user.name=Check", "-c", "user.email=check@example.test",
         "commit", "--allow-empty", "-qm", "fixture")
    state = State.new("experiment", tmp_path / "runs", project_id="test",
                      project_worktree=project, session_id="owner")
    state.hook_state["node_inputs"] = {"experiment_spec": "Read the supplied marker."}
    work = working_directory(state)
    declare_read_only(state, said_by="dispatcher", quote="Preserve the inputs.")
    with asyncio.Runner() as runner:
        runner.run(run_bootstrap.establish(state))
        assert ledger.bootstrap_phase(state) == "ready"
        yield state, runner, project.resolve(), work.resolve()


@pytest.mark.parametrize("location", ["project", "work", "scratch"])
def test_read_only_cwd_keeps_its_identity_without_persistent_writes(scoped, location):
    state, runner, project, work = scoped
    paths = {"project": project, "work": work, "scratch": run_scratch_directory(state)}
    for name, path in paths.items():
        (path / "marker.txt").write_text(name, encoding="ascii")
    cwd = paths[location]
    result = runner.run(safe_bash._safe_run_bash(
        state, cmd="cat marker.txt", cwd=str(cwd), timeout=20))
    assert result["status"] == "success" and result["returncode"] == 0, result
    assert result["stdout_tail"].strip() == location
    assert Path(result["workdir"]).resolve() == cwd.resolve()
    actions = [row for row in ledger.open_ledger(state).records()
               if row["kind"] == "action_started" and row.get("tool") == "safe_run_bash"]
    assert len(actions) == 1
    assert actions[0]["enforced_write_roots"] == []
    assert actions[0]["observation_boundary"]["roots"] == []


def test_empty_projection_uses_a_private_temp_without_unprotecting_input(scoped):
    state, runner, _, work = scoped
    original = work / "original.txt"
    original.write_bytes(b"preserved")
    # Go directly to the common process boundary. A policy rejection before
    # launch would not demonstrate OS protection or a usable temporary area.
    command = (
        'test -n "$TMPDIR" && test ! -e "$TMPDIR/cwd-marker" && '
        'printf tmp > "$TMPDIR/cwd-marker" && '
        '! printf bad > original.txt && cat original.txt'
    )
    for _ in range(2):
        result = runner.run(safe_bash._exec_and_log(
            state, command, cwd=str(work), timeout=20))
        assert result.get("returncode") == 0, result
        assert result["stdout_tail"].strip() == "preserved"
        assert original.read_bytes() == b"preserved"
        assert not (work / "cwd-marker").exists()


def test_empty_projection_does_not_admit_a_cwd_outside_the_call(scoped, monkeypatch):
    state, runner, _, work = scoped

    async def forbidden(*args, **kwargs):
        pytest.fail("an out-of-scope cwd must be rejected before launch")

    monkeypatch.setattr(safe_bash, "spawn_and_wait", forbidden)
    result = runner.run(safe_bash._exec_and_log(
        state, "pwd", cwd=str(work), sandbox_roots=([], [])))
    assert result["status"] == "error"
    assert "outside per-call roots" in result["error"]
