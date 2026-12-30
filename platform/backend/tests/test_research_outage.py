"""Recovery from sustained outages must not bypass research admission."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.execution import Command, SessionProjection
from app.models.model_backend import ModelBackendConfig
from app.models.user import User
from app.services import research_recovery as recovery
from app.services import research_routing as routing
from app.services import turn_dispatch
from app.services.project_repository import get_project_repository
from tests.test_research_routing import project_chat as project_chat
from tests.test_research_routing import runtime_client as runtime_client
from tests.test_research_submission import command, scripted, upload

URL = "/api/v1/settings/model-roles/research-fallback"


@pytest.fixture(autouse=True)
def manual_clock(monkeypatch):
    # The real dispatcher is called explicitly, from a new DB session each time.
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)


def down(_):
    exc = routing.ScopeError("MODEL_UNAVAILABLE")
    exc.route_tokens = 3
    raise exc


async def drain(runtime_client, saved, *, due=True, **payload):
    async with runtime_client[1]() as db:
        cmd = await db.get(Command, saved.id)
        if due:
            payload.update(routeUntil=0)
        if payload:
            cmd.payload = {**cmd.payload, **payload}
            await db.commit()
        return await turn_dispatch._dispatch_head(db, cmd)


async def test_fifo_restart_upload_and_duplicate_delivery(
    project_chat, runtime_client, monkeypatch
):
    client, headers, url, pid, new, send = project_chat
    sid = (await new())["id"]
    uid = await upload(project_chat, sid, b"only this upload")
    seen = scripted(monkeypatch, down, down, {"action": "create", "title": "Q17"})
    for _ in range(2):
        await send(sid, "仅用新附件独立新建 Q17", "one", upload_ids=[uid])
    first = await command(runtime_client, sid, "one")
    assert first.kind == "turn.pending" and first.payload["routeWaiting"]["attempt"] == 1
    assert not await drain(runtime_client, first, due=False)
    assert len(seen) == 1
    assert not await drain(runtime_client, first)
    page = await client.get(f"{url}/{sid}/messages?watch={first.id}", headers=headers)
    assert page.json()["updates"][0]["routeRetry"] == 2
    assert page.json()["items"][0]["inputStatus"] == "queued"
    assert sid not in get_project_repository().workspace_catalogue(pid).read()["sessions"]
    assert await drain(runtime_client, first)
    done = await command(runtime_client, sid, "one")
    assert done.id == first.id and done.kind == "run.start"
    assert done.payload["routeTokens"] == 13 and "routeWaiting" not in done.payload
    assert done.payload["researchSelection"]["uploads"] == [uid]
    assert seen[0] == seen[1] == seen[2]
    repo = get_project_repository()
    assert (repo.session_path(pid, sid) / "sources/station.csv").read_bytes() == b"only this upload"
    assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 1


@pytest.mark.parametrize("mode", ["withdraw", "deadline", "exhaust", "changed"])
async def test_outage_stops_before_dispatch(project_chat, runtime_client, monkeypatch, mode):
    client, headers, url, pid, new, send = project_chat
    sid = (await new())["id"]
    monkeypatch.setattr(recovery, "DELAYS", (15,))
    seen = scripted(monkeypatch, down, down)
    await send(sid, "切换到 Q71，严禁修改 Q17", "one")
    cmd = await command(runtime_client, sid, "one")
    assert cmd.kind == "turn.pending"
    if mode == "withdraw":
        res = await client.delete(f"{url}/{sid}/queued-inputs/{cmd.id}", headers=headers)
        assert res.status_code == 204
    elif mode == "deadline":
        expired = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        await drain(runtime_client, cmd, due=False, researchDeadline={"closeout_at": expired})
    else:
        if mode == "changed":
            await new(researchWorkspaceId="primary")
            # Simulate another tab binding the previously empty session.
            get_project_repository().workspace_catalogue(pid).bind(sid, "primary")
        await drain(runtime_client, cmd)
    result = await command(runtime_client, sid, "one")
    assert result.kind == "turn.closed"
    assert result.result["status"] == ("withdrawn" if mode == "withdraw" else "incomplete")
    assert len(seen) == (2 if mode == "exhaust" else 1)
    if mode == "changed":
        assert result.payload["routeFailure"] == "ROUTE_CONTEXT_CHANGED"
    if mode == "deadline":
        assert result.payload["routeFailure"] == "RESEARCH_DEADLINE_EXPIRED"
        assert "routeWaiting" not in result.payload
        await send(sid, "继续", "another")
        assert len(seen) == 1
    if mode == "exhaust":
        assert result.payload["routeFailure"] == "MODEL_UNAVAILABLE"
        assert result.payload["routeRecovery"]["text"] == "切换到 Q71，严禁修改 Q17"


@pytest.mark.parametrize("queued", [True, False])
async def test_failed_switch_blocks_already_queued_and_repeated_continue(
    project_chat, runtime_client, monkeypatch, queued
):
    *_, pid, new, send = project_chat
    sid = (await new(researchWorkspaceId="primary"))["id"]
    original = get_project_repository().session_path(pid, sid)
    monkeypatch.setattr(recovery, "DELAYS", (15,))
    seen = scripted(monkeypatch, down, down, {"action": "reply", "text": "OK"})
    await send(sid, "独立新建 Q17，不要修改当前研究", "switch")
    if queued:
        await send(sid, "继续", "next")
    await drain(runtime_client, await command(runtime_client, sid, "switch"))
    if queued:
        await drain(runtime_client, await command(runtime_client, sid, "next"))
    else:
        await send(sid, "继续", "first")
        await send(sid, "继续", "next")
    last = await command(runtime_client, sid, "next")
    assert last.kind == "turn.closed" and last.result["status"] == "incomplete"
    assert last.payload["routeFailure"] == "REQUIRES_EXPLICIT_REQUEST"
    assert len(seen) == 2 and get_project_repository().session_path(pid, sid) == original
    await send(sid, "放弃新建，只说明 Q17 的含义", "explicit")
    assert len(seen) == 3 and seen[-1]["pending_request"] is None
    assert (await command(runtime_client, sid, "explicit")).result["status"] == "completed"


@pytest.mark.parametrize("changed", [True, False])
async def test_evidence_revalidated_without_reselection(
    project_chat, runtime_client, monkeypatch, changed
):
    *_, pid, new, send = project_chat
    repo = get_project_repository()
    source = (await new(researchWorkspaceId="primary"))["id"]
    file = repo.session_path(pid, source) / "notes/protocol.md"
    file.write_text("private seed 173")
    sid = (await new())["id"]
    read = {"action": "read", "references": [{"workspace_id": "w1", "name": "notes/protocol.md"}]}
    seen = scripted(monkeypatch, read, down, {"action": "reply", "text": "173"})
    await send(sid, "只查看 notes/protocol.md，种子是多少？", "read")
    cmd = await command(runtime_client, sid, "read")
    assert "private seed" not in str(cmd.payload)
    if changed:
        file.write_text("private seed 713")
    assert await drain(runtime_client, cmd)
    result = await command(runtime_client, sid, "read")
    if changed:
        assert result.payload["routeFailure"] == "ROUTE_CONTEXT_CHANGED" and len(seen) == 2
    else:
        assert result.result["status"] == "completed"
        assert len(seen) == 3 and seen[1] == seen[2]
        assert result.payload["routeTokens"] == 17
    assert sid not in repo.workspace_catalogue(pid).read()["sessions"]


async def register(runtime_client, monkeypatch):
    monkeypatch.setattr(routing.settings, "harness_bridge_enabled", True)
    async with runtime_client[1]() as db:
        owner = await db.scalar(select(User).where(User.email == "researcher@atrium.local"))
        backend = ModelBackendConfig(
            scope_kind="personal",
            scope_id=owner.id,
            provider="deepseek",
            model="backup",
            display_name="Backup",
            base_url="http://localhost:9001/v1",
            last_probe_ok=True,
            roles=["reasoning"],
            created_by_user_id=owner.id,
        )
        db.add(backend)
        await db.commit()
        return backend.id


@pytest.mark.parametrize(
    "code",
    [
        "MODEL_REFUSED",
        "MODEL_REQUEST_REJECTED",
        "SOURCE_FORBIDDEN",
        "MODEL_RATE_LIMITED",
        "MODEL_UNAVAILABLE",
        "DESTINATION_MISMATCH",
    ],
)
async def test_only_transient_errors_can_use_authorized_backup(
    project_chat, runtime_client, monkeypatch, code
):
    client, headers, _, _, new, send = project_chat
    sid = (await new())["id"]
    bid = await register(runtime_client, monkeypatch)
    saved = await client.put(URL, headers=headers, json={"backend_id": bid})
    assert saved.status_code == 200, saved.text
    seen = []

    async def choose(backend, brief):
        seen.append(backend.id)
        if backend.id != bid:
            raise routing.ScopeError(code)
        return routing.Choice(action="reply", text="OK"), 9

    monkeypatch.setattr(routing, "choose", choose)
    await send(sid, "看看研究进度", "one")
    cmd = await command(runtime_client, sid, "one")
    assert cmd.kind == "turn.closed"
    if code in recovery.TRANSIENT:
        assert len(seen) == 2 and seen[-1] == bid
        assert cmd.payload["routeFallback"]["stage"] == "selection"
        assert cmd.result["status"] == "completed"
    else:
        assert len(seen) == 1 and cmd.payload["routeFailure"] == code
        assert "routeFallback" not in cmd.payload
    async with runtime_client[1]() as db:
        assert (await db.get(SessionProjection, sid)).model_backend_id != bid


async def test_fallback_is_personal_opt_in_and_endpoint_pinned(
    project_chat, runtime_client, monkeypatch
):
    from tests.test_local_runtime_api import _headers, _token

    client, headers, *_ = project_chat
    bid = await register(runtime_client, monkeypatch)
    other = _headers(await _token(client, "colleague@atrium.local"))
    assert (await client.put(URL, headers=other, json={"backend_id": bid})).status_code == 409
    async with runtime_client[1]() as db:
        backend = await db.get(ModelBackendConfig, bid)
        owner = await db.get(User, backend.scope_id)
        assert await recovery.standby(db, owner) is None
    assert (await client.put(URL, headers=headers, json={"backend_id": bid})).is_success
    async with runtime_client[1]() as db:
        backend = await db.get(ModelBackendConfig, bid)
        owner = await db.get(User, backend.scope_id)
        assert (await recovery.standby(db, owner)).id == bid
        backend.base_url = "http://localhost:9002/v1"
        await db.commit()
        assert await recovery.standby(db, owner) is None
    assert (await client.put(URL, headers=headers, json={"backend_id": None})).is_success


async def test_cooldown_is_per_session_and_does_not_slide(
    project_chat, runtime_client, monkeypatch
):
    client, headers, _, _, new, send = project_chat
    sid, other = (await new())["id"], (await new())["id"]
    bid = await register(runtime_client, monkeypatch)
    assert (await client.put(URL, headers=headers, json={"backend_id": bid})).is_success
    seen = []

    async def choose(backend, brief):
        seen.append(backend.id)
        if len(seen) == 1:
            down(brief)
        return routing.Choice(action="reply", text="OK"), 10

    monkeypatch.setattr(routing, "choose", choose)
    await send(sid, "请解释 RMSE", "one")
    await send(sid, "再解释一下 MAE", "two")
    await send(other, "新会话解释 MAE", "different")
    first = await command(runtime_client, sid, "one")
    second = await command(runtime_client, sid, "two")
    primary = seen[0]
    assert primary != bid and seen == [primary, bid, bid, primary]
    assert first.payload["routeTokens"] == 13
    marker = second.payload["routeFallback"]
    assert marker["stage"] == "cooldown"
    assert marker["probeAt"] == first.payload["routeFallback"]["probeAt"]
    async with runtime_client[1]() as db:
        old = await db.get(Command, second.id)
        old.payload = {**old.payload, "routeFallback": {**marker, "probeAt": 0}}
        await db.commit()
    await send(sid, "再解释一下", "probe")
    assert seen[-1] == primary
    assert "routeFallback" not in (await command(runtime_client, sid, "probe")).payload


async def test_revoked_during_selection_cannot_create_workspace(
    project_chat, runtime_client, monkeypatch
):
    client, headers, _, pid, new, send = project_chat
    sid = (await new())["id"]
    bid = await register(runtime_client, monkeypatch)
    assert (await client.put(URL, headers=headers, json={"backend_id": bid})).is_success

    async def choose(backend, brief):
        if backend.id != bid:
            down(brief)
        assert (await client.put(URL, headers=headers, json={"backend_id": None})).is_success
        return routing.Choice(action="create", title="do not create"), 1

    monkeypatch.setattr(routing, "choose", choose)
    await send(sid, "新建 Q72", "one")
    cmd = await command(runtime_client, sid, "one")
    assert cmd.result["status"] == "incomplete"
    assert cmd.payload["routeFailure"] == "ROUTE_CONTEXT_CHANGED"
    assert sid not in get_project_repository().workspace_catalogue(pid).read()["sessions"]


async def test_both_connections_down_then_primary_returns(
    project_chat, runtime_client, monkeypatch
):
    client, headers, _, _, new, send = project_chat
    sid = (await new())["id"]
    bid = await register(runtime_client, monkeypatch)
    assert (await client.put(URL, headers=headers, json={"backend_id": bid})).is_success
    seen = []

    async def choose(backend, brief):
        seen.append(backend.id)
        if len(seen) <= 2:
            down(brief)
        return routing.Choice(action="reply", text="OK"), 2

    monkeypatch.setattr(routing, "choose", choose)
    await send(sid, "检查进度", "one")
    queued = await command(runtime_client, sid, "one")
    assert queued.kind == "turn.pending" and queued.payload["routeTokens"] == 6
    assert await drain(runtime_client, queued)
    done = await command(runtime_client, sid, "one")
    assert seen[0] != bid and seen == [seen[0], bid, seen[0]]
    assert done.payload["routeTokens"] == 8 and done.result["status"] == "completed"
    assert "routeFallback" not in done.payload


def test_retry_window_is_finite_and_never_renews_a_deadline(monkeypatch):
    start = 50_000.0
    now = start
    monkeypatch.setattr(recovery, "time", type("Clock", (), {"time": lambda: now}))
    receipt = {}
    for attempt in range(len(recovery.DELAYS) + 1):
        allowed = recovery.defer(
            receipt,
            started=start,
            attempt=attempt,
            deadline=None,
            code="MODEL_UNAVAILABLE",
            stage="selection",
            scope="s",
            selection=None,
            evidence=None,
        )
        assert allowed == (attempt < len(recovery.DELAYS))
        if allowed:
            now = receipt["routeUntil"]
            assert receipt["routeWaiting"]["started"] == start and now < start + recovery.WINDOW
    now = start + recovery.WINDOW - 1
    assert not recovery.defer(
        {},
        started=start,
        attempt=0,
        deadline=None,
        code="timeout",
        stage="selection",
        scope="s",
        selection=None,
        evidence=None,
    )
