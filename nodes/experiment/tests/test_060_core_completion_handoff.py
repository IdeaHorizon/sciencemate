"""Experiment v3 completion admission through the actual Core finalizer."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.agent_loop import LoopResult
from core.executor import finalize_run
from core.loader import load_harness
from core.project_bootstrap import ensure_project_worktree
from core.state import State
from nodes.experiment.tools import contract_audit
from nodes.experiment.tools import delivery_transaction as tx
from nodes.experiment.tools import ledger


def _state(
    tmp_path: Path,
    *,
    project_worktree: Path | None = None,
) -> tuple[State, ledger.Ledger]:
    state = State.new(
        node_type="experiment",
        base_dir=tmp_path / "runs",
        project_id="p",
        session_id="owner",
        project_worktree=project_worktree,
    )
    led = ledger.open_ledger(state, write=True, bootstrap=True)
    ledger.mark_bootstrap_ready(state)
    assert ledger.v3_active(state)
    return state, led


def _manifest(state: State, *, outcome: str = "success") -> dict:
    delivery = {
        "schema": tx.DELIVERY_SCHEMA,
        "delivery_id": tx.delivery_id(state),
        "delivery_owner": "finish",
        "scope": "operation",
        "scope_status": "resolved",
        "outcome": outcome,
        "execution_status": "attempted",
        "result_status": "delivered" if outcome == "success" else "unavailable",
        "summary": f"operation ended {outcome}",
        "gaps": [],
        "contradictions": [],
        "formal_input": {"status": "none", "binding": None, "error": None},
        "limitations": [],
        "external_job_refs": [],
        "next_step": None,
        "blocker": {"blocker_id": "missing-input", "summary": "upstream unavailable"}
        if outcome == "blocked" else None,
    }
    names = tx.deterministic_names(state)
    raw_id = tx.artifact_id("raw_results", names["raw_results"])
    return tx.build_manifest(
        state,
        delivery=delivery,
        contents={
            "raw_results": json.dumps(
                {"delivery": delivery, "files": []}, sort_keys=True,
            ),
            "clean_results": json.dumps(
                {"delivery": delivery, "raw_results_artifact_id": raw_id},
                sort_keys=True,
            ),
            "experiment_log": (
                "# Experiment delivery\n\n"
                f"Operation ended {outcome}.\n"
            ),
        },
    )


def _finalize(state: State) -> dict:
    result = LoopResult(
        final_text="model stopped",
        turns=1,
        tool_calls=[],
        messages=[],
        status="completed",
        terminal_cause="model_finished",
    )
    from core.bootstrap import bootstrap
    bootstrap()
    return asyncio.run(
        finalize_run(state, load_harness("experiment"), result, llm=None),
    )


def _assert_observed_without_admission_gate(state: State, summary: dict, code: str) -> None:
    assert summary["status"] == "completed", summary
    assert summary["node_task_outcome"] is None
    assert summary["completion_admission"]["disposition"] == "allow"
    assert summary["completion_admission"]["facts"]["audit"]["error_code"] == code
    assert (state.root / "summary.json").exists()
    records = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert any(row["event"] == "run_end" for row in records)


def test_exact_sealed_success_is_a_positive_completion_control(tmp_path: Path) -> None:
    state, led = _state(tmp_path)
    tx.settle_delivery(state, led, _manifest(state, outcome="success"))

    audit = contract_audit.audit_experiment_delivery(state)
    summary = _finalize(state)

    assert audit["passed"] is True, audit
    assert audit["outcome"] == "success"
    assert summary["status"] == "completed", summary


def test_frozen_trio_without_finish_commit_must_not_complete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, led = _state(tmp_path)
    real_append_once = led.append_once

    def interrupt_finish(kind: str, key: str, **payload):
        if kind == "finish":
            raise OSError("injected post-freeze pre-finish interruption")
        return real_append_once(kind, key, **payload)

    monkeypatch.setattr(led, "append_once", interrupt_finish)
    with pytest.raises(tx.DeliveryTransactionError, match="post-freeze pre-finish") as caught:
        tx.settle_delivery(state, led, _manifest(state, outcome="failed"))
    assert caught.value.code == "closure_ledger_persist_failed"
    assert caught.value.facts["checkpoint"] == "ledger_commit"
    assert caught.value.facts["commit_visibility"] == "unknown"
    assert caught.value.facts["frozen_artifacts_preserved"] is True
    assert isinstance(caught.value.__cause__, OSError)

    audit = contract_audit.audit_experiment_delivery(state)
    assert audit["passed"] is False, audit
    assert audit["error_code"] == "closure_manifest_not_committed"
    assert set(item["type"] for item in state.list_artifacts()) == set(tx.TRIO)
    assert all(
        state.artifact_head(item["id"]).frozen
        for item in state.list_artifacts()
    )

    _assert_observed_without_admission_gate(state, _finalize(state), audit["error_code"])


def test_drifted_frozen_delivery_head_must_not_complete(tmp_path: Path) -> None:
    state, led = _state(tmp_path)
    sealed = tx.settle_delivery(
        state, led, _manifest(state, outcome="failed"),
    )
    manifest = tx.read_manifest(state)
    assert manifest is not None
    raw_id = sealed["artifact_ids"]["raw_results"]
    spec = manifest["artifacts"]["raw_results"]
    state.mark_frozen(raw_id, metadata_patch=spec["metadata"])
    assert contract_audit.audit_experiment_delivery(state)["passed"]
    amended = state.save_artifact("raw_results", spec["name"], spec["content"] + "\n",
                                  metadata=spec["metadata"], amendment_reason="Corrected raw result")
    state.mark_frozen(raw_id, expected_version=amended["version"])

    audit = contract_audit.audit_experiment_delivery(state)
    assert audit["passed"] is False, audit
    assert audit["error_code"] == "closure_head_mismatch"
    assert audit["facts"]["artifact_type"] == "raw_results"

    _assert_observed_without_admission_gate(state, _finalize(state), audit["error_code"])


def test_project_workspace_change_without_delivery_must_not_complete(
    tmp_path: Path,
) -> None:
    project = ensure_project_worktree("core-completion-handoff")
    assert project is not None
    state, _led = _state(tmp_path, project_worktree=project)
    (Path(state.workspace_root) / "note.txt").write_text(
        "work exists, but ExperimentDeliveryV1 does not\n",
        encoding="utf-8",
    )

    audit = contract_audit.audit_experiment_delivery(state)
    assert audit["passed"] is False, audit
    assert audit["error_code"] == "closure_manifest_missing"
    assert state.list_artifacts(own_only=True) == []

    summary = _finalize(state)
    assert summary["missing_required_outputs"] == []
    assert "delivery_empty" not in summary
    assert summary["artifact_output_observation"]["workflow_blocking"] is False
    _assert_observed_without_admission_gate(state, summary, audit["error_code"])


@pytest.mark.parametrize("outcome", ["failed", "partial", "blocked", "cancelled"])
def test_complete_delivery_does_not_claim_the_task_succeeded(tmp_path: Path, outcome: str) -> None:
    state, led = _state(tmp_path)
    tx.settle_delivery(state, led, _manifest(state, outcome=outcome))
    from core.task_outcome import record_task_outcome
    record_task_outcome(state, outcome, reported_by="experiment.finish")
    audit = contract_audit.audit_experiment_delivery(state)
    assert audit["passed"], audit
    summary = _finalize(state)
    assert summary["status"] == ("blocked" if outcome == "blocked" else "incomplete")
    assert summary["node_task_outcome"]["outcome"] == outcome
    assert summary["completion_admission"]["disposition"] == "allow"


@pytest.mark.parametrize("phase", ["absent", "initializing", "terminal"])
def test_real_finalizer_can_report_without_finish_or_a_protocol_seal(tmp_path, phase):
    state, led = _state(tmp_path)
    if phase == "absent":
        (ledger.ledger_dir(state) / ledger._READY).unlink()
        (ledger.ledger_dir(state) / ledger._META).unlink()
    elif phase == "initializing":
        (ledger.ledger_dir(state) / ledger._READY).unlink()
    else:
        led.append("intent", nonce="known-job", scheduler="slurm", output_root="results")
        led.append("job_bound", nonce="known-job", external_id="job-42")
        led.append("job_terminal", nonce="known-job", derived_state="COMPLETED", exit_code=0)
    summary = _finalize(state)
    assert summary["status"] == "completed"
    assert summary["completion_admission"]["disposition"] == "allow"
    assert summary["node_task_outcome"] is None
    assert summary["completion_admission"]["facts"]["quality_status"] == "unverified"
    assert (state.root / "summary.json").exists()
    assert tx.read_manifest(state) is None
    assert not state.hook_state["_completion_admission"].get("reentries")


def test_actual_finalizer_keeps_new_job_owner_even_after_a_sealed_delivery(tmp_path):
    state, led = _state(tmp_path)
    tx.settle_delivery(state, led, _manifest(state, outcome="success"))
    led.append("intent", nonce="new-job", scheduler="slurm", output_root="new-results")
    led.append("job_bound", nonce="new-job", external_id="second-job")
    summary = _finalize(state)
    assert summary["status"] == "suspended"
    decision = summary["completion_admission"]
    assert decision["code"] == "experiment_live_or_unknown_effect"
    job = decision["facts"]["effects"]["jobs"][0]
    assert job["nonce"] == "new-job" and job["external_id"] == "second-job"
    assert not (state.root / "summary.json").exists()
    checkpoint = json.loads((state.root / "messages_checkpoint.json").read_text())
    assert checkpoint["hook_state"]["_completion_admission"]["suspended"] is True


@pytest.mark.asyncio
async def test_normal_loop_can_finish_a_report_without_an_extra_model_turn(tmp_path):
    from dataclasses import replace
    from unittest.mock import AsyncMock, MagicMock
    from core.agent_loop import run_loop
    from core.bootstrap import bootstrap
    from core.llm import LLMMessage, LLMResponse
    bootstrap()
    state, _ = _state(tmp_path)
    harness = replace(load_harness("experiment"), max_turns=1,
                      loop_hooks=["experiment_live_effect_unsettled"], kb_query="_disable")
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=LLMResponse(content="现有记录与局限已报告。", tool_calls=[],
                                                finish_reason="stop", usage={"total_tokens": 10}))
    result = await run_loop(harness, state, [LLMMessage(role="user", content="报告现有结果")], llm)
    summary = await finalize_run(state, harness, result, llm=None)
    assert llm.chat.call_count == 1
    assert summary["status"] == "completed" and summary["node_task_outcome"] is None
    assert summary["completion_admission"]["facts"]["quality_status"] == "unverified"
    assert "现有记录与局限" in summary["final_text_preview"]
    assert not state.hook_state["_completion_admission"].get("reentries")


@pytest.mark.parametrize("outcome,expected_status", [("success", "completed"), ("partial", "incomplete")])
def test_an_independent_task_outcome_survives_missing_delivery_seal(tmp_path, outcome, expected_status):
    from core.task_outcome import record_task_outcome
    state, _ = _state(tmp_path)
    record_task_outcome(state, outcome, detail="Actual inspection outcome", reported_by="inspection_tool")
    summary = _finalize(state)
    assert summary["status"] == expected_status
    assert summary["node_task_outcome"]["outcome"] == outcome
    assert summary["completion_admission"]["facts"]["quality_status"] == "unverified"
    assert tx.read_manifest(state) is None



def test_large_optional_source_audit_is_preserved_without_becoming_a_completion_gate(tmp_path, monkeypatch):
    import hashlib
    state, _ = _state(tmp_path)
    audit = {"passed": False, "applicable": True, "status": "failed",
             "error_code": "many_source_findings", "reason": "Observed source gaps",
             "current_output_source": {"status": "invalidated", "findings": [
                 {"code": "source_changed", "path": f"results/{index}.dat", "evidence": "x" * 1000}
                 for index in range(250)]}}
    assert len(json.dumps(audit)) > 128 * 1024
    from core.bootstrap import bootstrap
    from core.loop_hooks import get_loop_hook
    bootstrap()
    provider = get_loop_hook("experiment_delivery_completion").on_completion_admission
    active_auditor = provider.__globals__["contract_audit"]
    monkeypatch.setattr(active_auditor, "audit_experiment_delivery", lambda _: audit)
    summary = _finalize(state)
    assert summary["status"] == "completed" and summary["node_task_outcome"] is None
    decision = summary["completion_admission"]
    assert decision["disposition"] == "allow"
    assert len(json.dumps(decision).encode()) < 20 * 1024
    facts = decision["facts"]
    assert facts["audit"]["current_output_source"]["finding_count"] == 250
    stored = facts["observation"]
    body = Path(stored["path"]).read_bytes()
    assert hashlib.sha256(body).hexdigest() == stored["sha256"]
    assert len(body) > 128 * 1024
    assert json.loads(body)["audit"] == audit
    assert not state.hook_state["_completion_admission"].get("reentries")


def test_optional_observation_storage_failure_never_holds_an_ended_run(tmp_path):
    state, _ = _state(tmp_path)
    obstacle = state.root / "observations"
    obstacle.write_text("An existing file; preserve it.")
    summary = _finalize(state)
    assert summary["status"] == "completed" and summary["node_task_outcome"] is None
    assert summary["completion_admission"]["facts"]["observation"]["status"] == "unavailable"
    assert obstacle.read_text() == "An existing file; preserve it."


def test_many_real_unknown_effects_keep_owner_with_bounded_completion_facts(tmp_path):
    state, led = _state(tmp_path)
    for index in range(40):
        led.append("intent", nonce=f"unknown-{index}", scheduler="slurm", output_root=f"results/{index}")
        led.append("job_unknown", nonce=f"unknown-{index}", reason="x" * 4000)
    summary = _finalize(state)
    assert summary["status"] == "suspended"
    decision = summary["completion_admission"]
    assert decision["code"] == "experiment_live_or_unknown_effect"
    assert len(json.dumps(decision).encode()) < 20 * 1024
    assert decision["facts"]["effects"]["job_count"] == 40
    assert len(decision["facts"]["effects"]["jobs"]) == 5
    assert decision["facts"]["effects"]["ledger_identity"]["sha256"]
    stored = json.loads(Path(decision["facts"]["observation"]["path"]).read_text())
    assert len(stored["effects"]["jobs"]) == 40
    assert not (state.root / "summary.json").exists()
