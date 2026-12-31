"""Live session reads must seek matching kinds even on upgraded databases."""

from pathlib import Path
from runpy import run_path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from app.database import _make_the_indexes_match_the_models
from app.models.execution import ExecutionEvent

INDEXES = {
    "ix_events_session_kind_time": ["tenant_id", "session_id", "kind", "occurred_at", "sequence"],
    "ix_events_session_checkpoint": ["tenant_id", "session_id", "kind", "sequence"],
}


def _check_plans(db):
    existing = {i["name"]: i["column_names"] for i in inspect(db).get_indexes("execution_events")}
    ddl = db.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE name='ix_events_session_checkpoint'"
    ).scalar_one()
    assert "WHERE kind = 'research.checkpoint'" in ddl
    for name, columns in INDEXES.items():
        assert existing.get(name) == columns

    def plan(condition):
        query = ("EXPLAIN QUERY PLAN SELECT payload FROM execution_events "
                 "WHERE tenant_id='t' AND session_id='s' AND " + condition)
        return " ".join(row[-1] for row in db.exec_driver_sql(query))

    latest = plan("kind='context.updated' AND parent_run_id IS NULL "
                  "ORDER BY occurred_at DESC, sequence DESC LIMIT 1")
    progress = plan("kind IN ('step.completed','artifact.created') AND "
                    "(run_id='r' OR parent_run_id='r') ORDER BY occurred_at DESC LIMIT 1")
    study = plan("kind='research.checkpoint' ORDER BY sequence")
    for query in (latest, progress, study):
        assert "kind=?" in query
    for query in (latest, study):
        assert "TEMP B-TREE" not in query


def test_session_indexes_fresh_install_and_personal_upgrade():
    events = ExecutionEvent.__table__
    with create_engine("sqlite://").begin() as db:
        events.create(db)
        _check_plans(db)
        for name in INDEXES:
            db.exec_driver_sql(f"DROP INDEX {name}")
        assert set(_make_the_indexes_match_the_models(db)) == {
            ("created", name) for name in INDEXES
        }
        _check_plans(db)
        assert not _make_the_indexes_match_the_models(db)


def test_session_indexes_managed_upgrade_and_downgrade():
    path = Path(__file__).parents[1] / "alembic/versions/066_session_event_indexes.py"
    migration = run_path(str(path))
    with create_engine("sqlite://").begin() as db:
        db.exec_driver_sql("CREATE TABLE execution_events (tenant_id, session_id, kind, "
                           "occurred_at, sequence, run_id, parent_run_id, payload)")
        db.exec_driver_sql("INSERT INTO execution_events (payload) VALUES ('history')")
        with Operations.context(MigrationContext.configure(db)):
            migration["upgrade"]()
            _check_plans(db)
            migration["downgrade"]()
            assert not inspect(db).get_indexes("execution_events")
            assert db.exec_driver_sql("SELECT payload FROM execution_events").scalar_one() == "history"
