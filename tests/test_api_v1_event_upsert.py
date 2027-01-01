from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal.config import settings
from portal.database import configure, dispose, get_session, init_db
from portal.models import DeveloperAccount, Event, EventMembership, OAuthClient, OAuthToken, User
from portal.rate_limit import InMemoryRateLimiter
from portal.roles import EVENT_OWNER, ROOM_COORDINATOR
from portal.routers import api_v1
from portal.team import Place, add_member, remove_assignment

ACCESS_TOKEN = "event-upsert-test-token"
HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"}


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    configure("sqlite+aiosqlite://")
    await init_db()
    monkeypatch.setattr(api_v1, "auth_rate_limiter", InMemoryRateLimiter(10, 60))
    # The "confidential" cases stand for the trusted Eventyay client (#925).
    monkeypatch.setattr(settings, "oauth_trusted_client_ids", "upsert-client")
    yield
    await dispose()


@pytest.fixture
async def access():
    async with get_session() as session:
        user = User(email="owner@example.com", display_name="Owner", email_verified=True)
        remaining_owner = User(email="remaining@example.com", display_name="Remaining owner")
        event = Event(slug="upsert-event", display_name="Original event")
        session.add_all([user, remaining_owner, event])
        await session.flush()
        account = DeveloperAccount(user_id=user.id, status="approved")
        session.add(account)
        await session.flush()
        client = OAuthClient(
            developer_account_id=account.id, client_id="upsert-client", name="Public app", is_confidential=False
        )
        session.add(client)
        await session.flush()
        membership = EventMembership(user_id=user.id, event_id=event.id, role=EVENT_OWNER)
        session.add_all(
            [
                membership,
                EventMembership(user_id=remaining_owner.id, event_id=event.id, role=EVENT_OWNER),
                OAuthToken(
                    client_id=client.id,
                    user_id=user.id,
                    event_id=event.id,
                    scopes=["events:read", "events:write"],
                    access_token_hash=hashlib.sha256(ACCESS_TOKEN.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ]
        )
        await session.flush()
        return event.id, user.id, client.id, membership.id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "confidential"),
    [("removed", False), ("demoted", False), ("inactive", False), ("inactive", True)],
)
async def test_existing_event_upsert_rejects_lost_access_without_side_effects(access, change, confidential):
    event_id, user_id, client_id, membership_id = access
    async with get_session() as session:
        client = await session.get(OAuthClient, client_id)
        client.is_confidential = confidential
        if change == "removed":
            await remove_assignment(session, event_id=event_id, level="event", membership_id=membership_id)
        elif change == "demoted":
            membership = await session.get(EventMembership, membership_id)
            membership.role = ROOM_COORDINATOR
        else:
            user = await session.get(User, user_id)
            user.is_active = False

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/events/",
            headers=HEADERS,
            json={"slug": "upsert-event", "name": "Changed", "organizer_emails": ["outsider@example.com"]},
        )

    assert response.status_code == 403
    async with get_session() as session:
        event = await session.get(Event, event_id)
        membership = await session.get(EventMembership, membership_id)
        assert event.display_name == "Original event"
        assert await session.scalar(select(User).where(User.email == "outsider@example.com")) is None
        if change == "removed":
            assert membership is None
        else:
            assert membership.role == (ROOM_COORDINATOR if change == "demoted" else EVENT_OWNER)


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["owner", "admin", "confidential"])
async def test_existing_event_upsert_preserves_authorized_callers(access, caller):
    event_id, user_id, client_id, membership_id = access
    async with get_session() as session:
        if caller != "owner":
            await remove_assignment(session, event_id=event_id, level="event", membership_id=membership_id)
        if caller == "admin":
            user = await session.get(User, user_id)
            user.is_admin = True
        elif caller == "confidential":
            client = await session.get(OAuthClient, client_id)
            client.is_confidential = True

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/events/",
            headers=HEADERS,
            json={"slug": "upsert-event", "name": "Updated", "organizer_emails": ["organizer@example.com"]},
        )

    assert response.status_code == 201
    async with get_session() as session:
        event = await session.get(Event, event_id)
        assert event.display_name == "Updated"
        organizer = await session.scalar(select(User).where(User.email == "organizer@example.com"))
        assert organizer is not None
        membership = await session.scalar(
            select(EventMembership).where(EventMembership.event_id == event_id, EventMembership.user_id == organizer.id)
        )
        assert membership.role == EVENT_OWNER


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["removed", "inactive", "deleted"])
async def test_new_event_creation_requires_current_access_to_authorizing_event(access, change):
    event_id, user_id, _, membership_id = access
    async with get_session() as session:
        if change == "removed":
            await remove_assignment(session, event_id=event_id, level="event", membership_id=membership_id)
        elif change == "inactive":
            user = await session.get(User, user_id)
            user.is_active = False
        else:
            event = await session.get(Event, event_id)
            event.deleted_at = datetime.now(timezone.utc)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/events/", headers=HEADERS, json={"slug": "new-event", "name": "New event"}
        )

    assert response.status_code == (404 if change == "deleted" else 403)
    async with get_session() as session:
        assert await session.scalar(select(Event).where(Event.slug == "new-event")) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("state", "expected"),
    [("owner", 201), ("coordinator", 403), ("inactive", 403), ("admin", 403), ("confidential", 403)],
)
async def test_existing_event_upsert_outside_token_scope_requires_current_ownership(access, state, expected):
    _, user_id, client_id, _ = access
    async with get_session() as session:
        other = Event(slug="other-event", display_name="Other event")
        session.add(other)
        await session.flush()
        role = EVENT_OWNER if state in ("owner", "inactive") else ROOM_COORDINATOR
        session.add(EventMembership(user_id=user_id, event_id=other.id, role=role))
        user = await session.get(User, user_id)
        user.is_active = state != "inactive"
        user.is_admin = state == "admin"
        client = await session.get(OAuthClient, client_id)
        client.is_confidential = state == "confidential"
        other_id = other.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/events/", headers=HEADERS, json={"slug": "other-event", "name": "Changed"}
        )

    assert response.status_code == expected
    async with get_session() as session:
        other = await session.get(Event, other_id)
        assert other.display_name == ("Changed" if expected == 201 else "Other event")


@pytest.mark.anyio
@pytest.mark.parametrize("confidential", [False, True])
async def test_new_event_creation_preserves_active_organizer_provisioning(access, confidential):
    _, user_id, client_id, _ = access
    async with get_session() as session:
        client = await session.get(OAuthClient, client_id)
        client.is_confidential = confidential

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/events/", headers=HEADERS, json={"slug": "new-event", "name": "New event"}
        )

    assert response.status_code == 201
    assert response.json() == {"status": "success", "event_slug": "new-event"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        retry = await client.post("/api/v1/events/", headers=HEADERS, json={"slug": "new-event", "name": "New event"})

    assert retry.status_code == 201
    async with get_session() as session:
        event = await session.scalar(select(Event).where(Event.slug == "new-event"))
        membership = await session.scalar(
            select(EventMembership).where(EventMembership.event_id == event.id, EventMembership.user_id == user_id)
        )
        assert membership.role == EVENT_OWNER


async def _send_team(emails, *, slug="upsert-event", manage=True):
    data = {"slug": slug, "name": "Updated", "sync_organizers": manage}
    if emails is not None:
        data["organizer_emails"] = emails
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/v1/events/", headers=HEADERS, json=data)


async def _roles_for(event_id):
    async with get_session() as session:
        result = await session.execute(
            select(User.email, EventMembership.role).join(EventMembership).where(EventMembership.event_id == event_id)
        )
        return dict(result.all())


@pytest.mark.anyio
async def test_team_removal_keeps_the_connector_direct_owners_and_previous_roles(access, monkeypatch):
    event_id, _, _, _ = access
    async with get_session() as session:
        coordinator = User(email="coordinator@example.com", display_name="Coordinator")
        session.add(coordinator)
        await session.flush()
        session.add(EventMembership(user_id=coordinator.id, event_id=event_id, role=ROOM_COORDINATOR))
    original = await _roles_for(event_id)
    emails = [*original, "New@example.com", "new@example.com"]
    for _ in range(2):
        response = await _send_team(emails)
        assert response.status_code == 201
        assert response.json().get("organizers_synced") is True
    assert await _roles_for(event_id) == {email.lower(): EVENT_OWNER for email in emails}
    # An upsert that doesn't supply the team is not a removal request.
    assert (await _send_team(None, manage=False)).status_code == 201
    assert (await _roles_for(event_id))["new@example.com"] == EVENT_OWNER
    revoke = AsyncMock()
    monkeypatch.setattr(api_v1, "revoke_membership_push", revoke)
    assert (await _send_team([])).status_code == 201
    assert revoke.await_count == 2
    assert await _roles_for(event_id) == original


@pytest.mark.anyio
async def test_synchronizing_requires_an_explicit_complete_list_and_the_tokens_event(access):
    event_id, *_ = access
    original = await _roles_for(event_id)
    assert (await _send_team(None)).status_code == 422
    assert (await _send_team([""])).status_code == 422
    assert (await _send_team(["wrong@example.com"], slug="unrelated")).status_code == 404
    async with get_session() as session:
        assert await session.scalar(select(Event.id).where(Event.slug == "unrelated")) is None
    assert await _roles_for(event_id) == original


@pytest.mark.anyio
async def test_direct_assignment_survives_a_later_team_removal(access):
    event_id, *_ = access
    email = "appointed@example.com"
    assert (await _send_team([email])).status_code == 201
    async with get_session() as session:
        _, changed = await add_member(
            session, event_id=event_id, email=email, role=EVENT_OWNER, place=Place("event", event_id, "Whole event")
        )
        assert changed
    assert (await _send_team([])).status_code == 201
    assert (await _roles_for(event_id))[email] == EVENT_OWNER


@pytest.mark.anyio
async def test_team_sync_cannot_withdraw_or_take_over_another_apps_role(access):
    event_id, user_id, _, _ = access
    assert (await _send_team(["member@example.com"])).status_code == 201
    async with get_session() as db:
        account = await db.scalar(select(DeveloperAccount).where(DeveloperAccount.user_id == user_id))
        other = OAuthClient(developer_account_id=account.id, client_id="second-client", name="Another app")
        db.add(other)
        await db.flush()
        token = await db.scalar(select(OAuthToken))
        token.client_id = other.id
    assert (await _send_team([])).status_code == 201
    assert (await _send_team(["member@example.com"])).status_code == 409
    assert (await _roles_for(event_id))["member@example.com"] == EVENT_OWNER
    assert (await _send_team(["member@example.com"], manage=False)).status_code == 201
    async with get_session() as db:
        token = await db.scalar(select(OAuthToken))
        token.client_id = access[2]
    assert (await _send_team([])).status_code == 201
    assert (await _roles_for(event_id))["member@example.com"] == EVENT_OWNER
