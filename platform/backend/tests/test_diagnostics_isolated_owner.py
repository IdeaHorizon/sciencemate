"""Real ephemeral OS children, never model workers or a replacement backend."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time
import zipfile

import pytest

from app.services import diagnostics_process as owner


def _arguments(tmp_path):
    runs = tmp_path / 'runs'
    (runs / 'run').mkdir(parents=True)
    (runs / 'run' / 'events.jsonl').write_text(json.dumps({
        'password': 'private-value-42', 'contents': [r'\"' * 24000],
    }))
    logs = tmp_path / 'logs'
    logs.mkdir()
    return dict(project_id='project-qa', session_id='session-qa', session_facts={},
                session_created_at=None, runs_root=runs, logs_dir=logs,
                secrets=['private-value-42'], shared_log=False,
                profile_label='personal', app_version='qa')


@pytest.fixture
def cpu_worker(monkeypatch, tmp_path):
    """Run the exact old escaped-string backtracking shape in a killable child."""
    real_popen = subprocess.Popen
    processes, calls, directories = [], [], []
    ready = tmp_path / 'worker-ready'
    code = r'''
import json, pathlib, re, sys
args = json.load(sys.stdin)
directory = pathlib.Path(args['destination_dir'])
(directory / 'partial.zip').write_bytes(b'partial-not-redacted')
pathlib.Path(sys.argv[1]).write_text(str(directory))
pattern = re.compile(r'"((?:[^"\\]|\\.)*)"(\s*:\s*)"(?:[^"\\]|\\.)*"')
pattern.sub('safe', r'\"' * 200000)
while True: pass
'''

    def start(argv, **kwargs):
        if argv != [sys.executable, '-m', 'app.services.diagnostics_process', '--worker']:
            return real_popen(argv, **kwargs)
        calls.append((argv, kwargs))
        actual_options = dict(kwargs)
        if sys.platform != 'win32':
            # Windows syscall branch QA uses a real host child; the host
            # cannot accept CREATE_NEW_PROCESS_GROUP/CREATE_NO_WINDOW flags.
            actual_options.pop('creationflags', None)
        process = real_popen([sys.executable, '-c', code, str(ready)], **actual_options)
        processes.append(process)
        return process

    monkeypatch.setattr(owner.subprocess, 'Popen', start)
    monkeypatch.setattr(owner, 'CLEANUP_GRACE_SECONDS', 1)

    async def started():
        for _ in range(200):
            if ready.is_file():
                directory = Path(ready.read_text())
                directories.append(directory)
                return directory
            await asyncio.sleep(.01)
        raise AssertionError('owned QA child never started')

    yield processes, calls, started
    # Only test-owned children; never inspect or signal App/author processes.
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
    for directory in directories:
        assert not directory.exists(), 'an undelivered private ZIP lost its cleanup owner'


def _shared_windows_branch(monkeypatch, enabled):
    if not enabled or sys.platform == 'win32':
        return
    from types import SimpleNamespace

    control = owner._process_control()
    jobs = {}
    original_kill = control.kill

    def create_job(**kwargs):
        handle = object()
        jobs[handle] = None
        return handle

    def terminate_job(handle):
        assert original_kill(jobs[handle])

    monkeypatch.setattr(control, '_WINDOWS', True)
    monkeypatch.setattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200, raising=False)
    monkeypatch.setattr(control, '_win32', SimpleNamespace(
        create_job=create_job, assign=lambda handle, pid: jobs.__setitem__(handle, pid),
        terminate_job=terminate_job, close=lambda handle: jobs.pop(handle),
    ), raising=False)


@pytest.mark.asyncio
async def test_normal_worker_returns_only_finished_redacted_zip(tmp_path):
    assert owner.SLOT.acquire(blocking=False)
    bundle = await owner.build_isolated(_arguments(tmp_path))
    try:
        with zipfile.ZipFile(bundle.path) as archive:
            all_bytes = b''.join(archive.read(name) for name in archive.namelist())
        assert b'private-value-42' not in all_bytes
        assert b'[REDACTED]' in all_bytes
        assert owner.SLOT.acquire(blocking=False)
        owner.SLOT.release()
    finally:
        import shutil
        shutil.rmtree(bundle.path.parent)


@pytest.mark.parametrize('windows_kill_branch', [False, True])
@pytest.mark.asyncio
async def test_explicit_disconnect_reaps_the_original_process_and_partial_zip(
    cpu_worker, monkeypatch, windows_kill_branch,
):
    # Exercise the real shared Group Windows branch with host children and a
    # Win32 syscall adapter; this is not native Windows runtime evidence.
    _shared_windows_branch(monkeypatch, windows_kill_branch)
    processes, calls, started = cpu_worker
    assert owner.SLOT.acquire(blocking=False)
    stop = asyncio.Event()

    async def disconnected():
        return stop.is_set()

    task = asyncio.create_task(owner.build_isolated(
        {'secrets': ['private-value-42']}, is_disconnected=disconnected,
    ))
    directory = await started()
    stop.set()
    with pytest.raises(owner.DiagnosticsUnavailable, match='diagnostics_client_disconnected'):
        await task
    assert processes[0].poll() is not None and not directory.exists()
    assert 'private-value-42' not in str(calls[0][0])
    assert 'private-value-42' not in str(calls[0][1].get('env'))
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.parametrize('windows_kill_branch', [False, True])
@pytest.mark.asyncio
async def test_cancel_settles_exact_process_before_releasing_capacity(
    cpu_worker, monkeypatch, windows_kill_branch,
):
    _shared_windows_branch(monkeypatch, windows_kill_branch)
    processes, _, started = cpu_worker
    assert owner.SLOT.acquire(blocking=False)
    task = asyncio.create_task(owner.build_isolated({}))
    directory = await started()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].poll() is not None and not directory.exists()
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_unconfirmed_cleanup_keeps_slot_and_partial_until_actual_settlement(cpu_worker, monkeypatch):
    processes, _, started = cpu_worker
    original = owner._settle
    permit_cleanup = asyncio.Event()

    async def uncertain(process, communication):
        return await original(process, communication) if permit_cleanup.is_set() else False

    monkeypatch.setattr(owner, '_settle', uncertain)
    assert owner.SLOT.acquire(blocking=False)
    task = asyncio.create_task(owner.build_isolated({}))
    directory = await started()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].poll() is None and directory.exists()
    assert not owner.SLOT.acquire(blocking=False)
    assert owner._CLEANUPS
    permit_cleanup.set()
    for _ in range(200):
        if not owner._CLEANUPS:
            break
        await asyncio.sleep(.01)
    assert not owner._CLEANUPS and processes[0].poll() is not None
    assert not directory.exists() and owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_cancel_after_completed_redaction_before_bundle_handoff_deletes_zip(tmp_path, monkeypatch):
    original = owner._settle
    cleanup_entered, allow_cleanup = asyncio.Event(), asyncio.Event()
    seen = []

    async def delayed(process, communication):
        seen.append(process)
        cleanup_entered.set()
        await allow_cleanup.wait()
        return await original(process, communication)

    monkeypatch.setattr(owner, '_settle', delayed)
    # Observe only this call's freshly created private directory.
    original_mkdtemp = owner.tempfile.mkdtemp
    directories = []

    def mkdtemp(**kwargs):
        directory = Path(original_mkdtemp(**kwargs))
        directories.append(directory)
        return str(directory)

    monkeypatch.setattr(owner.tempfile, 'mkdtemp', mkdtemp)
    assert owner.SLOT.acquire(blocking=False)
    task = asyncio.create_task(owner.build_isolated(_arguments(tmp_path)))
    await asyncio.wait_for(cleanup_entered.wait(), 10)
    assert (directories[0] / 'complete.json').is_file()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    allow_cleanup.set()
    for _ in range(200):
        if not owner._CLEANUPS:
            break
        await asyncio.sleep(.01)
    assert not directories[0].exists() and not owner._CLEANUPS
    assert all(process.poll() is not None for process in seen)
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()


@pytest.mark.asyncio
async def test_disconnected_download_also_deletes_private_directory(tmp_path):
    from app.api.v1.sessions import _DiagnosticsFileResponse
    directory = tmp_path / 'private-owner'
    directory.mkdir()
    path = directory / 'bundle.zip'
    path.write_bytes(b'finished-redacted-qa')

    async def send(message):
        raise ConnectionError('synthetic disconnected transport')

    response = _DiagnosticsFileResponse(path, filename='bundle.zip')
    with pytest.raises(ConnectionError):
        await response({'type': 'http', 'method': 'GET', 'headers': [], 'extensions': {}}, None, send)
    assert not directory.exists()


@pytest.mark.asyncio
async def test_private_directory_cleanup_failure_keeps_its_original_slot(cpu_worker, monkeypatch):
    processes, _, started = cpu_worker
    remove = owner.shutil.rmtree
    permit_delete = asyncio.Event()

    def temporarily_unavailable(directory, **kwargs):
        if permit_delete.is_set():
            remove(directory, **kwargs)

    monkeypatch.setattr(owner.shutil, 'rmtree', temporarily_unavailable)
    assert owner.SLOT.acquire(blocking=False)
    task = asyncio.create_task(owner.build_isolated({}))
    directory = await started()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].poll() is not None and directory.exists()
    assert not owner.SLOT.acquire(blocking=False) and owner._CLEANUPS
    permit_delete.set()
    for _ in range(200):
        if not owner._CLEANUPS:
            break
        await asyncio.sleep(.01)
    assert not directory.exists() and owner._ACTIVE is None
    assert owner.SLOT.acquire(blocking=False)
    owner.SLOT.release()
