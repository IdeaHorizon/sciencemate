"""plan 模式种子稿：底座直出 + 挂在 analysis_round_state briefing 上（不单独注册 hook）。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse
from core.loop_hooks import HookContext, get_loop_hook
from core.state import State

import nodes.analysis.hooks  # noqa: F401 — register analysis hooks
from nodes.analysis.hooks import _analysis_round_briefing
from nodes.analysis.tools.artifact_staging import draft_path
from nodes.analysis.tools.seed_research_plan import (
    SEED_ARTIFACT_TYPE,
    SEED_STATE_KEY,
    ensure_seed_research_plan,
    plan_seed_messages_for_round,
    prompt_from_node_inputs,
    seed_briefing_message,
)


def _state(tmp_path: Path, *, inputs: dict | None = None) -> State:
    state = State.new(node_type="analysis", base_dir=tmp_path)
    state.hook_state["node_inputs"] = inputs or {
        "user_prompt": "请想一个材料计算方向的科研课题，并给出研究计划。",
        "mode": "plan",
    }
    return state


def test_prompt_from_node_inputs_prefers_user_prompt() -> None:
    assert prompt_from_node_inputs({
        "user_prompt": "A",
        "research_question": "B",
    }) == "A"


def test_seed_skipped_when_not_plan(tmp_path: Path) -> None:
    state = _state(tmp_path)
    result = asyncio.run(ensure_seed_research_plan(state, mode="revise", turn=1))
    assert result["status"] == "skipped"
    assert "mode=" in result["reason"]


def test_seed_skipped_when_not_turn_1(tmp_path: Path) -> None:
    state = _state(tmp_path)
    result = asyncio.run(ensure_seed_research_plan(state, mode="plan", turn=2))
    assert result["status"] == "skipped"
    assert result["reason"] == "turn=2"


def test_seed_skipped_when_research_plan_exists(tmp_path: Path) -> None:
    state = _state(tmp_path)
    state.save_artifact("research_plan", "Existing", "# already there\n")
    result = asyncio.run(ensure_seed_research_plan(state, mode="plan", turn=1))
    assert result["status"] == "skipped"
    assert result["reason"] == "research_plan_exists"


def test_seed_ready_stages_draft(tmp_path: Path) -> None:
    state = _state(tmp_path)
    llm = MagicMock()
    llm.model = "mock-model"
    llm.chat = AsyncMock(
        return_value=LLMResponse(
            content="```markdown\n# Plan\n\nDo DFT.\n```",
            finish_reason="stop",
            tool_calls=[],
            usage={},
        )
    )
    result = asyncio.run(
        ensure_seed_research_plan(state, mode="plan", turn=1, llm=llm)
    )
    assert result["status"] == "ready"
    assert result["staged_file"]
    body = draft_path(state, SEED_ARTIFACT_TYPE).read_text(encoding="utf-8")
    assert "Plan" in body
    assert "```" not in body
    llm.chat.assert_awaited_once()
    msgs = llm.chat.await_args.args[0]
    assert msgs[0].role == "system"
    assert msgs[1].role == "user"
    assert "材料计算" in msgs[1].content
    briefing = seed_briefing_message(result)
    assert briefing and "种子稿" in briefing
    assert "方案书" in briefing
    assert "口语化" in briefing


def test_seed_error_on_llm_failure(tmp_path: Path) -> None:
    state = _state(tmp_path)
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=RuntimeError("boom"))
    result = asyncio.run(
        ensure_seed_research_plan(state, mode="plan", turn=1, llm=llm)
    )
    assert result["status"] == "error"
    assert "RuntimeError" in result["error"]
    briefing = seed_briefing_message(result)
    assert briefing and "failed" in briefing


def test_plan_seed_is_not_a_standalone_loop_hook() -> None:
    """不单独 register：避免 docs-html 新增 hooks/plan_seed_draft.html 触发 scope/CI。"""
    assert get_loop_hook("plan_seed_draft") is None
    assert get_loop_hook("analysis_round_state") is not None


def test_round_briefing_injects_seed_when_mode_explicitly_plan(tmp_path: Path) -> None:
    state = _state(tmp_path)
    state.hook_state["_analysis_mode_resolution"] = {
        "mode": "plan",
        "declared": "plan",
        "downgraded": False,
        "reason": "test",
    }
    harness = NodeHarness(node_type="analysis", max_turns=24, temperature=0.4)
    ctx = HookContext(harness=harness, state=state, messages=[], turn=1)

    llm = MagicMock()
    llm.model = "mock-model"
    llm.chat = AsyncMock(
        return_value=LLMResponse(
            content="# Seed\n\nBody",
            finish_reason="stop",
            tool_calls=[],
            usage={},
        )
    )

    import nodes.analysis.tools.seed_research_plan as seed_mod

    original = seed_mod.LLMClient
    seed_mod.LLMClient = lambda *a, **k: llm  # type: ignore[misc, assignment]
    try:
        msgs = _analysis_round_briefing(ctx)
    finally:
        seed_mod.LLMClient = original

    assert msgs and isinstance(msgs[0], LLMMessage)
    assert msgs[0].role == "system"
    assert "seed" in msgs[0].content.lower() or "种子" in msgs[0].content
    assert state.hook_state[SEED_STATE_KEY]["status"] == "ready"
    assert any("analysis context" in (m.content or "") for m in msgs)


def test_round_briefing_skips_seed_on_inferred_plan(tmp_path: Path) -> None:
    """绿场推断出的 plan（未显式 mode=plan）不得播种——writing 子裁决依赖这一点。"""
    state = _state(tmp_path, inputs={"research_question": "裁决一下证据"})
    state.hook_state["_analysis_mode_resolution"] = {
        "mode": "plan",
        "declared": None,
        "downgraded": False,
        "reason": "从当前研究问题开始",
    }
    harness = NodeHarness(node_type="analysis", max_turns=24, temperature=0.4)
    ctx = HookContext(harness=harness, state=state, messages=[], turn=1)
    msgs = _analysis_round_briefing(ctx)
    assert msgs and all("种子" not in (m.content or "") for m in msgs)
    assert SEED_STATE_KEY not in state.hook_state


def test_seed_chat_preserves_execution_owner_state(tmp_path: Path) -> None:
    """侧路真实 LLMClient.chat（@cancellable）不得把 execution.owner_state 抹成 None。"""
    from core.cancellation import _CURRENT, execution_for

    state = _state(tmp_path)
    execution = execution_for(state)
    execution.owner_state = state
    token = _CURRENT.set(execution)
    try:
        result = asyncio.run(ensure_seed_research_plan(state, mode="plan", turn=1))
        assert result["status"] == "error"
        assert execution.owner_state is state
        assert _CURRENT.get() is execution
    finally:
        _CURRENT.reset(token)
