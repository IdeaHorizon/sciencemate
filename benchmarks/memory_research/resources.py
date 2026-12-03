"""Resource receipts only; never infer scientific capability from account failures."""

from datetime import datetime, timezone
import json
import os

from benchmarks.memory_research.provider import provider_config, client_kwargs, stream_setting


def billing_rejected(text):
    return "HTTP 402" in text


async def balance_preflight(protocol=None):
    """Documented GET /user/balance; never send project data or expose amounts/key.

    https://api-docs.deepseek.com/api/get-user-balance/
    """
    protocol = protocol or {}
    config = provider_config(protocol)
    key = os.environ.get(config["api_key_env"])
    if not key:
        return {"allowed": False, "reason": "credential_missing"}
    if config["preflight"] == "tool_call":
        return await tool_preflight(protocol)
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            response = await client.get(
                "https://api.deepseek.com/user/balance", headers={"Authorization": "Bearer " + key}
            )
        payload = response.json() if response.status_code == 200 else {}
        available = payload.get("is_available")
        return {
            "allowed": response.status_code == 200 and available is True,
            "reason": "available"
            if available is True
            else "balance_unavailable"
            if available is False
            else "preflight_unavailable",
            "http_status": response.status_code,
            "is_available": available,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "amounts_and_credentials_redacted": True,
        }
    except (httpx.HTTPError, ValueError) as exc:
        return {
            "allowed": False,
            "reason": "preflight_unavailable",
            "error_type": type(exc).__name__,
        }


async def tool_preflight(protocol):
    """Small real transport/tool probe; no account balance claim or project data."""
    import time
    import asyncio
    from core.llm import LLMClient, LLMMessage

    start = time.monotonic()
    result = {
        "provider": provider_config(protocol),
        "model": protocol["model"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "project_data_sent": False,
        "balance_available": "not_exposed_by_provider",
        "transport": {"stream": stream_setting(protocol) == "1"},
    }
    previous_stream = os.environ.get("LLM_STREAM")
    os.environ["LLM_STREAM"] = stream_setting(protocol)
    try:
        options = client_kwargs(protocol)
        options.update(timeout=min(options["timeout"], 90), max_retries=0)
        response = await asyncio.wait_for(
            LLMClient(**options).chat(
                [
                    LLMMessage(
                        role="user",
                        content="Connectivity test: call connectivity_ping with token ok.",
                    )
                ],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "connectivity_ping",
                            "description": "Connectivity test",
                            "parameters": {
                                "type": "object",
                                "properties": {"token": {"type": "string", "enum": ["ok"]}},
                                "required": ["token"],
                            },
                        },
                    }
                ],
                max_tokens=512,
                temperature=0,
                _no_cache=True,
            ),
            timeout=90,
        )
        valid = False
        for call in response.tool_calls:
            function = call.get("function", {})
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    continue
            valid |= function.get("name") == "connectivity_ping" and arguments == {"token": "ok"}
        result.update(
            allowed=valid,
            reason="tool_probe_passed" if valid else "tool_probe_failed",
            usage=response.usage,
            finish_reason=response.finish_reason,
        )
    except Exception as exc:
        # Exception bodies may contain provider internals; retain only attribution.
        result.update(
            allowed=False,
            reason="provider_probe_failed",
            error_type=type(exc).__name__,
            http_status=getattr(exc, "status", None),
        )
    finally:
        if previous_stream is None:
            os.environ.pop("LLM_STREAM", None)
        else:
            os.environ["LLM_STREAM"] = previous_stream
    result["wall_seconds"] = round(time.monotonic() - start, 3)
    return result


def reported_tokens(directory):
    total = 0
    for path in directory.glob("*-r*/calls.jsonl"):
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue  # In-flight append is not a completed receipt.
            if row.get("event") == "completed":
                total += row.get("usage", {}).get("total_tokens", 0)
    return total
