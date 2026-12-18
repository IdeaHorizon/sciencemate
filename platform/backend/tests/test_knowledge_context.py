"""Verify the DB session, catalogue, bridge and review capability together."""

from pathlib import Path

import pytest
from fastapi import HTTPException

from app.models.execution import SessionProjection
from app.models.project import Project, ProjectMembership, ProjectMembershipRole
from app.models.user import User
from app.services import harness_kb
from app.services.knowledge_context import resolve_context
from app.services.project_repository import get_project_repository, run_in_repository_thread


async def test_bindings_survive_workspace_activation_and_refuse_mismatch(db_session, monkeypatch):
    db = db_session
    actor = User(email="x@x.org", display_name="X", hashed_password="x")
    db.add(actor)
    await db.flush()
    project = Project(name="Project", owner_id=actor.id)
    db.add(project)
    await db.flush()
    pid = project.id
    repo = get_project_repository()
    await run_in_repository_thread(
        repo.initialize_project,
        project_id=pid,
        name="Test",
        description=None,
        research_domain=None,
        owner_id=actor.id,
    )
    catalogue = repo.workspace_catalogue(pid)
    await run_in_repository_thread(catalogue.bind, "a")
    other = await run_in_repository_thread(catalogue.create, source_id="primary", title="Other")
    await run_in_repository_thread(catalogue.bind, "b", other["id"])
    await run_in_repository_thread(catalogue.activate, other["id"])
    sessions = {}
    for sid in ("a", "b", "unbound"):
        sessions[sid] = SessionProjection(
            project_id=pid, session_id=sid, tenant_id="local", workspace_id="local"
        )
        db.add(sessions[sid])
    await db.flush()
    first = await resolve_context(db, actor, pid, "a")
    assert first.workspace_id == "primary"
    assert first.workspace_dir == repo.project_path(pid).resolve()
    assert (await resolve_context(db, actor, pid)).workspace_id == other["id"]
    assert (await resolve_context(db, actor, pid, "b")).workspace_dir == Path(
        other["path"]
    ).resolve()
    for sid, wid in [("a", other["id"]), ("unbound", None), ("b", "bad")]:
        with pytest.raises(HTTPException) as caught:
            await resolve_context(db, actor, pid, sid, wid)
        assert caught.value.status_code == 409

    seen = []

    async def ask(request, **_):
        seen.append(request)
        return {"records": []}

    monkeypatch.setattr(harness_kb, "_ask", ask)
    await harness_kb.query(actor, pid, "memory", context=first)
    review = await resolve_context(db, actor, pid, "a", capability="review_decision")
    await harness_kb.resolve_proposal(
        actor, pid, "prop", decision="rejected", reasoning="insufficient", context=review
    )
    assert len(seen) == 2
    for request in seen:
        assert request["workspace_dir"] == str(first.workspace_dir)
        assert request["actor_id"] == actor.id
        assert request["session_id"] == "a"
        assert request["tenant_id"] == "local"
    sessions["a"].lifecycle_status = "archived"
    await db.flush()
    assert (await resolve_context(db, actor, pid, "a")).workspace_id == "primary"
    with pytest.raises(HTTPException) as caught:
        await resolve_context(db, actor, pid, "a", capability="review_decision")
    assert caught.value.status_code == 403


async def test_view_only_cannot_review(db_session):
    db = db_session
    actor = User(email="x@x.org", display_name="X", hashed_password="x")
    owner = User(email="lead@x.org", display_name="Y", hashed_password="x")
    db.add_all([actor, owner])
    await db.flush()
    project = Project(name="Project", owner_id=owner.id)
    db.add(project)
    await db.flush()
    db.add(
        ProjectMembership(
            project_id=project.id, user_id=actor.id, role=ProjectMembershipRole.VIEWER.value
        )
    )
    await db.flush()
    assert (await resolve_context(db, actor, project.id)).workspace_dir is None
    with pytest.raises(HTTPException) as caught:
        await resolve_context(db, actor, project.id, capability="review_decision")
    assert caught.value.status_code == 403
