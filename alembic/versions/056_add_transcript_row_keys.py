"""Add stable keys to spoken and translated transcript rows."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "056"
down_revision = "055"
branch_labels = None
depends_on = None

TABLES = ("transcript_segments", "transcript_translations")


def upgrade() -> None:
    for table_name in TABLES:
        op.add_column(table_name, sa.Column("row_key", sa.String(32), nullable=True))
        rows = sa.table(
            table_name,
            sa.column("id", sa.Integer),
            sa.column("row_key", sa.String(32)),
        )
        op.execute(rows.update().values(row_key=sa.literal("legacy-") + sa.cast(rows.c.id, sa.String(32))))
        with op.batch_alter_table(table_name) as batch:
            batch.alter_column("row_key", existing_type=sa.String(32), nullable=False)
        op.create_index(f"ix_{table_name}_row_key", table_name, ["row_key"], unique=True)


def downgrade() -> None:
    meeting_reports = sa.table(
        "meeting_reports",
        sa.column("transcript_row_ids", sa.JSON),
    )
    op.execute(
        meeting_reports.update()
        .where(meeting_reports.c.transcript_row_ids.is_not(None))
        .values(transcript_row_ids=sa.null())
    )

    for table_name in reversed(TABLES):
        op.drop_index(f"ix_{table_name}_row_key", table_name=table_name)
        with op.batch_alter_table(table_name) as batch:
            batch.drop_column("row_key")
