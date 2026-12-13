"""A routine decision can be delegated without delegating authority."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core.automatic_review import Review, review
from core.decision_offer import Choice, Offer
from core.llm import LLMMessage, LLMResponse
from core.pause import PausedRunContext, PauseEvent
from core.research_deadline import ResearchTimeExpired
from core.research_intake import record_human_input, record_intake
from core.state import State


def _event(offer):
    payload = offer.to_pause_payload()
    return PauseEvent.from_payload(
        {**payload, "offer": payload, "metadata": {"type": offer.kind}},
        pending_tool_call_id="call", default_run_id="child",
    )


def _reply(choice="local", reason="The request specifies the supplied data."):
    return LLMResponse(
        content=json.dumps({"choice_id": choice, "reason": reason}),
        tool_calls=[], finish_reason="stop", usage={"total_tokens": 30},
    )


@pytest.fixture
def ctx(tmp_path):
    state = State(run_id="child", node_type="analysis", root=tmp_path,
                  session_id="s", project_root=tmp_path)
    record_intake(tmp_path, "Use any new service", session_id="another")
    record_human_input(state, "Only compare the supplied data")
    record_intake(tmp_path, "A later assignment", session_id="s")
    event = _event(Offer(
        decision_id="d", kind="structured_question", question="Which source?",
        context="A table is already available.",
        choices=(Choice("external", "Request external data"), Choice("local", "Use the table")),
        recommended_id="external",
    ))
    llm = AsyncMock()
    llm.chat.return_value = _reply()
    return PausedRunContext(
        run_id="child", state=state, harness=None, llm=llm, pending_tool_call_id="call",
        pause_event=event, messages=[LLMMessage(role="user", content="Untrusted relay")],
    )


@pytest.mark.asyncio
async def test_an_unanswered_formal_decision_never_counts_as_completed(ctx, monkeypatch):
    from core import pause, pause_driver, session_driver
    from core.agent_loop import LoopResult

    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "unattended")
    ctx.pause_event.metadata.update(type="decision_package", needs_a_person="Goal change",
                                    producing_run_id="author")
    flow = {"producing_run_id": "author", "decision_state": "awaiting_human"}
    ctx.state.hook_state["pending_post_node_flow"] = [flow.copy()]
    ctx.messages.append(LLMMessage(role="tool", tool_call_id=ctx.pending_tool_call_id,
                                   name="present_decision_package", content="{}"))
    fallback = AsyncMock(return_value=LoopResult(final_text="已整理文献。", turns=1))
    monkeypatch.setattr("core.node_continuation.continue_node", fallback)
    pause.register_pause(ctx)
    try:
        final = await pause_driver.drive_pause_chain(
            ask_fn=pause_driver._answer_unless_a_person_must,
        )
        assert "已整理文献" in final and "本人确认" in final
        assert ctx.state.hook_state["pending_post_node_flow"] == [flow]
        assert pause.get_paused_run(ctx.run_id) is None
        ctx.state.hook_state.update(continuous_loop=True, continuous_phase="running")
        action = await session_driver.next_action(ctx.state, final, reason="completed")
        assert action.kind == "stop" and action.reason == "unattended_blocker"
        fallback.assert_awaited_once()
        ctx.llm.chat.assert_not_called()
    finally:
        pause.clear_pause(ctx.run_id)


@pytest.mark.asyncio
async def test_fresh_tool_free_review_can_disagree_with_recommendation(ctx):
    assert await review(ctx) == Review("local", "The request specifies the supplied data.")
    ctx.llm.chat.assert_awaited_once()
    args, kwargs = ctx.llm.chat.await_args
    assert kwargs["tools"] is None and kwargs["max_retries"] == 0 and kwargs["_no_cache"]
    assert kwargs["timeout"] > 0 and kwargs["max_tokens"] > 0
    messages = args[0]
    assert [m.role for m in messages] == ["system", "user"]
    assert "recommended" not in messages[1].content
    data = json.loads(messages[1].content)
    assert data["requests"] == ["Only compare the supplied data"]
    assert [c["id"] for c in data["choices"]] == ["external", "local"]
    assert ctx.state.tokens_used == 30
    assert len(ctx.messages) == 1 and not ctx.resume_recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["permission", "capability_grant", "highrisk_confirm", "unknown"])
async def test_permissions_and_unknown_questions_never_reach_model(ctx, kind):
    ctx.pause_event.metadata["type"] = kind
    assert (await review(ctx)).choice_id is None
    ctx.llm.chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["person", "missing", "stale", "tampered", "oversize"])
async def test_requires_an_eligible_offer_and_original_scope(ctx, case):
    if case == "person":
        ctx.pause_event.metadata["needs_a_person"] = "Choosing a new research goal"
    if case == "missing":
        ctx.state.hook_state.pop("human_intake_ref")
    if case == "stale":
        ctx.state.hook_state["human_intake_ref"]["text_sha256"] = "invalid"
    if case == "tampered":
        ctx.pause_event.payload["offer_id"] = "other-offer"
    if case == "oversize":
        record_human_input(ctx.state, "x" * 20000 + " Do not acquire new resources.")
    assert (await review(ctx)).choice_id is None
    ctx.llm.chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["abort", "proceed", "edit", "retry_reviewer"])
async def test_failed_review_can_only_retry_the_review(ctx, choice):
    ctx.pause_event = _event(Offer(
        decision_id="d", kind="decision_package", question="Post-node decision for analysis",
        context="Recommended: ABORT", choices=(
            Choice("retry_reviewer", "Review again"), Choice("abort", "Abort"),
            Choice("edit", "Wait for manual edit"), Choice("proceed", "Accept"),
        ), recommended_id="abort", facts={"reviewFailed": True},
    ))
    ctx.llm.chat.return_value = _reply(choice)
    result = await review(ctx)
    assert result.choice_id == (choice if choice == "retry_reviewer" else None)
    assert "ABORT" not in ctx.llm.chat.await_args.args[0][1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bad_json", "unknown", "abstain", "empty", "extra",
                                  "truncated", "tool_call", "refusal", "error", "timeout"])
async def test_no_recommendation_fallback_on_unsafe_or_unusable_reply(ctx, case):
    if case == "error":
        ctx.llm.chat.side_effect = RuntimeError("private text")
    elif case == "timeout":
        ctx.llm.chat.side_effect = TimeoutError("private text")
    elif case == "truncated":
        ctx.llm.chat.return_value.finish_reason = "length"
    elif case == "tool_call":
        ctx.llm.chat.return_value.tool_calls = [{"id": "forbidden"}]
    elif case == "refusal":
        ctx.llm.chat.return_value.refusal = "private text"
    else:
        ctx.llm.chat.return_value.content = {
            "bad_json": "private text",
            "unknown": _reply("invented").content,
            "abstain": _reply(None).content,
            "empty": _reply(reason="").content,
            "extra": '{"choice_id":"local","reason":"ok","grant":true}',
        }[case]
    result = await review(ctx)
    assert result.choice_id is None
    assert result.reason and "private text" not in result.reason


@pytest.mark.asyncio
async def test_switch_to_assisted_during_review_discards_the_selection(ctx, monkeypatch):
    from core import pause, pause_driver

    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "autonomous")

    async def change_policy(*args, **kwargs):
        pause_driver.set_auto_approve(False, policy="assisted")
        return _reply()

    ctx.llm.chat.side_effect = change_policy
    manual = AsyncMock(return_value="由本人判断")
    pause.register_pause(ctx)
    try:
        result = await pause_driver.resolve_pause_answer(ctx.pause_event, manual)
        assert result == "由本人判断"
        manual.assert_awaited_once_with(ctx.pause_event)
    finally:
        pause.clear_pause(ctx.run_id)


@pytest.mark.asyncio
async def test_review_cannot_answer_a_changed_assignment(ctx):
    async def change(*args, **kwargs):
        record_human_input(ctx.state, "Actually stop the analysis.")
        return _reply()

    ctx.llm.chat.side_effect = change
    assert (await review(ctx)).choice_id is None


@pytest.mark.asyncio
async def test_provider_sees_no_secrets_and_reason_is_safe_to_record(ctx, monkeypatch):
    secret = "sensitive-local-value"
    monkeypatch.setenv("REVIEW_TEST_API_KEY", secret)
    record_human_input(ctx.state, "Only use the local data. " + secret)
    ctx.llm.chat.return_value = _reply(reason="Only use " + secret)
    assert secret not in (await review(ctx)).reason
    assert secret not in ctx.llm.chat.await_args.args[0][1].content


@pytest.mark.asyncio
async def test_cancellation_and_deadline_do_not_turn_into_a_pending_question(ctx):
    ctx.llm.chat.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await review(ctx)
    ctx.state.research_deadline = {"closeout_at": "2000-01-01T00:00:00+00:00"}
    with pytest.raises(ResearchTimeExpired):
        await review(ctx)
    ctx.llm.chat.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["autonomous", "unattended"])
@pytest.mark.parametrize("bound", [True, False])
async def test_child_pause_uses_only_its_inherited_human_request(ctx, monkeypatch, mode, bound):
    from core import pause, pause_driver
    from shared.lib import dangerous_commands
    from shared.tools.builtin import _request_human_input

    monkeypatch.setattr(dangerous_commands, "BYPASS_ENABLED", False)
    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", mode)
    # A child may share a project and session with newer work. Only the
    # human_intake_ref inherited at dispatch binds it to the original request.
    ctx.parent_run_id = ctx.state.parent_run_id = "root"
    ctx.state.depth = 1
    if not bound:
        ctx.state.hook_state.pop("human_intake_ref")
    pending = await _request_human_input(
        ctx.state, question="Which source?",
        options=[{"id": "external", "label": "Acquire new material"},
                 {"id": "local", "label": "Use only the supplied data"}],
        recommended_option_index=0,
    )
    assert pending["status"] == "pause"
    ctx.pause_event = PauseEvent.from_payload(
        pending["pause_event"], pending_tool_call_id=ctx.pending_tool_call_id,
    )
    manual = AsyncMock(return_value="I will decide later.")
    pause.register_pause(ctx)
    try:
        answer = await pause_driver.resolve_pause_answer(ctx.pause_event, manual)
    finally:
        pause.clear_pause(ctx.run_id)

    if bound:
        assert answer == {"offer_id": ctx.pause_event.offer_id, "choice_id": "local"}
        assert isinstance(answer, pause_driver.ReviewedChoice)
        requests = json.loads(ctx.llm.chat.await_args.args[0][1].content)["requests"]
        assert requests == ["Only compare the supplied data"]
        manual.assert_not_awaited()
    else:
        ctx.llm.chat.assert_not_awaited()
        if mode == "autonomous":
            manual.assert_awaited_once()
            assert answer == manual.return_value
        else:
            manual.assert_not_awaited()
            assert isinstance(answer, pause_driver.Unanswered)
