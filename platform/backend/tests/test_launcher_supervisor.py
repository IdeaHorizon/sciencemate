"""Exercise real child exits while the supervisor and detached workers stay up."""
from __future__ import annotations

import os
import signal
import sys
from types import SimpleNamespace

import pytest

from app import launcher, launcher_supervisor

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux launcher uses POSIX signals")


def test_restart_captures_both_streams_and_doctor_retains_the_signal(tmp_path, monkeypatch):
    script = f"""
import os, signal, pathlib
marker = pathlib.Path({str(tmp_path / "marker")!r})
if not marker.exists():
    marker.touch()
    print("before crash", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
import sys
print("recovered", file=sys.stderr)
"""
    logs = tmp_path / "logs"
    logs.mkdir()
    logs.chmod(0o755)
    previous = signal.getsignal(signal.SIGTERM)
    assert launcher_supervisor.supervise(tmp_path, [sys.executable, "-I", "-c", script], delay=0) == 0
    assert signal.getsignal(signal.SIGTERM) == previous
    assert logs.stat().st_mode & 0o077 == 0
    log = logs / "launcher.log"
    assert log.stat().st_mode & 0o077 == 0
    lines = log.read_text()
    assert lines.index("before crash") < lines.index("SIGKILL") < lines.index("recovered")
    monkeypatch.setattr("app.config.the_data_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "find_the_harness", lambda: None)
    assert "SIGKILL" in dict(launcher.describe_environment())["last launcher failure"]


@pytest.mark.parametrize(("reason", "expected", "starts"), [
    ("raise SystemExit(1)", 1, 3),
    ("raise SystemExit(2)", 2, 1),
    ("os.kill(os.getpid(), signal.SIGTERM)", 0, 1),
])
def test_restart_budget_and_intentional_stop(tmp_path, reason, expected, starts):
    script = "import os, signal\nprint('started', flush=True)\n" + reason
    result = launcher_supervisor.supervise(
        tmp_path, [sys.executable, "-I", "-c", script], delay=0, max_restarts=2,
    )
    assert result == expected
    assert (tmp_path / "logs" / "launcher.log").read_text().count("started") == starts
    if expected == 0:
        assert launcher_supervisor.last_failure(tmp_path) is None


def test_supervisor_pins_the_port_without_recursive_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setattr(launcher, "switch_to_the_staged_update", lambda: None)
    monkeypatch.setattr(launcher, "the_source_checkout_in_charge", lambda: None)
    monkeypatch.setattr(launcher, "hand_over_to_the_payload_app", lambda argv: None)
    monkeypatch.setattr(launcher, "prepare_the_environment", lambda: (tmp_path, tmp_path))
    monkeypatch.setattr("app.config.publish_the_data_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "pick_a_free_port", lambda *args, **kwargs: 18231)
    started = []
    monkeypatch.setattr(launcher_supervisor, "supervise", lambda root, args: started.append((root, args)) or 0)
    assert launcher.main(["start", "--supervise", "--no-browser", "--host", "0.0.0.0"]) == 0
    [(root, args)] = started
    assert root == tmp_path
    assert "--supervise" not in args
    assert args[args.index("--port") + 1] == "18231"
    assert args[args.index("--host") + 1] == "0.0.0.0"
    assert "--no-browser" in args and "--exit-with-parent" in args
