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


def test_catalog_limit_is_preserved_by_a_rollback(tmp_path):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    file = Path(__file__).parents[1] / "alembic/versions/063_model_catalog_window.py"
    spec = importlib.util.spec_from_file_location("catalog_window", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine(f"sqlite:///{tmp_path / 'upgrade.sqlite'}")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE model_backend_configs (context_window_tokens INTEGER)")
        db.exec_driver_sql("INSERT INTO model_backend_configs VALUES (1000000), (32000), (NULL)")
        module.op = Operations(MigrationContext.configure(db))
        module.upgrade()
        db.exec_driver_sql("UPDATE model_backend_configs SET catalog_window_tokens = 64000")
        module.downgrade()
        result = db.exec_driver_sql("SELECT context_window_tokens FROM model_backend_configs")
        assert result.scalars().all() == [64000, 32000, 64000]
    engine.dispose()
