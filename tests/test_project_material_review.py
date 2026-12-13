import io
import json
import subprocess
import zipfile

import pytest

from core import materials
from core.bootstrap import bootstrap
from core.project_review_scope import bind
from core.state import State
from nodes._reviewer.tools.submit_review import _submit_scientific_review
from shared.tools.builtin import _read_file
from shared.tools.library.writing_gate import resolve_project_synthesis
from shared.tools.run_node import _run_node_tool


@pytest.fixture
def project(tmp_path):
    bootstrap()
    tree = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    subprocess.run(["git", "-C", str(tree), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-q", "--allow-empty", "-m", "Project"], check=True)
    state = State.new("_orchestrator", tmp_path / "runs", project_id="p", project_worktree=tree)
    state.hook_state["_callable_nodes"] = ["_reviewer"]
    return state


def upload(parent, name, body):
    return materials.place(parent.project_worktree, name, io.BytesIO(body), uploaded_by="user")[0]


def reviewer(parent, assignment):
    child = State.new("_reviewer", parent.root.parent, project_id=parent.project_id,
                      project_worktree=parent.project_worktree)
    child.hook_state["node_inputs"] = assignment
    return child


@pytest.mark.asyncio
async def test_first_project_review_binds_real_uploads_and_reports_only_observed_scope(project, monkeypatch):
    a = upload(project, "methods.txt", b"Use a paired design.")
    b = upload(project, "results.txt", b"Paired result is 0.3.")
    (project.project_worktree / "sources" / "unregistered.txt").write_text("Elsewhere")
    inputs = {"source_node_type": "_project", "task": "Review the supplied original materials."}
    sent = {}
    async def dispatch(_state, _node_type, node_inputs, *args, **kwargs):
        sent.update(node_inputs)
        return {"status": "success"}
    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", dispatch)
    routed = await _run_node_tool(project, "_reviewer", node_inputs=inputs)
    assert routed["status"] == "success", routed
    scope = project.read_artifact(sent["artifact_id"])
    assert set(entry["sha256"] for entry in json.loads(scope["content"])["sources"]) == {a.sha256, b.sha256}
    assert bind(project, inputs)["artifact_id"] == sent["artifact_id"]
    assert project.read_artifact(sent["artifact_id"])["version"] == 1
    child = reviewer(project, sent)
    opinion = {"summary": "The design targets paired differences.", "review_scope": "Methods and results",
               "verdict": "approve", "recommended_action": {"action": "proceed"},
               "project_synthesis": {"mode": "material", "project_verdict": "ready_to_write",
                                     "user_requirement_summary": "Assess supplied materials", "current_state_summary": "Paired comparison"}}
    assert (await _read_file(child, str(a.absolute_path)))["status"] == "success"
    result = await _submit_scientific_review(child, opinion)
    assert result["status"] == "success", result
    record = child.read_artifact(result["artifact_id"])
    assert record["metadata"]["review_subject"]["artifact_id"] == sent["artifact_id"]
    assert [entry["observed_read_path_count"] for entry in record["metadata"]["material_review_coverage"]["sources"]] == [1, 0]
    assert resolve_project_synthesis(record)["project_verdict"] is None
    assert (await _read_file(child, str(b.absolute_path)))["status"] == "success"
    result = await _submit_scientific_review(child, opinion)
    assert resolve_project_synthesis(child.read_artifact(result["artifact_id"]))["project_verdict"] == "ready_to_write"


@pytest.mark.asyncio
async def test_no_subject_fails_before_reviewer_launch_and_respects_explicit_selection(project):
    args = {"source_node_type": "_project", "task": "Review current results."}
    result = await _run_node_tool(project, "_reviewer", node_inputs=args)
    assert result["error_code"] == "project_review_subject_unavailable" and not result["review_started"]
    first = upload(project, "scope.txt", b"Verified input")
    upload(project, "other.txt", b"Unrelated")
    selected = bind(project, {**args, "material_paths": [first.path]})
    assert [row["path"] for row in json.loads(project.read_artifact(selected["artifact_id"])["content"])["sources"]] == [first.path]
    with pytest.raises(ValueError, match="upload receipt"):
        bind(project, {**args, "material_paths": ["other/node/file.txt"]})
    assert (await _run_node_tool(project, "_reviewer", node_inputs={**args, "artifact_id": "missing-target"}))["review_started"] is False
    first.absolute_path.unlink()
    first.absolute_path.write_text("changed")
    with pytest.raises(ValueError, match="differ"):
        bind(project, args)
    child = reviewer(project, selected)
    failed = await _submit_scientific_review(child, {"summary": "Earlier input opinion"})
    assert failed["status"] == "error" and not child.list_artifacts("review_critique")


@pytest.mark.asyncio
async def test_ising_style_extracted_archive_counts_only_members_read_at_the_original_hash(project):
    from core.project_review_scope import material_review_coverage
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as arc:
        arc.writestr("runs/estimate.txt", "original estimate")
        arc.writestr("figures/table.txt", "original table")
    ref = upload(project, "run-materials.zip", data.getvalue())
    extracted = ref.absolute_path.with_name(ref.name + ".extracted")
    for relative, text in (("runs/estimate.txt", "original estimate"), ("figures/table.txt", "edited table")):
        path = extracted / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    assigned = bind(project, {"source_node_type": "_project", "task": "Inspect the extracted materials."})
    child = reviewer(project, assigned)
    for path in (extracted / "runs/estimate.txt", extracted / "figures/table.txt"):
        assert (await _read_file(child, str(path)))["status"] == "success"
    coverage = material_review_coverage(child, child.read_artifact(assigned["artifact_id"]))
    source = coverage["sources"][0]
    assert source["sha256"] == ref.sha256 and source["observed_read_path_count"] == 1
    assert source["read_examples"][0]["path_or_member"] == "runs/estimate.txt"
    result = await _submit_scientific_review(child, {"summary": "Scoped estimate."},
                                             artifact_under_review=f"{ref.path}.extracted/runs/estimate.txt")
    assert result["status"] == "success", result
    subject = child.read_artifact(result["artifact_id"])["metadata"]["review_subject"]
    assert subject["artifact_id"] == assigned["artifact_id"]
    unrelated = await _submit_scientific_review(child, {"summary": "Other."}, artifact_under_review="unrelated")
    assert unrelated["status"] == "error" and unrelated["assigned_subject"] == assigned["project_review_assignment"]


@pytest.mark.asyncio
async def test_project_review_forwards_background_opinion_without_changing_the_subject(project, monkeypatch):
    from core.artifact_capabilities import save_typed_artifact
    from core.review_revision import native_critique

    original = upload(project, "original.txt", b"Original measurements")
    old_reviewer = reviewer(project, {})
    old = save_typed_artifact(old_reviewer, artifact_type="review_critique", name="previous_opinion",
                              content='{"summary":"Previous opinion"}')["id"]
    report = project.save_artifact("survey_report", "supporting_report", "Background")["id"]
    args = {"source_node_type": "_project", "material_paths": [original.path], "task": "Compare the work with earlier observations."}
    sent = {}
    async def dispatch(_state, _node_type, node_inputs, _harness, _selection, execution, *args):
        sent.update(node_inputs)
        assert set(execution["selected_input_ids"]) == {old, report}
        return {"status": "success"}
    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", dispatch)
    result = await _run_node_tool(project, "_reviewer", node_inputs=args, forward_artifact_ids=[old, report])
    assert result["status"] == "success", result
    assigned = sent["project_review_assignment"]
    assert project.read_artifact(assigned["artifact_id"])["type"] == "project_material_scope"
    child = reviewer(project, sent)
    assert (await _read_file(child, str(original.absolute_path)))["status"] == "success"
    opinion = await _submit_scientific_review(child, {"summary": "Inspecting only the uploaded original."})
    assert opinion["status"] == "success", opinion
    with pytest.raises(ValueError):
        native_critique(project, opinion["artifact_id"], allow_project_manuscript=True)
    for support in (old, report):
        with pytest.raises(ValueError, match="primary"):
            bind(project, {"source_node_type": "_project"}, [support])
    # Restoring an older ordinary Writing review without a pinned subject
    # still cannot turn the forwarded critique into an opinion on the paper.
    unassigned = reviewer(project, {"source_node_type": "writing", "selected_input_ids": [old]})
    unsupported = await _submit_scientific_review(unassigned, {"summary": "Review of the revision."})
    assert unsupported["status"] == "error" and "No actual review subject" in unsupported["error"]
    assert bind(project, {**args, "artifact_id": old}, [report])["artifact_id"] == old
    pinned = {"artifact_id": report, "version": 1, "content_hash": project.read_artifact(report)["content_hash"]}
    assert bind(project, {**args, "review_subject": pinned}, [old])["project_review_assignment"] == pinned
    with pytest.raises(ValueError, match="different objects"):
        bind(project, {**args, "review_subject": pinned, "artifact_id": old})
    for key, value in (("version", 2), ("content_hash", "different")):
        bad = await _run_node_tool(project, "_reviewer", node_inputs={**args, "review_subject": {**pinned, key: value}})
        assert bad["error_code"] == "project_review_subject_unavailable" and not bad["review_started"]


@pytest.mark.asyncio
async def test_coordinator_discovers_saved_working_manuscript_or_the_original_author(tmp_path):
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools.w_deliver import _submit_manuscript
    from shared.tools.builtin import _list_artifacts

    writer = _bound_author(tmp_path)
    parent = State.new("_orchestrator", writer.root.parent, project_id=writer.project_id,
                       project_worktree=writer.project_worktree, session_id=writer.session_id)
    writer.append_transcript("run_start", parent_run_id=parent.run_id, node_type="writing")
    from nodes.writing.work_owner import accept_owner
    accept_owner(writer, {})
    async def options():
        return (await _list_artifacts(parent, artifact_type="manuscript"))["manuscript_review"]
    assert (await options())["current_registered"] == []
    assert (await options())["original_author_run_ids"] == [writer.run_id]
    render = _rendered(writer)
    saved = await _submit_manuscript(writer)
    current, = (await options())["current_registered"]
    pin = current["review_subject"]
    assert current["author_run_id"] == writer.run_id and current["pdf_sha256"] == render["pdf_sha256"]
    assert pin["artifact_id"] == saved["artifact"]["id"] and pin["version"] == 1
    assigned = bind(parent, {"source_node_type": "writing", "review_subject": pin})
    assert assigned["project_review_assignment"] == pin
    (writer.project_worktree / "paper/manuscript/sections/abstract.tex").write_text("Revised estimate")
    stale = await options()
    assert not stale["current_registered"] and stale["original_author_run_ids"] == [writer.run_id]
    assert stale["other_submissions"][0]["author_run_id"] == writer.run_id
    # The unchanged archived version can still be reviewed explicitly.
    assert bind(parent, {"review_subject": pin})["artifact_id"] == pin["artifact_id"]
    assert parent.read_artifact(pin["artifact_id"])["version"] == 1
    _rendered(writer)
    await _submit_manuscript(writer)
    current, = (await options())["current_registered"]
    assert current["review_subject"]["version"] == 2 and current["review_subject"]["content_hash"] != pin["content_hash"]
    reviewed = await _submit_scientific_review(reviewer(parent, assigned), {"summary": "Earlier draft."})
    assert reviewed["status"] == "error"
    latest = bind(parent, {"source_node_type": "writing", "review_subject": current["review_subject"]})
    (writer.project_worktree / current["source_bundle_path"]).write_bytes(b"damaged archive")
    assert not (await options())["current_registered"]
    with pytest.raises(ValueError, match="cannot be verified"):
        bind(parent, {"review_subject": current["review_subject"]})
    broken = await _submit_scientific_review(reviewer(parent, latest), {"summary": "Damaged archive."})
    assert broken["status"] == "error"


@pytest.mark.asyncio
async def test_focused_review_binds_working_text_before_start_and_keeps_its_version(project, monkeypatch):
    note = project.project_worktree / "findings.md"
    note.write_text("Observed in nine days, with 21 unknown.")
    sent = []

    async def dispatch(_state, _node_type, node_inputs, *args, **kwargs):
        sent.append(node_inputs)
        return {"status": "success"}

    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", dispatch)
    missing = await _run_node_tool(project, "_reviewer", task="Challenge the estimate in findings.md.")
    assert missing["review_started"] is False and not sent
    inputs = {"task": "Challenge the estimate.", "review_target": "findings.md"}
    result = await _run_node_tool(project, "_reviewer", node_inputs=inputs)
    assert result["status"] == "success" and len(sent) == 1
    first = sent[0]["review_subject"]
    assert project.read_artifact(first["artifact_id"])["content"] == note.read_text()

    note.write_text("The estimate needs an assumption about the 21 missing days.")
    peer = reviewer(project, sent[0])
    received = await _submit_scientific_review(peer, {"summary": "The initial wording omitted the identifying assumption."},
                                              artifact_under_review="findings.md")
    assert received["status"] == "success", received
    assert peer.read_artifact(received["artifact_id"])["metadata"]["review_subject"]["artifact_id"] == first["artifact_id"]
    await _run_node_tool(project, "_reviewer", node_inputs=inputs)
    assert sent[-1]["review_subject"]["artifact_id"] != first["artifact_id"]
    assert project.read_artifact(first["artifact_id"])["content"] == "Observed in nine days, with 21 unknown."
