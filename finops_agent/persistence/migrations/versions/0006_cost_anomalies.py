"""Cost anomalies found by the daily detector.

Revision ID: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cost_anomalies",
        sa.Column("anomaly_id", sa.String(160), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("department_code", sa.String(32)),
        sa.Column("service", sa.String(128)),
        sa.Column("period", sa.String(7), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("baseline", sa.String(32), nullable=False),
        sa.Column("actual", sa.String(32), nullable=False),
        sa.Column("increase", sa.String(32), nullable=False),
        sa.Column("increase_pct", sa.String(16), nullable=False),
        sa.Column("explanation", sa.Text, nullable=False),
        sa.Column("fact_ids", sa.Text, nullable=False),
        sa.Column("query_ids", sa.Text, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("acknowledged_by", sa.String(128)),
        sa.Column("note", sa.Text),
        sa.Column("detected_at", sa.String(40), nullable=False),
        sa.Column("updated_at", sa.String(40), nullable=False),
    )
    op.create_index("ix_cost_anomalies_status", "cost_anomalies", ["status"])
    op.create_index("ix_cost_anomalies_project_id", "cost_anomalies", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_cost_anomalies_project_id", "cost_anomalies")
    op.drop_index("ix_cost_anomalies_status", "cost_anomalies")
    op.drop_table("cost_anomalies")
