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
from sqlalchemy import exists, select, update
from sqlalchemy.exc import SQLAlchemyError

from portal.booth_identity import parse_booth_id
from portal.database import get_session
from portal.models import (
    Event,
    OAuthAuditLog,
    OAuthClient,
    OAuthToken,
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


async def enqueue_webhook(event_type: str, payload: dict) -> None:
    """Helper to insert a new webhook delivery into the queue.

    Validates that the event type is supported before looking up active
    subscriptions and creating pending delivery records in the database.
    Only apps connected to the booth's event receive it: other apps must not
    learn about its booths. A payload without a valid booth ID is sent to nobody.
    """
    if event_type not in SUPPORTED_EVENT_TYPES:
        raise ValueError(f"Unknown webhook event type: {event_type!r}")
    try:
        event_slug, _room_id, _language_code = parse_booth_id(str(payload.get("booth_id", "")))
    except ValueError:
        logger.warning("Not sending %s webhook: the payload names no valid booth", event_type)
        return
    try:
        async with get_session() as db:
            connected = exists().where(
                OAuthClient.developer_account_id == WebhookSubscription.developer_account_id,
                OAuthToken.client_id == OAuthClient.id,
                OAuthToken.event_id == Event.id,
                OAuthToken.revoked.is_(False),
                Event.slug == event_slug,
                Event.deleted_at.is_(None),
            )
            result = await db.execute(
                select(WebhookSubscription).where(WebhookSubscription.is_active.is_(True), connected)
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
    result = await db.execute(select(WebhookSubscription).where(WebhookSubscription.id == delivery.subscription_id))
    sub = result.scalars().first()

    if not sub or not sub.is_active:
        delivery.status = "dead"
        delivery.last_error = "Subscription is inactive or deleted."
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

                    from portal.models import OAuthClient

                    client_result = await db.execute(
                        select(OAuthClient)
                        .where(OAuthClient.developer_account_id == sub.developer_account_id)
                        .order_by(OAuthClient.id)
                    )
                    dev_client = client_result.scalars().first()

                    audit = OAuthAuditLog(
                        client_id=dev_client.id if dev_client else None,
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
