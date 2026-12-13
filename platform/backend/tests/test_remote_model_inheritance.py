"""One desktop default, scoped remote credentials, and explicit remote overrides."""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.auth import get_current_user, implicit_local_user
from app.config import settings
from app.main import app
from app.models.model_backend import ModelBackendConfig
from app.services import model_backends, remote_models, remote_servers


@pytest.fixture(autouse=True)
def bridge_enabled(monkeypatch):
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    remote_models._delivered.clear()


def bundle(source=None, backend=None, **changes):
    return remote_models.DesktopModels(
        source_desktop_id=source or uuid4(),
        models=[
            {
                "source_backend_id": backend or uuid4(),
                "provider": "openai_compatible",
                "display_name": "App default",
                "model": "example-model",
                "base_url": "https://provider.example.test/v1",
                "api_key": "test-model-credential",
                "context_window_tokens": 128000,
                "roles": ["reasoning"],
                **changes,
            }
        ],
    )


async def selected(db, user):
    return await model_backends.select_effective_backend(db, user, role="reasoning")


@pytest.mark.asyncio
async def test_an_empty_remote_inherits_the_actual_default_and_encrypts_its_key(db_session):
    user = await implicit_local_user(db_session)
    data = bundle()
    await remote_models.apply_desktop_defaults(db_session, user, data)
    model = await selected(db_session, user)
    assert model.model == "example-model" and model.context_window_tokens == 128000
    assert model.inherited_from_desktop == str(data.source_desktop_id)
    assert model.encrypted_api_key != "test-model-credential"
    assert model_backends.resolved_api_key(model) == "test-model-credential"
    await remote_models.apply_desktop_defaults(db_session, user, data)
    assert (await selected(db_session, user)).id == model.id
    assert await db_session.scalar(select(func.count()).select_from(ModelBackendConfig)) == 1


@pytest.mark.asyncio
async def test_rotation_and_model_changes_update_the_source_identity_without_duplicate_rows(
    db_session,
):
    user = await implicit_local_user(db_session)
    data = bundle()
    await remote_models.apply_desktop_defaults(db_session, user, data)
    old = await selected(db_session, user)
    old.last_probe_ok = True
    identity = old.id
    changed = bundle(
        data.source_desktop_id,
        data.models[0].source_backend_id,
        model="next-model",
        api_key="rotated-model-key",
    )
    await remote_models.apply_desktop_defaults(db_session, user, changed)
    current = await selected(db_session, user)
    assert current.id == identity and current.model == "next-model"
    assert model_backends.resolved_api_key(current) == "rotated-model-key"
    assert current.last_probe_ok is None


@pytest.mark.asyncio
async def test_a_remote_owned_default_is_preserved(db_session):
    user = await implicit_local_user(db_session)
    own = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="openai_compatible",
        display_name="Remote choice",
        model="remote-model",
        base_url="https://remote.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("remote-owned-key"),
        created_by_user_id=user.id,
    )
    db_session.add(own)
    await db_session.flush()
    await model_backends.set_effective_default(db_session, user, own)
    await remote_models.apply_desktop_defaults(db_session, user, bundle())
    assert (await selected(db_session, user)).id == own.id
    assert model_backends.resolved_api_key(own) == "remote-owned-key"


@pytest.mark.asyncio
async def test_explicit_remote_edits_take_ownership_instead_of_being_overwritten(db_session):
    from app.api.v1.settings import ModelBackendUpdate, update_model_backend

    user = await implicit_local_user(db_session)
    data = bundle()
    await remote_models.apply_desktop_defaults(db_session, user, data)
    own = await selected(db_session, user)
    await update_model_backend(
        own.id, ModelBackendUpdate(display_name="My remote configuration"), user, db_session, "en"
    )
    assert own.inherited_from_desktop is None
    await remote_models.apply_desktop_defaults(
        db_session,
        user,
        bundle(
            data.source_desktop_id,
            data.models[0].source_backend_id,
            api_key="different-desktop-key",
        ),
    )
    assert own.display_name == "My remote configuration"
    assert model_backends.resolved_api_key(own) == "test-model-credential"


@pytest.mark.asyncio
async def test_revocation_clears_credentials_and_keeps_historical_model_identity(db_session):
    user = await implicit_local_user(db_session)
    data = bundle()
    await remote_models.apply_desktop_defaults(db_session, user, data)
    model = await selected(db_session, user)
    await remote_models.apply_desktop_defaults(
        db_session,
        user,
        remote_models.DesktopModels(source_desktop_id=data.source_desktop_id, models=[]),
    )
    assert await selected(db_session, user) is None
    assert await db_session.get(ModelBackendConfig, model.id) is not None
    assert model.encrypted_api_key is None and not model.is_enabled


@pytest.mark.asyncio
async def test_import_endpoint_requires_the_runtime_device_token(client, db_session, monkeypatch):
    user = await implicit_local_user(db_session)
    await db_session.commit()

    async def current_user():
        return user

    app.dependency_overrides[get_current_user] = current_user
    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "remote_runtime_token", "test-runtime-device-token")
    data = remote_models._wire(bundle())
    rejected = await client.post("/api/v1/remote-runtime/models", json=data)
    assert rejected.status_code == 401
    accepted = await client.post(
        "/api/v1/remote-runtime/models",
        json=data,
        headers={"Authorization": "Bearer test-runtime-device-token"},
    )
    assert accepted.status_code == 200, accepted.text
    assert "test-model-credential" not in accepted.text


@pytest.mark.asyncio
async def test_delivery_tracks_current_desktop_defaults_and_key_rotation(db_session, monkeypatch):
    user = await implicit_local_user(db_session)
    data = bundle()
    await remote_models.apply_desktop_defaults(db_session, user, data)
    model = await selected(db_session, user)
    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "remote_runtime_token", "")
    remote_models._delivered.clear()
    delivered = []

    async def ask(server, method, path, **kwargs):
        delivered.append(kwargs["json"])
        return {"state": "synchronized"}

    monkeypatch.setattr(remote_servers, "ask", ask)
    server = "remote:" + str(uuid4())
    assert await remote_models.ensure_desktop_defaults(server) == "synchronized"
    assert await remote_models.ensure_desktop_defaults(server) == "current"
    assert len(delivered) == 1
    model.encrypted_api_key = model_backends.encrypt_api_key("rotated-source-key")
    await db_session.commit()
    await remote_models.ensure_desktop_defaults(server)
    assert delivered[-1]["models"][0]["api_key"] == "rotated-source-key"
    assert len(delivered) == 2


@pytest.mark.asyncio
async def test_shared_backends_and_headless_runtimes_never_export_models(monkeypatch):
    monkeypatch.setattr(settings, "profile", "org")
    assert await remote_models.ensure_desktop_defaults("remote:unused") == "not_applicable"
    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "remote_runtime_token", "device")
    assert await remote_models.ensure_desktop_defaults("remote:unused") == "not_applicable"


@pytest.mark.asyncio
async def test_model_role_conflicts_are_rejected_without_partial_writes(db_session):
    user = await implicit_local_user(db_session)
    data = bundle()
    data.models.append(data.models[0].model_copy(update={"source_backend_id": uuid4()}))
    with pytest.raises(HTTPException, match="422"):
        await remote_models.apply_desktop_defaults(db_session, user, data)
    assert await db_session.scalar(select(func.count()).select_from(ModelBackendConfig)) == 0


@pytest.mark.asyncio
async def test_multiple_ready_personal_models_sync_and_preserve_single_role_default(db_session):
    user = await implicit_local_user(db_session)
    first = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="openai_compatible",
        display_name="deepseek-v4.1-flash",
        model="deepseek-v4.1-flash",
        base_url="https://flash.example.test/v1",
        roles=["reasoning", "visual_review"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("flash-key"),
        created_by_user_id=user.id,
        last_probe_ok=True,
    )
    second = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="deepseek",
        display_name="zju-deepseek-v4-pro",
        model="deepseek-v4-pro",
        base_url="https://zju.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("zju-key"),
        created_by_user_id=user.id,
        last_probe_ok=True,
    )
    disabled = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="deepseek",
        display_name="disabled-model",
        model="deepseek-chat",
        base_url="https://disabled.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("disabled-key"),
        is_enabled=False,
        created_by_user_id=user.id,
    )
    org_provided = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="openai_compatible",
        display_name="org-shared",
        model="org-model",
        base_url="https://org.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("org-key"),
        provided_by_connection="org-conn-1",
        created_by_user_id=user.id,
    )
    db_session.add_all([first, second, disabled, org_provided])
    await db_session.flush()
    await model_backends.set_effective_default(db_session, user, first, role="reasoning")
    await model_backends.set_effective_default(db_session, user, first, role="visual_review")

    exported = await remote_models.desktop_defaults(db_session, user)
    by_name = {item.display_name: item for item in exported.models}
    assert set(by_name) == {"deepseek-v4.1-flash", "zju-deepseek-v4-pro"}
    assert by_name["deepseek-v4.1-flash"].default_for_roles == ["reasoning", "visual_review"]
    assert by_name["zju-deepseek-v4-pro"].roles == ["reasoning"]
    assert by_name["zju-deepseek-v4-pro"].default_for_roles == []


@pytest.mark.asyncio
async def test_remote_applies_full_personal_catalog_and_switches_defaults_without_revoking_peers(
    db_session,
):
    user = await implicit_local_user(db_session)
    desktop_id = uuid4()
    flash_id = uuid4()
    pro_id = uuid4()
    catalog_v1 = remote_models.DesktopModels(
        source_desktop_id=desktop_id,
        models=[
            {
                "source_backend_id": flash_id,
                "provider": "openai_compatible",
                "display_name": "deepseek-v4.1-flash",
                "model": "deepseek-v4.1-flash",
                "base_url": "https://flash.example.test/v1",
                "api_key": "flash-key",
                "context_window_tokens": 128000,
                "roles": ["reasoning", "visual_review"],
                "default_for_roles": ["reasoning", "visual_review"],
            },
            {
                "source_backend_id": pro_id,
                "provider": "deepseek",
                "display_name": "zju-deepseek-v4-pro",
                "model": "deepseek-v4-pro",
                "base_url": "https://zju.example.test/v1",
                "api_key": "zju-key",
                "context_window_tokens": 128000,
                "roles": ["reasoning"],
                "default_for_roles": [],
            },
        ],
    )
    result = await remote_models.apply_desktop_defaults(db_session, user, catalog_v1)
    assert result == {"state": "synchronized", "models": 2}
    visible = await model_backends.list_visible_backends(db_session, user)
    by_name = {row.display_name: row for row in visible}
    assert set(by_name) == {"deepseek-v4.1-flash", "zju-deepseek-v4-pro"}
    assert model_backends.backend_status(by_name["zju-deepseek-v4-pro"]) == "ready"
    assert (await selected(db_session, user)).id == by_name["deepseek-v4.1-flash"].id

    # Changing the desktop default to pro moves reasoning default while keeping flash enabled.
    catalog_v2 = remote_models.DesktopModels(
        source_desktop_id=desktop_id,
        models=[
            catalog_v1.models[0].model_copy(update={"default_for_roles": ["visual_review"]}),
            catalog_v1.models[1].model_copy(update={"default_for_roles": ["reasoning"]}),
        ],
    )
    await remote_models.apply_desktop_defaults(db_session, user, catalog_v2)
    assert (await selected(db_session, user)).id == by_name["zju-deepseek-v4-pro"].id
    assert by_name["deepseek-v4.1-flash"].is_enabled is True
    assert model_backends.resolved_api_key(by_name["deepseek-v4.1-flash"]) == "flash-key"

    # Removing pro from the desktop catalog revokes only pro, keeping flash active.
    catalog_v3 = remote_models.DesktopModels(
        source_desktop_id=desktop_id,
        models=[
            catalog_v1.models[0].model_copy(
                update={"default_for_roles": ["reasoning", "visual_review"]}
            )
        ],
    )
    await remote_models.apply_desktop_defaults(db_session, user, catalog_v3)
    assert by_name["zju-deepseek-v4-pro"].is_enabled is False
    assert by_name["zju-deepseek-v4-pro"].encrypted_api_key is None
    assert by_name["deepseek-v4.1-flash"].is_enabled is True
    assert (await selected(db_session, user)).id == by_name["deepseek-v4.1-flash"].id


@pytest.mark.asyncio
async def test_catalog_validation_rejects_invalid_default_subset_and_duplicate_sources(db_session):
    user = await implicit_local_user(db_session)
    desktop_id = uuid4()
    bad_subset = remote_models.DesktopModels(
        source_desktop_id=desktop_id,
        models=[
            {
                "source_backend_id": uuid4(),
                "provider": "openai_compatible",
                "display_name": "Invalid defaults",
                "model": "m1",
                "base_url": "https://m1.example.test/v1",
                "api_key": "k1",
                "roles": ["reasoning"],
                "default_for_roles": ["visual_review"],
            }
        ],
    )
    with pytest.raises(HTTPException, match="422"):
        await remote_models.apply_desktop_defaults(db_session, user, bad_subset)

    same_id = uuid4()
    duplicate_source = remote_models.DesktopModels(
        source_desktop_id=desktop_id,
        models=[
            {
                "source_backend_id": same_id,
                "provider": "openai_compatible",
                "display_name": "First",
                "model": "m1",
                "base_url": "https://m1.example.test/v1",
                "api_key": "k1",
                "roles": ["reasoning"],
                "default_for_roles": ["reasoning"],
            },
            {
                "source_backend_id": same_id,
                "provider": "openai_compatible",
                "display_name": "Duplicate",
                "model": "m2",
                "base_url": "https://m2.example.test/v1",
                "api_key": "k2",
                "roles": ["reasoning"],
                "default_for_roles": [],
            },
        ],
    )
    with pytest.raises(HTTPException, match="422"):
        await remote_models.apply_desktop_defaults(db_session, user, duplicate_source)
    assert await db_session.scalar(select(func.count()).select_from(ModelBackendConfig)) == 0


@pytest.mark.asyncio
async def test_delivery_falls_back_to_legacy_defaults_when_older_remote_rejects_catalog_with_422(
    db_session, monkeypatch
):
    from app.services.other_homes import ThereIsNoSuchHomeError

    user = await implicit_local_user(db_session)
    first = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="openai_compatible",
        display_name="flash",
        model="deepseek-v4.1-flash",
        base_url="https://flash.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("flash-key"),
        created_by_user_id=user.id,
    )
    second = ModelBackendConfig(
        scope_kind="personal",
        scope_id=user.id,
        provider="deepseek",
        display_name="pro",
        model="deepseek-v4-pro",
        base_url="https://pro.example.test/v1",
        roles=["reasoning"],
        credential_source="encrypted",
        encrypted_api_key=model_backends.encrypt_api_key("pro-key"),
        created_by_user_id=user.id,
    )
    db_session.add_all([first, second])
    await db_session.flush()
    await model_backends.set_effective_default(db_session, user, first, role="reasoning")
    await db_session.commit()

    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "remote_runtime_token", "")
    remote_models._delivered.clear()
    attempts = []

    async def ask(server, method, path, **kwargs):
        payload = kwargs["json"]
        attempts.append(payload)
        if len(payload["models"]) > 1:
            raise ThereIsNoSuchHomeError("旧版运行时", en="old runtime", status=422)
        return {"state": "synchronized"}

    monkeypatch.setattr(remote_servers, "ask", ask)
    server = "remote:" + str(uuid4())
    assert await remote_models.ensure_desktop_defaults(server) == "legacy_defaults_only"
    assert len(attempts) == 2
    assert len(attempts[0]["models"]) == 2
    assert len(attempts[1]["models"]) == 1
    assert attempts[1]["models"][0]["display_name"] == "flash"
    assert "default_for_roles" not in attempts[1]["models"][0]


def test_remote_relay_syncs_desktop_models_on_session_and_profile_mutations():
    from app.services.remote_relay import _needs_model_sync

    assert _needs_model_sync("GET", "/api/v1/settings/model-backends") is True
    assert _needs_model_sync("POST", "/api/v1/chat/projects/p1/sessions/s1") is True
    assert _needs_model_sync("POST", "/api/v1/projects/p1/sessions") is True
    assert _needs_model_sync("PATCH", "/api/v1/projects/p1/sessions/s1") is True
    assert _needs_model_sync("PUT", "/api/v1/projects/p1/workspaces/profile") is True
    assert _needs_model_sync("GET", "/api/v1/projects/p1/sessions/s1/messages") is False
    assert _needs_model_sync("POST", "/api/v1/projects/p1/sessions/s1/files") is False
