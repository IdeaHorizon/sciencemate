"""Separate unattended work from blanket preauthorization."""

from alembic import op

revision = "060_unattended_mode"
down_revision = "059_feed_save_folders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite stores unconstrained text. Its project defaults come from the ORM.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE operationmode ADD VALUE IF NOT EXISTS 'unattended'")
        op.execute(
            "ALTER TABLE project_configs ALTER COLUMN operation_mode SET DEFAULT 'autonomous'"
        )


def downgrade() -> None:
    # Older clients can resume in autonomous mode with the same explicit grants.
    # PostgreSQL cannot drop a single enum label in place.
    op.execute(
        "UPDATE project_configs SET operation_mode = 'autonomous' "
        "WHERE operation_mode = 'unattended'"
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE project_configs ALTER COLUMN operation_mode SET DEFAULT 'assisted'")
