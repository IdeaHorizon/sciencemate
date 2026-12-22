"""History reads must not drop queued messages or cross session boundaries."""

import pytest

from app.services import turn_dispatch
from app.services.harness_sessions import harness_session_manager as manager
from app.services.sessions import append_session_message
from tests.test_interjection_releases_the_writer import prepare
from tests.test_local_runtime_api import runtime_client as runtime_client
from tests.test_turn_input_order import done


@pytest.mark.asyncio
async def test_recent_messages_include_queue_and_refresh_without_echoing_bodies(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    project = f"/api/v1/projects/{ctx.project_id}"
    url = f"{project}/sessions/{ctx.session_id}"
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    monkeypatch.setattr(manager, "has_live_runtime", lambda *_: True)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)
    queued = done(await client.post(
        f"/api/v1/chat/projects/{ctx.project_id}/stream", headers=headers,
        json={
            "conversation_id": ctx.session_id,
            "input_id": "older",
            "target": {"mode": "next", "run_id": ctx.run_id},
            "answer": {"kind": "text", "text": "original queue"},
        },
    ))
    assert queued["status"] == "queued"
    async with factory() as db:
        for n in range(3):
            await append_session_message(
                db, session_id=ctx.session_id, role="assistant", content=str(n), actor_user_id=None,
            )
        await db.commit()

    async def page(**params):
        response = await client.get(url + "/messages", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    original = await page(limit=2)
    assert set(original) == {"items", "nextAfterSequence"}
    recent = await page(latest=True, limit=2)
    assert recent["hasOlder"]
    assert [row["content"] for row in recent["items"]] == ["1", "2"]
    assert recent["pendingItems"] == original["items"][:1]
    older = await page(beforeSequence=recent["items"][0]["sequence"], limit=2)
    assert not older["hasOlder"]
    assert older["items"] == original["items"]
    assert "pendingItems" not in older

    command = queued["commandId"]
    result = await client.delete(f"{url}/queued-inputs/{command}", headers=headers)
    assert result.status_code == 204
    changed = await page(watch=command, afterSequence=recent["nextAfterSequence"])
    assert changed["items"] == []
    assert changed["updates"] == [{
        "commandId": command, "id": queued["messageId"], "sequence": queued["messageSequence"],
        "inputStatus": "withdrawn", "runId": None,
    }]
    other = (await client.post(project + "/sessions", headers=headers, json={"title": "Other"})).json()["id"]
    check = await client.get(
        f"{project}/sessions/{other}/messages", headers=headers, params={"watch": command}
    )
    assert check.json()["updates"] == []
