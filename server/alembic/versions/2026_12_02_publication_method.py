"""Pin reporting methods without changing published analytics values."""
from alembic import op
import sqlalchemy as sa

revision = "2026_12_02_publication_method"
down_revision = "2026_10_24_reporting_timezone"
branch_labels = None
depends_on = None


def upgrade():
    # Nullable for expand-first deployment. Rows from an older worker retain
    # legacy semantics; never default them to the new observed method.
    for table in ("dp_windows", "reducer_watermarks"):
        op.add_column(table, sa.Column("publication_mechanism", sa.String(32), nullable=True))
        op.execute(sa.text(f"""
            UPDATE {table} SET publication_mechanism = CASE
                WHEN plan = 'standard' THEN 'standard-dp-v1'
                WHEN plan = 'pro' THEN 'pro-ldp-v1'
                ELSE 'legacy-observed-v1' END
        """))
    op.execute(sa.text("""
        UPDATE dp_windows SET publication_mechanism = 'observed-v1'
        WHERE metric IN ('observed_sessions', 'converted_sessions')
    """))
    op.execute(sa.text("""
        UPDATE dp_windows SET publication_mechanism = 'legacy-observed-v1'
        WHERE metric IN ('bounced_sessions', 'visit_duration_seconds')
    """))


def downgrade():
    # Removing the pins would let older workers re-noise observed publications.
    connection = op.get_bind()
    observed = connection.scalar(sa.text("""
        SELECT count(*) FROM reducer_watermarks
        WHERE publication_mechanism = 'observed-v1'
    """))
    if observed:
        raise RuntimeError("Cannot remove publication methods after observed publication; preserve this schema")
    op.drop_column("reducer_watermarks", "publication_mechanism")
    op.drop_column("dp_windows", "publication_mechanism")
