"""Scientific review must remove a finding from use, without erasing its history."""

import pytest

from core.bootstrap import bootstrap
from core.context_engine import _search_kb_for_context
from core.knowledge_retrieval import is_current, retrieve
from core.harness import NodeHarness
from core.loop_hooks import HookContext
from core.loop_hooks_builtin import _kb_delta_on_turn_start
from core.org_delivery import _org_records
from core.state import State
from shared.tools.library.kb import (
    _search_kb,
    _update_claim_status,
    _mark_concept_for_review,
    _kb_register_artifact_as_chunk,
    _create_concept,
)


@pytest.mark.asyncio
async def test_counterexample_review_quarantines_actual_kind_of_scientific_claim(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    bootstrap()
    state = State.new("analysis", tmp_path / "runs", project_id="reviewed-science")
    harness = NodeHarness(node_type="analysis")
    assert _kb_delta_on_turn_start(HookContext(harness, state, [], 1)) is None
    record, _ = state.write_kb(
        "claims",
        {
            "claim_text": "R2 must be close to 1 with three points and two fitted parameters",
            "claim_type": "methodological",
            "confidence": 0.6,
            "scope": "project",
            "scope_dimensions": {"n": 3, "p": 2},
            "orphan_reason": "Real curation failure regression",
        },
        skip_semantic_dedup=True,
    )
    assert record["id"] in {
        r["id"] for r in retrieve(state, "claims", "R2", semantic=False)["records"]
    }
    initial = _kb_delta_on_turn_start(HookContext(harness, state, [], 2))
    assert any(record["claim_text"][:80] in m.content for m in initial)
    updated = await _update_claim_status(
        state,
        record["id"],
        new_status="needs_review",
        reasoning="Counterexample: x=(0,1,2), y=(0,1,100), linear R2 approximately .7575 < .9. Low residual df alone does not imply high R2.",
    )
    assert updated["status"] == "success", updated
    withdrawal = _kb_delta_on_turn_start(HookContext(harness, state, [], 3))
    text = "\n".join(m.content for m in withdrawal)
    assert record["id"] in text and "needs_review" in text and "不作为当前知识" in text
    assert record["claim_text"][:80] not in text
    assert "create_claim(" not in text
    assert retrieve(state, "claims", "R2", semantic=False)["records"] == []
    assert _search_kb_for_context(state, "R2")["claims"] == []
    normal = await _search_kb(state, entity_type="claims", query="R2")
    assert normal["total_matched"] == 0
    queue = await _search_kb(state, entity_type="claims", status_filter="needs_review")
    assert queue["total_matched"] == 1
    assert state.get_kb_record("claims", record["id"])["status"] == "needs_review"
    original = state.get_kb_record("claims", record["id"], revision=record["revision"])
    assert original["claim_text"] == record["claim_text"]
    assert original["status"] == record["status"]


def test_unadopted_hypotheses_are_not_active_knowledge():
    draft = {"scope": "project", "status": "provisional", "adoption": "proposed"}
    assert not is_current(draft)
    assert is_current({**draft, "adoption": "adopted"})


@pytest.mark.asyncio
async def test_concept_condition_review_uses_existing_lifecycle_and_retains_source_history(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    bootstrap()
    state = State.new("analysis", tmp_path / "runs", project_id="concept-review")
    record, _ = state.write_kb(
        "concepts",
        {
            "canonical_name": "low-T bilinear fit estimator",
            "concept_type": "method",
            "description": "Project estimator with an unsupported normalized window",
            "attributes": {"window": "T < 0.8*T_mc"},
            "scope": "project",
        },
        skip_semantic_dedup=True,
    )
    assert retrieve(state, "concepts", "bilinear", semantic=False)["records"]
    artifact = state.save_artifact(
        "analysis_report", "source_condition_check", "Frozen source: T < 0.8 LJ units"
    )
    evidence = await _kb_register_artifact_as_chunk(state, artifact_id=artifact["id"])
    marked = await _mark_concept_for_review(
        state,
        record["id"],
        record["revision"],
        "Frozen source defines T < 0.8 LJ units; normalized window has no conversion source",
        [evidence["chunk_id"]],
    )
    assert marked["status"] == "success", marked
    assert marked["revision"] > record["revision"]
    assert not retrieve(state, "concepts", "bilinear", semantic=False)["records"]
    queue = await _search_kb(state, entity_type="concepts", status_filter="needs_review")
    assert queue["total_matched"] == 1
    assert (
        state.get_kb_record("concepts", record["id"], revision=record["revision"])["attributes"]
        == record["attributes"]
    )
    latest = state.get_kb_record("concepts", record["id"])
    assert latest["review_history"][-1]["reviewed_revision"] == record["revision"]
    assert latest["review_history"][-1]["evidence_ids"] == [evidence["chunk_id"]]
    await _create_concept(
        state,
        record["canonical_name"],
        "method",
        record["description"],
        attributes={"window": "T < 0.8 LJ units"},
        scope="project",
    )
    assert state.get_kb_record("concepts", record["id"])["status"] == "needs_review"


@pytest.mark.asyncio
async def test_concept_review_rejects_stale_version_and_missing_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    bootstrap()
    state = State.new("analysis", tmp_path / "runs", project_id="concept-race")
    concept, _ = state.write_kb(
        "concepts",
        {
            "canonical_name": "estimator",
            "concept_type": "method",
            "description": "Versioned estimator",
            "scope": "project",
        },
        skip_semantic_dedup=True,
    )
    artifact = state.save_artifact("analysis_report", "source_check", "Source discrepancy")
    evidence = await _kb_register_artifact_as_chunk(state, artifact_id=artifact["id"])
    missing = await _mark_concept_for_review(
        state, concept["id"], concept["revision"], "Review source", ["chunk_missing"]
    )
    assert missing["status"] == "error"
    assert state.get_kb_record("concepts", concept["id"])["revision"] == concept["revision"]
    state.update_lifecycle(
        "concepts",
        concept["id"],
        status_change={"to_status": "active"},
        reasoning="Concurrent review",
    )
    before = state.get_kb_record("concepts", concept["id"])
    stale = await _mark_concept_for_review(
        state, concept["id"], concept["revision"], "Review old source", [evidence["chunk_id"]]
    )
    assert stale["status"] == "error" and "revision changed" in stale["error"]
    assert state.get_kb_record("concepts", concept["id"]) == before


@pytest.mark.asyncio
async def test_claim_review_points_to_related_concepts_without_changing_them(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    bootstrap()
    state = State.new("analysis", tmp_path / "runs", project_id="related-review")
    concept, _ = state.write_kb(
        "concepts",
        {
            "canonical_name": "method",
            "concept_type": "method",
            "description": "Stable method identity",
            "scope": "project",
        },
        skip_semantic_dedup=True,
    )
    claim, _ = state.write_kb(
        "claims",
        {
            "claim_text": "A project-specific condition",
            "claim_type": "methodological",
            "confidence": 0.6,
            "scope": "project",
            "concept_ids": [concept["id"]],
            "orphan_reason": "Review fixture",
        },
        skip_semantic_dedup=True,
    )
    reviewed = await _update_claim_status(
        state,
        claim["id"],
        new_status="needs_review",
        reasoning="A source condition requires checking",
    )
    assert reviewed["related_concept_ids_to_check"] == [concept["id"]]
    assert state.get_kb_record("concepts", concept["id"])["status"] == "active"


@pytest.mark.asyncio
async def test_concept_review_preserves_organization_correction_authority():
    class Source:
        def get_kb_record(self, entity, kb_id):
            return {"scope": "org"}

        def update_lifecycle(self, *args, **kwargs):
            raise AssertionError("Must use the organization correction workflow")

    result = await _mark_concept_for_review(
        Source(), "concept_shared", 1, "Review", ["chunk_source"]
    )
    assert result["status"] == "error" and "organization correction" in result["error"]


def test_organization_review_blocks_delivery_and_keeps_valid_negative_knowledge():
    negative = {"id": "claim_negative", "scope": "org", "org_kind": "recipe", "status": "refuted"}
    pending = {**negative, "id": "claim_pending", "status": "needs_review"}
    proposed = {**negative, "id": "claim_proposed", "adoption": "proposed"}

    class Source:
        def list_kb(self, entity):
            return [negative, pending, proposed]

    assert is_current(negative)
    assert [r["id"] for r in _org_records(Source())] == ["claim_negative"]
