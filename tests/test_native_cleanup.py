"""The supervisor's cleanup command is a separate, non-interactive child."""

import subprocess

import pytest

from core.isolation import _native_job
from shared.lib.json_file import read_object, write_object


@pytest.mark.parametrize("exit_code", [0, 17])
@pytest.mark.parametrize(("helper", "expected"), [
    (0, {"status": "exited", "exit_code": 0}),
    (232, {"status": "exited", "exit_code": 232}),
    (OSError(2, "private"), {"status": "start_failed", "error_code": 2}),
    (subprocess.TimeoutExpired("private", 30), {"status": "timeout"}),
])
def test_cleanup_has_no_console_and_retains_payload_status(
    tmp_path, monkeypatch, exit_code, helper, expected,
):
    from unittest.mock import Mock

    control = _native_job.process_control
    group = Mock()
    monkeypatch.setattr(control, "current_group_identity", lambda: "test")
    monkeypatch.setattr(control.Group, "from_identity", lambda _: group)
    monkeypatch.setattr(control, "background_spawn_kwargs", lambda: {"creationflags": 0x08000000})
    process = Mock(pid=134)
    process.wait.return_value = exit_code
    launch = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", launch)

    def run(argv, **options):
        assert argv == ["wsl.exe", "private"]
        assert options == dict(creationflags=0x08000000, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=30, check=False)
        if isinstance(helper, Exception):
            raise helper
        return subprocess.CompletedProcess(argv, helper)

    monkeypatch.setattr(subprocess, "run", run)
    write_object(tmp_path / "record.json", {"runtime_id": "one"})
    write_object(tmp_path / "launch.json", {
        "argv": ["payload"], "cwd": str(tmp_path), "env": {},
        "stdout_path": str(tmp_path / "out"), "stderr_path": str(tmp_path / "err"),
        "cleanup_argv": ["wsl.exe", "private"],
    })
    assert _native_job._run(tmp_path) == exit_code
    assert launch.call_args.kwargs["creationflags"] == 0x08000000
    record = read_object(tmp_path / "record.json")
    assert record["exit_code"] == exit_code and record["status"] == "exited"
    assert record["cleanup"] == expected
    assert "private" not in str(record)
    group.terminate.assert_called_once()
