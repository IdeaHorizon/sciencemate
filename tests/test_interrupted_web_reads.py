"""Losing a transient page is not an unknown write and must not incur another request."""

import json

import pytest

from core import research_isolation, tool_registry
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint
from core.bootstrap import bootstrap
from core.conversation_store import reconcile_reentrant_calls, unresolved_tool_calls
from core.llm import LLMMessage
from shared.tools import web
from tests.test_continuous_research import call
from tests.test_harness_owns_job_wait import state_at


@pytest.fixture
def session(tmp_path, monkeypatch):
    bootstrap()
    state = state_at(tmp_path)
    state.hook_state.update(autonomy_mode="autonomous")

    async def forbidden(*args, **kwargs):
        pytest.fail("Recovery must not issue a new external request")

    monkeypatch.setattr(web, "_http_get", forbidden)
    return state


def interrupted(name, key, **kwargs):
    return [
        LLMMessage(role="assistant", tool_calls=call(name, key, **kwargs).tool_calls),
        LLMMessage(
            role="tool",
            name=name,
            tool_call_id=key,
            content='{"status":"deferred","outcome":"unknown","do_not_resubmit":true}',
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("web_fetch", {"url": "https://example.org/page"}),
        ("web_search", {"query": "study"}),
    ],
)
async def test_lost_response_is_settled_without_repeating_web_request(session, tool, args):
    messages = interrupted(tool, "read", **args)
    session.hook_state["_current_tool_call_id_being_executed"] = "read"
    _persist_messages_checkpoint(session, messages, turn=1)
    session.hook_state.pop("_current_tool_call_id_being_executed")
    messages, _ = load_messages_checkpoint(session)
    await reconcile_reentrant_calls(session, messages, turn=2)
    assert not unresolved_tool_calls(messages)
    assert not session.hook_state["_unconfirmed_tool_calls"]
    assert "read" not in session._tool_dispatches
    saved, _ = load_messages_checkpoint(session)
    receipt = json.loads(saved[1].content)
    assert receipt["status"] == "error" and receipt["error_code"] == "web_read_interrupted"
    assert "content" not in receipt and "results" not in receipt
    assert (await tool_registry.execute("write_scratchpad", session, content="ok"))[
        "status"
    ] == "success"


@pytest.mark.asyncio
async def test_recovery_uses_existing_evidence_and_keeps_unconfirmed_writes(session):
    session.hook_state.update(continuous_loop=True, autonomy_mode="continuous_research")
    messages = interrupted("web_search", "saved", query="study")
    messages += interrupted("web_fetch", "lost", url="https://example.org/page")
    messages += interrupted("write_file", "write", path="result.csv", content="1")
    original = {"status": "success", "results": [{"url": "https://example.org/page"}]}
    session.append_transcript(
        "tool_result", tool_call_id="saved", name="web_search", content=json.dumps(original)
    )
    await reconcile_reentrant_calls(session, messages, turn=2)
    assert json.loads(messages[1].content) == original
    assert unresolved_tool_calls(messages) == {"write": "write_file"}
    assert research_isolation.held_names(session) == {"write": "write_file"}
    assert research_isolation.blocked(session, "write_file", {"path": "result.csv"})
