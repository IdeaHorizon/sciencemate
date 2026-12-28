"""A tool can report authority and observations without extrapolating to the host."""
from __future__ import annotations

import shlex
import sys

import pytest

from core import execution_context_facts, isolation, sandbox, task_constraints
from core.side_effect_contract import declare_read_only
from core.state import State
from core.tool_registry import execute
from shared.lib.cancellable_subprocess import spawn_and_wait
from test_deliverable_writes import _orchestrator


@pytest.mark.asyncio
async def test_pipeline_preserves_result_and_reports_shell_scope(tmp_path):
    state, _ = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    # A fixture for a pip diagnostic piped to a successful last process.
    cmd = "printf '%s\\n' 'pip install: Failed to establish a new connection' | tail -1"
    result = await execute("run_bash", state, cmd=cmd)
    assert result["status"] == "success" and result["returncode"] == 0, result
    assert not result.get("error") and not result.get("error_code")
    assert "execute_python" in result["network_note"]
    assert result["shell_boundary"] == execution_context_facts.shell_boundary()
    assert result["shell_boundary"]["host_network_inferred"] is False
    assert result["shell_boundary"]["network_access"] is False


@pytest.mark.parametrize("scope", ["all", "inet", "tcp", "none", "unknown"])
def test_ungranted_network_distinct_from_os_guarantee(scope):
    receipt = execution_context_facts.shell_boundary({"backend": "test", "net_scope": scope})
    assert receipt["net_scope"] == scope
    assert receipt["network_access"] is False
    assert receipt["host_network_inferred"] is False


def test_restoring_unreadable_constraints_does_not_enable_downloads(tmp_path):
    state = State.new("analysis", tmp_path / "runs")
    assert task_constraints.load(state).external_download
    (state.root / "task_constraints.json").write_text('{"external_download":')
    assert not task_constraints.load(state).external_download
    with pytest.raises(sandbox.SandboxContractError, match="prohibit"):
        sandbox.check_command_grants(state, [tmp_path], network_access=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["external_retrieval", "external_download"])
async def test_network_constraints_rechecked_at_both_launch_paths(tmp_path, limit, monkeypatch):
    state = State.new("analysis", tmp_path / "runs")
    task_constraints.save(state, task_constraints.TaskConstraints(**{limit: False}))
    monkeypatch.setattr(isolation, "select_backend", lambda: pytest.fail("backend received unapproved job"))
    kwargs = dict(state=state, writable_roots=[tmp_path], cwd=str(tmp_path), network_access=True)
    status, rc, _, err = await spawn_and_wait("true", **kwargs, timeout=5)
    assert status == "spawn_failed" and rc is None and b"prohibit" in err
    with pytest.raises(sandbox.SandboxContractError, match="prohibit"):
        sandbox.prepare_launch(["true"], detached=True, managed_command=True, **kwargs)


@pytest.mark.asyncio
async def test_adapters_cannot_lend_broader_roots_to_a_read_only_task(tmp_path):
    state, project = _orchestrator(tmp_path)
    declare_read_only(state)
    kwargs = dict(state=state, cwd=str(project), writable_roots=[project / "data"])
    assert sandbox.check_command_grants(state, sandbox.model_tool_roots(state)[0], network_access=False)
    status, rc, _, err = await spawn_and_wait("true", **kwargs, timeout=5)
    assert status == "spawn_failed" and rc is None and b"private scratch" in err
    for launch in (sandbox.prepare_launch, sandbox.prepare_attempt_command):
        with pytest.raises(sandbox.SandboxContractError, match="private scratch"):
            launch(["true"], **kwargs)


def test_oversized_landlock_rule_set_does_not_grant_parent(tmp_path, monkeypatch):
    from core.isolation import linux
    from core.isolation._native import WriteLayers

    backend = linux.LinuxBackend()
    backend._probed = backend._landlock = True
    monkeypatch.setattr(WriteLayers, "allow_list", lambda self: (self.writable, False, "budget"))
    spec = isolation.CommandSpec(argv=("true",), cwd=str(tmp_path), writable_roots=(tmp_path,))
    with pytest.raises(isolation.IsolationContractError, match="Cannot protect read-only inputs"):
        backend.prepare(spec, state=None)


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt behavior")
@pytest.mark.asyncio
async def test_staged_process_cannot_read_the_original_or_control_files(tmp_path):
    state, project = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    old = project / "score.txt"
    old.write_text("old")
    private = state.root / "private.txt"
    private.write_text("control")
    (project / "raw.txt").write_text("fresh")
    cmd = (f"if cat {shlex.quote(str(old))} || cat {shlex.quote(str(private))}; then exit 9; fi\n"
           "cat raw.txt > score.txt")
    result = await execute("run_bash", state, cmd=cmd, workspace={
        "mode": "regenerate", "inputs": ["raw.txt"], "outputs": ["score.txt"],
    })
    assert result["status"] == "success" and result["published"] == ["score.txt"], result
    assert old.read_text() == "fresh"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt behavior")
@pytest.mark.asyncio
async def test_download_can_use_its_own_staging_area_only_within_project_and_run(tmp_path):
    state, project = _orchestrator(tmp_path)
    private = state.root / "private.txt"
    private.write_text("control")
    raw = project / "raw.csv"
    raw.write_text("original")
    for parent in (project, state.root):
        stage = parent / "staging"
        stage.mkdir()
        # Exercise the acquisition profile without contacting an external host.
        status, rc, out, err = await spawn_and_wait(
            sys.executable, "-I", "-c",
            "import pathlib, sys\n"
            "for p in sys.argv[1:]:\n"
            "    try: pathlib.Path(p).read_bytes()\n"
            "    except PermissionError: continue\n"
            "    sys.exit(9)\n"
            "pathlib.Path('payload').write_text('ok')",
            str(raw), str(private), state=state, writable_roots=[stage], cwd=str(stage),
            network_access=True, timeout=10,
        )
        assert status == "done" and rc == 0, (status, rc, out, err)
        assert (stage / "payload").read_text() == "ok"


def test_mount_identity_does_not_expand_the_explicit_write_set(tmp_path):
    """Restoring a pinned workspace must not turn a host mount into a tool grant."""
    from types import SimpleNamespace

    host, volume = (tmp_path / "host").resolve(), (tmp_path / "volume").resolve()
    host.mkdir()
    volume.mkdir()
    frozen = sandbox.SandboxManifest(
        attempt_id="attempt", run_id="run", mounts=((str(host), "rw"), (str(volume), "rw")),
        resource_writes=(str(volume),),
        mount_ids=tuple((str(p), sandbox.mount_identity(p)) for p in (host, volume)),
    )
    payload = frozen.canonical_payload()
    restored = sandbox.parse_manifest(payload)
    assert restored.sha256 == frozen.sha256 and restored.resource_writes == (str(volume),)
    state = SimpleNamespace(sandbox_manifest=payload, sandbox_manifest_hash=frozen.sha256)
    assert sandbox._external_write_volumes(state) == [volume]
    volume.rename(tmp_path / "former-volume")
    volume.mkdir()
    with pytest.raises(sandbox.SandboxContractError, match="replaced"):
        sandbox.check_command_grants(state, [volume], network_access=False)
