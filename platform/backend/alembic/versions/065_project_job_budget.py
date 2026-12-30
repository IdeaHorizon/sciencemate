"""Optional project defaults for the worker's run-level job budget."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "065_project_job_budget"
down_revision = "064_worker_replay_cursor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("project_configs", sa.Column(
        "resource_budget", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True,
    ))


def downgrade() -> None:
    op.drop_column("project_configs", "resource_budget")
