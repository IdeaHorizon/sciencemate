"""Current delivery is a view; historical and partial materials stay readable."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.artifact_provenance import produced
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.state import State
from shared.tools import run_node as rn
from tests.test_project_workspace import _worktree


@pytest.fixture(autouse=True)
def _registered_tools():
    bootstrap()


def _summary(child: State, *, paths=None, status="completed") -> dict:
    return {"run_id": child.run_id, "node_type": child.node_type, "status": status,
            "state_dir": str(child.root), "artifacts": child.list_artifacts(own_only=True),
            "turns": 3, "project_workspace": {"paths": list(paths or [])}}


def _harness(node_type="writing", required="manuscript"):
    return NodeHarness(node_type=node_type, required_output_artifact_types=[required] if required else [])


def test_all_actual_records_are_readable_but_summary_labels_cannot_choose_a_final(tmp_path):
    parent = State.new("_orchestrator", tmp_path / "parents")
    child = State.new("writing", tmp_path / "children")
    old = child.save_artifact("manuscript", "old_final", "Previous paper",
        metadata={"deliverable": True}, provenance=produced("writing", "previous-run"))
    snapshot = child.save_artifact("manuscript", "review_snapshot", "Current review copy",
                                   metadata={"deliverable": False})
    final = child.save_artifact("manuscript", "final", "Current final paper",
                                metadata={"deliverable": True})
    summary = _summary(child)
    assert [a["id"] for a in summary["artifacts"]] == [snapshot["id"], final["id"]]
    # The summary is a navigation list, never the metadata authority.
    for artifact in summary["artifacts"]:
        artifact["metadata"] = {"deliverable": True}
        artifact["produced_by_run_id"] = child.run_id

    imported = rn._import_required_outputs(parent, summary, _harness())

    assert [a["id"] for a in imported] == [old["id"], snapshot["id"], final["id"]]
    assert parent.read_artifact(snapshot["id"])["content"] == "Current review copy"
    assert parent.read_artifact(old["id"])["produced_by_run_id"] == "previous-run"
    assert parent.read_artifact(final["id"])["content"] == "Current final paper"
    selected, _ = rn._child_delivery_view(parent, summary, imported)
    assert [item["id"] for item in selected] == [final["id"]]


@pytest.mark.parametrize("kind", ["snapshot", "history"])
@pytest.mark.parametrize("status", ["completed", "incomplete", "failed"])
def test_intermediate_or_historical_material_remains_readable_without_an_automatic_flow(tmp_path, kind, status):
    parent = State.new("_orchestrator", tmp_path / "parents")
    child = State.new("writing", tmp_path / "children")
    child.save_artifact("manuscript", "not_current_delivery", "A readable paper",
        metadata={"deliverable": kind != "snapshot"},
        provenance=produced("writing", "previous-run" if kind == "history" else child.run_id))

    result = rn._finish_child(parent, "writing", {}, _summary(child, status=status), _harness(required=None), None)

    assert len(result["imported_artifacts"]) == 1
    artifact = result["imported_artifacts"][0]
    assert parent.read_artifact(artifact["id"])["content"] == "A readable paper"
    assert result["child_status"] == status
    assert result["can_start_standard_review"] is True
    assert result["current_delivery"]["artifact_ids"] == []
    assert not parent.hook_state.get("pending_post_node_flow")


def test_unflagged_legacy_outputs_still_import(tmp_path):
    parent = State.new("_orchestrator", tmp_path / "parents")
    child = State.new("writing", tmp_path / "children")
    artifact = child.save_artifact("manuscript", "legacy", "Legacy output", metadata={})

    imported = rn._import_required_outputs(parent, _summary(child), _harness())

    assert [a["id"] for a in imported] == [artifact["id"]]


def test_current_critique_signal_still_imports_when_flagged_non_deliverable_and_incomplete(tmp_path):
    from core.ledger import RecordStore

    parent = State.new("_orchestrator", tmp_path / "parents")
    child = State.new("_reviewer", tmp_path / "children")
    aid = "review_critique__native_signal"
    RecordStore(child.root / "artifacts", child.root / "records.jsonl").save(
        artifact_id=aid, artifact_type="review_critique", name="native_signal",
        content='{"verdict":"block"}', metadata={"deliverable": False},
        directory=child.root / "artifacts", created_at="2026-11-28T00:00:00Z",
        provenance=produced("_reviewer", child.run_id),
        produced_by_node_type="_reviewer", produced_by_run_id=child.run_id,
        by_node="_reviewer", by_run=child.run_id)

    imported = rn._import_required_outputs(parent, _summary(child, status="incomplete"),
                                           _harness("_reviewer", "review_critique"))

    assert [a["id"] for a in imported] == [aid]


def test_current_delivery_selects_this_runs_final_and_preserves_all_materials(tmp_path):
    project = _worktree(tmp_path)
    previous = State.new("writing", tmp_path / "runs", project_worktree=project)
    old = previous.save_artifact("manuscript", "old_final", "Prior final", metadata={"deliverable": True})
    child = State.new("writing", tmp_path / "runs", project_worktree=project)
    snapshot = child.save_artifact("manuscript", "review_snapshot", "Review copy", metadata={"deliverable": False})
    final = child.save_artifact("manuscript", "current_final", "Current final", metadata={"deliverable": True})
    parent = State.new("_orchestrator", tmp_path / "runs", project_worktree=project)
    summary = _summary(child, paths=[final["path"]])
    assert [a["id"] for a in summary["artifacts"]] == [snapshot["id"], final["id"]]
    finished = rn._finish_child(parent, "writing", {}, summary, _harness(), None)
    assert finished["current_delivery"]["artifact_ids"] == [final["id"]]
    assert not parent.hook_state.get("pending_post_node_flow")
    assert parent.read_artifact(old["id"])["content"] == "Prior final"
    assert parent.read_artifact(snapshot["id"])["content"] == "Review copy"


def test_snapshot_record_and_its_attachments_alone_are_not_a_project_delivery(tmp_path):
    project = _worktree(tmp_path)
    child = State.new("writing", tmp_path / "runs", project_worktree=project)
    review_pdf = project / "paper" / "snapshot.pdf"
    review_pages = project / "paper" / "snapshot_pages.txt"
    review_pdf.write_bytes(b"%PDF-review-copy")
    review_pages.write_text("Review copy", encoding="utf-8")
    snapshot = child.save_artifact("manuscript", "review_snapshot", "Review copy",
        metadata={"deliverable": False, "pdf_path": str(review_pdf), "pages_path": str(review_pages)})
    parent = State.new("_orchestrator", tmp_path / "runs", project_worktree=project)
    paths = [snapshot["path"], "paper/snapshot.pdf", "paper/snapshot_pages.txt"]

    result = rn._finish_child(parent, "writing", {}, _summary(child, paths=paths), _harness(), None)

    assert result["can_start_standard_review"] is True
    assert result["current_delivery"]["artifact_ids"] == []
    assert result["current_delivery"]["workspace_paths"] == []
    assert not parent.hook_state.get("pending_post_node_flow")
    assert result["project_workspace"]["paths"] == paths, "The files still exist and remain visible"
    assert parent.read_artifact(snapshot["id"])["content"] == "Review copy"
    assert review_pdf.is_file() and review_pages.is_file()


def test_a_real_workspace_revision_is_preserved_beside_intermediate_records(tmp_path):
    project = _worktree(tmp_path)
    child = State.new("writing", tmp_path / "runs", project_worktree=project)
    snapshot = child.save_artifact("manuscript", "review_snapshot", "Review copy", metadata={"deliverable": False})
    source = project / "paper" / "manuscript" / "sections" / "results.tex"
    source.parent.mkdir(parents=True)
    source.write_text("A revised result with its limitations.", encoding="utf-8")
    parent = State.new("_orchestrator", tmp_path / "runs", project_worktree=project)

    result = rn._finish_child(parent, "writing", {}, _summary(child,
        paths=[snapshot["path"], "paper/manuscript/sections/results.tex"]), _harness(), None)

    assert result["can_start_standard_review"] is True
    assert result["current_delivery"]["artifact_ids"] == []
    assert result["current_delivery"]["workspace_paths"] == ["paper/manuscript/sections/results.tex"]
    assert not parent.hook_state.get("pending_post_node_flow")
    assert source.is_file()


def test_rerendering_a_historical_finals_same_named_pdf_preserves_file_delivery(tmp_path):
    project = _worktree(tmp_path)
    fixtures = Path(__file__).resolve().parents[1] / "nodes/writing/tests/fixtures/rebuild/figures"
    pdf = project / "paper" / "main.pdf"
    original = (fixtures / "fig1_wall_time.pdf").read_bytes()
    revised = (fixtures / "fig3_collective_tp.pdf").read_bytes()
    assert original.startswith(b"%PDF") and revised.startswith(b"%PDF") and revised != original
    pdf.write_bytes(original)
    previous = State.new("writing", tmp_path / "runs", project_worktree=project)
    old = previous.save_artifact("manuscript", "old_final", "Historical source",
                                 metadata={"deliverable": True, "pdf_path": str(pdf)})
    child = State.new("writing", tmp_path / "runs", project_worktree=project)
    pdf.write_bytes(revised)
    parent = State.new("_orchestrator", tmp_path / "runs", project_worktree=project)

    result = rn._finish_child(parent, "writing", {}, _summary(child,
        paths=["paper/main.pdf"]), _harness(), None)

    assert result["can_start_standard_review"] is True
    assert result["current_delivery"]["artifact_ids"] == [], "An old final is not this run's default final"
    assert result["current_delivery"]["workspace_paths"] == ["paper/main.pdf"]
    assert not parent.hook_state.get("pending_post_node_flow")
    assert pdf.read_bytes() == revised
    assert parent.read_artifact(old["id"])["produced_by_run_id"] == previous.run_id


@pytest.mark.asyncio
async def test_snapshot_can_still_be_explicitly_forwarded_to_the_native_reviewer(tmp_path, monkeypatch):
    project = _worktree(tmp_path)
    author = State.new("writing", tmp_path / "runs", project_worktree=project)
    author.hook_state["_callable_nodes"] = ["_reviewer"]
    snapshot = author.save_artifact("manuscript", "review_snapshot", "Complete source for review",
                                     metadata={"deliverable": False})
    calls = []

    async def reviewer(state, node_type, exec_kwargs):
        calls.append((node_type, exec_kwargs))
        child = State.new("_reviewer", tmp_path / "runs", project_worktree=project)
        return _summary(child, status="incomplete")

    monkeypatch.setattr(rn, "_execute_with_infra_retry", reviewer)
    await rn._run_node_tool(author, "_reviewer", node_inputs={
        "artifact_id": snapshot["id"], "source_node_type": "writing",
        "producer_run_id": author.run_id}, forward_artifact_ids=[snapshot["id"]])

    assert len(calls) == 1 and calls[0][0] == "_reviewer"
    assert calls[0][1]["selected_input_ids"] == [snapshot["id"]]
    assert author.read_artifact(snapshot["id"])["metadata"]["deliverable"] is False


def test_an_unavailable_current_view_preserves_the_actual_child_return(tmp_path, monkeypatch):
    parent = State.new("_orchestrator", tmp_path / "parents")
    child = State.new("writing", tmp_path / "children")
    artifact = child.save_artifact("manuscript", "partial", "Existing readable draft")
    def unavailable(*_args):
        raise OSError("catalog observation unavailable")
    monkeypatch.setattr(rn, "_child_delivery_view", unavailable)

    result = rn._finish_child(parent, "writing", {}, _summary(child, status="incomplete"), _harness(required=None), None)

    assert result["child_status"] == "incomplete"
    assert result["current_delivery"]["status"] == "unavailable"
    assert parent.read_artifact(artifact["id"])["content"] == "Existing readable draft"
    assert not parent.hook_state.get("pending_post_node_flow")


def test_unregistered_observed_source_and_pdf_reach_parent_and_final_reply(tmp_path, monkeypatch):
    import hashlib
    from core import closing_manifest
    from core.project_workspace import resolve_tool_path

    project = _worktree(tmp_path)
    child = State.new("writing", tmp_path / "runs", project_worktree=project)
    source = project / "paper/native-project/main.tex"
    source.parent.mkdir(parents=True)
    source.write_text("\\documentclass{article}\\begin{document}Actual draft\\end{document}")
    pdf = project / "paper/manuscript.pdf"
    pdf.write_bytes(b"%PDF-1.4\nactual observed draft")
    literature = project / "sources/literature.pdf"
    literature.parent.mkdir(exist_ok=True)
    literature.write_bytes(b"%PDF-1.4\nunrelated source paper")
    files = [{"path": str(path), "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
              "kind": kind, "basis": "observed_file", "current": False}
             for path, kind in ((source, "source"), (pdf, "pdf"))]
    child.append_transcript("writing_delivery_observed", available_files=files)
    parent = State.new("_orchestrator", tmp_path / "runs", project_worktree=project)

    result = rn._finish_child(parent, "writing", {}, _summary(child), _harness(required=None), None)
    # Registration/catalog failure cannot hide these existing native observations.
    monkeypatch.setattr(closing_manifest, "frozen_deliverables",
        lambda *_: (_ for _ in ()).throw(OSError("catalog unavailable")))
    reply = "已形成草稿；科学核查尚有缺口。\nCONTINUOUS_STATUS: complete"
    delivered = closing_manifest.append_to_reply(parent, reply)

    assert result["status"] == "success" and result["child_status"] == "completed"
    assert result["imported_artifacts"] == []
    assert {item["path"] for item in result["observed_files"]} == {
        "paper/native-project/main.tex", "paper/manuscript.pdf"}
    assert "[main.tex](paper/native-project/main.tex)" in delivered
    assert "[manuscript.pdf](paper/manuscript.pdf)" in delivered
    assert "literature.pdf" not in delivered
    assert reply in delivered and closing_manifest.append_to_reply(parent, delivered) == delivered
    assert resolve_tool_path(parent, "paper/native-project/main.tex").read_text() == source.read_text()
    assert not child.hook_state.get("writing_delivery_receipt")
    assert not (project / "paper/brief.yaml").exists()
    assert not (project / "paper/author_notes.md").exists()
    assert not parent.hook_state.get("pending_post_node_flow")
