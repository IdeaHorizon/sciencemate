"""Opt in to continuing research beyond the current deliverable."""

from alembic import op

revision = "062_continuous_research"
down_revision = "061_session_science_goal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite stores the mode as unconstrained text.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE operationmode ADD VALUE IF NOT EXISTS 'continuous_research'")


def downgrade() -> None:
    # Preserve the approval policy without requesting ongoing work on old clients.
    op.execute(
        "UPDATE project_configs SET operation_mode = 'unattended' "
        "WHERE operation_mode = 'continuous_research'"
    )
