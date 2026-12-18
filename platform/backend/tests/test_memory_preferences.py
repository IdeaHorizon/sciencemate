"""A worker's suggestion can only be activated by the authenticated owner."""

from __future__ import annotations

import pytest

from app.services import instructions
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401


@pytest.mark.asyncio
async def test_personal_proposal_owner_approval_and_stale_edit(
    runtime_client,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    from types import SimpleNamespace

    import platform_runtime
    from core.directives_loader import read_profile_md
    from core.memory_preferences import Inbox
    from shared.tools.library.profile_tools import _propose_profile_update

    monkeypatch.setattr(instructions, "data_root", lambda kind: tmp_path / kind)
    client, _ = runtime_client
    owner = _headers(await _token(client, "researcher@atrium.local"))
    outsider = _headers(await _token(client, "colleague@atrium.local"))
    api = "/api/v1/me/instructions"
    uid = (await client.get("/api/v1/auth/me", headers=owner)).json()["id"]
    profile = instructions.personal_instruction_path(uid)
    assert profile.is_relative_to(tmp_path)
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(profile.parent.parent))
    instructions.publish_research_settings(uid, "Research language = English")
    inbox = Inbox(profile, uid)
    row = dict(
        id="personal_test",
        reasoning="explicit preference",
        extra=dict(section="## Summaries", operation="append", new_content="Report sample size."),
    )

    # Exercise the actual dispatch and draft tools. Pre-populating actor_id
    # or writing an inbox directly would miss a broken worker binding.
    state = SimpleNamespace(
        project_id="p",
        session_id="s",
        run_id="r",
        node_type="_orchestrator",
        project_worktree=tmp_path / "branch",
        hook_state={"_user_utterances": ["Remember this across all my projects."]},
    )
    session = SimpleNamespace(state=state, home_dir=profile.parent.parent)
    platform_runtime._apply_request_scope(
        session,
        {"op": "turn", "app_binding": {"user_id": uid, "run_id": "r", "session_id": "s"}},
    )
    proposal = await _propose_profile_update(
        state,
        scope="user",
        reasoning=row["reasoning"],
        **row["extra"],
    )
    assert proposal["status"] == "success"
    first = (await client.get(api, headers=owner)).json()
    draft = first["pending"][0]
    assert draft["id"] == proposal["proposal_id"]
    assert draft["content"] == "Report sample size."
    assert not first["content"]
    assert not (await client.get(api, headers=outsider)).json()["pending"]
    decision = dict(proposal_id=draft["id"], digest=draft["digest"], accept=True)
    assert (await client.post(api + "/review", headers=outsider, json=decision)).status_code == 409
    invalid = await client.post(
        api + "/review",
        headers={**owner, "x-interface-language": "en"},
        json={**decision, "digest": "tamper"},
    )
    assert invalid.status_code == 409
    assert "suggestion is no longer available" in invalid.json()["detail"]
    assert not profile.exists()
    accepted = await client.post(api + "/review", headers=owner, json=decision)
    assert accepted.status_code == 200, accepted.text
    assert not accepted.json()["pending"]
    assert "Report sample size." in read_profile_md()
    assert "Research language" in read_profile_md()
    assert "Research language" not in profile.read_text()

    assert (await client.post(api + "/review", headers=owner, json=decision)).status_code == 409
    stale_edit = await client.put(
        api, headers={**owner, "x-interface-language": "zh"},
        json=dict(content="", expected=first["revision"]),
    )
    assert stale_edit.status_code == 409
    assert "个人指令已更新" in stale_edit.json()["detail"]
    row["extra"]["new_content"] = "Another suggestion"
    inbox.propose(row)
    draft = (await client.get(api, headers=owner)).json()["pending"][0]
    changed = await client.put(api, headers=owner, json=dict(content="Direct edit"))
    assert changed.status_code == 200
    assert changed.json()["pending"][0]["stale"]
    decision.update(proposal_id=draft["id"], digest=draft["digest"])
    assert (await client.post(api + "/review", headers=owner, json=decision)).status_code == 409
    decision["accept"] = False
    assert (await client.post(api + "/review", headers=owner, json=decision)).status_code == 200
    assert "Direct edit" in read_profile_md()
    assert not inbox.pending()


@pytest.mark.asyncio
async def test_session_viewer_has_no_right_to_personal_preferences(runtime_client):  # noqa: F811
    from app.models.execution import SessionProjection
    from app.models.project import ProjectMembership

    client, factory = runtime_client
    first = _headers(await _token(client, "researcher@atrium.local"))
    second = _headers(await _token(client, "colleague@atrium.local"))
    owner = (await client.get("/api/v1/auth/me", headers=first)).json()["id"]
    viewer = (await client.get("/api/v1/auth/me", headers=second)).json()["id"]
    project_id = (await client.get("/api/v1/projects/", headers=first)).json()[0]["id"]
    session = (
        await client.post(
            f"/api/v1/projects/{project_id}/sessions",
            headers=first,
            json={"title": "Shared research"},
        )
    ).json()["id"]
    async with factory() as db:
        db.add(
            ProjectMembership(
                project_id=project_id,
                user_id=viewer,
                role="viewer",
                created_by_user_id=owner,
                updated_by_user_id=owner,
            )
        )
        await db.commit()

    await client.put("/api/v1/me/instructions", headers=first, json={"content": "owner-only"})
    await client.put("/api/v1/me/instructions", headers=second, json={"content": "viewer-only"})
    instructions.publish_research_settings(owner, "owner-settings")
    url = f"/api/v1/projects/{project_id}/sessions/{session}/instructions"

    async def layers(headers):
        response = await client.get(url, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["layers"]

    original = await layers(first)
    assert original["personal"]["content"] == "owner-only\n\nowner-settings"
    limited = await layers(second)
    assert limited["project"] == original["project"]
    assert limited["personal"]["content"] == "" and limited["personal"]["sha256"] is None

    async with factory() as db:
        item = await db.get(SessionProjection, session)
        item.initiating_user_id = viewer
        await db.commit()
    assert (await layers(first))["personal"]["content"] == ""
    assert (await layers(second))["personal"]["content"] == "viewer-only"
    async with factory() as db:
        item = await db.get(SessionProjection, session)
        item.initiating_user_id = None
        item.created_by_user_id = None
        await db.commit()
    for headers in (first, second):
        result = await layers(headers)
        assert result["personal"]["content"] == "" and result["personal"]["sha256"] is None
