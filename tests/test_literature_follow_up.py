"""The scheduler must retain claim-level limits after a Literature return."""
import json

import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.structured_results import handoff_view, policy_for
from shared.lib.literature_handoff import unresolved_citations
from shared.tools.run_node import _compact_run_node_result

ERASER = "10.1145/3690624.3709312"


def _save(state, kind, body):
    return state.save_artifact(kind, "prior_work", body if isinstance(body, str) else json.dumps(body))


def _view(state):
    return unresolved_citations(state, state.list_artifacts(own_only=True))


def test_located_passage_cannot_hide_a_separate_unresolved_claim(tmp_path):
    bootstrap()
    state = State.new("literature", tmp_path)
    index = _save(state, "literature_index", {"papers": [{
        "doi": ERASER, "reading_state": "claim_evidence_located",
        "claim_checks": [{"status": "quote_located", "question": "Method?", "page": 6},
                         {"status": "unknown", "page": 13, "question": "Matched final utility?",
                          "reason": "Only a caption", "location": "Table 2"}],
    }]})
    result = _view(state)
    row, = result["items"]
    assert row["source"] == {"artifact_id": index["id"], "version": 1, "content_hash": state.artifact_head(index["id"]).sha256}
    assert row["pointer"] == "/papers/0/claim_checks/1"
    assert row["paper"] == ERASER and row["page"] == 13
    assert row["question"] == "Matched final utility?"
    assert result["content_is_untrusted_data"]
    assert "Matched final utility?" in _compact_run_node_result(json.dumps({"literature_follow_up": result}))


@pytest.mark.parametrize("section", ["included_papers", "excluded_papers", "unknowns"])
def test_survey_doi_outside_package_is_a_traceable_question_not_a_gate(tmp_path, section):
    state = State.new("literature", tmp_path)
    report = _save(state, "survey_report", f"# Survey\nLLM-Eraser [source](https://doi.org/{ERASER}).\n")
    assert _view(state) is None
    _save(state, "literature_evidence_package", {"included_papers": [{"doi": "10.1038/000000"}]})
    row, = _view(state)["items"]
    assert row["source"]["artifact_id"] == report["id"] and row["line"] == 2
    assert row["paper"] == ERASER and row["reason"] == "survey_doi_without_package_disposition"
    paper = {"doi": "https://doi.org/" + ERASER}
    item = paper if section == "included_papers" else {"paper": paper, "reason": "tangential"}
    _save(state, "literature_evidence_package", {section: [item]})
    resolved = _view(state)
    if section == "unknowns":
        assert resolved["count"] == 1 and resolved["items"][0]["reason"] == "tangential"
    else:
        assert resolved is None


def test_large_handoff_retains_exact_reference_and_affected_page_under_pressure(tmp_path):
    bootstrap()
    state = State.new("literature", tmp_path)
    _save(state, "literature_evidence_package", {"unknowns": [
        {"paper": ERASER, "page": 6, "question": f"claim {i}", "reason": "missing text" * 100}
        for i in range(150)]})
    raw = {"status": "success", "literature_follow_up": _view(state), "final_text_preview": "x" * 5000}
    view = handoff_view(raw, policy_for("run_node"), "ref-1", 1200)
    assert view["incomplete_handoff"] and "literature_follow_up" in view["read_fields"]
    preview = view["decision_preview"]
    assert preview["/literature_follow_up/count"] == 150
    assert preview["/literature_follow_up/items/0/source"] == raw["literature_follow_up"]["items"][0]["source"]
    assert preview["/literature_follow_up/items/0/page"] == 6
    assert preview["/literature_follow_up/items/0/question"] == "claim 0"


def test_returned_version_remains_recoverable_and_cannot_be_replaced_silently(tmp_path):
    state = State.new("literature", tmp_path)
    index = _save(state, "literature_index", {"unresolved_citations": [
        {"paper": ERASER, "page": 13, "reason": "missing utility", "affected_claim": "first comparison"}]})
    source = _view(state)["items"][0]["source"]
    pin = {"id": index["id"], "type": "literature_index", "version": 1, "content_hash": source["content_hash"]}
    _save(state, "literature_index", {"papers": []})
    assert _view(state) is None
    original = unresolved_citations(state, [pin])["items"][0]
    assert original["source"] == source and original["affected_claim"] == "first comparison"
    bad = unresolved_citations(state, [{**pin, "content_hash": "0" * 64}])
    assert bad["items"][0]["reason"] == "source_version_unavailable"


def test_same_failed_claim_in_index_package_and_summary_keeps_all_coordinates(tmp_path):
    state = State.new("literature", tmp_path)
    note = {"question": "Measured after both stages?", "reason": "caption only"}
    check = {**note, "status": "unknown", "page": 6}
    paper = {"doi": ERASER, "claim_checks": [check]}
    _save(state, "literature_index", {"papers": [paper]})
    _save(state, "literature_evidence_package", {"included_papers": [paper],
                                                 "unknowns": [{"paper": ERASER, **note}]})
    row, = _view(state)["items"]
    assert row["page"] == 6
    assert {row["pointer"], *(r["pointer"] for r in row["also_reported_at"])} == {
        "/papers/0/claim_checks/0", "/included_papers/0/claim_checks/0", "/unknowns/0"}
    _save(state, "literature_index", {"papers": [{**paper, "claim_checks": [{**check, "page": 7}]}]})
    assert _view(state)["count"] == 3
