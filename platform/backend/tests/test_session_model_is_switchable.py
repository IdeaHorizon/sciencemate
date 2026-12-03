"""Mutable model selection is separate from immutable worker/project context."""

import pytest
from fastapi import HTTPException

from app.models.execution import SessionProjection
from app.models.model_backend import ModelBackendConfig
from app.models.project import Project
from app.models.user import User
from app.schemas.session import SessionUpdate
from app.services import sessions as sessions_service


def _backend(backend_id: str, *, name: str, model: str) -> ModelBackendConfig:
    return ModelBackendConfig(
        id=backend_id,
        display_name=name,
        provider="deepseek",
        model=model,
        base_url="http://gateway/v1",
        scope_kind="institution",
        scope_id="ieit",
        credential_source="environment",
    )


def _session(backend: ModelBackendConfig, project: Project) -> SessionProjection:
    return SessionProjection(
        session_id="s1",
        project_id=str(project.id),
        model_backend_id=backend.id,
        platform_context_snapshot=sessions_service.build_platform_context_snapshot(
            project=project, session=None
        ),
    )


class _DB:
    async def flush(self) -> None:
        return None


@pytest.fixture
def fixtures():
    project = Project(id="p1", name="P")
    old = _backend("old", name="DeepSeek (environment)", model="deepseek-chat")
    new = _backend("new", name="DeepSeek · node20", model="deepseek-v4-pro")
    user = User(
        id="u1", email="u", hashed_password="x", display_name="u",
        role="researcher", institution_id="ieit",
    )
    return project, old, new, user


@pytest.mark.asyncio
async def test_switching_changes_selection_without_mutating_worker_context(monkeypatch, fixtures):
    project, old, new, user = fixtures
    session = _session(old, project)
    original_context = dict(session.platform_context_snapshot)
    monkeypatch.setattr(
        sessions_service, "get_visible_backend",
        lambda db, u, backend_id: _resolve({"old": old, "new": new}, backend_id),
    )

    returned = await sessions_service.set_session_model_backend(
        _DB(), user=user, session=session, backend_id="new"
    )

    assert returned.id == "new"
    assert session.model_backend_id == "new"
    assert session.platform_context_snapshot == original_context
    assert "modelBackend" not in session.platform_context_snapshot


@pytest.mark.asyncio
async def test_a_backend_outside_your_scope_is_refused(monkeypatch, fixtures):
    project, old, _new, user = fixtures
    session = _session(old, project)
    monkeypatch.setattr(
        sessions_service, "get_visible_backend",
        lambda db, u, backend_id: _resolve({"old": old}, backend_id),
    )

    with pytest.raises(HTTPException):
        await sessions_service.set_session_model_backend(
            _DB(), user=user, session=session, backend_id="someone-elses"
        )
    assert session.model_backend_id == "old"


def test_the_update_schema_carries_the_field():
    """PATCH 的载荷里得真有这个字段，否则前端发了也进不来。"""
    assert "model_backend_id" in SessionUpdate.model_fields


async def _resolve(catalog, backend_id):
    backend = catalog.get(backend_id)
    if backend is None:
        raise HTTPException(status_code=404, detail="Model backend not found")
    return backend


def test_models_do_not_participate_in_worker_identity():
    from app.services.harness_sessions import _snapshot_hash

    old = {"project": {"id": "p"}, "modelBackend": {"id": "old", "model": "old-model"}}
    new = {**old, "modelBackend": {"id": "new", "model": "new-model"}}
    assert _snapshot_hash(old) == _snapshot_hash(new)
    assert _snapshot_hash(old) != _snapshot_hash({**old, "project": {"id": "other"}})


def test_incompatible_runtime_waits_for_active_work_then_replaces_only_the_idle_worker():
    from app.services.harness_sessions import worker_context_decision

    assert worker_context_decision(same_context=True, conversation_in_flight=True,
                                   runtime_compatible=False) == "defer"
    assert worker_context_decision(same_context=True, conversation_in_flight=False,
                                   runtime_compatible=False) == "respawn"
    assert worker_context_decision(same_context=True, conversation_in_flight=True,
                                   runtime_compatible=True) == "reuse"
