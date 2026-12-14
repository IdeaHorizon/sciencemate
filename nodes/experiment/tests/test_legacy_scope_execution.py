"""Legacy runs still enforce execution permissions when resumed."""
import asyncio

from nodes.experiment.tools import safe_bash


def test_legacy_scope_controls_execution_and_read_only_diagnostics(tmp_path, monkeypatch):
    from nodes.experiment.tests.test_route_shadow_wiring import _state

    executed = []

    async def fake_exec(*_args, **_kwargs):
        executed.append(_args)
        return {
            "status": "success",
            "returncode": 0,
            "stdout_tail": "",
            "stderr_tail": "",
        }

    monkeypatch.setattr(safe_bash, "_exec_and_log", fake_exec)

    classified = _state(tmp_path / "classified")
    runtime = classified.root / "outputs" / "experiment" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    write = asyncio.run(
        safe_bash._safe_run_bash(
            classified,
            "echo x > out.txt",
            cwd=str(runtime),
        )
    )
    assert write["status"] == "success", write
    python_write = asyncio.run(
        safe_bash._safe_execute_python(
            classified,
            "open('out.txt','w').write('x')",
            cwd=str(runtime),
        )
    )
    assert python_write["status"] == "success", python_write

    unclassified = _state(tmp_path / "unclassified", bind_scope=False)
    before = len(executed)
    python_read = asyncio.run(
        safe_bash._safe_execute_python(unclassified, "print('diag')")
    )
    assert python_read["reason"] == "experiment_scope_classification_required"
    assert len(executed) == before
    bash_read = asyncio.run(safe_bash._safe_run_bash(unclassified, "ls"))
    assert bash_read["status"] == "success", bash_read
