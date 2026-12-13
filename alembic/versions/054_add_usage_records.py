"""add usage records

Hourly totals of what each event used (#1166): seconds of audio transcribed, characters
translated, seconds of AI voice made, and listening time and connections per channel.

Revision ID: 054
Revises: 053
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "054"
down_revision = "053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "usage_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", sa.Integer(), nullable=True),
        sa.Column("service", sa.String(length=20), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("language_code", sa.String(length=10), nullable=False),
        sa.Column("unit", sa.String(length=16), nullable=False),
        sa.Column("quantity", sa.Float(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "uq_usage_records_bucket",
        "usage_records",
        ["event_id", "period_start", "room_id", "service", "provider", "model", "language_code"],
        unique=True,
    )
    # The index above never matches two NULL room ids, so usage without a room gets its own.
    op.create_index(
        "uq_usage_records_bucket_no_room",
        "usage_records",
        ["event_id", "period_start", "service", "provider", "model", "language_code"],
        unique=True,
        sqlite_where=sa.text("room_id IS NULL"),
        postgresql_where=sa.text("room_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_usage_records_bucket_no_room", table_name="usage_records")
    op.drop_index("uq_usage_records_bucket", table_name="usage_records")
    op.drop_table("usage_records")
