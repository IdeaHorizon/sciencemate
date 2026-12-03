"""Download progress comes from bytes received; success requires complete staging."""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import update
from app.services import self_update as su
from tests.test_self_update import _manifest, _stream_of, _tar
from tests.test_the_update_carries_the_shell import _extras_blob, _extras_doc


def test_progress_totals_include_both_archives_and_do_not_reset(tmp_path):
    blob = _tar("1.0.0")
    extra = _extras_blob({"shell/windows/ScienceMate.exe": b"MZ-shell"})
    manifest = json.loads(_manifest("1.0.0", blob, extras=_extras_doc(extra)))
    events = []

    def stream(url, sink):
        _stream_of(blob if url == "payload" else extra)(url, sink)

    su.download_and_stage(tmp_path, manifest, "payload", stream, extras_url="extras", on_progress=events.append)
    downloads = [event for event in events if event["stage"] == "downloading"]
    assert all(event["total_bytes"] == len(blob) + len(extra) for event in events)
    amounts = [event["downloaded_bytes"] for event in downloads]
    assert amounts == sorted(amounts)
    assert amounts[0] == 0 and amounts[-1] == len(blob) + len(extra)
    assert len(blob) in amounts
    assert all(event["bytes_per_second"] >= 0 for event in downloads)
    assert {event["stage"] for event in events} >= {"extracting", "verifying", "staging"}
    assert su.staged_version(tmp_path) == "1.0.0"


def setup_install(monkeypatch, tmp_path, stream):
    blob = _tar("1.0.0")
    manifest = json.loads(_manifest("1.0.0", blob))
    status = su.UpdateStatus("0.9.0", "bundled", True, available_version="1.0.0")
    source = SimpleNamespace(archive_url_for=lambda *_: "payload", page_url="http://release")
    monkeypatch.setattr(update, "_check", lambda lang: (status, manifest, source, {}))
    monkeypatch.setattr(update, "the_data_root", lambda: tmp_path)
    monkeypatch.setattr(update.assembly, "profile_name", lambda: "personal")
    monkeypatch.setattr(update.release_feed, "stream", stream)
    return status


def request(streaming=True):
    return Request({"type": "http", "headers": [(b"accept", b"text/event-stream" if streaming else b"application/json")]})


@pytest.mark.asyncio
async def test_stream_reports_bytes_before_download_finishes_and_rejects_a_second_install(tmp_path, monkeypatch):
    release = threading.Event()
    blob = _tar("1.0.0")

    def paused_stream(_url, sink):
        sink(blob[:10])
        assert release.wait(5), "the test did not release the download"
        sink(blob[10:])

    setup_install(monkeypatch, tmp_path, paused_stream)
    response = await update.install_update(request(), user=None, lang="zh")
    frames = response.body_iterator
    try:
        first = json.loads((await anext(frames)).split("data: ")[1])
        assert first["stage"] == "checking"
        while True:
            event = json.loads((await asyncio.wait_for(anext(frames), 3)).split("data: ")[1])
            if event.get("downloaded_bytes") == 10:
                break
        assert su.staged_version(tmp_path) is None
        with pytest.raises(HTTPException) as denied:
            await update.install_update(request(), user=None, lang="zh")
        assert denied.value.status_code == 409
    finally:
        release.set()
    rest = [json.loads(frame.split("data: ")[1]) async for frame in frames]
    assert rest[-1]["type"] == "done"
    assert rest[-1]["status"]["staged_version"] == "1.0.0"
    assert not update._install_lock.locked()


@pytest.mark.asyncio
async def test_bad_checksum_is_an_error_not_a_restartable_update(tmp_path, monkeypatch):
    blob = _tar("1.0.0")
    setup_install(monkeypatch, tmp_path, _stream_of(blob[:-1] + bytes([blob[-1] ^ 1])))
    response = await update.install_update(request(), user=None, lang="en")
    events = [json.loads(frame.split("data: ")[1]) async for frame in response.body_iterator]
    assert events[-1]["type"] == "error" and "sha256" in events[-1]["message"]
    assert not any(event["type"] == "done" for event in events)
    assert su.staged_version(tmp_path) is None
    assert not update._install_lock.locked()


@pytest.mark.asyncio
async def test_existing_staged_version_does_not_download_again_and_json_clients_work(tmp_path, monkeypatch):
    def unexpected(*_):
        pytest.fail("an already staged update was downloaded again")

    status = setup_install(monkeypatch, tmp_path, unexpected)
    status.staged_version = "1.0.0"
    result = await update.install_update(request(False), user=None, lang="en")
    assert result["staged_version"] == "1.0.0"


def test_developer_source_cannot_report_an_unused_payload_as_a_successful_update(tmp_path, monkeypatch):
    blob = _tar("1.0.0")
    su.download_and_stage(tmp_path, json.loads(_manifest("1.0.0", blob)), "payload", _stream_of(blob),
                          from_version="0.9.0")
    assert su.apply_staged_at_launch(tmp_path) == "1.0.0"
    old = tmp_path / "local-source"
    old.mkdir()
    (old / su.VERSION_MARKER).write_text("0.9.0")

    def unexpected(*_):
        pytest.fail("developer mode should not fetch an update it cannot run")

    status, manifest, _, _ = su.check_for_update(tmp_path, old, "http://feed", unexpected, unexpected,
                                               lang="zh", developer_mode=True)
    assert status.installed_version == "0.9.0"
    assert not status.self_updatable and status.available_version is None and status.just_updated is None
    assert status.error_kind == "developer_mode" and "切回安装版" in status.error
    assert manifest is None
    from app import launcher

    monkeypatch.setattr(launcher, "RUNNING_DECLARED_CHECKOUT", True)
    monkeypatch.setattr(update, "the_data_root", lambda: tmp_path)
    monkeypatch.setattr(update, "_harness_dir", lambda: old)
    assert update._check("zh")[0].error_kind == "developer_mode"
    # The payload really exists; once it runs, its success notice is valid.
    assert su.just_updated(tmp_path)["to"] == "1.0.0"
