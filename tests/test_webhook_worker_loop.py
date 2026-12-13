"""Tests for the webhook worker loop on a file-backed SQLite database.

The worker claims deliveries, sends them and saves the results in separate
short transactions, so no transaction is open while a request is out (#1059).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select, update

from portal import database
from portal.models import DeveloperAccount, User, WebhookDelivery, WebhookSubscription
from portal.webhooks import worker


@pytest.fixture
async def file_db(tmp_path):
    """A file-backed SQLite database, with the app's WAL and busy_timeout settings."""
    database.configure(f"sqlite+aiosqlite:///{tmp_path / 'webhooks.db'}")
    await database.init_db()
    yield
    await database.dispose()


async def _seed(*, deliveries=1, status="pending", next_attempt_at=None):
    """A user, a subscription of theirs and some due deliveries. Returns the user id."""
    async with database.get_session() as db:
        user = User(email="owner@example.invalid", display_name="Before")
        db.add(user)
        await db.flush()
        account = DeveloperAccount(user_id=user.id, status="approved")
        db.add(account)
        await db.flush()
        sub = WebhookSubscription(
            developer_account_id=account.id,
            target_url="https://receiver.example.invalid/webhook",
            event_types=["session.status_changed"],
            secret_key="secret",
        )
        db.add(sub)
        await db.flush()
        for number in range(deliveries):
            delivery = WebhookDelivery(
                subscription_id=sub.id,
                event_type="session.status_changed",
                payload={"number": number},
                status=status,
            )
            if next_attempt_at is not None:
                delivery.next_attempt_at = next_attempt_at
            db.add(delivery)
        return user.id


async def _deliveries():
    async with database.get_session() as db:
        result = await db.execute(select(WebhookDelivery).order_by(WebhookDelivery.id))
        return result.scalars().all()


def _ok_response():
    response = MagicMock()
    response.raise_for_status = MagicMock()
    return response


@pytest.fixture
def vetted():
    """DNS validation passes without a lookup."""
    with patch.object(worker, "validate_ssrf", AsyncMock(return_value=["93.184.216.34"])):
        yield


@pytest.mark.anyio
async def test_other_writes_go_through_while_a_delivery_is_out(file_db, vetted):
    """The worker used to send every request of a batch inside the transaction
    that claimed it, so a write elsewhere waited for the receivers and failed
    with "database is locked" once busy_timeout ran out."""
    user_id = await _seed(deliveries=2)
    writes = []

    async def receiver(client, url, ips, payload, headers):
        # Another request of the app writes while the receiver is still answering.
        async with database.get_session() as db:
            await db.execute(update(User).where(User.id == user_id).values(display_name=f"After {len(writes)}"))
        writes.append(url)
        return _ok_response()

    with patch.object(worker, "post_to_vetted_ip", side_effect=receiver):
        assert await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient)) is True

    assert len(writes) == 2
    async with database.get_session() as db:
        assert (await db.get(User, user_id)).display_name == "After 1"
    assert [d.status for d in await _deliveries()] == ["succeeded", "succeeded"]
    assert [d.attempt_count for d in await _deliveries()] == [1, 1]


@pytest.mark.anyio
async def test_a_failed_attempt_is_saved_with_a_backoff(file_db, vetted):
    await _seed()
    before = datetime.now(timezone.utc)

    failing = AsyncMock(side_effect=httpx.ConnectError("refused"))
    with patch.object(worker, "post_to_vetted_ip", failing):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    (delivery,) = await _deliveries()
    assert delivery.status == "failed"
    assert delivery.attempt_count == 1
    assert delivery.last_error == "Request error: refused"
    assert delivery.next_attempt_at.replace(tzinfo=timezone.utc) >= before + timedelta(seconds=2)


@pytest.mark.anyio
async def test_a_claim_whose_lease_ran_out_is_sent_again(file_db, vetted):
    """A worker that stopped after claiming leaves the delivery in "delivering".
    Once the lease is over another worker claims and sends it."""
    await _seed(status="delivering", next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1))

    sent = AsyncMock(return_value=_ok_response())
    with patch.object(worker, "post_to_vetted_ip", sent):
        assert await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient)) is True

    sent.assert_awaited_once()
    assert [d.status for d in await _deliveries()] == ["succeeded"]


@pytest.mark.anyio
async def test_a_claim_within_its_lease_is_not_claimed_again(file_db, vetted):
    await _seed(status="delivering", next_attempt_at=datetime.now(timezone.utc) + timedelta(minutes=1))

    sent = AsyncMock(return_value=_ok_response())
    with patch.object(worker, "post_to_vetted_ip", sent):
        assert await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient)) is False

    sent.assert_not_awaited()
    assert [d.status for d in await _deliveries()] == ["delivering"]


@pytest.mark.anyio
async def test_a_result_is_not_saved_over_a_newer_claim(file_db, vetted):
    """If the lease ran out and another worker claimed the delivery while this
    request was out, the late result must not overwrite the new claim."""
    await _seed()
    new_lease = datetime.now(timezone.utc) + timedelta(minutes=10)

    async def receiver(client, url, ips, payload, headers):
        async with database.get_session() as db:
            await db.execute(update(WebhookDelivery).values(next_attempt_at=new_lease))
        return _ok_response()

    with patch.object(worker, "post_to_vetted_ip", side_effect=receiver):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    (delivery,) = await _deliveries()
    assert delivery.status == "delivering"
    assert delivery.attempt_count == 0


@pytest.mark.anyio
async def test_an_unexpected_error_is_saved_as_a_failed_attempt(file_db, vetted):
    """An error the worker does not expect fails the attempt, so the delivery
    goes through the normal retries instead of waiting for its lease."""
    await _seed()

    with patch.object(worker, "post_to_vetted_ip", AsyncMock(side_effect=RuntimeError("boom"))):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    (delivery,) = await _deliveries()
    assert delivery.status == "failed"
    assert delivery.attempt_count == 1
    assert delivery.last_error == "Unexpected error: boom"
