"""Normal authenticated ASGI routes alongside a real, CPU-stalled collector."""
from __future__ import annotations

import asyncio

import pytest

from app.main import app
from app.services import diagnostics_process as owner
from .test_diagnostics_isolated_owner import cpu_worker  # noqa: F401
from .test_local_runtime_api import _headers, _token, runtime_client as runtime_client
from .test_session_diagnostics_bundle import _open_session


@pytest.mark.asyncio
async def test_cpu_worker_does_not_block_real_health_stop_or_single_capacity(runtime_client, cpu_worker, monkeypatch):
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    url = f'/api/v1/projects/{project}/sessions/{session}'
    processes, _, started = cpu_worker
    diagnostic = asyncio.create_task(client.get(url + '/diagnostics', headers=_headers(token)))
    directory = await started()
    health, stop, busy = await asyncio.gather(
        client.get('/health'),
        client.post('/api/v1/runs/no-active-run/interrupt',
                    headers=_headers(token), json={'reason': 'Stop'}),
        client.get(url + '/diagnostics', headers=_headers(token)),
    )
    # All three requests must finish while the original worker still owns capacity.
    assert not diagnostic.done() and processes[0].poll() is None
    assert health.status_code == 200
    # No model/runtime was started: the real stop route promptly reports that
    # fact, rather than manufacturing a successful scientific cancellation.
    assert stop.status_code == 404
    assert busy.status_code == 429
    # ASGI cancellation can return before the owner's shielded cleanup.
    active = owner._ACTIVE
    diagnostic.cancel()
    with pytest.raises(asyncio.CancelledError):
        await diagnostic
    await asyncio.wait_for(active.settled.wait(), 3)
    assert processes[0].poll() is not None and not directory.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", [False, True])
async def test_actual_asgi_http_disconnect_reaps_original_worker_without_task_cancel(
    runtime_client, cpu_worker, progress,
):
    from app.services.diagnostics_progress import MEDIA_TYPE
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    path = f'/api/v1/projects/{project}/sessions/{session}/diagnostics'
    incoming = asyncio.Queue()
    await incoming.put({'type': 'http.request', 'body': b'', 'more_body': False})
    sent = []

    async def receive():
        return await incoming.get()

    async def send(message):
        sent.append(message)

    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
             'method': 'GET', 'scheme': 'http', 'path': path, 'raw_path': path.encode(),
             'query_string': b'', 'root_path': '', 'server': ('qa', 80), 'client': ('qa', 1),
             'headers': [(key.lower().encode(), value.encode()) for key, value in _headers(token).items()]}
    if progress:
        scope['headers'].append((b'accept', MEDIA_TYPE.encode()))
    request = asyncio.create_task(app(scope, receive, send))
    processes, _, started = cpu_worker
    directory = await started()
    if progress:
        assert any(b'"type":"progress"' in item.get("body", b"") for item in sent)
    await incoming.put({'type': 'http.disconnect'})
    # Only the ASGI transport message was delivered; nobody cancelled request.
    await asyncio.wait_for(request, 2)
    assert request.cancelling() == 0
    assert processes[0].poll() is not None and not directory.exists()
    assert not any(message['type'] == 'http.response.body' and message.get('body', b'').startswith(b'PK')
                   for message in sent)
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_restart_drains_only_diagnostics_before_scheduling_exit(runtime_client, cpu_worker, monkeypatch):
    from app.config import settings
    from app.services import self_update
    monkeypatch.setattr(settings, 'profile', 'personal')
    monkeypatch.setattr(owner, '_RESTARTING', False)
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    url = f'/api/v1/projects/{project}/sessions/{session}/diagnostics'
    processes, _, started = cpu_worker
    diagnostic = asyncio.create_task(client.get(url, headers=_headers(token)))
    directory = await started()
    scheduled = []

    def schedule():
        assert processes[0].poll() is not None and not directory.exists()
        assert owner._ACTIVE is None
        scheduled.append(True)

    monkeypatch.setattr(self_update, 'schedule_restart', schedule)
    response = await client.post('/api/v1/update/restart', headers=_headers(token))
    assert response.status_code == 200 and scheduled == [True]
    assert (await diagnostic).status_code == 503
    assert (await client.get(url, headers=_headers(token))).status_code == 429


@pytest.mark.asyncio
async def test_restart_never_claims_cleanup_when_original_owner_is_unconfirmed(runtime_client, cpu_worker, monkeypatch):
    from app.config import settings
    from app.services import self_update
    monkeypatch.setattr(settings, 'profile', 'personal')
    monkeypatch.setattr(owner, '_RESTARTING', False)
    monkeypatch.setattr(owner, 'CLEANUP_GRACE_SECONDS', .01)
    original_settle = owner._settle
    allow_cleanup = asyncio.Event()

    async def uncertain(process, communication):
        return await original_settle(process, communication) if allow_cleanup.is_set() else False

    monkeypatch.setattr(owner, '_settle', uncertain)
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    diagnostic = asyncio.create_task(client.get(
        f'/api/v1/projects/{project}/sessions/{session}/diagnostics', headers=_headers(token)))
    _, _, started = cpu_worker
    directory = await started()
    scheduled = []
    monkeypatch.setattr(self_update, 'schedule_restart', lambda: scheduled.append(True))
    response = await client.post('/api/v1/update/restart', headers=_headers(token))
    assert response.status_code == 503 and response.json()['detail']['code'] == 'diagnostics_cleanup_unconfirmed'
    assert not scheduled and directory.exists()
    assert not owner.SLOT.acquire(blocking=False)
    allow_cleanup.set()
    assert (await diagnostic).status_code == 503
    for _ in range(200):
        if not owner._CLEANUPS:
            break
        await asyncio.sleep(.01)
    assert not owner._CLEANUPS and not directory.exists()
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_prefetch_reservation_cannot_launch_after_restart_drains(runtime_client, cpu_worker, monkeypatch):
    from app.api.v1 import sessions as session_api
    from app.config import settings
    from app.services import self_update
    monkeypatch.setattr(settings, 'profile', 'personal')
    monkeypatch.setattr(owner, '_RESTARTING', False)
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def prefetch(db):
        entered.set()
        await resume.wait()
        return []

    monkeypatch.setattr(session_api, 'known_secret_values', prefetch)
    scheduled = []
    monkeypatch.setattr(self_update, 'schedule_restart', lambda: scheduled.append(True))
    diagnostic = asyncio.create_task(client.get(
        f'/api/v1/projects/{project}/sessions/{session}/diagnostics', headers=_headers(token)))
    await asyncio.wait_for(entered.wait(), 2)
    assert owner._ACTIVE is None and not owner.SLOT.acquire(blocking=False)
    response = await client.post('/api/v1/update/restart', headers=_headers(token))
    assert response.status_code == 200 and scheduled == [True]
    resume.set()
    result = await diagnostic
    assert result.status_code == 503
    assert result.json()['detail']['code'] == 'diagnostics_interrupted_for_restart'
    assert cpu_worker[0] == []  # No worker, partial ZIP, or new process group.
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_response_construction_failure_cannot_orphan_a_finished_zip(runtime_client, monkeypatch, tmp_path):
    from app.api.v1 import sessions as session_api
    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    scratch = tmp_path / 'owners'
    scratch.mkdir()
    monkeypatch.setattr(owner.tempfile, 'tempdir', str(scratch))

    def broken_response(*args, **kwargs):
        raise RuntimeError('synthetic response-construction failure')

    monkeypatch.setattr(session_api, '_DiagnosticsFileResponse', broken_response)
    with pytest.raises(RuntimeError, match='synthetic response-construction failure'):
        await client.get(f'/api/v1/projects/{project}/sessions/{session}/diagnostics', headers=_headers(token))
    assert list(scratch.iterdir()) == []
    assert owner._ACTIVE is None
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_temp_storage_errors_are_actionable_and_disclose_no_exception(
    runtime_client, monkeypatch
):
    import errno

    client, _ = runtime_client
    token = await _token(client, 'researcher@atrium.local')
    project, session = await _open_session(client, token)
    url = f'/api/v1/projects/{project}/sessions/{session}/diagnostics'

    def no_space(**kwargs):
        raise OSError(errno.ENOSPC, 'private-exception', '/private-path')

    monkeypatch.setattr(owner.tempfile, 'mkdtemp', no_space)
    result = await client.get(url, headers=_headers(token))
    assert result.status_code == 503 and 'private-' not in result.text
    detail = result.json()['detail']
    assert detail['code'] == 'diagnostics_storage_full'
    assert detail['request_id'] == result.headers['X-Request-ID']
    assert owner.acquire_slot()
    owner.SLOT.release()
