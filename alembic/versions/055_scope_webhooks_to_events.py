"""Scope webhook subscriptions to an authorized event and OAuth client."""

from __future__ import annotations

import json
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


def _backfill_existing_subscriptions(bind: sa.engine.Connection) -> None:
    """Scope pre-existing active subscriptions to authorized events from active OAuth tokens.

    Preserves ``secret_key`` so already-connected integrations (such as Eventyay)
    continue receiving webhooks for their authorized events without reconnecting,
    while splitting multi-event shared subscriptions into isolated per-event rows.
    """
    subs_t = sa.table(
        "webhook_subscriptions",
        sa.column("id", sa.Integer),
        sa.column("developer_account_id", sa.Integer),
        sa.column("event_id", sa.Integer),
        sa.column("oauth_client_id", sa.Integer),
        sa.column("target_url", sa.String),
        sa.column("event_types", sa.JSON),
        sa.column("secret_key", sa.String),
        sa.column("is_active", sa.Boolean),
        sa.column("consecutive_failures", sa.Integer),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    devs_t = sa.table(
        "developer_accounts",
        sa.column("id", sa.Integer),
        sa.column("user_id", sa.Integer),
        sa.column("status", sa.String),
    )
    users_t = sa.table("users", sa.column("id", sa.Integer), sa.column("is_active", sa.Boolean))
    clients_t = sa.table(
        "oauth_clients",
        sa.column("id", sa.Integer),
        sa.column("developer_account_id", sa.Integer),
        sa.column("status", sa.String),
    )
    tokens_t = sa.table(
        "oauth_tokens",
        sa.column("client_id", sa.Integer),
        sa.column("event_id", sa.Integer),
        sa.column("scopes", sa.JSON),
        sa.column("revoked", sa.Boolean),
    )
    events_t = sa.table(
        "events",
        sa.column("id", sa.Integer),
        sa.column("deleted_at", sa.DateTime(timezone=True)),
    )

    token_rows = bind.execute(
        sa.select(clients_t.c.developer_account_id, tokens_t.c.client_id, tokens_t.c.event_id, tokens_t.c.scopes)
        .select_from(
            tokens_t.join(clients_t, tokens_t.c.client_id == clients_t.c.id)
            .join(devs_t, clients_t.c.developer_account_id == devs_t.c.id)
            .join(users_t, devs_t.c.user_id == users_t.c.id)
            .join(events_t, tokens_t.c.event_id == events_t.c.id)
        )
        .where(
            tokens_t.c.revoked.is_(False),
            clients_t.c.status == "active",
            devs_t.c.status == "approved",
            users_t.c.is_active.is_(True),
            events_t.c.deleted_at.is_(None),
        )
        .order_by(tokens_t.c.client_id.asc(), tokens_t.c.event_id.asc())
    ).all()

    grants_by_dev: dict[int, list[tuple[int, int]]] = {}
    seen_grants: set[tuple[int, int, int]] = set()
    for dev_id, client_id, event_id, raw_scopes in token_rows:
        scopes = json.loads(raw_scopes) if isinstance(raw_scopes, str) else (raw_scopes or [])
        if "webhooks:manage" not in scopes:
            continue
        key = (dev_id, client_id, event_id)
        if key not in seen_grants:
            seen_grants.add(key)
            grants_by_dev.setdefault(dev_id, []).append((client_id, event_id))

    existing_keys = {
        (r.developer_account_id, r.oauth_client_id, r.event_id, r.target_url)
        for r in bind.execute(
            sa.select(subs_t.c.developer_account_id, subs_t.c.oauth_client_id, subs_t.c.event_id, subs_t.c.target_url)
            .where(subs_t.c.event_id.is_not(None))
        )
    }

    unscoped_subs = bind.execute(
        sa.select(subs_t)
        .select_from(
            subs_t.join(devs_t, subs_t.c.developer_account_id == devs_t.c.id).join(
                users_t, devs_t.c.user_id == users_t.c.id
            )
        )
        .where(
            subs_t.c.is_active.is_(True),
            subs_t.c.event_id.is_(None),
            devs_t.c.status == "approved",
            users_t.c.is_active.is_(True),
        )
        .order_by(subs_t.c.id.asc())
    ).mappings().all()

    for sub in unscoped_subs:
        candidates = [
            (cid, eid)
            for cid, eid in grants_by_dev.get(sub["developer_account_id"], [])
            if (sub["developer_account_id"], cid, eid, sub["target_url"]) not in existing_keys
        ]
        if not candidates:
            continue

        first_client_id, first_event_id = candidates[0]
        bind.execute(
            subs_t.update()
            .where(subs_t.c.id == sub["id"])
            .values(oauth_client_id=first_client_id, event_id=first_event_id)
        )
        existing_keys.add((sub["developer_account_id"], first_client_id, first_event_id, sub["target_url"]))

        for client_id, event_id in candidates[1:]:
            bind.execute(
                subs_t.insert().values(
                    developer_account_id=sub["developer_account_id"],
                    event_id=event_id,
                    oauth_client_id=client_id,
                    target_url=sub["target_url"],
                    event_types=sub["event_types"],
                    secret_key=sub["secret_key"],
                    is_active=True,
                    consecutive_failures=0,
                    created_at=sub["created_at"],
                )
            )
            existing_keys.add((sub["developer_account_id"], client_id, event_id, sub["target_url"]))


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

    _backfill_existing_subscriptions(bind)

    # Fail closed: any remaining unscoped subscriptions without an active grant cannot receive cross-tenant events.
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
