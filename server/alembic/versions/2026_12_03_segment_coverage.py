"""Version segment semantics without certifying or rewriting old history."""
from alembic import op
import sqlalchemy as sa

revision = "2026_12_03_segment_coverage"
down_revision = "2026_12_02_forecast_refresh"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reducer_watermarks", sa.Column("segment_version", sa.String(32), nullable=True))
    op.add_column("reducer_watermarks", sa.Column("segment_rollup_count", sa.Integer(), nullable=True))
    op.add_column("reducer_watermarks", sa.Column("segment_coverage_complete", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("reducer_watermarks", "segment_coverage_complete")
    op.drop_column("reducer_watermarks", "segment_rollup_count")
    op.drop_column("reducer_watermarks", "segment_version")
