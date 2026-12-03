"""Local text is not a second authority; capability and external grants remain real."""
from __future__ import annotations

import asyncio
from pathlib import Path

from core.state import State
from nodes.experiment.tools import ledger, remote_admission, run_bootstrap, safe_bash
from nodes.experiment.tools.path_roles import collect_path_roles


def _state(tmp_path):
    state = State.new("experiment", tmp_path / "runs", project_id="local-auth", session_id="owner")
    state.hook_state["node_inputs"] = {"experiment_spec": "Operate only within the authorized local workspace."}
    asyncio.run(run_bootstrap.establish(state))
    root = Path(next(role.path for role in collect_path_roles(state) if role.role == "run_root"))
    root.mkdir(parents=True, exist_ok=True)
    return state, root


def test_local_bash_has_no_lexical_approval_after_capability_checks(tmp_path, monkeypatch):
    state, root = _state(tmp_path)
    calls = []

    async def executor(*args, **kwargs):
        calls.append((args, kwargs))
        return {"status": "success", "stdout_tail": "", "stderr_tail": "", "returncode": 0}

    monkeypatch.setattr(safe_bash, "_exec_and_log", executor)
    result = asyncio.run(safe_bash._safe_run_bash(state, "rm -rf old-results", cwd=str(root)))
    assert result["status"] == "success", result
    assert "pause_event" not in result
    assert len(calls) == 1
    assert str(root) in {str(p) for p in calls[0][1]["sandbox_roots"][0]}


def test_external_job_and_over_budget_resource_authority_remain(tmp_path):
    state, _ = _state(tmp_path)
    state.hook_state["node_inputs"]["authorization_envelope"] = {"cpus": 2, "gpus": 0}
    # Use a fresh actual authority ledger; no scheduler or physical job starts.
    remote_admission.freeze_envelope(state)
    outside = remote_admission.check_submission(state, scheduler="slurm", request={"cpus": 64, "gpus": 2})
    assert outside["decision"] == "ask_once"
    scopes = {reason["scope"] for reason in outside["reasons"]}
    assert "first_external_submission" in scopes
    assert "cpus" in scopes
    assert "gpus" in scopes
    assert not any(row["kind"] == "job_bound" for row in ledger.open_ledger(state).records())
