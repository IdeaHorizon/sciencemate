"""End-to-end invariants at the disposable request and recovery boundaries."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from core import agent_loop, loop_hooks
from core.conversation_store import apply_context_patch, msg_to_jsonable, render_context_change
from core.decision_context import DecisionContext, MissingContext, RenderCheckpoint
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, LLMResponse, framework_notice
from core.loop_hooks import HookContext, LoopHook
from core.state import State


def slot(name, body):
    return replace(framework_notice(body), context_slot=name)


def request(tmp_path, *messages):
    state = State.new("literature", tmp_path)
    return HookContext(NodeHarness("literature"), state, list(messages), 1)


def journal(state, event):
    return [
        v
        for line in state.transcript_path.read_bytes().splitlines()
        if (v := json.loads(line))["event"] == event
    ]


@pytest.mark.parametrize("reason", ["wrong_owner", "unmounted", "duplicate", "excerpt"])
def test_evidence_must_have_an_authorized_source_and_usable_reader(tmp_path, reason):
    current = slot("study", "independent samples = 3")
    ctx = request(tmp_path, current)
    if reason == "wrong_owner":
        current.origin = "caller"
    if reason == "duplicate":
        ctx.messages.append(slot("study", "older version"))
    if reason == "excerpt":
        current.content = "independent samples …"
    ctx.require_slot("study", evidence="samples = 3", tools=("read_data", "read_file"))
    with pytest.raises(MissingContext):
        DecisionContext.capture(
            ctx, [] if reason == "unmounted" else [{"function": {"name": "read_file"}}]
        )


def test_only_current_prerequisites_return_after_archive(tmp_path):
    from core.context_lifecycle import _current_snapshots

    caller = LLMMessage("user", "Recheck group 3")
    required = slot("study", "all three observations come from one sample")
    optional = slot("memory_manual", "older suggestion")
    ctx = request(tmp_path, caller, required, optional)
    ctx.require_slot("study", tools=("inspect", "read_file"))
    plan = DecisionContext.capture(ctx, [{"function": {"name": "read_file"}}])
    assert list(_current_snapshots(ctx.messages)) == ["study"]
    ctx.messages[:] = [caller]
    assert plan.restore(ctx)
    assert not plan.restore(ctx)
    view, report = plan.verify(ctx.messages)
    assert view == [caller, required]
    assert report["required"] == ["study"] and report["omitted"] == ["memory_manual"]
    assert "older suggestion" not in json.dumps(report)
    assert (
        apply_context_patch([caller], journal(ctx.state, "context_rendered")[-1]["splices"]) == view
    )


def test_rollback_returns_view_cursors_not_live_execution_permissions(tmp_path):
    ctx = request(tmp_path, slot("work", "v1"))
    hooks = [LoopHook("work", render_state=("view_revision", "intro_shown"))]
    data = ctx.state.hook_state
    data.update(view_revision=1, allowed=True)
    checkpoint = RenderCheckpoint(ctx, hooks)
    data.update(view_revision=2, intro_shown=True, allowed=False)
    ctx.messages[:] = [slot("work", "v2")]
    checkpoint.rollback(ctx, "test")
    assert "v1" in ctx.messages[0].content
    assert data["view_revision"] == 1 and "intro_shown" not in data
    assert not data["allowed"]


@pytest.mark.parametrize("change", ["omit", "reorder", "impersonate", "rewrite", "rules"])
def test_projection_cannot_replace_primary_sources_with_copied_text(tmp_path, change):
    ctx = request(
        tmp_path,
        LLMMessage("system", "rules: group 4"),
        LLMMessage("user", "observe"),
        LLMMessage("user", "do not restart", origin="forwarded_user"),
    )
    ctx.state.hook_state["_memory_constitution_text"] = "group 4"
    plan = DecisionContext.capture(ctx, [])
    if change == "omit":
        ctx.messages.pop()
    if change == "reorder":
        ctx.messages[1:] = ctx.messages[1:][::-1]
    if change == "impersonate":
        ctx.messages[-1].origin = "framework"
    if change == "rewrite":
        ctx.messages[-1].content = "restart"
    if change == "rules":
        ctx.messages[0].content = "rules: group 3"
    with pytest.raises(MissingContext):
        plan.verify(ctx.messages)


@pytest.mark.asyncio
async def test_last_projection_cannot_drop_required_material_or_confuse_quoted_copies(
    tmp_path, monkeypatch
):
    evidence = "assignment on 2026-06-12 belongs to batch A"
    source = slot("study", evidence + "\n" + ("observation " * 300))

    def start(ctx):
        ctx.require_slot("study", evidence=evidence)
        return source

    action = LoopHook(
        "study_case",
        on_turn_start=start,
        context_slot="study",
        project_final_request=lambda _, m: replace(m, content="short conclusion"),
    )
    monkeypatch.setitem(loop_hooks._HOOKS, action.name, action)
    state = State.new("literature", tmp_path)
    h = NodeHarness(
        "literature",
        loop_hooks=[action.name],
        max_turns=2,
        summarizer=SummarizerConfig(enabled=False),
    )
    seen = []

    class Model:
        async def chat(self, messages, **kwargs):
            seen.append(messages.copy())
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    result = await agent_loop.run_loop(h, state, [LLMMessage("user", evidence)], Model())
    assert result.status == "completed" and len(seen) == 1
    [row] = journal(state, "llm_request")
    coverage = row["context_coverage"]
    [index] = coverage["slots"]["study"]
    assert seen[0][index].content == source.content
    assert coverage["restored"] == ["study"] and evidence not in json.dumps(coverage)
    assert agent_loop.digest_messages(seen[0])[1] == row["request_digest"]
    assert len(row["tools_digest"]) == 64


@pytest.mark.asyncio
async def test_missing_required_source_is_not_silently_replaced_by_an_old_quotation(
    tmp_path, monkeypatch
):
    def missing(ctx):
        ctx.require_slot("study", evidence="revision 12")
        return slot("study", "revision 11")

    hook = LoopHook("study_missing", context_slot="study", on_turn_start=missing)
    monkeypatch.setitem(loop_hooks._HOOKS, hook.name, hook)
    state = State.new("literature", tmp_path)

    class Model:
        async def chat(self, *args, **kwargs):
            pytest.fail("A required input was missing")

    result = await agent_loop.run_loop(
        NodeHarness("literature", loop_hooks=[hook.name], max_turns=2),
        state,
        [LLMMessage("user", "revision 12")],
        Model(),
    )
    assert result.status == "incomplete" and result.terminal_cause == "missing_context"
    assert not journal(state, "llm_request")
    assert (
        journal(state, "context_prerequisite_missing")[0]["reason"] == "required_source_unavailable"
    )


@pytest.mark.asyncio
async def test_void_retry_restores_real_orientation_and_situation(tmp_path, monkeypatch):
    from core import loop_hooks_builtin as live

    async def retry(*args):
        pass

    monkeypatch.setattr(agent_loop, "_void_backoff_sleep", retry)
    monkeypatch.setattr(
        live, "build_orientation_snapshot", lambda _: live.ORIENTATION_PREFIX + " test"
    )
    monkeypatch.setattr(
        live, "current_situation_notice", lambda _: ("current", live._SITUATION_MARKER + " test")
    )
    state = State.new("_orchestrator", tmp_path / "runs")
    from tests.test_project_orientation import _worktree

    state.project_worktree = _worktree(tmp_path)
    h = NodeHarness(
        "_orchestrator",
        loop_hooks=["project_orientation", "situation_router"],
        max_turns=3,
        summarizer=SummarizerConfig(enabled=False),
    )
    seen = []

    class Model:
        async def chat(self, messages, **kwargs):
            seen.append([m.context_slot for m in messages])
            if len(seen) == 1:
                return LLMResponse(
                    content="", tool_calls=[], finish_reason="stop", leak_kind="empty", usage={}
                )
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    result = await agent_loop.run_loop(h, state, [LLMMessage("user", "progress?")], Model())
    assert result.status == "completed" and len(seen) == 2
    assert all(s.count("orientation") == s.count("research_situation") == 1 for s in seen)


def test_deltas_touch_only_the_changed_middle_and_replay_exactly(tmp_path, monkeypatch):
    from core import conversation_store as cs

    prefix = [LLMMessage("assistant", "stable " + str(i)) for i in range(1000)]
    suffix = [LLMMessage("user", "unchanged")]
    old = prefix + [slot("study", "old")] + suffix
    wanted = prefix + [slot("study", "new")] + suffix
    ctx = request(tmp_path, *old)
    encoded = []

    def track(m):
        encoded.append(m)
        return msg_to_jsonable(m)

    monkeypatch.setattr(cs, "msg_to_jsonable", track)
    render_context_change(ctx.state, ctx.messages, wanted, turn=2, source="study")
    assert len(encoded) == 2
    assert (
        ctx.messages
        == apply_context_patch(old, journal(ctx.state, "context_rendered")[-1]["splices"])
        == wanted
    )


@pytest.mark.asyncio
async def test_refresh_failure_expires_old_material_and_preserves_the_requirement(tmp_path):
    ctx = request(tmp_path, slot("study", "v1"))

    def refresh(current):
        current.require_slot("study")
        raise OSError("source unavailable")

    hook = LoopHook("study", context_slot="study", on_turn_start=refresh)
    assert not await loop_hooks.run_on_turn_start([hook], ctx)
    assert not ctx.messages
    with pytest.raises(MissingContext, match="required_source_unavailable"):
        DecisionContext.capture(ctx, [])


@pytest.mark.asyncio
async def test_optional_manual_can_be_disabled_without_disabling_project_policy(
    tmp_path, mem_worktree
):
    from core import memory

    state = State.new(
        "analysis", tmp_path / "runs", project_id="field", project_worktree=mem_worktree
    )
    memory.append_law(state, text="Confirm instrument units", derived_from=["quote"])
    memory.append_manual(
        state,
        nodes=["analysis"],
        text="Check upstream conditions",
        section=memory.SECTION_PITFALL,
        run_id=state.run_id,
    )
    ctx = HookContext(NodeHarness("analysis"), state, [LLMMessage("system", "Analysis")], 1)
    hooks = loop_hooks.list_hooks(["memory_delta", "memory_onboarding"])
    ctx.messages.extend(await loop_hooks.run_on_turn_start(hooks, ctx))
    assert ctx.messages[-1].context_slot == "memory_manual"
    ctx.harness.hook_config = {"memory_onboarding": {"include_supplement": False}}
    ctx.turn = 2
    ctx.messages.extend(await loop_hooks.run_on_turn_start(hooks, ctx))
    assert len(ctx.messages) == 1 and "Confirm instrument units" in ctx.messages[0].content
    assert not state._manual_hints
    assert DecisionContext.capture(ctx, []).verify(ctx.messages)[1]["project_rules"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["denied", "bad_bytes"])
async def test_unreadable_rule_source_does_not_revoke_rules_or_send_a_request(
    tmp_path, mem_worktree, monkeypatch, fault
):
    from pathlib import Path
    from core import memory

    state = State.new(
        "analysis", tmp_path / "runs", project_id="field", project_worktree=mem_worktree
    )
    memory.append_law(state, text="Confirm units", derived_from=["quote"])
    h = NodeHarness("analysis", max_turns=2)
    path = memory.memory_path(state)
    actual_stat = Path.stat

    def denied(p, *args, **kwargs):
        if p == path:
            raise PermissionError("fixture")
        return actual_stat(p, *args, **kwargs)

    class Model:
        async def chat(self, *args, **kwargs):
            pytest.fail("Rules are not readable")

    if fault == "denied":
        monkeypatch.setattr(Path, "stat", denied)
    else:
        path.write_bytes(path.read_bytes() + b"\xff")
        memory.manual_entries(state)  # Optional reads must not hide the decoding error.
    result = await agent_loop.run_loop(h, state, [LLMMessage("user", "run")], Model())
    assert result.terminal_cause == "missing_context"
    assert journal(state, "context_prerequisite_missing")[0]["reason"] == "project_rules_unreadable"
    assert not journal(state, "llm_request")
