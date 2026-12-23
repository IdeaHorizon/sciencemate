"""The actual terminal reply must disclose findings from the same sealed delivery."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.llm import LLMMessage
from core.tool_registry import _REGISTRY, execute as execute_tool
from nodes.experiment import completion_admission
from nodes.experiment.tests.test_060_finish_model_receipt import _state
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tools import capture, delivery_transaction, finish, ledger


def _reply(state, receipt):
    call = {"id": "finished", "type": "function",
            "function": {"name": "finish", "arguments": "{}"}}
    ctx = SimpleNamespace(state=state, messages=[
        LLMMessage(role="assistant", tool_calls=[call]),
        LLMMessage(role="tool", name="finish", tool_call_id="finished", content=json.dumps(receipt)),
    ])
    completion_admission.return_sealed_finish(ctx)
    terminal = state.hook_state.pop("_loop_terminal")
    assert terminal["status"] == "completed"
    assert terminal["requested_by"] == "experiment.finish"
    return terminal["final_text"]


def _sealed_findings(tmp_path, monkeypatch, *, gaps=(), contradictions=()):
    state = _state(tmp_path)
    # Other node tests can import the standalone ``tools.finish`` spelling.
    # Registration then points at that module's globals, not necessarily the
    # package spelling imported above. Inject at the executor actually used by
    # execute_tool so the integration still exercises the registered tool.
    executor_globals = _REGISTRY.executors["finish"].__globals__
    evaluate = executor_globals["evaluate"]
    observations = []

    async def observed(*args, **kwargs):
        observations.append(args[0])
        result = await evaluate(*args, **kwargs)
        result.update(gaps=list(gaps), contradictions=list(contradictions),
                      success_supported=not gaps and not contradictions)
        return result

    # Supply observed findings before the real transaction freezes them. The
    # production hook still validates the actual persisted manifest and receipt.
    monkeypatch.setitem(executor_globals, "evaluate", observed)
    receipt = asyncio.run(execute_tool(
        "finish", state, outcome="partial", summary="One stage is delivered.",
        next_step="Continue the remaining original work.", limitations=["Limited coverage."],
    ))
    assert receipt["status"] == "success", receipt
    assert observations == [state], "The actual registered producer must consume the fixture"
    delivery = delivery_transaction.read_manifest(state)["delivery"]
    assert delivery["gaps"] == list(gaps)
    assert delivery["contradictions"] == list(contradictions)
    return state, receipt


def test_partial_reply_lists_all_twelve_missing_declared_objects_without_rescanning(tmp_path, monkeypatch):
    state = _state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    paths = [_produce(state, led, f"build/result-{i:02d}.txt", b"observed fixture\n") for i in range(5)]
    paths += [state.root / f"build/result-{i:02d}.txt" for i in range(5, 17)]
    receipt = asyncio.run(execute_tool(
        "finish", state, outcome="partial", summary="Only part of the declared objects is verified.",
        deliverables=[{"path": str(path)} for path in paths],
        next_step="Continue the remaining original work.",
    ))
    assert receipt["status"] == "success", receipt
    manifest = delivery_transaction.read_manifest(state)
    raw = json.loads(manifest["artifacts"]["raw_results"]["content"])
    clean = json.loads(manifest["artifacts"]["clean_results"]["content"])
    assert len(raw["declared_deliverables"]) == 17
    assert clean["evaluation"]["required_total"] == 0  # The model did not create a user contract.
    assert len(manifest["delivery"]["gaps"]) == 12
    assert sum(c["passed"] for c in clean["evaluation"]["checks"]
               if c.get("assessment_kind") == "delivery_object") == 5
    before = delivery_transaction.canonical_digest(manifest)

    def forbidden(*args, **kwargs):
        pytest.fail("Formatting a sealed reply must not scan or re-evaluate outputs")

    monkeypatch.setattr(capture, "identity", forbidden)
    monkeypatch.setattr(capture, "snapshot", forbidden)
    monkeypatch.setattr(finish, "evaluate", forbidden)
    monkeypatch.setattr(state, "read_artifact", forbidden)
    text = _reply(state, receipt)
    assert "12" in text and "partial" in text
    for path in paths[5:]:
        assert path.name in text
    assert "missing" in text and "delivery_object" in text
    assert "17 项要求" not in text and "12 项要求" not in text
    assert "Continue the remaining original work." in text
    for artifact_id in receipt["artifact_ids"].values():
        assert artifact_id in text
    assert delivery_transaction.canonical_digest(delivery_transaction.read_manifest(state)) == before


def test_reply_bounds_long_findings_and_keeps_the_complete_artifact_reference(tmp_path, monkeypatch):
    gaps = [{"obligation": f"object-{i:02d}", "kind": "delivery_object", "gap": "path_unavailable",
             "evidence": {"path": "long/" * 2000, "error": "error\n" * 10000}}
            for i in range(13)]
    state, receipt = _sealed_findings(tmp_path, monkeypatch, gaps=gaps)
    text = _reply(state, receipt)
    assert "object-00" in text and "path_unavailable" in text
    assert "object-11" in text and "object-12" not in text
    assert "另有 1 项" in text and "截断" in text
    assert len(text) < 12_000
    assert "delivery.gaps" in text
    for artifact_id in receipt["artifact_ids"].values():
        assert artifact_id in text
    manifest = delivery_transaction.read_manifest(state)
    assert manifest["delivery"]["gaps"] == gaps


def test_reply_discloses_nonfile_gaps_and_contradictions_without_changing_outcome(tmp_path, monkeypatch):
    gaps = [{"name": "formal_input_unavailable", "status": "pending",
             "error": {"code": "input_missing", "reason": "The bound input is absent."}},
            {"name": "run_authority_blocker", "blocker": {
                "code": "binding_missing", "reason": "The original assignment was not received."}}]
    contradictions = [{"name": "jobs_unknown", "job": "owned-nonce", "reason": "Original job exit is unconfirmed."}]
    state, receipt = _sealed_findings(tmp_path, monkeypatch, gaps=gaps, contradictions=contradictions)
    text = _reply(state, receipt)
    for value in ("formal_input_unavailable", "input_missing", "The bound input is absent.",
                  "binding_missing", "The original assignment was not received.",
                  "jobs_unknown", "owned-nonce", "Original job exit is unconfirmed."):
        assert value in text
    assert "partial" in text and "delivery.contradictions" in text
    assert "Continue the remaining original work." in text and "Limited coverage." in text


def test_legacy_list_items_are_disclosed_without_new_manifest_fields(tmp_path, monkeypatch):
    state, receipt = _sealed_findings(tmp_path / "legacy", monkeypatch,
                                    gaps=["legacy missing input", {"legacy_detail": "older schema detail"}])
    text = _reply(state, receipt)
    assert "legacy missing input" in text and "older schema detail" in text


def test_reply_marks_individual_field_truncation_even_below_the_line_limit():
    text = "\n".join(completion_admission._sealed_findings_summary({"gaps": [
        {"name": "long reason", "reason": "x" * 580},
        {"name": "short reason", "reason": "The input is absent."},
    ]}))
    assert text.count("截断") == 1
    assert "The input is absent." in text
    assert "delivery.gaps" in text


def test_empty_findings_do_not_invent_requirements(tmp_path):
    # No new fields are required in an existing ExperimentDeliveryV1 envelope.
    state = _state(tmp_path)
    receipt = asyncio.run(execute_tool("finish", state, outcome="success", summary="Self-test passed."))
    assert receipt["status"] == "success", receipt
    text = _reply(state, receipt)
    assert "success" in text and "Self-test passed." in text
    assert "delivery.gaps" not in text and "delivery.contradictions" not in text
    for artifact_id in receipt["artifact_ids"].values():
        assert artifact_id in text
