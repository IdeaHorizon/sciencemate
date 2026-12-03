"""Scientific identity preserves commitments; it does not remove work permissions.

The same actual filesystem wall applies to bounded Python and Bash. Explicit
readonly sources and runtime control remain protected, while owned results and
scientific library outputs are ordinary writable work.
"""
from __future__ import annotations
import asyncio
import json
import sys
from pathlib import Path
import pytest
from core import sandbox
from core.state import State
from nodes.experiment.tools import safe_bash
from nodes.experiment.tools.path_roles import experiment_output_dir
from nodes.experiment.tools.run_contract import _classify_experiment_scope, load_run_contract
from nodes.experiment.tools.subprocess_policy import python_sandbox_roots, bash_sandbox_roots

def _scientific_primary_state(tmp_path: Path) -> tuple[State, Path]:
    """Build the contract through the production frozen-prereg source."""
    state = State.new(
        "experiment",
        tmp_path / "runs",
        project_id="scientific-python-readonly",
    )
    prereg = state.save_artifact(
        "pre_registration",
        "scientific_python_readonly",
        "# Frozen preregistration\n",
        metadata={
            "execution_mode": "scientific",
            "run_role": "primary",
            "expected_params": {},
        },
    )
    state.mark_frozen(prereg["id"])
    state.hook_state["node_inputs"] = {
        "prereg_artifact_id": prereg["id"],
        "fixture": "scientific_python_runroot_readonly",
        "requested_work": "verify the lightweight scientific Python boundary",
    }
    classified = asyncio.run(_classify_experiment_scope(
        state,
        scope="scientific",
        reason="Execute the caller-bound primary scientific preregistration.",
    ))
    assert classified["status"] == "success", classified
    assert "run_contract" not in state.hook_state
    contract = load_run_contract(state)
    assert (contract["execution_mode"], contract["run_role"]) == (
        "scientific",
        "primary",
    )
    assert contract["prereg_artifact_id"] == prereg["id"]
    run_root = experiment_output_dir(state, "runtime", create=True).resolve()
    return state, run_root

def _evict_attempt(state: State) -> None:
    if isinstance(getattr(state, "sandbox_manifest", None), dict):
        sandbox.evict_state_attempt(state)

def _require_native_backend():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


def test_scientific_identity_uses_the_same_physical_roots_as_bash(tmp_path):
    state, work = _scientific_primary_state(tmp_path)
    writable, readonly = python_sandbox_roots(state, str(work))
    assert (writable, readonly) == bash_sandbox_roots(state, str(work))
    assert work in writable
    assert Path(state.root) in readonly
    assert Path(state.root) not in writable


@pytest.mark.parametrize('method', ['literal', 'alias', 'library'])
def test_scientific_owned_results_are_writable_in_the_real_process(tmp_path, method):
    _require_native_backend()
    state, work = _scientific_primary_state(tmp_path)
    snippets = {
        'literal': "open('result.txt', 'w').write('42')",
        'alias': "writer = open\nwriter('result.txt', 'w').write('42')",
        'library': "from pathlib import Path\nPath('result.txt').write_text('42')",
    }
    try:
        result = asyncio.run(safe_bash._safe_execute_python(state, snippets[method], cwd=str(work), timeout=30))
        assert result['status'] == 'success', result
        assert (work / 'result.txt').read_text() == '42'
    finally:
        _evict_attempt(state)


@pytest.mark.parametrize('module,code,target', [
    ('numpy', "import numpy as np; np.save('array.npy', [1,2,3])", 'array.npy'),
    ('matplotlib.pyplot', "import matplotlib.pyplot as plt; plt.plot([1,2]); plt.savefig('figure.png')", 'figure.png'),
])
def test_scientific_library_can_save_owned_output(tmp_path, module, code, target):
    pytest.importorskip(module)
    _require_native_backend()
    state, work = _scientific_primary_state(tmp_path)
    try:
        result = asyncio.run(safe_bash._safe_execute_python(state, code, cwd=str(work), timeout=30))
        assert result['status'] == 'success', result
        assert (work / target).stat().st_size > 0
    finally:
        _evict_attempt(state)


def test_prereg_identity_survives_redeclaration_without_a_permission_gate(tmp_path):
    state, work = _scientific_primary_state(tmp_path)
    redeclared = asyncio.run(_classify_experiment_scope(state, scope='operation', operation_category='other', reason='Observe identity separately from filesystem permissions.'))
    assert redeclared['status'] == 'success', redeclared
    contract = load_run_contract(state)
    assert (contract['execution_mode'], contract['run_role']) == ('scientific', 'primary')
    writable, readonly = python_sandbox_roots(state, str(work))
    assert work in writable
    assert Path(state.root) in readonly


def test_scientific_read_and_stdlib_temp_save_succeed(tmp_path):
    _require_native_backend()
    state, work = _scientific_primary_state(tmp_path)
    (work / 'input.json').write_text(json.dumps({'value':7}))
    code = "import json,tempfile\nprint(json.load(open('input.json'))['value'])\nwith tempfile.NamedTemporaryFile(delete=False) as f: f.write(b'real temp')\n"
    try:
        result = asyncio.run(safe_bash._safe_execute_python(state, code, cwd=str(work), timeout=30))
        assert result['status'] == 'success', result
        assert '7' in result['stdout_tail']
    finally:
        _evict_attempt(state)
