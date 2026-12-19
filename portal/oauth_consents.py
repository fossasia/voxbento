"""OAuth consent grant listing, locking, and revocation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.models import (
    DeveloperAccount,
    Event,
    OAuthAuditLog,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthConsentGrant,
    OAuthToken,
    utc_now,
)


@dataclass(frozen=True)
class ConnectedAppGrant:
    """Active OAuth consent grant rendered on the Account page."""

    grant_id: int
    client_name: str
    organization_name: str | None
    client_status: str
    event_slug: str
    event_name: str
    scope_labels: tuple[str, ...]
    granted_at: datetime


async def list_user_oauth_grants(
    session: AsyncSession,
    user_id: int,
    scope_labels_map: Mapping[str, str],
) -> list[ConnectedAppGrant]:
    """Return active OAuth consent grants owned by ``user_id`` for non-deleted events."""
    stmt = (
        select(OAuthConsentGrant, OAuthClient, Event, DeveloperAccount)
        .join(OAuthClient, OAuthConsentGrant.client_id == OAuthClient.id)
        .join(Event, OAuthConsentGrant.event_id == Event.id)
        .outerjoin(DeveloperAccount, OAuthClient.developer_account_id == DeveloperAccount.id)
        .where(
            OAuthConsentGrant.user_id == user_id,
            OAuthConsentGrant.revoked_at.is_(None),
            Event.deleted_at.is_(None),
        )
        .order_by(OAuthConsentGrant.granted_at.desc(), OAuthConsentGrant.id.desc())
    )
    rows = (await session.execute(stmt)).all()
    grants: list[ConnectedAppGrant] = []
    for grant, client, event, dev_account in rows:
        labels = tuple(scope_labels_map.get(scope, scope) for scope in (grant.scopes or ()))
        grants.append(
            ConnectedAppGrant(
                grant_id=grant.id,
                client_name=client.name,
                organization_name=dev_account.organization_name if dev_account else None,
                client_status=client.status,
                event_slug=event.slug,
                event_name=event.display_name,
                scope_labels=labels,
                granted_at=grant.granted_at,
            )
        )
    return grants


async def lock_or_verify_active_consent(
    session: AsyncSession,
    *,
    client_id: int,
    user_id: int,
    event_id: int,
) -> OAuthConsentGrant | None:
    """Return the active ``OAuthConsentGrant`` while serializing against concurrent revocation.

    On PostgreSQL this acquires a ``FOR UPDATE`` row lock. On SQLite it issues a
    no-op conditional ``UPDATE`` so SQLite upgrades to a write lock and checks
    ``revoked_at IS NULL`` against the latest committed snapshot.
    """
    stmt = select(OAuthConsentGrant).where(
        OAuthConsentGrant.client_id == client_id,
        OAuthConsentGrant.user_id == user_id,
        OAuthConsentGrant.event_id == event_id,
    )
    is_sqlite = session.get_bind().dialect.name == "sqlite"
    if not is_sqlite:
        stmt = stmt.with_for_update()

    grant = (await session.execute(stmt)).scalars().first()
    if grant is None or grant.revoked_at is not None:
        return None

    if is_sqlite:
        res = await session.execute(
            update(OAuthConsentGrant)
            .where(
                OAuthConsentGrant.id == grant.id,
                OAuthConsentGrant.revoked_at.is_(None),
            )
            .values(revoked_at=None)
        )
        if res.rowcount != 1:
            return None

    return grant


async def revoke_user_oauth_grant(
    session: AsyncSession,
    *,
    grant_id: int,
    user_id: int,
    request_path: str,
) -> str:
    """Atomically revoke a user's OAuth consent grant, its tokens, and unused auth codes.

    Returns ``"revoked"``, ``"already_revoked"``, or ``"not_found"``.
    """
    stmt = select(OAuthConsentGrant).where(
        OAuthConsentGrant.id == grant_id,
        OAuthConsentGrant.user_id == user_id,
    )
    is_sqlite = session.get_bind().dialect.name == "sqlite"
    if not is_sqlite:
        stmt = stmt.with_for_update()

    grant = (await session.execute(stmt)).scalars().first()
    if grant is None:
        return "not_found"

    now = utc_now()
    claim = await session.execute(
        update(OAuthConsentGrant)
        .where(
            OAuthConsentGrant.id == grant_id,
            OAuthConsentGrant.user_id == user_id,
            OAuthConsentGrant.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    if claim.rowcount == 0:
        return "already_revoked"

    await session.execute(
        update(OAuthToken)
        .where(
            OAuthToken.client_id == grant.client_id,
            OAuthToken.user_id == grant.user_id,
            OAuthToken.event_id == grant.event_id,
            OAuthToken.revoked.is_(False),
        )
        .values(revoked=True)
    )
    await session.execute(
        update(OAuthAuthorizationCode)
        .where(
            OAuthAuthorizationCode.client_id == grant.client_id,
            OAuthAuthorizationCode.user_id == grant.user_id,
            OAuthAuthorizationCode.event_id == grant.event_id,
            OAuthAuthorizationCode.used.is_(False),
        )
        .values(used=True)
    )
    session.add(
        OAuthAuditLog(
            client_id=grant.client_id,
            event_id=grant.event_id,
            action="consent.revoked",
            request_path=request_path,
            status_code=status.HTTP_303_SEE_OTHER,
        )
    )
    await session.flush()
    return "revoked"
