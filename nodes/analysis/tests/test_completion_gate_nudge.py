"""completion gate mid-run nudge：缺 required / validate 未过时催促。"""
from __future__ import annotations
import json

from core.artifact_capabilities import save_typed_artifact
from core.harness import NodeHarness
from core.loop_hooks import HookContext
from core.state import State
import nodes.analysis.hooks as hyp_hooks
import pytest


def _make_ctx(tmp_path, *, turn: int = 12, max_turns: int = 40) -> HookContext:
    state = State.new(node_type="hypothesis", base_dir=tmp_path)
    harness = NodeHarness(
        node_type="hypothesis",
        max_turns=max_turns,
        required_outputs=[
            "research_state",
            "pre_registration",
            "research_plan",
            "hypothesis_innovation_report",
            "analysis_research_overview",
        ],
    )
    return HookContext(
        state=state,
        harness=harness,
        turn=turn,
        messages=[],
        tool_call_records=[],
    )


def _save_required(state: State, *, include_validation: dict | None = None) -> None:
    save_typed_artifact(
        state,
        artifact_type="research_state",
        name="v1",
        content="# rs",
        metadata={"version": 1, "verdict": "continue", "hypotheses": []},
    )
    for t, name in (
        ("pre_registration", "Prereg"),
        ("research_plan", "Plan"),
        ("hypothesis_innovation_report", "HIF"),
        ("analysis_research_overview", "Overview"),
    ):
        state.save_artifact(t, name, f"# {name}", metadata={})
    if include_validation is not None:
        state.save_artifact(
            "analysis_output_validation",
            "Output_Validation",
            "# validation",
            metadata=include_validation,
        )


def test_nudge_when_audits_exist_but_required_missing(tmp_path) -> None:
    ctx = _make_ctx(tmp_path, turn=12)
    ctx.state.save_artifact(
        "hypothesis_conclusion_audit", "Conclusion_Audit", "# audit", metadata={},
    )
    ctx.state.save_artifact(
        "hypothesis_innovation_report", "HIF", "# hif", metadata={},
    )
    ctx.state.save_artifact(
        "pre_registration", "Prereg", "# draft", metadata={},
    )

    note = hyp_hooks._completion_gate_debt_nudge(ctx)
    assert note is None
    assert hyp_hooks._missing_outputs_nudge_on_turn_start(ctx) is None


def test_nudge_when_required_ok_but_validate_failed(tmp_path) -> None:
    ctx = _make_ctx(tmp_path, turn=20)
    _save_required(
        ctx.state,
        include_validation={
            "passed": False,
            "failed_checks": ["research_plan_complete"],
        },
    )

    note = hyp_hooks._completion_gate_debt_nudge(ctx)
    assert note is None
    assert ctx.state.read_artifact("analysis_output_validation__Output_Validation")["metadata"]["passed"] is False


def test_no_nudge_when_gate_closed(tmp_path) -> None:
    ctx = _make_ctx(tmp_path, turn=25)
    _save_required(
        ctx.state,
        include_validation={"passed": True, "failed_checks": []},
    )

    assert hyp_hooks._completion_gate_debt_nudge(ctx) is None
    assert hyp_hooks._missing_outputs_nudge_on_turn_start(ctx) is None


def test_no_nudge_too_early_without_progress(tmp_path) -> None:
    ctx = _make_ctx(tmp_path, turn=2)
    assert hyp_hooks._completion_gate_debt_nudge(ctx) is None


def test_late_run_nudge_even_without_progress(tmp_path) -> None:
    ctx = _make_ctx(tmp_path, turn=36, max_turns=40)
    note = hyp_hooks._completion_gate_debt_nudge(ctx)
    assert note is None


@pytest.mark.asyncio
async def test_end_observation_rechecks_current_state_after_old_success(tmp_path, monkeypatch):
    ctx = _make_ctx(tmp_path)
    ctx.harness.node_type = "analysis"
    _save_required(ctx.state, include_validation={"passed": True, "failed_checks": []})
    calls = []

    async def observe(state, **kwargs):
        calls.append(state)
        return {"passed": False, "failed_checks": ["changed_evidence"], "artifact_id": "fresh"}

    from nodes.analysis.tools import output_validator
    monkeypatch.setattr(output_validator, "_validate_analysis_outputs", observe)
    await hyp_hooks._auto_validation_on_end(ctx, None)
    assert calls == [ctx.state]
    event = json.loads(ctx.state.transcript_path.read_text().splitlines()[-1])
    assert event["passed"] is False
    assert event["workflow_blocking"] is False


@pytest.mark.asyncio
async def test_unavailable_end_diagnostic_is_unverified_and_does_not_reject_work(tmp_path, monkeypatch):
    ctx = _make_ctx(tmp_path)
    ctx.harness.node_type = "analysis"
    _save_required(ctx.state)

    async def unavailable(*args, **kwargs):
        raise OSError("diagnostic source unavailable")

    from nodes.analysis.tools import output_validator
    monkeypatch.setattr(output_validator, "_validate_analysis_outputs", unavailable)
    await hyp_hooks._auto_validation_on_end(ctx, None)
    event = json.loads(ctx.state.transcript_path.read_text().splitlines()[-1])
    assert event["status"] == "unverified"
    assert event["workflow_blocking"] is False
    assert "passed" not in event
