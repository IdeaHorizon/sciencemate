"""The rescue path and team aggregator have no dependency on the app server."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
DESKTOP = ROOT / "platform/desktop"
spec = importlib.util.spec_from_file_location("feedback", ROOT / "scripts/support/feedback.py")
feedback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feedback)


def sample(n=2):
    return {
        "schema": "sciencemate.metrics.v1",
        "sample_id": "a" * 32,
        "day": "2026-10-12",
        "os": "Windows",
        "version": "0.5.25",
        "counts": [
            {"stage": "diagnostics", "code": "ok", "count": 8},
            {"stage": "diagnostics", "code": "diagnostics_deadline", "count": n},
        ],
    }


def report():
    return {
        "schema": "sciencemate.feedback.v1",
        "report_id": "b" * 32,
        "created_at": "2026-12-18T02:03:04Z",
        "os": "Windows",
        "version": "0.5.25",
        "stage": "backend",
        "code": "backend_exit",
        "description": "private conversation",
        "target": {"message_id": "private message"},
    }


def test_only_consented_counts_survive_and_retries_do_not_distort_rates(tmp_path):
    db_file = tmp_path / "counts.db"
    with closing(feedback.database(db_file)) as db:
        for value in [
            sample(),
            sample(),
            sample(1),
            report(),
            {**report(), "statistics_consent": "yes"},
        ]:
            feedback.save(db, feedback.parse(json.dumps(value).encode()))
        rows = feedback.summary(db)
        assert len(rows) == 2
        assert rows[0]["attempts"] == 10 and rows[0]["failure_pct"] == 20
        manual = {**report(), "statistics_consent": True}
        for _ in range(2):
            feedback.save(db, feedback.parse(json.dumps(manual).encode()))
        saved = feedback.summary(db)
        assert saved[:2] == rows
        assert saved[2]["events"] == 1 and saved[2]["failure_pct"] is None
        feedback.save(db, feedback.parse(json.dumps({**sample(), "sample_id": "c" * 32}).encode()))
        assert feedback.summary(db)[0]["samples_with_code"] == 2
    assert b"private" not in db_file.read_bytes()


def test_collector_only_accepts_small_valid_counters_never_feedback(tmp_path):
    path = tmp_path / "test.db"
    with TestClient(feedback.receiver(path)) as client:
        url = "/v1/counts"
        cors = client.options(
            url,
            headers={
                "Origin": "http://127.0.0.1:4567",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert cors.headers["access-control-allow-origin"] == "http://127.0.0.1:4567"
        assert client.get(url).status_code == 405
        for doc in [
            report(),
            {**report(), "statistics_consent": True},
            {**sample(), "user": "private"},
            {**sample(), "version": "secret"},
            {**sample(), "counts": [{"code": "private", "stage": "chat", "count": 1}]},
            {**sample(), "counts": [{"code": "ok", "stage": "chat", "count": True}]},
        ]:
            assert client.post(url, json=doc).status_code == 400
        assert (
            client.post(
                url, content=b"[]" * 20000, headers={"Content-Type": "application/json"}
            ).status_code
            == 413
        )
        assert not path.exists()
        for n in [2, 4, 1]:
            assert client.post(url, json=sample(n)).status_code == 204
        with closing(feedback.database(path)) as db:
            assert feedback.summary(db)[0]["attempts"] == 12


def test_installer_fallback_and_offline_page_are_available_without_python():
    page = (DESKTOP / "ScienceMate-Diagnostics.html").read_text()
    assert "connect-src 'none'" in page and "form-action 'none'" in page
    assert "<script src=" not in page and "fetch(" not in page
    assert 'name="shell-event" content=""' in page
    for name in ["mac/Shell.swift", "windows/Shell.cs"]:
        shell = (DESKTOP / name).read_text()
        assert "ScienceMate-Diagnostics.html" in shell and "startup.json" in shell
        assert "send backend.log" not in shell
        for event in ["startup_exit", "startup_timeout", "backend_exit", "webview_failed"]:
            assert event in shell and event in page
    for name in ["windows/Uninstaller.cs", "windows/InstallerStub.cs"]:
        assert "ScienceMate Diagnostics.lnk" in (DESKTOP / name).read_text()
    for system in ["mac", "windows"]:
        assert (
            "ScienceMate-Diagnostics.html"
            in (ROOT / f"scripts/package/build_{system}_app.py").read_text()
        )


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="requires the Mac toolchain"
)
def test_real_shell_recovers_exit_even_when_process_dies_before_handler_is_installed(tmp_path):
    shell = (DESKTOP / "mac/Shell.swift").read_text().split("// MARK: - 应用", 1)[0]
    swift = tmp_path / "main.swift"
    swift.write_text(
        shell
        + """
let backend = try Backend(python: URL(fileURLWithPath: CommandLine.arguments[1]),
                          logDirectory: URL(fileURLWithPath: CommandLine.arguments[2]))
try backend.start()
let result = backend.waitUntilReady(timeout: 5)
if case .failure(.backendExited(let code, let log)) = result {
    print(code, log.utf8.count, log.hasSuffix("last line"))
}
Thread.sleep(forTimeInterval: 0.2)
let signaled = DispatchSemaphore(value: 0)
backend.whenExited { code in print("DELAYED", code); signaled.signal() }
if signaled.wait(timeout: .now() + 2) == .timedOut { exit(2) }
backend.stop()
"""
    )
    probe = tmp_path / "probe"
    subprocess.run(
        ["swiftc", str(swift), "-o", str(probe)], check=True, capture_output=True, timeout=60
    )
    fake = tmp_path / "fake/bin/python3"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\necho 'last line'\nexit 71\n")
    fake.chmod(0o755)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "backend.log").write_bytes(b"x" * 2_000_000)
    result = subprocess.run(
        [str(probe), str(fake), str(logs)],
        timeout=12,
        capture_output=True,
        text=True,
        env={**os.environ, "HARNESS_FRAMEWORK_HOME": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr
    assert "71 32767 true" in result.stdout and result.stdout.count("DELAYED 71") == 1
