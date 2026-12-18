"""Provider switches must affect real and child clients without leaking credentials."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchmarks.memory_research.provider import (
    client_kwargs,
    install_environment,
    provider_config,
    stream_setting,
)
from benchmarks.memory_research.resources import balance_preflight


@pytest.fixture
def protocol():
    settings = {
        "provider": {
            "name": "test-gateway",
            "base_url": "http://gateway.invalid:17882/v1",
            "api_key_env": "EVALUATION_TEST_KEY",
            "preflight": "tool_call",
        },
        "model": "gateway-model",
        "limits": {"request_retries": 1, "request_timeout_seconds": 180, "context_tokens": 64000},
    }
    # install_environment writes directly to os.environ, including keys that
    # were absent before the test. Keep the mock gateway out of later runs.
    with patch.dict("os.environ"):
        yield settings


def test_old_protocol_keeps_original_binding_and_invalid_balance_route_is_rejected(protocol):
    assert provider_config({})["api_key_env"] == "DEEPSEEK_API_KEY"
    protocol["provider"]["preflight"] = "deepseek_balance"
    with pytest.raises(ValueError, match="official DeepSeek"):
        provider_config(protocol)


def test_native_clients_receive_same_frozen_provider(protocol, monkeypatch):
    monkeypatch.setenv("EVALUATION_TEST_KEY", "test-secret")
    for name in [
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_CONTEXT_WINDOW",
        "LLM_TIMEOUT",
        "LLM_MAX_RETRIES",
        "LLM_STREAM",
    ]:
        monkeypatch.delenv(name, raising=False)
    assert client_kwargs(protocol)["api_key"] == "test-secret"
    install_environment(protocol)
    import os

    assert os.environ["LLM_BASE_URL"] == protocol["provider"]["base_url"]
    assert os.environ["LLM_MODEL"] == "gateway-model"
    assert os.environ["LLM_API_KEY"] == "test-secret"
    assert "test-secret" not in json.dumps(protocol)


def test_transport_defaults_preserve_old_runs_and_new_streaming_is_explicit(protocol, monkeypatch):
    import os

    assert stream_setting(protocol) == "0"
    protocol["transport"] = {"stream": True}
    monkeypatch.setenv("EVALUATION_TEST_KEY", "test-secret")
    monkeypatch.setenv("LLM_STREAM", "0")
    install_environment(protocol)
    assert os.environ["LLM_STREAM"] == "1"
    protocol["transport"]["stream"] = "false"
    with pytest.raises(ValueError):
        stream_setting(protocol)


@pytest.mark.asyncio
async def test_gateway_preflight_uses_tool_transport_not_deepseek_balance(protocol, monkeypatch):
    import httpx

    from core.llm import LLMClient

    monkeypatch.setenv("EVALUATION_TEST_KEY", "test-secret")
    protocol["transport"] = {"stream": True}
    monkeypatch.setenv("LLM_STREAM", "0")

    async def forbidden(*args, **kwargs):
        raise AssertionError("Gateway credentials must never be sent to the DeepSeek balance API")

    monkeypatch.setattr(httpx.AsyncClient, "get", forbidden)

    async def chat(client, messages, **kwargs):
        import os

        assert os.environ["LLM_STREAM"] == "1"
        assert client.base_url == "http://gateway.invalid:17882"
        assert client.model == "gateway-model"
        assert kwargs["max_tokens"] == 512
        assert "intake" not in messages[0].content
        return SimpleNamespace(
            tool_calls=[{"function": {"name": "connectivity_ping", "arguments": '{"token":"ok"}'}}],
            usage={"total_tokens": 100},
            finish_reason="tool_calls",
        )

    monkeypatch.setattr(LLMClient, "chat", chat)
    result = await balance_preflight(protocol)
    assert result["allowed"] is True
    assert result["usage"]["total_tokens"] == 100
    assert "test-secret" not in json.dumps(result)
    import os

    assert os.environ["LLM_STREAM"] == "0"


def test_any_provider_payment_required_stops_queued_work():
    from benchmarks.memory_research.resources import billing_rejected

    assert billing_rejected("LLM API HTTP 402: Payment Required")
    assert not billing_rejected("HTTP 429: rate limited")


@pytest.mark.asyncio
async def test_gateway_malformed_or_failed_probe_blocks_without_exposing_body(
    protocol, monkeypatch
):
    from core.llm import LLMClient

    monkeypatch.setenv("EVALUATION_TEST_KEY", "test-secret")

    async def chat(*args, **kwargs):
        return SimpleNamespace(
            tool_calls=[{"function": {"name": "connectivity_ping", "arguments": "broken"}}],
            usage={},
            finish_reason="length",
        )

    monkeypatch.setattr(LLMClient, "chat", chat)
    assert (await balance_preflight(protocol))["allowed"] is False

    async def failed(*args, **kwargs):
        raise RuntimeError("test-secret")

    monkeypatch.setattr(LLMClient, "chat", failed)
    result = await balance_preflight(protocol)
    assert result["allowed"] is False
    assert "test-secret" not in json.dumps(result)
