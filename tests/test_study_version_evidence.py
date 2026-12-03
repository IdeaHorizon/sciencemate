"""The same version and scope survive edits, restarts, and cross-section manuscript review."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.ledger import workspace_store
from core.state import State
from core.study_history import history_index, pinned_protocol
from nodes.analysis.tools.research_state import _update_research_state
from nodes.writing.tools.w_study_claims import protocol_source_candidates, study_passages
from shared.tools.builtin import _read_artifact
from shared.tools.library.artifacts_extra import _record_prospective_test


def save(store, text, timestamp="2026-12-01"):
    return store.save(artifact_id="research_plan__study", artifact_type="research_plan", name="study",
                      content=text, metadata={}, directory=store.root/"plan", created_at=timestamp,
                      provenance={}, produced_by_node_type="analysis", produced_by_run_id="r",
                      by_node="analysis", by_run="r")


def test_concurrent_plans_restore_exact_bytes_without_a_run_cache_or_git(tmp_path):
    def write(n):
        return save(workspace_store(tmp_path), f"plan {n}")
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(write, range(12)))
    store = workspace_store(tmp_path)
    assert sorted(r["version"] for r in records) == list(range(1, 13))
    head = store.head("research_plan__study")
    store.abs_path(head).write_text("an unrecorded edit")
    assert {r["content"] for r in store.versions(head.artifact_id)} == {f"plan {n}" for n in range(12)}
    with pytest.raises(ValueError, match="changed"):
        store.freeze(head.artifact_id, metadata_patch={}, by_run="r", by_node="analysis")


@pytest.mark.asyncio
async def test_scoped_commitment_is_idempotent_and_keeps_its_original_rule(tmp_path):
    state = State.new(node_type="analysis", base_dir=tmp_path/"runs")
    aid = state.save_artifact("pre_registration", "holdout", "Compare MAE on held-out sites.")["id"]
    record = state.read_artifact(aid)
    args = dict(artifact_id=aid, version=record["version"], content_hash=record["content_hash"],
                test_scope="held-out sites C and D", analysis_rule="paired difference in MAE",
                prior_data_access="The authors report having accessed sites A and B only.")
    result = await _record_prospective_test(state, **args)
    assert result["status"] == "success", result
    original = history_index(state)[0]
    assert original["test_recorded_at_pin"]["test_scope"] == args["test_scope"]
    assert original["local_version_pinned_at"] and "registration_reference" not in original["source_declarations"]
    assert (await _record_prospective_test(state, **args))["already_frozen"]
    assert (await _record_prospective_test(state, **{**args, "analysis_rule": "median"}))["status"] == "error"
    state.save_artifact("pre_registration", "holdout", "The revised plan uses RMSE.", amendment_reason="revision")
    state.save_artifact("pre_registration", "holdout", "The final exploratory plan uses log-RMSE.")
    assert state.latest_frozen_artifact(aid)["version"] == 1
    assert (await _record_prospective_test(state, **args))["status"] == "error"
    selector = {"artifact_id": aid, "version": 1, "sha256": record["content_hash"]}
    assert pinned_protocol(state, selector)[1]["content"] == record["content"]
    reread = await _read_artifact(state, aid, version=1)
    assert reread["study_version"] == original
    assert (await _update_research_state(state, verdict="continue"))["n_hypotheses"] == 0


def test_same_archive_can_contain_different_studies(tmp_path):
    for name in ["jit/preregistration_draft.md", "router/preregistration.md"]:
        p = tmp_path / "sources" / name
        p.parent.mkdir(parents=True)
        p.write_text(name)
    assert len(protocol_source_candidates(tmp_path)) == 2
    result = study_passages(["Three preregistered hypotheses.", "Results.",
                             "The design draft was not frozen. An independent replication is needed."])
    assert {r["page"] for r in result["registration_and_timing"]} == {1, 3}
    assert result["independent_validation"][0]["page"] == 3


@pytest.mark.asyncio
async def test_working_hypotheses_and_description_only_questions_remain_distinct(tmp_path):
    from shared.tools.library.kb import project_research_state_to_kb
    state = State.new(node_type="analysis", base_dir=tmp_path/"runs", project_id="working")
    meta = {"version": 1, "hypotheses": [
        {"id": "H1", "status": "inconclusive", "proposition": "Samples from basin B have a larger mean."},
        {"id": "Q2", "status": "inconclusive", "note": "Describe the sample."}]}
    first = await project_research_state_to_kb(state, {"metadata": meta})
    second = await project_research_state_to_kb(state, {"metadata": meta})
    claim = state.list_kb("claims")[0]
    assert claim["working_study_scope"] == "working"
    assert not claim.get("prereg_chunk_id")
    assert len(state.list_kb("claims")) == 1
    assert first[0]["claim_id"] == second[0]["claim_id"]
    assert first[1]["reason"] == "no_proposition"


@pytest.mark.asyncio
async def test_native_protocol_file_is_recorded_without_copying_ids_or_freezing_by_hand(tmp_path):
    state = State.new(node_type="analysis", base_dir=tmp_path/"runs")
    src = state.root/"existing-protocol.md"
    src.write_bytes(b"Holdout protocol\r\nSite C is reserved.\r\n")
    request = {"protocol_path": src.name, "test_scope": "site C", "analysis_rule": "paired MAE"}
    first = await _record_prospective_test(state, **request)
    assert first["status"] == "success", first
    repeated = await _record_prospective_test(state, **request)
    assert repeated.get("already_frozen") and repeated["content_hash"] == first["content_hash"]
    assert len(state.artifact_versions(first["artifact_id"])) == 1
    second = await _record_prospective_test(state, **{**request, "analysis_rule":"paired RMSE"})
    assert second.get("version") == 2, second
    assert state.artifact_versions(first["artifact_id"])[0]["metadata"]["selected_test"]["analysis_rule"] == "paired MAE"
    assert src.read_bytes().endswith(b"reserved.\r\n")
    other = await _record_prospective_test(state, **{**request, "test_id":"secondary"})
    assert other["artifact_id"] != first["artifact_id"]
