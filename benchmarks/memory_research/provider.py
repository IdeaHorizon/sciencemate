"""Explicit, frozen provider selection shared by all evaluation entry points.

Manifests contain an environment-variable name, never an API credential. Old
protocols keep their original DeepSeek binding when no provider is specified.
"""

import os
from urllib.parse import urlsplit


def provider_config(protocol):
    config = dict(
        protocol.get("provider")
        or {
            "name": "deepseek",
            "base_url": "https://api.deepseek.com",
            "api_key_env": "DEEPSEEK_API_KEY",
            "preflight": "deepseek_balance",
        }
    )
    allowed = {"name", "base_url", "api_key_env", "preflight"}
    if set(config) - allowed:
        raise ValueError("Provider manifests may contain routing metadata only")
    url = urlsplit(config["base_url"])
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError("Invalid provider base URL")
    if config["preflight"] not in {"deepseek_balance", "tool_call"}:
        raise ValueError("Unknown provider preflight")
    if config["preflight"] == "deepseek_balance" and url.hostname != "api.deepseek.com":
        raise ValueError("DeepSeek balance checks require the official DeepSeek endpoint")
    return config


def client_kwargs(protocol):
    config = provider_config(protocol)
    credential = os.environ.get(config["api_key_env"])
    if not credential:
        raise ValueError("Evaluation provider credential is missing")
    return {
        "api_key": credential,
        "base_url": config["base_url"],
        "model": protocol["model"],
        "max_retries": protocol["limits"]["request_retries"],
        "timeout": protocol["limits"]["request_timeout_seconds"],
    }


def stream_setting(protocol):
    stream = protocol.get("transport", {}).get("stream", False)
    if not isinstance(stream, bool):
        raise ValueError("Frozen transport.stream must be a boolean")
    return "1" if stream else "0"


def install_environment(protocol):
    """Bind native curator/reviewer child clients to the same frozen provider."""
    values = client_kwargs(protocol)
    os.environ.update(
        LLM_API_KEY=values["api_key"],
        LLM_BASE_URL=values["base_url"],
        LLM_MODEL=values["model"],
        LLM_CONTEXT_WINDOW=str(protocol["limits"]["context_tokens"]),
        LLM_TIMEOUT=str(values["timeout"]),
        LLM_MAX_RETRIES=str(values["max_retries"]),
        LLM_STREAM=stream_setting(protocol),
    )
