"""Keep the origin and earlier role of app-managed Event owners."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "057"
down_revision = "056"
branch_labels = None
depends_on = None

CONSTRAINT = "fk_event_memberships_managing_client"


def upgrade() -> None:
    with op.batch_alter_table("event_memberships") as batch:
        batch.add_column(sa.Column("managed_by_client_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("previous_role", sa.String(20), nullable=True))
        batch.create_foreign_key(CONSTRAINT, "oauth_clients", ["managed_by_client_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("event_memberships") as batch:
        batch.drop_constraint(CONSTRAINT, type_="foreignkey")
        batch.drop_column("previous_role")
        batch.drop_column("managed_by_client_id")
