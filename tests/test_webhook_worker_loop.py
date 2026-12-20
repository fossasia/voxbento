"""Tests for the webhook worker loop on a file-backed SQLite database.

The worker claims deliveries, sends them and saves the results in separate
short transactions, so no transaction is open while a request is out (#1059).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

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
async def test_other_writes_go_through_while_a_response_is_held_until_it_times_out(file_db, vetted):
    """The issue's case with a receiver that does not answer: the write runs while the
    request is held, and the timeout is then saved as a failed attempt."""
    user_id = await _seed()
    written = asyncio.Event()

    async def write_elsewhere():
        async with database.get_session() as db:
            await db.execute(update(User).where(User.id == user_id).values(display_name="After"))
        written.set()

    async def receiver(client, url, ips, payload, headers):
        writer = asyncio.create_task(write_elsewhere())
        # The request is held until the other write has committed, then times out.
        await asyncio.wait_for(written.wait(), timeout=4)
        await writer
        raise httpx.ReadTimeout("timed out")

    before = datetime.now(timezone.utc)
    with patch.object(worker, "post_to_vetted_ip", side_effect=receiver):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    async with database.get_session() as db:
        assert (await db.get(User, user_id)).display_name == "After"
    (delivery,) = await _deliveries()
    assert delivery.status == "failed"
    assert delivery.attempt_count == 1
    assert delivery.last_error == "Request error: timed out"
    assert delivery.next_attempt_at.replace(tzinfo=timezone.utc) >= before + timedelta(seconds=2)


@pytest.mark.anyio
async def test_two_workers_send_each_delivery_once(file_db, vetted):
    """Two workers polling at the same time never claim the same delivery."""
    await _seed(deliveries=6)
    sent = []

    async def receiver(client, url, ips, payload, headers):
        sent.append(json.loads(payload)["delivery_id"])
        # Let the other worker run while this request is out.
        await asyncio.sleep(0.05)
        return _ok_response()

    with patch.object(worker, "post_to_vetted_ip", side_effect=receiver):
        await asyncio.gather(
            worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient)),
            worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient)),
        )

    assert sorted(sent) == [d.id for d in await _deliveries()]
    assert [d.status for d in await _deliveries()] == ["succeeded"] * 6


@pytest.mark.anyio
async def test_a_failed_save_does_not_stop_the_rest_of_the_batch(file_db, vetted):
    """The delivery whose result could not be saved keeps its claim and is sent again
    after the lease; the others in the batch are still sent."""
    await _seed(deliveries=2)
    real_apply = worker.apply_delivery_outcome
    calls = 0

    async def apply_once_failing(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("UPDATE", {}, Exception("disk I/O error"))
        await real_apply(*args)

    with (
        patch.object(worker, "post_to_vetted_ip", AsyncMock(return_value=_ok_response())),
        patch.object(worker, "apply_delivery_outcome", side_effect=apply_once_failing),
    ):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    assert [d.status for d in await _deliveries()] == ["delivering", "succeeded"]


@pytest.mark.anyio
async def test_an_unexpected_error_is_not_taken_for_a_failed_delivery(file_db, vetted, caplog):
    """A bug in the worker is logged instead of being retried as a receiver failure.
    The delivery keeps its claim and is sent again after the lease."""
    await _seed()

    with patch.object(worker, "post_to_vetted_ip", AsyncMock(side_effect=RuntimeError("boom"))):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    (delivery,) = await _deliveries()
    assert delivery.status == "delivering"
    assert delivery.attempt_count == 0
    assert "boom" in caplog.text


@pytest.mark.anyio
async def test_an_unexpected_error_does_not_stop_the_rest_of_the_batch(file_db, vetted):
    """The first delivery of the batch hits an unexpected error; the healthy one after
    it is still sent, and the failed one is neither marked successful nor counted."""
    await _seed(deliveries=2)
    post = AsyncMock(side_effect=[RuntimeError("boom"), _ok_response()])

    with patch.object(worker, "post_to_vetted_ip", post):
        await worker.run_worker_iteration(AsyncMock(spec=httpx.AsyncClient))

    assert post.await_count == 2
    by_status = {d.status: d for d in await _deliveries()}
    assert sorted(by_status) == ["delivering", "succeeded"]
    assert by_status["delivering"].attempt_count == 0


@pytest.mark.anyio
async def test_failures_saved_at_the_same_time_are_both_counted(file_db):
    """Each delivery that ends dead counts towards the circuit breaker, also when two
    results for the same subscription are saved at once."""
    await _seed(deliveries=2)
    claimed = await worker.claim_due_deliveries()
    async with database.get_session() as db:
        await db.execute(update(WebhookDelivery).values(attempt_count=3))

    dead = worker.DeliveryOutcome(last_error="HTTP error: 500")
    await asyncio.gather(*(worker._save_delivery_outcome(i, lease, dead) for i, lease in claimed))

    assert [d.status for d in await _deliveries()] == ["dead", "dead"]
    async with database.get_session() as db:
        sub = (await db.execute(select(WebhookSubscription))).scalars().one()
        assert sub.consecutive_failures == 2
