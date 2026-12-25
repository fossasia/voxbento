from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.booth_state import BoothRegistry
from portal.database import configure, dispose, get_session, init_db
from portal.models import (
    DBBooth,
    DeveloperAccount,
    Event,
    EventMembership,
    OAuthClient,
    OAuthToken,
    Room,
    User,
)
from portal.roles import EVENT_OWNER
from portal.routers import api_v1
from portal.websockets import revocation

HEADERS = {"Authorization": "Bearer booth-delete-test-token"}
PATH = "/api/v1/events/delete-booth-event/rooms/main/booths/de"


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    configure("sqlite+aiosqlite://")
    await init_db()
    registry = BoothRegistry()
    monkeypatch.setattr(api_v1, "booths", registry)
    monkeypatch.setattr(revocation, "booths", registry)
    yield
    await dispose()


@pytest.fixture
async def booth_access():
    async with get_session() as session:
        user = User(email="booth-owner@example.com", display_name="Booth owner")
        event = Event(slug="delete-booth-event", display_name="Delete booth event")
        session.add_all([user, event])
        await session.flush()
        account = DeveloperAccount(user_id=user.id, status="approved")
        session.add(account)
        await session.flush()
        client = OAuthClient(developer_account_id=account.id, client_id="delete-booth-client", name="Delete booth app")
        session.add(client)
        await session.flush()
        session.add_all(
            [
                EventMembership(user_id=user.id, event_id=event.id, role=EVENT_OWNER),
                OAuthToken(
                    client_id=client.id,
                    user_id=user.id,
                    event_id=event.id,
                    scopes=["booths:write"],
                    access_token_hash=hashlib.sha256(b"booth-delete-test-token").hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ]
        )
        room = Room(event_id=event.id, eventyay_room_id="main", display_name="Main")
        session.add(room)
        await session.flush()
        booth = DBBooth(event_id=event.id, room_id=room.id, language_code="de", language_name="German")
        session.add(booth)
        await session.flush()
        return room.id, booth.id


@pytest.mark.anyio
async def test_delete_booth_rejects_live_booth_without_changing_db_or_registry(booth_access):
    room_id, booth_id = booth_access
    await api_v1.booths.create_booth("delete-booth-event", "de", "German", room_id)
    booth = api_v1.booths.get_booth_sync(f"delete-booth-event-{room_id}-de")
    booth.ingest_status = "connected"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(PATH, headers=HEADERS)

    assert response.status_code == 409
    assert api_v1.booths.get_booth_sync(booth.booth_id) is booth
    async with get_session() as session:
        assert await session.get(DBBooth, booth_id) is not None


@pytest.mark.anyio
async def test_delete_idle_booth_succeeds_and_cleans_up_registry(booth_access):
    room_id, booth_id = booth_access
    await api_v1.booths.create_booth("delete-booth-event", "de", "German", room_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(PATH, headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "deleted"}
    assert api_v1.booths.get_booth_sync(f"delete-booth-event-{room_id}-de") is None
    async with get_session() as session:
        assert await session.get(DBBooth, booth_id) is None
