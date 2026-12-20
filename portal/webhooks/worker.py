from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, select, update
from sqlalchemy.exc import SQLAlchemyError

from portal.database import get_session
from portal.models import OAuthAuditLog, WebhookDelivery, WebhookSubscription
from portal.routers.webhooks import validate_ssrf
from portal.webhooks.events import (
    SUPPORTED_EVENT_TYPES,
)

logger = logging.getLogger(__name__)


async def enqueue_webhook(event_type: str, payload: dict) -> None:
    """Helper to insert a new webhook delivery into the queue.

    Validates that the event type is supported before looking up active
    subscriptions and creating pending delivery records in the database.
    """
    if event_type not in SUPPORTED_EVENT_TYPES:
        raise ValueError(f"Unknown webhook event type: {event_type!r}")
    try:
        async with get_session() as db:
            result = await db.execute(select(WebhookSubscription).where(WebhookSubscription.is_active.is_(True)))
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


# A claimed delivery keeps status "delivering" until this lease runs out. If the
# worker stops before it saves the result, the delivery is claimed again after
# the lease, so it is not left in "delivering" for good.
CLAIM_LEASE = timedelta(minutes=5)
CLAIM_BATCH_SIZE = 10


@dataclass(frozen=True)
class DeliveryJob:
    """What sending one delivery needs, read before the request goes out."""

    delivery_id: int
    event_type: str
    payload_version: str
    payload: dict
    # None when the subscription is inactive or deleted.
    target_url: str | None
    secret_key: str | None


@dataclass(frozen=True)
class DeliveryOutcome:
    """The result of sending one delivery, saved after the request."""

    success: bool = False
    last_error: str | None = None
    # Set when the delivery is dead without an attempt (inactive subscription, SSRF).
    dead_error: str | None = None


def delivery_job(delivery: WebhookDelivery, sub: WebhookSubscription | None) -> DeliveryJob:
    active = sub is not None and sub.is_active
    return DeliveryJob(
        delivery_id=delivery.id,
        event_type=delivery.event_type,
        payload_version=delivery.payload_version,
        payload=delivery.payload,
        target_url=sub.target_url if active else None,
        secret_key=sub.secret_key if active else None,
    )


async def send_delivery(client: httpx.AsyncClient, job: DeliveryJob) -> DeliveryOutcome:
    """Validate the target and send the delivery. It does not use the database."""
    if job.target_url is None:
        return DeliveryOutcome(dead_error="Subscription is inactive or deleted.")

    try:
        vetted_ips = await validate_ssrf(job.target_url)
    except HTTPException as e:
        if not isinstance(e.__cause__, socket.gaierror):
            return DeliveryOutcome(dead_error=f"SSRF Validation failed at dispatch: {e}")
        return DeliveryOutcome(last_error=f"DNS resolution failed: {e.__cause__}")

    envelope = {
        "delivery_id": job.delivery_id,
        "event_type": job.event_type,
        "payload_version": job.payload_version,
        "data": job.payload,
    }
    payload_str = json.dumps(envelope)
    timestamp = int(time.time())
    signature = sign_payload(job.secret_key, payload_str, timestamp)

    headers = {"Content-Type": "application/json", "X-VoxBento-Signature": f"t={timestamp},v1={signature}"}

    try:
        response = await post_to_vetted_ip(client, job.target_url, vetted_ips, payload_str, headers)
        response.raise_for_status()
    except httpx.RequestError as e:
        return DeliveryOutcome(last_error=f"Request error: {str(e)}")
    except httpx.HTTPStatusError as e:
        return DeliveryOutcome(last_error=f"HTTP error: {e.response.status_code}")
    return DeliveryOutcome(success=True)


async def apply_delivery_outcome(
    db, delivery: WebhookDelivery, sub: WebhookSubscription | None, outcome: DeliveryOutcome
) -> None:
    """Save the outcome of an attempt on the delivery and its subscription."""
    if outcome.dead_error is not None:
        delivery.status = "dead"
        delivery.last_error = outcome.dead_error
        return

    delivery.attempt_count += 1

    if outcome.success:
        delivery.status = "succeeded"
        delivery.last_error = None
        if sub is None:
            return
        try:
            await db.refresh(sub)
            if sub.consecutive_failures > 0:
                sub.consecutive_failures = 0
                db.add(sub)
        except SQLAlchemyError as err:
            logger.debug("Failed to refresh subscription %s on delivery success: %s", sub.id, err)
    else:
        delivery.last_error = outcome.last_error
        if delivery.attempt_count >= 4:
            delivery.status = "dead"
            if sub is None:
                return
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
            backoff_seconds = 2**delivery.attempt_count
            delivery.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)


async def _load_subscription(db, subscription_id: int, *, lock: bool = False) -> WebhookSubscription | None:
    stmt = select(WebhookSubscription).where(WebhookSubscription.id == subscription_id)
    if lock:
        stmt = stmt.with_for_update()
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return result.scalars().first()


async def process_delivery(client: httpx.AsyncClient, db, delivery: WebhookDelivery) -> None:
    """Send one delivery and save the outcome in the given session."""
    sub = await _load_subscription(db, delivery.subscription_id)
    outcome = await send_delivery(client, delivery_job(delivery, sub))
    await apply_delivery_outcome(db, delivery, sub, outcome)


def _claimable(now: datetime):
    """Due retries, and claims whose lease ran out before their result was saved."""
    return and_(
        WebhookDelivery.status.in_(["pending", "failed", "delivering"]),
        WebhookDelivery.next_attempt_at <= now,
    )


async def claim_due_deliveries(limit: int = CLAIM_BATCH_SIZE) -> list[tuple[int, datetime]]:
    """Claim due deliveries in a short transaction of its own.

    Returns the id and lease of each claimed delivery. The lease is stored in
    next_attempt_at, and only the worker that holds it may save the result.
    """
    now = datetime.now(timezone.utc)
    due = select(WebhookDelivery.id).where(_claimable(now)).order_by(WebhookDelivery.next_attempt_at).limit(limit)
    stmt = (
        update(WebhookDelivery)
        # Checked again in the UPDATE, so a delivery another worker claimed
        # after this subquery ran is not claimed a second time.
        .where(WebhookDelivery.id.in_(due), _claimable(now))
        .values(status="delivering", next_attempt_at=now + CLAIM_LEASE)
        .returning(WebhookDelivery.id, WebhookDelivery.next_attempt_at)
        .execution_options(synchronize_session=False)
    )
    async with get_session() as db:
        result = await db.execute(stmt)
        return [(row.id, row.next_attempt_at) for row in result.all()]


def _holds_claim(delivery_id: int, lease: datetime):
    """This worker still holds the claim: nobody claimed the delivery again after its lease."""
    return and_(
        WebhookDelivery.id == delivery_id,
        WebhookDelivery.status == "delivering",
        WebhookDelivery.next_attempt_at == lease,
    )


async def _load_delivery_job(delivery_id: int, lease: datetime) -> DeliveryJob | None:
    async with get_session() as db:
        result = await db.execute(select(WebhookDelivery).where(_holds_claim(delivery_id, lease)))
        delivery = result.scalars().first()
        if delivery is None:
            return None
        sub = await _load_subscription(db, delivery.subscription_id)
        return delivery_job(delivery, sub)


async def _save_delivery_outcome(delivery_id: int, lease: datetime, outcome: DeliveryOutcome) -> None:
    async with get_session() as db:
        # Write first: this checks the claim and locks the delivery row. On SQLite it also takes
        # the write lock before anything is read, so two saves for the same subscription run one
        # after the other and each counts its failure on top of the other's.
        held = await db.execute(
            update(WebhookDelivery)
            .where(_holds_claim(delivery_id, lease))
            .values(status=WebhookDelivery.status)
            .returning(WebhookDelivery.id)
            .execution_options(synchronize_session=False)
        )
        if held.first() is None:
            logger.warning("Webhook delivery %s was claimed again before its result was saved", delivery_id)
            return
        result = await db.execute(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id).execution_options(populate_existing=True)
        )
        delivery = result.scalars().one()
        # Locked on PostgreSQL for the same reason: the failure count is read, then written.
        sub = await _load_subscription(db, delivery.subscription_id, lock=True)
        await apply_delivery_outcome(db, delivery, sub, outcome)


async def run_worker_iteration(client: httpx.AsyncClient) -> bool:
    """Claim and send one batch of due deliveries. Returns whether any was claimed.

    No database transaction is open while a request is out, so a slow receiver
    does not hold the SQLite write lock that other writes need.
    """
    claimed = await claim_due_deliveries()
    for delivery_id, lease in claimed:
        # One delivery failing must not hold up the rest of the batch. A delivery
        # that failed here keeps its claim, is not counted as an attempt, and is
        # sent again once its lease runs out.
        try:
            job = await _load_delivery_job(delivery_id, lease)
            if job is None:
                continue
            outcome = await send_delivery(client, job)
            await _save_delivery_outcome(delivery_id, lease, outcome)
        except SQLAlchemyError as e:
            logger.error("Could not save the result of webhook delivery %s: %s", delivery_id, e)
        except Exception:
            # A bug in the worker, not a receiver failure: log it in full.
            logger.exception("Unexpected error while sending webhook delivery %s", delivery_id)
    return bool(claimed)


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
                claimed = await run_worker_iteration(client)
                if not claimed:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Webhook worker error: {e}", exc_info=True)
                await asyncio.sleep(5)
