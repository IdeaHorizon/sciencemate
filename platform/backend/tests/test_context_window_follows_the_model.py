"""Model capacity is delivered with the binding, not frozen in worker env."""
import json

from app.models.model_backend import ModelBackendConfig
from app.services.model_backends import role_delivery_payload


def test_the_role_snapshot_carries_the_model_window():
    backend = ModelBackendConfig(id="b", provider="local", model="large-model",
                                 base_url="http://localhost/v1", credential_source="none",
                                 context_window_tokens=1000000)
    payload = json.loads(role_delivery_payload({"reasoning": backend}))
    assert payload["reasoning"]["context_window_tokens"] == 1000000
    backend.context_window_tokens = None
    updated = json.loads(role_delivery_payload({"reasoning": backend}))
    assert updated["reasoning"]["context_window_tokens"] is None


def test_the_column_is_nullable_so_existing_backends_keep_working():
    assert ModelBackendConfig.__table__.c.context_window_tokens.nullable
