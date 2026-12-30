"""Resolve models from committed platform configuration at request boundaries."""
from fastapi import HTTPException

from app.database import get_session_factory
from app.models.user import User
from app.services.model_backends import (
    ENV_KEY_FIELDS,
    resolve_session_role_bindings,
    role_delivery_payload,
)
from app.services.research_recovery import apply_worker_standby
from app.services.sessions import get_session


def install_worker_model_resolver(context, *, user_id, project_id, session_id):
    from core import model_roles

    from app.config import settings

    # A launched worker from an older desktop predates the explicit bridge flag.
    # It already crossed the enabled bridge. The App's default for a standalone
    # backend would otherwise discard every auxiliary role at the first refresh.
    settings.harness_bridge_enabled = context.get("harness_bridge_enabled", True)
    if context.get("harness_root"):
        settings.harness_root = context["harness_root"]
    # Environment credentials belong to the App process, not its checkout's .env.
    for name in set(ENV_KEY_FIELDS.values()):
        setattr(settings, name, (context.get("model_environment") or {}).get(name, ""))

    async def resolve():
        async with get_session_factory()() as db:
            user = await db.get(User, user_id)
            if user is None or not user.is_active:
                raise HTTPException(403, "Model account owner no longer exists")
            _, session = await get_session(db, user, project_id, session_id)
            bindings = await resolve_session_role_bindings(db, user, session)
            await apply_worker_standby(db, user, session, bindings)
            return role_delivery_payload(bindings)

    model_roles.set_resolver(resolve)
