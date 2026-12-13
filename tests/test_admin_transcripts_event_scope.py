"""Transcript routes must not serve rooms that belong to a different event (#812)."""

from __future__ import annotations

import os

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app

os.environ["BOOTH_ACCESS_TOKEN"] = ""

from portal.auth import create_user_token


@pytest.fixture(autouse=True)
async def setup_db():
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _setup():
    """Two events, each with one room; the user owns only event A."""
    from portal.auth import hash_password
    from portal.database import create_event, create_room, create_user, get_session
    from portal.models import EventMembership

    async with get_session() as s:
        user = await create_user(s, email="owner@test.com", display_name="Owner", password_hash=hash_password("pw"))
        ev_a = await create_event(s, slug="ev-a", display_name="Event A")
        ev_b = await create_event(s, slug="ev-b", display_name="Event B")
        room_a = await create_room(s, event_id=ev_a.id, display_name="Room A")
        room_b = await create_room(s, event_id=ev_b.id, display_name="Room B")
        s.add(EventMembership(user_id=user.id, event_id=ev_a.id, role="event_owner"))
        await s.commit()
        token = create_user_token(user_id=user.id, email=user.email)
        return token, ev_a.id, room_a.id, room_b.id


@pytest.mark.anyio
async def test_api_transcripts_rejects_room_from_other_event(client):
    token, ev_a, room_a, room_b = await _setup()
    client.cookies.set("user_token", token)

    r = await client.get(f"/api/workspace/events/{ev_a}/rooms/{room_b}/transcripts/en")
    assert r.status_code == 404

    r = await client.get(f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts/en")
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.anyio
async def test_transcripts_page_rejects_room_from_other_event(client):
    token, ev_a, room_a, room_b = await _setup()
    client.cookies.set("user_token", token)

    r = await client.get(f"/workspace/events/{ev_a}/rooms/{room_b}/transcripts/")
    assert r.status_code == 404

    r = await client.get(f"/workspace/events/{ev_a}/rooms/{room_a}/transcripts/")
    assert r.status_code == 200


@pytest.mark.anyio
async def test_transcripts_page_loads_external_module_and_exposes_ids(client):
    """The viewer must not use inline scripts/handlers and must pass ids via data attributes (#904)."""
    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)

    r = await client.get(f"/workspace/events/{ev_a}/rooms/{room_a}/transcripts/")

    assert r.status_code == 200
    assert "js/room-transcripts.js" in r.text
    assert f'data-event-id="{ev_a}"' in r.text
    assert f'data-room-id="{room_a}"' in r.text
    assert 'onclick="fetchTranscripts()"' not in r.text
    assert "function fetchTranscripts" not in r.text


@pytest.mark.anyio
async def test_api_transcripts_normalizes_language_codes(client):
    """Language codes are matched case-insensitively and validated, as in the API v1 export."""
    from portal.database import get_session
    from portal.models import TranscriptSegment, TranscriptTranslation

    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)
    async with get_session() as s:
        segment = TranscriptSegment(room_id=room_a, language_code="en", text="Hello")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="es", text="Hola"))
        # Saved in another case, and in a language room setup offers but booths do not accept.
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="SH", text="Zdravo"))
        await s.commit()
    base = f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts"

    r = await client.get(f"{base}/EN")
    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Hello"]

    r = await client.get(f"{base}/en?target_lang=ES")
    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Hola"]

    r = await client.get(f"{base}/en?target_lang=sh")
    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Zdravo"]

    for bad in (f"{base}/zz", f"{base}/en?target_lang=zz", f"{base}/en?target_lang=floor"):
        r = await client.get(bad)
        assert r.status_code == 400, bad

    r = await client.get(f"{base}/en?target_lang=")
    assert r.status_code == 422


@pytest.mark.anyio
async def test_api_transcripts_returns_one_translation_per_segment(client):
    """A segment with the same language saved in two cases ("es" and "ES") is listed once."""
    from portal.database import get_session
    from portal.models import TranscriptSegment, TranscriptTranslation

    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)
    async with get_session() as s:
        segment = TranscriptSegment(room_id=room_a, language_code="en", text="Hello")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="ES", text="Hola (old row)"))
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="es", text="Hola"))
        await s.commit()

    r = await client.get(f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts/en?target_lang=es")

    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Hola"]


@pytest.mark.anyio
async def test_api_transcripts_accepts_a_saved_booth_target_language(client):
    """A target language the booth already has, such as a regional code, stays readable."""
    from portal.database import create_booth, get_session
    from portal.models import BoothTranslationLanguage, TranscriptSegment, TranscriptTranslation

    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)
    async with get_session() as s:
        booth = await create_booth(s, event_id=ev_a, room_id=room_a, language_code="en", language_name="English")
        s.add(BoothTranslationLanguage(booth_id=booth.id, language_code="pt-BR", language_name="Portuguese"))
        segment = TranscriptSegment(room_id=room_a, language_code="en", text="Hello")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="pt-BR", text="Olá"))
        await s.commit()
    base = f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts/en"

    for code in ("pt-BR", "pt-br"):
        r = await client.get(f"{base}?target_lang={code}")
        assert r.status_code == 200, code
        assert [t["text"] for t in r.json()] == ["Olá"]

    r = await client.get(f"{base}?target_lang=fr-CA")
    assert r.status_code == 400


@pytest.mark.anyio
async def test_api_transcripts_accepts_a_room_translation_language_for_floor(client):
    """The transcripts page offers floor translations into the room's languages, including legacy regional codes."""
    from portal.database import get_session
    from portal.models import RoomTranslationLanguage, TranscriptSegment, TranscriptTranslation

    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)
    async with get_session() as s:
        s.add(RoomTranslationLanguage(room_id=room_a, language_code="pt-BR", language_name="Portuguese"))
        segment = TranscriptSegment(room_id=room_a, language_code="floor", text="Hello")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="pt-BR", text="Olá"))
        await s.commit()
    base = f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts/floor"

    for code in ("pt-BR", "pt-br"):
        r = await client.get(f"{base}?target_lang={code}")
        assert r.status_code == 200, code
        assert [t["text"] for t in r.json()] == ["Olá"]

    r = await client.get(f"{base}?target_lang=fr-CA")
    assert r.status_code == 400


@pytest.mark.anyio
async def test_api_transcripts_reads_rows_saved_with_an_uppercase_source_code(client):
    """Segments and booths written before codes were lowercased stay readable from the lowercased path code."""
    from sqlalchemy import update

    from portal.database import create_booth, get_session
    from portal.models import BoothTranslationLanguage, DBBooth, TranscriptSegment, TranscriptTranslation

    token, ev_a, room_a, _room_b = await _setup()
    client.cookies.set("user_token", token)
    async with get_session() as s:
        booth = await create_booth(s, event_id=ev_a, room_id=room_a, language_code="en", language_name="English")
        s.add(BoothTranslationLanguage(booth_id=booth.id, language_code="pt-BR", language_name="Portuguese"))
        # The model lowercases on assignment, so write the old uppercase value directly.
        await s.execute(update(DBBooth).where(DBBooth.id == booth.id).values(language_code="EN"))
        segment = TranscriptSegment(room_id=room_a, language_code="EN", text="Hello")
        s.add(segment)
        await s.flush()
        s.add(TranscriptTranslation(segment_id=segment.id, language_code="pt-BR", text="Olá"))
        await s.commit()
    base = f"/api/workspace/events/{ev_a}/rooms/{room_a}/transcripts/en"

    r = await client.get(base)
    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Hello"]

    r = await client.get(f"{base}?target_lang=pt-BR")
    assert r.status_code == 200
    assert [t["text"] for t in r.json()] == ["Olá"]
