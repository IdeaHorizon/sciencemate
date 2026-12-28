"""Scope changes and restarts must not silently authorize a replacement directory."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.execution import RunAttempt
from app.models.resource import ProjectResource
from app.services import harness_sessions as hs
from app.services.harness_contract import sandbox_module
from app.services.local_execution import (
    AutonomyPolicy,
    _freeze_attempt_sandbox_manifest,
    _resource_sandbox_mounts,
)
from tests.test_the_attempt_can_read_the_harness import _a_frozen_attempt


def _session(sid):
    return hs._ProjectHarnessSession(
        project_id="p",
        session_id=sid,
        owner_user_id="u",
        platform_context_hash=None,
        process=SimpleNamespace(returncode=None),
        stderr_task=None,
        provider_secrets=(),
        model_binding_scope="request",
    )


@pytest.mark.asyncio
async def test_idle_old_worker_is_replaced_only_when_new_mount_identity_is_needed(monkeypatch):
    manager = hs.HarnessSessionManager()
    old, new = _session("s"), _session("s")
    manager._sessions[manager._key("p", "s")] = old
    old.terminate = AsyncMock()
    old._rpc_locked = AsyncMock(return_value={"type": "status", "sandbox_protocol_version": 2})
    assert await hs._probe_worker_status(old)
    assert not old.supports_mount_identity
    new._rpc_locked = AsyncMock(
        return_value={
            "type": "status",
            "sandbox_protocol_version": 2,
            "supports_mount_identity": True,
        }
    )
    assert await hs._probe_worker_status(new)
    assert new.supports_mount_identity
    monkeypatch.setattr(hs, "read_worker_activity", lambda *_: None)
    manager._new_session = AsyncMock(return_value=new)
    params = dict(
        user=SimpleNamespace(id="u"),
        project_id="p",
        session_id="s",
        role_bindings={hs.REASONING_ROLE: object()},
        platform_context_snapshot=None,
        on_progress=None,
        on_protocol_event=None,
    )
    assert await manager._get_or_create(**params) is old
    old.paused = True
    with pytest.raises(hs.HarnessSessionError, match="answer"):
        await manager._get_or_create(**params, require_mount_identity=True)
    old.paused = False
    old.inflight_request_id = "running"
    assert await manager._get_or_create(**params, require_mount_identity=True) is old
    old.terminate.assert_not_called()
    old.inflight_request_id = ""
    assert await manager._get_or_create(**params, require_mount_identity=True) is new
    assert await manager._get_or_create(**params, require_mount_identity=True) is new
    old.terminate.assert_awaited_once()
    manager._new_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_does_not_bind_a_new_disk_at_the_old_dataset_path(
    db_session,
    tmp_path,
    monkeypatch,
):
    sandbox = sandbox_module()
    drive = tmp_path / "dataset"
    drive.mkdir()
    _, context = await _a_frozen_attempt(db_session, tmp_path)
    resource = ProjectResource(
        tenant_id=context.tenant_id,
        project_id=context.project_id,
        resource_type="dataset",
        name="measurements",
        provider="local",
        workspace_binding="data",
    )
    db_session.add(resource)
    policy = {"data": {"path": str(drive), "mode": "ro"}}
    monkeypatch.setattr(settings, "sandbox_mount_bindings", policy)
    await db_session.flush()
    _, attempt = await _freeze_attempt_sandbox_manifest(
        db_session, context=context, operation_id="b"
    )
    await db_session.commit()
    frozen = sandbox.parse_manifest(attempt.sandbox_manifest)
    assert dict(frozen.mount_ids)[str(drive)] == sandbox.mount_identity(drive)
    (drive / "more.csv").write_text("measurement")
    _, again = await _freeze_attempt_sandbox_manifest(db_session, context=context, operation_id="c")
    assert attempt.id == again.id
    drive.rename(tmp_path / "old-drive")
    drive.mkdir()
    with pytest.raises(sandbox.SandboxContractError, match="changed"):
        await _freeze_attempt_sandbox_manifest(db_session, context=context, operation_id="d")
    assert attempt.sandbox_manifest_hash == frozen.sha256
    policy["data"]["identity"] = dict(frozen.mount_ids)[str(drive)]
    with pytest.raises(RuntimeError, match="changed"):
        _resource_sandbox_mounts(resource)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_lease", [True, False])
async def test_restart_and_revocation_isolate_a_replaced_drive(db_session, tmp_path, empty_lease):
    import platform_runtime

    sandbox = sandbox_module()
    manager = hs.HarnessSessionManager()
    sessions = {}
    for sid in ("damaged", "healthy"):
        path = tmp_path / sid
        path.mkdir()
        manifest = sandbox.SandboxManifest(
            attempt_id=uuid4().hex,
            run_id="run-" + sid,
            mounts=((str(path), "ro"),),
            mount_ids=((str(path), sandbox.mount_identity(path)),),
            authorized_risk_classes=("compute",),
            backend="seatbelt",
            ceiling=sandbox.SandboxCeiling.from_environment(),
        )
        binding = hs.AppRunBinding(
            "u",
            sid,
            manifest.run_id,
            sid,
            manifest.attempt_id,
            manifest.canonical_payload(),
            manifest.sha256,
        )
        db_session.add(
            RunAttempt(
                id=manifest.attempt_id,
                tenant_id="tenant",
                workspace_id="w",
                project_id="p",
                session_id=sid,
                run_id=manifest.run_id,
                attempt_no=1,
                status="running",
                sandbox_manifest=manifest.canonical_payload(),
                sandbox_manifest_hash=manifest.sha256,
            )
        )
        session = _session(sid)
        session.supports_mount_identity = True
        hs._restore_binding_from_activity(
            session,
            SimpleNamespace(
                state="working",
                declared="working",
                turn_id="turn-" + sid,
                app_binding=asdict(binding),
            ),
        )
        session.deliver = AsyncMock()
        session.sync_scope = AsyncMock()
        sessions[sid] = manager._sessions[manager._key("p", sid)] = session
    if empty_lease:
        db_session.add(
            RunAttempt(
                tenant_id="tenant",
                workspace_id="w",
                project_id="p",
                session_id="healthy",
                run_id="run-healthy",
                attempt_no=2,
                status="leased",
            )
        )
    await db_session.commit()
    previous = sessions["healthy"].binding
    (tmp_path / "damaged").rename(tmp_path / "unmounted")
    (tmp_path / "damaged").mkdir()
    updated = await manager.broadcast_autonomy("p", AutonomyPolicy(mode="assisted"), db=db_session)
    assert updated == ["healthy"]
    sessions["damaged"].sync_scope.assert_not_called()
    sessions["damaged"].deliver.assert_awaited_once_with(
        kind="stop",
        text="sandbox_mount_changed",
        run_id="run-damaged",
    )
    healthy = sessions["healthy"]
    healthy.sync_scope.assert_awaited_once_with(include_binding=True)
    assert healthy.binding.sandbox_attempt_id != previous.sandbox_attempt_id
    rows = list(
        await db_session.scalars(
            select(RunAttempt)
            .where(RunAttempt.session_id == "healthy")
            .order_by(RunAttempt.attempt_no)
        )
    )
    assert [row.status for row in rows] == ["released"] * (1 + empty_lease) + ["leased"]
    assert rows[-1].sandbox_manifest["mounts"] == rows[0].sandbox_manifest["mounts"]
    worker = SimpleNamespace(
        state=SimpleNamespace(session_id="healthy", project_id="p"),
        _operation_active=True,
        _authorized_risk_classes=["compute"],
        _autonomy_mode="assisted",
        declare_authorization=lambda allowed, mode: setattr(
            worker, "_authorized_risk_classes", allowed
        ),
    )
    platform_runtime._apply_request_scope(
        worker,
        {
            "app_binding": asdict(healthy.binding),
            "authorized_risk_classes": [],
            "autonomy_mode": "assisted",
        },
    )
    assert worker._authorized_risk_classes == []
    assert worker.state.sandbox_manifest_hash == rows[-1].sandbox_manifest_hash
