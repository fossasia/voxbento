"""Scope webhook subscriptions to an authorized event and OAuth client."""

from __future__ import annotations

from contextlib import contextmanager

import sqlalchemy as sa

from alembic import op

revision = "055"
down_revision = "054"
branch_labels = None
depends_on = None


@contextmanager
def _sqlite_fk_disabled():
    """Disable SQLite FK enforcement outside a transaction so batch table rebuilds preserve delivery history."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        yield
        return

    fk_enabled = bool(bind.execute(sa.text("PRAGMA foreign_keys")).scalar())
    if fk_enabled:
        with op.get_context().autocommit_block():
            op.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        yield
    finally:
        if fk_enabled:
            with op.get_context().autocommit_block():
                op.execute(sa.text("PRAGMA foreign_keys=ON"))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {c["name"] for c in inspector.get_columns("webhook_subscriptions")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("webhook_subscriptions")}

    with _sqlite_fk_disabled():
        with op.batch_alter_table("webhook_subscriptions") as batch:
            if "event_id" not in existing_cols:
                batch.add_column(sa.Column("event_id", sa.Integer(), nullable=True))
                batch.create_foreign_key(
                    "fk_webhook_subscriptions_event_id_events",
                    "events",
                    ["event_id"],
                    ["id"],
                    ondelete="CASCADE",
                )
                batch.create_index("ix_webhook_subscriptions_event_id", ["event_id"], unique=False)
            if "oauth_client_id" not in existing_cols:
                batch.add_column(sa.Column("oauth_client_id", sa.Integer(), nullable=True))
                batch.create_foreign_key(
                    "fk_webhook_subscriptions_oauth_client_id_oauth_clients",
                    "oauth_clients",
                    ["oauth_client_id"],
                    ["id"],
                    ondelete="CASCADE",
                )
                batch.create_index("ix_webhook_subscriptions_oauth_client_id", ["oauth_client_id"], unique=False)
            if "ix_webhook_subs_dev_event_url" not in existing_indexes:
                batch.create_index(
                    "ix_webhook_subs_dev_event_url",
                    ["developer_account_id", "event_id", "target_url"],
                    unique=False,
                )

    # Fail closed: pre-existing unscoped subscriptions cannot receive cross-tenant events.
    op.execute(sa.text("UPDATE webhook_subscriptions SET is_active = false WHERE event_id IS NULL"))


def downgrade() -> None:
    with _sqlite_fk_disabled():
        with op.batch_alter_table("webhook_subscriptions") as batch:
            batch.drop_index("ix_webhook_subs_dev_event_url")
            batch.drop_index("ix_webhook_subscriptions_oauth_client_id")
            batch.drop_constraint("fk_webhook_subscriptions_oauth_client_id_oauth_clients", type_="foreignkey")
            batch.drop_column("oauth_client_id")
            batch.drop_index("ix_webhook_subscriptions_event_id")
            batch.drop_constraint("fk_webhook_subscriptions_event_id_events", type_="foreignkey")
            batch.drop_column("event_id")
