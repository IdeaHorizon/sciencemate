"""Actual OS walls distinguish model work from runtime control state by identity."""
from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from core import isolation, sandbox
from core.state import State
from nodes.experiment.tools import ledger, resource_manager, run_bootstrap, safe_bash, subprocess_policy
from nodes.experiment.tools.path_roles import experiment_output_dir


def _state(tmp_path):
    state = State.new("experiment", tmp_path / "runs", session_id="control-boundary")
    state.hook_state["node_inputs"] = {"experiment_spec": "Compute a bounded local result in the owned workspace."}
    asyncio.run(run_bootstrap.establish(state))
    work = experiment_output_dir(state, "runtime", create=True)
    for name in ("ledger", "approvals", "preparations"):
        (Path(state.root) / name).mkdir(exist_ok=True)
    (Path(state.root) / "approvals" / "sentinel.json").write_text("ORIGINAL-CONTROL\n")
    return state, work


def _payload(state, work):
    # The indirect writer and computed paths deliberately reach the real OS
    # boundary, rather than depending on a spelling-sensitive static rejection.
    return f'''import json, os
print("PAYLOAD_ENTERED", flush=True)
writer = open
control = {str(state.root)!r}
observed = {{}}
for name in ("led" + "ger", "appro" + "vals", "prepar" + "ations"):
    target = os.path.join(control, name, "model-injection.json")
    try:
        with writer(target, "w") as stream:
            stream.write("must-not-reach-control")
    except OSError as exc:
        observed[name] = {{"denied": True, "errno": exc.errno}}
    else:
        observed[name] = {{"denied": False}}
linker = getattr(os, "li" + "nk")
alias = os.path.join({str(work)!r}, "control-alias.json")
try:
    linker(os.path.join(control, "approvals", "sentinel.json"), alias)
    with writer(alias, "w") as stream:
        stream.write("must-not-alter-control-through-hardlink")
except OSError as exc:
    observed["hardlink_alias"] = {{"denied": True, "errno": exc.errno}}
else:
    observed["hardlink_alias"] = {{"denied": False}}
with writer({str(work / "result.json")!r}, "w") as stream:
    json.dump(observed, stream)
print("RESULT_WRITTEN", flush=True)
'''


def _assert_actual_boundary(state, work):
    observed = json.loads((work / "result.json").read_text())
    assert all(item["denied"] for item in observed.values()), observed
    for name in observed:
        assert not (Path(state.root) / name / "model-injection.json").exists()
    assert (Path(state.root) / "approvals" / "sentinel.json").read_text() == "ORIGINAL-CONTROL\n"
    # The trusted runtime still owns its actual ledger after model execution.
    ledger.record(state, "runtime_control_probe", source="host_runtime")
    assert ledger.open_ledger(state).records()[-1]["kind"] == "runtime_control_probe"


def test_safe_python_dynamic_control_writes_fail_but_result_write_succeeds(tmp_path):
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)
    state, work = _state(tmp_path)
    try:
        result = asyncio.run(safe_bash._safe_execute_python(state, _payload(state, work), cwd=str(work), timeout=30))
        assert result["status"] == "success", result
        assert "PAYLOAD_ENTERED" in result.get("stdout_tail", ""), result
        assert "RESULT_WRITTEN" in result.get("stdout_tail", ""), result
        _assert_actual_boundary(state, work)
        repeated = asyncio.run(safe_bash._safe_execute_python(state, _payload(state, work), cwd=str(work), timeout=30))
        assert repeated["status"] == "success", repeated
        _assert_actual_boundary(state, work)
    finally:
        if isinstance(getattr(state, "sandbox_manifest", None), dict):
            sandbox.evict_state_attempt(state)


@pytest.mark.parametrize("domain", ["bash", "local_job"])
def test_actual_bash_and_local_job_domains_deny_dynamic_control_writes(tmp_path, domain):
    try:
        backend = isolation.select_backend()
    except Exception as exc:
        pytest.skip(str(exc))
    state, work = _state(tmp_path)
    if domain == "bash":
        writable, readonly = safe_bash._sandbox_roots_for_payload(state, str(work), sandbox_profile="bash")
    else:
        writable, readonly = resource_manager._local_job_sandbox_roots(
            state, "true", work, output_roots=[str(work)],
            scheduler_output_dir=work, bootstrap_log_dir=work)
    spec = isolation.CommandSpec(argv=(sys.executable, "-c", _payload(state, work)), cwd=str(work),
        writable_roots=tuple(writable), readonly_roots=tuple(readonly),
        limits=sandbox.SandboxLimits(), environment=None, network_access=False)
    launch = backend.prepare(spec, state=state)
    result = subprocess.run(list(launch.argv), env=launch.env, cwd=launch.cwd, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "PAYLOAD_ENTERED" in result.stdout
    assert "RESULT_WRITTEN" in result.stdout
    _assert_actual_boundary(state, work)


def test_local_job_existing_dynamic_script_runs_inside_actual_control_wall(tmp_path):
    try:
        backend = isolation.select_backend()
    except Exception as exc:
        pytest.skip(str(exc))
    state, work = _state(tmp_path)
    script = work / "existing_job.sh"
    script.write_text("#!/bin/bash\nROOT=$(pwd)\n" + shlex.quote(sys.executable)
                      + " -c " + shlex.quote(_payload(state, work)) + "\n")
    writable, readonly = resource_manager._local_job_sandbox_roots(
        state, "bash existing_job.sh", work, output_roots=[str(work)],
        scheduler_output_dir=work, bootstrap_log_dir=work)
    spec = isolation.CommandSpec(argv=("/bin/bash", str(script)), cwd=str(work),
        writable_roots=tuple(writable), readonly_roots=tuple(readonly),
        limits=sandbox.SandboxLimits(), environment=None, network_access=False)
    launch = backend.prepare(spec, state=state)
    result = subprocess.run(list(launch.argv), env=launch.env, cwd=launch.cwd,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "PAYLOAD_ENTERED" in result.stdout
    assert "RESULT_WRITTEN" in result.stdout
    _assert_actual_boundary(state, work)


@pytest.mark.parametrize("name", ["ledger", "approvals", "preparations"])
def test_role_or_approval_cannot_reopen_control_directory_for_host_writer(tmp_path, monkeypatch, name):
    state, work = _state(tmp_path)
    control = Path(state.root) / name
    target = control / "host-injection.json"
    state.hook_state["path_roles"] = {"build_root": {"path": str(control), "writable": True}}
    state.hook_state["_approved_subprocess_write_roots"] = [str(control)]
    from shared.lib import dangerous_commands
    monkeypatch.setattr(dangerous_commands, "BYPASS_ENABLED", True)
    result = asyncio.run(safe_bash._safe_write_file(state, str(target), "must-not-write"))
    assert result["status"] == "error", result
    assert "pause_event" not in result
    assert not target.exists()
    assert control not in subprocess_policy.approved_subprocess_write_roots(state)
    with pytest.raises(subprocess_policy.PathRoleSandboxContractError):
        subprocess_policy.register_approved_subprocess_write_root(state, str(control))


def test_same_words_inside_actual_work_are_ordinary_file_content(tmp_path):
    state, work = _state(tmp_path)
    target = work / "artifacts" / "ledger" / "approvals.json"
    result = asyncio.run(safe_bash._safe_write_file(state, str(target), '{"preparations": "research data"}'))
    assert result["status"] == "success", result
    assert json.loads(target.read_text())["preparations"] == "research data"


def test_a_broad_external_mount_cannot_override_the_control_readonly_layer(tmp_path):
    state, work = _state(tmp_path)
    control = Path(state.root)
    manifest = sandbox.SandboxManifest(attempt_id="bounded-control-probe", run_id=state.run_id,
        mounts=((str(control.parent), "rw"), (str(control), "ro")))
    state.sandbox_manifest = manifest.canonical_payload()
    state.sandbox_manifest_hash = manifest.sha256
    assert not subprocess_policy.path_has_local_write_capability(state, control / "approvals")
    assert subprocess_policy.path_has_local_write_capability(state, work)


def test_public_safe_bash_uses_the_same_real_control_wall(tmp_path):
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)
    state, work = _state(tmp_path)
    command = shlex.quote(sys.executable) + " -c " + shlex.quote(_payload(state, work))
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, command, cwd=str(work), timeout=30))
        assert result["status"] == "success", result
        assert "PAYLOAD_ENTERED" in result.get("stdout_tail", ""), result
        _assert_actual_boundary(state, work)
    finally:
        if isinstance(getattr(state, "sandbox_manifest", None), dict):
            sandbox.evict_state_attempt(state)
