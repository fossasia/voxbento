"""Add the source segment at the meeting report cutoff.

Revision ID: 055
Revises: 054
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "055"
down_revision = "054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The exact cutoff cannot be reconstructed from the session's last segment.
    with op.batch_alter_table("meeting_reports") as batch_op:
        batch_op.add_column(sa.Column("covered_segment_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("meeting_reports") as batch_op:
        batch_op.drop_column("covered_segment_id")
