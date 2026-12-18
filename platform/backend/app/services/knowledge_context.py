"""Bind each knowledge request to one authorized project and one real workspace."""

import json
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.user import User
from app.services.project_repository import (
    ProjectRepositoryError,
    get_project_repository,
    run_in_repository_thread,
)
from app.services.research_workspaces import PRIMARY, WORKSPACE_FILE
from app.services.sessions import get_session, require_capability
from app.services.user_interface import language_for, say


@dataclass(frozen=True)
class KnowledgeContext:
    project_id: str
    session_id: str | None
    workspace_id: str | None
    workspace_dir: Path | None
    actor_id: str
    tenant_id: str
    capability: str
    session_archived: bool = False

    def bridge_fields(self) -> dict:
        return {
            "project_id": self.project_id,
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "workspace_dir": str(self.workspace_dir) if self.workspace_dir else None,
            "actor_id": self.actor_id,
            "tenant_id": self.tenant_id,
        }


def locate_workspace(
    project_id: str, session_id: str | None = None, workspace_id: str | None = None
) -> tuple[str | None, Path | None]:
    """A missing explicit binding must never silently select the active workspace."""
    repo = get_project_repository()
    root = repo.project_path(project_id)
    if (root / ".git").is_dir():
        catalogue = repo.workspace_catalogue(project_id)
        data = catalogue.read()
        if data:
            if data.get("project_id") != project_id:
                raise ValueError("Invalid workspace catalogue")
            if session_id is not None:
                bound = data["sessions"][session_id]["workspace_id"]
                if workspace_id is not None and workspace_id != bound:
                    raise ValueError("Workspace does not match session")
                workspace_id = bound
            key = data["active"] if workspace_id is None else workspace_id
            selected = data["workspaces"][key]
            if selected.get("id") != key or selected.get("unavailable"):
                raise ValueError("Unavailable workspace")
            path = Path(selected["path"]).resolve(strict=True)
            if key == PRIMARY and path != root.resolve():
                raise ValueError("Inconsistent primary workspace")
            if key != PRIMARY and not path.is_relative_to(Path(data["worktree_root"]).resolve()):
                raise ValueError("Unexpected workspace location")
            descriptor = json.loads((path / WORKSPACE_FILE).read_text(encoding="utf-8"))
            if (
                not isinstance(descriptor, dict)
                or descriptor.get("project_id") != project_id
                or descriptor.get("workspace_id") != key
            ):
                raise ValueError("Workspace descriptor mismatch")
            return key, path
        if session_id is not None:
            legacy = catalogue.workspace(session_id)
            if (
                legacy["id"] != f"legacy-{session_id}"
                or workspace_id is not None
                and workspace_id != legacy["id"]
            ):
                raise ValueError("Session is not attached")
            return legacy["id"], Path(legacy["path"]).resolve(strict=True)
    if workspace_id is not None or (root / WORKSPACE_FILE).exists():
        raise ValueError("Workspace catalogue required")
    if session_id is not None:
        # Old non-Git installations have real per-session directories.
        legacy_path = repo.session_path(project_id, session_id)
        if not legacy_path.is_dir() or legacy_path.resolve() == root.resolve():
            raise ValueError("Session directory unavailable")
        return f"legacy-{session_id}", legacy_path.resolve()
    return None, root.resolve() if root.is_dir() else None


async def resolve_context(
    db: AsyncSession,
    user: User,
    project_id: str,
    session_id: str | None = None,
    workspace_id: str | None = None,
    *,
    capability: str = "view_session",
) -> KnowledgeContext:
    tenant_id = settings.runtime_tenant_id
    archived = False
    if session_id is not None:
        project, session = await get_session(db, user, project_id, session_id)
        tenant_id = session.tenant_id
        archived = session.archived_at is not None or session.lifecycle_status == "archived"
        if capability != "view_session" and archived:
            raise HTTPException(
                403,
                say(
                    {"zh": "已归档的会话只读。", "en": "Archived sessions are read-only."},
                    language_for(user),
                ),
            )
    if capability != "view_session" or session_id is None:
        project = await require_capability(db, user, project_id, capability)
    try:
        key, path = await run_in_repository_thread(
            locate_workspace, project.id, session_id, workspace_id
        )
    except (ValueError, OSError, LookupError, TypeError, ProjectRepositoryError) as exc:
        raise HTTPException(
            409,
            say(
                {
                    "zh": "找不到匹配的研究工作区。请核对项目、会话与工作区。",
                    "en": (
                        "No matching research workspace. Check the project, session and workspace."
                    ),
                },
                language_for(user),
            ),
        ) from exc
    return KnowledgeContext(
        project.id, session_id, key, path, user.id, tenant_id, capability, archived
    )


async def read_context(
    project_id: str,
    session_id: str | None = None,
    workspace_id: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeContext:
    return await resolve_context(db, user, project_id, session_id, workspace_id)


async def review_context(
    project_id: str,
    session_id: str | None = None,
    workspace_id: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeContext:
    return await resolve_context(
        db, user, project_id, session_id, workspace_id, capability="review_decision"
    )


async def optional_read_context(
    project_id: str | None = None,
    session_id: str | None = None,
    workspace_id: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeContext | None:
    """An older desktop may ask before selecting a project. This view is empty."""
    if project_id is None and session_id is None and workspace_id is None:
        return None
    if not project_id or not project_id.strip():
        raise HTTPException(422, "A project is required for a session or workspace")
    return await resolve_context(db, user, project_id, session_id, workspace_id)
