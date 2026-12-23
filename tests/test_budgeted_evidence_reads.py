"""Exercise the shared evidence path at the real model request boundary."""

import json

import pytest

import shared.tools  # noqa: F401
from core import context_view, tool_registry
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint, run_loop
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, LLMResponse
from core.state import State
from core.tool_result_view import MAX_PAGE_BYTES, project_tool_results


def _reply(name=None, args=None, *, call_id="read"):
    if name is None:
        return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})
    return LLMResponse(content="", tool_calls=[{
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {})},
    }], finish_reason="tool_calls", usage={})


def _register(monkeypatch, name, executor, *, read=True):
    registry = tool_registry._REGISTRY
    monkeypatch.setitem(registry.executors, name, executor)
    monkeypatch.setitem(registry.tools, name, tool_registry.ToolDefinition(
        name=name, description="Fixture", parameters_schema={"type": "object"},
        replayable_read=read,
    ))


def _latest_result(messages, name):
    return next(message for message in reversed(messages)
                if message.role == "tool" and message.name == name)


@pytest.mark.asyncio
async def test_large_reply_and_history_pages_share_the_same_cursor(tmp_path, monkeypatch):
    text = ''.join(f"第 {number:04d} 行，数值 {number}.\n" for number in range(2400))
    raw = {"status": "success", "metadata": {"large": "备" * 20000}, "content": text}
    executed = []

    async def read(*, state):
        executed.append(True)
        return raw

    _register(monkeypatch, "sample_read", read)
    state = State.new("literature", tmp_path)
    harness = NodeHarness(node_type="literature", max_turns=12, max_context_tokens=64000,
                          tools=["sample_read", "read_tool_result"])
    pages = []

    class Reader:
        repeated = False

        async def chat(self, messages, **kwargs):
            if not any(message.role == "tool" for message in messages):
                return _reply("sample_read", call_id="source")
            name = "sample_read" if not pages else "read_tool_result"
            message = _latest_result(messages, name)
            assert len(message.content.encode("utf-8")) <= MAX_PAGE_BYTES
            payload = json.loads(message.content)
            if "repeat_count" in payload:
                assert payload["result_ref"] == pages[0]["result_ref"]
                assert payload["next_offset"] == pages[-1]["next_offset"]
                return _reply("read_tool_result", {
                    "field": payload["field"], "result_ref": payload["result_ref"],
                    "offset": payload["next_offset"], "limit": 16000,
                }, call_id="page-after-repeat")
            page = payload.get("result_page", payload)
            if pages:
                assert page["result_ref"] == pages[0]["result_ref"]
                assert page["offset"] == pages[-1]["next_offset"]
            pages.append(page)
            if len(pages) == 3:
                return _reply()
            if len(pages) == 2 and not self.repeated:
                self.repeated = True
                return _reply("read_tool_result", {
                    "field": page["field"], "result_ref": page["result_ref"],
                    "offset": page["offset"], "limit": 16000,
                }, call_id="repeat-page")
            return _reply("read_tool_result", {
                "field": page["field"],
                "result_ref": page["result_ref"],
                "offset": page["next_offset"],
                "limit": 16000,
            }, call_id=f"page-{len(pages)}")

    result = await run_loop(harness, state, [], Reader())
    assert result.status == "completed"
    assert executed == [True]
    assert pages[0]["field"] == "content"
    assert text.startswith("".join(page["content"] for page in pages))
    assert all(page["content"] for page in pages)
    receipt = context_view.get(state).read_receipt(pages[0]["result_ref"])
    assert json.loads(receipt["content"]) == raw


@pytest.mark.asyncio
async def test_alias_reads_and_new_python_scripts_cannot_fake_progress(tmp_path, monkeypatch):
    source = str(tmp_path / "fixture.txt")

    async def read(*, state, **kwargs):
        return {"status": "success", "content": "observed value",
                "_source_observations": [{"path": source, "sha256": "a" * 64,
                                          "offset": 0, "read_chars": 14}]}

    async def calculate(*, state, **kwargs):
        return {"status": "success", "returncode": 0, "stdout_tail": "observed value",
                "metadata": "extra diagnostic output " * 2000}

    for name in ("source_read_a", "source_read_b"):
        _register(monkeypatch, name, read)
    _register(monkeypatch, "execute_python", calculate, read=False)
    state = State.new("analysis", tmp_path / "runs")
    harness = NodeHarness(
        node_type="analysis", max_turns=20,
        tools=["source_read_a", "source_read_b", "execute_python"],
        summarizer=SummarizerConfig(strategy="archive"),
    )

    class Repeater:
        turn = 0

        async def chat(self, messages, **kwargs):
            self.turn += 1
            name = ("source_read_a", "source_read_b", "execute_python")[self.turn % 3]
            return _reply(name, {"selector": str(self.turn)}, call_id=f"r{self.turn}")

    result = await run_loop(harness, state, [], Repeater())
    assert result.terminal_cause == "read_progress_exhausted"
    assert result.turns < 10


@pytest.mark.asyncio
async def test_file_revision_can_be_read_after_a_cache_hit(tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_text("first version\n")
    state = State.new("literature", tmp_path / "runs")
    harness = NodeHarness(node_type="literature", max_turns=8, tools=["read_file"])

    class Reader:
        turn = 0

        async def chat(self, messages, **kwargs):
            self.turn += 1
            if self.turn == 3:
                source.write_text("second version with new evidence\n")
            if self.turn == 4:
                assert "second version" in _latest_result(messages, "read_file").content
                return _reply()
            return _reply("read_file", {"path": str(source)}, call_id=f"c{self.turn}")

    result = await run_loop(harness, state, [LLMMessage(role="system", content="Read")], Reader())
    assert result.status == "completed"
    records = (state.root / "tool_results.jsonl").read_text().splitlines()
    assert len(records) == 2


@pytest.mark.asyncio
async def test_restart_reuses_the_receipt_for_an_alias_of_the_same_file(tmp_path):
    source = tmp_path / "evidence.txt"
    source.write_text("Measured response in the original version.\n")
    runs = tmp_path / "runs"
    original = State.new("literature", runs)
    harness = NodeHarness(node_type="literature", max_turns=30,
                          tools=["read_file", "read_tool_result"])

    class FirstReader:
        async def chat(self, messages, **kwargs):
            if any(message.role == "tool" for message in messages):
                return _reply()
            return _reply("read_file", {"path": str(source)}, call_id="original-read")

    initial = await run_loop(harness, original, [], FirstReader())
    resumed = State.reopen("literature", runs, original.run_id)
    messages, _ = load_messages_checkpoint(resumed)
    before = (resumed.root / "tool_results.jsonl").read_bytes()

    class ResumedReader:
        turn = 0

        async def chat(self, messages, **kwargs):
            self.turn += 1
            if self.turn == 1:
                return _reply("read_file", {"path": f"{source.parent}/./{source.name}"},
                              call_id="alias-read")
            item = json.loads(_latest_result(messages, "read_file").content)
            assert item["result_ref"]
            return _reply()

    outcome = await run_loop(harness, resumed, messages, ResumedReader(), start_turn=initial.turns)
    assert outcome.status == "completed"
    assert (resumed.root / "tool_results.jsonl").read_bytes() == before


def test_eviction_after_restoring_a_page_keeps_the_original_receipt(tmp_path):
    original = State.new("analysis", tmp_path)
    harness = NodeHarness(node_type="analysis", tools=["execute_python", "read_tool_result"])
    call = _reply("execute_python", {"code": "opaque fixture"}).tool_calls[0]
    result = {"status": "success", "stdout_tail": "原始结果\n" * 12000}
    content = json.dumps(result, ensure_ascii=False)
    messages = [
        LLMMessage(role="assistant", tool_calls=[call]),
        LLMMessage(role="tool", name="execute_python", tool_call_id=call["id"], content=content),
    ]
    context_view.get(original).note_result(
        tool_name="execute_python", args={"code": "opaque fixture"}, tool_call_id=call["id"],
        content=content, turn=1, replayable=False,
    )
    projected = project_tool_results(harness, original, messages, output_tokens=2000)
    reference = json.loads(projected[-1].content)["result_page"]["result_ref"]
    _persist_messages_checkpoint(original, projected, turn=1)

    restored = State.reopen("analysis", tmp_path, original.run_id)
    restored_messages, _ = load_messages_checkpoint(restored)
    view = context_view.get(restored)
    assert view.enforce_budget(restored_messages, max_bytes=1) == 1
    evicted = view.apply(restored_messages)[-1].content
    assert evicted.startswith(context_view.TOMBSTONE_PREFIX)
    assert reference in evicted
    assert json.loads(view.read_receipt(reference)["content"]) == result


def test_old_pagination_progress_is_not_a_claim_of_current_visibility(tmp_path):
    from core import read_progress
    state = State.new("writing", tmp_path)
    page = dict(historical=True, result_ref="original-page", field="content",
                offset=40, content="retained", status="success")
    read = LLMMessage(role="tool", name="read_tool_result", tool_call_id="a", content=json.dumps(page))
    records = [{"name": read.name, "args": {"offset": 40}, "result": page}]
    visible = read_progress.acknowledge(state, [read])
    assert read_progress.unchanged_batch(state, records, delivered=visible, workspace_changed=False)
    other = LLMMessage(role="tool", name="read_tool_result", tool_call_id="b",
                       content=json.dumps(dict(page, offset=80)))
    only_other = read_progress.acknowledge(state, [other])
    records[0]["args"]["limit"] = 8
    assert not read_progress.unchanged_batch(state, records, delivered=only_other, workspace_changed=False)
    assert read_progress.next_unread_position(state, "original-page", "content", 40, 90) == 48


def test_archived_history_page_can_be_reopened_without_a_reference_loop(tmp_path):
    from core import tool_call_cache as cache

    state = State.new("writing", tmp_path)
    args = {"result_ref": "history", "offset": 15, "field": "content"}
    result = dict(args, status="success", content="reading", historical=True)
    cache.store(state, "read_tool_result", args, result, turn=1)
    cache.attach_receipt(state, "read_tool_result", args, "another")
    # A live page has a cursor. With the body discarded, read the old page itself.
    assert cache.lookup(state, "read_tool_result", args, is_live=True)["result_ref"] == "history"
    assert cache.lookup(state, "read_tool_result", args, is_live=False) is None


@pytest.mark.asyncio
async def test_overfull_protected_input_still_delivers_the_requested_page(tmp_path):
    # This caller is bigger than the soft target. The provider can accept the request.
    state = State.new("writing", tmp_path / "runs")
    harness = NodeHarness(node_type="writing", tools=["read_file"], max_turns=4,
                          max_output_tokens=1024,
                          summarizer=SummarizerConfig(strategy="archive"), max_context_tokens=10000)
    source = tmp_path / "note"
    source.write_text("x." * 800 + " measured boundary")
    seen = []

    class Reader:
        async def chat(self, messages, **kwargs):
            seen.append(list(messages))
            if len(seen) == 1:
                return _reply("read_file", {"path": str(source)})
            return _reply()

    original = LLMMessage(role="user", content="study " * 14000, origin="caller")
    await run_loop(harness, state, [original], Reader())
    assert len(seen) == 2
    assert original in seen[-1]
    raw = json.loads(_latest_result(seen[-1], "read_file").content)
    assert raw["status"] == "success"
    assert "x.x.x." in raw.get("result_page", raw)["content"]


@pytest.mark.parametrize("window,kib", [
    (64000, 16), (128000, 32), (256000, 64), (512000, 128), (1000000, 256),
])
def test_read_pages_share_the_model_budget_and_preserve_source(tmp_path, window, kib):
    from core.tool_result_view import page_byte_limit

    state = State.new("writing", tmp_path)
    harness = NodeHarness(node_type="writing", context_window_from_model=True)
    state.hook_state.update(_ctx_model=["local", "writer"], _ctx_window=window)
    assert page_byte_limit(harness, state) == kib * 1024
    text = "证据📄" * 40000
    messages = [
        LLMMessage(
            role="assistant",
            tool_calls=[
                _reply("read_file", {"path": cid}, call_id=cid).tool_calls[0] for cid in ("a", "b")
            ],
        )
    ]
    for cid in ("a", "b"):
        payload = json.dumps({"status": "success", "content": text}, ensure_ascii=False)
        messages.append(
            LLMMessage(role="tool", name="read_file", tool_call_id=cid, content=payload)
        )
    projected = project_tool_results(harness, state, messages, output_tokens=1000)
    assert sum(len(m.content.encode()) for m in projected[1:]) <= kib * 1024
    for msg in projected[1:]:
        page = json.loads(msg.content)["result_page"]
        assert page["content"] == text[: page["next_offset"]]
        assert len(msg.content.encode()) > 4096
        assert json.loads(
            context_view.get(state).read_receipt(page["result_ref"])["content"]
        ) == json.loads(payload)


def test_full_section_is_delivered_until_prompt_or_provider_limits_it(tmp_path):
    from core import summarizer

    state = State.new("writing", tmp_path)
    harness = NodeHarness(node_type="writing", context_window_from_model=True)
    state.hook_state.update(_ctx_model=["local", "writer"], _ctx_window=1000000)
    text = "x." * 10000
    body = json.dumps({"status": "success", "content": text})
    messages = [
        LLMMessage(role="assistant", tool_calls=_reply("read_file").tool_calls),
        LLMMessage(role="tool", name="read_file", tool_call_id="read", content=body),
    ]
    original = project_tool_results(harness, state, messages, output_tokens=12000)
    assert original[-1].content == body
    state.hook_state[summarizer.PROVIDER_HARD_CAP_KEY] = 64_000
    narrowed = project_tool_results(harness, state, messages, output_tokens=1000)
    assert len(narrowed[-1].content.encode()) <= 16 * 1024
    crowded = [LLMMessage(role="user", content="context " * 40000), *messages]
    small = project_tool_results(harness, state, crowded, output_tokens=1000)
    assert len(small[-1].content.encode()) < len(narrowed[-1].content.encode())
    assert json.loads(small[-1].content)["result_page"]["content"]
    assert messages[-1].content == body
