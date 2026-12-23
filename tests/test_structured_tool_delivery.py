"""Exercise the delivery boundary, including retries, tight budgets and recovery."""

import asyncio
import json
from dataclasses import replace

import pytest

import shared.tools  # noqa: F401
from core import context_view, read_progress, tool_registry
from core.agent_loop import run_loop
from core.context_lifecycle import _working_projection
from core.harness import NodeHarness
from core.llm import LLMMessage, ModelRequestBinding
from core.state import State
from core.tool_request import ToolRequest, current_binding
from core.tool_result_view import MAX_PAGE_BYTES, project_tool_results
from nodes.literature.tools import academic_tool, strategy_generator, strategy_transport
from shared.tools.library.tool_results import read_tool_result


def _call(name, cid, args):
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _archive(state, name, payload, cid="source", turn=1, args=None):
    content = json.dumps(payload, ensure_ascii=False)
    context_view.get(state).note_result(
        tool_name=name,
        args=args or {},
        tool_call_id=cid,
        content=content,
        turn=turn,
        replayable=True,
    )
    return [
        LLMMessage(role="assistant", tool_calls=[_call(name, cid, args or {})]),
        LLMMessage(role="tool", name=name, tool_call_id=cid, content=content),
    ]


def _project(state, messages, window=256000):
    harness = NodeHarness(node_type=state.node_type, max_context_tokens=window)
    return project_tool_results(harness, state, messages, output_tokens=1024)


def _snapshot(n=25, title_size=25):
    return {
        "search_id": "pool",
        "query": "q",
        "diagnostics": {
            "strategy_diagnostics": {"translation_request_status": "fallback_no_credentials"}
        },
        "papers": [
            {
                "title": f"Paper {i} " + "甲" * title_size,
                "year": 2026,
                "doi": f"doi/{i}",
                "abstract": "xyz" * 1000,
            }
            for i in range(n)
        ],
    }


@pytest.mark.asyncio
async def test_accepted_rows_only_across_batched_calls_and_recovery(tmp_path):
    state = State.new("literature", tmp_path)
    snapshot = _snapshot(60, 140)
    name = "read_literature_candidates"
    state.hook_state[academic_tool.POOL_KEY] = {"pool": snapshot}
    batch = ToolRequest()
    args = {"search_id": "pool", "limit": 25}
    raw = await batch.execute(name, state, args)
    sibling = await batch.execute(name, state, args)
    assert raw["papers"][0]["doi"] == "doi/0"
    assert sibling["papers"][0]["doi"] == "doi/25"
    assert not state.hook_state.get(academic_tool.SEEN_KEY)
    messages = _archive(state, name, raw, args=args)
    projected = _project(state, messages, window=24000)
    first = json.loads(projected[-1].content)
    assert first["source_next_offset"] == 25
    assert first["translation_request_status"] == "fallback_no_credentials"
    page = first["record_page"]
    assert 0 < page["next_record_offset"] < 25
    assert len(projected[-1].content.encode()) <= MAX_PAGE_BYTES
    # Rendering and an abandoned request cannot change accounting.
    assert _project(state, messages, window=24000) == projected
    assert not state.hook_state.get(academic_tool.SEEN_KEY)
    damaged = json.loads(projected[-1].content)
    damaged["record_page"]["rows"][0][1] = "edited title"
    read_progress.acknowledge(state, [replace(projected[-1], content=json.dumps(damaged))])
    assert "doi/0" not in state.hook_state[academic_tool.SEEN_KEY]
    read_progress.acknowledge(state, projected)
    read_progress.acknowledge(state, projected)
    assert len(state.hook_state[academic_tool.SEEN_KEY]) == len(page["rows"])
    fresh = await ToolRequest().execute(name, state, args)
    assert fresh["papers"][0]["doi"] == f"doi/{len(page['rows'])}"
    state.hook_state.pop(academic_tool.POOL_KEY)
    indexes = [r[0] for r in page["rows"]]
    while (cursor := page["next_record_offset"]) is not None:
        request = dict(result_ref=page["result_ref"], record_offset=cursor)
        more = await read_tool_result(state, **request)
        projected = _project(
            state, _archive(state, "read_tool_result", more, str(cursor), args=request)
        )
        read_progress.acknowledge(state, projected)
        page = json.loads(projected[-1].content)["record_page"]
        indexes.extend(r[0] for r in page["rows"])
    assert indexes == list(range(25))
    assert len(state.hook_state[academic_tool.SEEN_KEY]) == 25
    restored = State.reopen("literature", tmp_path, state.run_id)
    exact = await read_tool_result(restored, page["result_ref"], field="/papers/2/abstract")
    assert exact["content"] == raw["papers"][2]["abstract"]
    for bad in (
        dict(record_offset=0, field="papers"),
        dict(record_offset=99),
        dict(field="/papers/-1"),
        dict(field="/papers/00"),
    ):
        assert (await read_tool_result(state, page["result_ref"], **bad))["status"] == "error"
    outsider = State.new("literature", tmp_path)
    assert (await read_tool_result(outsider, page["result_ref"], record_offset=0))[
        "status"
    ] == "error"


@pytest.mark.asyncio
async def test_oversized_single_record_is_addressable_and_never_counts_as_a_title(tmp_path):
    state = State.new("literature", tmp_path)
    raw = _snapshot(2, 1800)
    raw["status"] = "success"
    msg = _project(state, _archive(state, "search_papers", raw), window=4096)
    page = json.loads(msg[-1].content)["record_page"]
    assert len(msg[-1].content.encode()) <= 512
    assert page["oversized_field"] == "/papers/0" and page["next_record_offset"] == 1
    read_progress.acknowledge(state, msg)
    assert not state.hook_state.get(academic_tool.SEEN_KEY)
    detail = await read_tool_result(state, page["result_ref"], field=page["oversized_field"])
    assert json.loads(detail["content"]) == raw["papers"][0]


@pytest.mark.asyncio
async def test_handoff_priority_and_small_window_preserve_original_decision(tmp_path):
    state = State.new("_orchestrator", tmp_path)
    decision = {
        "direction_choice": {
            "action": "revise",
            "selected_course": "A",
            "rationale": "细节" * 1050,
        },
        "finding": "not established",
        "manuscript_implications": ["a", "b"],
    }
    raw = {
        "status": "success",
        "child_run_id": "child",
        "noise": "x" * 50000,
        "returned_assessment": decision,
    }
    msgs = _archive(state, "run_node", raw)
    ample = _project(state, msgs)
    assert json.loads(ample[-1].content)["returned_assessment"] == decision
    assert "noise" not in json.loads(ample[-1].content)
    assert _working_projection(ample, "archive")[1] == ample
    tight = _project(state, msgs, window=8000)
    result = json.loads(tight[-1].content)
    assert result["incomplete_handoff"] and "returned_assessment" in result["read_fields"]
    assert result["decision_preview"]["/returned_assessment/direction_choice/action"] == "revise"
    assert "returned_assessment" not in result
    original = await read_tool_result(
        state, result["result_ref"], field="/returned_assessment/direction_choice"
    )
    assert json.loads(original["content"]) == decision["direction_choice"]


@pytest.mark.asyncio
async def test_retain_prefers_short_evidence_with_original_offsets_and_survives_archive(tmp_path):
    state = State.new("analysis", tmp_path)
    source = "无关材料" * 5000 + "Table 5\n10% 20% 30% 40% 50% 60% 70%" + "附录" * 3000
    raw = _archive(state, "web_fetch", {"status": "success", "content": source})
    rendered = _project(state, raw)
    view = context_view.get(state)
    assert view.enforce_budget(raw, max_bytes=MAX_PAGE_BYTES, rendered=rendered) == 0
    ref = json.loads(rendered[-1].content)["result_page"]["result_ref"]
    args = dict(result_ref=ref, field="content", find="Table 5", retain=True, limit=400)
    excerpt = await read_tool_result(state, **args)
    assert "70%" in excerpt["content"]
    pinned = _archive(state, "read_tool_result", excerpt, "pin", 2, args)
    recent = _archive(state, "ordinary", {"content": "x" * 700}, "recent", 3)
    assert view.enforce_budget(raw + pinned + recent, max_bytes=len(pinned[-1].content)) == 2
    assert not view.entries["pin"]["evicted"]
    assert view.enforce_budget(pinned, max_bytes=1) == 1
    reopened = State.reopen("analysis", tmp_path, state.run_id)
    index = context_view.get(reopened).history_index_ref()
    retained = json.loads((await read_tool_result(reopened, index))["content"])[0]
    assert retained["kind"] == "retained" and retained["result_ref"] == ref
    recovered = await read_tool_result(reopened, **retained)
    assert recovered["content"] == excerpt["content"]
    assert recovered["offset"] == excerpt["offset"]
    assert (await read_tool_result(reopened, ref, field="content", find="absent"))[
        "status"
    ] == "error"


@pytest.mark.asyncio
async def test_actual_request_acknowledges_delivery_and_auxiliary_model_is_scoped(
    tmp_path, monkeypatch
):
    from core.llm import LLMClient

    registry = tool_registry._REGISTRY
    name = "search_papers"
    original = registry.tools[name]
    assert original.uses_request_model
    monkeypatch.setitem(registry.tools, name, replace(original, required_runtime_capability=None))
    monkeypatch.setattr(
        strategy_generator,
        "LLM_CONFIG",
        {"api_base": "https://legacy.invalid", "api_key": "standalone-secret", "model": "legacy"},
    )
    routes = []
    visible = []

    async def auxiliary(url, headers, body, diagnostics, **kwargs):
        routes.append((url, headers["Authorization"], body["model"]))
        return {"choices": [{"message": {"content": "planned"}}]}

    async def search(*, state, **kwargs):
        diagnostics = {}
        assert (
            await asyncio.to_thread(
                strategy_generator._call_llm, "sys", "plan", stream=True, diagnostics=diagnostics
            )
            == "planned"
        )
        assert diagnostics["status"] == "ok"
        assert "secret" not in str(diagnostics)
        return academic_tool._page(state, _snapshot(), limit=25)

    async def reply(request, payload, **kwargs):
        messages = [m for m in payload["messages"] if m["role"] == "tool"]
        assert current_binding() is None
        if not messages:
            message = {"content": None, "tool_calls": [_call(name, "query", {"query": "a"})]}
        else:
            delivered = json.loads(messages[-1]["content"])
            visible.append(len(delivered["record_page"]["rows"]))
            message = {"content": "finished"}
        return {
            "model": request.model,
            "choices": [
                {"message": message, "finish_reason": "stop" if messages else "tool_calls"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 7},
        }

    monkeypatch.setattr(strategy_transport, "request_completion", auxiliary)
    monkeypatch.setitem(registry.executors, name, search)
    monkeypatch.setattr(LLMClient, "_post_with_retry", reply)

    async def run(tag):
        client = LLMClient()
        client._request_binding = ModelRequestBinding(
            role="reasoning",
            backend_id=tag,
            provider="openai_compatible",
            model=tag,
            base_url=f"https://{tag}.invalid",
            context_window_tokens=128000,
            api_key=f"{tag}-secret",
        )
        state = State.new("literature", tmp_path / tag)
        harness = NodeHarness(node_type="literature", tools=[name, "read_tool_result"], max_turns=4)
        result = await run_loop(harness, state, [LLMMessage("user", "find papers")], client)
        assert result.status == "completed"
        assert len(state.hook_state[academic_tool.SEEN_KEY]) == 25
        audit = state.transcript_path.read_text()
        assert "secret" not in audit
        events = [json.loads(line) for line in audit.splitlines()]
        manifests = [e for e in events if e["event"] == "tool_results_delivered"]
        assert len(manifests) == 1
        assert manifests[0]["results"][0]["record_indexes"] == list(range(25))

    await asyncio.gather(run("first"), run("second"))
    assert visible == [25, 25]
    assert sorted(routes) == [
        (f"https://{k}.invalid/v1/chat/completions", f"Bearer {k}-secret", k)
        for k in ("first", "second")
    ]
    assert current_binding() is None
    assert strategy_generator.strategy_config()["model"] == "legacy"


@pytest.mark.parametrize(
    "name,field,columns",
    [
        ("arxiv_search", "papers", ("title", "arxiv_id")),
        ("web_search", "results", ("title", "url")),
        ("list_files", "entries", ("path", "size_bytes")),
        ("search_files", "matches", ("file", "line", "text")),
    ],
)
@pytest.mark.asyncio
async def test_shared_read_pages_reach_the_last_row_without_rerunning(
    name, field, columns, tmp_path
):
    state = State.new("experiment", tmp_path)
    rows = [dict.fromkeys(columns, f"{i} {'测' * 55}") for i in range(40)]
    raw = {"status": "success", field: rows, "content_is_untrusted_data": True}
    messages = _archive(state, name, raw)
    first = _project(state, messages, window=18000)
    result = json.loads(first[-1].content)
    observed = []
    while True:
        assert result["content_is_untrusted_data"] is True
        page = result["record_page"]
        assert page["columns"] == ["index", *columns]
        observed.extend(page["rows"])
        if page["next_record_offset"] is None:
            break
        args = dict(result_ref=page["result_ref"], record_offset=page["next_record_offset"])
        result = await read_tool_result(state, **args)
        exchange = _archive(state, "read_tool_result", result, str(len(observed)), args=args)
        actual = _project(state, exchange, window=18000)
        result = json.loads(actual[-1].content)
        assert len(actual[-1].content.encode()) <= MAX_PAGE_BYTES
        assert result["record_page"]["result_ref"] == args["result_ref"]
    assert observed == [[i, *row.values()] for i, row in enumerate(rows)]


def test_evicted_handoff_remains_a_bounded_decision_with_original_reference(tmp_path):
    state = State.new("_orchestrator", tmp_path)
    raw = {
        "status": "blocked",
        "child_run_id": "child",
        "paused_jobs": ["job"],
        "returned_assessment": {"finding": "critical" * 2000},
    }
    msgs = _archive(state, "run_node", raw)
    view = context_view.get(state)
    assert view.enforce_budget(msgs, max_bytes=1) == 1
    message = _project(state, view.apply(msgs))[-1]
    assert len(message.content.encode()) <= 512
    result = json.loads(message.content)
    assert result["status"] == "blocked" and result["do_not_resubmit"]
    assert result["incomplete_handoff"] and "returned_assessment" in result["read_fields"]
    assert json.loads(view.read_receipt(result["result_ref"])["content"]) == raw
