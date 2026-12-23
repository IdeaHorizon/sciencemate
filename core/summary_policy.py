"""Request-local summary sizing and committed coverage, independent of model prose."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class SummaryPlan:
    target: int
    minimum: int
    budget: int
    limit: int

    @classmethod
    def measure(cls, ctx, material, prior):
        from . import summarizer as sm
        from .work_progress import REVISION_KEY

        hooks = getattr(ctx.state, "hook_state", {})
        ledger = hooks.get(REVISION_KEY) or {}
        pending = [
            row
            for row in ledger.get("issues", {}).values()
            if row["status"] not in {"verified", "rebutted"}
        ]
        base = max(500, ctx.harness.summarizer.target_tokens)
        reasoning = hooks.get("_summary_reasoning_tokens")
        if type(reasoning) is not int or reasoning < 0:
            reasoning = 0
        limit = 16384  # The independent summarization client has its own output budget.
        # Budget one token per sixteen input tokens for the narrative. Open
        # checks and the previous continuation reserve space independently.
        size = min(ctx.estimated_tokens, sm.estimate_text_tokens(material))
        demand = sm.estimate_text_tokens(json.dumps(pending, ensure_ascii=False)) if pending else 0
        growth = size // 16 + demand
        prior_cost = sm.estimate_text_tokens(prior) if prior else 0
        capacity = max(base, (limit - max(reasoning, base)) // 2)
        target = min(capacity, max(base, growth, prior_cost))
        minimum = min(limit, max(4096, target))
        budget = min(limit, max(minimum, 2 * target + base, reasoning + target + 1200))
        return cls(target, minimum, budget, limit)


def fingerprint(state, inputs, plan):
    hooks = getattr(state, "hook_state", {})
    data = [hooks.get("_ctx_binding"), inputs, plan.target, plan.budget]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def commit(state, before, after, turn, reason, reference):
    """An archive may retain a prior ledger. Only new, actually retained prose advances it."""
    from .summarizer import _extract_prior_summary

    coverage = state.hook_state.setdefault("_summary_coverage", {})
    current = _extract_prior_summary(after)
    if current and current != _extract_prior_summary(before):
        coverage.clear()
        coverage.update(accepted_turn=turn, history_ref=reference)
        state.hook_state.pop("_failed_summary_input", None)
    elif reason:
        coverage.update(last_fallback_turn=turn, fallback_reason=reason, fallback_ref=reference)
    return dict(coverage)
