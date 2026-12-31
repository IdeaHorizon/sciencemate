"""Incremental recovery must agree with replay of the actual message sequence."""

import json

from core.agent_loop import _persist_messages_checkpoint
from core.checkpoint_history import BLOCK_SIZE, message_blocks
from core.conversation_store import msg_to_jsonable, tool_call_state
from core.llm import LLMMessage
from core.state import State


def _call(call_id, name="read_file"):
    return LLMMessage("assistant", tool_calls=[{"id": call_id, "function": {"name": name}}])


def _receipt(call_id, content):
    return LLMMessage("tool", content, tool_call_id=call_id)


def test_checkpoint_dispatch_and_append_skip_old_receipts(tmp_path, monkeypatch):
    state = State("unit", "literature", tmp_path)
    messages = []
    for i in range(BLOCK_SIZE * 2):
        messages.extend([_call(str(i)), _receipt(str(i), json.dumps({"old": i}))])
    messages.append(_call("current"))
    loads = json.loads
    parsed = []

    def observe(value, *args, **kwargs):
        if isinstance(value, str) and value.startswith('{"old":'):
            parsed.append(value)
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", observe)
    _persist_messages_checkpoint(state, messages, turn=1)
    assert len(parsed) == BLOCK_SIZE * 2
    parsed.clear()
    state.hook_state["_current_tool_call_id_being_executed"] = "current"
    _persist_messages_checkpoint(state, messages, turn=1)
    assert not parsed
    assert set(state._tool_dispatches) == {"current"}
    state.hook_state.clear()
    messages.append(_receipt("current", '{"status":"success"}'))
    _persist_messages_checkpoint(state, messages, turn=1)
    assert not parsed and not state._tool_dispatches


def test_checkpoint_replay_handles_reused_ids_approval_mutation_and_rollback(tmp_path):
    state = State("unit", "literature", tmp_path)
    messages = [_call("a"), _call("b"), _receipt("a", '{"status":"pause"}')]
    messages.extend(LLMMessage("user", str(i)) for i in range(BLOCK_SIZE - len(messages)))

    def check(*, include=True):
        blocks = message_blocks([msg_to_jsonable(m) for m in messages])
        result = tool_call_state(messages, state=state, blocks=blocks, include_unconfirmed=include)
        pending, paused = tool_call_state(messages, include_unconfirmed=include)
        assert list(result[0].items()) == list(pending.items())
        assert result[1] == paused
        return result

    pending, paused = check()
    assert pending == {"b": "read_file"} and paused == {"a"}
    pending.clear()
    paused.clear()
    check()
    messages.extend([_call("a", "submit_job"), _receipt("a", '{"outcome":"unknown","do_not_resubmit":true}')])
    assert check() == ({"b": "read_file", "a": "submit_job"}, set())
    assert check(include=False) == ({"b": "read_file"}, set())
    check()
    messages[1].tool_calls[0]["function"]["name"] = "edited"
    messages[2].content = '{"status":"pause","paused_jobs":["j"]}'
    check()
    messages.extend([_receipt("b", "invalid"), _receipt("a", '{"status":"pause"}')])
    assert check() == ({}, {"a"})
    # Cross another full boundary with legacy and non-object receipts.
    for i in range(BLOCK_SIZE):
        content = (None, [], [{"text": "legacy"}], "false", "null", "[]")[i % 6]
        messages.extend([_call(str(i)), _receipt(str(i), content)])
    assert check() == ({}, {"a"})
    del messages[BLOCK_SIZE:]
    assert check() == ({"a": "read_file", "b": "edited"}, {"a"})
    messages[1:3] = reversed(messages[1:3])
    messages[2].tool_calls[0]["id"] = "a"
    assert check() == ({"a": "edited"}, set())
    messages.clear()
    assert check() == ({}, set())


def test_nonstandard_ids_with_identical_json_still_use_the_actual_call_id(tmp_path):
    from enum import Enum

    class Id(str, Enum):
        TOOL = "a"

    state = State("unit", "literature", tmp_path)
    for identifier in (Id.TOOL, "a"):
        messages = [_call(identifier, name=Id.TOOL)]
        blocks = message_blocks([msg_to_jsonable(m) for m in messages])
        assert tool_call_state(messages, state=state, blocks=blocks) == tool_call_state(messages)
