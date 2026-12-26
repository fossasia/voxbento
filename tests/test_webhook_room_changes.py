"""Webhooks for room, language and event changes, and the room endpoint an app reads after one."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from fastapi_app import app
from portal.booth_state import BoothRegistry
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_room,
    create_user,
    delete_booth,
    delete_event,
    delete_room,
    dispose,
    get_event_by_id,
    get_room_by_id,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import (
    DeveloperAccount,
    OAuthClient,
    OAuthToken,
    Room,
    RoomTranslationLanguage,
    WebhookDelivery,
    WebhookSubscription,
)
from portal.roles import EVENT_OWNER, INTERPRETER
from portal.routers import api_v1
from portal.webhooks.events import ALL_WEBHOOK_EVENTS, EVENT_DELETED, ROOM_CREATED, ROOM_DELETED, ROOM_UPDATED

pytestmark = pytest.mark.anyio

TOKEN = "room-change-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
async def _database():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


async def _connect_app(event_id: int, email: str, token: str, *, revoked: bool = False) -> int:
    """An app of its own developer, subscribed to every event type and connected to ``event_id``."""
    async with get_session() as s:
        user = await create_user(s, email=email, display_name=email, password_hash="x")
        await set_event_membership(s, user_id=user.id, event_id=event_id, role=EVENT_OWNER)
        account = DeveloperAccount(user_id=user.id, status="approved")
        s.add(account)
        await s.flush()
        client = OAuthClient(developer_account_id=account.id, client_id=email, name=email)
        subscription = WebhookSubscription(
            developer_account_id=account.id,
            target_url="https://example.com/hook",
            event_types=list(ALL_WEBHOOK_EVENTS),
            secret_key="s",
        )
        s.add_all([client, subscription])
        await s.flush()
        s.add(
            OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event_id,
                scopes=["rooms:write"],
                access_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                revoked=revoked,
            )
        )
        return subscription.id


@pytest.fixture
async def event_id() -> int:
    async with get_session() as s:
        event = await create_event(s, slug="summit", display_name="Summit")
    await _connect_app(event.id, "app@example.com", TOKEN)
    return event.id


async def _take_deliveries() -> list[tuple[str, dict]]:
    """The queued deliveries so far, oldest first; they are removed."""
    async with get_session() as s:
        rows = (await s.scalars(select(WebhookDelivery).order_by(WebhookDelivery.id))).all()
        for row in rows:
            await s.delete(row)
        return [(row.event_type, row.payload) for row in rows]


async def _room(event_id: int, **kwargs) -> int:
    async with get_session() as s:
        room = await create_room(s, event_id=event_id, display_name="Main Hall", **({"eventyay_room_id": "7"} | kwargs))
    await _take_deliveries()
    return room.id


async def test_creating_a_room_with_a_booth_sends_one_notice(event_id):
    async with get_session() as s:
        room = await create_room(s, event_id=event_id, display_name="Main Hall", eventyay_room_id="7")
        await create_booth(s, event_id=event_id, room_id=room.id, language_code="fr", language_name="French")

    [(event_type, payload)] = await _take_deliveries()
    assert event_type == ROOM_CREATED
    assert datetime.fromisoformat(payload.pop("occurred_at")).tzinfo is not None
    assert payload == {"event_slug": "summit", "room_id": room.id, "eventyay_room_id": "7", "name": "Main Hall"}


async def test_language_and_name_changes_are_sent(event_id):
    room_id = await _room(event_id)

    async with get_session() as s:
        booth = await create_booth(s, event_id=event_id, room_id=room_id, language_code="fr", language_name="French")
    assert [t for t, _ in await _take_deliveries()] == [ROOM_UPDATED]

    async with get_session() as s:
        s.add(RoomTranslationLanguage(room_id=room_id, language_code="es", language_name="Spanish"))
    assert [t for t, _ in await _take_deliveries()] == [ROOM_UPDATED]

    async with get_session() as s:
        (await get_room_by_id(s, room_id)).display_name = "Grand Hall"
    [(event_type, payload)] = await _take_deliveries()
    assert (event_type, payload["name"]) == (ROOM_UPDATED, "Grand Hall")

    async with get_session() as s:
        await delete_booth(s, booth.id)
    assert [t for t, _ in await _take_deliveries()] == [ROOM_UPDATED]


async def test_live_state_and_unchanged_values_send_nothing(event_id):
    room_id = await _room(event_id)
    async with get_session() as s:
        room = await get_room_by_id(s, room_id)
        room.program_connected_at = datetime.now(timezone.utc)
        room.display_name = "Main Hall"
    assert await _take_deliveries() == []


async def test_deleting_a_room_sends_only_the_deletion(event_id):
    room_id = await _room(event_id)
    async with get_session() as s:
        await create_booth(s, event_id=event_id, room_id=room_id, language_code="fr", language_name="French")
    await _take_deliveries()

    async with get_session() as s:
        await delete_room(s, room_id)
    [(event_type, payload)] = await _take_deliveries()
    assert event_type == ROOM_DELETED
    assert (payload["room_id"], payload["eventyay_room_id"], payload["event_slug"]) == (room_id, "7", "summit")


@pytest.mark.parametrize("soft", [True, False])
async def test_deleting_an_event_sends_one_notice(event_id, soft):
    await _room(event_id)
    async with get_session() as s:
        if soft:
            (await get_event_by_id(s, event_id)).deleted_at = datetime.now(timezone.utc)
        else:
            await delete_event(s, event_id)
    [(event_type, payload)] = await _take_deliveries()
    assert (event_type, payload["event_slug"]) == (EVENT_DELETED, "summit")


async def test_a_rolled_back_change_sends_nothing(event_id):
    room_id = await _room(event_id)
    with pytest.raises(RuntimeError):
        async with get_session() as s:
            (await get_room_by_id(s, room_id)).display_name = "Never saved"
            await s.flush()
            raise RuntimeError
    async with get_session() as s:
        with pytest.raises(RuntimeError):
            async with s.begin_nested():
                await create_room(s, event_id=event_id, display_name="Undone")
                raise RuntimeError
    assert await _take_deliveries() == []


async def test_only_apps_connected_to_the_event_are_told(event_id):
    async with get_session() as s:
        other = await create_event(s, slug="other", display_name="Other")
    connected_elsewhere = await _connect_app(other.id, "elsewhere@example.com", "elsewhere")
    disconnected = await _connect_app(event_id, "gone@example.com", "gone", revoked=True)
    await _take_deliveries()

    async with get_session() as s:
        await create_room(s, event_id=event_id, display_name="Main Hall")
        rows = await s.scalars(select(WebhookSubscription.id))
        assert {connected_elsewhere, disconnected} < set(rows)
    async with get_session() as s:
        told = set(await s.scalars(select(WebhookDelivery.subscription_id)))
    assert told and told.isdisjoint({connected_elsewhere, disconnected})


async def test_get_room_returns_what_put_accepts(event_id, monkeypatch):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/v1/events/summit/rooms/7"
        settings = {"name": "Main Hall", "target_languages": ["de", "fr"], "source_language": "en"}
        assert (await client.put(url, json=settings, headers=AUTH)).status_code == 200
        async with get_session() as s:
            room = await s.scalar(select(Room))
            s.add(RoomTranslationLanguage(room_id=room.id, language_code="es", language_name="Spanish"))

        response = await client.get(url, headers=AUTH)
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Main Hall"
        # Spanish has captions only, so it is a language of the room without a booth.
        assert data["target_languages"] == ["de", "es", "fr"]
        assert sorted(b["language"] for b in data["booths"]) == ["de", "fr"]
        assert (data["source_language"], data["enable_transcription"]) == ("en", False)

        assert data["is_live"] is False
        monkeypatch.setitem(api_v1.active_workers, f"summit-{room.id}-de", object())
        assert (await client.get(url, headers=AUTH)).json()["is_live"] is True

        # Only the eventyay ID names a room here, not the internal one.
        assert (await client.get(f"/api/v1/events/summit/rooms/{room.id}", headers=AUTH)).status_code == 404
        assert (await client.get("/api/v1/events/unknown/rooms/7", headers=AUTH)).status_code == 404


async def test_get_room_says_which_booths_are_on_air(event_id, monkeypatch):
    registry = BoothRegistry()
    monkeypatch.setattr(api_v1, "booths", registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/v1/events/summit/rooms/7"
        settings = {"name": "Main Hall", "target_languages": ["de", "fr"]}
        room_id = (await client.put(url, json=settings, headers=AUTH)).json()["room_id"]
        booth_id = f"summit-{room_id}-fr"
        participant, _ = await registry.join_participant(
            booth_id=booth_id, display_name="Ines", role=INTERPRETER, language="fr", channel_id="fr"
        )
        await registry.update_participant_state(booth_id, participant.participant_id, "fr", "fr", ingest_connected=True)
        data = (await client.get(url, headers=AUTH)).json()
    assert data["is_live"] is True
    assert {b["language"]: b["is_live"] for b in data["booths"]} == {"de": False, "fr": True}


async def test_put_links_a_room_made_here(event_id):
    room_id = await _room(event_id, eventyay_room_id=None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.put("/api/v1/events/summit/rooms/7", json={"room_id": room_id}, headers=AUTH)
        assert (first.status_code, first.json()["room_id"]) == (200, room_id)
        # Linked now, so a second eventyay room cannot take it over.
        taken = await client.put("/api/v1/events/summit/rooms/8", json={"room_id": room_id}, headers=AUTH)
        assert taken.status_code == 404
    async with get_session() as s:
        assert [(r.id, r.eventyay_room_id) for r in await s.scalars(select(Room))] == [(room_id, "7")]
