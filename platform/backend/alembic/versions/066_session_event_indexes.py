"""Seek session events by kind for context, progress and checkpoint reads."""

import sqlalchemy as sa

from alembic import op

revision = "066_session_event_indexes"
down_revision = "065_project_job_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    scope = ["tenant_id", "session_id", "kind"]
    op.create_index("ix_events_session_kind_time", "execution_events",
                    [*scope, "occurred_at", "sequence"])
    checkpoint = sa.text("kind = 'research.checkpoint'")
    op.create_index(
        "ix_events_session_checkpoint", "execution_events", [*scope, "sequence"],
        sqlite_where=checkpoint, postgresql_where=checkpoint,
    )


def downgrade() -> None:
    op.drop_index("ix_events_session_checkpoint", table_name="execution_events")
    op.drop_index("ix_events_session_kind_time", table_name="execution_events")
