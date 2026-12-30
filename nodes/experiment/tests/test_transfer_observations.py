"""Observed transfers, not a quota derived from tool-call counts."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.tool_registry import execute
from nodes.experiment.tests.test_060_finish_model_receipt import _state
from nodes.experiment.tests.test_resource_fetch_recovery_guidance import _attempt
from nodes.experiment.tools import ledger, ledger_hooks
from nodes.experiment.tools import finish  # noqa: F401 - register finish


@pytest.mark.parametrize("detail, expected", [
    ("bash: /dev/tty: No such device or address\nfatal: could not read Username for 'https://github.com': No such device or address", "git_credentials_unavailable"),
    ("fatal: could not read Password for 'https://github.com': terminal prompts disabled", "git_credentials_unavailable"),
    ("fatal: unable to access 'https://github.com/x/y': Recv failure: Connection was reset", "connection_error"),
    ("fatal: unable to access 'https://github.com/x/y': The requested URL returned error: 404", "http_not_found"),
    ("fatal: Authentication failed", "http_access_denied"),
    ("fatal: unknown transport failure", "transfer_failed"),
])
def test_git_error_does_not_invent_repository_status(tmp_path, monkeypatch, detail, expected):
    got, calls, _ = _attempt(tmp_path, monkeypatch, [(128, {}, detail)], kind="git")
    assert got["error_code"] == expected
    assert got["git_network_invocations"] == len(calls) == 1
    assert got.get("http_attempts") is None
    assert got.get("http_code") == (404 if expected == "http_not_found" else None)
    if expected == "git_credentials_unavailable":
        assert "凭据" in got["error"] and "仓库是否存在" in got["error"]
        assert "404" not in got["error"] and not got["retryable"]


def test_git_rejected_before_dispatch_is_distinct_from_unknown_count(tmp_path, monkeypatch):
    from nodes.experiment.tests.test_v3_fetch_preparation_admission import SOURCE, _state as setup
    from nodes.experiment.tools import resource_fetch
    state = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(resource_fetch, "spawn_and_wait", lambda *a, **kw: pytest.fail("dispatched"))
    got = asyncio.run(resource_fetch._fetch_resource(state, url=SOURCE, kind="git", max_http_attempts=2))
    assert got["request_sent"] is False and got["git_network_invocations"] == 0
    assert got["error_code"] == "http_attempt_limit_unsupported"


def _record(state, rows):
    ctx = SimpleNamespace(state=state, tool_call_records=rows, turn=3)
    ledger_hooks.record_turn_effects(ctx)
    return ledger_hooks.build_delta_view(state)


def test_search_fallback_visible_without_leaking_query_or_inventing_wire_count(tmp_path):
    state = _state(tmp_path)
    rows = [{"name": "web_search", "args": {"query": "private-query"}, "execution_id": str(i),
             "result": {"status": "success", "backend": "baidu", "results": [{"title": "private-result"}],
                        "ddg_fallback_reason": reason}}
            for i, reason in enumerate(["HTTP 429", "ConnectError: private-proxy"])]
    view = _record(state, rows)
    assert "搜索回执2份" in view and "双后端2份" in view and "429" in view
    assert _record(state, rows) == view
    records = ledger.open_ledger(state).records()
    assert "private-" not in json.dumps(records)
    assert "总请求数未知" in view
    kwargs = dict(outcome="partial", summary="No reference retrieved.")
    receipt = asyncio.run(execute("finish", state, **kwargs))
    assert receipt["outcome"] == "partial"
    note = receipt["sealed_limitations"][0]
    assert note in view and len(note) <= 220
    again = asyncio.run(execute("finish", state, **kwargs))
    assert again["sealed_limitations"] == receipt["sealed_limitations"]


def test_ordinary_local_work_adds_no_network_note(tmp_path):
    state = _state(tmp_path)
    assert "总请求数未知" not in ledger_hooks.build_delta_view(state)
    receipt = asyncio.run(execute("finish", state, outcome="partial", summary="Local work."))
    assert "总请求数未知" not in str(receipt)


def test_web_receipts_do_not_scan_untrusted_body_or_assume_every_search_fell_back(tmp_path):
    state = _state(tmp_path)
    view = _record(state, [
        {"name": "web_search", "result": {"status": "success", "backend": "baidu",
                                           "results": [{"title": "HTTP 429"}]}},
        {"name": "web_fetch", "result": {"status": "success", "text": "ddg_fallback_reason HTTP 429"}},
        {"name": "web_search", "result": {"status": "error", "ddg_error": "HTTP 502",
                                           "baidu_error": "TimeoutError"}},
    ])
    assert "双后端1份" in view and "网页回执1份" in view and "429" not in view


def test_transfer_saved_before_pause_and_replayed_from_sealed_receipt(tmp_path, monkeypatch):
    from core.agent_loop import run_loop
    from core.llm import LLMMessage
    from core.loader import load_harness
    from nodes.experiment import hooks
    from nodes.experiment.tools import resource_fetch as fetch

    state = _state(tmp_path)
    monkeypatch.setenv("HARNESS_SANDBOX_EGRESS_ALLOWLIST", "github.com")
    url = "https://github.com/example/solver?token=private-query"
    calls = []

    async def dispatch(*argv, **kw):
        calls.append(argv[0])
        if argv[0] == "git":
            return "done", 128, b"", b"fatal: could not read Username for 'https://github.com': No such device"
        return "done", 22, b'{"http_code":404}', b""

    monkeypatch.setattr(fetch, "spawn_and_wait", dispatch)
    git = asyncio.run(fetch._fetch_resource(state, url=url, kind="git"))
    assert git["error_code"] == "git_credentials_unavailable"
    # The turn ended with a permission pause: no effect recorder ran.
    assert "Git 联网命令派发1次" in ledger_hooks.build_delta_view(state)
    args = dict(url=url, kind="file", max_http_attempts=1)
    result = asyncio.run(fetch._fetch_resource(state, **args))
    assert result["http_code"] == 404
    view = _record(state, [dict(name="fetch_resource", args=args, result=result, execution_id="file:1")])
    rows = ledger.open_ledger(state).records()
    settled = [r["transfer"] for r in rows if r.get("transfer")]
    assert len(settled) == 2 and settled[0]["transfer_returncode"] == 128
    assert settled[1]["http_code"] == 404 and settled[1]["http_attempts"] == 1
    assert "private-query" not in json.dumps(rows)
    assert "文件下载尝试1次" in view and "仓库是否存在" in view
    receipt = asyncio.run(execute("finish", state, outcome="partial", summary="No independent reference."))
    note = receipt["sealed_limitations"][0]
    assert note in view and "总请求数未知" in note
    harness = load_harness("experiment")
    assert hooks.experiment_completion_admission
    assert harness.loop_hooks.index("experiment_ledger_recorder") < harness.loop_hooks.index("experiment_delta_view")
    call = {"id": "finish-result", "type": "function", "function": {"name": "finish", "arguments": "{}"}}
    messages = [LLMMessage(role="assistant", tool_calls=[call]),
                LLMMessage(role="tool", tool_call_id=call["id"], name="finish", content=json.dumps(receipt))]
    done = asyncio.run(run_loop(harness, state, messages, llm=None))
    assert note in done.final_text and calls == ["git", "curl"]


def test_shared_search_fallback_and_rate_limit_are_observable_on_first_turn(tmp_path, monkeypatch):
    from core.loop_hooks import run_on_turn_end
    from shared.tools import web
    state = _state(tmp_path)
    seen = []

    async def reply(url, **kwargs):
        seen.append(url)
        return SimpleNamespace(status_code=429 if len(seen) == 1 else 503)

    monkeypatch.setenv("WEB_SEARCH_BACKEND", "auto")
    monkeypatch.setattr(web, "_http_get", reply)
    got = asyncio.run(web._web_search(state, query="fixture"))
    assert len(seen) == 2 and got["ddg_error"] == "HTTP 429"
    row = dict(name="web_search", args={}, result=got, execution_id="search:1")
    ctx = SimpleNamespace(state=state, tool_call_records=[row], turn=1)
    order = [ledger_hooks.experiment_ledger_recorder, ledger_hooks.experiment_delta_view]
    notes = asyncio.run(run_on_turn_end(order, ctx))
    assert any("双后端1份" in n.content and "429" in n.content for n in notes)
    assert not asyncio.run(run_on_turn_end(order, ctx))
