"""A committed continuation and a recoverable archive have different coverage."""

import json

import pytest

from core import summarizer as sm
from core import summary_policy
from core.context_lifecycle import InputBudget
from core.harness import NodeHarness
from core.llm import LLMResponse
from core.state import State
from tests.test_context_minimal_regressions import Summary, history


def test_summary_budget_grows_with_actual_new_input_and_stays_bounded(tmp_path):
    h = NodeHarness(node_type="writing")
    state = State.new(node_type="writing", base_dir=tmp_path)
    ctx = sm.SummarizerContext(h, state, [], 150000, None)
    small = summary_policy.SummaryPlan.measure(ctx, "one observation", None)
    large = summary_policy.SummaryPlan.measure(ctx, "one observation. " * 40000, None)
    assert small.target == 2000 < large.target < large.budget <= large.limit
    state.hook_state["_summary_reasoning_tokens"] = 8000
    constrained = summary_policy.SummaryPlan.measure(ctx, "text " * 120000, None)
    assert constrained.target < large.target
    assert constrained.budget >= 8000 + constrained.target


@pytest.mark.asyncio
async def test_unchanged_truncated_material_is_archived_without_another_call(tmp_path):
    state = State.new(node_type="writing", base_dir=tmp_path)
    h = NodeHarness(node_type="writing")
    calls = []

    class Truncated:
        async def chat(self, messages, **kwargs):
            calls.append(kwargs["max_tokens"])
            return LLMResponse("", [], "length", {})

    messages = history()
    ctx = sm.SummarizerContext(h, state, messages, sm.estimate_tokens(messages), Truncated(), 634)
    await sm._strategy_llm(ctx)
    assert len(calls) == 2 and calls[1] > calls[0]
    ctx.turn = 635
    await sm._strategy_llm(ctx)
    assert len(calls) == 2 and ctx.summary_failure == "truncated"
    state.hook_state["_ctx_binding"] = ["new deployment"]
    await sm._strategy_llm(ctx)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_archiving_after_a_good_ledger_keeps_its_coverage_and_fallback_reference(tmp_path):
    state = State.new(node_type="writing", base_dir=tmp_path)
    h = NodeHarness(node_type="writing")
    before = history()
    after = await sm.run_summarizer(h, state, before, Summary(), 465, sm.estimate_tokens(before))
    status = state.hook_state["_summary_coverage"]
    assert status["accepted_turn"] == 465
    previous = status["history_ref"]
    snapshot = summary_policy.commit(state, after, after, 634, "oversized_ledger", "receipt")
    assert snapshot["accepted_turn"] == 465 and snapshot["history_ref"] == previous
    assert snapshot["last_fallback_turn"] == 634 and snapshot["fallback_ref"] == "receipt"
    assert json.loads(json.dumps(status)) == snapshot


def test_reported_budget_and_trigger_share_the_same_constraint(tmp_path):
    state = State.new(node_type="writing", base_dir=tmp_path)
    h = NodeHarness(node_type="writing", max_context_tokens=1_000_000, max_output_tokens=12000)
    for limit, cause, budget in (
        (1_000_000, "configured_ratio", 900000),
        (256000, "provider_limit", 230400),
        (150000, "reply_reserve", 133500),
    ):
        state.hook_state[sm.PROVIDER_HARD_CAP_KEY] = limit
        measured = InputBudget.measure(h, state)
        report = sm.context_window_report(h, state, [])
        assert measured.tokens == report["input_limit"] == budget
        assert measured.constraint == report["budget_constraint"] == cause
        assert report["safety_margin"] == sm.presend_margin(limit)
