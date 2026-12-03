import asyncio

import httpx
import pytest

from nodes.literature.tools.academic_paging import collect_page
from nodes.literature.tools.search_engines import SearchManager, source_failure_message

@pytest.mark.parametrize('status', [500, 503])
def test_public_source_notice_omits_upstream_html_and_preserves_evidence(status):
    diagnostic = {'http_status': status, 'status': 'error', 'error': '<html>private upstream diagnostic</html>'}
    notice = source_failure_message('pubmed', diagnostic)
    assert f'HTTP {status}' in notice
    assert '不影响其他来源' in notice
    assert '<html>' not in notice
    assert diagnostic['error'].startswith('<html>')

def test_rate_limit_is_not_confused_with_server_failure():
    assert '限流' in source_failure_message('crossref', {'http_status': 429})
    assert '超时' in source_failure_message('pubmed', {'status': 'timeout'})


@pytest.mark.asyncio
@pytest.mark.parametrize('error_type', [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
async def test_source_page_keeps_http_timeout_type_and_duration(monkeypatch, tmp_path, error_type):
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))

    async def timed_out(self, url, **kwargs):
        raise error_type("test transport timed out")

    monkeypatch.setattr(httpx.AsyncClient, "get", timed_out)
    result, _ = await collect_page(SearchManager(), 'optics', {'biorxiv'}, {}, None)
    diagnostic = result.source_diagnostics['biorxiv']
    warning, = result.warnings
    assert warning['sources'] == ['biorxiv']
    assert warning['reason'] == diagnostic['status'] == 'timeout'
    assert warning['timeout_type'] == diagnostic['timeout_type'] == error_type.__name__
    assert warning['elapsed_seconds'] == diagnostic['elapsed_seconds'] >= 0
    assert warning['http_status'] is None
    assert 'test transport timed out' in diagnostic['error']
    assert 'test transport timed out' not in warning['detail']


@pytest.mark.asyncio
async def test_group_deadline_records_actual_duration_and_cancels_source(monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))
    events = []
    manager = SearchManager(progress_callback=events.append)
    manager._last_search_diagnostics = {}
    cancelled = asyncio.Event()

    class SlowSource:
        async def search(self, *args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    result = await manager._safe_search(SlowSource(), 'optics', 1, 'arxiv', timeout_sec=0.01)
    diag = manager._last_search_diagnostics['arxiv']
    assert not result and cancelled.is_set()
    assert diag['status'] == events[-1]['source_status'] == 'timeout'
    assert diag['timeout_type'] == 'deadline'
    assert diag['elapsed_seconds'] == events[-1]['elapsed_seconds'] >= 0.01
