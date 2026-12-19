"""add submission_id to rooms for persistent creation idempotency

Revision ID: 055
Revises: 054
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "055"
down_revision: Union[str, Sequence[str], None] = "054"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rooms") as batch_op:
        batch_op.add_column(sa.Column("submission_id", sa.String(length=128), nullable=True))
        batch_op.create_index("uq_room_event_submission_id", ["event_id", "submission_id"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("rooms") as batch_op:
        batch_op.drop_index("uq_room_event_submission_id")
        batch_op.drop_column("submission_id")
