"""Typed child wrappers finish their own receipt before the parent model resumes.

Scripted model responses exercise real tool dispatch and pause lifecycle, not
scientific output quality.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from core import child_dispatch
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint, resume_loop, run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse
from core.pause import clear_all, get_paused_run
from core.pause_driver import drive_pause_chain
from core.state import State
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools.w_common import paper_dir, read_yaml, write_yaml


def _response(name=None, arguments=None, call_id="action"):
    calls = [] if name is None else [{"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {})}}]
    return LLMResponse(content="done" if not calls else "", tool_calls=calls,
                       finish_reason="tool_calls" if calls else "stop", usage={})


def _events(state, name):
    return [event for line in state.transcript_path.read_text().splitlines()
            if (event := json.loads(line)).get("event") == name]


@pytest.fixture(autouse=True)
def _registry():
    bootstrap()
    clear_all()
    yield
    clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper,child_node,parent_node", [
    ("request_figures", "postprocess", "writing"),
    ("request_literature_evidence", "literature", "experiment"),
])
@pytest.mark.parametrize("restored", [False, True])
async def test_transparent_wrapper_recovers_exact_child_without_new_dispatch(
    tmp_path, monkeypatch, wrapper, child_node, parent_node, restored,
):
    import core.executor as executor
    import core.loader as loader

    fixture = _state(tmp_path)
    project = fixture.project_worktree
    for args in (("init", "-b", "main"), ("config", "user.name", "Wrapper test"),
                 ("config", "user.email", "wrapper-test@example.test"),
                 ("add", "."), ("commit", "-m", "Initial workspace")):
        subprocess.run(["git", "-C", str(project), *args], check=True,
                       capture_output=True, text=True)
    parent = State.new(parent_node, tmp_path / "runs", session_id="wrapper-session",
                       project_worktree=project)
    args = ({"requests": [{"intent": "Display the measured comparison", "asset_kind": "quantitative"}]}
            if wrapper == "request_figures" else {"research_question": "Find the method's original equation"})
    call_id = "original-wrapper-call"
    parent_harness = NodeHarness(node_type=parent_node, system_prompt="wrapper fixture",
        tools=[wrapper], callable_nodes=[child_node], max_turns=5, post_run_flow="none", kb_query="_disable")
    child_harness = NodeHarness(node_type=child_node, system_prompt="child fixture",
        tools=["request_human_input", "write_file"], max_turns=5, post_run_flow="none", kb_query="_disable")
    original_loader = loader.load_harness
    load = lambda name: child_harness if name == child_node else original_loader(name)
    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)

    class Child:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            if self.turns == 1:
                return _response("request_human_input", {"question": "Confirm the same request"}, "child-question")
            if self.turns == 2:
                return _response("write_file", {"path": "lifecycle-result.txt", "content": "fixture result\n"}, "child-write")
            return _response()

    child_model = Child()
    monkeypatch.setattr("core.llm.LLMClient", lambda: child_model)

    class StartingAuthor:
        async def chat(self, messages, **kwargs):
            return _response(wrapper, args, call_id)

    assert (await run_loop(parent_harness, parent, [LLMMessage(role="user", content="Complete the child request")],
                           StartingAuthor())).status == "paused"
    saved = child_dispatch.checkpoint(parent)
    paused = next(json.loads(message["content"]) for message in reversed(saved["messages"])
                  if message.get("role") == "tool" and message.get("tool_call_id") == call_id)
    child_id = paused["child_run_id"]
    original_policy = paused.get("policy_applied")
    if wrapper == "request_figures":
        brief = read_yaml(paper_dir(parent) / "brief.yaml")
        brief["language"]["figures"] = "zh" if original_policy["text_language"] == "en" else "en"
        write_yaml(parent, paper_dir(parent) / "brief.yaml", brief)

    class FinishingAuthor:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            receipt = next(json.loads(message.content) for message in reversed(messages)
                           if message.role == "tool" and message.tool_call_id == call_id)
            assert receipt["status"] == "success", receipt
            assert receipt["child_run_id"] == child_id
            assert receipt["child_status"] == "completed"
            if wrapper == "request_figures":
                assert receipt["policy_applied"] == original_policy
                assert "read_dossier" in receipt["next"]
                assert len(_events(parent, "writing_figures_requested")) == 1
            return _response()

    author = FinishingAuthor()
    if restored:
        child = get_paused_run(child_id)
        result = await resume_loop(child, "Continue")
        await executor.finalize_run(child.state, child.harness, result, child.llm,
            depth=child.state.depth, sub_run_id=child.state.sub_run_id)
        child_turns = child_model.turns
        clear_all()
        parent = State.reopen(parent_node, parent.root.parent, parent.run_id, session_id="wrapper-session",
                              project_worktree=project)
        messages, _ = load_messages_checkpoint(parent)
        for _ in range(2):
            recovered = await child_dispatch.restore_paused_child(parent, call_id, child_id)
            assert recovered["result"]["child_run_id"] == child_id
            assert recovered["result"]["status"] == "success", recovered
        assert child_model.turns == child_turns
        await run_loop(parent_harness, parent, messages, author)
    else:
        get_paused_run(parent.run_id).llm = author

        async def answer(event):
            assert event.asking_run_id == child_id
            return "Continue"

        await drive_pause_chain(ask_fn=answer, finalize_fn=executor.finalize_run)
    assert author.turns == 1
    assert len(_events(parent, "subagent_call_start")) == 1
    assert len(_events(parent, "subagent_call_end")) == 1
    assert child_dispatch.load(parent, call_id) == []
    with pytest.raises(ValueError, match="exact saved execution handle"):
        await child_dispatch.restore_paused_child(parent, call_id, child_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_inputs", [False, True])
async def test_data_wrapper_reuses_native_reconciliation_for_its_exact_request(tmp_path, monkeypatch, wrong_inputs):
    """Use Data's existing native terminal fixture, not a simulated Data planner."""
    from nodes.experiment.tests.test_blocked_operation_closure import (
        _mark_child_terminal, _service_spec, _write_child_blocked_report,
    )
    from nodes.experiment.tools import contract_audit, run_contract

    parent = State.new("experiment", tmp_path / "runs", session_id="data-session")
    parent.hook_state["node_inputs"] = {"experiment_focus": "Validate the bounded operation fixture",
        "prereg_assignment": {"kind": "none", "reason": "This fixture has no preregistration"}}
    await run_contract._classify_experiment_scope(parent, scope="operation",
        operation_category="format_validation", reason="Validate an input without scientific analysis")
    validated = await contract_audit._validate_data_request_spec(parent, _service_spec())
    assert validated["status"] == "success", validated
    arguments = {"spec_id": validated["spec_id"], "user_note": "Request the declared mesh package"}
    call_id = "managed-data-call"
    call = {"id": call_id, "type": "function", "function": {
        "name": "dispatch_data_request", "arguments": json.dumps(arguments)}}
    messages = [LLMMessage(role="assistant", tool_calls=[call])]
    parent.hook_state["_current_tool_call_id_being_executed"] = call_id
    _persist_messages_checkpoint(parent, messages, turn=1)
    child = State.new("data", parent.root.parent, session_id=parent.session_id)
    launches = []

    async def accept_child(**kwargs):
        launches.append(kwargs)
        child_dispatch.prepare(parent, {"dispatch_id": "original-data-dispatch", "node_type": "data",
            "owner_tool": "run_node", "execution": {"node_type": "data", "node_inputs": kwargs["node_inputs"],
                "parent_dispatch_id": "original-data-dispatch"}})
        child_dispatch.bind(parent, "original-data-dispatch", child)
        child.append_transcript("run_start", node_type="data", session_id=parent.session_id,
            parent_run_id=parent.run_id, parent_dispatch_id="original-data-dispatch")
        return {"status": "pause", "child_run_id": child.run_id, "child_node_type": "data",
                "pause_event": {"question": "Confirm the original Data source"}}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", accept_child)
    paused = await contract_audit._dispatch_data_request(parent, **arguments)
    assert paused["status"] == "pause", paused
    messages.append(LLMMessage(role="tool", name="dispatch_data_request", tool_call_id=call_id,
                               content=json.dumps(paused)))
    parent.hook_state.pop("_current_tool_call_id_being_executed")
    _persist_messages_checkpoint(parent, messages, turn=1)
    assert child_dispatch.checkpoint(parent)["tool_dispatch"] is None

    report_id = "preprocessing_blocked_report__native_paused_data"
    _write_child_blocked_report(parent, child.run_id, report_id)
    # The native fixture's lineage is supplemented by Core's exact dispatch edge.
    child.transcript_path.write_text("")
    child.append_transcript("run_start", node_type="data", session_id=parent.session_id,
        parent_run_id=parent.run_id, parent_dispatch_id="original-data-dispatch")
    _mark_child_terminal(parent, child.run_id, status="incomplete", artifact_ids=[report_id])
    summary = json.loads(child.summary_path.read_text())
    summary.update(run_id=child.run_id, node_type="data", turns=2, state_dir=str(child.root),
                   artifacts=child.list_artifacts(own_only=True))
    child.summary_path.write_text(json.dumps(summary))
    monkeypatch.setattr("core.llm.LLMClient", lambda: object())
    if wrong_inputs:
        from core.conversation_store import write_snapshot

        saved = child_dispatch.checkpoint(parent)
        saved["child_dispatches"]["original-data-dispatch"]["execution"]["node_inputs"]["spec"] = "unrelated request"
        write_snapshot(parent.root / "messages_checkpoint.json", saved)
        parent._child_dispatches = saved["child_dispatches"]
        rejected = await child_dispatch.restore_paused_child(parent, call_id, child.run_id)
        assert rejected["result"]["error_code"] == "outer_tool_recovery_incomplete"
        delivery = contract_audit.load_input_delivery_ledger(parent)["specs"][arguments["spec_id"]]["delivery"]
        assert delivery["data_dispatch_receipt"]["dispatch_state"] == "paused_pending_result"
        assert len(launches) == 1
        return
    for _ in range(2):
        result = await child_dispatch.restore_paused_child(parent, call_id, child.run_id)
        receipt = result["result"]
        assert receipt["status"] == "success", receipt
        assert receipt["spec_id"] == arguments["spec_id"]
        assert receipt["child_run_id"] == receipt["data_run_id"] == child.run_id
        assert receipt["blocked_report_id"] == report_id
        assert receipt["data_dispatch_receipt"]["dispatch_state"] == "resumed_terminal"
    delivery = contract_audit.load_input_delivery_ledger(parent)["specs"][arguments["spec_id"]]["delivery"]
    assert not delivery.get("data_terminally_blocked")
    assert not delivery.get("fallback_authorized")
    assert len(_events(parent, "data_request_dispatched")) == 1
    assert len(launches) == 1
