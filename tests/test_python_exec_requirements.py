"""Prepare the actual Python environment, without reinstall or tool migration."""

from __future__ import annotations

import os
import sys
import json

from pathlib import Path

import pytest

from core.state import State
from shared.tools.library.python_exec import (
    _execute_python,
    _install_requirements,
    prepare_python_environment,
)


def _state(tmp_path: Path) -> State:
    return State(run_id="r1", node_type="experiment", root=tmp_path / "runstate")


@pytest.mark.asyncio
async def test_requirements_are_resolved_inside_the_image_not_from_host_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host site-packages must never decide what exists in the sandbox image."""
    import shared.tools.library.python_exec as pe

    calls: list[list[str]] = []
    probes = 0

    async def _record(*args, **kwargs):
        nonlocal probes
        calls.append(list(args))
        if len(args) > 2 and "importlib.metadata" in args[2]:
            probes += 1
            return "done", 0, json.dumps({"missing": ["pytest"] if probes == 1 else [],
                "observed_distributions": [{"name": "pytest", "version": "9.1" if probes > 1 else None}],
                "interpreter": sys.executable, "python_version": "3.11"}).encode(), b""
        return "done", 0, b"OK\n", b""

    monkeypatch.setattr(pe, "spawn_and_wait", _record)

    result = await _execute_python(
        state=_state(tmp_path), code="import sys; print('OK', sys.version_info[0])",
        requirements=["pytest"], timeout=60,
    )

    assert result["status"] == "success"
    installer_calls = [c for c in calls if "install" in c]
    assert len(installer_calls) == 1
    assert installer_calls[0][:4] == [sys.executable, "-I", "-m", "pip"]  # harness venv 的解释器，不是 PATH 上碰巧的 python3
    assert "--target" in installer_calls[0]
    assert calls[-1][0:2] == [sys.executable, "-c"]
    assert probes == 2
    assert result["environment"]["status"] == "installed"
    assert result["environment"]["observed_distributions"][0]["version"] == "9.1"


@pytest.mark.asyncio
async def test_installer_uses_private_home_cache_and_separate_download_and_install_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[tuple, dict]] = []

    async def _fake(*args, **kwargs):
        seen.append((args, kwargs))
        return "done", 0, b"", b""

    monkeypatch.setattr("shared.tools.library.python_exec.spawn_and_wait", _fake)
    target = tmp_path / "runstate/.harness/python-packages"
    assert await _install_requirements(["some_pkg"], _state(tmp_path), target) is None
    assert len(seen) == 2
    download_args, download = seen[0]
    install_args, install = seen[1]
    for args, options in seen:
        assert args[:4] == (sys.executable, "-I", "-m", "pip")
        assert "--isolated" in args
        assert options["sandbox_home"] == "own"
        assert options["sandbox_private_cache"] is True
        assert options["sandbox_environment"]["PIP_CONFIG_FILE"] == os.devnull
        if sys.platform.startswith("linux"):
            assert options["sandbox_environment"]["UNIXCONFDIR"] == "/usr/lib"
        else:
            assert "UNIXCONFDIR" not in options["sandbox_environment"]
    assert download_args[4] == "download"
    assert "--only-binary=:all:" in download_args
    assert download["network_access"] is True
    assert len(download["writable_roots"]) == 1
    assert download["readonly_roots"] == []
    assert target not in download["writable_roots"]
    assert Path(download["writable_roots"][0]).parent == target.parent
    assert install_args[4] == "install"
    assert "--no-index" in install_args
    assert install["network_access"] is False
    assert install["writable_roots"] == [target]


@pytest.mark.asyncio
async def test_missing_package_resolution_preserves_already_satisfied_declared_constraints(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    seen = []
    async def _spawn(*args, **kwargs):
        index = args.index("--constraint")
        constraints = Path(args[index + 1]).read_text()
        seen.append((args, constraints))
        return "done", 0, b"", b""
    monkeypatch.setattr(pe, "spawn_and_wait", _spawn)
    failure = await _install_requirements(["pandas>=2"], _state(tmp_path), tmp_path / "runstate/deps",
                                          constraints=["numpy<2", "pandas>=2"])
    assert failure is None and len(seen) == 2
    assert all("numpy<2\n" in constraints and "pandas>=2\n" in constraints for _, constraints in seen)
    assert all(args[-1] == "pandas>=2" and "numpy<2" not in args for args, _ in seen)


@pytest.mark.asyncio
async def test_installer_failure_names_the_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v19 只给了一句"pip install 失败"，看不出缺什么、也看不出装包器坏了。"""
    async def _fake(*args, **kwargs):
        return "done", 1, b"", b"boom"

    monkeypatch.setattr("shared.tools.library.python_exec.spawn_and_wait", _fake)

    failure = await _install_requirements(
        ["pkg_a", "pkg_b"], _state(tmp_path), tmp_path / "runstate/deps")

    assert failure is not None
    assert failure["missing"] == ["pkg_a", "pkg_b"]
    assert "pkg_a" in failure["error"] and "pkg_b" in failure["error"]
    assert failure["installer_error"] == "boom"


@pytest.mark.asyncio
async def test_requirement_urls_and_pip_arguments_are_rejected_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _must_not_spawn(*args, **kwargs):
        raise AssertionError("invalid dependency reached pip")

    monkeypatch.setattr("shared.tools.library.python_exec.spawn_and_wait", _must_not_spawn)
    failure = await _install_requirements(
        ["-r /etc/passwd", "pkg @ https://example.com/pkg.whl"],
        _state(tmp_path),
        tmp_path / "runstate/deps",
    )
    assert failure and len(failure["invalid"]) == 2


@pytest.mark.asyncio
async def test_a_package_that_is_already_there_survives_a_broken_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """装不上 ≠ 没有。

    2026-09-17 实测：postprocess 的 TikZ 后端声明 pypdfium2>=4.0，包在解释器里
    装着（5.13.0、能 import），但那个 venv 没有 pip —— 「装不上」被当成「没有」，
    铸 figure 记录被拒，agent 花掉一整轮查环境最后 report_blocker。

    判据要问**代码将来会看到的那份真相**，不是装包器跑不跑得起来。
    """

    import shared.tools.library.python_exec as pe

    async def _must_not_install(*_args, **_kwargs):
        pytest.fail("An already satisfied requirement must never reach the installer")

    monkeypatch.setattr(pe, "_install_requirements", _must_not_install)

    ran: list[str] = []

    async def _spawn(*args, **kwargs):
        code = args[2] if len(args) > 2 else ""
        if "importlib.metadata" in code and "canonicalize_name" in code:
            return "done", 0, b'{"missing": [], "observed_distributions": []}\n', b""
        ran.append(code)
        return "done", 0, b"OK\n", b""

    monkeypatch.setattr(pe, "spawn_and_wait", _spawn)

    result = await _execute_python(
        state=_state(tmp_path), code="print('OK')",
        requirements=["pypdfium2>=4.0"], timeout=60,
    )
    assert result["status"] == "success", result
    assert ran, "代码本身必须真的跑过"
    async def _installer_always_fails(*_args, **_kwargs):
        return {"status": "error", "error": "No module named pip", "missing": ["nope>=1"]}
    monkeypatch.setattr(pe, "_install_requirements", _installer_always_fails)

    # 反过来：沙箱说确实缺，就得如实失败（否则这道闸等于没有）
    async def _spawn_missing(*args, **kwargs):
        code = args[2] if len(args) > 2 else ""
        if "importlib.metadata" in code and "canonicalize_name" in code:
            return "done", 0, b'{"missing": ["nope>=1"], "observed_distributions": []}\n', b""
        pytest.fail("A payload with missing dependencies must not be executed")

    monkeypatch.setattr(pe, "spawn_and_wait", _spawn_missing)
    failed = await _execute_python(
        state=_state(tmp_path), code="print('OK')",
        requirements=["nope>=1"], timeout=60,
    )
    assert failed["status"] == "error", failed
    assert failed["missing"] == ["nope>=1"], failed
    assert failed["environment"]["status"] == "unavailable"
    assert failed["code_executed"] is False


@pytest.mark.asyncio
async def test_real_run_local_dependency_is_reused_after_reopen_without_installer(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    state = State.new("postprocess", tmp_path / "runs")
    target = state.root / ".harness" / "python-packages"
    metadata = target / "harness_fixture_pkg-1.2.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: harness-fixture-pkg\nVersion: 1.2\n")
    (target / "harness_fixture_pkg.py").write_text("value = 17\n")
    async def _must_not_install(*args, **kwargs):
        pytest.fail("Recovery must probe existing packages before installing")
    monkeypatch.setattr(pe, "_install_requirements", _must_not_install)
    first = await _execute_python(state, "import harness_fixture_pkg; print(harness_fixture_pkg.value)",
                                  requirements=["harness-fixture-pkg>=1"], timeout=30)
    reopened = State.reopen("postprocess", tmp_path / "runs", state.run_id)
    second = await _execute_python(reopened, "import harness_fixture_pkg; print(harness_fixture_pkg.value)",
                                   requirements=["harness-fixture-pkg>=1"], timeout=30)
    for result in (first, second):
        assert result["status"] == "success", result
        assert result["stdout_tail"].strip() == "17"
        assert result["environment"]["observed_distributions"] == [{"name": "harness-fixture-pkg", "version": "1.2"}]
    assert first["environment"]["runtime_ref"] == second["environment"]["runtime_ref"]


@pytest.mark.asyncio
async def test_a_read_only_runtime_can_use_its_already_satisfied_dependency(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    state = State.new("_orchestrator", tmp_path / "runs")
    state.hook_state["_shell_probe_only"] = True
    async def _must_not_install(*args, **kwargs):
        pytest.fail("A satisfied declaration must not request environment write or network access")
    monkeypatch.setattr(pe, "_install_requirements", _must_not_install)
    result = await _execute_python(state, "import packaging; print(packaging.__version__)",
                                   requirements=["packaging>=0"], timeout=30)
    assert result["status"] == "success", result
    assert result["environment"]["status"] == "installed"
    assert not (state.root / ".harness" / "python-packages").exists()


@pytest.mark.asyncio
async def test_dependency_root_symlink_cannot_redirect_the_trusted_installer(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    state = State.new("postprocess", tmp_path / "runs")
    outside = tmp_path / "outside"
    outside.mkdir()
    (state.root / ".harness").symlink_to(outside, target_is_directory=True)
    async def _must_not_spawn(*args, **kwargs):
        pytest.fail("A redirected runtime dependency root must not reach any execution")
    monkeypatch.setattr(pe, "spawn_and_wait", _must_not_spawn)
    result = await prepare_python_environment(state, ["some_pkg"])
    assert result["status"] == "error" and result["reason"] == "dependency_root_unavailable"
    assert not list(outside.iterdir())


@pytest.mark.asyncio
async def test_probe_failure_is_not_missing_dependencies_or_an_install_request(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    async def _probe_failed(*args, **kwargs):
        return "done", 1, b"", b"ImportError: probe runtime is broken"
    async def _must_not_install(*args, **kwargs):
        pytest.fail("A failed observation cannot authorize a guessed installation")
    monkeypatch.setattr(pe, "spawn_and_wait", _probe_failed)
    monkeypatch.setattr(pe, "_install_requirements", _must_not_install)
    result = await prepare_python_environment(_state(tmp_path), ["some_pkg"])
    assert result["status"] == "error" and "broken" in result["probe_error"]
    assert "missing" not in result and result["environment"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_trusted_adapter_probe_and_execution_share_the_selected_binding(tmp_path, monkeypatch):
    import shared.tools.library.python_exec as pe
    state = State.new("postprocess", tmp_path / "runs")
    packages = state.root / ".harness" / "python-packages"
    packages.mkdir(parents=True)
    seen = []
    async def _probe(*args, **kwargs):
        seen.append((args, kwargs))
        return "done", 0, b'{"missing": [], "observed_distributions": [], "interpreter": "/selected/python"}', b""
    monkeypatch.setattr(pe, "spawn_and_wait", _probe)
    result = await prepare_python_environment(state, ["selected-pkg"],
                                               interpreter="selected-python", pythonpath="/selected/site-packages")
    assert result["status"] == "success" and result["interpreter"] == "selected-python"
    assert seen[0][0][0] == "selected-python"
    assert seen[0][1]["sandbox_environment"] == result["sandbox_environment"]
    assert result["sandbox_environment"]["PYTHONPATH"].startswith(str(packages))
    assert result["sandbox_environment"]["PYTHONPATH"].endswith("/selected/site-packages")
    assert result["environment"]["interpreter"] == "/selected/python"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["probe", "download", "install", "payload"])
async def test_unknown_process_cleanup_never_becomes_success_or_reinstall(tmp_path, monkeypatch, phase):
    import shared.tools.library.python_exec as pe
    calls = []
    async def _spawn(*args, **kwargs):
        current = "download" if "download" in args else "install" if "install" in args else (
            "probe" if "importlib.metadata" in args[2] else "payload")
        calls.append(current)
        if current == phase:
            return "unknown", None, b"", b"HARNESS_SUBPROCESS_CLEANUP unconfirmed"
        if current == "probe":
            return "done", 0, b'{"missing": ["some_pkg"], "observed_distributions": []}', b""
        return "done", 0, b"", b""
    monkeypatch.setattr(pe, "spawn_and_wait", _spawn)
    result = await _execute_python(_state(tmp_path), "print(42)",
                                   requirements=None if phase == "payload" else ["some_pkg"])
    assert result["status"] == "unknown" and result["outcome"] == "unknown", result
    assert result["do_not_resubmit"] and not result["safe_to_retry"]
    assert calls[-1] == phase


@pytest.mark.asyncio
async def test_offline_pip_installs_a_run_local_wheel_visible_to_user_code(tmp_path, monkeypatch):
    from zipfile import ZipFile
    from shared.tools.library import python_exec as pe

    state = State.new("analysis", tmp_path / "runs")
    original = pe.spawn_and_wait
    target = state.root / ".harness" / "python-packages"

    async def local_wheel(*args, **kwargs):
        if "download" not in args:
            assert not kwargs.get("network_access")
            return await original(*args, **kwargs)
        # Only the index response is simulated. The offline installer, metadata
        # check and payload all use the actual sandbox and selected interpreter.
        wheel = Path(kwargs["cwd"]) / "fixture_local_harness-1.0-py3-none-any.whl"
        metadata = "fixture_local_harness-1.0.dist-info"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("fixture_local_harness.py", "VALUE = 37\n")
            archive.writestr(f"{metadata}/METADATA",
                             "Metadata-Version: 2.1\nName: fixture-local-harness\nVersion: 1.0\n")
            archive.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            archive.writestr(f"{metadata}/RECORD", "\n".join(
                f"{name},," for name in [*archive.namelist(), f"{metadata}/RECORD"]))
        return "done", 0, b"", b""

    monkeypatch.setattr(pe, "spawn_and_wait", local_wheel)
    config = tmp_path / "bad-pip.conf"
    config.write_text("invalid user config", encoding="utf-8")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    result = await _execute_python(
        state, "import fixture_local_harness as f; print(f.VALUE)",
        requirements=["fixture-local-harness==1.0"], timeout=30)
    assert result["status"] == "success", result.get("installer_error") or result
    assert result["stdout_tail"].strip() == "37"
    assert (target / "fixture_local_harness.py").is_file()
    assert result["environment"]["observed_distributions"] == [
        {"name": "fixture-local-harness", "version": "1.0"}]

    # Reopening a run must recheck the environment, never invoke pip. Exercise
    # both exec and nested POSIX shells, without modifying a caller's interpreter.
    from core import job_wait, task_constraints
    from shared.tools.builtin import _run_bash

    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(tmp_path / "jobs"))
    monkeypatch.setattr(job_wait, "_POLL_BACKOFF", (0.03,))
    reopened = State.reopen("analysis", state.root.parent, state.run_id)
    reopened.hook_state["_current_tool_call_id_being_executed"] = "run"
    task_constraints.save(reopened, task_constraints.TaskConstraints(external_download=False))

    async def no_install(*args, **kwargs):
        pytest.fail("a managed job must not reinstall dependencies")
    monkeypatch.setattr(pe, "_install_requirements", no_install)
    job = await _run_bash(
        reopened,
        """python -c 'import fixture_local_harness as f; print(f.VALUE)' &&
           /usr/bin/env python3 -c 'import fixture_local_harness as f; print(f.VALUE)' &&
           exec python3 -c 'import sys; print(sys.executable)'""",
        cwd=result["workspace"], managed=True, timeout=20)
    assert job["status"] == "success", job
    assert job["stdout_tail"].splitlines() == ["37", "37", result["environment"]["interpreter"]]
    assert job["environment"]["runtime_ref"] == result["environment"]["runtime_ref"]
    assert job_wait.load(reopened)["identity"]["runtime_ref"] == result["environment"]["runtime_ref"]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,expected", [
    ("Could not find a version that satisfies the requirement pkg>=4 (from versions: 1.0, 2.0)",
     "dependency_version_mismatch"),
    ("No matching distribution found for pkg", "dependency_no_matching_distribution"),
    ("ReadTimeoutError: Read timed out.\nNo matching distribution found for pkg",
     "dependency_connection_timeout"),
    ("Failed to establish a new connection\nNo matching distribution found for pkg",
     "dependency_connection_failed"),
    ("mysterious failure", "dependency_install_failed"),
])
async def test_installer_diagnostics_prioritize_connection_evidence(tmp_path, monkeypatch, detail, expected):
    async def fail(*args, **kwargs):
        return "done", 1, b"", detail.encode()
    monkeypatch.setattr("shared.tools.library.python_exec.spawn_and_wait", fail)
    result = await _install_requirements(["pkg"], _state(tmp_path), tmp_path / "runstate/deps")
    assert result["reason"] == expected
    assert result["installer_stage"] == "download"
    assert result["installer_error"] == detail
    assert "禁止" not in result["error"]
