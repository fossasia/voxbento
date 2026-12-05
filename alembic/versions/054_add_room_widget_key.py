"""Add optional per-room website widget key."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "054"
down_revision = "053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("rooms")}
    if "widget_key" not in existing:
        with op.batch_alter_table("rooms") as batch:
            batch.add_column(sa.Column("widget_key", sa.String(64), nullable=True, default=None))


def downgrade() -> None:
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("rooms")}
    if "widget_key" in existing:
        with op.batch_alter_table("rooms") as batch:
            batch.drop_column("widget_key")
