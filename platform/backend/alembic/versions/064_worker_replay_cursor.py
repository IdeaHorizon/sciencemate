"""Track a verified journal prefix per Run and bound source-position lookups."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "064_worker_replay_cursor"
down_revision = "063_model_catalog_window"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("replay_cursor", sa.JSON().with_variant(JSONB(), "postgresql")))
    op.create_index(
        "ix_events_source_position",
        "execution_events",
        ["tenant_id", "session_id", "byte_offset", "file_identity"],
    )


def downgrade() -> None:
    op.drop_index("ix_events_source_position", table_name="execution_events")
    op.drop_column("runs", "replay_cursor")
