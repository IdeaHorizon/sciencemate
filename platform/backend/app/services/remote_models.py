"""Desktop defaults projected into its authenticated personal SSH runtimes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select

from app.config import settings
from app.models.model_backend import ModelBackendConfig, UserModelBackendPreference
from app.services import model_backends, remote_servers
from app.services.model_role_catalog import catalog

_locks = WeakValueDictionary()
_delivered: dict[tuple[str, str], tuple[str, str]] = {}


class InheritedModel(BaseModel):
    source_backend_id: UUID
    provider: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=1000)
    api_key: SecretStr | None = None
    context_window_tokens: int | None = Field(default=None, ge=8000, le=2_000_000)
    roles: list[str]
    default_for_roles: list[str] | None = None


class DesktopModels(BaseModel):
    source_desktop_id: UUID
    models: list[InheritedModel] = Field(max_length=32)


async def desktop_defaults(db, user) -> DesktopModels:
    visible = await model_backends.list_visible_backends(db, user)
    if not visible:
        return DesktopModels(source_desktop_id=user.id, models=[])
    known_roles = {role.id for role in catalog()}
    eligible: dict[str, tuple[ModelBackendConfig, list[str]]] = {}
    for backend in visible:
        # Export only this user's own enabled, ready, harness-compatible personal
        # connections; organisation-provided credentials stay scoped to their org.
        if (
            backend.scope_kind != "personal"
            or backend.scope_id != user.id
            or backend.provided_by_connection
        ):
            continue
        if model_backends.backend_status(backend) != "ready":
            continue
        backend_roles = [role for role in (backend.roles or []) if role in known_roles]
        if not backend_roles:
            continue
        eligible[backend.id] = (backend, backend_roles)
    if not eligible:
        return DesktopModels(source_desktop_id=user.id, models=[])

    defaults_by_backend: dict[str, list[str]] = {}
    for role in catalog():
        backend = await model_backends.select_effective_backend(db, user, role=role.id)
        if backend is None or backend.id not in eligible:
            continue
        defaults_by_backend.setdefault(backend.id, []).append(role.id)

    ordered = sorted(
        eligible.values(),
        key=lambda pair: (
            0 if pair[0].id in defaults_by_backend else 1,
            (pair[0].display_name or "").lower(),
            pair[0].id,
        ),
    )[:32]
    models = [
        {
            "source_backend_id": backend.id,
            "provider": backend.provider,
            "display_name": backend.display_name,
            "model": backend.model,
            "base_url": backend.base_url,
            "api_key": model_backends.resolved_api_key(backend),
            "context_window_tokens": backend.context_window_tokens,
            "roles": backend_roles,
            "default_for_roles": defaults_by_backend.get(backend.id, []),
        }
        for backend, backend_roles in ordered
    ]
    return DesktopModels(source_desktop_id=user.id, models=models)


def _legacy_defaults_only(bundle: DesktopModels) -> DesktopModels:
    """Project a full desktop catalog down to the legacy single-default wire shape."""
    legacy_models = []
    for model in bundle.models:
        defaults = list(model.roles if model.default_for_roles is None else model.default_for_roles)
        if not defaults:
            continue
        legacy_models.append(
            model.model_copy(update={"roles": defaults, "default_for_roles": None})
        )
    return DesktopModels(source_desktop_id=bundle.source_desktop_id, models=legacy_models)


def _wire(bundle: DesktopModels) -> dict:
    value = bundle.model_dump(mode="json")
    for model, row in zip(bundle.models, value["models"], strict=True):
        row["api_key"] = model.api_key.get_secret_value() if model.api_key else None
        if model.default_for_roles is None:
            row.pop("default_for_roles", None)
    return value


def clear_delivered(server_id: str | None = None) -> None:
    """Drop cached desktop-to-remote sync fingerprints so the next call re-syncs."""
    if server_id is None:
        _delivered.clear()
        return
    for key in [k for k in _delivered if k[0] == server_id]:
        _delivered.pop(key, None)


async def ensure_desktop_defaults(server_id: str, *, force=False) -> str:
    # A shared backend must never export another user's credentials, and a
    # headless runtime must not recursively publish to other machines.
    from app.assembly import owns_personal_model_settings

    if not owns_personal_model_settings() or settings.remote_runtime_token:
        return "not_applicable"
    from app.auth import implicit_local_user
    from app.database import get_session_factory
    from app.services.other_homes import ThereIsNoSuchHomeError

    lock = _locks.setdefault(server_id, asyncio.Lock())
    async with lock:
        async with get_session_factory()() as db:
            user = await implicit_local_user(db)
            bundle = await desktop_defaults(db, user)
            await db.commit()
        payload = _wire(bundle)
        identity = (server_id, str(bundle.source_desktop_id))
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        cached = _delivered.get(identity)
        if not force and cached == ("full", fingerprint):
            return "current"
        try:
            async with asyncio.timeout(10):
                await remote_servers.ask(
                    server_id, "POST", "/api/v1/remote-runtime/models", json=payload
                )
        except ThereIsNoSuchHomeError as exc:
            if exc.status in {404, 405}:
                # Old runtimes keep their own configuration and running tasks.
                return "requires_runtime_update"
            if exc.status == 422:
                legacy_payload = _wire(_legacy_defaults_only(bundle))
                if legacy_payload != payload:
                    async with asyncio.timeout(10):
                        await remote_servers.ask(
                            server_id,
                            "POST",
                            "/api/v1/remote-runtime/models",
                            json=legacy_payload,
                        )
                    legacy_fp = hashlib.sha256(
                        json.dumps(legacy_payload, sort_keys=True).encode()
                    ).hexdigest()
                    _delivered[identity] = ("legacy_defaults_only", legacy_fp)
                    return "legacy_defaults_only"
            raise
        _delivered[identity] = ("full", fingerprint)
        return "synchronized"


async def apply_desktop_defaults(db, user, bundle: DesktopModels) -> dict:
    source = str(bundle.source_desktop_id)
    roles = {role.id for role in catalog()}
    seen_sources: set[str] = set()
    default_roles_by_source: dict[str, list[str]] = {}
    requested_defaults: list[str] = []
    for model in bundle.models:
        source_id = str(model.source_backend_id)
        if source_id in seen_sources:
            raise HTTPException(422, "Duplicate source model backend in desktop sync")
        seen_sources.add(source_id)
        if model.provider not in model_backends.HARNESS_COMPATIBLE_PROVIDERS:
            raise HTTPException(422, "Unsupported inherited model provider")
        if len(set(model.roles)) != len(model.roles) or not set(model.roles) <= roles:
            raise HTTPException(422, "Unsupported model role in desktop sync")
        if model.default_for_roles is None:
            # Legacy desktop callers only transmitted role defaults and encoded them in `roles`.
            defaults = list(model.roles)
        else:
            if (
                len(set(model.default_for_roles)) != len(model.default_for_roles)
                or not set(model.default_for_roles) <= set(model.roles)
            ):
                raise HTTPException(422, "Default roles must be a subset of the model's roles")
            defaults = list(model.default_for_roles)
        default_roles_by_source[source_id] = defaults
        requested_defaults.extend(defaults)
    if (
        len(set(requested_defaults)) != len(requested_defaults)
        or not set(requested_defaults) <= roles
    ):
        raise HTTPException(422, "Each known model role must have at most one desktop default")
    existing = {
        role: await model_backends.select_effective_backend(
            db, user, role=role, require_ready=False
        )
        for role in roles
    }
    owned = list(
        (
            await db.scalars(
                select(ModelBackendConfig).where(
                    ModelBackendConfig.scope_kind == "personal",
                    ModelBackendConfig.scope_id == user.id,
                    ModelBackendConfig.inherited_from_desktop == source,
                )
            )
        ).all()
    )
    by_source = {row.inherited_backend_id: row for row in owned}
    retained = set()
    for model in bundle.models:
        source_id = str(model.source_backend_id)
        row = by_source.get(source_id)
        clash = await model_backends.find_conflicting_backend(
            db,
            scope_kind="personal",
            scope_id=user.id,
            provider=model.provider,
            model=model.model,
            base_url=model.base_url,
            exclude_id=row.id if row else None,
        )
        if clash is not None:
            # A manually configured remote connection owns its credential.
            chosen = clash
        else:
            old_identity = (row.provider, row.model, row.base_url) if row else None
            if row is None:
                row = ModelBackendConfig(
                    scope_kind="personal",
                    scope_id=user.id,
                    created_by_user_id=user.id,
                    inherited_from_desktop=source,
                    inherited_backend_id=source_id,
                )
                db.add(row)
            row.provider, row.model, row.base_url = model.provider, model.model, model.base_url
            row.display_name = model.display_name
            row.roles = list(model.roles)
            if old_identity != (row.provider, row.model, row.base_url):
                row.catalog_window_tokens = None
            row.context_window_tokens = model.context_window_tokens
            key = model.api_key.get_secret_value() if model.api_key else None
            changed = (
                model_backends.resolved_api_key(row) != key if row.credential_source else True
            ) or old_identity != (model.provider, model.model, model.base_url)
            row.encrypted_api_key = model_backends.encrypt_api_key(key) if key else None
            row.credential_source = "encrypted" if key else "none"
            row.is_enabled = True
            if changed:
                row.last_probe_at = row.last_probe_ok = row.last_probe_detail = None
                row.last_vision_ok = row.last_vision_detail = None
            await db.flush()
            if key is None:
                await model_backends.record_backend_probe(db, row)
            retained.add(row.id)
            chosen = row
        for role in default_roles_by_source[source_id]:
            current = existing[role]
            if current is not None and current.inherited_from_desktop != source:
                continue  # Preserve explicit remote defaults and other desktops.
            preference = await db.get(UserModelBackendPreference, (user.id, role))
            if preference:
                preference.backend_id = chosen.id
            else:
                db.add(UserModelBackendPreference(user_id=user.id, role=role, backend_id=chosen.id))
    # Revocation removes live credentials but retains model identity for history.
    for row in owned:
        if row.id not in retained:
            row.is_enabled = False
            row.encrypted_api_key = None
            row.credential_source = "none"
    await db.commit()
    return {"state": "synchronized", "models": len(retained)}
