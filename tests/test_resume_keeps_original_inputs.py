"""A real checkpoint owns original fields; callers send only the new delta."""
import asyncio

import pytest

from core.agent_loop import _persist_messages_checkpoint
from core.bootstrap import bootstrap
from core.executor import execute_node
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.pause import clear_all
from core.state import State


@pytest.mark.parametrize("node", ["data", "analysis", "experiment", "literature", "derivation", "observation", "postprocess"])
def test_partial_resume_preserves_actual_checkpoint_inputs_without_repeating_them(tmp_path, monkeypatch, node):
    bootstrap()
    clear_all()
    state = State.new(node, tmp_path)
    original = {"configuration": {"rows": list(range(1000)), "tolerance": 1e-9},
                "source_path": "existing-supplied-data.csv", "task": "Original scoped work"}
    state.hook_state["node_inputs"] = original
    _persist_messages_checkpoint(state, [LLMMessage(role="user", content="Original task and source context")], turn=2)
    harness = NodeHarness(node_type=node, system_prompt="Native resume check", tools=[],
                          max_turns=5, kb_query="_disable", required_outputs=[])
    seen = {}

    async def capture(h, resumed, messages, llm):
        seen.update(inputs=resumed.hook_state["node_inputs"], messages=messages, run_id=resumed.run_id)
        raise RuntimeError("Stop before model invocation")

    monkeypatch.setattr("core.executor.run_loop", capture)
    monkeypatch.setattr("core.custom_loop.resolve_custom_loop", lambda _: None)
    try:
        with pytest.raises(RuntimeError, match="Stop before model"):
            asyncio.run(execute_node(node, state_dir=tmp_path, resume_run_id=state.run_id,
                harness_override=harness, node_inputs={"revision_note": "Also report the actual input size"}))
        assert seen["run_id"] == state.run_id
        assert seen["inputs"] == {**original, "revision_note": "Also report the actual input size"}
        current = seen["messages"][-1].content
        assert "Also report the actual input size" in current
        assert "configuration" not in current and "existing-supplied-data.csv" not in current
    finally:
        clear_all()
