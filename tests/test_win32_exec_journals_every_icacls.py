"""Windows integrity writes, including failed updates, remain attributable."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.isolation import _win32_exec as launcher


def _access(monkeypatch, *labels):
    k, a = Mock(), Mock()
    k.CreateFileW.return_value = 42
    access = launcher._Integrity(k, a)
    monkeypatch.setattr(access, "read", Mock(side_effect=labels))
    monkeypatch.setattr(access, "descriptor", lambda level, directory: (level, directory))
    return access


@pytest.fixture
def journal(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "permissions.jsonl"
    monkeypatch.setattr(launcher, "_JOURNAL", str(path))
    monkeypatch.setenv("HARNESS_SPAWN_TOKEN", "deadbeefcafe")
    monkeypatch.setenv("HARNESS_RUN_ID", "run_journal_1")
    return path


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_every_label_change_is_journaled_with_before_and_after(journal, tmp_path, monkeypatch):
    access = _access(monkeypatch, (8192, 0), (4096, 3), (4096, 19), (8192, 3))
    target = tmp_path / "worktree"
    git = target / ".git"
    git.mkdir(parents=True)
    access.enforce(str(target), True, "rw")
    access.enforce(str(git), True, "ro")
    records = _lines(journal)
    assert [r["level"] for r in records] == ["L", "M"]
    first = records[0]
    assert first["path"] == str(target) and first["op"] == "setintegritylevel"
    assert "8192" in first["before"] and "4096" in first["after"]
    assert first["returncode"] == 0 and first["spawn_token"] == "deadbeef" and first["run_id"] == "run_journal_1"
    assert first["at"] and first["pid"]
    assert access.read.call_count == 4
    assert [call.args for call in access.a.SetFileSecurityW.call_args_list] == [
        (str(target), 0x10, (4096, True)), (str(git), 0x10, (8192, True))]


def test_a_refused_label_is_still_journaled_with_its_error(journal, tmp_path, monkeypatch):
    access = _access(monkeypatch, (4096, 3))
    access.a.SetFileSecurityW.side_effect = PermissionError("Access is denied")
    with pytest.raises(PermissionError):
        access.enforce(str(tmp_path), True, "ro")
    [record] = _lines(journal)
    assert record["returncode"] != 0 and "Access is denied" in record["stderr"]
    access.k.CloseHandle.assert_called_once_with(42)


def test_without_a_journal_readback_is_still_required(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_JOURNAL", None)
    access = _access(monkeypatch, (4096, 3), (4096, 3))
    with pytest.raises(OSError, match="readback"):
        access.enforce(str(tmp_path), True, "ro")
    assert not list(tmp_path.rglob("*.jsonl"))


def test_matching_descriptors_are_not_rewritten_or_journaled(journal, tmp_path, monkeypatch):
    access = _access(monkeypatch, (4096, 19), (8192, 0), (12288, 3))
    access.enforce(str(tmp_path), True, "rw")
    access.enforce(str(tmp_path), True, "ro")
    access.enforce(str(tmp_path), True, "ro")
    access.a.SetFileSecurityW.assert_not_called()
    assert not journal.exists()


def test_run_takes_the_journal_from_the_spec(monkeypatch, tmp_path):
    """`run()` 的环境是裁过的，账本位置只能走 spec。这里只验第一行：读 spec、设全局，再碰 Win32 之前就停。"""
    seen = {}

    def stop_here():
        seen["journal"] = launcher._JOURNAL
        raise RuntimeError("stop")

    monkeypatch.setattr(launcher, "_win32", stop_here)
    with pytest.raises(RuntimeError, match="stop"):
        launcher.run({"journal": str(tmp_path / "j.jsonl"), "writable": []}, ["cmd"])
    assert seen["journal"] == str(tmp_path / "j.jsonl")
    with pytest.raises(RuntimeError, match="stop"):
        launcher.run({"writable": []}, ["cmd"])
    assert seen["journal"] is None


def test_the_win32_backend_puts_the_journal_into_the_spec(monkeypatch, tmp_path):
    from core.isolation import win32 as backend

    monkeypatch.setenv("HARNESS_PERMISSIONS_JOURNAL", str(tmp_path / "logs" / "permissions.jsonl"))
    source = Path(backend.__file__).read_text(encoding="utf-8")
    assert '"journal": os.environ.get("HARNESS_PERMISSIONS_JOURNAL")' in source
