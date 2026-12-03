"""Model-visible consequences, not execution status or scientific approval."""
import pytest
from core.state import State
from core.tool_registry import execute
from core.tool_consequences import take_workspace_consequences
from tests.test_project_workspace import _worktree


@pytest.mark.asyncio
async def test_actual_edit_and_successful_identical_write_are_distinguishable(tmp_path):
    project = _worktree(tmp_path)
    state = State.new("research", tmp_path/"runtime", project_id="p", project_worktree=project)
    first = await execute("write_file", state, path="paper/actual.txt", content="Actual finding")
    assert first["status"] == "success"
    assert "workspace_changes" not in first
    observation, = take_workspace_consequences(state)
    assert observation["observation"] == "observed"
    assert "paper/actual.txt" in observation["changed_paths"]
    second = await execute("write_file", state, path="paper/actual.txt", content="Actual finding")
    assert second["status"] == "success"
    observation, = take_workspace_consequences(state)
    assert observation["observation"] == "unchanged"
    assert observation["changed_path_count"] == 0
    assert observation["scientific_progress_implied"] is False


@pytest.mark.asyncio
async def test_failed_observation_does_not_claim_no_change_or_retry_a_completed_write(tmp_path, monkeypatch):
    from core import project_workspace
    project = _worktree(tmp_path)
    state = State.new("research", tmp_path/"runtime", project_id="p", project_worktree=project)
    def unavailable(_):
        raise OSError("actual observer unavailable")
    monkeypatch.setattr(project_workspace, "workspace_delta", unavailable)
    result = await execute("write_file", state, path="paper/actual.txt", content="Preserve actual output")
    assert result["status"] == "success"
    assert (project/"paper/actual.txt").read_text() == "Preserve actual output"
    observation, = take_workspace_consequences(state)
    assert observation["observation"] == "unavailable"
    assert observation["changed_path_count"] is None


@pytest.mark.asyncio
async def test_normal_core_delivers_actual_observation_without_mutating_receipt_or_extra_turn(tmp_path):
    from core.agent_loop import run_loop
    from core.harness import NodeHarness
    from core.llm import LLMMessage, LLMResponse
    project = _worktree(tmp_path)
    state = State.new("research", tmp_path/"runtime", project_id="p", project_worktree=project)
    class ActualLoop:
        model = "scripted-lifecycle-only"
        calls = 0
        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                    "id":"actual-edit", "type":"function", "function":{
                        "name":"write_file", "arguments":'{"path":"paper/actual.txt","content":"Actual bytes"}'}}])
            import json
            receipt = next(m for m in messages if m.role == "tool" and m.tool_call_id == "actual-edit")
            assert "workspace_changes" not in json.loads(receipt.content)
            observed = [m.content for m in messages if "changed_path_count" in (m.content or "")]
            assert observed and "paper/actual.txt" in observed[-1]
            return LLMResponse(content="Observed actual file; no scientific claim.", tool_calls=[], finish_reason="stop", usage={})
    model = ActualLoop()
    harness = NodeHarness(node_type="research",system_prompt="Lifecycle only.",tools=["write_file"],
        max_turns=2,post_run_flow="none",kb_query="_disable")
    await run_loop(harness,state,[LLMMessage(role="user",content="Write actual bytes.")],model)
    assert model.calls == 2
