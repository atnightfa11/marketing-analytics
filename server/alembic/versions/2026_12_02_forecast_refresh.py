"""Persist forecast outcomes separately from forecast points."""
from alembic import op
import sqlalchemy as sa

revision = "2026_12_02_forecast_refresh"
down_revision = "2026_12_02_publication_method"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "forecast_refreshes",
        sa.Column("site_id", sa.String(), primary_key=True),
        sa.Column("plan", sa.String(), primary_key=True),
        sa.Column("metric", sa.String(), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data_through", sa.Date(), nullable=True),
        sa.Column("observed_days", sa.Integer(), nullable=False),
        sa.Column("missing_days", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("forecast_refreshes")
