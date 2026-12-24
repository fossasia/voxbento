"""Booth coordinates in legacy API paths are validated and normalized before they are used."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from fastapi_app import app
from portal.config import settings
from portal.database import configure, create_booth, create_event, create_room, dispose, get_session, init_db
from portal.models import DBBooth, Event

client = TestClient(app, raise_server_exceptions=False)

ROUTES = [
    ("delete", "/api/events/{slug}/rooms/1/booths/{lang}"),
    ("delete", "/api/events/{slug}/eventyay-rooms/hall/booths/{lang}"),
    ("post", "/api/events/{slug}/rooms/1/booths/{lang}/transcription/start"),
    ("post", "/api/events/{slug}/rooms/1/booths/{lang}/transcription/stop"),
    ("get", "/api/events/{slug}/booths/{lang}/whip-url?participant_id=p1&room_id=1"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize(
    ("slug", "lang", "message"),
    [
        ("pycon", "english", "Language code"),
        ("Bad_Slug!", "en", "Event slug"),
    ],
)
def test_invalid_booth_coordinates_are_a_bad_request(method, path, slug, lang, message):
    response = getattr(client, method)(path.format(slug=slug, lang=lang))

    assert response.status_code == 400
    assert message in response.json()["detail"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("delete", "/api/events/pycon/rooms/-1/booths/en"),
        ("post", "/api/events/pycon/rooms/-1/booths/en/transcription/start"),
        ("post", "/api/events/pycon/rooms/-1/booths/en/transcription/stop"),
        ("get", "/api/events/pycon/booths/en/whip-url?participant_id=p1&room_id=-1"),
        ("get", "/api/events/pycon/booths/en/state?room_id=-1"),
    ],
)
def test_negative_room_id_is_a_bad_request(method, path):
    response = getattr(client, method)(path)

    assert response.status_code == 400
    assert "Room ID" in response.json()["detail"]


@pytest.fixture
async def event_with_booth():
    configure("sqlite+aiosqlite://")
    await init_db()
    async with get_session() as session:
        event = await create_event(session, slug="pycon", display_name="PyCon")
        room = await create_room(session, event_id=event.id, display_name="Hall")
        await create_booth(session, event_id=event.id, room_id=room.id, language_code="en", language_name="English")
        await session.commit()
        room_id = room.id
    yield room_id
    await dispose()


@pytest.fixture
async def authorized_client(monkeypatch):
    monkeypatch.setattr(settings, "booth_access_token", "secret")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"Authorization": "Bearer secret"}
    ) as ac:
        yield ac


@pytest.mark.anyio
async def test_whip_url_rejects_invalid_language_after_access_check(event_with_booth, authorized_client):
    """With an existing event and a valid credential, the WHIP URL route used to reach make_booth_id and fail."""
    response = await authorized_client.get(
        f"/api/events/pycon/booths/english/whip-url?participant_id=p1&room_id={event_with_booth}"
    )

    assert response.status_code == 400
    assert "Language code" in response.json()["detail"]


@pytest.mark.anyio
async def test_delete_booth_uses_the_normalized_language_code(event_with_booth, authorized_client):
    """An uppercase code in the path deletes the stored (lowercase) booth, not only the in-memory one."""
    response = await authorized_client.delete(f"/api/events/PyCon/rooms/{event_with_booth}/booths/EN")

    assert response.status_code == 204
    async with get_session() as session:
        assert await session.scalar(select(DBBooth).where(DBBooth.room_id == event_with_booth)) is None


@pytest.mark.anyio
async def test_delete_booth_reaches_an_event_stored_with_a_mixed_case_slug(event_with_booth, authorized_client):
    """Rows written before slugs were lowercased on assignment keep their case; the lowercased lookup must still match."""
    async with get_session() as session:
        await session.execute(update(Event).where(Event.slug == "pycon").values(slug="PyCon"))
        await session.commit()

    response = await authorized_client.delete(f"/api/events/PyCon/rooms/{event_with_booth}/booths/en")

    assert response.status_code == 204
    async with get_session() as session:
        assert await session.scalar(select(DBBooth).where(DBBooth.room_id == event_with_booth)) is None


async def _add_event(slug: str) -> int:
    """Store an event with ``slug`` as given, bypassing the lowercase rule like a row written before it."""
    async with get_session() as session:
        event = await create_event(session, slug="placeholder", display_name=slug)
        await session.flush()
        await session.execute(update(Event).where(Event.id == event.id).values(slug=slug))
        await session.commit()
        return event.id


@pytest.mark.anyio
async def test_exact_slug_wins_over_a_case_insensitive_match(event_with_booth, authorized_client):
    """With "pycon" and "PyCon" both stored, each path reaches its own event."""
    await _add_event("PyCon")

    response = await authorized_client.delete(f"/api/events/pycon/rooms/{event_with_booth}/booths/en")

    assert response.status_code == 204
    async with get_session() as session:
        assert await session.scalar(select(DBBooth).where(DBBooth.room_id == event_with_booth)) is None


@pytest.mark.anyio
async def test_slug_matching_several_events_only_by_case_is_rejected(event_with_booth, authorized_client):
    """A path matching "PyCon" and "PYCON" only by case is refused instead of guessed."""
    async with get_session() as session:
        await session.execute(update(Event).where(Event.slug == "pycon").values(slug="PyCon"))
        await session.commit()
    await _add_event("PYCON")

    response = await authorized_client.delete(f"/api/events/pycOn/rooms/{event_with_booth}/booths/en")

    assert response.status_code == 409
    async with get_session() as session:
        assert await session.scalar(select(DBBooth).where(DBBooth.room_id == event_with_booth)) is not None
