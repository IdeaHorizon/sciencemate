"""Keep the deployment's reported limit separate from the configured ceiling."""

import sqlalchemy as sa

from alembic import op

revision = "063_model_catalog_window"
down_revision = "062_continuous_research"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Older rows cannot distinguish a user limit from a past observation.
    # Preserve the existing ceiling until the operator explicitly clears it.
    op.add_column(
        "model_backend_configs", sa.Column("catalog_window_tokens", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    # Older clients have one ceiling. Never widen a deployment on rollback.
    op.execute(
        "UPDATE model_backend_configs SET context_window_tokens = catalog_window_tokens "
        "WHERE catalog_window_tokens IS NOT NULL AND "
        "(context_window_tokens IS NULL OR context_window_tokens > catalog_window_tokens)"
    )
    op.drop_column("model_backend_configs", "catalog_window_tokens")
