from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import secrets
import socket

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.auth import require_oauth_scope
from portal.database import get_db_session
from portal.models import (
    DeveloperAccount,
    Event,
    OAuthAuditLog,
    OAuthClient,
    OAuthToken,
    User,
    WebhookDelivery,
    WebhookSubscription,
)
from portal.webhooks.events import SUPPORTED_EVENT_TYPES, validate_event_types

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])

require_webhooks_manage = require_oauth_scope("webhooks:manage")


class WebhookCreate(BaseModel):
    target_url: str
    event_types: list[str] = Field(
        ...,
        description=(
            f"List of event names to subscribe to. Supported event types: {', '.join(sorted(SUPPORTED_EVENT_TYPES))}"
        ),
    )


class WebhookResponse(BaseModel):
    id: int
    target_url: str
    event_types: list[str]
    is_active: bool
    secret_key: str | None = None
    event_id: int | None = None


# host.docker.internal is how a container reaches an app that runs on the developer's machine.
_DEV_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE_PREFIX = ipaddress.IPv6Network("::/96")


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _IPV4_COMPATIBLE_PREFIX:
            return True
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return not ip.is_global or ip.is_multicast


async def validate_ssrf(url: str) -> list[str] | None:
    """Resolve every A and AAAA record of a webhook URL and return the vetted IPs.

    Delivery must connect to one of the returned IPs rather than resolving the
    name again, otherwise a DNS answer that changes after this check (rebinding)
    reaches internal services. Returns None for this machine in development.
    """
    try:
        parsed = httpx.URL(url)
        if os.getenv("ENVIRONMENT") == "development" and parsed.host in _DEV_LOCAL_HOSTS:
            return None

        if parsed.scheme != "https":
            raise ValueError("Webhook URLs must use HTTPS.")
        if not parsed.host:
            raise ValueError("Invalid hostname.")
        if parsed.port is not None and not 0 < parsed.port < 65536:
            raise ValueError("Invalid port.")

        infos = await asyncio.get_running_loop().getaddrinfo(
            parsed.raw_host.decode("ascii"), None, type=socket.SOCK_STREAM
        )
        ips = list(dict.fromkeys(info[4][0] for info in infos))
        for ip in ips:
            if _is_forbidden_ip(ipaddress.ip_address(ip)):
                raise ValueError(f"Webhook URL resolves to a forbidden internal IP address ({ip}).")
        return ips
    except (httpx.InvalidURL, ValueError, OSError) as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid webhook URL: {e}") from e


async def _require_active_webhook_context(db: AsyncSession, token: OAuthToken) -> tuple[OAuthClient, Event]:
    """Verify the token's OAuth client, approved developer account, active user, and non-deleted event."""
    client = (await db.execute(select(OAuthClient).where(OAuthClient.id == token.client_id))).scalars().first()
    if not client or client.status != "active" or client.developer_account_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid client")

    dev_account = await db.get(DeveloperAccount, client.developer_account_id)
    if not dev_account or dev_account.status != "approved":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Developer account is not approved")

    user = await db.get(User, token.user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is inactive")

    if dev_account.user_id != token.user_id:
        owner_user = await db.get(User, dev_account.user_id)
        if not owner_user or not owner_user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Developer account owner is inactive")

    event = (
        await db.execute(select(Event).where(Event.id == token.event_id, Event.deleted_at.is_(None)))
    ).scalars().first()
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    return client, event


async def reconcile_subscriptions(
    db: AsyncSession, developer_account_id: int, *, event_id: int | None = None
) -> list[WebhookSubscription]:
    """Reconcile subscriptions with unsupported event names or unscoped legacy rows.

    Prunes unsupported event types from pre-existing subscriptions belonging to
    the specified developer account. Deactivates any legacy unscoped rows
    (``event_id IS NULL``) or rows with no valid event types remaining so they
    cannot leak cross-tenant events or exhaust quota.
    """
    if developer_account_id is None:
        return []

    stmt = select(WebhookSubscription).where(WebhookSubscription.developer_account_id == developer_account_id)
    if event_id is not None:
        stmt = stmt.where(or_(WebhookSubscription.event_id == event_id, WebhookSubscription.event_id.is_(None)))
    result = await db.execute(stmt)
    subs = result.scalars().all()
    modified = False

    for sub in subs:
        valid_events = sorted({e for e in sub.event_types if e in SUPPORTED_EVENT_TYPES})
        changed = False

        if sub.event_types != valid_events:
            sub.event_types = valid_events
            changed = True

        if (not valid_events or sub.event_id is None) and sub.is_active:
            sub.is_active = False
            changed = True

        if changed:
            db.add(sub)
            modified = True

    if modified:
        await db.flush()

    return list(subs)


@router.post("", response_model=WebhookResponse, status_code=status.HTTP_201_CREATED)
async def create_webhook(
    data: WebhookCreate,
    response: Response = None,
    token: OAuthToken = Depends(require_webhooks_manage),
    db: AsyncSession = Depends(get_db_session),
):
    """Create or update a webhook subscription for the authenticated client.

    Validates the target URL against SSRF and event_types against supported events.
    Reconciles pre-existing subscriptions for the developer account so stale
    unsupported subscriptions do not exhaust quota. Reactivates existing
    subscriptions for the same URL idempotently and prunes duplicate records.
    """
    await validate_ssrf(data.target_url)

    try:
        validated_event_types = validate_event_types(data.event_types)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    client, event = await _require_active_webhook_context(db, token)

    # Serialize webhook operations per developer account and re-verify approval/event state under lock
    is_sqlite = db.get_bind().dialect.name == "sqlite"
    dev_stmt = (
        select(DeveloperAccount)
        .where(DeveloperAccount.id == client.developer_account_id)
        .execution_options(populate_existing=True)
    )
    if not is_sqlite:
        dev_stmt = dev_stmt.with_for_update()
    locked_dev = (await db.execute(dev_stmt)).scalars().first()
    if not locked_dev or locked_dev.status != "approved":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Developer account is not approved")

    event_stmt = select(Event).where(Event.id == event.id).execution_options(populate_existing=True)
    if not is_sqlite:
        event_stmt = event_stmt.with_for_update()
    locked_event = (await db.execute(event_stmt)).scalars().first()
    if not locked_event or locked_event.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    # Reconcile pre-existing subscriptions so stale unsupported/unscoped rows do not consume quota
    await reconcile_subscriptions(db, client.developer_account_id, event_id=event.id)

    from portal.config import settings

    max_subs = getattr(settings, "max_webhook_subscriptions", 50)

    # Idempotency Check: scoped to (developer_account_id, event_id, target_url) and the calling OAuth client
    # (or legacy clientless rows) so separate clients on the same event cannot hijack each other's secrets.
    existing_subs_result = await db.execute(
        select(WebhookSubscription)
        .where(
            WebhookSubscription.developer_account_id == client.developer_account_id,
            or_(WebhookSubscription.oauth_client_id == client.id, WebhookSubscription.oauth_client_id.is_(None)),
            WebhookSubscription.event_id == event.id,
            WebhookSubscription.target_url == data.target_url,
        )
        .order_by(WebhookSubscription.id.asc())
    )
    existing_subs = existing_subs_result.scalars().all()

    if existing_subs:
        sub = existing_subs[0]
        # Check active quota before reactivating an inactive subscription
        if not sub.is_active:
            count_result = await db.execute(
                select(WebhookSubscription).where(
                    WebhookSubscription.developer_account_id == client.developer_account_id,
                    WebhookSubscription.event_id == event.id,
                    WebhookSubscription.is_active.is_(True),
                )
            )
            active_subs = count_result.scalars().all()
            # Account for active duplicates in existing_subs[1:] that pruning will delete
            active_duplicates_count = sum(1 for s in existing_subs[1:] if s.is_active)
            projected_active_count = len(active_subs) - active_duplicates_count + 1
            if projected_active_count > max_subs:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Maximum webhook subscriptions reached"
                )

        sub.event_types = validated_event_types
        sub.oauth_client_id = client.id
        sub.is_active = True
        sub.consecutive_failures = 0
        if not sub.secret_key:
            sub.secret_key = f"whsec_{secrets.token_urlsafe(32)}"

        # Prune any duplicate subscriptions for this exact target_url,
        # reassigning outstanding deliveries to the surviving subscription
        for duplicate in existing_subs[1:]:
            await db.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.subscription_id == duplicate.id)
                .values(subscription_id=sub.id)
            )
            await db.delete(duplicate)

        audit = OAuthAuditLog(
            token_id=token.id,
            client_id=client.id,
            event_id=event.id,
            action="webhook.updated",
            request_path="/api/v1/webhooks",
            status_code=status.HTTP_200_OK,
        )
        db.add(audit)
        await db.flush()

        if response is not None:
            response.status_code = status.HTTP_200_OK

        return WebhookResponse(
            id=sub.id,
            target_url=sub.target_url,
            event_types=sub.event_types,
            is_active=sub.is_active,
            secret_key=sub.secret_key,
            event_id=sub.event_id,
        )

    # Quota Check for newly created webhook subscriptions (per developer account & event)
    count_result = await db.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.developer_account_id == client.developer_account_id,
            WebhookSubscription.event_id == event.id,
            WebhookSubscription.is_active.is_(True),
        )
    )
    active_subs = count_result.scalars().all()
    if len(active_subs) >= max_subs:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Maximum webhook subscriptions reached"
        )

    secret_key = f"whsec_{secrets.token_urlsafe(32)}"

    sub = WebhookSubscription(
        developer_account_id=client.developer_account_id,
        event_id=event.id,
        oauth_client_id=client.id,
        target_url=data.target_url,
        event_types=validated_event_types,
        secret_key=secret_key,
        is_active=True,
    )
    db.add(sub)
    await db.flush()  # Using flush because the context manager handles commit

    # Audit log
    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=client.id,
        event_id=event.id,
        action="webhook.created",
        request_path="/api/v1/webhooks",
        status_code=status.HTTP_201_CREATED,
    )
    db.add(audit)
    await db.flush()

    return WebhookResponse(
        id=sub.id,
        target_url=sub.target_url,
        event_types=sub.event_types,
        is_active=sub.is_active,
        secret_key=sub.secret_key,
        event_id=sub.event_id,
    )


@router.get("", response_model=list[WebhookResponse])
async def list_webhooks(
    token: OAuthToken = Depends(require_webhooks_manage),
    db: AsyncSession = Depends(get_db_session),
):
    """List webhook subscriptions for the authenticated developer account and token event."""
    client, event = await _require_active_webhook_context(db, token)

    result = await db.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.developer_account_id == client.developer_account_id,
            or_(WebhookSubscription.oauth_client_id == client.id, WebhookSubscription.oauth_client_id.is_(None)),
            WebhookSubscription.event_id == event.id,
        )
    )
    subs = result.scalars().all()

    return [
        WebhookResponse(
            id=s.id,
            target_url=s.target_url,
            event_types=sorted({e for e in s.event_types if e in SUPPORTED_EVENT_TYPES}),
            is_active=s.is_active and any(e in SUPPORTED_EVENT_TYPES for e in s.event_types),
            secret_key=None,
            event_id=s.event_id,
        )
        for s in subs
    ]


@router.get("/events", response_model=list[str])
async def list_available_events(
    token: OAuthToken = Depends(require_webhooks_manage),
) -> list[str]:
    """Return all supported webhook event types in sorted order.

    Requires the webhooks:manage OAuth scope.
    """
    return sorted(SUPPORTED_EVENT_TYPES)


@router.delete("/{sub_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(
    sub_id: int,
    token: OAuthToken = Depends(require_webhooks_manage),
    db: AsyncSession = Depends(get_db_session),
):
    """Delete an existing webhook subscription scoped to the token's developer account and event."""
    client, event = await _require_active_webhook_context(db, token)

    result = await db.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.id == sub_id,
            WebhookSubscription.developer_account_id == client.developer_account_id,
            or_(WebhookSubscription.oauth_client_id == client.id, WebhookSubscription.oauth_client_id.is_(None)),
            WebhookSubscription.event_id == event.id,
        )
    )
    sub = result.scalars().first()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    await db.delete(sub)

    # Audit log
    audit = OAuthAuditLog(
        token_id=token.id,
        client_id=client.id,
        event_id=event.id,
        action="webhook.deleted",
        request_path=f"/api/v1/webhooks/{sub_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    db.add(audit)
    await db.flush()
