"""Research data may itself describe the tokenizer, including its control words."""
import asyncio
import json

import pytest

from core import summarizer as sm
from core.conversation_store import jsonable_to_msg, msg_to_jsonable
from core.harness import NodeHarness
from core.llm import LLMImage, LLMMessage, LLMResponse, _msg_to_dict, multimodal_user_message
from core.state import State


def _call(text):
    return {"id": "eot", "type": "function",
            "function": {"name": "inspect_config", "arguments": json.dumps({"text": text})}}


def test_research_data_round_trips_through_every_budget():
    enc = sm._get_encoder()
    if enc is None:
        pytest.skip("real tokenizer vocabulary unavailable")
    harness = NodeHarness(node_type="experiment", tools=[], max_turns=2)
    for token in enc.special_tokens_set:
        body = f"科研样本\n{token}\0{token}🧪"
        count = len(enc.encode_ordinary(body))
        assert sm.estimate_text_tokens(body) == count
        messages = [LLMMessage(role=r, content=body) for r in ("system", "user")]
        messages += [LLMMessage(role="assistant", content=body, reasoning_content=body,
                                tool_calls=[_call(body)]),
                     LLMMessage(role="tool", tool_call_id="eot", content=body)]
        records = [msg_to_jsonable(m) for m in messages]
        restored = [jsonable_to_msg(r) for r in json.loads(json.dumps(records))]
        expected = 4 * len(messages) + 5 * count + len(enc.encode_ordinary(str(_call(body))))
        assert sm.estimate_tokens(restored) == expected
        assert sm.derived_tool_budget_bytes(harness, None, restored) > 0
        assert sm.presend_overflow(harness, None, restored, output_tokens=128)[0] >= expected
        assert [_msg_to_dict(m) for m in restored] == [_msg_to_dict(m) for m in messages]
        assert [msg_to_jsonable(m) for m in restored] == records


def test_runtime_failure_falls_back_only_for_failed_text(monkeypatch, caplog):
    class Encoder:
        def encode_ordinary(self, text):
            if text.startswith("敏"):
                raise ValueError(text)
            return [0]

    monkeypatch.setattr(sm, "_TIKTOKEN_ENC", Encoder())
    secret = "敏感实验文本"
    msg = LLMMessage(role="assistant", content=secret, reasoning_content="good")
    assert sm.estimate_tokens([msg]) == 4 + len(secret.encode()) + 1
    assert "ValueError" in caplog.text and secret not in caplog.text
    assert sm.estimate_text_tokens("still good") == 1


def test_image_data_is_not_text(monkeypatch):
    msg = multimodal_user_message("示例 <|endoftext|>", [LLMImage(b"not text")])
    text = msg.content[0]["text"]
    before = _msg_to_dict(msg)
    for offline in (False, True):
        if offline:
            monkeypatch.setattr(sm, "_TIKTOKEN_ENC", False)
        assert sm.estimate_tokens([msg]) == 4 + sm.estimate_text_tokens(text)
        assert sm._render_messages_for_compression([msg]) == "[user]: " + text
        assert _msg_to_dict(msg) == before


def test_special_text_survives_real_tool_loop_and_checkpoint(tmp_path, monkeypatch):
    from core import tool_registry
    from core.agent_loop import run_loop
    from core.tool_registry import ToolDefinition

    text = "tokenizer_config.json <|endoftext|> <|fim_middle|> π"
    calls = []

    async def inspect_config(state, **args):
        calls.append(args)
        return {"status": "success", "echo": args["text"], "path": "文件-\udcff"}

    definition = ToolDefinition(name="inspect_config", description=text,
                                parameters_schema={"type": "object", "properties": {
                                    "text": {"type": "string", "description": text}}},
                                allowed_node_types=["experiment"])
    monkeypatch.setitem(tool_registry._REGISTRY.tools, definition.name, definition)
    monkeypatch.setitem(tool_registry._REGISTRY.executors, definition.name, inspect_config)

    class Client:
        async def chat(self, messages, **kwargs):
            if not calls:
                return LLMResponse(content=None, reasoning_content=text,
                                   tool_calls=[_call(text)], finish_reason="tool_calls", usage={})
            assert any(m.role == "tool" and json.loads(m.content)["echo"] == text for m in messages)
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    state = State.new(node_type="experiment", base_dir=tmp_path)
    harness = NodeHarness(node_type="experiment", system_prompt="sys", tools=[definition.name], max_turns=3)
    asyncio.run(run_loop(harness, state, [LLMMessage(role="user", content=text)], Client()))
    assert calls == [{"text": text}]
    records = json.loads((state.root / "messages_checkpoint.json").read_text())["messages"]
    assert any(r["role"] == "tool" and json.loads(r["content"])["echo"] == text for r in records)
    receipt = next(r for r in records if r["role"] == "tool")
    assert json.loads(receipt["content"])["path"] == "文件-\udcff"
    assert sm.estimate_tokens([jsonable_to_msg(r) for r in records]) > 0


@pytest.mark.parametrize("raw", [
    "null", '["looks", "valid"]', "false", '42', [], 42,
    '{"value":NaN}', '{"value":1e999}', '{"value":"\\udc80"}',
    '{"value":' + "9" * 5000 + "}", '{"value":' + "[" * 3000 + "]" * 3000 + "}",
], ids=["null", "array", "false", "scalar", "native-list", "native-int",
        "nan", "overflow", "unpaired", "integer", "depth"])
def test_unusable_arguments_never_execute_or_reenter_wire(raw, tmp_path, monkeypatch):
    from core import tool_registry
    from core.agent_loop import run_loop
    from core.llm import _parse_chat_response, sanitize_tool_calls_for_wire

    executed = []

    async def no_dispatch(*args, **kwargs):
        executed.append(True)
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "execute", no_dispatch)
    call = _call("")
    call["function"]["arguments"] = raw
    response = _parse_chat_response({"choices": [{"message": {"tool_calls": [call]},
                                                 "finish_reason": "tool_calls"}]})
    wire, repaired = sanitize_tool_calls_for_wire(response.tool_calls)
    assert repaired == ["inspect_config"]
    assert "_framework_note" in json.loads(wire[0]["function"]["arguments"])

    class Client:
        feedback = None

        async def chat(self, messages, **kwargs):
            receipts = [m for m in messages if m.role == "tool"]
            if not receipts:
                return response
            self.feedback = json.loads(receipts[-1].content)
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    client = Client()
    state = State.new(node_type="experiment", base_dir=tmp_path)
    harness = NodeHarness(node_type="experiment", system_prompt="sys", tools=["inspect_config"], max_turns=2)
    asyncio.run(run_loop(harness, state, [LLMMessage(role="user", content="go")], client))
    assert not executed
    assert client.feedback["malformed_args"] is True


def test_transcript_and_checkpoint_round_trip_unpaired_code_units(tmp_path):
    from core.conversation_store import write_snapshot

    record = {"path": "实验-\udcff", "escaped": r"\udcff", "label": "🧪"}
    state = State.new(node_type="experiment", base_dir=tmp_path)
    state.append_transcript("workspace_changed", **record)
    event = json.loads(state.transcript_path.read_text().splitlines()[-1])
    assert {key: event[key] for key in record} == record
    snapshot = state.root / "messages_checkpoint.json"
    write_snapshot(snapshot, record)
    assert json.loads(snapshot.read_text()) == record
