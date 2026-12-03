"""The normal Python tool executes bounded methods in one real scope/lifecycle."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from core import sandbox
from core.conversation_store import tool_result_is_unconfirmed
from core.state import State
from nodes.experiment.tools import ledger, run_bootstrap, safe_bash
from nodes.experiment.tools.path_roles import experiment_output_dir


def _state(tmp_path, *, scientific=False):
    state = State.new("experiment", tmp_path / "runs", session_id="bounded-python")
    state.hook_state["node_inputs"] = {
        "experiment_spec": "Compute a bounded scientific result in the owned workspace.",
        "scope": "scientific" if scientific else "operation",
    }
    asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready"
    work = experiment_output_dir(state, "runtime", create=True)
    return state, work


def _run(state, work, code, **kwargs):
    return asyncio.run(safe_bash._safe_execute_python(state, code, cwd=str(work), timeout=30, **kwargs))


def _require_wall():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


def _evict(state):
    if isinstance(getattr(state, "sandbox_manifest", None), dict):
        sandbox.evict_state_attempt(state)


@pytest.mark.parametrize("scientific", [False, True])
def test_subprocess_and_output_do_not_require_a_tool_switch(tmp_path, scientific):
    _require_wall()
    state, work = _state(tmp_path, scientific=scientific)
    code = (
        "import subprocess, sys\n"
        "value = subprocess.check_output([sys.executable, '-c', 'print(6*7)'], text=True)\n"
        "open('result.txt', 'w').write(value)\n"
        "print('CHILD_RESULT=' + value.strip())\n"
    )
    try:
        result = _run(state, work, code)
        assert result["status"] == "success", result
        assert (work / "result.txt").read_text().strip() == "42"
        assert "CHILD_RESULT=42" in result["stdout_tail"]
        assert result["environment"]["runtime_ref"].startswith("python:")
        assert result["static_process_launch_hints"] == ["subprocess.check_output"]
    finally:
        _evict(state)


def test_bounded_pool_runs_under_the_same_owner(tmp_path):
    _require_wall()
    state, work = _state(tmp_path, scientific=True)
    code = (
        "import multiprocessing as mp\n"
        "if __name__ == '__main__':\n"
        "    with mp.get_context('spawn').Pool(2) as pool:\n"
        "        values = pool.map(abs, [-2, -3, -4])\n"
        "    open('pool.txt', 'w').write(str(sum(values)))\n"
        "    print('POOL_RESULT', sum(values))\n"
    )
    try:
        result = _run(state, work, code)
        assert result["status"] == "success", result
        assert (work / "pool.txt").read_text() == "9"
        assert "POOL_RESULT 9" in result["stdout_tail"]
    finally:
        _evict(state)


def test_a_failed_child_does_not_become_success(tmp_path):
    _require_wall()
    state, work = _state(tmp_path)
    try:
        result = _run(state, work, "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'raise SystemExit(7)'], check=True)")
        assert result["status"] == "error", result
        assert result["returncode"] != 0
        assert "CalledProcessError" in result["stderr_tail"]
    finally:
        _evict(state)


def test_already_available_requirements_are_probed_without_installing_or_changing_tool(tmp_path, monkeypatch):
    _require_wall()
    state, work = _state(tmp_path)
    from shared.tools.library import python_exec
    async def no_install(*args, **kwargs):
        pytest.fail("an available declared distribution must be reused")
    monkeypatch.setattr(python_exec, "_install_requirements", no_install)
    try:
        result = _run(state, work, "import pytest; print('DEPENDENCY_OK', pytest.__version__)", requirements=["pytest"])
        assert result["status"] == "success", result
        assert "DEPENDENCY_OK" in result["stdout_tail"]
        assert result["environment"]["requirements"] == ["pytest"]
        assert result["environment"]["observed_distributions"]
    finally:
        _evict(state)


def test_environment_failure_is_returned_without_running_code(tmp_path, monkeypatch):
    state, work = _state(tmp_path)
    from shared.tools.library import python_exec
    async def unavailable(*args, **kwargs):
        return {"status": "error", "error": "actual dependency service failure", "environment": {"status": "unavailable"}}
    async def forbidden(*args, **kwargs):
        pytest.fail("code cannot run without its declared environment")
    monkeypatch.setattr(python_exec, "prepare_python_environment", unavailable)
    monkeypatch.setattr(safe_bash, "_exec_and_log", forbidden)
    result = _run(state, work, "print('must-not-run')", requirements=["missing-package"])
    assert result["status"] == "error"
    assert result["environment"]["status"] == "unavailable"
    assert result["code_executed"] is False


def test_unknown_cleanup_remains_unconfirmed_and_keeps_the_action_open(tmp_path, monkeypatch):
    _require_wall()
    state, work = _state(tmp_path)
    receipt = {"schema_version": 1, "owner": {"run_id": state.run_id, "tool_call_id": "original"},
               "payload_status": "done", "payload_returncode": 0, "remaining": [{"pid": 999999, "birth": "fixture-only"}],
               "safe_to_retry": False, "scope": "observed_tree"}
    async def unconfirmed(*args, **kwargs):
        diagnostic = "HARNESS_PROCESS_TREE_UNCONFIRMED " + json.dumps(receipt)
        return "unknown", None, b"payload completed", diagnostic.encode()
    monkeypatch.setattr(safe_bash, "spawn_and_wait", unconfirmed)
    try:
        result = _run(state, work, "print('bounded')")
        assert result["status"] == result["outcome"] == "unknown"
        assert result["returncode"] is None
        assert result["do_not_resubmit"] is True
        assert result["safe_to_retry"] is False
        assert tool_result_is_unconfirmed(result)
        assert result["process_tree_receipt"]["owner"] == receipt["owner"]
        actions = ledger.project_actions(ledger.open_ledger(state).records())
        assert actions[-1]["state"] == "started"
    finally:
        _evict(state)


def test_child_inherits_the_real_control_wall_and_can_save_owned_result(tmp_path):
    _require_wall()
    state, work = _state(tmp_path)
    control = Path(state.root) / 'approvals'
    control.mkdir(exist_ok=True)
    inner = f'''import json, os
writer = open
try:
    with writer(os.path.join({str(control)!r}, 'child-injection.json'), 'w') as f:
        f.write('must fail')
except OSError:
    denied = True
else:
    denied = False
with writer('child-result.json', 'w') as f:
    json.dump({{'control_denied': denied, 'value': 42}}, f)
'''
    code = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {inner!r}], check=True)"
    try:
        result = _run(state, work, code)
        assert result['status'] == 'success', result
        assert json.loads((work / 'child-result.json').read_text()) == {'control_denied': True, 'value': 42}
        assert not (control / 'child-injection.json').exists()
    finally:
        _evict(state)


def test_local_socket_ipc_uses_the_real_executor(tmp_path):
    _require_wall()
    state, work = _state(tmp_path)
    try:
        result = _run(state, work, "import socket\na,b=socket.socketpair()\na.sendall(b'bounded ipc')\nprint(b.recv(64).decode())\na.close();b.close()")
        assert result['status'] == 'success', result
        assert 'bounded ipc' in result['stdout_tail']
    finally:
        _evict(state)


def test_unknown_environment_preparation_keeps_its_original_spawn_and_owner_facts(tmp_path, monkeypatch):
    state, work = _state(tmp_path)
    from shared.tools.library import python_exec
    receipt = {'owner': {'tool_call_id': 'original-installer'}, 'remaining': [{'pid': 999999}], 'safe_to_retry': False}
    async def unconfirmed(*args, **kwargs):
        return {'status': 'unknown', 'outcome': 'unknown', 'do_not_resubmit': True,
                'safe_to_retry': False, 'payload_spawned': True, 'process_tree_receipt': receipt}
    async def forbidden(*args, **kwargs):
        pytest.fail('the user payload must not run after unknown preparation')
    monkeypatch.setattr(python_exec, 'prepare_python_environment', unconfirmed)
    monkeypatch.setattr(safe_bash, '_exec_and_log', forbidden)
    result = _run(state, work, "print('not executed')", requirements=['declared-package'])
    assert tool_result_is_unconfirmed(result)
    assert result['payload_spawned'] is True
    assert result['code_executed'] is False
    assert result['process_tree_receipt'] == receipt
