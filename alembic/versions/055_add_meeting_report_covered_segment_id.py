"""Add the source segment at the meeting report cutoff.

Revision ID: 055
Revises: 054
"""

import sqlalchemy as sa

from alembic import op

revision = "055"
down_revision = "054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The exact cutoff cannot be reconstructed from the session's last segment.
    op.add_column("meeting_reports", sa.Column("covered_segment_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("meeting_reports", "covered_segment_id")
