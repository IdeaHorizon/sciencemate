"""Normal HTTP catalog and publisher consume actual author submissions, no network model."""
from __future__ import annotations

import asyncio
import json
import io
import zipfile
import hashlib
from pathlib import Path

import pytest

from app.services.deliverable_publishing import plan_receipts, read_frozen_deliverables, stage_and_publish_deliverables
from .test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401
from .test_the_catalog_endpoint_shows_the_paper import _open_session, _worktree


async def _submit(root, tmp_path, monkeypatch, stage, *, verdict="approve", author=None):
    from core.bootstrap import bootstrap
    from core.state import State
    from core.loader import load_harness
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tests.test_project_native_review import _NativeReviewerScript
    from nodes.writing.tools import w_deliver, w_referee
    bootstrap()
    paper = root / "paper"
    manuscript = paper / "manuscript"
    (manuscript / "sections").mkdir(parents=True, exist_ok=True)
    (manuscript / "figures").mkdir(exist_ok=True)
    (paper / "brief.yaml").write_text("genre: sci_article_zh\ntitle: Catalog contract\n")
    results = r"\section{Results} Catalog delivery fixture."
    if author is not None:
        results += " Revised analysis requires an independent comparison."
    (manuscript / "sections/results.tex").write_text(results)
    (manuscript / "figures/sample.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')
    if author is None:
        author = State.new("writing", tmp_path / "runs", project_worktree=root)
    author.hook_state["_callable_nodes"] = list(load_harness("writing").callable_nodes)
    _rendered(author)
    if stage == "ready":
        class Reviewer(_NativeReviewerScript):
            def _call(self, tool_name, **arguments):
                if tool_name == "compose_review_critique" and arguments.get("action") == "set_verdict":
                    arguments["verdict"] = verdict
                return super()._call(tool_name, **arguments)
        script = Reviewer(author)
        monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
        reviewed = await w_referee._referee_review(author)
        assert reviewed["status"] == "success" and reviewed.get("critique_artifact_id"), json.dumps(reviewed, ensure_ascii=False)
    submitted = await w_deliver._submit_manuscript(author, quality_status=stage,
        reason="Remaining evidence" if stage != "ready" else "")
    assert submitted["status"] == "success", submitted
    return author, submitted


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["ready", "draft", "needs_research"])
async def test_real_submission_is_listed_at_http_catalog_and_pdf_opens(runtime_client, tmp_path, monkeypatch, stage):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    author, submitted = await _submit(root, tmp_path, monkeypatch, stage)
    response = await client.get(f"/api/v1/projects/{project}/catalog",
        params={"sessionId": session}, headers=_headers(token))
    assert response.status_code == 200, response.text
    deliveries = [item for item in response.json()["entries"] if item["isDeliverable"]]
    assert len(deliveries) == 1
    [item] = deliveries
    assert item["artifactId"] == submitted["artifact"]["id"]
    assert item["qualityStatus"] == stage and item["deliveryBasis"] == "registered" and not item["frozen"]
    pdf_path = Path(submitted["pdf_path"]).relative_to(root).as_posix()
    bundle_path = Path(submitted["source_bundle_path"]).relative_to(root).as_posix()
    assert pdf_path in item["files"] and pdf_path.startswith("paper/deliveries/")
    pdf = await client.get(f"/api/v1/projects/{project}/repository/raw",
        params={"sessionId": session, "path": pdf_path}, headers=_headers(token))
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert bundle_path in item["files"]
    bundle = await client.get(f"/api/v1/projects/{project}/repository/raw",
        params={"sessionId": session, "path": bundle_path}, headers=_headers(token))
    assert bundle.status_code == 200
    metadata = author.read_artifact(submitted["artifact"]["id"])["metadata"]
    assert "sha256:" + hashlib.sha256(bundle.content).hexdigest() == metadata["source_bundle_sha256"]
    expected = {str(Path(entry["path"]).relative_to("paper/manuscript")): entry["sha256"]
        for entry in metadata["source_manifest"]["files"]
        if Path(entry["path"]).is_relative_to("paper/manuscript")}
    with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
        assert set(archive.namelist()) == set(expected)
        assert any(name.endswith(".bib") for name in archive.namelist())
        assert any(name.startswith("figures/") for name in archive.namelist())
        assert all("sha256:" + hashlib.sha256(archive.read(name)).hexdigest() == digest for name, digest in expected.items())
    [delivery] = read_frozen_deliverables(root)
    receipts, missing = plan_receipts(delivery, root)
    assert missing == []
    facts = dict(receipts)
    assert facts["producer_submission"]["quality_status"] == stage
    assert "writing_validation" not in facts, "new submissions never fabricate the legacy validation report"
    if stage == "ready":
        assert facts["native_review"]["artifact_id"] == author.read_artifact(submitted["artifact"]["id"])["metadata"]["critique_artifact_id"]
        assert facts["review_approval"]["artifact_id"] == submitted["artifact"]["id"]
    else:
        assert "native_review" not in facts and "review_approval" not in facts


@pytest.mark.asyncio
async def test_ready_with_revisions_preserves_actual_native_verdict_without_inventing_approve(runtime_client, tmp_path, monkeypatch):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    await _submit(root, tmp_path, monkeypatch, "ready", verdict="approve_with_revisions")
    [delivery] = read_frozen_deliverables(root)
    receipts, missing = plan_receipts(delivery, root)
    assert not missing
    assert dict(receipts)["native_review"]["verdict"] == "approve_with_revisions"
    assert "review_approval" not in dict(receipts)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["non_json", "subject_id_list"])
async def test_publisher_rechecks_final_pdf_and_exact_native_credential(runtime_client, tmp_path, monkeypatch, damage):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    author, submitted = await _submit(root, tmp_path, monkeypatch, "ready")
    [delivery] = read_frozen_deliverables(root)
    record = author.read_artifact(submitted["artifact"]["id"])
    critique_path = author.find_artifact_path(record["metadata"]["critique_artifact_id"])
    original = critique_path.read_bytes()
    if damage == "subject_id_list":
        damaged = json.loads(original)
        damaged["review_subject"] = {"artifact_id": ["broken"]}
        critique_path.write_text(json.dumps(damaged), encoding="utf-8")
    else:
        critique_path.write_bytes(original + b"changed")
    receipts, missing = plan_receipts(delivery, root)
    facts = dict(receipts)
    assert not missing and "producer_submission" in facts
    assert facts["review_observation"]["status"] == "unverified"
    assert "native_review" not in facts and "review_approval" not in facts
    result = await stage_and_publish_deliverables(None, project=None, session=None, user=None,
        state_root=author.root.parent, worktree_root=root)
    assert result["delivered"] and not result["skipped"] and not result["errors"]
    critique_path.write_bytes(original)
    (root / "paper/manuscript.pdf").write_bytes(b"%PDF another version")
    assert len(read_frozen_deliverables(root)) == 1
    receipts, missing = plan_receipts(delivery, root)
    assert receipts and not missing
    (root / record["metadata"]["pdf_path"]).write_bytes(b"%PDF damaged archived version")
    assert read_frozen_deliverables(root) == []
    receipts, missing = plan_receipts(delivery, root)
    assert not receipts and missing


@pytest.mark.asyncio
async def test_http_catalog_keeps_saved_pair_and_reports_new_working_source(runtime_client, tmp_path, monkeypatch):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    author, submitted = await _submit(root, tmp_path, monkeypatch, "draft")
    saved_pdf = Path(submitted["pdf_path"]).read_bytes()
    source = root / "paper/manuscript/sections/results.tex"
    source.write_text(source.read_text() + "\nA later unrendered finding.\n")
    (root / "paper/manuscript.pdf").write_bytes(b"%PDF working version")
    response = await client.get(f"/api/v1/projects/{project}/catalog",
        params={"sessionId": session}, headers=_headers(token))
    [item] = [row for row in response.json()["entries"] if row["isDeliverable"]]
    assert item["deliveryBasis"] == "registered" and item["workingCopyMatches"] is False
    [pdf_path] = [path for path in item["files"] if path.endswith(".pdf")]
    raw = await client.get(f"/api/v1/projects/{project}/repository/raw",
        params={"sessionId": session, "path": pdf_path}, headers=_headers(token))
    assert raw.content == saved_pdf


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["ready", "draft", "needs_research"])
async def test_stage_entry_consumes_native_submission_without_a_parallel_legacy_artifact(runtime_client, tmp_path, monkeypatch, stage):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    author, submitted = await _submit(root, tmp_path, monkeypatch, stage)
    ledger_path = root / ".research/ledger/records.jsonl"
    original_ledger = ledger_path.read_bytes()

    async def legacy_rewrite(*args, **kwargs):
        raise AssertionError("registered native outputs must not be rewritten by the legacy gateway")
    monkeypatch.setattr("app.services.session_changes.stage_artifact_candidate", legacy_rewrite)
    # This is the real stage entry. Its legacy DB writer is forbidden, while
    # catalog, producer receipt, hashes and native review all run normally.
    result = await stage_and_publish_deliverables(None, project=None, session=None, user=None,
        state_root=author.root.parent, worktree_root=root)
    assert result["delivered"] and not result["skipped"] and not result["errors"], result
    [evidence] = result["evidence"].values()
    assert "producer_submission" in evidence
    assert ("review_approval" in evidence) is (stage == "ready")
    assert ledger_path.read_bytes() == original_ledger
    assert author.read_artifact(submitted["artifact"]["id"])["metadata"]["quality_status"] == stage


@pytest.mark.asyncio
async def test_old_selected_delivery_cannot_receive_a_new_head_receipt(runtime_client, tmp_path, monkeypatch):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = await _worktree(project, session)
    author, _ = await _submit(root, tmp_path, monkeypatch, "draft")
    [old] = read_frozen_deliverables(root)
    await _submit(root, tmp_path, monkeypatch, "needs_research", author=author)
    [current] = read_frozen_deliverables(root)
    assert current["artifact_id"] == old["artifact_id"] and current["version"] > old["version"]
    receipts, missing = plan_receipts(old, root)
    assert not receipts and missing
    receipts, missing = plan_receipts(current, root)
    assert not missing and dict(receipts)["producer_submission"]["version"] == current["version"]
