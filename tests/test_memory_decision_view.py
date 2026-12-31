"""Project manual projections on real per-run state, including rollback and revocation."""

from dataclasses import replace

import pytest

from core import memory as M
from core.bootstrap import bootstrap
from core.decision_context import DecisionContext, RenderCheckpoint
from core.harness import NodeHarness
from core.llm import LLMMessage, framework_notice
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from core.memory_delivery import manual_selection, tool_briefing
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def state(tmp_path, mem_worktree):
    bootstrap()
    return State.new(
        "analysis", tmp_path / "runs", project_id="field", project_worktree=mem_worktree
    )


def note(state, text, **params):
    return M.append_manual(
        state,
        nodes=["analysis"],
        tools=["execute_python"],
        text=text,
        section=M.SECTION_PITFALL,
        run_id=state.run_id,
        **params,
    )


@pytest.mark.parametrize(
    "audit,text,fields",
    [
        (
            "high_risk_command_audit",
            "high_risk_command_audit: PASS。 机械扫描 3 条 run_bash/execute_python 命令串"
            "（pattern 同 safe_bash 执行层拦截）。 高危命中：0 处（事前拦截未执行 0，已授权放行 0，未经授权直接执行 0）。",
            dict(n_blocked=0, n_allowed=0, n_unaccounted=0),
        ),
        (
            "preprocessing_boundary_audit",
            "preprocessing_boundary_audit: PASS。 机械扫描 3 条命令/写文件调用，"
            "前处理生成命中 0 处（另有 0 处按运行化白名单排除）。",
            dict(n_hits=0, n_whitelisted=0, n_unaccounted=0),
        ),
    ],
)
@pytest.mark.asyncio
async def test_only_proven_zero_hit_receipts_leave_both_default_channels(state, audit, text, fields):
    note(state, text)
    note(state, text + " A separate observation about PASS")
    state.append_transcript(audit, verdict="PASS", n_scanned=4, **fields)
    assert len(M.manual_entries(state)) == 2
    state.append_transcript(audit, verdict="PASS", n_scanned=3, **{**fields, "n_unaccounted": 1})
    assert len(M.manual_entries(state)) == 2
    assert len(manual_selection(state, "analysis").entries) == 2
    state.append_transcript(audit, verdict="PASS", n_scanned=3, **fields)
    data = M.memory_path(state).read_bytes()
    stored, active = M.manual_entries(state, include_inactive=True)
    assert stored.inactive_reason == "verified_zero_hit_audit" and not active.inactive_reason
    assert [active] == M.manual_entries(state)
    selected = manual_selection(state, "analysis")
    assert selected.entries == (active.entry_id,)
    brief = tool_briefing(state, "execute_python")
    assert active.entry_id in brief and stored.entry_id not in brief
    from core.memory_forget import scan_for_forgetting

    assert stored.status == "archived" and stored.entry_id not in str(scan_for_forgetting(state))
    default = await execute("memory_recall", state)
    assert [r["id"] for r in default["manual"]] == [active.entry_id]
    archive = await execute("memory_recall", state, query=stored.entry_id)
    [receipt] = archive["manual"]
    assert receipt["text"] == text and receipt["status"] == "archived"
    assert M.memory_path(state).read_bytes() == data


def test_repeated_methods_never_become_failure_reports(state):
    for n in range(M.DEFECT_RECURRENCE + 1):
        M.append_manual(
            state,
            nodes=["analysis"],
            text="Always check instrument units.",
            section=M.SECTION_METHOD,
            run_id=f"independent{n}",
        )
    [method] = M.manual_entries(state)
    assert not method.defect and not method.repeated_report


@pytest.mark.asyncio
async def test_evict_optional_notes_then_switch_task_and_retire(state):
    note(state, "baseflow must be measured relative to the upstream section")
    note(state, "radar observations need their uncertainty interval")
    state.hook_state["node_inputs"] = {"task": "baseflow"}
    hooks = list_hooks(["memory_delta", "memory_onboarding"])
    harness = NodeHarness(node_type="analysis", tools=["memory_recall"])
    caller = LLMMessage(role="user", content="## 📕 与你这次工作有关的既往教训\nuser quote")
    ctx = HookContext(harness, state, [caller], 1)
    original = RenderCheckpoint(ctx, hooks)
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert len(ctx.messages) == 2
    assert "baseflow" in ctx.messages[1].content and "radar" not in ctx.messages[1].content
    assert ctx.messages[1].context_slot == "memory_manual"
    original.rollback(ctx, "empty_response")
    assert ctx.messages == [caller] and "_memory_manual_selection" not in state.hook_state
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert len(ctx.messages) == 2
    # An optional notification evicted to make room need not be repeated.
    ctx.messages.pop()
    ctx.turn = 2
    assert not await run_on_turn_start(hooks, ctx)
    state.hook_state["node_inputs"] = {"task": "radar"}
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert "radar" in ctx.messages[1].content and "baseflow" not in ctx.messages[1].content
    M.update_manual(state, lambda rows: ({M.SECTION_PITFALL: []}, None))
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert ctx.messages == [caller]


@pytest.mark.asyncio
async def test_manual_excerpt_can_pin_revision_and_reject_later_change(state):
    body = "x" * 2200 + "CONDITION"
    row = note(state, body)["entry"]
    silent = manual_selection(state, "analysis")
    assert "memory_recall" not in silent.body and "CONDITION" not in silent.body
    assert silent.excerpts == (row["id"],)
    exposed = manual_selection(state, "analysis", ["memory_recall"])
    assert "expected_revision" in exposed.body
    args = dict(query=row["id"], expected_revision=row["revision"], offset=2200)
    exact = await execute("memory_recall", state, **args)
    assert exact["manual"][0]["text"] == "CONDITION"
    note(state, body)
    stale = await execute("memory_recall", state, **args)
    assert stale["status"] == "error" and stale["code"] == "manual_revision_unavailable"
    assert "manual" not in stale


def test_manual_reuses_only_matching_sources_without_leaking_mutations(state, monkeypatch):
    from core import knowledge_retrieval

    note(state, "radar over water")
    state.hook_state["node_inputs"] = {"task": "radar"}
    first = manual_selection(state, "analysis")
    [entry] = M.manual_entries(state, tool="execute_python")
    entry.text = "caller mutation"
    assert M.manual_entries(state)[0].text == "radar over water"
    with monkeypatch.context() as patch:

        def reject(*args):
            pytest.fail("Unchanged file and task must not re-read, parse or rerank the manual.")

        from pathlib import Path

        patch.setattr(Path, "read_text", reject)
        patch.setattr(M, "parse_entries", reject)
        patch.setattr(knowledge_retrieval, "lexical_rank", reject)
        assert not M.manual_entries(state, tool="read_file")
        assert manual_selection(state, "analysis") == first
        assert M.laws(state) == []
    note(state, "radar over glacier")
    assert "glacier" in manual_selection(state, "analysis").body
    state.hook_state["node_inputs"] = {"task": "hydrograph"}
    assert not manual_selection(state, "analysis").body
    assert "glacier" in tool_briefing(state, "execute_python")
    state.hook_state["node_inputs"] = {"task": "radar"}
    state.project_worktree = state.root / "empty"
    assert not manual_selection(state, "analysis").body


@pytest.mark.asyncio
async def test_private_plan_and_disputed_evidence_are_revalidated_each_turn(state, monkeypatch):
    from core import continuity_memory

    hooks = list_hooks(["memory_delta", "memory_onboarding"])
    ctx = HookContext(NodeHarness(node_type="analysis", tools=[]), state, [], 1)
    plans = [{"id": "handoff", "content": "initial plan"}]
    monkeypatch.setattr(continuity_memory, "briefing", lambda st: plans)
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert "initial plan" in ctx.messages[0].content
    plans[:] = [{"id": "handoff", "content": "contradiction", "contested": True}]
    ctx.turn = 2
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert len(ctx.messages) == 1 and "initial plan" not in ctx.messages[0].content
    decision = DecisionContext.capture(ctx, [])
    candidate = [replace(framework_notice("excerpt"), context_slot="memory_handoff")]
    repaired, report = decision.verify(candidate)
    assert report["restored"] == ["memory_handoff"] and "contradiction" in repaired[0].content
    ctx.requirements.clear()
    plans.clear()
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    assert ctx.messages == [] and not ctx.requirements


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("cursor", ["missing", "new"])
async def test_restored_system_replaces_only_owned_rules_even_with_wrong_cursor(state, clear, cursor):
    from core.context_engine import build_messages
    from core.decision_context import MissingContext
    from core.memory_delivery import constitution_block

    old = "All observations use meters"
    new = "All observations use inches"
    M.append_law(state, text=old, derived_from=["Quote"])
    rules = constitution_block(state)
    harness = NodeHarness(node_type="analysis", tools=[])
    ctx = HookContext(harness, state, build_messages(harness, state, {}), 3)
    quoted = LLMMessage(role="user", content="Withdraw this old section:\n" + rules)
    ctx.messages.append(quoted)
    original = ctx.messages[0]
    assert rules in original.content
    if clear:
        M.retire_law(state, old)
    else:
        M.append_law(state, text=new, derived_from=["New quote"], replaces=old)
    if cursor == "missing":
        state.hook_state.pop("_memory_constitution_text")
    else:
        state.hook_state["_memory_constitution_text"] = constitution_block(state) or ""
    ctx.messages.extend(await run_on_turn_start(list_hooks(["memory_delta"]), ctx))
    opening = ctx.messages[0].content
    assert old not in opening and opening.count(new) == int(not clear)
    assert quoted in ctx.messages and rules in quoted.content
    plan = DecisionContext.capture(ctx, [])
    plan.verify(ctx.messages)
    with pytest.raises(MissingContext, match="project_rules_missing"):
        plan.verify([replace(ctx.messages[0], content=opening + rules), *ctx.messages[1:]])


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [False, True])
async def test_ambiguous_legacy_opening_without_matching_provenance_blocks(state, clear):
    from core.context_engine import build_messages
    from core.decision_context import MissingContext
    from core.memory_delivery import constitution_block

    old = "Use centimeters"
    M.append_law(state, text=old, derived_from=["Quote"])
    harness = NodeHarness(node_type="analysis", tools=[])
    ctx = HookContext(harness, state, build_messages(harness, state, {}), 3)
    original = ctx.messages[0]
    state.hook_state.pop("_memory_constitution_span")
    M.retire_law(state, old)
    if clear:
        state.hook_state.pop("_memory_constitution_text")
    else:
        M.append_law(state, text="Use feet", derived_from=["New quote"])
        state.hook_state["_memory_constitution_text"] = constitution_block(state)
    ctx.messages.extend(await run_on_turn_start(list_hooks(["memory_delta"]), ctx))
    assert ctx.messages[0] == original
    with pytest.raises(MissingContext, match="project_rules_unbound"):
        DecisionContext.capture(ctx, [])


@pytest.mark.asyncio
async def test_legacy_opening_with_complete_manifest_migrates_once(state):
    from core.context_engine import build_messages

    old = "Preserve sample identifiers"
    M.append_law(state, text=old, derived_from=["Quote"])
    harness = NodeHarness(node_type="analysis", tools=[])
    ctx = HookContext(harness, state, build_messages(harness, state, {}), 3)
    state.hook_state.pop("_memory_constitution_span")
    M.append_law(state, text="Use blinded labels", derived_from=["New quote"], replaces=old)
    ctx.messages.extend(await run_on_turn_start(list_hooks(["memory_delta"]), ctx))
    assert old not in ctx.messages[0].content and "Use blinded labels" in ctx.messages[0].content
    assert state.hook_state["_memory_constitution_span"]
    DecisionContext.capture(ctx, []).verify(ctx.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupted", ["span", "legacy_prefix"])
async def test_damaged_range_or_goal_prefix_cannot_hide_revoked_laws(state, corrupted):
    from core.context_engine import build_messages
    from core.decision_context import MissingContext
    from core.memory_delivery import constitution_block

    M.write_section(state, M.SECTION_GOAL, "Compare the two measurements")
    M.append_law(state, text="Use meters", derived_from=["Quote"])
    harness = NodeHarness(node_type="analysis", tools=[])
    ctx = HookContext(harness, state, build_messages(harness, state, {}), 3)
    M.retire_law(state, "Use meters")
    state.hook_state["_memory_constitution_text"] = constitution_block(state)
    if corrupted == "span":
        state.hook_state["_memory_constitution_span"][1] -= 1
    else:
        state.hook_state.pop("_memory_constitution_span")
    await run_on_turn_start(list_hooks(["memory_delta"]), ctx)
    with pytest.raises(MissingContext, match="project_rules_unbound"):
        DecisionContext.capture(ctx, [])


@pytest.mark.asyncio
async def test_owned_rule_change_preserves_a_verbatim_quote_inside_the_opening(state):
    from core.context_engine import build_messages
    from core.memory_delivery import constitution_block

    M.append_law(state, text="Use centimeters", derived_from=["Quote"])
    quote = "Quoted history\n\n" + constitution_block(state)
    harness = NodeHarness(node_type="analysis", tools=[], system_prompt=quote)
    ctx = HookContext(harness, state, build_messages(harness, state, {}), 3)
    assert ctx.messages[0].content.count("Use centimeters") == 2
    M.retire_law(state, "Use centimeters")
    await run_on_turn_start(list_hooks(["memory_delta"]), ctx)
    assert ctx.messages[0].content.startswith(quote)
    assert ctx.messages[0].content.count("Use centimeters") == 1
    DecisionContext.capture(ctx, []).verify(ctx.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint_has_cursor", [True, False])
async def test_detached_opening_reloads_rules_even_if_already_notified(state, checkpoint_has_cursor):
    from core.memory_delivery import constitution_block

    M.append_law(state, text="Check all instrument units", derived_from=["Quote"])
    rules = constitution_block(state)
    if checkpoint_has_cursor:
        state.hook_state["_memory_constitution_text"] = rules
    first = LLMMessage(role="system", content="Detached call")
    ctx = HookContext(NodeHarness(node_type="analysis", tools=[]), state, [first], 4)
    hooks = list_hooks(["memory_delta"])
    await run_on_turn_start(hooks, ctx)
    assert rules in ctx.messages[0].content and first.content == "Detached call"
    await run_on_turn_start(hooks, ctx)
    assert ctx.messages[0].content.count(rules) == 1
    DecisionContext.capture(ctx, []).verify(ctx.messages)
