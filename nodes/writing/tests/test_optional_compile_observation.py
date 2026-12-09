"""A damaged old compiler cache cannot veto a real source opinion (code QA)."""
import asyncio
import json

import pytest

from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools import w_deliver, w_project, w_referee
from nodes.writing.tools.w_common import paper_dir


@pytest.mark.parametrize("historical_pdf", [False, True])
@pytest.mark.parametrize("broken_kind", ["json", "shape", "unsafe_old_paths"])
def test_unusable_optional_compiler_record_keeps_source_review_and_export(tmp_path, monkeypatch, historical_pdf, broken_kind):
    author = _bound_author(tmp_path)
    if historical_pdf:
        _rendered(author)
    bad = {"json": "{unreadable old cache", "shape": "[]", "unsafe_old_paths": json.dumps({
        "project": w_project._identity(author), "mode": "tex_recorder", "paths": ["/outside-input.tex"],
    })}[broken_kind]
    sidecar = paper_dir(author) / "compilation_inputs.json"
    sidecar.write_text(bad)
    calls = _native_reviewer(author, monkeypatch, concern="major", claims=False, visual=False)
    result = asyncio.run(w_referee._referee_review(author, scope="focused"))
    assert result["status"] == "success", result
    assert len(calls) == 1
    subject = author.read_artifact(result["subject_artifact_id"])
    assert subject["metadata"]["review_subject_mode"] == "source_only"
    assert not subject["metadata"].get("pdf_path")
    assert subject["metadata"]["source_manifest"]["dependency_observation_error"]
    assert result["review_subject"]["pdf_variant_sha256"] == {}
    assert not asyncio.run(w_deliver.review_binding_errors(author, result, {}))
    rounds = author.hook_state["writing_referee_rounds"]
    pdf_only = asyncio.run(w_referee._referee_review(author, mode="pdf"))
    assert pdf_only["status"] == "error" and len(calls) == 1
    assert author.hook_state["writing_referee_rounds"] == rounds
    saved = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert saved["status"] == "success", saved
    metadata = author.read_artifact(saved["artifact"]["id"])["metadata"]
    assert metadata["review_status"] == "bound" and metadata["visual_review"] == "unverified"
    assert metadata["pdf_path"] is None
    assert sidecar.read_text() == bad
