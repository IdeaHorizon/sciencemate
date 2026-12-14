"""Wave 1 root-cause regressions for #1507, #1502, #1508, #1515, #1525."""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.main import _refuse_to_serve_where_the_data_is_not, stranded_by_root
from app.models.execution import SessionProjection
from app.models.model_backend import ModelBackendConfig
from app.models.user import User
from app.services import model_backends, remote_models, run_failures, sessions as sessions_service
from app.services.harness_sessions import (
    HarnessAnswerSupersededError,
    HarnessApprovalExpiredError,
    _ProjectHarnessSession,
)
from app.services.project_repository import GitProjectRepository, ProjectRepositoryError


# ── #1507: Windows Junction / nested workspaces & archived lifecycle ──────────


def test_stranded_by_root_supports_nested_workspaces_layout():
    configured = Path("/srv/data/project-worktrees")
    assert stranded_by_root(
        configured,
        [
            "/srv/data/project-worktrees/proj-1/workspaces/ws-a",
            "/srv/data/project-worktrees/proj-2/sess-legacy",
        ],
    ) == {}
    assert stranded_by_root(
        configured,
        [
            "/other/root/project-worktrees/proj-1/workspaces/ws-a",
            "/srv/data-old/project-worktrees/proj-1/workspaces/ws-b",
        ],
    ) == {
        "/other/root/project-worktrees": 1,
        "/srv/data-old/project-worktrees": 1,
    }


@pytest.mark.asyncio
async def test_boot_gate_accepts_symlinked_nested_workspace_and_rejects_wrong_root(
    db_engine, db_session, monkeypatch, tmp_path
):
    import app.database as database
    import app.services.project_repository as repo_mod

    data_root_dir = tmp_path / "c_drive" / "afs"
    repos_dir = data_root_dir / "project-repositories"
    wt_root = data_root_dir / "project-worktrees"
    d_drive_proj_wt = tmp_path / "d_drive" / "ScienceMate_data" / "project-worktrees" / "proj-junc"
    d_drive_proj_wt.mkdir(parents=True)
    wt_root.mkdir(parents=True)
    # Simulate a Windows Junction migrating one project's worktrees dir to D: drive
    os.symlink(d_drive_proj_wt, wt_root / "proj-junc")

    repo = GitProjectRepository(repos_dir, wt_root)
    def _setup_junction_repo() -> dict:
        repo.initialize_project(
            project_id="proj-junc",
            name="Junction Study",
            description=None,
            research_domain=None,
            owner_id="owner",
        )
        catalogue = repo.workspace_catalogue("proj-junc")
        catalogue.ensure()
        created_ws = catalogue.create(source_id="primary", title="Branch A")
        catalogue.bind("sess-junc", created_ws["id"])
        return created_ws

    ws = await repo_mod.run_in_repository_thread(_setup_junction_repo)

    db_session.add(
        SessionProjection(
            tenant_id="local-tenant",
            workspace_id="w1",
            project_id="proj-junc",
            session_id="sess-junc",
            title="Junction session",
            lifecycle_status="active",
            git_worktree_path=ws["path"],
        )
    )
    # Also verify lifecycle_status='archived' does not block startup even if archived_at is NULL
    db_session.add(
        SessionProjection(
            tenant_id="local-tenant",
            workspace_id="w1",
            project_id="proj-old",
            session_id="sess-arch",
            title="Archived legacy",
            lifecycle_status="archived",
            git_worktree_path="/nonexistent/old-root/proj-old/sess-arch",
        )
    )
    await db_session.commit()

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(database, "get_session_factory", lambda: factory)
    monkeypatch.setattr(repo_mod, "get_project_repository", lambda: repo)
    monkeypatch.setattr(settings, "platform_data_root", str(data_root_dir))
    monkeypatch.setattr(settings, "project_worktree_root", "")

    assert await _refuse_to_serve_where_the_data_is_not() == set()

    # Pointing PROJECT_WORKTREE_ROOT at a genuinely wrong root MUST still refuse startup.
    wrong_root = tmp_path / "wrong_root"
    wrong_root.mkdir()
    monkeypatch.setattr(settings, "project_worktree_root", str(wrong_root))
    with pytest.raises(RuntimeError, match="worktree"):
        await _refuse_to_serve_where_the_data_is_not()


# ── #1502: Governance commit on dirty primary worktree & checkpoint compat ────


def test_commit_main_files_succeeds_on_dirty_primary_worktree_without_breaking_checkpoint(
    tmp_path: Path,
):
    repo = GitProjectRepository(tmp_path / "repos", tmp_path / "worktrees")
    project = repo.initialize_project(
        project_id="proj-dirty",
        name="Fluid Study",
        description=None,
        research_domain=None,
        owner_id="owner",
    )
    session = repo.ensure_session_workspace(
        project_id="proj-dirty",
        session_id="sess-1",
        base_commit=project.head_commit,
        title="Run 1",
        created_by="owner",
    )
    repo_root = repo.project_path("proj-dirty")
    assert Path(session.path).resolve() == repo_root.resolve()

    # Active experiment writes untracked + modified + staged files in primary workspace
    exp_dir = repo_root / "experiments"
    exp_dir.mkdir(exist_ok=True)
    (exp_dir / "sim_running.log").write_text("step=100\n", encoding="utf-8")
    (exp_dir / "staged_result.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    repo._git(repo_root, "add", "--", "experiments/staged_result.csv")

    gov_commit = repo.commit_main_files(
        project_id="proj-dirty",
        expected_main_commit=project.head_commit,
        files={".research/orchestration/platform.yaml": "operation_mode: autonomous\n"},
        message="Update operation mode to continuous",
        operation_id="op-mode-1",
        actor_id="owner",
    )
    assert gov_commit != project.head_commit

    # Only the governance file entered the commit; experiment files remain untouched
    committed_files = repo._git(repo_root, "show", "--name-only", "--format=", gov_commit).splitlines()
    assert committed_files == [".research/orchestration/platform.yaml"]
    assert (exp_dir / "sim_running.log").read_text(encoding="utf-8") == "step=100\n"
    assert (exp_dir / "staged_result.csv").read_text(encoding="utf-8") == "x,y\n1,2\n"
    assert repo._git(repo_root, "status", "--porcelain", "--", ".research/orchestration/platform.yaml") == ""

    # Subsequent primary-workspace checkpoint with the pre-config head commit MUST succeed
    repo._git(repo_root, "reset", "HEAD", "--", "experiments/staged_result.csv")
    checkpoint = repo.checkpoint_session_workspace(
        project_id="proj-dirty",
        session_id="sess-1",
        node_type="experiment",
        run_id="run-1",
        run_status="completed",
        workspace_prefix="experiments",
        paths=["experiments/sim_running.log"],
        expected_head_commit=project.head_commit,
    )
    assert checkpoint.commit_sha
    assert checkpoint.commit_sha != gov_commit

    # Intervening platform commit does not cause spurious 409 on next governance commit
    gov_commit_2 = repo.commit_main_files(
        project_id="proj-dirty",
        expected_main_commit=gov_commit,
        files={".research/orchestration/platform.yaml": "operation_mode: assisted\n"},
        message="Switch back to assisted",
        operation_id="op-mode-2",
        actor_id="owner",
    )
    assert gov_commit_2 != checkpoint.commit_sha


def test_commit_main_files_still_rejects_foreign_head_advance(tmp_path: Path):
    repo = GitProjectRepository(tmp_path / "repos", tmp_path / "worktrees")
    project = repo.initialize_project(
        project_id="proj-foreign",
        name="Foreign Study",
        description=None,
        research_domain=None,
        owner_id="owner",
    )
    repo_root = repo.project_path("proj-foreign")
    (repo_root / "foreign.txt").write_text("outside edit\n", encoding="utf-8")
    repo._git(repo_root, "add", "foreign.txt")
    repo._git(
        repo_root,
        "-c", "user.name=Outsider",
        "-c", "user.email=outsider@example.com",
        "commit", "-m", "Manual outside commit",
    )
    with pytest.raises(ProjectRepositoryError, match="head changed"):
        repo.commit_main_files(
            project_id="proj-foreign",
            expected_main_commit=project.head_commit,
            files={".research/orchestration/platform.yaml": "operation_mode: autonomous\n"},
            message="Update mode",
            operation_id="op-foreign",
            actor_id="owner",
        )


# ── #1508: Remote inherited_backend_id resolution & legacy sync honesty ───────


@pytest.mark.asyncio
async def test_get_visible_backend_resolves_inherited_desktop_id_on_personal_remote(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "remote_runtime_token", "secret-remote-token")
    user = User(
        id=str(uuid4()),
        email="owner@local",
        hashed_password="x",
        display_name="Owner",
        role="admin",
    )
    db_session.add(user)
    desktop_id = str(uuid4())
    remote_row = ModelBackendConfig(
        id=str(uuid4()),
        display_name="Qwen Flash",
        provider="openai_compatible",
        model="qwen3.8-flash-next",
        base_url="http://example.invalid/v1",
        scope_kind="personal",
        scope_id=user.id,
        credential_source="encrypted",
        encrypted_api_key="enc",
        is_enabled=True,
        created_by_user_id=user.id,
        inherited_from_desktop=user.id,
        inherited_backend_id=desktop_id,
    )
    db_session.add(remote_row)
    await db_session.commit()

    resolved = await model_backends.get_visible_backend(db_session, user, desktop_id)
    assert resolved.id == remote_row.id

    # Disabled backend is rejected cleanly when switching session model
    remote_row.is_enabled = False
    await db_session.commit()
    session = SessionProjection(
        session_id="sess-m1",
        project_id="proj-m1",
        model_backend_id=remote_row.id,
    )
    with pytest.raises(HTTPException) as exc_info:
        await sessions_service.set_session_model_backend(
            db_session, user=user, session=session, backend_id=desktop_id
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_ensure_desktop_defaults_reports_legacy_defaults_only_on_422(monkeypatch):
    from app.services import other_homes, remote_servers
    from app.services.remote_models import DesktopModels, InheritedModel

    remote_models.clear_delivered()
    monkeypatch.setattr(settings, "remote_runtime_token", "")
    monkeypatch.setattr("app.assembly.owns_personal_model_settings", lambda: True)

    desktop_uid = uuid4()
    b1, b2 = uuid4(), uuid4()
    bundle = DesktopModels(
        source_desktop_id=desktop_uid,
        models=[
            InheritedModel(
                source_backend_id=b1,
                provider="deepseek",
                display_name="Default",
                model="deepseek-chat",
                roles=["reasoning"],
                default_for_roles=["reasoning"],
            ),
            InheritedModel(
                source_backend_id=b2,
                provider="deepseek",
                display_name="Secondary",
                model="deepseek-v4-pro",
                roles=["reasoning"],
                default_for_roles=[],
            ),
        ],
    )

    class _FakeDb:
        async def commit(self): return None

    class _FakeCtx:
        async def __aenter__(self): return _FakeDb()
        async def __aexit__(self, *a): return False

    async def _fake_user(_db):
        return User(id=str(desktop_uid), email="u@local", hashed_password="x", display_name="u")

    async def _fake_bundle(_db, _user):
        return bundle

    calls = []

    async def _fake_ask(_server_id, _method, _path, *, json):
        calls.append(json)
        if any("default_for_roles" in m for m in json["models"]):
            raise other_homes.ThereIsNoSuchHomeError("legacy", en="legacy", status=422)
        return {"ok": True}

    monkeypatch.setattr("app.database.get_session_factory", lambda: (lambda: _FakeCtx()))
    monkeypatch.setattr("app.auth.implicit_local_user", _fake_user)
    monkeypatch.setattr(remote_models, "desktop_defaults", _fake_bundle)
    monkeypatch.setattr(remote_servers, "ask", _fake_ask)

    result = await remote_models.ensure_desktop_defaults("srv-legacy")
    assert result == "legacy_defaults_only"
    assert len(calls) == 2
    assert len(calls[1]["models"]) == 1
    remote_models.clear_delivered("srv-legacy")


# ── #1525: Expired approval offer vs superseded offer classification ──────────


@pytest.mark.asyncio
async def test_harness_session_distinguishes_expired_offer_from_superseded_offer():
    from app.services.harness_sessions import AppRunBinding

    session = _ProjectHarnessSession(
        project_id="proj-1",
        session_id="sess-1",
        owner_user_id="user-1",
        platform_context_hash="hash-1",
        process=None,
        stderr_task=None,
        provider_secrets=(),
    )
    binding = AppRunBinding(
        user_id="user-1",
        conversation_id="sess-1",
        run_id="run-1",
        session_id="sess-1",
    )
    session.binding = binding
    await session._apply_result_pause(
        {
            "status": "paused",
            "pause_id": "call-1",
            "pause_event": {
                "pending_tool_call_id": "call-1",
                "question": "确认取消作业？",
                "offer": {"offer_id": "offer-v2"},
                "metadata": {
                    "approval_renewal_reason": "approval_expired",
                    "approval_renewed_from_offer_ids": ["offer-v1"],
                },
            },
        }
    )
    assert session.offer_id == "offer-v2"
    assert session.expired_offer_ids == ("offer-v1",)

    # Answering the expired offer raises HarnessApprovalExpiredError (code=approval_expired)
    with pytest.raises(HarnessApprovalExpiredError) as expired_exc:
        await session.answer(
            binding=binding,
            answer="approve",
            choice={"offer_id": "offer-v1", "choice_id": "approve"},
            on_progress=lambda _e: None,
            on_protocol_event=lambda _e: None,
        )
    failure = run_failures.describe(expired_exc.value, lang="zh")
    assert failure.code == "approval_expired"
    assert "新" not in failure.body

    # Answering a genuinely unrelated offer still raises HarnessAnswerSupersededError
    with pytest.raises(HarnessAnswerSupersededError):
        await session.answer(
            binding=binding,
            answer="approve",
            choice={"offer_id": "offer-unrelated", "choice_id": "approve"},
            on_progress=lambda _e: None,
            on_protocol_event=lambda _e: None,
        )


# ── #1515: Multiplexed WebSocket event bus (/api/v1/events/ws) ────────────────


def test_multiplexed_events_ws_streams_local_run_and_cleans_up(monkeypatch, tmp_path):
    from datetime import UTC, datetime
    from threading import Event

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from starlette.testclient import TestClient

    from app.database import Base
    from app.main import app
    from app.models.execution import ExecutionEvent, Run
    from app.models.project import Project
    from app.models.user import User

    db_file = tmp_path / "ws_test.sqlite"
    sync_engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(sync_engine)
    user_id = str(uuid4())
    proj_id = str(uuid4())
    with sessionmaker(bind=sync_engine)() as sdb:
        user = User(
            id=user_id,
            email="dev@research-platform.local",
            hashed_password="x",
            display_name="Dev",
            role="admin",
        )
        proj = Project(id=proj_id, name="WS Proj", owner_id=user_id)
        sess = SessionProjection(
            tenant_id=settings.runtime_tenant_id,
            workspace_id="w-ws",
            project_id=proj_id,
            session_id="s-ws",
            title="WS Session",
            created_by_user_id=user_id,
            initiating_user_id=user_id,
        )
        run = Run(
            id="r-ws",
            tenant_id=settings.runtime_tenant_id,
            workspace_id="w-ws",
            project_id=proj_id,
            session_id="s-ws",
            node_type="_orchestrator",
            status="completed",
        )
        ev = ExecutionEvent(
            id="ev-ws-1",
            tenant_id=settings.runtime_tenant_id,
            workspace_id="w-ws",
            project_id=proj_id,
            session_id="s-ws",
            run_id="r-ws",
            sequence=1,
            origin="app_command",
            kind="run.started",
            visibility="summary",
            payload={},
            occurred_at=datetime.now(UTC),
            adapter_version="v1",
        )
        sdb.add_all([user, proj, sess, run, ev])
        sdb.commit()
    sync_engine.dispose()

    from sqlalchemy.ext.asyncio import create_async_engine

    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr("app.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(settings, "profile", "personal")

    # TestClient cancels its WebSocket task immediately after sending disconnect.
    # Let the ASGI handler finish closing its DB sessions before that cancellation
    # can race aiosqlite's worker shutdown and hang the entire test process.
    disconnected = Event()

    async def observe_shutdown(scope, receive, send):
        try:
            await app(scope, receive, send)
        finally:
            if scope["type"] == "websocket":
                disconnected.set()
            elif scope["type"] == "lifespan":
                await async_engine.dispose()

    with TestClient(observe_shutdown) as client:
        with client.websocket_connect("/api/v1/events/ws") as ws:
            try:
                ws.send_json({
                    "op": "subscribe",
                    "subId": "sub-1",
                    "projectId": proj_id,
                    "sessionId": "s-ws",
                    "runId": "r-ws",
                    "afterSequence": 0,
                    "language": "zh",
                })
                f1 = ws.receive_json()
                f2 = ws.receive_json()
                assert f1["subId"] == "sub-1" and f1["type"] == "execution"
                assert f1["data"]["id"] == "ev-ws-1"
                assert f2["subId"] == "sub-1" and f2["type"] == "end"
                assert f2["data"]["status"] == "completed"
                ws.send_json({"op": "unsubscribe", "subId": "sub-1"})
            finally:
                ws.close()
                assert disconnected.wait(timeout=10), "WebSocket handler did not exit on disconnect"
