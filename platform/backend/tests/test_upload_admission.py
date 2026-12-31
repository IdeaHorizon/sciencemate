"""A staged file belongs to one submission, not the next use of a session."""

import asyncio

import pytest
from sqlalchemy import select

from app.models.execution import Command
from app.models.project import Project, ProjectMembership
from app.models.user import User
from app.services import research_routing as routing
from app.services.project_repository import get_project_repository
from tests.test_local_runtime_api import _headers, _token
from tests.test_research_routing import decisions
from tests.test_research_routing import project_chat as project_chat
from tests.test_research_routing import runtime_client as runtime_client


async def upload(chat, sid, content=b"one", filename="station.csv"):
    client, headers, url, *_ = chat
    res = await client.post(
        f"{url}/{sid}/files", headers=headers, files={"file": (filename, content)}
    )
    assert res.status_code == 201, res.text
    assert res.json()["staged"] and not res.json()["commitSha"]
    return res.json()["uploadId"]


async def materials(chat, sid, actor=None):
    client, headers, _, pid, *_ = chat
    res = await client.get(
        f"/api/v1/projects/{pid}/repository/tree?view=materials&sessionId={sid}",
        headers=actor or headers,
    )
    assert res.status_code == 200
    return [row for row in res.json()["entries"] if row.get("staged")]


async def test_tab_receipts_and_idempotency(project_chat, monkeypatch):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    other = (await new())["id"]
    first, second = [await upload(project_chat, sid, content) for content in (b"one", b"two")]
    assert first != second
    assert [entry["sizeBytes"] for entry in await materials(project_chat, sid)] == [3, 3]
    assert (await send(other, "other session", "foreign", upload_ids=[first])).status_code == 409
    assert (await send(sid, "dup", "dup", upload_ids=[first, first])).status_code == 409
    assert (await send(sid, "ambiguous", "both", upload_ids=[first, second])).status_code == 409
    assert (await send(sid, "legacy ambiguous", "implicit")).status_code == 409
    seen = decisions(monkeypatch, *[{"action": "create", "title": str(i)} for i in range(3)])
    repo = get_project_repository()
    await send(sid, "empty", "nothing", upload_ids=[])
    # Explicit null must not trigger legacy auto-collection either.
    assert (await send(sid, "empty", "nothing", upload_ids=None)).status_code == 200
    assert not (repo.session_path(pid, sid) / "sources/station.csv").exists()
    assert (await send(sid, "empty", "nothing")).status_code == 409
    await send(sid, "two", "tab2", upload_ids=[second])
    two = repo.session_path(pid, sid)
    assert (two / "sources/station.csv").read_bytes() == b"two"
    assert (await send(sid, "two", "tab2", upload_ids=[second])).status_code == 200
    assert (await send(sid, "two", "tab2", upload_ids=[first])).status_code == 409
    assert (await send(sid, "two", "tab2", upload_ids=[])).status_code == 409
    await send(sid, "one", "tab1", upload_ids=[first])
    assert (repo.session_path(pid, sid) / "sources/station.csv").read_bytes() == b"one"
    assert [b["attachments"] for b in seen] == [[], ["station.csv"], ["station.csv"]]


async def test_failed_upload_stays_parked_until_explicit_retry(
    project_chat, monkeypatch, runtime_client
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    first = await upload(project_chat, sid)
    seen = decisions(
        monkeypatch,
        {"action": "use", "workspace_id": "unknown"},
        {"action": "create", "title": "unrelated"},
        {"action": "create", "title": "retry"},
    )
    await send(sid, "new study", "failed")
    parked = await materials(project_chat, sid)
    assert parked[0].get("retryOf") == "failed" and "uploadId" not in parked[0]
    await send(sid, "unrelated", "unrelated")
    assert seen[1]["attachments"] == []
    repo = get_project_repository()
    assert not (repo.session_path(pid, sid) / "sources/station.csv").exists()
    assert (await send(sid, "wrong", "bad", upload_ids=[first])).status_code == 409
    assert (await send(sid, "wrong", "bad", retry_of="unrelated")).status_code == 409
    await send(sid, "start independent research", "recover", retry_of="failed", upload_ids=[])
    assert seen[2]["attachments"] == ["station.csv"]
    assert (repo.session_path(pid, sid) / "sources/station.csv").read_bytes() == b"one"
    assert (await send(sid, "again", "again", retry_of="failed")).status_code == 409
    async with runtime_client[1]() as db:
        rows = (await db.scalars(select(Command).where(Command.session_id == sid))).all()
        by_key = {cmd.idempotency_key.split(":")[-1]: cmd for cmd in rows}
        assert by_key["recover"].payload["retryOf"] == by_key["failed"].id


async def test_other_user_cannot_take_upload_even_by_legacy_default(
    project_chat, runtime_client, monkeypatch
):
    client, _, _, pid, new, send = project_chat
    sid = (await new())["id"]
    async with runtime_client[1]() as db:
        colleague = await db.scalar(select(User).where(User.email == "colleague@atrium.local"))
        project = await db.get(Project, pid)
        db.add(
            ProjectMembership(
                project_id=pid,
                user_id=colleague.id,
                role="researcher",
                created_by_user_id=project.owner_id,
                updated_by_user_id=project.owner_id,
            )
        )
        await db.commit()
    auth = _headers(await _token(client, "colleague@atrium.local"))
    uid = await upload(project_chat, sid)
    assert await materials(project_chat, sid, auth) == []
    seen = decisions(
        monkeypatch,
        {"action": "reply", "text": "hello"},
        {"action": "use", "workspace_id": "unknown"},
    )

    async def submit(key, **options):
        return await client.post(
            f"/api/v1/chat/projects/{pid}/stream",
            headers=auth,
            json={
                "conversation_id": sid,
                "input_id": key,
                **options,
                "answer": {"kind": "text", "text": "hello"},
            },
        )

    assert (await submit("theft", upload_ids=[uid])).status_code == 409
    assert (await submit("legacy")).status_code == 200
    assert seen[0]["attachments"] == []
    await send(sid, "new study", "fail", upload_ids=[uid])
    assert (await submit("bad-retry", retry_of="fail")).status_code == 409


async def test_queued_claim_is_exclusive_across_tabs(project_chat, monkeypatch):
    from app.services import turn_dispatch, turn_inputs

    *_, new, send = project_chat
    sid = (await new())["id"]
    uid = await upload(project_chat, sid)
    monkeypatch.setattr(turn_inputs.runtime, "is_occupied", lambda *_: True)
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    replies = await asyncio.gather(
        *(send(sid, "queue", key, upload_ids=[uid]) for key in ("x", "y"))
    )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    assert not any(row.get("uploadId") for row in await materials(project_chat, sid))


@pytest.mark.parametrize("action", ["read", "reply"])
async def test_dialogue_attachment_requires_explicit_reattachment(
    project_chat, monkeypatch, action
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    original = await upload(project_chat, sid, b"first version")
    seen = decisions(
        monkeypatch,
        {"action": "read", "attachment_reads": ["station.csv"]}
        if action == "read"
        else {"action": "reply", "text": "已暂存"},
        {"action": "create", "title": "unrelated"},
        {"action": "create", "title": "selected"},
    )

    async def preview(_, brief):
        assert brief["excerpts"][0]["content"] == "first version"
        return routing.Choice(action="reply", text="first version"), 1

    monkeypatch.setattr(routing, "_infer", preview)
    response = await send(
        sid, "只预览" if action == "read" else "仅确认收到", "dialogue", upload_ids=[original]
    )
    assert '"completed"' in response.text
    repo = get_project_repository()
    assert sid not in repo.workspace_catalogue(pid).read()["sessions"]
    (saved,) = await materials(project_chat, sid)
    assert saved.get("retryOf") == "dialogue" and "uploadId" not in saved
    await send(sid, "另开一个无关的研究", "new")
    assert not seen[1]["attachments"]
    assert not (repo.session_path(pid, sid) / "sources/station.csv").exists()
    second = await upload(project_chat, sid, b"second version")
    assert (
        await send(sid, "both", "conflict", retry_of="dialogue", upload_ids=[second])
    ).status_code == 409
    assert (await send(sid, "direct", "direct", upload_ids=[original])).status_code == 409
    await send(sid, "把暂存的原件用于独立研究", "reuse", retry_of="dialogue")
    assert seen[2]["attachments"] == ["station.csv"] and not seen[2]["pending_request"]
    assert (repo.session_path(pid, sid) / "sources/station.csv").read_bytes() == b"first version"
    (remaining,) = await materials(project_chat, sid)
    assert remaining["uploadId"] == second
    assert (await send(sid, "again", "used", retry_of="reuse")).status_code == 409


async def test_successful_clarification_does_not_release_receipts(project_chat, monkeypatch):
    *_, new, send = project_chat
    sid = (await new())["id"]
    uid = await upload(project_chat, sid)
    decisions(monkeypatch, {"action": "clarify", "text": "想选哪一项？"})
    response = await send(sid, "继续之前的课题", "question", upload_ids=[uid])
    assert '"completed"' in response.text
    (saved,) = await materials(project_chat, sid)
    assert "uploadId" not in saved and "retryOf" not in saved
    assert (await send(sid, "next", "bad", retry_of="question")).status_code == 409


@pytest.mark.parametrize("action", ["create", "use"])
async def test_deferred_attachments_are_individually_selectable_only(
    project_chat, monkeypatch, action
):
    *_, pid, new, send = project_chat
    sid = (await new(researchWorkspaceId="primary"))["id"]
    now = await upload(project_chat, sid, b"now", "now.csv")
    later = await upload(project_chat, sid, b"later", "later.csv")
    extra = await upload(project_chat, sid, b"extra", "extra.csv")
    seen = decisions(
        monkeypatch,
        {"action": "create", "title": "Q1", "excluded_attachments": ["later.csv", "extra.csv"]}
        if action == "create"
        else {"action": "use", "workspace_id": "primary"},
        {"action": "reply", "text": "收到"},
        {"action": "create", "title": "Q2"},
    )
    response = await send(
        sid, "先用 now.csv，跳过 later.csv 和 extra.csv。", "one", upload_ids=[now, later, extra]
    )
    assert '"completed"' in response.text, response.text
    repo = get_project_repository()
    path = repo.session_path(pid, sid) / "sources"
    assert (path / "now.csv").read_bytes() == b"now"
    assert not (path / "later.csv").exists() and not (path / "extra.csv").exists()
    parked = await materials(project_chat, sid)
    assert {row.get("uploadId") for row in parked} == {later, extra}
    assert all("retryOf" not in row for row in parked)
    assert (await send(sid, "整组重试", "batch", retry_of="one")).status_code == 409
    assert (await send(sid, "重复导入", "used", upload_ids=[now])).status_code == 409
    await send(sid, "无关问题", "legacy")
    assert seen[1]["attachments"] == []
    await send(sid, "另开独立研究", "two", upload_ids=[later])
    assert seen[2]["attachments"] == ["later.csv"]
    path = repo.session_path(pid, sid) / "sources"
    assert (path / "later.csv").read_bytes() == b"later"
    assert not (path / "extra.csv").exists()
    (remaining,) = await materials(project_chat, sid)
    assert remaining["uploadId"] == extra
    assert (await send(sid, "重复导入", "stale", upload_ids=[later])).status_code == 409
