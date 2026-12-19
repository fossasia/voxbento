"""Shared OAuth test fixture helpers."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from portal.models import OAuthConsentGrant


async def ensure_consent_grant(
    session: AsyncSession,
    *,
    client_id: int,
    user_id: int,
    event_id: int,
    scopes: list[str],
) -> OAuthConsentGrant:
    """Create or update an active OAuthConsentGrant for test fixtures."""
    grant = await session.scalar(
        select(OAuthConsentGrant).where(
            OAuthConsentGrant.client_id == client_id,
            OAuthConsentGrant.user_id == user_id,
            OAuthConsentGrant.event_id == event_id,
        )
    )
    if grant is None:
        grant = OAuthConsentGrant(
            client_id=client_id,
            user_id=user_id,
            event_id=event_id,
            scopes=list(scopes),
        )
        session.add(grant)
    else:
        grant.scopes = list(set(grant.scopes or ()) | set(scopes))
        grant.revoked_at = None
    return grant
