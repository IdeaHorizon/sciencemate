"""Exercise real fetch admission, retry and settlement with local downloader doubles."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from nodes.experiment.tests.test_v3_fetch_preparation_admission import SOURCE, _state
from nodes.experiment.tools import ledger, resource_fetch as fetch


def _attempt(tmp_path, monkeypatch, replies, **options):
    state = _state(tmp_path, monkeypatch)
    calls, delays = [], []

    async def spawn(*args, **kwargs):
        if args[0] == "curl":
            assert "--globoff" in args
        calls.append(args[-1])
        rc, meta, detail = replies[min(len(calls), len(replies)) - 1]
        (Path(kwargs["writable_roots"][0]) / "download").write_bytes(b"body")
        return "done", rc, json.dumps(meta).encode(), detail.encode()

    async def backoff(_state, delay, _deadline):
        delays.append(delay)

    monkeypatch.setattr(fetch, "spawn_and_wait", spawn)
    monkeypatch.setattr(fetch, "_sleep_for_curl_retry", backoff)
    result = asyncio.run(fetch._fetch_resource(
        state, url=SOURCE + "?token=private-source", destination="input.bin", **options))
    transcript = state.transcript_path.read_text(encoding="utf-8")
    rows = ledger.open_ledger(state).records()
    settled, = [r for r in rows if r["kind"] == "action_settled"]
    if result["status"] == "error":
        assert settled["state"] == "failed"
        assert not (fetch.experiment_output_dir(state, "runtime") / "acquired/input.bin").exists()
    published = transcript + json.dumps([result, rows], default=str)
    assert "private-source" not in published and "private-target" not in published
    return result, calls, delays


def test_allowance_covers_redirect_and_retry_together(tmp_path, monkeypatch):
    target = "https://github.com/target?token=private-target"
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (0, {"http_code": 302, "redirect_url": target}, ""),
        (22, {"http_code": 503}, ""),
        (0, {"http_code": 200}, ""),
    ], max_http_attempts=2)
    assert len(calls) == result["http_attempts"] == 2
    assert not delays and result["http_code"] == 503
    assert result["attempt_limit_reached"] and not result["retryable"]


def test_no_approval_or_next_hop_at_limit(tmp_path, monkeypatch):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (0, {"http_code": 302, "redirect_url": "https://example.invalid/second"}, ""),
    ], max_http_attempts=1)
    assert len(calls) == result["http_attempts"] == 1
    assert result["error_code"] == "http_attempt_limit_reached"
    assert not delays and "request_network_access" not in result


def test_last_allowed_attempt_can_succeed(tmp_path, monkeypatch):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (22, {"http_code": 503}, ""), (0, {"http_code": 200}, ""),
    ], max_http_attempts=2)
    assert result["status"] == "success"
    assert len(calls) == result["http_attempts"] == 2 and delays == [1.0]


def test_redirect_denial_is_not_a_free_first_request(tmp_path, monkeypatch):
    result, calls, _ = _attempt(tmp_path, monkeypatch, [
        (0, {"http_code": 302, "redirect_url": "https://example.invalid/second"}, ""),
    ], max_http_attempts=2)
    assert len(calls) == result["http_attempts"] == 1
    assert result["request_sent"] is False
    assert result["request_sent_scope"] == "blocked_host_only"


@pytest.mark.parametrize("options", [{"max_http_attempts": 0}, {"kind": "git", "max_http_attempts": 1}])
def test_zero_or_unmeasurable_allowance_never_spawns(tmp_path, monkeypatch, options):
    state = _state(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(fetch, "spawn_and_wait", lambda *a, **kw: calls.append(a))
    result = asyncio.run(fetch._fetch_resource(state, url=SOURCE, **options))
    assert result["status"] == "error" and result["request_sent"] is False
    assert not calls


@pytest.mark.parametrize("code, category", [
    (429, "http_rate_limited"), (401, "http_access_denied"),
    (403, "http_access_denied"), (404, "http_not_found"), (410, "http_not_found"),
    (400, "http_error"),
])
def test_http_client_errors_do_not_repeat_or_publish_body(tmp_path, monkeypatch, code, category):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (22, {"http_code": code, "url_effective": SOURCE + "?token=private-source"},
         "curl: (22) The requested URL returned error: 500 https://proxy.invalid/?id=private-target")
    ])
    assert len(calls) == 1 and not delays
    assert result["http_attempts"] == 1
    assert result["http_code"] == code and result["error_code"] == category
    assert not result["retryable"] and result["retryable_after_change"]
    assert "先原样重试" not in result["error"] and "500" not in result["error"]
    if code == 429:
        assert "限流" in result["recovery"] and "停止" in result["recovery"]
    if code == 404:
        assert "原" in result["recovery"] and "官方" in result["recovery"]


@pytest.mark.parametrize("rc, meta, err", [
    (22, {}, "curl: (22) The requested URL returned error: 429"),
    (22, {}, "curl: (22) 429 Too Many Requests"),
    (22, {"response_code": "429"}, ""),
    (28, {"http_code": 429}, "timed out while receiving the response body"),
    (0, {"http_code": 429}, ""),
])
def test_rate_limit_on_redirect_target_stops_without_replay(tmp_path, monkeypatch, rc, meta, err):
    target = "https://github.com/target?token=private-target"
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (0, {"http_code": 302, "redirect_url": target}, ""),
        (rc, meta, err),
    ])
    assert len(calls) == 2 and calls[-1] == target and not delays
    assert result["error_code"] == "http_rate_limited"
    assert result["http_code"] == 429


def test_transient_failure_can_recover_without_extra_request(tmp_path, monkeypatch):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (22, {"http_code": 502}, ""), (0, {}, "proxy: HTTP/1.1 404"),
    ])
    assert result["status"] == "success" and Path(result["destination"]).read_bytes() == b"body"
    assert len(calls) == 2 and delays == [1.0]


def test_transient_failure_followed_by_rate_limit_ends_backoff(tmp_path, monkeypatch):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (22, {"http_code": 502}, ""), (22, {"http_code": 429}, ""),
    ])
    assert result["error_code"] == "http_rate_limited"
    assert len(calls) == 2 and delays == [1.0]


def test_git_authentication_failure_is_not_an_egress_request(tmp_path, monkeypatch):
    result, calls, delays = _attempt(tmp_path, monkeypatch, [
        (128, {}, "fatal: Authentication failed"),
    ], kind="git")
    assert result["error_code"] == "http_access_denied"
    assert "http_code" not in result and "认证" in result["recovery"]
    assert len(calls) == 1 and not delays


@pytest.mark.parametrize("rc, category, hint", [
    (6, "dns_error", "DNS"), (60, "tls_error", "证书"),
    (28, "acquisition_timeout", "超时"), (7, "connection_error", "连接"),
])
def test_transport_errors_never_claim_source_absence(tmp_path, monkeypatch, rc, category, hint):
    result, calls, _ = _attempt(tmp_path, monkeypatch, [
        (rc, {"http_code": 0}, "proxy: https://proxy.invalid/?id=private-target"),
    ])
    assert result["error_code"] == category and "http_code" not in result
    assert hint in result["recovery"] and "官方" in result["recovery"]
    assert len(calls) <= fetch._MAX_CURL_ATTEMPTS


def test_checksum_failure_keeps_original_proof_requirement(tmp_path, monkeypatch):
    result, calls, delays = _attempt(
        tmp_path, monkeypatch, [(0, {"http_code": 200}, "")], expected_sha256="a" * 64)
    assert result["error_code"] == "checksum_mismatch" and "原" in result["recovery"]
    assert not result["retryable"] and len(calls) == 1 and not delays
