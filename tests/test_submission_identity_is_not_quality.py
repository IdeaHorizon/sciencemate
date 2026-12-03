"""Authenticated files remain readable without a prescribed quality label."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt, submission_status
from core.ledger import sha256_text


@pytest.mark.parametrize("label", [None, "unassessed", {"status": "unknown"}])
def test_real_file_registration_does_not_require_a_quality_stage(tmp_path, label):
    pdf = tmp_path / "draft.pdf"
    pdf.write_bytes(b"%PDF actual captured draft bytes")
    content = "A research draft with its scientific checks still unassessed."
    metadata = {"deliverable": True, "pdf_path": "draft.pdf",
                "pdf_sha256": "sha256:" + hashlib.sha256(pdf.read_bytes()).hexdigest()}
    if label is not None:
        metadata["quality_status"] = label
    metadata[SUBMISSION_FIELD] = submission_receipt(
        SimpleNamespace(node_type="writing", run_id="author"), content, metadata)
    record = {"content": content, "content_hash": sha256_text(content),
              "produced_by_node_type": "writing", "metadata": metadata}

    status = submission_status(record, tmp_path)
    assert status["registered"] is True and status["errors"] == []
    assert status["stage"] == (label if isinstance(label, str) else "")
    assert "approved" not in status  # Registration makes no scientific verdict.

    pdf.write_bytes(b"%PDF changed after the captured version")
    changed = submission_status(record, tmp_path)
    assert changed["registered"] is False
    assert any("file changed" in error for error in changed["errors"])


@pytest.mark.parametrize("manifest", [{"schema_version": 999, "files": []}, []])
def test_unparseable_manifest_cannot_match_two_missing_revisions(tmp_path, manifest):
    content = "Source identity is not known."
    metadata = {"deliverable": True, "source_manifest": manifest}
    metadata[SUBMISSION_FIELD] = submission_receipt(
        SimpleNamespace(node_type="writing", run_id="author"), content, metadata)
    record = {"content": content, "content_hash": sha256_text(content),
              "produced_by_node_type": "writing", "metadata": metadata}
    status = submission_status(record)
    # Manifest validation is deliberately evaluated only with an actual
    # workspace, alongside existing file identities.
    assert status["registered"] is True
    checked = submission_status(record, tmp_path)
    assert checked["registered"] is False
    assert any("manifest" in error for error in checked["errors"])
