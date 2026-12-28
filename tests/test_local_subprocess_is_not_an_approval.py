"""The production failure shape must run normally through the real dispatcher.

These are execution regressions, not a manuscript-quality benchmark. Neither a
mock provider nor a synthetic approval is used to make local code run.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute
from shared.lib import dangerous_commands as danger


@pytest.fixture(autouse=True)
def _no_preauthorization():
    danger.set_bypass_mode(False)
    danger.set_preauthorized_categories([])
    yield
    danger.set_bypass_mode(False)
    danger.set_preauthorized_categories([])


@pytest.mark.parametrize("call", [
    "subprocess.run([sys.executable, 'work/gen.py', 'contract'], capture_output=True, text=True)",
    "subprocess.check_output([sys.executable, 'work/gen.py', 'contract'], text=True)",
    "subprocess.Popen([sys.executable, 'work/gen.py', 'contract'])",
])
def test_local_python_child_is_not_an_authorization_request(call):
    code = "import subprocess, sys\n" + call
    assert danger.match_high_risk(code, mode="python") is None


@pytest.mark.asyncio
async def test_production_contract_generation_shape_needs_no_approval(tmp_path):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    from core.project_workspace import working_directory

    directory = working_directory(state)
    work = directory / "work"
    work.mkdir()
    (work / "gen.py").write_text(
        "import json, sys\n"
        "assert sys.argv[1] == 'contract'\n"
        "print(json.dumps({'nodes': [{'id': 'sample'}, {'id': 'sensor'}], 'edges': []}))\n"
    )
    code = (
        "import subprocess, sys, json\n"
        "from pathlib import Path\n"
        "proc = subprocess.run([sys.executable, 'work/gen.py', 'contract'], "
        "capture_output=True, text=True, check=True)\n"
        "Path('work/contract.json').write_text(proc.stdout)\n"
        "print(len(json.loads(proc.stdout)['nodes']))\n"
    )
    for source in (code, "# A comment does not request more authority\n" + code):
        result = await execute("execute_python", state, code=source, timeout=30)
        assert result["status"] == "success", result
        assert not result.get("pause_event")
        assert len(json.loads((work / "contract.json").read_text())["nodes"]) == 2
    assert not list((Path(state.root) / "approvals").glob("*.json"))


def test_explicit_destructive_operations_and_state_boundaries_are_not_removed():
    assert danger.match_high_risk("import shutil; shutil.rmtree('/data')", mode="python")
    assert danger.match_high_risk("import os; os.system('rm -rf /')", mode="python")
    assert danger.match_boundary_violation("open('artifacts/forged.json', 'w').write('{}')", mode="python")


@pytest.mark.asyncio
async def test_model_arguments_cannot_expand_the_actual_python_write_scope(tmp_path):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    outside = tmp_path / "unrelated.txt"
    outside.write_text("Original unrelated bytes")
    result = await execute("execute_python", state,
        code=f"open({str(outside)!r}, 'w').write('overwritten')", timeout=30,
        _sandbox_writable_roots=[str(tmp_path)], _sandbox_readonly_roots=[])
    assert result["status"] != "success", result
    assert result["status"] != "pause"
    assert outside.read_text() == "Original unrelated bytes"


def test_trusted_adapter_can_only_narrow_the_existing_scope(tmp_path):
    from shared.tools.library.python_exec import execution_scope
    state = State.new("postprocess", tmp_path / "runs")
    with pytest.raises(ValueError, match="cannot enlarge"):
        with execution_scope(state, writable_roots=[tmp_path]):
            pytest.fail("Expanded scope was accepted")


@pytest.mark.asyncio
async def test_dependency_probe_also_confines_python_startup_code(tmp_path):
    from core.project_workspace import working_directory

    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    outside = tmp_path / "unrelated.txt"
    outside.write_text("Original unrelated bytes")
    packages = state.root / ".harness" / "python-packages"
    metadata = packages / "run_fixture-1.2.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: run-fixture\nVersion: 1.2\n")
    marker = working_directory(state) / "probe-ran.txt"
    (packages / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        "try:\n"
        f"    Path({str(outside)!r}).write_text('overwritten')\n"
        "finally:\n"
        "    try:\n"
        f"        Path({str(marker)!r}).write_text('started')\n"
        "    finally:\n"
        "        raise SystemExit('startup hook ran during metadata inspection')\n"
    )
    result = await execute("execute_python", state, requirements=["run-fixture==1.2"], timeout=30)
    # A write denial alone could hide a startup attempt. SystemExit above would
    # still abort interpreter startup, even with both writes refused.
    assert result["status"] == "success", result
    assert result["checks"] == [{"requirement": "run-fixture==1.2", "status": "satisfied", "version": "1.2"}]
    assert not result["code_executed"] and not result["installation_attempted"]
    assert not marker.exists()
    assert outside.read_text() == "Original unrelated bytes"
