"""Run the real tool paths against the selected Windows capability contract."""

from types import SimpleNamespace

import pytest

from core import execution_context_facts as facts, isolation, managed_command, sandbox
from core.isolation import win32, wsl
from shared.tools.builtin import _run_bash
from shared.tools.library import python_exec
from test_deliverable_writes import _orchestrator


@pytest.fixture
def native(monkeypatch):
    backend = win32.Win32Backend()
    backend._caps = frozenset({isolation.Invariant.WRITE_BOUNDARY, isolation.Invariant.READONLY_CARVEOUT})
    monkeypatch.setattr(isolation, "select_backend", lambda: backend)
    monkeypatch.setattr(wsl.WslBackend, "_probe", lambda _: pytest.fail("started unselected WSL"))
    return backend


@pytest.mark.parametrize("distros", [None, [], ["Ubuntu"]])
def test_only_registered_choices_get_a_switch_instruction(native, monkeypatch, distros):
    monkeypatch.setattr(facts, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(wsl, "registered_distros", lambda **_: distros)
    context = facts.gather(os_text="Windows", shell="bash", python="python", gpu="", job_tcp="")
    choices = context["execution_targets"]["candidates"]
    assert choices["local"]["write_boundary"]
    assert choices["local"]["restricted_read_mechanism"] == "none"
    text = facts.render_section(context)
    assert "受限读取" in text and "fetch_resource" in text and "不要重试" in text
    assert ("输入框" in text) == bool(distros)
    assert facts.restricted_read_refusal()["recovery"] in text
    if distros:
        assert "未验证" in text and "bubblewrap" in text and "wsl:Ubuntu" in text
        assert choices["wsl:Ubuntu"]["restricted_read_mechanism"] is None
    elif distros is None:
        assert "未知" in text
    else:
        assert "未登记" in text


@pytest.mark.parametrize("operation", ["shell", "python", "job", "stage", "install"])
@pytest.mark.asyncio
async def test_no_side_effects_before_an_impossible_launch(native, monkeypatch, tmp_path, operation):
    from core import workspace_files

    state, project = _orchestrator(tmp_path)
    if operation in {"shell", "python", "job"}:
        (project / ".research").mkdir(exist_ok=True)
        (project / ".research/workspace.json").write_text('{"version":1,"workspace_id":"lab"}')

    def forbidden(*args, **kwargs):
        pytest.fail("unsupported operation reached preparation")

    monkeypatch.setattr(native, "prepare", forbidden)
    monkeypatch.setattr(workspace_files, "execute", forbidden)
    monkeypatch.setattr(sandbox, "prepare_launch", forbidden)
    monkeypatch.setattr(python_exec, "prepare_python_environment", forbidden)
    monkeypatch.setattr(python_exec, "spawn_and_wait", forbidden)
    monkeypatch.setattr(managed_command, "_bound_command", forbidden)
    if operation == "python":
        result = await python_exec._execute_python(state, code="pass", requirements=["missing"])
        assert not result["code_executed"] and not result["installation_attempted"]
    elif operation == "install":
        packages = tmp_path / "install"
        result = await python_exec._install_requirements(["missing"], state, packages)
        assert not result["installation_attempted"] and not packages.exists()
    elif operation == "stage":
        result = await _run_bash(state, "true", workspace={"inputs": ["MEMORY.md"], "outputs": ["answer"]})
        assert result["published"] == [] and not (project / "answer").exists()
    else:
        result = await _run_bash(state, "true", managed=operation == "job")
    assert result["error_code"] == "restricted_reads_unavailable"
    assert not result["payload_spawned"] and not result["safe_to_retry"]
    assert result["execution_target"] == "local" and "WSL" in result["error"]


def test_withheld_review_material_is_not_a_write_exclusion(native, tmp_path):
    source = (tmp_path / "private").resolve()
    source.write_text("independent review")
    spec = isolation.CommandSpec(argv=("python",), cwd=str(tmp_path), writable_roots=(),
                                 ephemeral=True, withheld_files=(source,))
    with pytest.raises(isolation.IsolationContractError, match="restrict file reads"):
        native.prepare(spec, state=None)


@pytest.mark.parametrize("ephemeral", [True, False])
def test_unrestricted_offline_command_still_uses_native_launcher(native, tmp_path, ephemeral):
    source = tmp_path / "source"
    source.write_text("pinned")
    spec = isolation.CommandSpec(argv=("python",), cwd=str(tmp_path), ephemeral=ephemeral,
                                 writable_roots=() if ephemeral else (tmp_path,),
                                 readonly_roots=(source,))
    launch = native.prepare(spec, state=None)
    try:
        assert str(win32._WIN32_EXEC) in launch.argv
    finally:
        launch.cleanup()


@pytest.mark.asyncio
async def test_metadata_probe_stays_available_when_installation_is_impossible(native, tmp_path, monkeypatch):
    state, _ = _orchestrator(tmp_path)

    async def missing(*args, **kwargs):
        return {"status": "success", "missing": ["sample"], "checks": [],
                "observed_distributions": [], "pip_discoverable": True}

    monkeypatch.setattr(python_exec, "_probe_python_environment", missing)
    checked = await python_exec._execute_python(state, requirements=["sample"])
    assert checked["status"] == "success" and checked["install_allowed_by_policy"]
    assert checked["missing"] == ["sample"] and not checked["installation_attempted"]
    assert checked["installation_block"]["error_code"] == "restricted_reads_unavailable"
    state.hook_state["_shell_probe_only"] = True
    denied = await python_exec._execute_python(state, requirements=["sample"])
    assert not denied["install_allowed_by_policy"] and denied["read_only_shell"]
    assert "installation_block" not in denied


def test_bound_wsl_requires_its_own_read_probe(monkeypatch, tmp_path):
    from test_execution_targets import _ready_backend

    backend = _ready_backend(monkeypatch, tmp_path)
    monkeypatch.setattr(isolation, "select_backend", lambda: backend)
    denied = facts.restricted_read_refusal()
    assert denied["execution_target"] == backend.target_spec
    assert "bubblewrap" in denied["error"] and "recovery" not in denied
    backend._report["restricted_read_mechanism"] = "bwrap"
    assert facts.restricted_read_refusal() is None
