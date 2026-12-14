"""Upgrade a real pre-catalogue project, keeping the session rows an old client wrote."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from app.config import settings
from app.main import _refuse_to_serve_where_the_data_is_not as check_startup
from app.models.execution import SessionProjection
from app.services.project_repository import get_project_repository, run_in_repository_thread
from scripts import relocate_project_data


def _old_project(chosen: Path | None):
    repo = get_project_repository()
    repo.initialize_project(
        project_id="p", name="Research", description=None, research_domain=None, owner_id="owner",
        root_folder=str(chosen) if chosen else None,
    )
    worktrees = repo._project_worktrees("p")
    worktrees.mkdir(parents=True, exist_ok=True)
    paths = {}
    # Directory names need not be session IDs (e.g. Windows short names).
    for sid, name in (("first", "a712"), ("second", "b422")):
        paths[sid] = worktrees / name
        repo._git(repo.project_path("p"), "worktree", "add", "-b", "session/" + sid,
                  str(paths[sid]), "main")
    # One session never ran, the other still has the old cache layout.
    runs = paths["second"] / ".research/cache/runs/r"
    runs.mkdir(parents=True)
    (runs / "conversation.json").write_text("[]")
    return paths


async def _upgrade(db, chosen=None):
    paths = await run_in_repository_thread(_old_project, chosen)
    rows = {}
    for sid, path in paths.items():
        rows[sid] = SessionProjection(
            tenant_id="t", workspace_id="w", project_id="p", session_id=sid, title=sid,
            lifecycle_status="active", git_worktree_path=str(path),
        )
        db.add(rows[sid])
    await db.commit()
    repo = get_project_repository()
    catalogue = repo.workspace_catalogue("p")
    assert not catalogue.path.exists()
    assert await check_startup() == set()
    # Opening a new chat adopts both old worktrees before the next restart.
    await run_in_repository_thread(catalogue.bind, "new")
    assert all(catalogue.workspace(sid)["id"] == "primary" for sid in rows)
    return paths, rows, catalogue


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True], ids=["managed", "chosen"])
async def test_restart_after_adoption_keeps_history_and_runtime(db_session, tmp_path, custom):
    chosen = tmp_path / "chosen" if custom else None
    paths, rows, catalogue = await _upgrade(db_session, chosen)
    original = catalogue.path.read_bytes()
    for _ in range(2):
        assert await check_startup() == set()
        assert catalogue.path.read_bytes() == original
        repo = get_project_repository()
        for sid, row in rows.items():
            await db_session.refresh(row)
            assert row.git_worktree_path == str(paths[sid])
            assert repo.session_path("p", sid) == repo.project_path("p")
        assert repo.session_runtime_path("p", "first") == paths["first"] / ".research/runtime/runs"
        runs = repo.session_runtime_path("p", "second")
        assert (runs / "r/conversation.json").read_text() == "[]"
    assert not (paths["first"] / ".research/runtime/runs").exists()


@pytest.mark.asyncio
async def test_restart_checks_session_ownership_separately_from_the_data_root(
    db_session, monkeypatch, tmp_path,
):
    paths, rows, catalogue = await _upgrade(db_session)
    with monkeypatch.context() as m:
        m.setattr(settings, "project_worktree_root", str(tmp_path / "wrong"))
        with pytest.raises(RuntimeError, match="PROJECT_WORKTREE_ROOT"):
            await check_startup()

    rows["first"].git_worktree_path = str(paths["second"])
    await db_session.commit()
    with pytest.raises(RuntimeError, match="first") as exc:
        await check_startup()
    assert "relocate_project_data" not in str(exc.value)
    rows["first"].git_worktree_path = str(paths["first"])
    await db_session.commit()

    original = catalogue.path.read_bytes()
    for field, value in [
        (("project_id",), "elsewhere"),
        (("migration", "sources"), []),
        (("workspaces", "legacy-first", "legacy_snapshot"), "other"),
        (("workspaces", "legacy-first", "branch"), "session/second"),
        (("sessions", "first", "runtime_path"), str(catalogue.runtime_path("second"))),
        (("sessions", "first", "workspace_id"), "legacy-second"),
    ]:
        data = json.loads(original)
        parent = data
        for key in field[:-1]:
            parent = parent[key]
        parent[field[-1]] = value
        catalogue.path.write_text(json.dumps(data))
        with pytest.raises(RuntimeError, match="first"):
            await check_startup()
    catalogue.path.write_bytes(original)
    assert await check_startup() == set()


@pytest.mark.asyncio
async def test_upgrade_rehearsal_rebases_the_recorded_source_not_the_primary(
    db_session, tmp_path, monkeypatch,
):
    paths, rows, _ = await _upgrade(db_session)
    source = Path(settings.platform_data_root)
    target = tmp_path / "restored"
    shutil.copytree(source, target)
    monkeypatch.setattr(settings, "platform_data_root", str(target))
    monkeypatch.setattr(sys, "argv", ["relocate", "--to", str(target), "--apply", "--copied"])
    await relocate_project_data.main()
    for sid, row in rows.items():
        await db_session.refresh(row)
        assert Path(row.git_worktree_path) == target / paths[sid].relative_to(source)
    assert await check_startup() == set()
    repo = get_project_repository()
    assert repo.session_path("p", "second") == repo.project_path("p")
    assert (repo.session_runtime_path("p", "second") / "r/conversation.json").is_file()
