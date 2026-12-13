"""Keep the user's scientific objective controls scoped to one session."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "061_session_science_goal"
down_revision = "060_unattended_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Personal SQLite installations add nullable model columns at startup.
    if op.get_bind().dialect.name == "postgresql":
        op.add_column("sessions", sa.Column("science_goal", JSONB(), nullable=True))


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_column("sessions", "science_goal")
