"""Real HTTP calls across a live model switch, without replacing the worker/client."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from core import model_roles, runtime_secrets, summarizer
from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage


@pytest.fixture(autouse=True)
def model_runtime(monkeypatch):
    for name, value in (("_bindings", {}), ("_installed", False), ("_from_channel", False),
                        ("_resolver", None), ("_credential_history", set())):
        monkeypatch.setattr(model_roles, name, value)
    monkeypatch.setattr(runtime_secrets, "_SECRETS", {})
    monkeypatch.setenv("LLM_STREAM", "0")
    for name in ("HARNESS_MODEL_ROLES", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


@asynccontextmanager
async def provider(*, hold=False, retry=False):
    calls = []
    started, release = asyncio.Event(), asyncio.Event()

    async def handle(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in header.decode().split("\r\n")[1:] if ": " in line)
        body = json.loads(await reader.readexactly(int(headers["Content-Length"])))
        calls.append((body, headers.get("Authorization")))
        index = len(calls)
        started.set()
        if hold and index == 1:
            await release.wait()
        status = 503 if retry and index == 1 else 200
        response = ({"error": {"message": "temporarily unavailable"}} if status == 503 else
                    {"model": body["model"], "choices": [{"message": {"content": "finished"},
                     "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        encoded = json.dumps(response).encode()
        writer.write(f"HTTP/1.1 {status} {'OK' if status == 200 else 'Unavailable'}\r\nContent-Type: application/json\r\nContent-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode() + encoded)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    try:
        yield SimpleNamespace(url=url, calls=calls, started=started, release=release)
    finally:
        release.set()
        server.close()
        await server.wait_closed()


def binding(server, name, key, window=128000):
    return dict(backend_id=name, provider="openai_compatible", model=name, base_url=server.url,
                api_key=key, context_window_tokens=window)


def install_selection(selected):
    async def resolve():
        return json.dumps(selected)
    model_roles.set_resolver(resolve)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_live_switch_keeps_inflight_request_and_retries_atomic_but_updates_next_calls(retry, monkeypatch):
    monkeypatch.setattr("core.llm._compute_backoff", lambda *args, **kwargs: 0)
    async with provider(hold=True, retry=retry) as old, provider() as new:
        selected = {"reasoning": binding(old, "old-model", "old-provider-secret")}
        install_selection(selected)
        client = LLMClient(max_retries=1)
        silent = client.spawn_silent()  # Created before the switch, still follows the role.
        messages = [LLMMessage("user", "continue the same research")]
        in_flight = asyncio.create_task(client.chat(messages))
        try:
            await asyncio.wait_for(old.started.wait(), 5)
            selected["reasoning"] = binding(new, "new-model", "new-provider-secret", 64000)
            following = await client.chat(messages)
            child = await LLMClient().chat(messages)
            summary = await silent.chat(messages)
            old.release.set()
            previous = await asyncio.wait_for(in_flight, 5)
        finally:
            old.release.set()
            if not in_flight.done():
                in_flight.cancel()
                await asyncio.gather(in_flight, return_exceptions=True)
        assert len(old.calls) == (2 if retry else 1)
        assert all(body["model"] == "old-model" and key == "Bearer old-provider-secret"
                   for body, key in old.calls)
        assert len(new.calls) == 3
        assert all(body["model"] == "new-model" and key == "Bearer new-provider-secret"
                   for body, key in new.calls)
        assert previous.model_binding["backend_id"] == "old-model"
        assert all(reply.model_binding["backend_id"] == "new-model"
                   for reply in (following, child, summary))
        assert following.model_binding["context_window_tokens"] == 64000
        # A newly installed key and a retired key remain covered by output redaction.
        from platform_runtime import SecretFilter
        assert SecretFilter().text("old-provider-secret new-provider-secret") == "[REDACTED] [REDACTED]"


@pytest.mark.asyncio
async def test_role_removal_and_resolution_failure_cannot_fall_back_to_stale_configuration():
    async with provider() as endpoint:
        selected = {"reasoning": binding(endpoint, "model", ""),
                    "visual_review": binding(endpoint, "vision", "vision-secret")}
        install_selection(selected)
        client = LLMClient(role="visual_review")
        assert (await client.for_request()).model == "vision"
        del selected["visual_review"]
        with pytest.raises(model_roles.ModelRoleUnavailable):
            await client.chat([LLMMessage("user", "inspect")])
        assert not endpoint.calls
        async def unavailable():
            raise ConnectionError("configuration database unavailable")
        model_roles.set_resolver(unavailable)
        with pytest.raises(ConnectionError):
            await LLMClient().chat([LLMMessage("user", "continue")])
        assert not endpoint.calls


@pytest.mark.asyncio
async def test_context_window_and_provider_observations_follow_each_request():
    endpoint = SimpleNamespace(url="http://unused/v1")
    selected = {"reasoning": binding(endpoint, "large", "key-large", 1000000)}
    install_selection(selected)
    source = LLMClient()
    state = SimpleNamespace(hook_state={})
    harness = NodeHarness(node_type="literature", system_prompt="test", context_window_from_model=True)
    summarizer.bind_context_model(state, await source.for_request())
    assert summarizer.hard_cap_window(harness, state) == 1000000
    state.hook_state.update(_ctx_prompt_samples=[1.8])
    state.hook_state[summarizer.PROVIDER_HARD_CAP_KEY] = 200000
    selected["reasoning"] = binding(endpoint, "small", "key-small", 32000)
    summarizer.bind_context_model(state, await source.for_request())
    assert summarizer.hard_cap_window(harness, state) == 32000
    assert "_ctx_prompt_samples" not in state.hook_state
    assert summarizer.PROVIDER_HARD_CAP_KEY not in state.hook_state
    selected["reasoning"] = binding(endpoint, "unknown-capacity", "key-unknown", None)
    summarizer.bind_context_model(state, await source.for_request())
    from core.harness import UNKNOWN_MODEL_CONTEXT_TOKENS
    assert summarizer.hard_cap_window(harness, state) == UNKNOWN_MODEL_CONTEXT_TOKENS
    selected["reasoning"] = binding(endpoint, "small", "key-small", 32000)
    summarizer.bind_context_model(state, await source.for_request())
    # Node budgets continue to constrain the physical window.
    harness.context_window_from_model, harness.max_context_tokens = False, 16000
    assert summarizer.hard_cap_window(harness, state) == 16000


@pytest.mark.asyncio
async def test_running_node_rebinds_between_tool_turns_and_records_actual_models(tmp_path, monkeypatch):
    from core.agent_loop import run_loop
    from core.bootstrap import bootstrap
    from core.state import State

    bootstrap()
    selected = {"reasoning": binding(SimpleNamespace(url="http://endpoint/v1"),
                                     "original", "original-secret", 1000000)}
    install_selection(selected)
    requests = []

    async def post(request, payload, **kwargs):
        requests.append((request.binding_identity(), payload))
        if len(requests) == 1:
            selected["reasoning"] = binding(SimpleNamespace(url="http://replacement/v1"),
                                             "replacement", "replacement-secret", 64000)
            message = {"content": None, "tool_calls": [{"id": "probe", "type": "function",
                       "function": {"name": "list_artifacts", "arguments": "{}"}}]}
        else:
            message = {"content": "Research step completed."}
        return {"model": payload["model"], "choices": [{"message": message,
                "finish_reason": "tool_calls" if len(requests) == 1 else "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8}}

    monkeypatch.setattr(LLMClient, "_post_with_retry", post)
    harness = NodeHarness(node_type="literature", system_prompt="test", tools=["list_artifacts"],
                          max_turns=3, context_window_from_model=True)
    state = State.new(node_type="literature", base_dir=tmp_path / "runs")
    result = await run_loop(harness, state, [LLMMessage("user", "continue")], LLMClient())
    assert result.status == "completed"
    assert [payload["model"] for _, payload in requests] == ["original", "replacement"]
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    calls = [row for row in events if row["event"] == "llm_request"]
    replies = [row for row in events if row["event"] == "llm_response"]
    assert [row["model_binding"]["backend_id"] for row in calls] == ["original", "replacement"]
    assert [row["model_binding"] for row in replies] == [row["model_binding"] for row in calls]
    assert state.hook_state["_ctx_model"] == ["http://replacement", "replacement"]
    assert summarizer.hard_cap_window(harness, state) == 64000


@pytest.mark.asyncio
async def test_switch_during_compaction_reprepares_the_main_request_for_the_new_capacity(monkeypatch):
    from core.context_lifecycle import prepare_request_client

    endpoint = SimpleNamespace(url="http://provider/v1")
    selected = {"reasoning": binding(endpoint, "original", "original-secret", 1000000)}
    install_selection(selected)
    state = SimpleNamespace(hook_state={}, append_transcript=lambda *args, **kwargs: None)
    harness = NodeHarness(node_type="literature", system_prompt="test", context_window_from_model=True)
    messages = [LLMMessage("user", "research history")]
    windows = []
    compactions = []

    def needs_compaction(*args, **kwargs):
        windows.append(summarizer.hard_cap_window(harness, state))
        return len(compactions) < 2, 1000

    async def compact(harness, state, messages, request, *args, **kwargs):
        compactions.append(request.model)
        if len(compactions) == 1:
            selected["reasoning"] = binding(endpoint, "replacement", "replacement-secret", 32000)
        return list(messages)

    monkeypatch.setattr(summarizer, "should_compress", needs_compaction)
    monkeypatch.setattr(summarizer, "run_summarizer", compact)
    request, compacted = await prepare_request_client(harness, state, messages, LLMClient(),
                                                      turn=1, output_tokens=1000)
    assert compacted and request.model == "replacement"
    assert compactions == ["original", "replacement"]
    assert windows == [1000000, 32000]
    assert request.context_window_tokens == 32000


@pytest.mark.asyncio
async def test_switching_endpoints_with_the_same_model_name_does_not_reuse_the_old_cache(monkeypatch):
    monkeypatch.setenv("HARNESS_LLM_CACHE", "on")
    async with provider() as first, provider() as second:
        selected = {"reasoning": binding(first, "same-model-name", "first-provider-secret")}
        install_selection(selected)
        client = LLMClient()
        messages = [LLMMessage("user", "cached deterministic request")]
        await client.chat(messages, temperature=0)
        selected["reasoning"] = binding(second, "same-model-name", "second-provider-secret")
        await client.chat(messages, temperature=0)
        assert len(first.calls) == len(second.calls) == 1
        assert second.calls[0][1] == "Bearer second-provider-secret"


@pytest.mark.asyncio
async def test_request_binding_preserves_node_client_request_options():
    from nodes.data.model_client import data_model_client

    async with provider() as endpoint:
        install_selection({"reasoning": binding(endpoint, "model", "provider-secret")})
        client = data_model_client(LLMClient())
        await client.chat([LLMMessage("user", "analyze")], reasoning_effort="high")
        assert endpoint.calls[0][0]["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_custom_client_factory_remains_supported_by_the_real_loop(tmp_path, monkeypatch):
    from core import llm as llm_module
    from core.agent_loop import run_loop
    from core.bootstrap import bootstrap
    from core.state import State

    bootstrap()
    class ScriptedClient:
        calls = 0
        async def chat(self, messages, **kwargs):
            self.calls += 1
            return llm_module.LLMResponse(content="Completed.", tool_calls=[],
                                          finish_reason="stop", usage={})
    client = ScriptedClient()
    monkeypatch.setattr(llm_module, "LLMClient", lambda *args, **kwargs: client)
    harness = NodeHarness(node_type="literature", system_prompt="test", max_turns=2)
    state = State.new(node_type="literature", base_dir=tmp_path / "runs")
    result = await run_loop(harness, state, [LLMMessage("user", "continue")], client)
    assert result.status == "completed" and client.calls == 1


@pytest.mark.asyncio
async def test_existing_client_can_request_after_its_constructor_is_wrapped(monkeypatch):
    from core import llm as llm_module

    async with provider() as endpoint:
        install_selection({"reasoning": binding(endpoint, "model", "provider-secret")})
        client = LLMClient()
        monkeypatch.setattr(llm_module, "LLMClient", lambda *args, **kwargs: client)
        response = await client.chat([LLMMessage("user", "continue")])
        assert response.content == "finished" and len(endpoint.calls) == 1


@pytest.mark.asyncio
async def test_dispatch_explanation_uses_active_coordinator_without_tools_or_streaming(tmp_path):
    from core.coordinator_update import explain
    from core.state import State

    state = State.new("_orchestrator", tmp_path)
    async with provider() as server:
        install_selection({"reasoning": binding(server, "lead", "local-test-credential")})
        client = LLMClient()
        streamed = []
        client.stream_display = streamed.append
        call = {"id": "check", "function": {"name": "run_node", "arguments": json.dumps({
            "node_type": "experiment", "task": "Hold utility constant and compare the two orders.",
            "node_inputs": {"private_context": "not part of the question"}})}}
        messages = [LLMMessage("user", "Does the order still matter?"),
                    LLMMessage("tool", json.dumps({"child_status": "completed",
                        "returned_assessment": {"finding": "Matched utility differed."}}),
                        name="run_node", tool_call_id="previous"),
                    LLMMessage("assistant", tool_calls=[call], reasoning_content="private reasoning")]
        await explain(state, messages, await client.for_request(), 2, call=call)
        (body, auth), = server.calls
        assert body["model"] == "lead" and auth == "Bearer local-test-credential"
        assert not body.get("tools") and not streamed
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        assert "private" not in str(body) and "Hold utility constant" in str(body)
        row, = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
        assert row["event"] == "coordinator_update" and row["content"] == "finished"
        assert row["model_binding"]["backend_id"] == "lead" and state.tokens_used == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["writing", "data", "_orchestrator"])
async def test_concrete_nodes_follow_model_and_gateway_limit(node):
    from core.loader import load_harness

    endpoint = SimpleNamespace(url="http://unused/v1")
    selected = {"reasoning": binding(endpoint, "deepseek-flash", "key", None)}
    install_selection(selected)
    source = LLMClient()
    state = SimpleNamespace(hook_state={})
    harness = load_harness(node)
    assert harness.context_window_from_model
    summarizer.bind_context_model(state, await source.for_request())
    assert summarizer.effective_context_window(harness, state) == 1_000_000
    state.hook_state[summarizer.PROVIDER_HARD_CAP_KEY] = 65536
    summarizer.bind_context_model(state, await source.for_request())
    assert summarizer.hard_cap_window(harness, state) == 65536
    selected["reasoning"] = binding(endpoint, "deepseek-flash", "key", 32768)
    summarizer.bind_context_model(state, await source.for_request())
    assert summarizer.effective_context_window(harness, state) == 32768
