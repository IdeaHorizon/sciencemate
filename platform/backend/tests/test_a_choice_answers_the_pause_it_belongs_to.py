"""点选项 = 回答停着的那个 pause —— 入口按「这次提交是什么」分派，不按占用。

## 现场（2026-09-03，cuib，会话 de4632cc）

决策卡挂着，选了 REVISE、附言空，点 Submit 没反应。前端那一半（四道各自的
"有没有东西可发"闸）另有测试；这里是后端那一半：`chat.py` 曾把
`is_occupied()` 的占用分流排在读 `choice` 之前，而插话路径根本不收 choice ——
worker 在飞时人点的选项会被翻成一句插话文案投进收件箱，choice_id 原地丢失，
卡片原样留着。

现在入口先解析成命令（`ChoiceAnswer | TextAnswer`），再按类型分派：

- `choice` 一律走 answer 路，占用只意味着排队；没有停着的 pause 就响亮地 409。
- `text` 才做占用分流（开新轮 / 插话）。
- 旧线格式（`message` + `choice`）直接 422，不被任何一层重新解释。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import StaticPool, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models.execution import (
    Decision,
    DecisionStatus,
    ExecutionEvent,
    Run,
    RunStatus,
    SessionMessage,
    SessionProjection,
)
from app.models.project import Project, ProjectMembership
from app.models.user import User
from tests._authentication_tables import AUTHENTICATION_TABLES

PASSWORD = "ChoiceAnswers2026!"
OFFER_ID = "1788332859-ecd718:pecb8eac6:o3b1cc632"

_TABLES = [
    *AUTHENTICATION_TABLES, Project.__table__,    ProjectMembership.__table__, Run.__table__, ExecutionEvent.__table__,
    SessionProjection.__table__, SessionMessage.__table__, Decision.__table__,
]


@pytest_asyncio.fixture
async def paused_client(tmp_path):
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=_TABLES))
        await connection.exec_driver_sql(
            "CREATE TABLE nodes (id TEXT PRIMARY KEY, project_id TEXT NOT NULL,"
            " status TEXT NOT NULL)")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        async def override_get_db():
            yield db
        app.dependency_overrides[get_db] = override_get_db
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac, db
    app.dependency_overrides.clear()
    await engine.dispose()


async def _headers(client, email: str) -> dict[str, str]:
    """这个人的一张 token —— 直接签，不走登录端点（登录那扇门是专业版的，公开树里没有）。
    用户从这个夹具接给 app 的那条 get_db 里查：夹具怎么装配库，这里就怎么问。"""
    from sqlalchemy import select

    from app.auth import create_access_token
    from app.database import get_db
    from app.main import app as the_app
    from app.models.user import User

    provide = the_app.dependency_overrides.get(get_db) or get_db
    sessions = provide()
    db = await sessions.__anext__()
    try:
        user = await db.scalar(select(User).where(User.email == email))
    finally:
        try:
            await sessions.aclose()
        except Exception:  # noqa: BLE001 - 夹具的生成器怎么收尾是它的事
            pass
    assert user is not None, f"没有 {email} 这个用户"
    return {"Authorization": f"Bearer {create_access_token(user)}"}


async def _seed_waiting_session(db, tmp_path, status=RunStatus.WAITING_HUMAN.value):
    user = User(
        email="choice.owner@atrium.local",
        hashed_password=hash_password(PASSWORD), display_name="Owner",
        role="researcher", institution_id="inst", group_id="grp",
    )
    db.add(user)
    await db.flush()
    project = Project(owner_id=user.id, name="Waiting project")
    db.add(project)
    await db.flush()
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    db.add(SessionProjection(
        tenant_id="t", workspace_id="w", project_id=str(project.id),
        session_id="s-waiting", initiating_user_id=str(user.id),
        git_worktree_path=str(worktree),
    ))
    db.add(Run(
        id="run_waiting", tenant_id="t", workspace_id="w",
        project_id=str(project.id), session_id="s-waiting", parent_run_id=None,
        status=status, summary={}, started_at=datetime.now(UTC) - timedelta(minutes=1),
    ))
    await db.flush()
    await db.commit()
    return user, project


def _fake_binding():
    from app.services.harness_sessions import AppRunBinding

    return AppRunBinding("u", "s-waiting", "run_waiting", "s-waiting", "", None, "")


@pytest.mark.asyncio
async def test_a_choice_reaches_the_answer_path_even_when_the_session_is_occupied(
    paused_client, tmp_path, monkeypatch,
) -> None:
    """占用只意味着排队。点选项不许被翻成插话文案。"""
    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)

    from app.services import harness_sessions, local_execution

    monkeypatch.setattr(
        harness_sessions.harness_session_manager, "is_occupied", lambda *_a, **_k: True)
    monkeypatch.setattr(
        harness_sessions.harness_session_manager, "paused_binding",
        lambda *_a, **_k: _fake_binding())
    monkeypatch.setattr(
        harness_sessions.harness_session_manager, "paused_offer_id", lambda *_: OFFER_ID)

    async def _no_stale(*_a, **_k):
        return None

    monkeypatch.setattr(harness_sessions, "assert_conversation_runtime_available", _no_stale)

    delivered: list[dict] = []

    async def _deliver(**kwargs):
        delivered.append(kwargs)
        return {"delivered": True, "item_id": "in-1", "occupancy": "working"}

    monkeypatch.setattr(harness_sessions.harness_session_manager, "deliver", _deliver)

    executed: list[dict] = []

    async def _execute(_db, **kwargs):
        executed.append(kwargs)
        return {"reply": "", "run_id": "run_waiting", "status": "completed"}

    monkeypatch.setattr(local_execution, "execute_local_turn", _execute)
    monkeypatch.setattr(local_execution, "retain_detached_execution", lambda task, **_: None)
    monkeypatch.setattr("app.api.v1.chat.LOCAL_SSE_KEEPALIVE_SECONDS", 0.01)

    response = await client.post(
        f"/api/v1/chat/projects/{project.id}/stream",
        json={
            "answer": {"kind": "choice", "offer_id": OFFER_ID, "choice_id": "revise", "note": ""},
            "conversation_id": "s-waiting",
        },
        headers=await _headers(client, user.email),
    )
    assert response.status_code == 200, response.text[:300]
    assert "interject" not in response.text, (
        f"点选项被当成插话投进了收件箱 —— choice_id 就这么丢了：{response.text[:300]}"
    )
    assert delivered == [], "answer 路不走收件箱投递"
    assert len(executed) == 1, executed
    assert executed[0]["choice"] == {"offer_id": OFFER_ID, "choice_id": "revise"}
    assert executed[0]["message"] == "", "附言为空时 message 就是空串，不是编一句文案"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {"kind": "choice", "offer_id": OFFER_ID, "choice_id": "revise", "note": "理由"},
    {"kind": "text", "offer_id": OFFER_ID, "text": "同意"},
])
async def test_a_reply_with_nothing_to_answer_is_refused_loudly(
    paused_client, tmp_path, monkeypatch, answer,
) -> None:
    """卡片过期（没有停着的 pause）→ 409 带 code，不落消息、不投递、不开新轮。"""
    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)

    from app.services import harness_sessions, local_execution

    monkeypatch.setattr(
        harness_sessions.harness_session_manager, "paused_binding", lambda *_a, **_k: None)
    monkeypatch.setattr(
        harness_sessions.harness_session_manager, "is_occupied", lambda *_a, **_k: False)

    async def _never(*_a, **_k):
        raise AssertionError("不该走到执行层")

    monkeypatch.setattr(local_execution, "execute_local_turn", _never)
    monkeypatch.setattr(harness_sessions.harness_session_manager, "deliver", _never)

    response = await client.post(
        f"/api/v1/chat/projects/{project.id}/stream",
        json={
            "answer": answer,
            "conversation_id": "s-waiting",
        },
        headers=await _headers(client, user.email),
    )
    assert response.status_code == 409, response.text[:300]
    assert response.json()["detail"]["code"] == "no_pause_to_answer"
    rows = (await db.execute(
        select(SessionMessage).where(SessionMessage.session_id == "s-waiting")
    )).scalars().all()
    assert rows == [], "被拒的提交不许留下一条像是发出去了的消息"


@pytest.mark.asyncio
async def test_the_legacy_wire_shape_is_rejected_not_reinterpreted(
    paused_client, tmp_path,
) -> None:
    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)
    response = await client.post(
        f"/api/v1/chat/projects/{project.id}/stream",
        json={
            "message": "REVISE (re-run source_node with reviewer feedback)",
            "choice": {"offer_id": OFFER_ID, "choice_id": "revise"},
            "conversation_id": "s-waiting",
        },
        headers=await _headers(client, user.email),
    )
    assert response.status_code == 422, response.text[:300]


@pytest.mark.asyncio
async def test_a_blank_text_is_refused_at_the_door(paused_client, tmp_path) -> None:
    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)
    response = await client.post(
        f"/api/v1/chat/projects/{project.id}/stream",
        json={"answer": {"kind": "text", "text": "   "}, "conversation_id": "s-waiting"},
        headers=await _headers(client, user.email),
    )
    assert response.status_code == 422, response.text[:300]


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_offer", [True, False])
@pytest.mark.parametrize("kind", ["choice", "text"])
async def test_an_adopted_pause_keeps_the_question_identity(
    paused_client, tmp_path, monkeypatch, matching_offer, kind,
):
    from types import SimpleNamespace

    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)
    from app.services import harness_sessions, local_execution
    manager = harness_sessions.harness_session_manager
    adopted = SimpleNamespace(alive=True, paused=True,
        binding=_fake_binding(), offer_id=OFFER_ID)

    async def adopt(project_id, session_id, *, owner_user_id):
        assert (project_id, session_id, owner_user_id) == (str(project.id), "s-waiting", user.id)
        monkeypatch.setitem(manager._sessions, manager._key(project_id, session_id), adopted)
        return True

    monkeypatch.setattr(manager, "adopt_live_worker", adopt)

    async def available(*args, **kwargs):
        return None

    executed = []
    async def execute(_db, **kwargs):
        executed.append(kwargs)
        return {"reply": "", "run_id": "run_waiting", "status": "completed"}

    monkeypatch.setattr(harness_sessions, "assert_conversation_runtime_available", available)
    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    monkeypatch.setattr(local_execution, "retain_detached_execution", lambda task, **_: None)
    monkeypatch.setattr("app.api.v1.chat.LOCAL_SSE_KEEPALIVE_SECONDS", 0.01)
    supplied = OFFER_ID if matching_offer else "superseded-original-offer"
    response = await client.post(f"/api/v1/chat/projects/{project.id}/stream", json={
        "conversation_id": "s-waiting",
        "answer": {"kind": kind, "offer_id": supplied, **(
            {"choice_id": "approve", "note": ""} if kind == "choice" else {"text": "同意"}
        )},
    }, headers=await _headers(client, user.email))
    assert manager._sessions[manager._key(str(project.id), "s-waiting")] is adopted
    if matching_offer:
        assert response.status_code == 200, response.text[:500]
        assert len(executed) == 1
        assert executed[0]["answer_run_id"] == "run_waiting"
        if kind == "choice":
            assert executed[0]["choice"] == {"offer_id": OFFER_ID, "choice_id": "approve"}
            assert executed[0]["message"] == "", (
                "A choice must never become model text authorization"
            )
        else:
            assert executed[0]["text_offer_id"] == OFFER_ID
            assert executed[0]["message"] == "同意"
            assert executed[0]["choice"] is None
    else:
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "offer_superseded"
        assert executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_offer, detached", [(True, False), (True, True), (False, False)])
async def test_a_newer_failed_submission_cannot_hide_the_live_workers_question(
    paused_client, tmp_path, monkeypatch, matching_offer, detached,
):
    from types import SimpleNamespace

    from app.services.harness_sessions import harness_session_manager as manager
    from app.services.sessions import session_execution_view

    _, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path, RunStatus.FAILED.value)
    now = datetime.now(UTC)
    scope = dict(tenant_id="t", workspace_id="w", project_id=str(project.id), session_id="s-waiting")
    db.add(Run(id="run_newer", **scope, parent_run_id=None, status=RunStatus.FAILED.value,
               summary={}, started_at=now))
    db.add(ExecutionEvent(id="pause_1", **scope, run_id="run_waiting", sequence=1,
                          occurred_at=now, origin="harness", kind="run.paused", visibility="user",
                          adapter_version="test", payload={"prompt": "Review the original plan",
                          "offer": {"offer_id": OFFER_ID}, "pauseKind": "decision"}))
    await db.commit()
    projection = await db.scalar(select(SessionProjection).where(SessionProjection.session_id == "s-waiting"))
    live = SimpleNamespace(alive=True, paused=True, binding=_fake_binding(),
                           offer_id=OFFER_ID if matching_offer else "newer-unprojected-offer")
    key = manager._key(str(project.id), "s-waiting")
    if detached:
        async def adopt(project_id, session_id, *, owner_user_id):
            assert (project_id, session_id, owner_user_id) == (str(project.id), "s-waiting", user.id)
            monkeypatch.setitem(manager._sessions, key, live)
            return True

        monkeypatch.setattr("app.services.restart_resume.worker_presence", lambda *args: "live")
        monkeypatch.setattr(manager, "adopt_live_worker", adopt)
    else:
        monkeypatch.setitem(manager._sessions, key, live)
    run, status, view = await session_execution_view(db, user=user, project=project, session=projection)

    assert run.id == "run_waiting"
    assert status == RunStatus.WAITING_HUMAN.value
    if matching_offer:
        assert view["answer"]["via"] == "pause"
        assert view["answer"]["pause"]["offer"]["offer_id"] == OFFER_ID
    else:
        assert view["answer"]["via"] == "composer"
        assert "pause" not in view["answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_was_ingested", [True, False])
async def test_recovering_a_lost_old_question_preserves_the_session_and_closes_only_its_decision(
    paused_client, tmp_path, monkeypatch, pause_was_ingested,
):
    from app.api.v1.execution import get_runtime_tenant_id
    from app.schemas.session import ExecutionViewOut
    from app.services.harness_sessions import harness_session_manager as manager
    from app.services.sessions import PAUSE_ABANDONED, session_execution_view

    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path, RunStatus.FAILED.value)
    original = await db.get(Run, "run_waiting")
    original.summary = {"executionKernel": "formal_harness", "failure": {"code": "harness_transcript_ingest_failed"}}
    scope = dict(tenant_id="t", workspace_id="w", project_id=str(project.id), session_id="s-waiting")
    now = datetime.now(UTC)
    db.add(Run(id="run_newer", **scope, parent_run_id=None, status=RunStatus.FAILED.value,
               summary={}, started_at=now))
    original_offer = {"offer_id": OFFER_ID, "decision_id": "review-original"}
    if pause_was_ingested:
        db.add(ExecutionEvent(id="pause_1", **scope, run_id=original.id, sequence=1,
                              occurred_at=now, origin="harness", kind="run.paused", visibility="summary",
                              adapter_version="test", payload={"prompt": "Review the plan", "offer": original_offer}))
    db.add(ExecutionEvent(id="review_required", **scope, run_id=original.id, sequence=2,
                          occurred_at=now, origin="harness", kind="decision.required", visibility="summary",
                          adapter_version="test", payload={"decisionId": original_offer["decision_id"]}))
    for identity, run_id in (("review-original", original.id), ("review-other", "run_newer")):
        db.add(Decision(id=identity, **scope, run_id=run_id, status=DecisionStatus.PENDING,
                        subtype="review", prompt="Review the plan", authority_type="initiating_user",
                        authority_subjects=[user.id], required_approval_count=1,
                        action_set_version="v1", policy_snapshot_id="policy"))
    await db.commit()
    projection = await db.scalar(select(SessionProjection).where(SessionProjection.session_id == "s-waiting"))
    outputs = tmp_path / "worktree" / "result.txt"
    outputs.write_text("Existing scientific output")

    _, _, view = await session_execution_view(db, user=user, project=project, session=projection)
    public_view = ExecutionViewOut.model_validate(view).model_dump(by_alias=True)
    assert public_view["answer"]["via"] == "none"
    recovery_id = OFFER_ID if pause_was_ingested else "review_required"
    assert public_view["pauseRecovery"]["id"] == recovery_id

    async def no_run(*args, **kwargs):
        pytest.fail("Neither an old answer nor a recovery action may submit a new run")

    monkeypatch.setattr("app.services.local_execution.execute_local_turn", no_run)
    monkeypatch.setattr(manager, "turn", no_run)
    headers = await _headers(client, user.email)
    monkeypatch.setitem(app.dependency_overrides, get_runtime_tenant_id, lambda: "t")
    response = await client.post("/api/v1/decisions/review-original/responses", headers=headers, json={
        "choiceId": "approve", "expectedAcceptedResponseCount": 0,
    })
    assert response.status_code == 409 and response.json()["code"] == "pause_recovery_required"
    response = await client.post(f"/api/v1/chat/projects/{project.id}/stream", headers=headers, json={
        "conversation_id": "s-waiting", "answer": {"kind": "text", "text": "Approve"},
    })
    assert response.status_code == 409 and response.json()["detail"]["code"] == "pause_recovery_required"

    recover = f"/api/v1/projects/{project.id}/sessions/s-waiting/pause-recovery"
    response = await client.post(recover, headers=headers, json={"recoveryId": "stale-offer"})
    assert response.status_code == 409
    assert PAUSE_ABANDONED not in original.summary

    response = await client.post(recover, headers=headers, json={"recoveryId": recovery_id})
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "recovered", "runId": original.id}
    assert (await db.get(Decision, "review-original")).status == DecisionStatus.CANCELLED
    assert (await db.get(Decision, "review-other")).status == DecisionStatus.PENDING
    assert original.status == RunStatus.FAILED and PAUSE_ABANDONED in original.summary
    assert outputs.read_text() == "Existing scientific output"
    assert set((await db.scalars(select(Run.id))).all()) == {"run_waiting", "run_newer"}
    _, _, current = await session_execution_view(db, user=user, project=project, session=projection)
    assert current["answer"]["via"] == "composer" and "pauseRecovery" not in current
    response = await client.post(recover, headers=headers, json={"recoveryId": recovery_id})
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_text_reply_cannot_start_a_session_target_a_turn_or_answer_a_renewed_approval(
    paused_client, tmp_path, monkeypatch,
):
    from app.services.harness_sessions import harness_session_manager as manager

    client, db = paused_client
    user, project = await _seed_waiting_session(db, tmp_path)
    monkeypatch.setattr(manager, "paused_binding", lambda *_: _fake_binding())
    monkeypatch.setattr(manager, "paused_offer_id", lambda *_: "renewed")
    monkeypatch.setattr(manager, "paused_expired_offer_ids", lambda *_: (OFFER_ID,))
    headers = await _headers(client, user.email)

    async def send(offer_id=OFFER_ID, **context):
        return await client.post(
            f"/api/v1/chat/projects/{project.id}/stream",
            headers=headers,
            json={
                "answer": {"kind": "text", "text": "同意", "offer_id": offer_id},
                **context,
            },
        )

    session = {"conversation_id": "s-waiting"}
    orphan = await send()
    assert orphan.status_code == 409 and orphan.json()["detail"]["code"] == "no_pause_to_answer"
    expired = await send(**session)
    assert expired.status_code == 409 and expired.json()["detail"]["code"] == "approval_expired"
    target = await send(**session, target={"run_id": "run_waiting", "mode": "next"})
    assert target.status_code == 422
    assert (await send("  ", **session)).status_code == 422
    assert (await db.scalars(select(SessionProjection.session_id))).all() == ["s-waiting"]
    assert (await db.scalars(select(SessionMessage))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("summary_only", [False, True])
async def test_restored_capability_grants_never_become_numeric_research_shortcuts(
    paused_client, tmp_path, summary_only,
):
    from app.services.sessions import _pending_approval

    _, db = paused_client
    _, project = await _seed_waiting_session(db, tmp_path)
    run = await db.get(Run, "run_waiting")
    # A worker from an earlier release labelled these as waiting_human.
    payload = {
        "reason": "waiting_human", "prompt": "允许访问资料吗？",
        "offer": {"offer_id": OFFER_ID, "kind": "capability_grant"},
    }
    if summary_only:
        run.summary = {"pause": payload}
    else:
        db.add(ExecutionEvent(
            id="ask", run_id=run.id, tenant_id="t", workspace_id="w",
            session_id=run.session_id, project_id=str(project.id), sequence=1,
            occurred_at=datetime.now(UTC), origin="harness", kind="run.paused",
            visibility="user", adapter_version="test", payload=payload,
        ))
    await db.flush()
    pending = await _pending_approval(db, run=run, consult_history=True, live_offer_id=OFFER_ID)
    assert pending["kind"] == "permission"
