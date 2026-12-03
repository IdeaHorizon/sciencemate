"""Actual native session policy/lifecycle, never scientific-quality evidence."""
import json
from types import SimpleNamespace

import pytest

from core.bootstrap import bootstrap
from core.research_situation import research_under_way
from core.session_driver import next_action
from core.state import State
from core.tool_registry import execute
from tests.test_project_workspace import _worktree

bootstrap()


def owner(tmp_path):
    state = State.new("research", tmp_path / "runs", project_id="p",
                      project_worktree=_worktree(tmp_path))
    state.is_conversational_owner = True
    state.hook_state.update(autonomy_mode="autonomous", authorized_risk_classes=[],
                            continuous_loop=True, continuous_phase="running")
    return state


@pytest.mark.asyncio
async def test_direct_work_starts_native_continuation_without_a_child_or_more_permissions(tmp_path):
    state = owner(tmp_path)
    assert not research_under_way(state)
    await execute("read_file", state, path="paper/README.md")
    assert not research_under_way(state), "An idle inventory is not a new research task"
    await execute("write_file", state, path="paper/analysis/result.txt", content="actual calculation output")
    assert research_under_way(state)
    action = await next_action(state, "More analysis remains.\nCONTINUOUS_STATUS: continue",
                               reason="completed", allow_child_wait=False)
    assert action.kind == "prompt"
    assert "reviewer→curator→decision 审批链" in action.prompt
    assert "依次启动 target_node" not in action.prompt
    assert "auto-approve 与 bypass 已开启" not in action.prompt
    assert state.hook_state["authorized_risk_classes"] == []


@pytest.mark.asyncio
async def test_actual_author_edits_change_shared_progress_fingerprint_and_noop_does_not(tmp_path):
    import chat
    state = owner(tmp_path)
    initial = chat._continuous_progress_fingerprint(state)
    await execute("write_file", state, path="paper/result.txt", content="actual finding")
    changed = chat._continuous_progress_fingerprint(state)
    assert changed != initial
    await execute("write_file", state, path="paper/result.txt", content="actual finding")
    assert chat._continuous_progress_fingerprint(state) == changed


@pytest.mark.asyncio
async def test_native_end_facts_return_to_same_owner_once_without_a_scientific_veto(tmp_path):
    from nodes.research.hooks import _end
    state = owner(tmp_path)
    await execute("write_file", state, path="paper/manuscript/main.tex", content="\\documentclass{article}\\begin{document}Actual draft\\end{document}")
    await _end(SimpleNamespace(state=state), None)
    facts = state.hook_state["research_completion_observation"]
    assert facts["delivery"]["available_files"]
    assert facts["scientific_approval_implied"] is False
    reply = "Real draft supplied; review and PDF checks remain incomplete.\nCONTINUOUS_STATUS: complete"
    first = await next_action(state, reply, reason="completed", allow_child_wait=False)
    assert first.kind == "prompt" and "刚结束的一轮" in first.prompt
    scheduled_again = await next_action(state, reply, reason="woken_by_inbox", allow_child_wait=False)
    assert scheduled_again.kind == "prompt", "Scheduling is not consuming the feedback"
    from core.llm import LLMMessage
    from nodes.research.hooks import _response
    _response(SimpleNamespace(state=state, messages=[LLMMessage(role="user", content=first.prompt)]), None)
    from core.conversation_store import state_snapshot, restore_snapshot
    persisted = json.loads(json.dumps(state_snapshot(state)))
    state.hook_state.clear()
    restore_snapshot(state, persisted)
    assert research_under_way(state)
    second = await next_action(state, reply, reason="completed", allow_child_wait=False)
    assert second.kind == "stop" and second.reason == "research_complete"
    assert state.hook_state["continuous_phase"] == "complete"


@pytest.mark.asyncio
async def test_unavailable_change_observer_does_not_hide_a_real_native_draft(tmp_path, monkeypatch):
    from core import project_workspace
    from nodes.research.hooks import _end
    state = owner(tmp_path)
    def unavailable(_state):
        raise OSError("observer unavailable")
    monkeypatch.setattr(project_workspace, "workspace_delta", unavailable)
    result = await execute("write_file", state, path="paper/manuscript/main.tex", content="Actual source")
    assert result["status"] == "success"
    assert not state.hook_state.get("workspace_activity_fingerprint")
    await _end(SimpleNamespace(state=state), None)
    assert research_under_way(state), "Actual native output evidence survives an unavailable change observer"
    action = await next_action(state, "CONTINUOUS_STATUS: complete", reason="completed", allow_child_wait=False)
    assert action.kind == "prompt"


@pytest.mark.asyncio
async def test_a_project_file_cannot_invent_a_native_completion_observation(tmp_path):
    state = owner(tmp_path)
    await execute("write_file", state, path="paper/research_completion_observation.json",
                  content=json.dumps({"owner_run_id":state.run_id,"issue_states":{"fake":"open"}}))
    action = await next_action(state, "CONTINUOUS_STATUS: complete", reason="completed", allow_child_wait=False)
    assert action.kind == "stop"


@pytest.mark.asyncio
async def test_new_pdf_source_facts_are_offered_again_but_not_retried_until_green(tmp_path):
    from nodes.research.hooks import _end
    state = owner(tmp_path)
    for content in ["First actual source", "Changed actual source"]:
        await execute("write_file", state, path="paper/manuscript/main.tex", content=content)
        await _end(SimpleNamespace(state=state), None)
        state.hook_state["continuous_phase"] = "running"
        action = await next_action(state, "CONTINUOUS_STATUS: complete", reason="completed", allow_child_wait=False)
        assert action.kind == "prompt"
        from core.llm import LLMMessage
        from nodes.research.hooks import _response
        _response(SimpleNamespace(state=state, messages=[LLMMessage(role="user", content=action.prompt)]), None)
    last = await next_action(state, "Limits disclosed.\nCONTINUOUS_STATUS: complete", reason="completed", allow_child_wait=False)
    assert last.kind == "stop"


@pytest.mark.asyncio
async def test_common_native_driver_runs_same_owner_again_with_its_actual_end_observation(tmp_path):
    from core.harness import NodeHarness
    from core.llm import LLMMessage, LLMResponse
    from core.session_driver import run_turn, SessionFrontend
    import nodes.research.hooks  # register the actual native end/context hooks
    state = owner(tmp_path)
    messages = [LLMMessage(role="user", content="Write the actual local draft and report incomplete checks.")]
    harness = NodeHarness(node_type="research", system_prompt="Lifecycle regression only.",
        tools=["write_file"], max_turns=4, post_run_flow="none", kb_query="_disable",
        loop_hooks=["research_continuity", "research_delivery_observation"])

    class Model:
        model = "scripted-lifecycle-only"
        calls = 0
        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                    "id":"actual-source-write", "type":"function", "function":{
                        "name":"write_file", "arguments":json.dumps({"path":"paper/manuscript/main.tex",
                            "content":"Actual native driver draft"})}}])
            if self.calls == 3:
                import hashlib
                assert any("刚结束的一轮" in (m.content or "") for m in messages)
                digest = hashlib.sha256(b"Actual native driver draft").hexdigest()
                assert any(digest in (m.content or "") for m in messages)
                assert (state.project_worktree/"paper/manuscript/main.tex").read_text() == "Actual native driver draft"
            return LLMResponse(content="Actual source is supplied. PDF/review are incomplete.\nCONTINUOUS_STATUS: complete",
                               tool_calls=[], finish_reason="stop", usage={})

    model = Model()
    before = state.run_id
    outcome = await run_turn(state, harness, messages, model, messages[0].content, frontend=SessionFrontend())
    action = await next_action(state, outcome.reply, reason=outcome.status, allow_child_wait=False)
    assert action.kind == "prompt"
    outcome = await run_turn(state, harness, messages, model, action.prompt,
                             frontend=SessionFrontend(), framework_continuation=True)
    action = await next_action(state, outcome.reply, reason=outcome.status, allow_child_wait=False)
    assert action.kind == "stop"
    assert model.calls == 3 and state.run_id == before


@pytest.mark.asyncio
async def test_stdout_only_science_continues_to_the_promised_writing_operation(tmp_path):
    import hashlib
    state = owner(tmp_path)
    result = await execute("execute_python", state, code="print(sum([2, 3, 7]))")
    assert result["status"] == "success" and result["stdout_tail"].strip() == "12", result
    proof = state.hook_state["last_local_calculation"]
    from pathlib import Path
    assert hashlib.sha256(Path(proof["executed_source"]).read_bytes()).hexdigest() == proof["executed_source_sha256"]
    assert research_under_way(state)
    action = await next_action(state, "I will write the actual article now.",
                               reason="completed", allow_child_wait=False)
    assert action.kind == "prompt", action


@pytest.mark.asyncio
async def test_populated_intake_allows_one_real_action_without_inventing_a_topic(tmp_path):
    from core.llm import LLMMessage
    from core.research_continuation import begin_user_request, consume_feedback
    state = owner(tmp_path)
    (state.project_worktree / "sources").mkdir(exist_ok=True)
    (state.project_worktree / "sources" / "observations.csv").write_text("x\n2\n3\n")
    begin_user_request(state, "Please recheck the sum of my observations")
    async def following(reply):
        return await next_action(state, reply, reason="completed", allow_child_wait=False)
    assert (await following("I need the definition.\nCONTINUOUS_STATUS: blocked")).kind == "stop"
    assert (await following("Hello!\nCONTINUOUS_STATUS: complete")).kind == "stop"
    first = await following("I will inspect the original data.")
    assert first.kind == "prompt" and "take that action" in first.prompt
    assert (await following("I will inspect the original data.")).prompt == first.prompt
    consume_feedback(state, [LLMMessage(role="user", content=first.prompt)])
    assert (await following("I will inspect the original data.")).reason == "no_research_yet"
    assert not research_under_way(state)
    begin_user_request(state, "Please compute the average instead.")
    assert (await following("I will read the data.")).prompt != first.prompt
    assert state.hook_state["authorized_risk_classes"] == []


@pytest.mark.asyncio
async def test_chat_result_with_measured_values_is_not_an_unfinished_manuscript(tmp_path):
    from core.llm import framework_notice_body
    from nodes.research.hooks import _context, _end
    from nodes.writing.tools.w_measurements import _run_measurements

    state = owner(tmp_path)
    source = state.project_worktree / "observations"
    source.write_text("13")
    script = ("import json,sys\nfrom pathlib import Path\nn=int(Path(sys.argv[1]).read_text())\n"
              "Path(sys.argv[-1], 'results.json').write_text(json.dumps({'n':dict(value=n,unit='items',"
              "population='inventory',definition='recorded count')}))\n")
    record = await _run_measurements(state, "counts", inputs=[str(source)], source=script)
    assert record["status"] == "success", record
    await execute("execute_python", state, code="print(13)")
    ctx = SimpleNamespace(state=state)
    assert "CONTINUOUS_STATUS" in framework_notice_body(_context(ctx))
    await _end(ctx, None)
    facts = state.hook_state["research_completion_observation"]
    assert facts["last_local_calculation"]
    assert not facts["delivery"]["available_files"]
    missing = await next_action(state, "The original inventory contains 13 items.", reason="completed",
                                allow_child_wait=False)
    assert missing.kind == "prompt" and "上一条答复缺少" in missing.prompt
    assert "源码/PDF" not in missing.prompt
    done = await next_action(state, "The original inventory contains 13 items.\nCONTINUOUS_STATUS: complete",
                             reason="completed", allow_child_wait=False)
    assert done.kind == "stop" and done.reason == "research_complete"
