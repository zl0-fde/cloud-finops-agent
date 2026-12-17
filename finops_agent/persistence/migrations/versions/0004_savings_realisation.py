"""Measured savings of carried-out proposals.

Revision ID: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "savings_realisation",
        sa.Column("proposal_id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("resource_id", sa.String(128), nullable=False),
        sa.Column("ticket_key", sa.String(32)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("changed_on", sa.String(10)),
        sa.Column("baseline_period", sa.String(7)),
        sa.Column("measured_period", sa.String(7)),
        sa.Column("currency", sa.String(3)),
        sa.Column("estimated_monthly", sa.String(32)),
        sa.Column("baseline_cost", sa.String(32)),
        sa.Column("measured_cost", sa.String(32)),
        sa.Column("actual_monthly", sa.String(32)),
        sa.Column("realisation_pct", sa.String(16)),
        sa.Column("fact_ids", sa.Text, nullable=False),
        sa.Column("query_ids", sa.Text, nullable=False),
        sa.Column("note", sa.Text),
        sa.Column("updated_at", sa.String(40), nullable=False),
    )
    op.create_index("ix_savings_realisation_status", "savings_realisation", ["status"])


def downgrade() -> None:
    op.drop_index("ix_savings_realisation_status", "savings_realisation")
    op.drop_table("savings_realisation")
