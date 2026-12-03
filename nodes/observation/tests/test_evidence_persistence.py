"""Real artifact persistence keeps raw work while withholding invented confirmation."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.bootstrap import bootstrap
from core.state import State
from shared.tools.builtin import _save_artifact
from nodes.observation.tools import observation_contract as contract


@pytest.fixture
def state(tmp_path):
    bootstrap()
    return State.new(node_type="observation", base_dir=tmp_path)


def _save(state, metadata):
    result = asyncio.run(_save_artifact(state, "observation_log", "raw", content="Original adverse observation: -7", metadata=metadata))
    assert result["status"] == "success", result
    return state.read_artifact(result["id"])


def test_missing_mode_and_bad_counts_do_not_discard_evidence(state):
    record = _save(state, {"coverage": {"n_screened": 1, "n_included": 2, "n_excluded": 3}})
    assert record["content"] == "Original adverse observation: -7"
    quality = record["metadata"]["quality_observations"]
    assert quality["passed"] is False
    assert quality["workflow_blocking"] is False
    assert "mode" in quality["reasons"]
    assert "coverage_arithmetic" in quality["reasons"]


def test_fake_confirmatory_sources_are_preserved_only_as_claims(state):
    metadata = {"mode": "confirmatory", "search_protocol": {"frozen_ref": "invented"},
                "closure_discharges": {"Q1#1": {"status": "discharged", "evidence": "invented"}},
                "measured_metrics": {"effect": {"status": "measured", "value": 9}}}
    record = _save(state, metadata)
    saved = record["metadata"]
    assert saved["closure_discharges"] == {}
    assert saved["measured_metrics"] == {}
    assert saved["claimed_confirmatory_fields"]["measured_metrics"]["effect"]["value"] == 9
    assert saved["quality_observations"]["passed"] is False
    assert saved["source_bindings"] == {}
    from core.prereg_commitments import declared_discharges, declared_measurements
    assert declared_discharges(state) == {}
    assert declared_measurements(state) == {}


def test_actual_source_identity_is_bound_without_claiming_scientific_verification(state, monkeypatch):
    from core import prereg_commitments as commitments
    item = SimpleNamespace(key="ACTUAL_CLAIM")
    monkeypatch.setattr(commitments, "frozen_questions", lambda state: {"Q1": SimpleNamespace(closure=[item], metrics={})})
    protocol = state.save_artifact("search_protocol", "selection", "Actual selection scope")
    state.mark_frozen(protocol["id"])
    source = state.save_artifact("observation_results", "records", "subject,value\na,-7\n")
    source_record = state.read_artifact(source["id"])
    record = _save(state, {"mode": "confirmatory", "search_protocol": {"frozen_ref": protocol["id"]},
                          "closure_discharges": {"ACTUAL_CLAIM": {"status": "discharged", "evidence": source["id"]}}})
    saved = record["metadata"]
    assert "ACTUAL_CLAIM" in saved["closure_discharges"]
    receipt = saved["source_bindings"]["closure_discharges.ACTUAL_CLAIM"][0]
    assert receipt["content_hash"] == source_record["content_hash"]
    assert receipt["produced_by_node_type"] == "observation"
    assert receipt["scope"] == "source_identity_only"
    assert receipt["scientific_support"] == "not_evaluated"
    assert saved["quality_observations"]["scientific_support"] == "not_evaluated"
    assert "verified" not in saved["closure_discharges"]["ACTUAL_CLAIM"]


def test_wrong_source_hash_cannot_be_counted_as_actual_confirmation(state, monkeypatch):
    from core import prereg_commitments as commitments
    monkeypatch.setattr(commitments, "frozen_questions", lambda state: {"Q1": SimpleNamespace(closure=[SimpleNamespace(key="C")], metrics={})})
    protocol = state.save_artifact("search_protocol", "selection", "scope")
    state.mark_frozen(protocol["id"])
    source = state.save_artifact("observation_results", "records", "a,b\n1,2\n")
    saved = _save(state, {"mode": "confirmatory", "search_protocol": {"frozen_ref": protocol["id"]},
                          "closure_discharges": {"C": {"status": "discharged", "evidence": source["id"], "source_hash": "forged"}}})["metadata"]
    assert saved["closure_discharges"] == {}
    assert "source_hash conflicts" in saved["quality_observations"]["source_observations"]["closure_discharges.C"]


def test_freeze_observations_preserve_claims_and_failed_status(state):
    record = _save(state, {"closure_discharges": {"C": {"status": "discharged", "evidence": "missing"}}})
    result = contract._observation_log_freeze_gate(state, "observation_log__raw", record)
    assert not result.get("failures")
    assert result["derived"]["quality_observations"]["passed"] is False
    assert result["derived"]["claimed_confirmatory_fields"]["closure_discharges"]["C"]["evidence"] == "missing"


def test_freeze_does_not_silently_rebind_a_changed_source(state, monkeypatch):
    from core import prereg_commitments as commitments
    monkeypatch.setattr(commitments, "frozen_questions", lambda state: {"Q1": SimpleNamespace(closure=[SimpleNamespace(key="C")], metrics={})})
    protocol = state.save_artifact("search_protocol", "selection", "scope")
    state.mark_frozen(protocol["id"])
    source = state.save_artifact("observation_results", "records", "a,b\n1,2\n")
    record = _save(state, {"mode": "confirmatory", "search_protocol": {"frozen_ref": protocol["id"]},
                          "closure_discharges": {"C": {"status": "discharged", "evidence": source["id"]}}})
    original_hash = record["metadata"]["source_bindings"]["closure_discharges.C"][0]["content_hash"]
    state.save_artifact("observation_results", "records", "a,b\n1,99\n")
    result = contract._observation_log_freeze_gate(state, "observation_log__raw", record)
    derived = result["derived"]
    assert derived["closure_discharges"] == {}
    assert "source content changed" in derived["quality_observations"]["source_observations"]["closure_discharges.C"]
    assert record["metadata"]["source_bindings"]["closure_discharges.C"][0]["content_hash"] == original_hash


def test_unparseable_optional_field_preserves_the_log_without_confirming_a_discharge(state):
    result = asyncio.run(_save_artifact(state, "observation_log", "bad", content="Preservable prose", metadata={"closure_discharges": ["C"]}))
    assert result["status"] == "success"
    record = state.read_artifact(result["id"])
    assert record["content"] == "Preservable prose"
    metadata = record["metadata"]
    assert not metadata.get("closure_discharges")
    [observation] = metadata["unparsed_optional_fields"]
    assert (observation["field"], observation["value"], observation["status"]) == ("closure_discharges", ["C"], "unverified")
    assert metadata["quality_observations"]["passed"] is False
