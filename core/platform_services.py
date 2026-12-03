"""Process-owner bootstrap for authenticated platform services.

Deployment configuration is consumed before any model-controlled tool starts.
Resources and model selection use the same database and bound account/session.
"""
from __future__ import annotations

import json
import os

_context = None
DELIVERY_ENV = "HARNESS_PLATFORM_RUNTIME"


def bind_worker(*, user_id, project_id, session_id=None):
    global _context
    delivery = os.environ.pop(DELIVERY_ENV, "")
    if delivery:
        _context = json.loads(delivery)
    if _context is None:
        return
    # App settings validate at import time, including org deployments. Only the
    # bootstrap import sees these values in the environment.
    names = dict(
        database_url="DATABASE_URL",
        platform_data_root="PLATFORM_DATA_ROOT",
        runtime_tenant_id="RUNTIME_TENANT_ID",
        profile="PLATFORM_PROFILE",
        secret_key="SECRET_KEY",
    )
    previous = {name: os.environ.get(name) for name in names.values()}
    # The worker uses this name for its socket *path*. App Settings uses the
    # same legacy name for a boolean. It is transport state, not App config.
    previous["HARNESS_CONTROL_SOCKET"] = os.environ.get("HARNESS_CONTROL_SOCKET")
    previous["PLATFORM_ENV_FILE"] = os.environ.get("PLATFORM_ENV_FILE")
    try:
        os.environ.pop("HARNESS_CONTROL_SOCKET", None)
        # This process runs in the Harness checkout, whose .env belongs to the
        # CLI. App settings must use the delivered configuration, never that
        # file (including otherwise-valid App fields such as DEBUG).
        os.environ["PLATFORM_ENV_FILE"] = ""
        os.environ.update({name: str(_context[key]) for key, name in names.items()})
        from app.services.ssh_resources import install_worker_bridge
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    install_worker_bridge(_context, user_id=user_id, project_id=str(project_id))

    if session_id:
        from app.services.runtime_models import install_worker_model_resolver

        install_worker_model_resolver(
            _context, user_id=user_id, project_id=str(project_id), session_id=str(session_id))
