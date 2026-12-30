"""Authenticated downloads with progress use the same isolated ZIP owner."""
from __future__ import annotations

import asyncio
import io
import json
import zipfile

import pytest

from app.services import diagnostics_process as owner
from app.services import diagnostics_progress as progress
from app.services.project_repository import get_project_repository
from app.services.sse import BinaryDownload

from .test_local_runtime_api import _headers, _token
from .test_local_runtime_api import runtime_client as runtime_client
from .test_session_diagnostics_bundle import _open_session


@pytest.mark.parametrize("summary", [False, True])
async def test_progress_stream_delivers_one_complete_scoped_zip(
    runtime_client, monkeypatch, tmp_path, summary,
):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)
    root = get_project_repository().session_runtime_path(project, session)
    run = root / "run"
    run.mkdir(parents=True)
    row = b'{"event":"test","password":"private-proof","text":"evidence"}\n'
    (run / "events.jsonl").write_bytes(row * 100)
    scratch = tmp_path / "private"
    scratch.mkdir()
    monkeypatch.setattr(owner.tempfile, "tempdir", str(scratch))
    path = f"/api/v1/projects/{project}/sessions/{session}/diagnostics"
    if summary:
        path += "/summary"
    response = await client.get(path, headers={**_headers(token), "Accept": progress.MEDIA_TYPE})
    assert response.status_code == 200
    assert response.headers["content-type"] == progress.MEDIA_TYPE
    assert response.headers["x-accel-buffering"] == "no"
    assert "no-store" in response.headers["cache-control"]
    payload = response.content
    previous = -1
    while True:
        line, payload = payload.split(b"\n", 1)
        message = json.loads(line)
        if message["type"] == "zip":
            break
        assert set(message) == {"type", "stage", "percent"}
        assert message["stage"] in progress.STAGES
        assert previous <= message["percent"] < 100
        previous = message["percent"]
    assert previous >= 0 and len(payload) == message["size"]
    assert message["filename"].endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["scope"] == ("summary" if summary else "detailed")
        if summary:
            assert not any(name.startswith("runs/") for name in archive.namelist())
        else:
            data = archive.read("runs/run/events.jsonl")
            assert b"private-proof" not in data and data.count(b"evidence") == 100
            assert data.count(b"[REDACTED]") == 100
    assert not list(scratch.iterdir())


async def test_streamed_storage_failure_ends_with_safe_error_and_no_archive(
    runtime_client, monkeypatch,
):
    import errno

    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session = await _open_session(client, token)

    def no_space(**kwargs):
        raise OSError(errno.ENOSPC, "private-proof")

    monkeypatch.setattr(owner.tempfile, "mkdtemp", no_space)
    url = f"/api/v1/projects/{project}/sessions/{session}/diagnostics"
    result = await client.get(url, headers={**_headers(token), "Accept": progress.MEDIA_TYPE})
    assert b"private-proof" not in result.content
    first, last = map(json.loads, result.content.splitlines())
    assert first["type"] == "progress"
    assert last["type"] == "error" and last["status"] == 503
    assert last["detail"]["code"] == "diagnostics_storage_full"
    assert last["detail"]["request_id"] == result.headers["X-Request-ID"]
    assert owner.acquire_slot()
    owner.SLOT.release()


def test_progress_uses_input_bytes_and_only_exports_fixed_fields(tmp_path, monkeypatch):
    tick = 0
    monkeypatch.setattr(progress.time, "monotonic", lambda: tick)
    files = [tmp_path / "large", tmp_path / "small"]
    files[0].write_bytes(b"x" * 300)
    files[1].write_bytes(b"x" * 100)
    monitor = progress.Progress(tmp_path)
    monitor.plan(files, 1000, tmp_path / "none", 100)
    monitor.start_file(0)
    assert progress.read_progress(tmp_path) == ("reading", 0)
    tick += 1
    monitor.redacting(0.5)
    assert progress.read_progress(tmp_path) == ("redacting", 44.55)
    tick += 1
    monitor.start_file(1)
    assert progress.read_progress(tmp_path) == ("reading", 74.25)
    monitor.finalizing()
    assert progress.read_progress(tmp_path) == ("finalizing", 99)
    for raw in ('{"stage":"private","percent":1}', '{"stage":"reading","percent":100}', '{'):
        monitor.path.write_text(raw)
        assert progress.read_progress(tmp_path) is None


async def test_disconnect_after_yield_closes_producer_immediately():
    closed = asyncio.Event()
    disconnected = asyncio.Event()

    async def source():
        try:
            yield b"data"
        finally:
            closed.set()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            disconnected.set()
            await asyncio.Event().wait()

    response = BinaryDownload(source(), media_type=progress.MEDIA_TYPE)
    await asyncio.wait_for(response({"type": "http"}, receive, send), 2)
    assert closed.is_set()
