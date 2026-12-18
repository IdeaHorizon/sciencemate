"""Automatic delivery must not adopt a user's independent branch into the project."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.project import OperationMode, ProjectConfig
from app.services.deliverable_publishing import (
    _delivery_workspace,
    reconcile_pending_deliveries,
)
from app.services.project_repository import get_project_repository, run_in_repository_thread
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401


@pytest.mark.parametrize("mode", [OperationMode.AUTONOMOUS, OperationMode.UNATTENDED])
async def test_branch_turn_and_reconciliation_preserve_isolation_until_manual_publish(
    runtime_client, mode  # noqa: F811
):
    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    projects = await client.get("/api/v1/projects/", headers=headers)
    project_id = projects.json()[0]["id"]
    async with factory() as db:
        config = await db.scalar(
            select(ProjectConfig).where(ProjectConfig.project_id == project_id)
        )
        assert config is not None
        config.operation_mode = mode
        await db.commit()

    sessions = f"/api/v1/projects/{project_id}/sessions"
    source = await client.post(sessions, headers=headers, json={"title": "Reference analysis"})
    assert source.status_code == 201, source.text
    fork = await client.post(
        f"{sessions}/{source.json()['id']}/fork",
        headers=headers,
        json={"forkWorkspace": True, "title": "Calibration only"},
    )
    assert fork.status_code == 201, fork.text
    session_id = fork.json()["id"]
    repo = get_project_repository()
    primary = repo.project_path(project_id)
    independent = repo.session_path(project_id, session_id)
    assert independent != primary

    material = "sources/calibration.csv"
    content = b"instrument,offset\nroof,0.4\n"
    upload = await client.post(
        f"{sessions}/{session_id}/files",
        headers=headers,
        files={"file": ("calibration.csv", content, "text/csv")},
    )
    assert upload.status_code == 201, upload.text
    assert not (primary / material).exists()

    # A narrative written by a non-curator still needs a local checkpoint.
    # Skipping the whole delivery path would leave it dirty and block a
    # subsequent explicit publish.
    memory = independent / "MEMORY.md"
    memory.write_text(memory.read_text() + "\nCalibration branch only.\n")
    result = await client.post(
        f"/api/v1/chat/projects/{project_id}/stream",
        headers=headers,
        json={
            "answer": {"kind": "text", "text": "Produce a qualified analysis note"},
            "conversation_id": session_id,
        },
    )
    events = [
        json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")
    ]
    done = next(event for event in events if event["type"] == "done")
    assert done["status"] == "completed"
    assert done["project_commit_sha"] is None
    saved = await run_in_repository_thread(repo._git, independent, "show", "HEAD:MEMORY.md")
    assert "Calibration branch only." in saved
    assert "Calibration branch only." not in (primary / "MEMORY.md").read_text()
    assert not (primary / (material + ".ref")).exists()

    async with factory() as db:
        for _ in range(2):
            await reconcile_pending_deliveries(db)
    output = Path("runs/extensions/demo")
    assert (independent / material).read_bytes() == content
    assert list((independent / output).rglob("*.md"))
    assert not (primary / material).exists()
    assert not (primary / (material + ".ref")).exists()
    assert not (primary / output).exists()

    published = await client.post(
        f"{sessions}/{session_id}/publish",
        headers=headers,
        json={"message": "Adopt the reviewed calibration"},
    )
    assert published.status_code == 200, published.text
    assert (primary / (material + ".ref")).is_file()
    assert "Calibration branch only." in (primary / "MEMORY.md").read_text()
    assert list((primary / output).rglob("*.md"))


def test_automatic_delivery_never_guesses_a_missing_or_inconsistent_historical_binding():
    repo = get_project_repository()
    repo.initialize_project(
        project_id="p", name="Return", description=None, research_domain=None, owner_id="owner"
    )
    bound = repo.ensure_session_workspace(
        project_id="p", session_id="main-chat", base_commit=None, title="Main", created_by="owner"
    )
    primary = repo.project_path("p")
    assert Path(bound.path) == primary
    # The ordinary read resolver falls back to primary for an unknown historical chat.
    assert repo.session_path("p", "unknown") == primary
    assert _delivery_workspace(repo, "p", "unknown", bound.path) is None
    assert _delivery_workspace(repo, "p", "main-chat", None) is None

    catalogue = repo.workspace_catalogue("p")
    branch = catalogue.create(source_id="primary", title="Alternative")
    catalogue.activate(branch["id"])
    assert _delivery_workspace(repo, "p", "unknown", branch["path"]) is None
    assert _delivery_workspace(repo, "p", "main-chat", branch["path"]) is None
    # Activating an independent branch for new chats never redirects the original chat.
    assert _delivery_workspace(repo, "p", "main-chat", bound.path) == (primary, True)
