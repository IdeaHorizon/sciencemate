"""Read models shared by sidebar branches. Never include messages or file data."""

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.database import get_db
from app.models.execution import Run, SessionProjection
from app.models.project import Project
from app.models.user import User
from app.policies import can_access_project, visible_project_ids
from app.schemas.session import ApiModel, SessionNavigationListOut
from app.services.sessions import _PAUSE_CLOSING_STATUSES, session_navigation

router = APIRouter()


class SidebarSelection(ApiModel):
    project_ids: list[str] = Field(min_length=1, max_length=500)


class SessionTitle(ApiModel):
    project_id: str
    title: str


async def _projects(db: AsyncSession, user: User, selection: SidebarSelection):
    # Use the same visibility boundary as the project picker. A title is private
    # even if the client already knows the project identifier.
    allowed = await visible_project_ids(db, user)
    projects = await db.scalars(select(Project).where(
        Project.id.in_(selection.project_ids), Project.id.in_(allowed),
    ))
    return {
        str(project.id): project for project in projects
        if project.owner_id == user.id or await can_access_project(db, user, project)
    }


@router.post("/sidebar/titles", response_model=list[SessionTitle])
async def session_titles(
    selection: SidebarSelection,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """A narrow title index for local substring matching, including archived sessions."""
    projects = await _projects(db, user, selection)
    rows = await db.execute(select(SessionProjection.project_id, SessionProjection.title).where(
        SessionProjection.project_id.in_(projects.keys())
    ))
    return [{"projectId": pid, "title": title} for pid, title in rows]


@router.post("/sidebar/pending", response_model=SessionNavigationListOut)
async def pending_reviews(
    selection: SidebarSelection,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    projects = await _projects(db, user, selection)
    # A live owner can hold a pause even if the waiting projection didn't commit.
    # Only rule out sessions with no possible owner. Let the normal navigation
    # projection decide which offer is current and whether this user can act.
    possible_owner = select(Run.id).where(
        Run.session_id == SessionProjection.session_id,
        Run.project_id == SessionProjection.project_id,
        Run.parent_run_id.is_(None),
        Run.status.not_in(_PAUSE_CLOSING_STATUSES),
    ).exists()
    rows = await db.scalars(select(SessionProjection).where(
        SessionProjection.project_id.in_(projects.keys()),
        SessionProjection.lifecycle_status != "archived",
        possible_owner,
    ).order_by(SessionProjection.updated_at.desc()))
    grouped: dict[str, list[SessionProjection]] = {}
    for row in rows:
        grouped.setdefault(row.project_id, []).append(row)
    items = []
    for pid, sessions in grouped.items():
        navigation = await session_navigation(db, user=user, project=projects[pid], sessions=sessions)
        items.extend(item for item in navigation if item["executionView"]["answer"]["via"] == "pause")
    return {"items": items}
