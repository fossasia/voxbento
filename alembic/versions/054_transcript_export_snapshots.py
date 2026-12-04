"""Store short-lived transcript export snapshots for stable pagination (#1460)."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "054"
down_revision = "053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "transcript_export_snapshots",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("language_code", sa.String(length=10), nullable=False),
        sa.Column("target_lang", sa.String(length=20), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_transcript_export_snapshots_expires_at", "transcript_export_snapshots", ["expires_at"])
    op.create_index("ix_transcript_export_snapshots_event_id", "transcript_export_snapshots", ["event_id"])
    op.create_index("ix_transcript_export_snapshots_room_id", "transcript_export_snapshots", ["room_id"])
    op.create_table(
        "transcript_export_snapshot_items",
        sa.Column(
            "snapshot_id",
            sa.String(length=32),
            sa.ForeignKey("transcript_export_snapshots.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("segment_id", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("transcript_export_snapshot_items")
    op.drop_index("ix_transcript_export_snapshots_room_id", table_name="transcript_export_snapshots")
    op.drop_index("ix_transcript_export_snapshots_event_id", table_name="transcript_export_snapshots")
    op.drop_index("ix_transcript_export_snapshots_expires_at", table_name="transcript_export_snapshots")
    op.drop_table("transcript_export_snapshots")
