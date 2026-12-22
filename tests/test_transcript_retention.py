"""Removing a booth keeps the transcript and translations it recorded (#1364)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from fastapi_app import app
from portal import room_setup
from portal.auth import create_user_token
from portal.config import settings
from portal.database import (
    configure,
    create_booth,
    create_event,
    create_room,
    delete_booth,
    dispose,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import (
    DBBooth,
    DeveloperAccount,
    OAuthClient,
    OAuthToken,
    TranscriptSegment,
    TranscriptTranslation,
    User,
)
from portal.roles import EVENT_OWNER
from portal.room_setup import AI_TEXT, INTERPRETER

pytestmark = pytest.mark.usefixtures("auto_csrf")

ORIGIN = {"origin": "http://test"}
API_TOKEN = "test-transcript-retention-token"
API_TOKEN_HASH = "a3e95599178f5b103c54b575e3c140bdae46475c6a25e7f3b4b959e701006b40"


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(room_setup, "find_spec", lambda name: object())
    monkeypatch.setattr(settings, "nvidia_function_id", "test-function")
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def french_booth():
    """A room whose French booth has recorded one segment with one translation."""
    async with get_session() as s:
        admin = User(email="keep-admin@example.com", display_name="Admin", is_admin=True, email_verified=True)
        s.add(admin)
        event = await create_event(s, slug="keepcon", display_name="KeepCon")
        room = await create_room(s, event_id=event.id, display_name="Main Hall")
        room.eventyay_room_id = "main-hall"
        booth = await create_booth(s, event_id=event.id, room_id=room.id, language_code="fr", language_name="French")
        await s.flush()
        segment = TranscriptSegment(room_id=room.id, booth_id=booth.id, language_code="fr", text="Bonjour, jour 1.")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="en", text="Hello, day 1."))
        await set_event_membership(s, user_id=admin.id, event_id=event.id, role=EVENT_OWNER)
        dev = DeveloperAccount(user_id=admin.id, status="approved")
        s.add(dev)
        await s.flush()
        client = OAuthClient(developer_account_id=dev.id, client_id="keep-client", name="Keep")
        s.add(client)
        await s.flush()
        s.add(
            OAuthToken(
                client_id=client.id,
                user_id=admin.id,
                event_id=event.id,
                scopes=["rooms:write", "transcripts:read"],
                access_token_hash=API_TOKEN_HASH,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        ids = {"event": event.id, "room": room.id, "booth": booth.id, "segment": segment.id}
    cookie = {"user_token": create_user_token(user_id=admin.id, email=admin.email, is_admin=True)}
    return ids, cookie


async def _stored(segment_id: int) -> tuple[int | None, str, int] | None:
    """The kept segment's booth_id, language and translation count, or None if it was deleted."""
    async with get_session() as s:
        segment = await s.get(TranscriptSegment, segment_id)
        if segment is None:
            return None
        translations = await s.scalar(
            select(func.count())
            .select_from(TranscriptTranslation)
            .where(TranscriptTranslation.segment_id == segment_id)
        )
        return segment.booth_id, segment.language_code, translations


async def _french_booth_exists(room_id: int) -> bool:
    # By language, not id: SQLite reuses the id of a deleted booth for the next one created.
    async with get_session() as s:
        booth = await s.scalar(select(DBBooth).where(DBBooth.room_id == room_id, DBBooth.language_code == "fr"))
        return booth is not None


async def _assert_still_readable(ids: dict[str, int], cookie: dict[str, str]) -> None:
    base = f"/admin/events/{ids['event']}/rooms/{ids['room']}"
    async with _client() as c:
        source = await c.get(f"/api/admin/events/{ids['event']}/rooms/{ids['room']}/transcripts/fr", cookies=cookie)
        page = await c.get(f"{base}/transcripts/", cookies=cookie)
        export = await c.get(
            "/api/v1/events/keepcon/rooms/main-hall/booths/fr/transcripts/export",
            params={"target_lang": "en"},
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )
    assert [row["text"] for row in source.json()] == ["Bonjour, jour 1."]
    assert page.status_code == 200 and '<option value="fr">French (fr) — no current booth</option>' in page.text
    assert export.status_code == 200, export.text
    assert [row["text"] for row in export.json()["segments"]] == ["Hello, day 1."]


@pytest.mark.anyio
async def test_room_setup_switching_interpreter_to_ai_keeps_the_transcript(french_booth):
    ids, cookie = french_booth
    data = {
        "display_name": "Main Hall",
        "spoken_language": "en",
        "languages": ["fr"],
        "delivery_fr": AI_TEXT,
        "speech_engine": "local",
        "translation_engine": "local",
    }
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{ids['event']}/rooms/{ids['room']}/setup",
            data=data,
            headers=ORIGIN,
            cookies=cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert not await _french_booth_exists(ids["room"])
    assert await _stored(ids["segment"]) == (None, "fr", 1)
    await _assert_still_readable(ids, cookie)


@pytest.mark.anyio
async def test_room_setup_unticking_a_language_keeps_the_transcript(french_booth):
    ids, cookie = french_booth
    data = {"display_name": "Main Hall", "spoken_language": "en", "languages": ["es"], "delivery_es": INTERPRETER}
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{ids['event']}/rooms/{ids['room']}/setup",
            data=data,
            headers=ORIGIN,
            cookies=cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert not await _french_booth_exists(ids["room"])
    assert await _stored(ids["segment"]) == (None, "fr", 1)


@pytest.mark.anyio
async def test_api_v1_removing_a_target_language_keeps_the_transcript(french_booth):
    ids, cookie = french_booth
    async with _client() as c:
        resp = await c.put(
            "/api/v1/events/keepcon/rooms/main-hall",
            json={"name": "Main Hall", "target_languages": ["de"]},
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )
    assert resp.status_code == 200, resp.text
    assert not await _french_booth_exists(ids["room"])
    assert await _stored(ids["segment"]) == (None, "fr", 1)
    await _assert_still_readable(ids, cookie)


@pytest.mark.anyio
async def test_deleting_a_booth_keeps_the_transcript(french_booth):
    ids, cookie = french_booth
    async with _client() as c:
        resp = await c.post(
            f"/admin/events/{ids['event']}/rooms/{ids['room']}/booths/{ids['booth']}/delete",
            headers=ORIGIN,
            cookies=cookie,
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert not await _french_booth_exists(ids["room"])
    assert await _stored(ids["segment"]) == (None, "fr", 1)
    await _assert_still_readable(ids, cookie)


@pytest.mark.anyio
async def test_delete_booth_helper_keeps_the_transcript(french_booth):
    ids, _ = french_booth
    async with get_session() as s:
        assert await delete_booth(s, ids["booth"]) is True
    assert await _stored(ids["segment"]) == (None, "fr", 1)


@pytest.mark.anyio
async def test_export_still_404s_for_a_language_with_no_booth_and_no_transcript(french_booth):
    async with _client() as c:
        resp = await c.get(
            "/api/v1/events/keepcon/rooms/main-hall/booths/de/transcripts/export",
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Booth not found"


@pytest.mark.anyio
async def test_export_still_404s_for_floor_without_a_booth(french_booth):
    ids, _ = french_booth
    async with get_session() as s:
        s.add(TranscriptSegment(room_id=ids["room"], language_code="floor", text="Floor caption"))

    async with _client() as c:
        resp = await c.get(
            "/api/v1/events/keepcon/rooms/main-hall/booths/floor/transcripts/export",
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Booth not found"


async def _export(target_lang: str):
    async with _client() as c:
        return await c.get(
            "/api/v1/events/keepcon/rooms/main-hall/booths/fr/transcripts/export",
            params={"target_lang": target_lang},
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )


@pytest.mark.anyio
async def test_a_deleted_booths_regional_target_still_exports(french_booth):
    """A target room setup doesn't offer, kept in the transcript, exports after the booth is gone."""
    ids, _ = french_booth
    async with get_session() as s:
        s.add(TranscriptTranslation(segment_id=ids["segment"], language_code="pt-BR", text="Olá, dia 1."))
        assert await delete_booth(s, ids["booth"]) is True

    for target in ("pt-BR", "pt-br"):
        resp = await _export(target)
        assert resp.status_code == 200, resp.text
        assert [row["text"] for row in resp.json()["segments"]] == ["Olá, dia 1."]


@pytest.mark.anyio
async def test_a_deleted_booths_unknown_target_is_still_rejected(french_booth):
    ids, _ = french_booth
    async with get_session() as s:
        assert await delete_booth(s, ids["booth"]) is True

    for target in ("pt-BR", "xx-YY"):
        resp = await _export(target)
        assert resp.status_code == 400, resp.text
