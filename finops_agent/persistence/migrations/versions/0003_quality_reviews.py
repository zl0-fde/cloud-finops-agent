"""The queue of answers a person checks after the fact: a daily sample and every
high-risk proposal.

Revision ID: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quality_reviews",
        sa.Column("request_id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("selected_on", sa.String(10), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reviewer", sa.String(128)),
        sa.Column("note", sa.Text),
        sa.Column("reviewed_at", sa.String(40)),
    )
    op.create_index("ix_quality_reviews_status", "quality_reviews", ["status"])


def downgrade() -> None:
    op.drop_index("ix_quality_reviews_status", "quality_reviews")
    op.drop_table("quality_reviews")
