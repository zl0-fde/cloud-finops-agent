"""Personal edition: the project on each task, the chart review queue, daily usage.

Each step checks first, so a database built by an unreleased version of this
branch (with ``create_all``) is brought to the same state without errors.

Revision ID: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "project_id" not in _columns("tasks"):
        with op.batch_alter_table("tasks") as batch:
            batch.add_column(sa.Column("project_id", sa.String(64)))
    if "chart_reviews" not in _tables():
        op.create_table(
            "chart_reviews",
            sa.Column("chart_id", sa.String(160), primary_key=True),
            sa.Column("document_id", sa.String(64), nullable=False),
            sa.Column("version", sa.String(32), nullable=False),
            sa.Column("page", sa.Integer, nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("description", sa.Text),
            sa.Column("reasons", sa.Text, nullable=False),
            sa.Column("reader", sa.String(120), nullable=False),
            sa.Column("reviewed_by", sa.String(128)),
            sa.Column("note", sa.Text),
            sa.Column("updated_at", sa.String(40), nullable=False),
        )
        op.create_index("ix_chart_reviews_document_id", "chart_reviews", ["document_id"])
    if "user_daily_usage" not in _tables():
        op.create_table(
            "user_daily_usage",
            sa.Column("user_id", sa.String(128), primary_key=True),
            sa.Column("day", sa.String(10), primary_key=True),
            sa.Column("requests", sa.Integer, nullable=False),
            sa.Column("input_tokens", sa.Integer, nullable=False),
            sa.Column("output_tokens", sa.Integer, nullable=False),
        )


def downgrade() -> None:
    op.drop_table("user_daily_usage")
    op.drop_index("ix_chart_reviews_document_id", "chart_reviews")
    op.drop_table("chart_reviews")
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("project_id")
