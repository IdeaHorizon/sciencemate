"""Real Core save/ack/recovery boundaries; these do not evaluate paper quality."""
import json
import sys
from types import ModuleType

import pytest

from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from nodes.writing.tests.test_submit_work_yield import SubmittedDraft


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_revision_result", [False, True])
async def test_explicit_saved_revision_returns_once_without_reusing_previous_stage_save(tmp_path, monkeypatch, lose_revision_result):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    import core.agent_loop as core_loop
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    phases = []

    class Finish(SubmittedDraft):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type != "writing" or not self.author_calls:
                return await super().chat(messages, **kwargs)
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            stage = json.loads((state.root / "writing_execution.json").read_text())["stage"]
            phases.append(stage)
            readings = [m.content for m in messages
                        if (m.context_slot or "").startswith("writing-article-edit:")]
            if stage == "author_revision":
                assert len(readings) == 1
                assert "MoE" in readings[0] and "shared_magnitudes" in readings[0]
                assert "Edit without changing scientific meaning" in readings[0]
                assert any("Actual native scientific opinion" in (m.content or "") for m in messages)
            else:
                assert not readings
            assert phases in [["author_revision"], ["author_revision", "layout_revision"]], "A saved revision needs no extra author model stop"
            assert self.review_steps == 2, "The native opinion must actually exist before revision"
            return response("submit_manuscript", {"source_only": True, "finish_author_segment": True}, call_id="saved-" + stage)

    visual = ModuleType("nodes.writing.visual_work")
    async def no_pdf(state, *, phase_key):
        return {"status": "unavailable", "reason": "No PDF in this lifecycle fixture", "pages_observed": []}
    visual.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    script = Finish(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    persist = core_loop._persist_messages_checkpoint
    lost = False
    def save_then_lose(state, messages, *, turn):
        nonlocal lost
        persist(state, messages, turn=turn)
        receipt = state.hook_state.get("_core_segment_receipt") or {}
        if lose_revision_result and not lost and (receipt.get("segment") or {}).get("stage") == "author_revision:0" and (receipt.get("result") or {}).get("terminal_cause") == "node_work_yield":
            lost = True
            raise OSError("Actual revised save committed before adapter transition")
    monkeypatch.setattr(core_loop, "_persist_messages_checkpoint", save_then_lose)
    if lose_revision_result:
        with pytest.raises(OSError, match="before adapter transition"):
            await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        writer_id = script.author_calls[0][0]
        result = await _run_node_tool(parent, node_type="writing", resume_run_id=writer_id, node_inputs=inputs)
    else:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        writer_id = result["child_run_id"]
    assert result["status"] == "success", result
    assert phases == ["author_revision", "layout_revision"]
    assert len({identifier for identifier, _ in script.author_calls}) == 1
    work = json.loads((parent.root.parent / writer_id / "writing_execution.json").read_text())
    assert work["stage"] == "done" and work["used_turns"] == 3
    assert work["stage_results"]["author_revision:0"]["terminal_cause"] == "node_work_yield"
    assert work["stage_results"]["layout_revision:0"]["terminal_cause"] == "node_work_yield"
    lines = (parent.root.parent / writer_id / "transcript.jsonl").read_text().splitlines()
    events = [item for item in map(json.loads, lines) if item["event"] == "writing_editorial_context"]
    assert [item["stage"] for item in events] == ["author_draft:0", "author_revision:0"]
    assert events[1]["source_chars"] == events[1]["total_chars"] > 20000


@pytest.mark.asyncio
async def test_ordinary_revision_export_remains_a_checkpoint(tmp_path, monkeypatch):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    stages = []
    class Intermediate(SubmittedDraft):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type != "writing" or not self.author_calls:
                return await super().chat(messages, **kwargs)
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            stage = json.loads((state.root / "writing_execution.json").read_text())["stage"]
            stages.append(stage)
            if len(stages) == 1:
                return response("submit_manuscript", {"source_only": True}, call_id="intermediate-revision")
            if len(stages) == 2:
                assert stage == "author_revision"
                return response("submit_manuscript", {"source_only": True, "finish_author_segment": True}, call_id="complete-revision")
            assert stage == "layout_revision" and len(stages) == 3
            return response(text="Layout work finished; current fixture has no PDF.")
    visual = ModuleType("nodes.writing.visual_work")
    async def no_pdf(state, *, phase_key):
        return {"status": "unavailable", "pages_observed": []}
    visual.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    script = Intermediate(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    assert stages == ["author_revision", "author_revision", "layout_revision"]


@pytest.mark.asyncio
async def test_new_instruction_resumes_the_same_revision_after_the_previous_execution_was_stopped(tmp_path, monkeypatch):
    from core import cancellation
    from shared.tools.run_node import _run_node_tool

    parent, inputs, evidence = parent_and_inputs(tmp_path)
    interrupted = []
    resumed = []

    class Writer(SubmittedDraft):
        async def chat(self, messages, **kwargs):
            state = cancellation.current_state()
            if state.node_type != "writing" or not self.author_calls:
                return await super().chat(messages, **kwargs)
            stage = json.loads((state.root / "writing_execution.json").read_text())["stage"]
            if stage == "author_revision" and not interrupted:
                interrupted.append((state.run_id, state.execution.id))
                cancellation.request(state, reason="Stop this execution", requested_by="user_stop:author")
                return response(text="Interrupted")
            resumed.append((state.run_id, state.execution.id, stage))
            return response("submit_manuscript", {"source_only": True, "finish_author_segment": True},
                            call_id="after-stop-" + stage)

    visual = ModuleType("nodes.writing.visual_work")
    async def no_pdf(state, *, phase_key):
        return {"status": "unavailable", "pages_observed": []}
    visual.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    script = Writer(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    stopped = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert stopped["status"] == "cancelled" and not resumed
    writer_id, old_execution = interrupted[0]
    restarted = await _run_node_tool(parent, node_type="writing", resume_run_id=writer_id,
                                     node_inputs={"task": "Continue the saved manuscript revision."})
    assert restarted["status"] == "success", (restarted["status"], resumed)
    assert resumed[0][0] == writer_id and resumed[0][1] != old_execution
    assert [r[2] for r in resumed].count("author_revision") == 1
