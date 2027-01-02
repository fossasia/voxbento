from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from portal.booth_identity import parse_booth_id
from portal.database import get_session
from portal.models import (
    DeveloperAccount,
    Event,
    OAuthAuditLog,
    OAuthClient,
    User,
    WebhookDelivery,
    WebhookSubscription,
)
from portal.routers.webhooks import validate_ssrf
from portal.webhooks.events import (
    SUPPORTED_EVENT_TYPES,
)

logger = logging.getLogger(__name__)

# 2, 4, 8, ... seconds between attempts, then every 5 minutes: about half an hour in all. A receiver that
# restarts or is being deployed gets what it missed.
MAX_ATTEMPTS = 13
MAX_BACKOFF_SECONDS = 300


async def _resolve_active_event_id(db, payload: dict) -> int | None:
    """Resolve the active, non-deleted Event ID for a webhook payload, or None to fail closed."""
    if not isinstance(payload, dict):
        return None
    raw_event_slug = payload.get("event_slug")
    slug_from_field = (
        raw_event_slug.strip().lower() if isinstance(raw_event_slug, str) and raw_event_slug.strip() else None
    )
    slug_from_booth = None
    booth_id = payload.get("booth_id")
    if isinstance(booth_id, str) and booth_id.strip():
        try:
            slug_from_booth, _, _ = parse_booth_id(booth_id)
            slug_from_booth = slug_from_booth.strip().lower()
        except ValueError:
            slug_from_booth = None

    if slug_from_field and slug_from_booth and slug_from_field != slug_from_booth:
        logger.warning(
            "Skipping webhook: payload event_slug %r does not match booth_id event %r",
            slug_from_field,
            slug_from_booth,
        )
        return None

    event_slug = slug_from_field or slug_from_booth
    if not event_slug:
        logger.warning("Skipping webhook: unable to resolve event_slug from payload")
        return None

    return await db.scalar(select(Event.id).where(Event.slug == event_slug, Event.deleted_at.is_(None)))


async def _subscription_eligible(db, subscription_id: int) -> tuple[WebhookSubscription | None, str | None]:
    """Verify at dispatch time that the subscription, event, developer account, owner user, and OAuth client remain authorized."""
    row = (
        await db.execute(
            select(WebhookSubscription, DeveloperAccount, User, Event, OAuthClient)
            .outerjoin(DeveloperAccount, WebhookSubscription.developer_account_id == DeveloperAccount.id)
            .outerjoin(User, DeveloperAccount.user_id == User.id)
            .outerjoin(Event, WebhookSubscription.event_id == Event.id)
            .outerjoin(OAuthClient, WebhookSubscription.oauth_client_id == OAuthClient.id)
            .where(WebhookSubscription.id == subscription_id)
        )
    ).first()
    if row is None:
        return None, "Subscription is inactive or deleted."
    sub, dev_account, user, event, oauth_client = row
    if not sub.is_active or sub.event_id is None:
        return None, "Subscription is inactive or unscoped."
    if event is None or event.deleted_at is not None:
        return None, "Event is deleted or unavailable."
    if dev_account is None or dev_account.status != "approved":
        return None, "Developer account is not approved."
    if user is None or not user.is_active:
        return None, "Developer account owner is inactive."
    if oauth_client is None or oauth_client.status != "active":
        return None, "OAuth client is missing or inactive."
    return sub, None


async def enqueue_webhook(event_type: str, payload: dict) -> None:
    """Helper to insert a new webhook delivery into the queue.

    Validates that the event type is supported and resolves an active event
    before looking up event-scoped subscriptions for approved developers
    with active owners and active OAuth clients.
    """
    if event_type not in SUPPORTED_EVENT_TYPES:
        raise ValueError(f"Unknown webhook event type: {event_type!r}")
    try:
        async with get_session() as db:
            event_id = await _resolve_active_event_id(db, payload)
            if event_id is None:
                return

            result = await db.execute(
                select(WebhookSubscription)
                .join(DeveloperAccount, WebhookSubscription.developer_account_id == DeveloperAccount.id)
                .join(User, DeveloperAccount.user_id == User.id)
                .join(OAuthClient, WebhookSubscription.oauth_client_id == OAuthClient.id)
                .where(
                    WebhookSubscription.is_active.is_(True),
                    WebhookSubscription.event_id == event_id,
                    DeveloperAccount.status == "approved",
                    User.is_active.is_(True),
                    OAuthClient.status == "active",
                )
            )
            subs = result.scalars().all()

            deliveries = []
            for sub in subs:
                if event_type in sub.event_types:
                    delivery = WebhookDelivery(
                        subscription_id=sub.id,
                        event_type=event_type,
                        payload=payload,
                        payload_version="1",
                        status="pending",
                    )
                    deliveries.append(delivery)

            if deliveries:
                db.add_all(deliveries)
                await db.flush()
    except Exception as e:
        logger.error(f"Failed to enqueue webhook: {e}", exc_info=True)


_real_enqueue_webhook = enqueue_webhook


def sign_payload(secret: str, payload_str: str, timestamp: int) -> str:
    """Generate the X-VoxBento-Signature HMAC-SHA256."""
    mac = hmac.new(secret.encode(), msg=f"{timestamp}.{payload_str}".encode(), digestmod=hashlib.sha256)
    return mac.hexdigest()


async def post_to_vetted_ip(
    client: httpx.AsyncClient, target_url: str, vetted_ips: list[str] | None, content: str, headers: dict
) -> httpx.Response:
    """POST to the IPs vetted by validate_ssrf, keeping the original Host header and TLS hostname."""
    if vetted_ips is None:
        return await client.post(target_url, content=content, headers=headers)

    url = httpx.URL(target_url)
    headers = {**headers, "Host": url.netloc.decode("ascii")}
    extensions = {"sni_hostname": url.raw_host.decode("ascii")}
    # One address per family falls back across IPv6 and IPv4 without letting a name with
    # many unreachable records hold the worker for one connect timeout each.
    first_per_family: dict[bool, str] = {}
    for ip in vetted_ips:
        first_per_family.setdefault(":" in ip, ip)
    *fallbacks, last = first_per_family.values()
    for ip in fallbacks:
        try:
            return await client.post(url.copy_with(host=ip), content=content, headers=headers, extensions=extensions)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
    return await client.post(url.copy_with(host=last), content=content, headers=headers, extensions=extensions)


async def process_delivery(client: httpx.AsyncClient, db, delivery: WebhookDelivery) -> None:
    sub, ineligible_reason = await _subscription_eligible(db, delivery.subscription_id)

    if sub is None:
        delivery.status = "dead"
        delivery.last_error = ineligible_reason or "Subscription is inactive or deleted."
        return

    payload_event_id = await _resolve_active_event_id(db, delivery.payload)
    if payload_event_id is None or payload_event_id != sub.event_id:
        delivery.status = "dead"
        delivery.last_error = "Queued payload event does not match subscription event."
        return

    last_error = None
    try:
        vetted_ips = await validate_ssrf(sub.target_url)
    except HTTPException as e:
        if not isinstance(e.__cause__, socket.gaierror):
            delivery.status = "dead"
            delivery.last_error = f"SSRF Validation failed at dispatch: {e}"
            return
        last_error = f"DNS resolution failed: {e.__cause__}"

    envelope = {
        "delivery_id": delivery.id,
        "event_type": delivery.event_type,
        "payload_version": delivery.payload_version,
        "data": delivery.payload,
    }
    payload_str = json.dumps(envelope)
    timestamp = int(time.time())
    signature = sign_payload(sub.secret_key, payload_str, timestamp)

    headers = {"Content-Type": "application/json", "X-VoxBento-Signature": f"t={timestamp},v1={signature}"}

    delivery.attempt_count += 1
    success = False

    try:
        if last_error is None:
            response = await post_to_vetted_ip(client, sub.target_url, vetted_ips, payload_str, headers)
            response.raise_for_status()
            success = True
    except httpx.RequestError as e:
        last_error = f"Request error: {str(e)}"
    except httpx.HTTPStatusError as e:
        last_error = f"HTTP error: {e.response.status_code}"

    if success:
        delivery.status = "succeeded"
        delivery.last_error = None
        try:
            await db.refresh(sub)
            if sub.consecutive_failures > 0:
                sub.consecutive_failures = 0
                db.add(sub)
        except SQLAlchemyError as err:
            logger.debug("Failed to refresh subscription %s on delivery success: %s", sub.id, err)
    else:
        delivery.last_error = last_error
        if delivery.attempt_count >= MAX_ATTEMPTS:
            delivery.status = "dead"
            try:
                await db.refresh(sub)
                sub.consecutive_failures += 1

                if sub.consecutive_failures >= 5:
                    sub.is_active = False

                    audit_client_id = sub.oauth_client_id
                    if audit_client_id is None:
                        client_result = await db.execute(
                            select(OAuthClient.id)
                            .where(OAuthClient.developer_account_id == sub.developer_account_id)
                            .order_by(OAuthClient.id)
                        )
                        audit_client_id = client_result.scalars().first()

                    audit = OAuthAuditLog(
                        client_id=audit_client_id,
                        event_id=sub.event_id,
                        action="webhook.circuit_breaker_tripped",
                        request_path=f"/dispatch/{sub.id}",
                        status_code=500,
                    )
                    db.add(audit)
                db.add(sub)
            except SQLAlchemyError as err:
                logger.debug("Failed to refresh subscription %s on delivery failure: %s", sub.id, err)

        else:
            delivery.status = "failed"
            backoff_seconds = min(2**delivery.attempt_count, MAX_BACKOFF_SECONDS)
            delivery.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)


async def webhook_worker_loop():
    """Background polling worker for webhooks."""
    # Delivery connects to the IP vetted by validate_ssrf. Pooled connections are keyed by
    # that IP, so keep-alive would reuse a TLS session verified for one webhook hostname for
    # another. The explicit transport also skips environment proxies, which would tunnel to
    # the IP and verify TLS against it.
    transport = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))
    async with httpx.AsyncClient(timeout=5.0, transport=transport) as client:
        while True:
            try:
                claimed = False
                async with get_session() as db:
                    now = datetime.now(timezone.utc)

                    subquery = (
                        select(WebhookDelivery.id)
                        .where(WebhookDelivery.status.in_(["pending", "failed"]))
                        .where(WebhookDelivery.next_attempt_at <= now)
                        .limit(10)
                    )

                    stmt = (
                        update(WebhookDelivery)
                        .where(WebhookDelivery.id.in_(subquery))
                        .values(status="delivering")
                        .returning(WebhookDelivery)
                    )

                    result = await db.execute(stmt)
                    claimed_deliveries = result.scalars().all()

                    if claimed_deliveries:
                        claimed = True
                        for delivery in claimed_deliveries:
                            await process_delivery(client, db, delivery)
                        await db.flush()

                # Sleep OUTSIDE the database session to release the SQLite lock
                if not claimed:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Webhook worker error: {e}", exc_info=True)
                await asyncio.sleep(5)
