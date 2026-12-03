"""恢复资格按"现在还能不能接着跑"判，不按"当初怎么死的"判。

原判据要求 staleReason == 'app_server_restart' —— 只认一种死法。harness 子
进程被 kill / OOM 时标签对不上，于是明明恢复不了的 session 被拒绝恢复：
聊天端点已经 409 并把 recover 链接指给用户，用户点了却得到
session_not_recoverable（E2E v13 实测：9 个 MD 全跑完、数据在磁盘上，
卡在这里进不去汇总）。同一个事实两处各判各的，必然对不上。

本文件曾经全是 inspect.getsource 的**文本断言**，结果：判据函数的 import
写错了模块（local_execution 而非 harness_sessions），运行时必 ImportError，
而这些文本断言**全绿** —— 测的是"源码里写了这个词"，不是"这条路走得通"。
通过同一会话恢复入口验证，不新建会话或 Git 分支。
"""

import uuid

import pytest
from fastapi import HTTPException

from app.models.execution import Run, SessionProjection
from app.models.project import Project
from app.models.user import User
from app.services import sessions as sessions_service
from app.services.harness_sessions import HarnessSessionStaleError

_OMIT = object()

TENANT = "t1"


async def _fixture(db, *, stale_reason: str, execution_kernel="formal_harness"):
    """一个 stale 的 formal_harness session；**故意不给 git 基线**。

    资格门放行后紧接着就是 recovery_context_incomplete 检查 —— 用它当哨兵，
    可以在不建 Git 仓的前提下区分"被资格门拦下"和"资格门放行了"。
    """
    user = User(
        id=str(uuid.uuid4()),
        email=f"u-{uuid.uuid4().hex[:6]}",
        hashed_password="x",
        display_name="u",
        role="researcher",
        institution_id="ieit",
    )
    project = Project(
        id=str(uuid.uuid4()),
        name="p",
        owner_id=user.id,
    )
    session_id = str(uuid.uuid4())
    projection = SessionProjection(
        tenant_id=TENANT,
        workspace_id="w",
        project_id=str(project.id),
        session_id=session_id,
        initiating_user_id=user.id,
        title="s",
        created_by_user_id=user.id,
        lifecycle_status="active",
    )
    run = Run(
        id=str(uuid.uuid4()),
        tenant_id=TENANT,
        workspace_id="w",
        project_id=str(project.id),
        session_id=session_id,
        status="waiting_human",
        summary={
            **({} if execution_kernel is _OMIT else {"executionKernel": execution_kernel}),
            "staleReason": stale_reason,
            "resumable": False,
        },
    )
    db.add_all([user, project, projection, run])
    await db.flush()
    return user, project, session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("death", ["harness_process_gone", "app_server_restart", "oom", "unknown"])
async def test_lost_execution_reopens_the_same_session_without_a_git_fork(
    db_session, monkeypatch, death
):
    user, project, session_id = await _fixture(db_session, stale_reason=death)
    source = await db_session.get(SessionProjection, session_id)
    source.git_worktree_path = "/existing/research/worktree"
    source.git_branch = "session/existing"
    source.git_head_commit_sha = "a" * 40
    source.platform_context_snapshot = {"modelBackend": {"id": "selected-model"}}
    source.research_settings_snapshot = {"setting": "preserved"}
    original = (source.git_worktree_path, source.git_branch, source.git_head_commit_sha,
                source.platform_context_snapshot, source.research_settings_snapshot)

    async def gone(*args, **kwargs):
        raise HarnessSessionStaleError("worker was lost")
    monkeypatch.setattr("app.services.harness_sessions.assert_conversation_runtime_available", gone)
    resumed, abandoned = await sessions_service.resume_stale_session(
        db_session, user=user, project=project, session_id=session_id)
    assert resumed is source and resumed.session_id == session_id
    assert abandoned
    assert (resumed.git_worktree_path, resumed.git_branch, resumed.git_head_commit_sha,
            resumed.platform_context_snapshot, resumed.research_settings_snapshot) == original


@pytest.mark.asyncio
async def test_live_runtime_is_never_forked_or_abandoned(db_session, monkeypatch):
    user, project, session_id = await _fixture(db_session, stale_reason="app_server_restart")
    async def live(*args, **kwargs):
        return None
    monkeypatch.setattr("app.services.harness_sessions.assert_conversation_runtime_available", live)
    with pytest.raises(HTTPException) as caught:
        await sessions_service.resume_stale_session(
            db_session, user=user, project=project, session_id=session_id)
    assert caught.value.detail["code"] == "session_runtime_alive"


@pytest.mark.asyncio
async def test_probe_failure_cannot_mutate_the_session(db_session, monkeypatch):
    user, project, session_id = await _fixture(db_session, stale_reason="unknown")
    async def broken(*args, **kwargs):
        raise RuntimeError("probe broken")

    monkeypatch.setattr(
        "app.services.harness_sessions.assert_conversation_runtime_available", broken
    )
    with pytest.raises(RuntimeError, match="probe broken"):
        await sessions_service.resume_stale_session(
            db_session, user=user, project=project, session_id=session_id)
