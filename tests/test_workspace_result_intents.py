"""Declared outputs must represent this computation, even during concurrent edits."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from core import workspace_files as files
from core import cancellation
from core.state import State
from core.side_effect_contract import declare_read_only
from core.tool_registry import execute
from shared.tools import builtin
from test_deliverable_writes import _orchestrator

pytestmark = pytest.mark.asyncio


@pytest.fixture
def run(tmp_path):
    state, root = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    return state, root


async def test_only_changed_edits_are_delivered_and_recovered(run):
    state, root = run
    (root / "old.txt").write_text("untouched")
    result = await execute("run_bash", state, cmd="test -f old.txt && printf fresh > new.txt",
                           workspace={"outputs": ["old.txt", "new.txt"]})
    assert result["status"] == "success", result
    assert result["mode"] == "edit"
    assert result["published"] == ["new.txt"]
    assert result["unchanged"] == ["old.txt"]
    assert (root / "new.txt").read_text() == "fresh"
    state.hook_state.pop("_project_root_deliveries")
    files.recover(state)
    assert set(state.hook_state["_project_root_deliveries"]) == {"new.txt"}
    result = await execute("run_bash", state, cmd="true", workspace={"outputs": ["old.txt"]})
    assert result["publication_status"] == "unchanged"
    assert result["published"] == [] and result["unchanged"] == ["old.txt"]
    assert not list(state.root.glob("candidates-*"))


async def test_create_publishes_a_named_new_result_from_declared_input(run):
    state, root = run
    (root / "input.csv").write_text("42")
    request = {"mode": "create", "inputs": ["input.csv"], "outputs": ["out/result.csv"]}
    result = await execute("run_bash", state, cmd="cp input.csv out/result.csv", workspace=request)
    assert result["publication_status"] == "published", result
    assert result["published"] == ["out/result.csv"]
    assert (root / "out/result.csv").read_text() == "42"
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    receipt, = [item for item in events if item.get("event") == "workspace_published"]
    assert receipt["inputs"]["input.csv"] == receipt["outputs"]["out/result.csv"]
    assert not list(state.root.glob("candidates-*"))


async def test_fresh_regeneration_must_produce_output_but_can_replicate_bytes(run):
    state, root = run
    (root / "score.csv").write_text("0.90")
    request = {"mode": "regenerate", "outputs": ["score.csv"]}
    result = await execute("run_bash", state, cmd="true", workspace=request)
    assert result["status"] == "error" and result["published"] == []
    assert result["publication_status"] == "failed", result
    assert (root / "score.csv").read_text() == "0.90"
    result = await execute("run_bash", state, cmd="test ! -e score.csv && printf 0.90 > score.csv",
                           workspace=request)
    assert result["status"] == "success", result
    assert result["published"] == ["score.csv"] and not result["unchanged"]


async def test_invalid_intent_and_read_only_never_run_a_command(run):
    state, root = run
    (root / "score.csv").write_text("old")

    async def unexpected(*args):
        pytest.fail("invalid output request was executed")

    for request in ({"mode": "create"}, {"mode": "invent"},
                    {"mode": "regenerate", "inputs": ["score.csv"]},
                    {"mode": "regenerate", "inputs": ["Score.csv"]}):
        with pytest.raises(files.ProjectWorkspaceError):
            await files.execute(state, {**request, "outputs": ["score.csv"]}, unexpected)
    declare_read_only(state, "Please only inspect")
    with pytest.raises(files.ProjectWorkspaceError, match="Read-only"):
        await files.execute(state, {"outputs": ["new.csv"]}, unexpected)
    assert (root / "score.csv").read_text() == "old"


async def test_concurrent_changes_keep_private_readable_candidates_and_report_each_role(run, monkeypatch):
    state, root = run
    (root / "input.csv").write_text("original")

    async def concurrent(state, cmd, timeout, cwd, profile, stage, readonly):
        assert readonly == [stage / "input.csv"]
        (stage / "out/score.csv").write_text("computed")
        (stage / "discarded").write_text("scratch")
        (root / "input.csv").write_text("new data")
        (root / "out").mkdir()
        (root / "out/score.csv").write_text("human result")
        return {"status": "success", "returncode": 0}

    monkeypatch.setattr(builtin, "_bash_process", concurrent)
    result = await execute("run_bash", state, cmd="compute", workspace={
        "mode": "create", "inputs": ["input.csv"], "outputs": ["out/score.csv"]})
    assert result["status"] == "error" and result["publication_status"] == "conflict", result
    assert result["published"] == [] and result["returncode"] == 0
    assert result["changed_inputs"] == ["input.csv"]
    assert result["changed_outputs"] == ["out/score.csv"]
    assert (root / "out/score.csv").read_text() == "human result"
    assert not state.hook_state.get("_project_root_deliveries")
    path = Path(result["candidates"]["out/score.csv"])
    manifest = json.loads(Path(result["candidate_manifest"]).read_text())
    assert manifest["mode"] == "create"
    assert manifest["inputs"]["input.csv"]["sha256"] == hashlib.sha256(b"original").hexdigest()
    assert manifest["outputs"]["out/score.csv"]["path"] == str(path)
    assert path.is_relative_to(state.root.resolve())
    assert not path.is_relative_to(files.run_scratch_directory(state).resolve())
    assert not list(state.root.rglob("discarded"))
    assert "computed" in (await execute("read_file", state, path=str(path)))["content"]


async def test_failed_publication_retains_all_computed_files_after_rollback(run, monkeypatch):
    state, root = run
    (root / "a").write_bytes(b"old")

    async def compute(stage, readonly):
        (stage / "a").write_bytes(b"updated")
        (stage / "b").write_bytes(b"new")
        return {"status": "success"}

    replace = files._replace

    def fail_second(target, *args):
        if target.name == "b":
            raise OSError("disk full")
        replace(target, *args)

    monkeypatch.setattr(files, "_replace", fail_second)
    with pytest.raises(OSError, match="disk full") as error:
        await files.execute(state, {"outputs": ["a", "b"]}, compute)
    receipt = error.value.workspace_receipt
    assert receipt["publication_status"] == "failed"
    assert not receipt["changed_inputs"] and not receipt["changed_outputs"]
    assert {key: Path(path).read_bytes() for key, path in receipt["candidates"].items()} == {
        "a": b"updated", "b": b"new"}
    assert (root / "a").read_bytes() == b"old" and not (root / "b").exists()


async def test_retention_excludes_missing_and_linked_outputs(run):
    state, root = run

    async def incomplete(stage, readonly):
        (stage / "temp").write_text("unrelated")
        os.link(stage / "temp", stage / "linked")
        (stage / "valid").write_text("useful")
        return {"status": "success"}

    with pytest.raises(files.ProjectWorkspaceError) as error:
        await files.execute(state, {"outputs": ["missing", "linked", "valid"]}, incomplete)
    saved = error.value.workspace_receipt["candidates"]
    assert list(saved) == ["valid"]
    assert Path(saved["valid"]).read_text() == "useful"
    assert not (root / "valid").exists()


async def test_create_does_not_undo_a_competing_writer_of_identical_bytes(run, monkeypatch):
    state, root = run

    async def generate(stage, readonly):
        (stage / "score.csv").write_bytes(b"42")
        return {"status": "success"}

    replace = files._replace

    def race(target, source, *args):
        # The other writer wins after the journal was prepared, before our link.
        target.write_bytes(source.read_bytes())
        replace(target, source, *args)

    monkeypatch.setattr(files, "_replace", race)
    with pytest.raises(files.ProjectWorkspaceError) as error:
        await files.execute(state, {"mode": "create", "outputs": ["score.csv"]}, generate)
    assert (root / "score.csv").read_bytes() == b"42"
    assert error.value.workspace_receipt["changed_outputs"] == ["score.csv"]
    assert not state.hook_state.get("_project_root_deliveries")


async def test_input_changed_during_publication_rolls_back_new_results(run, monkeypatch):
    state, root = run
    (root / "input.csv").write_text("old")

    async def generate(stage, readonly):
        (stage / "output.csv").write_text((stage / "input.csv").read_text())
        return {"status": "success"}

    replace = files._replace

    def change_input(*args):
        replace(*args)
        (root / "input.csv").write_text("changed while publishing")

    monkeypatch.setattr(files, "_replace", change_input)
    request = {"mode": "create", "inputs": ["input.csv"], "outputs": ["output.csv"]}
    with pytest.raises(files.ProjectWorkspaceError, match="conflict") as error:
        await files.execute(state, request, generate)
    receipt = error.value.workspace_receipt
    assert receipt["changed_inputs"] == ["input.csv"] and receipt["changed_outputs"] == []
    assert Path(receipt["candidates"]["output.csv"]).read_text() == "old"
    assert not (root / "output.csv").exists()


@pytest.mark.parametrize("mode", ["edit", "regenerate"])
async def test_read_only_original_cannot_be_replaced_by_a_writable_directory(run, mode):
    state, root = run
    original = root / "source.csv"
    original.write_bytes(b"locked")
    original.chmod(0o444)

    async def unexpected(*args):
        pytest.fail("read-only target should be rejected before computation")

    try:
        with pytest.raises(files.ProjectWorkspaceError, match="read-only"):
            await files.execute(state, {"mode": mode, "outputs": ["source.csv"]}, unexpected)
        assert original.read_bytes() == b"locked"
    finally:
        original.chmod(0o644)


async def test_cancel_during_publication_recovers_both_results_without_replaying(run, monkeypatch):
    state, root = run
    (root / "table.csv").write_bytes(b"input")
    (root / "plot.svg").write_bytes(b"old plot")

    async def generate(stage, readonly):
        (stage / "plot.svg").write_bytes(b"new plot")
        (stage / "out/stats.csv").write_bytes(b"statistics")
        return {"status": "success"}

    def interrupt_after_first_file(where):
        if where == "workspace.publish" and (root / "plot.svg").read_bytes() == b"new plot":
            raise cancellation.RunCancelled(where)

    monkeypatch.setattr(cancellation, "check", interrupt_after_first_file)
    request = {"mode": "regenerate", "inputs": ["table.csv"], "outputs": ["plot.svg", "out/stats.csv"]}
    with pytest.raises(cancellation.RunCancelled):
        await files.execute(state, request, generate)
    assert (root / "plot.svg").read_bytes() == b"old plot"
    assert not (root / "out").exists()
    assert not state.hook_state.get("_project_root_deliveries")

    reopened = State.reopen(state.node_type, state.root.parent, state.run_id,
                            project_id=state.project_id, project_worktree=root)
    files.recover(reopened)
    files.recover(reopened)
    [manifest] = reopened.hook_state["_workspace_candidate_manifests"]
    found = await execute("read_file", reopened, path=manifest)
    assert found["status"] == "success", found
    assert "out/stats.csv" in found["content"]
    data = json.loads(Path(manifest).read_text())
    assert data["mode"] == "regenerate"
    assert data["inputs"]["table.csv"]["sha256"] == hashlib.sha256(b"input").hexdigest()
    outputs = data["outputs"]
    assert outputs["plot.svg"]["before"]["sha256"] == hashlib.sha256(b"old plot").hexdigest()
    assert outputs["out/stats.csv"]["before"] is None
    for name, raw in {"plot.svg": b"new plot", "out/stats.csv": b"statistics"}.items():
        assert Path(outputs[name]["path"]).read_bytes() == raw
        assert outputs[name]["after"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert (root / "plot.svg").read_bytes() == b"old plot"
    assert not (root / "out").exists()


async def test_interrupted_input_staging_cleans_up_without_a_candidate_manifest(run, monkeypatch):
    state, root = run
    (root / "table.csv").write_bytes(b"x" * (2 * 1024 * 1024))

    def interrupt_copy(where):
        if where == "workspace.snapshot":
            raise cancellation.RunCancelled(where)

    async def unexpected(*args):
        pytest.fail("input staging did not finish")

    monkeypatch.setattr(cancellation, "check", interrupt_copy)
    with pytest.raises(cancellation.RunCancelled):
        await files.execute(state, {"inputs": ["table.csv"], "outputs": ["plot.svg"]}, unexpected)
    assert not list(files.run_scratch_directory(state).glob("work-*"))
    assert not list(state.root.glob("candidates-*"))
