"""Replay the bytes an experiment used, not the bytes under today's filename."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

from core import materials
from core import workspace_files as files
from core.side_effect_contract import declare_read_only
from core.tool_registry import execute
from test_deliverable_writes import _orchestrator

pytestmark = pytest.mark.asyncio


@pytest.fixture
def run(tmp_path):
    state, root = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    return state, root


async def _first_run(state, root):
    (root / "data.bin").write_bytes(b"\x00raw\xff")
    (root / "chart.bin").write_bytes(b"original")
    result = await execute("run_bash", state, cmd="cat data.bin data.bin > chart.bin",
                           workspace=dict(inputs=["data.bin"], outputs=["chart.bin"], mode="regenerate"))
    assert result["status"] == "success", result
    assert (root / "chart.bin").read_bytes() == b"\x00raw\xff" * 2
    return result["workspace_revision"]


async def test_restore_three_roles_after_user_edits_and_deletes(run):
    state, root = run
    revision = await _first_run(state, root)
    (root / "data.bin").unlink()
    (root / "chart.bin").write_bytes(b"newer")
    for role, path, expected in [
        ("inputs", "data.bin", b"\x00raw\xff"),
        ("previous", "chart.bin", b"original"),
        ("outputs", "chart.bin", b"\x00raw\xff" * 2),
    ]:
        result = await execute(
            "run_bash", state, cmd=f"cp {path} restored/{role}",
            workspace=dict(inputs=[path], outputs=[f"restored/{role}"], mode="create",
                           from_revision={"id": revision, "files": role}))
        assert result.get("publication_status") == "published", result
        assert (root / f"restored/{role}").read_bytes() == expected
    assert not (root / "data.bin").exists()
    assert (root / "chart.bin").read_bytes() == b"newer"
    log = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    published = [item for item in log if item.get("event") == "workspace_published"]
    assert published[0]["workspace_revision"] == revision
    assert published[-1]["source_revision"] == {"id": revision, "files": "outputs"}


async def test_recover_conflict_to_new_binary_path_without_rerunning_computation(run):
    state, root = run
    (root / "data.bin").write_bytes(b"initial")

    async def compute(stage, _):
        (stage / "answer").write_bytes(b"\x00\xfe\x00")
        (root / "data.bin").write_bytes(b"concurrent")
        return {"status": "success"}

    with pytest.raises(files.ProjectWorkspaceError) as error:
        await files.execute(state, dict(inputs=["data.bin"], outputs=["answer"]), compute)
    receipt = error.value.workspace_receipt
    assert receipt["publication_status"] == "conflict"
    source = dict(id=receipt["workspace_revision"], files="outputs")
    assert json.loads(Path(receipt["candidate_manifest"]).read_text())["workspace_revision"] == source["id"]
    recovered = await execute("run_bash", state, cmd="cp answer old-result",
                              workspace=dict(mode="create", from_revision=source,
                                             inputs=["answer"], outputs=["old-result"]))
    assert recovered["status"] == "success", recovered
    assert not (root / "answer").exists()
    assert (root / "old-result").read_bytes() == b"\x00\xfe\x00"
    assert (root / "data.bin").read_bytes() == b"concurrent"


@pytest.mark.parametrize("damage", ["missing", "bytes", "symlink", "manifest", "other_workspace"])
async def test_no_silent_substitution_for_unavailable_archive(run, tmp_path, damage):
    state, root = run
    revision = await _first_run(state, root)
    data = root / "data.bin"
    item = files._object(files._byte_pool(root), hashlib.sha256(data.read_bytes()).hexdigest())
    if damage == "missing":
        item.unlink()
    if damage == "bytes":
        item.chmod(0o600)
        item.write_bytes(b"changed")
    if damage == "symlink":
        item.unlink()
        item.symlink_to(data)
    if damage == "manifest":
        (files.locks_for(root) / "workspace-files/revisions" / revision).write_bytes(b"{}")
    if damage == "other_workspace":
        other = tmp_path / "other"
        other.mkdir()
        state, root = _orchestrator(other)
        (root / "data.bin").write_bytes(b"\x00raw\xff")

    async def unexpected(*args):
        pytest.fail("cannot trust the requested revision")

    with pytest.raises(files.ProjectWorkspaceError):
        await files.execute(state, dict(inputs=["data.bin"], from_revision={"id": revision}), unexpected)


async def test_replay_can_inspect_but_never_replace_current_file(run):
    state, root = run
    revision = await _first_run(state, root)
    source = {"id": revision}

    async def unexpected(*args):
        pytest.fail("invalid request reached computation")

    for request in [
        dict(inputs=["data.bin"], from_revision=source, outputs=["chart.bin"]),
        dict(inputs=["data.bin"], from_revision=source, outputs=["chart.bin"], mode="regenerate"),
        dict(inputs=["data.bin"], from_revision=source, outputs=["chart.bin"], mode="create"),
        dict(inputs=["data.bin"], from_revision={"id": "../any"}),
        dict(inputs=["no.bin"], from_revision=source),
    ]:
        with pytest.raises(files.ProjectWorkspaceError):
            await files.execute(state, request, unexpected)
    declare_read_only(state)
    (root / "data.bin").unlink()
    result = await execute("run_bash", state, cmd="wc -c < data.bin",
                           workspace=dict(inputs=["data.bin"], from_revision=source))
    assert result["status"] == "success", result
    assert result["stdout_tail"].strip() == "5"
    assert result["published"] == []


@pytest.mark.parametrize("fallback", [True, False])
async def test_snapshot_large_input_is_independent_and_deduplicated(run, monkeypatch, fallback):
    state, root = run
    name = "测量值.bin"
    table = root / name
    block = os.urandom(1024 * 1024)
    with table.open("wb") as handle:
        for _ in range(16):
            handle.write(block)
    if fallback:
        monkeypatch.setattr(materials, "clone_file_descriptor", lambda *_: False)
    counter = 0

    async def compute(stage, readonly):
        nonlocal counter
        assert readonly == [stage / name] and not table.samefile(stage / name)
        assert not (stage / name).stat().st_mode & 0o222
        counter += 1
        (stage / "summary").write_text(str((stage / name).stat().st_size))
        return {"status": "success"}

    request = dict(inputs=[name], outputs=["summary"], mode="regenerate")
    await files.execute(state, request, compute)
    pool = files._byte_pool(root)
    saved = files._object(pool, hashlib.sha256(block * 16).hexdigest())
    identity = saved.stat()
    assert not table.samefile(saved) and identity.st_nlink == 1
    await files.execute(state, request, compute)
    assert os.path.samestat(identity, saved.stat())
    assert counter == 2 and (root / "summary").read_text() == str(16 * 1024 * 1024)
    table.write_bytes(b"modified")
    assert saved.read_bytes() == block * 16


async def test_parallel_creates_agree_on_one_winner_and_recoverable_losers(run):
    state, root = run
    barrier = asyncio.Barrier(6)

    async def worker(number):
        async def generate(stage, _):
            (stage / "report").write_text(str(number))
            await barrier.wait()
            return {"status": "success"}

        try:
            return await files.execute(state, dict(mode="create", outputs=["report"]), generate)
        except files.ProjectWorkspaceError as err:
            return err.workspace_receipt

    results = await asyncio.gather(*(worker(n) for n in range(6)))
    assert [r["publication_status"] for r in results].count("published") == 1
    lost = [r for r in results if r["publication_status"] == "conflict"]
    assert len(lost) == 5
    values = {Path(r["candidates"]["report"]).read_text() for r in lost}
    assert values | {(root / "report").read_text()} == set(map(str, range(6)))
    assert len({r["workspace_revision"] for r in results}) == 6


async def test_different_run_reopens_after_committed_journal_before_owner(run, tmp_path):
    from core.state import State
    state, root = run
    peer = State.new("_orchestrator", tmp_path / "other", project_id=state.project_id, project_worktree=root)
    target = root / "chart"
    target.write_bytes(b"published")
    batch = state.root / ("candidates-" + "1" * 32)
    batch.mkdir()
    (batch / files._CANDIDATE_MANIFEST).write_text("{}")
    with files._journal(root) as control:
        files._store(control / "current.json", {
            "phase": "committed", "transaction": "f" * 32, "owner": files._owner(state),
            "batch": batch.name, "files": [{"name": "chart", "after": files._snapshot(target)}],
        })
    files.recover(peer)
    assert batch.is_dir()
    assert not peer.hook_state.get("_project_root_deliveries")
    files.recover(state)
    files.recover(state)
    assert not batch.exists() and not state.hook_state.get("_workspace_candidate_manifests")
    assert state.hook_state["_project_root_deliveries"] == {"chart": hashlib.sha256(b"published").hexdigest()}


async def test_sealed_result_rechecked_at_last_copy(run, monkeypatch):
    state, root = run
    target = root / "chart"
    target.write_text("old")
    replace = files._replace

    def corrupt(destination, source, *args):
        source.write_text("different")
        replace(destination, source, *args)

    async def compute(stage, _):
        (stage / "chart").write_text("expected")
        return {"status": "success"}

    monkeypatch.setattr(files, "_replace", corrupt)
    with pytest.raises(files.ProjectWorkspaceError, match="Sealed workspace"):
        await files.execute(state, {"outputs": ["chart"]}, compute)
    assert target.read_text() == "old"


async def test_landlock_input_cannot_be_replaced_by_an_alias_to_other_bytes(run):
    state, root = run
    (root / "table").write_text("good")

    async def compute(stage, inputs):
        readonly, grants = files.staged_input_grants(stage, inputs, "landlock")
        assert grants == readonly and not grants[0].is_relative_to(stage)
        assert (stage / "table").read_text() == "good"
        (stage / "table").unlink()
        (stage / "table").write_text("different")
        (stage / "result").write_text("wrong")
        return {"status": "success"}

    with pytest.raises(files.ProjectWorkspaceError, match="Staged input binding"):
        await files.execute(state, {"inputs": ["table"], "outputs": ["result"]}, compute)
    assert not (root / "result").exists()
    assert (root / "table").read_text() == "good"


async def test_staged_python_uses_only_own_run_packages_from_the_run_directory(run):
    state, root = run
    installed = state.root / ".harness" / "python-packages"
    installed.mkdir(parents=True, exist_ok=True)
    (installed / "sciencefixture.py").write_text("value = 42")
    result = await execute("run_bash", state,
                           cmd="python3 -c 'from sciencefixture import value; print(value)' > report",
                           workspace={"mode": "create", "outputs": ["report"]})
    assert result["status"] == "success", result
    assert result["shell_boundary"]["run_local_packages"]
    assert (root / "report").read_text().strip() == "42"


async def test_pre_upgrade_material_hardlink_is_detached_before_history_is_published(run):
    state, root = run
    table = root / "measurements"
    table.write_bytes(b"original")
    key = files._object(files._byte_pool(root), hashlib.sha256(b"original").hexdigest())
    key.parent.mkdir(parents=True)
    os.link(table, key)

    async def compute(stage, _):
        (stage / "summary").write_bytes(b"processed")
        return {"status": "success"}

    await files.execute(state, dict(inputs=["measurements"], outputs=["summary"]), compute)
    assert not table.samefile(key)
    table.write_bytes(b"user edit")
    assert key.read_bytes() == b"original"


async def test_cancel_during_final_copy_joins_writer_and_restores_original(run, monkeypatch):
    state, root = run
    target = root / "report"
    target.write_text("old")
    replace = files._replace
    published, release = threading.Event(), threading.Event()

    def slow_copy(*args):
        replace(*args)
        if not published.is_set():
            published.set()
            assert release.wait(timeout=5), "the event loop was blocked by filesystem I/O"

    async def compute(stage, _):
        (stage / "report").write_text("new")
        return {"status": "success"}

    monkeypatch.setattr(files, "_replace", slow_copy)
    task = asyncio.create_task(files.execute(state, dict(outputs=["report"]), compute))
    try:
        assert await asyncio.to_thread(published.wait, 5)
        assert target.read_text() == "new"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert target.read_text() == "old"
    assert not list(files.run_scratch_directory(state).glob("work-*"))
    assert not (files.locks_for(root) / "workspace-files/current.json").exists()
    assert len(state.hook_state["_workspace_candidate_manifests"]) == 1


async def test_export_selected_versions_verifies_without_project_or_pool(run, tmp_path):
    import shutil
    from core.workspace_snapshot import export, verify

    state, root = run
    revision = await _first_run(state, root)
    folder = tmp_path / "export"
    digest = export(root, revision, folder, inputs=["data.bin"], outputs=["chart.bin"])
    assert not (folder / "previous").exists()
    assert not (folder / "outputs/chart.bin").samefile(root / "chart.bin")
    with pytest.raises(FileExistsError):
        export(root, revision, folder, previous=["chart.bin"])
    shutil.rmtree(root)
    other = tmp_path / "received"
    shutil.copytree(folder, other)
    shutil.rmtree(folder)
    assert verify(other, digest) == 2
    assert (other / "outputs/chart.bin").read_bytes() == b"\x00raw\xff" * 2
    with pytest.raises(ValueError, match="manifest"):
        verify(other, "a" * 64)
    (other / "unexpected").touch()
    with pytest.raises(ValueError, match="Unexpected"):
        verify(other, digest)
    (other / "unexpected").unlink()
    (other / "inputs/data.bin").write_bytes(b"replacement")
    with pytest.raises(ValueError, match="missing or changed"):
        verify(other, digest)


async def test_snapshot_rejects_missing_or_redirected_entries(run, tmp_path):
    from core.workspace_snapshot import export, verify

    state, root = run
    revision = await _first_run(state, root)
    folder = tmp_path / "export"
    for name in ["../data.bin", "chart.bin", "other"]:
        with pytest.raises(files.ProjectWorkspaceError):
            export(root, revision, folder, inputs=[name])
        assert not folder.exists()
    digest = export(root, revision, folder, previous=["chart.bin"])
    assert (folder / "previous/chart.bin").read_bytes() == b"original"
    (folder / "previous/chart.bin").unlink()
    (folder / "previous/chart.bin").symlink_to(root / "chart.bin")
    with pytest.raises(ValueError, match="entry"):
        verify(folder, digest)


@pytest.mark.parametrize("legacy", [False, True])
async def test_concurrent_archivers_do_not_replace_each_others_pool_object(run, legacy):
    _, root = run
    table = root / "table"
    table.write_bytes(b"a shared input")
    version = files._snapshot(table)
    pool = files._byte_pool(root)
    target = files._object(pool, version["sha256"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if legacy:
        os.link(table, target)
    barrier = threading.Barrier(8)

    def pin():
        barrier.wait(timeout=15)
        files._pin(pool, table, version)
        return target.stat()

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as writers:
        identities = [f.result() for f in [writers.submit(pin) for _ in range(8)]]
    assert all(os.path.samestat(identity, target.stat()) and identity.st_nlink == 1
               for identity in identities)
    assert not table.samefile(target)
    assert target.read_bytes() == table.read_bytes()
