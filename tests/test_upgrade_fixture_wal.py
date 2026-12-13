"""Upgrade checks must exercise old data, including an uncheckpointed previous run."""
import sqlite3
from contextlib import closing

from scripts.acceptance.upgrade_rehearsal import capture


def test_capture_includes_committed_wal_rows_without_touching_source(tmp_path):
    old = tmp_path / "prior #1"
    old.mkdir()
    original = old / "db.sqlite"
    new = tmp_path / "snapshot #1"
    with closing(sqlite3.connect(original)) as db:
        db.execute("pragma journal_mode=wal")
        db.execute("pragma wal_autocheckpoint=0")
        db.execute("create table runs (id, session_id, project_id, status, api_token text)")
        db.commit()
        db.execute("pragma wal_checkpoint(truncate)")
        db.execute("insert into runs values ('one','s','p','completed','placeholder')")
        db.commit()
        source_bytes = original.read_bytes()
        manifest = capture(old, new, version="previous")
        assert [row["id"] for row in manifest["runs"]] == ["one"]
        assert db.execute("select api_token from runs").fetchone()[0] == "placeholder"
        assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
        assert original.read_bytes() == source_bytes
        with closing(sqlite3.connect(new / "db.sqlite")) as snapshot:
            assert snapshot.execute("select api_token from runs").fetchone()[0] is None
    assert not (new / "db.sqlite-wal").exists()


def test_windows_restore_uses_the_installed_project_locks(tmp_path, monkeypatch):
    import os

    import pytest

    from scripts.package import build_windows_app as package

    install = tmp_path / "Test Install"
    python = install / "Resources" / "python"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HARNESS_ROOT", "other-checkout")

    def intercept(cmd, *, env, **kwargs):
        assert cmd[2] == "restore"
        assert cmd[cmd.index("--python") + 1] == str(python / "python.exe")
        assert env["HARNESS_ROOT"] == str(python / "Lib" / "site-packages" / "app" / "harness")
        raise StopIteration

    monkeypatch.setattr(package.subprocess, "run", intercept)
    with pytest.raises(StopIteration):
        package.prove_an_upgrade_from_the_previous_release_works(
            install, install / "app.exe", tmp_path / "setup.exe", tmp_path / "fixture"
        )
    assert os.environ["HARNESS_ROOT"] == "other-checkout"
