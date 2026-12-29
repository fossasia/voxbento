"""The apps that may manage an event, like eventyay, and how an Event owner disconnects one."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.models import OAuthAuditLog, OAuthClient, OAuthConsentGrant, OAuthToken, User
from portal.webhooks.events import CONNECTION_REVOKED
from portal.webhooks.room_changes import queue_for_event


@dataclass(frozen=True)
class ConnectedApp:
    client_id: int
    name: str
    connected_by: str
    connected_at: datetime


def _usable_tokens(event_id: int):
    """An expired access token still counts while its refresh token can replace it."""
    now = datetime.now(timezone.utc)
    return (
        OAuthToken.event_id == event_id,
        OAuthToken.revoked.is_(False),
        or_(OAuthToken.refresh_token_hash.is_not(None), OAuthToken.expires_at > now),
    )


async def list_connected_apps(session: AsyncSession, event_id: int) -> list[ConnectedApp]:
    tokens = _usable_tokens(event_id)
    rows = await session.execute(
        select(OAuthClient.id, OAuthClient.name, func.max(OAuthToken.id))
        .join(OAuthToken, OAuthToken.client_id == OAuthClient.id)
        .where(*tokens)
        .group_by(OAuthClient.id, OAuthClient.name)
        .order_by(OAuthClient.name)
    )
    apps = []
    for client_id, name, token_id in rows.all():
        # Tokens are replaced every hour, so the consent says since when the app is connected.
        user, token_created_at = (
            await session.execute(
                select(User, OAuthToken.created_at)
                .join(OAuthToken, OAuthToken.user_id == User.id)
                .where(OAuthToken.id == token_id)
            )
        ).one()
        granted_at = await session.scalar(
            select(OAuthConsentGrant.granted_at).where(
                OAuthConsentGrant.client_id == client_id,
                OAuthConsentGrant.user_id == user.id,
                OAuthConsentGrant.event_id == event_id,
            )
        )
        apps.append(ConnectedApp(client_id, name, user.display_name or user.email, granted_at or token_created_at))
    return apps


async def disconnect_app(session: AsyncSession, event_id: int, client_id: int) -> bool:
    """End the app's access to the event and tell it. Returns False when it was not connected."""
    # Queued first: only apps that still have a token are told.
    connected = await session.scalar(
        select(OAuthToken.id).where(*_usable_tokens(event_id), OAuthToken.client_id == client_id).limit(1)
    )
    if connected is None:
        return False
    await session.run_sync(queue_for_event, event_id, CONNECTION_REVOKED, client_id)
    await session.execute(
        update(OAuthToken)
        .where(OAuthToken.event_id == event_id, OAuthToken.client_id == client_id, OAuthToken.revoked.is_(False))
        .values(revoked=True)
    )
    # Connecting again asks for consent again.
    await session.execute(
        delete(OAuthConsentGrant).where(
            OAuthConsentGrant.event_id == event_id, OAuthConsentGrant.client_id == client_id
        )
    )
    session.add(
        OAuthAuditLog(
            token_id=connected,
            client_id=client_id,
            event_id=event_id,
            action="app_disconnected",
            request_path=f"/admin/events/{event_id}/apps/{client_id}/disconnect",
            status_code=303,
        )
    )
    return True
