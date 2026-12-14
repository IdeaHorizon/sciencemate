"""Exercise the real tool menu and a private, deliberately misleading host layout."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import coordinator_tools, execution_target, remote_resources, tool_registry
from core.bootstrap import bootstrap
from core.loader import load_harness
from core.state import State


def test_environment_is_reachable_without_expanding_the_default_menu():
    bootstrap()
    for node in ("analysis", "experiment", "_orchestrator"):
        tools = tool_registry.list_tools_for_node(node, load_harness(node).tools)
        schemas = [tool_registry.to_openai_schema(t) for t in tools]
        if node == "_orchestrator":
            default = coordinator_tools.mounted(schemas, (), ())
            shell = next(s["function"] for s in default if s["function"]["name"] == "run_bash")
            assert (
                "inspect_environment" in shell["description"]
                and "workspace" in shell["description"]
            )
            schemas = coordinator_tools.mounted(schemas, ["workspace"], ())
        assert "inspect_environment" in {s["function"]["name"] for s in schemas}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    bootstrap()
    tmp_path = tmp_path.resolve()
    from shared.tools.library import environment as env

    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(project),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "init",
        ],
        check=True,
    )
    state = State.new(
        "analysis", tmp_path / "run", project_id="p", session_id="s", project_worktree=project
    )
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(env, "_SYSTEM_PREFIXES", ())
    monkeypatch.setattr(env, "sys", SimpleNamespace(prefix=str(tmp_path / "empty-prefix")))
    monkeypatch.setenv("PATH", str(home / "Downloads" / "bin"))
    for key in (
        "CONDA_PREFIX",
        "VIRTUAL_ENV",
        "HF_HOME",
        "HF_HUB_CACHE",
        "UV_PYTHON_INSTALL_DIR",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    return env, state, home, project


def python_env(root, package):
    python = root / ("python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("must not execute")
    packages = root / ("Lib" if os.name == "nt" else "lib/python3.12") / "site-packages"
    (packages / f"{package}-1.2.3.dist-info").mkdir(parents=True)
    return packages


@pytest.mark.asyncio
async def test_find_alternate_installations_without_scanning_personal_files(machine, monkeypatch):
    env, state, home, project = machine
    python_env(home / "miniforge3/envs/ml", "torch")
    python_env(project / ".venv", "my_package")
    tool = project / ".venv" / ("Scripts/lmp_serial.exe" if os.name == "nt" else "bin/lmp_serial")
    tool.parent.mkdir(exist_ok=True)
    tool.write_text("exit 1")
    tool.chmod(0o755)
    python_env(home / ".local/share/uv/python/cpython-3.12", "transformers")
    (home / ".cache/huggingface/hub/models--demo--model").mkdir(parents=True)
    (home / "Downloads/bin").mkdir(parents=True)
    (home / "Documents").mkdir()
    (home / ".conda").symlink_to(home / "Documents", target_is_directory=True)
    monkeypatch.setenv("HF_HOME", str(home / "Downloads"))
    monkeypatch.setenv("VIRTUAL_ENV", str(home / "Documents"))
    monkeypatch.setenv("CONDA_PREFIX", str(home))
    touched = []
    scandir = os.scandir

    def record(path):
        if not isinstance(path, int):
            touched.append(Path(path).resolve())
        return scandir(path)

    monkeypatch.setattr(os, "scandir", record)

    async def bindings(_):
        return ("lab-id",)

    monkeypatch.setattr(remote_resources, "bound_resources", bindings)
    result = await tool_registry.execute(
        "inspect_environment",
        state,
        packages=["torch", "my-package", "transformers", "missing"],
        commands=["lmp"],
    )
    assert result["status"] == "success", result
    found = {k: v for item in result["python"] for k, v in item["packages"].items()}
    assert found == {"torch": "1.2.3", "my-package": "1.2.3", "transformers": "1.2.3"}
    assert result["commands"] == {tool.name: str(tool)}
    assert result["project"]["resource_ids"] == ["lab-id"]
    assert "logical_cpus" in result["host"]
    assert str(home / ".cache/huggingface/hub") in result["model_caches"]
    assert home not in touched and Path("/") not in touched
    for root in (home / "Documents", home / "Downloads"):
        assert not any(p.is_relative_to(root) for p in touched)


@pytest.mark.asyncio
async def test_cache_expires_on_install_refresh_and_session_change(machine, monkeypatch):
    env, state, home, project = machine
    packages = python_env(project / ".venv", "example")
    calls = []
    scandir = os.scandir

    def count(path):
        if not isinstance(path, int) and Path(path) == packages:
            calls.append(path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", count)

    async def query(**args):
        return await env.inspect_environment(state, packages=["example", "added"], **args)

    await query()
    await query()
    assert len(calls) == 1
    (packages / "added-2.0.dist-info").mkdir()
    os.utime(packages, (1700000000, 1700000000))
    assert any(item["packages"].get("added") == "2.0" for item in (await query())["python"])
    await query(refresh=True)
    state.session_id = "other"
    await query()
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_non_local_target_never_reports_host_packages(machine, monkeypatch):
    env, state, *_ = machine
    monkeypatch.setattr(execution_target, "current", lambda: execution_target.parse("wsl:Ubuntu"))
    result = await env.inspect_environment(state, packages=["torch"])
    assert result["target"] == "wsl:Ubuntu" and "python" not in result and "host" not in result


@pytest.mark.asyncio
async def test_tool_accepts_names_only(machine):
    env, state, *_ = machine
    for bad in (["../Documents"], ["/"], ["$(whoami)"], ["a"] * 33, "torch"):
        assert (await env.inspect_environment(state, commands=bad))["status"] == "error"
