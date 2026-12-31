"""Assert the exact provider input independently of context measurements and replay."""

import httpx
import pytest

from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage
from core.state import State
from core.tool_registry import get_tool, to_openai_schema


@pytest.mark.asyncio
async def test_history_and_new_receipt_reach_the_wire_byte_for_byte(tmp_path, monkeypatch):
    bootstrap()
    model = LLMClient(model="probe", base_url="https://provider.test", api_key="", max_retries=0)
    harness = NodeHarness(
        node_type="literature",
        system_prompt="Protocol",
        tools=["list_artifacts"],
        max_turns=30,
        max_context_tokens=1_000_000,
    )
    history = [
        {"role": "system", "content": "Protocol"},
        {"role": "user", "content": "保留 A、B 两组。\nKeep 0.70 ± 0.02."},
    ]

    def assistant(i):
        call = {
            "id": f"read-{i}",
            "type": "function",
            "function": {
                "name": "list_artifacts",
                "arguments": f'{{"artifact_type": "sample-{i}"}}',
            },
        }
        return {
            "role": "assistant",
            "content": "Check.",
            "tool_calls": [call],
            "reasoning_content": f"Compare group {i}.",
        }

    def receipt(i):
        return {
            "role": "tool",
            "content": '{"status": "success", "artifacts": []}',
            "tool_call_id": f"read-{i}",
            "name": "list_artifacts",
        }

    for i in range(128):
        history.extend([assistant(i), receipt(i)])

    def expected(messages):
        return httpx.Request(
            "POST",
            model.base_url,
            json={
                "model": "probe",
                "messages": messages,
                "max_tokens": harness.max_output_tokens,
                "temperature": harness.temperature,
                "tools": [to_openai_schema(get_tool("list_artifacts"))],
                "tool_choice": "auto",
            },
        ).content

    expected_bodies = [expected(history), expected(history + [assistant(128), receipt(128)])]
    bodies = []
    replies = iter(
        [("tool_calls", assistant(128)), ("stop", {"role": "assistant", "content": "Done."})]
    )

    async def capture(self, outgoing, **kwargs):
        bodies.append(outgoing.content)
        finish, message = next(replies)
        return httpx.Response(
            200, request=outgoing, json={"choices": [{"message": message, "finish_reason": finish}]}
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    messages = [LLMMessage(**item) for item in history]
    state = State("probe", "literature", tmp_path)
    result = await run_loop(harness, state, messages, model)
    assert result.status == "completed"
    assert bodies == expected_bodies
