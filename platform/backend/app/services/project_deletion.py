"""Project deletion: persist intent, stop writers, remove owned data, then identity."""

from __future__ import annotations

import asyncio
import json
import shutil
import stat
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
from weakref import WeakValueDictionary

from sqlalchemy import delete, or_, select, tuple_, update

from app.config import data_root, the_projects_home
from app.database import Base
from app.models.execution import SessionProjection
from app.models.project import Project
from app.services.say import SaidToAPerson

_locks = WeakValueDictionary()


class OpenProjectJobs(SaidToAPerson):
    """A worker exit is insufficient evidence that its external jobs settled."""


class ProtectedProjectFilesError(SaidToAPerson, ValueError):
    """No cleanup has begun. A path or file is not proven to belong to this project."""


def _owned_roots(repository, project_id: str) -> tuple[Path, Path]:
    from app.services.project_locations import ProjectLocationError
    from app.services.project_repository import ProjectRepositoryError

    try:
        root = repository.project_path(project_id)
        custom = repository.locations.custom_root(project_id)
        if root.exists():
            repository._require_current_schema(root, project_id=project_id)
            catalogue = repository.workspace_catalogue(project_id)
            catalogue._checked(catalogue.read())
        if custom and (not root.exists() or not repository.locations.created_here(project_id)):
            raise ValueError("The address alone does not prove ownership of an external folder")
        worktrees = repository.owned_worktrees(project_id)
        if worktrees != repository._project_worktrees(project_id):
            raise ValueError("A junction is not a recursive deletion grant")
        home = the_projects_home() / project_id
        if home.resolve() != home:
            raise ValueError("Redirected project state")
        protected = {Path.home().resolve(), Path(root.anchor), repository.repository_root,
                     repository.worktree_root, the_projects_home()}
        other_roots = [path for key, path in repository.locations.custom_roots().items()
                       if key != project_id]
        for target in (root, worktrees, home):
            if any(path.is_relative_to(target) for path in protected):
                raise ValueError("Project root contains shared storage")
            if any(target.is_relative_to(path) or path.is_relative_to(target)
                   for path in other_roots):
                raise ValueError("Overlapping project roots")
        if custom:
            _check_personal_files(repository, root, root)
            # An explicit research branch has a separate Git index. The primary
            # project ignores its entire worktree, including uncommitted files.
            for field in repository._git(root, "worktree", "list", "--porcelain", "-z").split("\0"):
                if not field.startswith("worktree "):
                    continue
                checkout = Path(field.removeprefix("worktree "))
                if checkout == root or not checkout.is_relative_to(root):
                    continue
                if not checkout.is_relative_to(worktrees) or checkout.resolve() != checkout:
                    raise ValueError("Unverified nested checkout")
                _check_personal_files(repository, checkout, root)
        return root, worktrees
    except ProtectedProjectFilesError:
        raise
    except (OSError, ValueError, ProjectRepositoryError, ProjectLocationError) as exc:
        raise ProtectedProjectFilesError(
            "无法确认文件夹归此项目所有，文件已保留。请检查原项目目录和工作区记录。",
            en="Folder ownership could not be verified. Files were retained. Check the original "
               "project folder and workspace records.",
            evidence=f" ({exc})",
        ) from exc


def _check_personal_files(repository, root: Path, project_root: Path) -> None:
    # .gitignore is not an ownership manifest. Include ignored data and check
    # uncommitted changes before touching any directory or conversation.
    managed = {".research/workspace.json", ".research/runtime/", ".research/locks/",
               ".research/worktrees/"}
    untracked = repository._git(root, "ls-files", "--others", "--directory", "-z")
    extras = {path for path in untracked.split("\0") if path and path not in managed}
    dirty = repository._git(root, "diff", "--name-only", "HEAD", "--")
    if not dirty and extras and all(path.startswith("sources/") for path in extras):
        from app.services.harness_contract import materials_module

        # A materialized original is ignored by Git. Only exempt the exact
        # bytes attested by a committed receipt and this project's own pool.
        materials = materials_module()
        pool = project_root / ".git" / materials.POOL_DIRNAME
        tracked = repository._git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--",
                                  materials.MATERIALS_RELATIVE)
        receipts = set(tracked.split("\0"))
        try:
            for ref in materials.inventory(root):
                if ref.path in extras and ref.ref_path in receipts:
                    materials.verified_upload(root, pool, ref)
                    extras.remove(ref.path)
        except (TypeError, ValueError):
            pass  # Unverified copies remain protected as extra files.
    if extras or dirty:
        raise ProtectedProjectFilesError(
            "自选项目文件夹中含有未纳入项目的文件或未提交的更改，已保留。请先移出这些文件或保存更改，再重试删除。",
            en="The folder contains extra files or uncommitted changes. Files were retained. "
               "Move those files out or save your changes before retrying deletion.",
            evidence=f" ({min(extras) if extras else root})",
        )


def _remove_tree(path: Path) -> None:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Refusing to recursively delete a symbolic project root: {path}")
    if not path.exists():
        return

    def writable(function, filename, error):
        if not isinstance(error[1], PermissionError):
            raise error[1]
        target = Path(filename)
        if target.is_symlink():
            target.unlink()
        else:
            info = target.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise error[1]
            target.chmod(info.st_mode | stat.S_IWUSR | stat.S_IXUSR)
            function(filename)

    shutil.rmtree(path, onerror=writable)


def project_sessions(project_id: str, session_ids: list[str]) -> list[str]:
    from app.services.project_repository import get_project_repository
    from app.services.spawn_ledger import ledger_dir

    repository = get_project_repository()
    repository._safe_id(project_id, "project id")
    result = set(session_ids)
    root, worktrees = _owned_roots(repository, project_id)
    if (root / ".git").is_dir():
        catalogue = repository.workspace_catalogue(project_id).read()
        result.update(catalogue.get("sessions", {}))
    if worktrees.is_dir():
        result.update(path.name for path in worktrees.iterdir()
                      if path.is_dir() and path.name not in {"runtime", "workspaces"}
                      and "__lane__" not in path.name and not path.is_symlink())
    for entry in ledger_dir().glob("*.json"):
        row = json.loads(entry.read_text(encoding="utf-8"))
        if row.get("project_id") == project_id:
            result.add(row["session_id"])
    return sorted(repository._safe_id(value, "session id") for value in result)


def remove_project_files(project_id: str, session_ids: list[str]) -> None:
    from app.services.harness_contract import worker_addressing
    from app.services.project_repository import get_project_repository
    from app.services.spawn_ledger import ledger_dir

    repository = get_project_repository()
    project_id = repository._safe_id(project_id, "project id")
    with repository._project_lock(project_id):
        root, worktrees = _owned_roots(repository, project_id)
        # Remove worktrees before canonical Git, and preserve the location
        # record until all owned directories have been successfully removed.
        if not worktrees.is_relative_to(root):
            _remove_tree(worktrees)
        _remove_tree(root)
        _remove_tree(the_projects_home() / project_id)
        for session_id in session_ids:
            socket = worker_addressing().control_socket_path(
                data_root("sockets"), project_id, session_id
            )
            socket.unlink(missing_ok=True)
        for entry in ledger_dir().glob("*.json"):
            row = json.loads(entry.read_text(encoding="utf-8"))
            if row.get("project_id") == project_id:
                entry.unlink()
        repository.locations.unregister(project_id)
    # The OS lock is released before its path is unlinked (Windows included).
    (repository.repository_root / ".locks" / f"{project_id}.lock").unlink(missing_ok=True)


async def remove_project_rows(db, project_id: str) -> None:
    """Follow model ownership, including execution tables without a Project FK.

    SQLite installations may have FK enforcement disabled, so a claimed cascade
    is insufficient. Derive dependent rows from declared relationships instead
    of maintaining a second hand-written list of every project-owned table.
    """
    tables = list(Base.metadata.sorted_tables)
    scopes = {Project.__table__: Project.__table__.c.id == project_id}
    for table in tables:
        if "project_id" in table.c:
            scopes[table] = table.c.project_id == project_id

    def reference(constraint):
        parent = next(iter(constraint.elements)).column.table
        if parent not in scopes:
            return None
        columns = [element.parent for element in constraint.elements]
        target = select(*(element.column for element in constraint.elements)).where(scopes[parent])
        return (columns[0] if len(columns) == 1 else tuple_(*columns)).in_(target)

    while True:
        added = False
        for table in tables:
            if table in scopes:
                continue
            # A composite identity is one relationship, never an OR of its
            # individual columns. SET NULL denotes provenance, not ownership.
            links = [
                predicate
                for constraint in table.foreign_key_constraints
                if constraint.ondelete == "CASCADE"
                and (predicate := reference(constraint)) is not None
            ]
            if links:
                scopes[table] = or_(*links)
                added = True
        if not added:
            break
    for table in tables:
        for constraint in table.foreign_key_constraints:
            if (
                constraint.ondelete == "SET NULL"
                and (predicate := reference(constraint)) is not None
            ):
                await db.execute(
                    update(table)
                    .where(predicate)
                    .values({element.parent.name: None for element in constraint.elements})
                )
    for table in reversed(tables):
        if table in scopes and table is not Project.__table__:
            await db.execute(delete(table).where(scopes[table]))
    await db.execute(delete(Project).where(Project.id == project_id))


async def _remove_project_resources(db, project_id: str) -> None:
    from app.services import harness_sessions, local_execution

    sessions = list(
        (
            await db.scalars(
                select(SessionProjection.session_id).where(
                    SessionProjection.project_id == project_id
                )
            )
        ).all()
    )
    sessions = await asyncio.to_thread(project_sessions, project_id, sessions)
    await local_execution.stop_project_executions(project_id)
    await harness_sessions.harness_session_manager.terminate_project(project_id, sessions)
    # Reattachment may have registered a collector while stopping a worker.
    await local_execution.stop_project_executions(project_id)
    for session_id in sessions:
        await asyncio.to_thread(
            harness_sessions.reap_orphaned_session_worker, project_id, session_id
        )
        path = harness_sessions._session_lock_path(project_id, session_id)
        if path and path.is_file():
            row = json.loads(path.read_text(encoding="utf-8"))
            pid = row.get("pid")
            if isinstance(pid, int) and harness_sessions._process_is_a_runtime_worker(pid):
                raise RuntimeError(f"Worker {pid} is still alive; project data was retained")
    from app.services.harness_contract import jobs_module
    from app.services.project_homes import the_job_ledger_of

    jobs = await asyncio.to_thread(
        jobs_module().observe, the_job_ledger_of(project_id), only_open=True
    )
    unresolved = [job for job in jobs if job.scheduler_job_id or job.alive() is not False]
    if unresolved:
        identities = [
            f"{job.job_id} (scheduler={job.scheduler_job_id}, owner={job.by_user_id})"
            for job in unresolved
        ]
        raise OpenProjectJobs(
            "后台作业尚未结清，项目文件和记录已保留。请通过原执行方取消或核对终态后再删除："
            + ", ".join(identities),
            en="Background jobs remain unsettled; project files and records were retained. "
            "Cancel or reconcile them through their execution owner before deleting: "
            + ", ".join(identities),
        )
    await asyncio.to_thread(remove_project_files, project_id, sessions)
    await remove_project_rows(db, project_id)
    await db.commit()


async def delete_owned_project(db, project: Project) -> None:
    project_id = str(project.id)
    lock = _locks.setdefault(project_id, asyncio.Lock())
    async with lock:
        if project.deletion_requested_at is None:
            project.deletion_requested_at = datetime.now(UTC)
            await db.commit()
        try:
            await _remove_project_resources(db, project_id)
        except (OpenProjectJobs, ProtectedProjectFilesError):
            # No files have been removed. Release the deletion fence so the
            # owner can resume/reconcile the original jobs through normal tools.
            project.deletion_requested_at = None
            await db.commit()
            from app.services.harness_sessions import harness_session_manager

            getattr(harness_session_manager, "_retiring_projects", set()).discard(project_id)
            raise


async def find_deletion_residue(db) -> list[dict]:
    """Read-only inventory of platform projects whose identity row is gone."""
    from app.services.project_repository import get_project_repository
    from app.services.spawn_ledger import ledger_dir

    repository = get_project_repository()
    existing = {str(value) for value in (await db.scalars(select(Project.id))).all()}
    candidates = set(repository.locations.custom_roots())
    for root in (repository.repository_root, repository.worktree_root, the_projects_home()):
        if root.is_dir():
            candidates.update(path.name for path in root.iterdir() if path.is_dir())
    for entry in ledger_dir().glob("*.json"):
        row = json.loads(entry.read_text(encoding="utf-8"))
        candidates.add(str(row.get("project_id") or ""))
    for table in Base.metadata.tables.values():
        if "project_id" in table.c:
            candidates.update(
                str(value)
                for value in (await db.scalars(select(table.c.project_id).distinct())).all()
                if value
            )
    result = []
    for value in sorted(candidates):
        try:
            project_id = str(UUID(value))
        except ValueError:
            continue  # CLI projects and shared installation directories are not platform projects.
        if project_id in existing:
            continue
        result.append(
            {
                "project_id": project_id,
                "repository_present": repository.project_path(project_id).exists(),
                "worktrees_present": repository._project_worktrees(project_id).exists(),
            }
        )
    return result


async def delete_residue(db, project_id: str) -> None:
    """Explicit personal-desktop maintenance; active projects are never eligible."""
    project_id = str(UUID(project_id))
    lock = _locks.setdefault(project_id, asyncio.Lock())
    async with lock:
        if await db.get(Project, project_id) is not None:
            raise ValueError("An existing project must be deleted through its own lifecycle")
        if project_id not in {row["project_id"] for row in await find_deletion_residue(db)}:
            return  # Retry after complete cleanup is idempotent.
        await _remove_project_resources(db, project_id)


async def resume_pending_deletions(factory) -> list[str]:
    """Resume only explicit durable deletion requests after a backend restart."""
    import logging

    completed = []
    async with factory() as db:
        ids = list(
            (
                await db.scalars(
                    select(Project.id).where(Project.deletion_requested_at.is_not(None))
                )
            ).all()
        )
    for project_id in ids:
        async with factory() as db:
            project = await db.get(Project, project_id)
            if project is None:
                continue
            try:
                await delete_owned_project(db, project)
                completed.append(str(project_id))
            except Exception:
                await db.rollback()
                logging.getLogger(__name__).exception(
                    "Project deletion remains pending for %s", project_id
                )
    return completed
