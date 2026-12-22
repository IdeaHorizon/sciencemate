"""The project picker must not prepare Git diffs or context history to open a chat."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.models.execution import Run, RunStatus, SessionProjection
from app.models.project import Project
from app.services import session_changes, sessions
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401


@pytest.mark.asyncio
async def test_navigation_matches_the_full_list_without_opening_workspaces(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    outsider = _headers(await _token(client, "outsider@other.local"))
    async with factory() as db:
        project = await db.scalar(select(Project).where(Project.name == "Researcher Project"))
        pid = str(project.id)
    path = f"/api/v1/projects/{pid}/sessions"
    assert (await client.get(f"{path}?view=navigation", headers=headers)).json() == {"items": []}
    for title in ("Active", "Archived"):
        created = await client.post(path, headers=headers, json={"title": title})
        assert created.status_code == 201, created.text
        async with factory() as db:
            session = await db.get(SessionProjection, created.json()["id"])
            if title == "Archived":
                session.lifecycle_status = "archived"
                session.archived_at = datetime.now(UTC)
            else:
                for n in (10, 25):
                    db.add(Run(
                        id=f"run_nav_{n}", tenant_id=session.tenant_id, workspace_id=session.workspace_id,
                        project_id=pid, session_id=session.session_id, status=RunStatus.COMPLETED.value,
                        total_tokens=n, summary={}, ended_at=datetime.now(UTC),
                    ))
            await db.commit()

    full = await client.get(f"{path}?includeArchived=true", headers=headers)
    assert full.status_code == 200, full.text
    assert len(full.json()) == 2
    assert all("gitHeadCommitSha" in row and "conflictCount" in row for row in full.json())

    async def unexpected(*args, **kwargs):
        pytest.fail("navigation should not read Git or historical context reports")

    monkeypatch.setattr(session_changes, "read_session_changes", unexpected)
    monkeypatch.setattr(sessions, "latest_context_window", unexpected)
    url = f"{path}?view=navigation"
    assert (await client.get(url, headers=outsider)).status_code == 403
    active = (await client.get(url, headers=headers)).json()["items"]
    assert [(item["title"], item["usage"]["totalTokens"]) for item in active] == [("Active", 35)]
    items = (await client.get(f"{url}&includeArchived=true", headers=headers)).json()["items"]
    fields = {"id", "projectId", "title", "updatedAt", "lifecycleStatus", "executionView", "capabilities"}
    assert items == [
        {**{key: row[key] for key in fields}, "usage": {"totalTokens": row["usage"]["totalTokens"]}}
        for row in full.json()
    ]

    selection = {"projectIds": [pid, "does-not-exist", pid]}
    titles = "/api/v1/sidebar/titles"
    result = await client.post(titles, headers=headers, json=selection)
    assert result.status_code == 200, result.text
    assert sorted(row["title"] for row in result.json()) == ["Active", "Archived"]
    assert all(set(row) == {"projectId", "title"} for row in result.json())
    assert (await client.post(titles, headers=outsider, json=selection)).json() == []
    pending = "/api/v1/sidebar/pending"
    assert (await client.post(pending, headers=headers, json=selection)).json() == {"items": []}
    assert (await client.post(pending, headers=outsider, json=selection)).json() == {"items": []}
