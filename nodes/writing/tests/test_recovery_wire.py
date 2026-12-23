"""Exercise serialized requests, real readers and edits. Only the HTTP peer is scripted."""

import json
import re

import httpx
import pytest

from core.agent_loop import run_loop
from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage
from nodes.writing.tests.test_revision_progress import SECTION, SLOT, _copy, _events


def _transport(monkeypatch, respond, *, stream):
    client = httpx.AsyncClient

    def handle(request):
        assert request.url.host == "fixture.invalid"
        payload = json.loads(request.content)
        assert bool(payload.get("stream")) == stream
        data, finish, usage = respond(payload)
        if not stream:
            return httpx.Response(
                200, json={"choices": [{"message": data, "finish_reason": finish}], "usage": usage}
            )
        chunks = [
            {"choices": [{"delta": data, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": finish}]},
            {"choices": [], "usage": usage},
        ]
        lines = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
        return httpx.Response(200, text=lines + "data: [DONE]\n\n")

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setenv("LLM_STREAM", "1" if stream else "0")
    monkeypatch.setenv("HARNESS_LLM_CACHE", "off")
    return LLMClient(
        api_key="fixture", base_url="https://fixture.invalid/v1", model="fixture", max_retries=0
    )


def _call(t, name, **args):
    call = {
        "id": f"wire-{t}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return {"tool_calls": [call]}, "tool_calls", {}


def _last(messages):
    result = next(m for m in reversed(messages) if m["role"] == "tool")
    return result["name"], json.loads(result["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_recover_across_independent_truncations_and_finish_all_edits(
    tmp_path, monkeypatch, stream
):
    state, target = _copy(tmp_path)
    source = state.project_worktree / "triage.md"
    # The replacements only occur in the actual evidence, outside its initial page.
    pending = [f"pending-{i:02d}" for i in range(12)]
    revised = [f"accepted-{i:02d}-{i * 719:04d}" for i in range(12)]
    original = "\n".join("Independent passage. " * 3 + s + "." for s in pending)
    target.write_text(original)
    entries = [f"Revision {i:05d}. Evaluate the stated evidence.\n" for i in range(3800)]
    for i, old in enumerate(pending):
        # Leave more than a full 150k-window page before the first change,
        # even if no prompt pressure further reduces the page budget.
        entries[1000 + 240 * i] = f"Replace {old} with {revised[i]}.\n"
    source.write_text("".join(entries))
    assert 170000 < source.stat().st_size < 180000
    state.hook_state["node_inputs"]["revision_items"] = [
        {
            "location": old,
            "source": "triage.md",
            "check": "check the cited wording",
            "path": SECTION,
        }
        for old in pending
    ]
    harness = NodeHarness(
        node_type="writing",
        tools=["read_file", "edit_file", "read_tool_result"],
        max_turns=65,
        max_output_tokens=12000,
        max_context_tokens=150000,
        loop_hooks=[SLOT],
    )
    sizes, failures, actions = [], set(), []
    ref = None

    def respond(payload):
        nonlocal ref
        messages = payload["messages"]
        sizes.append(sum(len(m.get("content") or "") for m in messages))
        t = len(sizes)
        assert any(
            m["content"] == "Resolve the twelve changes from triage.md."
            for m in messages
            if m["role"] == "user"
        )
        if t == 1:
            return _call(t, "read_file", path=str(source), limit=3800)
        name, result = _last(messages)
        assert result["status"] == "success"
        page = result.get("result_page", result)
        if t == 2:
            assert not any(s in page["content"] for s in revised)
            ref = page["result_ref"]
            return _call(t, "read_file", path=str(target))
        if name == "read_file":
            assert not result.get("truncated")
            missing = re.search(r"pending-\d+", result["content"])
            if missing:
                assert any(
                    ref in (m.get("content") or "") and "historical_source_pages" in m["content"]
                    for m in messages
                    if m["role"] == "user"
                )
                return _call(
                    t,
                    "read_tool_result",
                    result_ref=ref,
                    field="content",
                    find="Replace " + missing.group(),
                    limit=400,
                )
            assert all(s in result["content"] for s in revised)
            return {"content": "Verified all twelve passages."}, "stop", {}
        if name == "edit_file":
            return _call(t, "read_file", path=str(target))
        assert name == "read_tool_result"
        match = re.search(r"Replace (pending-\d+) with (accepted-[\d-]+)", page["content"])
        assert match
        old, new = match.groups()
        if old in (pending[0], pending[5], pending[10]) and old not in failures:
            failures.add(old)
            n = payload["max_tokens"]
            return (
                {"reasoning_content": "synthetic-repeat " * 500},
                "length",
                {"completion_tokens": n, "completion_tokens_details": {"reasoning_tokens": n}},
            )
        actions.append(old)
        return _call(t, "edit_file", path=str(target), old_string=old, new_string=new)

    history = [
        LLMMessage(
            role="user", origin="caller", content="Resolve the twelve changes from triage.md."
        )
    ]
    history.extend(
        LLMMessage(role="assistant", origin="model", content="Prior evidence. " * 1200)
        for _ in range(20)
    )
    result = await run_loop(
        harness, state, history, _transport(monkeypatch, respond, stream=stream)
    )
    assert result.status == "completed", (result.terminal_cause, result.turns, len(actions))
    assert result.final_text == "Verified all twelve passages."
    assert len(failures) == 3 and actions == pending
    assert sizes[4] < sizes[3] // 2
    for old, new in zip(pending, revised, strict=True):
        original = original.replace(old, new)
    assert target.read_text() == original
    assert len([a for a in result.tool_calls if a["name"] == "edit_file"]) == 12
    assert [e["attempt"] for e in _events(state, "llm_truncation_recovery_injected")] == [1, 1, 1]
    for event in _events(state, "llm_truncated"):
        assert event["reasoning_tokens"] == event["completion_tokens"] == 12000
        assert event["reasoning_repetitive"] is True
        assert event["content_chars"] == event["n_tool_calls"] == 0
        assert event["provider_output_counts"] == {
            "content_chars": 0,
            "tool_calls": 0,
            "reasoning_chars": len("synthetic-repeat " * 500),
        }


@pytest.mark.asyncio
async def test_cached_page_then_truncation_preserves_cursor_and_next_source_range(
    tmp_path, monkeypatch
):
    state, file = _copy(tmp_path)
    source = state.project_worktree / "triage.md"
    source.write_text(
        "".join(f"Revision {i:05d}. Evaluate the stated evidence.\n" for i in range(3800))
    )
    harness = NodeHarness(
        node_type="writing",
        tools=["read_file", "read_tool_result"],
        max_turns=14,
        max_context_tokens=150000,
        max_output_tokens=12000,
        loop_hooks=[SLOT],
    )
    delivered = ""
    ref = None
    turns = 0

    def respond(payload):
        nonlocal ref, turns, delivered
        turns += 1
        messages = payload["messages"]
        if turns == 1:
            return _call(turns, "read_file", path=str(source))
        _, result = _last(messages)
        page = result.get("result_page", result)
        if turns == 2:
            ref = page["result_ref"]
            assert page["offset"] == 0 and len(page["content"]) < page["total_chars"]
            delivered = page["content"]
            return _call(turns, "read_file", path=str(source))
        if turns in (3, 5):
            assert result["already_in_context"] is False
            assert page["result_ref"] == ref and page["field"] == "content"
            assert page["next_offset"] == len(delivered)
            assert "source_next_offset" not in result
            if turns == 5:
                return _call(
                    turns,
                    "read_tool_result",
                    result_ref=ref,
                    field="content",
                    offset=page["total_chars"] - 1200,
                )
            return _call(
                turns,
                "read_tool_result",
                result_ref=ref,
                field="content",
                offset=page["next_offset"],
                limit=16000,
            )
        if turns == 4:
            assert page["offset"] == len(delivered)
            delivered += page["content"]
            return _call(turns, "read_file", path=str(source))
        if turns == 6:
            assert "Revision 01999" in page["content"]
            assert result["source_next_offset"] == 2000
            return _call(turns, "read_file", path=str(source), offset=result["source_next_offset"])
        if turns == 7:
            assert "Revision 02000" in page["content"]
            return {}, "length", {"completion_tokens": 12000}
        if turns == 8:
            # Latest result was >4 KB. Recovery must retain the actual JSON page,
            # not an invalid slice of a much larger serialized receipt.
            assert "Revision 02000" in page["content"]
            assert page["offset"] == 0 and page["next_offset"] == len(page["content"])
            return _call(
                turns,
                "read_tool_result",
                result_ref=page["result_ref"],
                field=page["field"],
                find="Revision 03799",
            )
        assert "Revision 03799" in page["content"]
        return {"content": "Verified the final entry."}, "stop", {}

    history = [LLMMessage(role="user", origin="caller", content="Find the last entry.")]
    history.extend(
        LLMMessage(role="assistant", origin="model", content="Prior context. " * 750)
        for _ in range(10)
    )
    result = await run_loop(harness, state, history, _transport(monkeypatch, respond, stream=True))
    assert result.status == "completed" and turns == 9
    assert _events(state, "llm_truncation_recovery_injected")[0]["history_reduced"]
    expected = "\n".join(
        f"{i + 1}\t{line}" for i, line in enumerate(source.read_text().splitlines())
    )
    assert expected.startswith(delivered)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_distinguish_inline_markup_from_a_provider_that_sent_no_content(
    tmp_path, monkeypatch, stream
):
    state, _ = _copy(tmp_path)
    harness = NodeHarness(node_type="writing", tools=["read_file"], max_turns=4)
    raw = "<think>fixture only</think>"
    attempts = []

    def respond(payload):
        attempts.append(payload["max_tokens"])
        if len(attempts) == 1:
            return {"content": raw}, "length", {"reasoning_tokens": 7, "completion_tokens": 12}
        return {"content": "Visible answer."}, "stop", {}

    result = await run_loop(
        harness,
        state,
        [LLMMessage(role="user", origin="caller", content="Check the response.")],
        _transport(monkeypatch, respond, stream=stream),
    )
    assert result.final_text == "Visible answer."
    (event,) = _events(state, "llm_truncated")
    assert event["content_chars"] == 0 and event["reasoning_tokens"] == 7
    assert event["provider_output_counts"] == {
        "content_chars": len(raw),
        "reasoning_chars": 0,
        "tool_calls": 0,
    }
    assert "fixture only" not in json.dumps(event)
