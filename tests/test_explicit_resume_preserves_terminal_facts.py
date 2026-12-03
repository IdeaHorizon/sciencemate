"""Native checkpoint assembly checks; these fixtures are not science trials."""
import asyncio
import json

import pytest

from core.agent_loop import _persist_messages_checkpoint
from core.bootstrap import bootstrap
from core.executor import execute_node
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.pause import clear_all
from core.state import State


@pytest.mark.parametrize("prior", [
    {"status": "completed", "loop_terminal": {"kind": "stop", "cause": "model_finished"}},
    {"status": "failed", "loop_terminal": {"kind": "failure", "cause": "progress_circuit_break"}},
    {"status": "cancelled", "loop_terminal": {"kind": "cancelled", "cause": "external_kill"}},
    None,
    "unreadable-summary",
    ["invalid summary shape"],
])
def test_exact_checkpoint_continuation_carries_real_previous_outcome(tmp_path, monkeypatch, prior):
    bootstrap()
    clear_all()
    harness = NodeHarness(node_type="literature", system_prompt="continuity fixture",
                          tools=[], max_turns=20, required_outputs=[],
                          required_output_artifact_types=[], kb_query="_disable")
    state = State.new(node_type="literature", base_dir=tmp_path)
    state.append_transcript("run_start", node_type="literature")
    original = state.root / "saved-computation.txt"
    original.write_text("Existing input observation must survive continuation.")
    _persist_messages_checkpoint(state, [
        LLMMessage(role="user", content="Original task contract and scope."),
        LLMMessage(role="assistant", content="Saved prior source observations and calculation result."),
    ], turn=3)
    if prior is not None:
        state.summary_path.write_text(prior if isinstance(prior, str) else json.dumps(prior))
    seen = {}

    async def capture_loop(harness, resumed, messages, llm):
        seen.update(run_id=resumed.run_id, messages=messages)
        raise RuntimeError("fixture stops before a model request")

    monkeypatch.setattr("core.executor.run_loop", capture_loop)
    try:
        with pytest.raises(RuntimeError, match="fixture stops"):
            asyncio.run(execute_node(
                "literature", state_dir=tmp_path, resume_run_id=state.run_id,
                harness_override=harness,
                node_inputs={"research_question": "Continue with this explicit revision delta."},
            ))
        assert seen["run_id"] == state.run_id
        texts = [message.content for message in seen["messages"] if isinstance(message.content, str)]
        assert "Original task contract and scope." in texts
        assert "Saved prior source observations and calculation result." in texts
        assert any("Continue with this explicit revision delta." in text for text in texts)
        assert not any("轮之后被进程中断" in text for text in texts)
        events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
        resume = next(row for row in events if row["event"] == "run_resumed_after_interruption")
        expected = ({"status": prior["status"], **prior["loop_terminal"]}
                    if isinstance(prior, dict) else {})
        assert resume["prior_terminal"] == expected
        if expected:
            assert any(expected["cause"] in text for text in texts)
        assert original.read_text() == "Existing input observation must survive continuation."
        assert list(tmp_path.glob("*/transcript.jsonl")) == [state.transcript_path]
    finally:
        clear_all()
