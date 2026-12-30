"""Bounded retries for pre-dispatch routing. No worker action is replayable here."""

import hashlib
import json
import time
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.models.execution import Command, SessionMessage
from app.models.model_backend import ModelBackendConfig
from app.services.model_backends import _visible_clause, backend_status
from app.services.model_role_catalog import REASONING_ROLE

DELAYS = (15, 45, 120, 240, 300)
WINDOW = 15 * 60
COOLDOWN = 5 * 60
TRANSIENT = {
    "MODEL_UNAVAILABLE",
    "MODEL_RATE_LIMITED",
    "upstream_unavailable",
    "timeout",
    "ConnectionError",
}


def defer(receipt, *, started, attempt, deadline, code, stage, scope, selection, evidence):
    """Only the caller holding the live claim may convert it into a durable wait."""
    if code not in TRANSIENT or attempt >= len(DELAYS):
        return False
    resume = time.time() + DELAYS[attempt]
    if resume >= started + WINDOW or (
        deadline and resume >= datetime.fromisoformat(deadline).timestamp()
    ):
        return False
    receipt.pop("routeClaim", None)
    receipt.update(
        routeUntil=resume,
        routeWaiting={
            "started": started,
            "attempt": attempt + 1,
            "code": code,
            "stage": stage,
            "scope": scope,
            "selection": selection,
            "evidence": evidence,
        },
    )
    return True


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def identity(backend):
    # Rotating a key is OK. Changing where the user's data is sent is not.
    return fingerprint(
        [
            backend.id,
            backend.provider,
            backend.base_url,
            backend.model,
            backend.scope_kind,
            backend.scope_id,
        ]
    )


async def eligible(db, user, backend_id):
    backend = await db.scalar(
        select(ModelBackendConfig)
        .where(ModelBackendConfig.id == backend_id, _visible_clause(user))
        .execution_options(populate_existing=True)
    )
    if (
        backend
        and backend.provider != "demo"
        and REASONING_ROLE in (backend.roles or [])
        and backend_status(backend) == "ready"
    ):
        return backend
    return None


async def standby(db, user):
    saved = (user.preferences or {}).get("researchFallback")
    if not saved:
        return None
    backend = await eligible(db, user, saved["id"])
    if backend and identity(backend) == saved["identity"]:
        return backend
    return None


async def authorized(db, user, primary, marker):
    if not marker or marker["primary"] != identity(primary):
        return None
    backend = await standby(db, user)
    return backend if backend and identity(backend) == marker["standby"] else None


async def recent_standby(db, user, message, primary):
    """Avoid paying a full primary timeout each turn. Success never extends the window."""
    if not (user.preferences or {}).get("researchFallback"):
        return primary, None
    marker = await db.scalar(
        select(Command.payload["routeFallback"])
        .join(SessionMessage, SessionMessage.command_id == Command.id)
        .where(
            Command.actor_user_id == user.id,
            Command.session_id == message.session_id,
            SessionMessage.role == "user",
            SessionMessage.sequence < message.sequence,
        )
        .order_by(SessionMessage.sequence.desc())
        .limit(1)
    )
    if marker and marker.get("probeAt", 0) > time.time():
        backend = await authorized(db, user, primary, marker)
        if backend:
            return backend, {**marker, "stage": "cooldown"}
    return primary, None


async def apply_standby(db, user, bindings, marker):
    """A choice only covers this turn. Never mutate the session's selected model."""
    if not marker or marker["primary"] != identity(bindings[REASONING_ROLE]):
        return
    backend = await authorized(db, user, bindings[REASONING_ROLE], marker)
    if not backend:
        raise HTTPException(409, "Research fallback is no longer authorized")
    bindings[REASONING_ROLE] = backend


async def apply_worker_standby(db, user, session, bindings):
    from app.services.sessions import latest_root_run

    if not (user.preferences or {}).get("researchFallback"):
        return
    run = await latest_root_run(db, session.project_id, session.session_id)
    if not run:
        return
    marker = await db.scalar(
        select(Command.payload["routeFallback"]).where(
            Command.actor_user_id == user.id,
            Command.session_id == session.session_id,
            Command.project_id == session.project_id,
            Command.run_id == run.id,
            Command.kind == "run.start",
            Command.result.is_(None),
            Command.error.is_(None),
        )
    )
    await apply_standby(db, user, bindings, marker)
