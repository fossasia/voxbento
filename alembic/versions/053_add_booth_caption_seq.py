"""Persist each interpreter booth's caption sequence across handovers and restarts (#1365)."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "053"
down_revision = "052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("booths") as batch:
        batch.add_column(sa.Column("caption_seq", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("booths") as batch:
        batch.drop_column("caption_seq")
