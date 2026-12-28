"""Dependency inspection and execution share one real interpreter and install policy."""

import pytest

from core import task_constraints
from core.bootstrap import bootstrap
from core.execution_target import current
from core.state import State
from core.tool_registry import _REGISTRY, execute
from shared.tools.library import python_exec as pe


@pytest.mark.asyncio
async def test_requirements_only_inspects_actual_binding_without_payload_or_install(tmp_path, monkeypatch):
    bootstrap()
    state = State.new("analysis", tmp_path / "runs")
    assert "code" not in _REGISTRY.tools["execute_python"].parameters_schema["required"]
    assert "code" in _REGISTRY.tools["safe_execute_python"].parameters_schema["required"]
    packages = state.root / ".harness" / "python-packages"
    metadata = packages / "example_fixture-2.5.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: example-fixture\nVersion: 2.5\n")
    # A probe must read metadata without executing run-local Python startup code.
    (packages / "sitecustomize.py").write_text("raise SystemExit(1)\n")
    original = pe.spawn_and_wait
    spawns = []

    async def record(*args, **kwargs):
        spawns.append(kwargs)
        assert kwargs["writable_roots"] == []
        assert kwargs["sandbox_ephemeral"] is True
        assert kwargs["network_access"] is False
        return await original(*args, **kwargs)

    monkeypatch.setattr(pe, "spawn_and_wait", record)
    requirements = ["example_fixture>=2", "example-fixture<2", "absent-fixture-81722",
                    "irrelevant; python_version<'2'"]
    result = await execute("execute_python", state, requirements=requirements)
    assert result["status"] == "success", result
    assert len(spawns) == 1
    assert result["execution_target"] == current().spec
    assert result["environment"]["interpreter"]
    assert result["environment"]["status"] == "missing"
    assert result["missing"] == requirements[1:3]
    assert [item["status"] for item in result["checks"]] == [
        "satisfied", "version_mismatch", "missing", "not_applicable"]
    assert result["checks"][0]["version"] == "2.5"
    assert result["install_allowed_by_policy"] and not result["read_only_shell"]
    assert isinstance(result["pip_discoverable"], bool)
    assert result["installation_attempted"] is result["code_executed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["external_download", "external_retrieval", "read_only", "promise"])
async def test_denied_download_does_not_block_existing_dependencies(tmp_path, monkeypatch, limit):
    state = State.new("analysis", tmp_path / "runs")
    if limit == "read_only":
        state.hook_state["_shell_probe_only"] = True
    elif limit == "promise":
        from core.side_effect_contract import declare_read_only
        declare_read_only(state, "请只读检查")
    else:
        task_constraints.save(state, task_constraints.TaskConstraints(**{limit: False}))

    async def no_install(*args, **kwargs):
        pytest.fail("download must be blocked before invoking the installer")

    monkeypatch.setattr(pe, "_install_requirements", no_install)
    missing = ["absent-fixture-81722"]
    checked = await pe._execute_python(state, requirements=missing)
    assert checked["status"] == "success", checked
    assert checked["missing"] == missing and not checked["install_allowed_by_policy"]
    assert checked["read_only_shell"] == (limit in {"read_only", "promise"})
    denied = await pe._execute_python(state, code="print(42)", requirements=missing)
    assert denied["reason"] == "dependency_install_not_authorized", denied
    assert denied["missing"] == missing
    if limit in {"read_only", "promise"}:
        expected = "none" if limit == "read_only" else "scratch"
        assert checked["write_boundary"] == denied["write_boundary"] == expected
    assert denied["code_executed"] is denied["installation_attempted"] is False
    used = await pe._execute_python(state, code="print(42)", requirements=["packaging>=0"])
    assert used["status"] == "success" and "42" in used["stdout_tail"], used
    assert not (state.root / ".harness" / "python-packages").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"code": "import httpx"}])
async def test_extras_are_not_inferred_from_the_base_distribution(tmp_path, monkeypatch, payload):
    async def unexpected(*args, **kwargs):
        pytest.fail("unsupported extras must not start a probe, installer or payload")

    monkeypatch.setattr(pe, "spawn_and_wait", unexpected)
    result = await pe._execute_python(State.new("analysis", tmp_path), requirements=["httpx[http2]>=0.27"],
                                      **payload)
    assert result["reason"] == "unsupported_requirement_extras"
    assert result["invalid"] == ["httpx[http2]>=0.27"] and "h2" in result["error"]
    assert result["code_executed"] is result["installation_attempted"] is False


@pytest.mark.asyncio
async def test_failed_check_does_not_claim_missing(tmp_path, monkeypatch):
    async def failed(*args, **kwargs):
        return "done", 1, b"", b"probe unavailable"

    monkeypatch.setattr(pe, "spawn_and_wait", failed)
    result = await pe._execute_python(State.new("analysis", tmp_path), requirements=["torch"])
    assert result["status"] == "error" and "probe unavailable" in result["probe_error"]
    assert result["execution_target"] == current().spec
    assert "missing" not in result and not result["installation_attempted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {}, {"requirements": []}, {"requirements": ["-r requirements.txt"]},
    {"requirements": ["torch"], "code": ""},
    {"requirements": ["torch"], "code": "print(42)", "inspect_only": True},
])
async def test_ambiguous_or_invalid_input_never_spawns(tmp_path, monkeypatch, arguments):
    async def unexpected(*args, **kwargs):
        pytest.fail("invalid arguments must not reach probe, installer or user code")

    monkeypatch.setattr(pe, "spawn_and_wait", unexpected)
    result = await pe._execute_python(State.new("analysis", tmp_path), **arguments)
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_experiment_adapter_honors_task_constraints_before_install(tmp_path, monkeypatch):
    from core import sandbox
    from nodes.experiment.tools import run_bootstrap, safe_bash
    from nodes.experiment.tools.path_roles import experiment_output_dir

    state = State.new("experiment", tmp_path / "runs", session_id="offline")
    state.hook_state["node_inputs"] = {"experiment_spec": "Compute a sum", "scope": "operation"}
    await run_bootstrap.establish(state)
    task_constraints.save(state, task_constraints.TaskConstraints(external_download=False))
    work = experiment_output_dir(state, "runtime", create=True)

    async def unexpected(*args, **kwargs):
        pytest.fail("the experiment must not install or execute with a missing dependency")

    monkeypatch.setattr(pe, "_install_requirements", unexpected)
    monkeypatch.setattr(safe_bash, "_exec_and_log", unexpected)
    try:
        result = await safe_bash._safe_execute_python(
            state, "print(1+2)", cwd=str(work), requirements=["absent-fixture-81722"])
        assert result["reason"] == "dependency_install_not_authorized", result
        assert result["code_executed"] is result["payload_spawned"] is False
    finally:
        if isinstance(state.sandbox_manifest, dict):
            sandbox.evict_state_attempt(state)
