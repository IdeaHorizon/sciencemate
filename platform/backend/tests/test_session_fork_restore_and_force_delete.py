"""Tests for session fork, archive restore, and explicit force delete endpoints."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.execution import SessionMessage, SessionProjection
from app.models.project import Project
from app.services.sessions import append_session_message
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401

LEAD = "researcher@atrium.local"


async def _as_lead(client) -> dict:
    return _headers(await _token(client, LEAD))


async def _project_id(factory, name: str = "Researcher Project") -> str:
    async with factory() as db:
        project = await db.scalar(select(Project).where(Project.name == name))
        assert project is not None
        return str(project.id)


@pytest.mark.asyncio
async def test_session_fork_copies_messages_and_branches_workspace(runtime_client) -> None:  # noqa: F811
    client, factory = runtime_client
    pid = await _project_id(factory)
    headers = await _as_lead(client)

    created = await client.post(
        f"/api/v1/projects/{pid}/sessions",
        headers=headers,
        json={"title": "Agentic Memory Survey"},
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    # Seed user + assistant conversation messages on the source session
    async with factory() as db:
        await append_session_message(
            db,
            session_id=source_id,
            actor_user_id=None,
            role="user",
            content="Map top Agentic AI directions for NeurIPS 2026.",
        )
        await append_session_message(
            db,
            session_id=source_id,
            actor_user_id=None,
            role="assistant",
            content="Identified 4 promising gaps including memory poisoning defense.",
            offer_id="offer-1",
        )
        await db.commit()

    forked_resp = await client.post(
        f"/api/v1/projects/{pid}/sessions/{source_id}/fork",
        headers=headers,
        json={},
    )
    assert forked_resp.status_code == 201, forked_resp.text
    forked = forked_resp.json()
    assert forked["id"] != source_id
    assert forked["title"] == "Agentic Memory Survey (Fork)"
    assert forked["lifecycleStatus"] == "active"
    # Fork creates a distinct branch when forkWorkspace defaults to True
    assert forked["gitBranch"] != created.json()["gitBranch"]

    # Verify messages were copied cleanly without leaking old offerId
    fork_msgs_resp = await client.get(
        f"/api/v1/projects/{pid}/sessions/{forked['id']}/messages",
        headers=headers,
    )
    assert fork_msgs_resp.status_code == 200
    items = fork_msgs_resp.json()["items"]
    assert len(items) == 2
    assert [m["role"] for m in items] == ["user", "assistant"]
    assert items[0]["content"] == "Map top Agentic AI directions for NeurIPS 2026."
    assert items[1]["content"] == "Identified 4 promising gaps including memory poisoning defense."
    assert items[1]["offerId"] is None

    # Original session remains completely untouched
    orig_msgs_resp = await client.get(
        f"/api/v1/projects/{pid}/sessions/{source_id}/messages",
        headers=headers,
    )
    assert len(orig_msgs_resp.json()["items"]) == 2


@pytest.mark.asyncio
async def test_session_restore_unarchives_session(runtime_client) -> None:  # noqa: F811
    client, factory = runtime_client
    pid = await _project_id(factory)
    headers = await _as_lead(client)

    created = await client.post(
        f"/api/v1/projects/{pid}/sessions",
        headers=headers,
        json={"title": "To Archive & Restore"},
    )
    assert created.status_code == 201
    sid = created.json()["id"]

    async with factory() as db:
        await append_session_message(
            db,
            session_id=sid,
            actor_user_id=None,
            role="user",
            content="Keep this record.",
        )
        await db.commit()

    archived = await client.post(f"/api/v1/projects/{pid}/sessions/{sid}/archive", headers=headers)
    assert archived.status_code == 200
    assert archived.json()["outcome"] == "archived"
    assert archived.json()["session"]["lifecycleStatus"] == "archived"

    restored = await client.post(f"/api/v1/projects/{pid}/sessions/{sid}/restore", headers=headers)
    assert restored.status_code == 200, restored.text
    assert restored.json()["lifecycleStatus"] == "active"
    assert restored.json()["archivedAt"] is None


@pytest.mark.asyncio
async def test_session_delete_respects_empty_guard_and_supports_force(runtime_client) -> None:  # noqa: F811
    client, factory = runtime_client
    pid = await _project_id(factory)
    headers = await _as_lead(client)

    created = await client.post(
        f"/api/v1/projects/{pid}/sessions",
        headers=headers,
        json={"title": "Non-Empty Session To Delete"},
    )
    assert created.status_code == 201
    sid = created.json()["id"]

    async with factory() as db:
        await append_session_message(
            db,
            session_id=sid,
            actor_user_id=None,
            role="user",
            content="Hello world",
        )
        await db.commit()

    # Default DELETE without force still refuses non-empty session with 409
    refused = await client.delete(f"/api/v1/projects/{pid}/sessions/{sid}", headers=headers)
    assert refused.status_code == 409

    # Explicit force=true permanently deletes the session and its messages
    forced = await client.delete(f"/api/v1/projects/{pid}/sessions/{sid}?force=true", headers=headers)
    assert forced.status_code == 204, forced.text

    async with factory() as db:
        assert await db.scalar(select(SessionProjection).where(SessionProjection.session_id == sid)) is None
        assert await db.scalar(select(SessionMessage).where(SessionMessage.session_id == sid)) is None
