"""
Tests for listener routes.

Covers:
- Missing event
- Join page rendering
- Join code validation
- Cookie creation
- Audio delay endpoint authorization
- Missing room
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from typing import TypedDict

os.environ["BOOTH_ACCESS_TOKEN"] = ""

import pytest

from portal.config import settings
from portal.database import get_session
from portal.models import Room
from portal.program_relay import RELAY_MODE, RTMPS_MODE, WHIP_MODE


@pytest.fixture(autouse=True)
async def setup_db():
    """Set up an in-memory database for the FastAPI app."""
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def seed_event():
    """Seed an event, room, and booth."""
    from portal.database import create_booth, create_event, create_room, get_session

    async with get_session() as s:
        event = await create_event(s, slug="testcon", display_name="TestCon 2026")
        room = await create_room(s, event_id=event.id, display_name="Main Hall")
        booth = await create_booth(
            s,
            event_id=event.id,
            room_id=room.id,
            language_code="en",
            language_name="English",
        )
    return event, room, booth


def _client():
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


class TestListenerRoutes:
    @pytest.mark.anyio
    async def test_missing_event_returns_404(self):
        async with _client() as c:
            resp = await c.get("/listener/does-not-exist")

        assert resp.status_code == 404

    @pytest.mark.anyio
    async def test_listener_without_code_renders_join_form(self, seed_event):
        event, _, _ = seed_event

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}")

        assert resp.status_code == 200
        assert b"Join Event" in resp.content
        assert b"Enter the join code" in resp.content
        assert b"cdn.tailwindcss.com" not in resp.content
        assert b"css/listener-join.css" in resp.content
        assert b'name="room"' not in resp.content
        assert b'name="lang"' not in resp.content

    @pytest.mark.anyio
    async def test_join_form_keeps_room_and_language_from_link(self, seed_event):
        event, room, _ = seed_event

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}", params={"room": str(room.id), "lang": "en"})

        assert resp.status_code == 200
        assert f'<input type="hidden" name="room" value="{room.id}">'.encode() in resp.content
        assert b'<input type="hidden" name="lang" value="en">' in resp.content

    @pytest.mark.anyio
    async def test_join_form_keeps_caption_choices_from_link(self, seed_event):
        event, room, _ = seed_event
        choices = {"translation": "fr", "mode": "translated", "aloud": "1"}

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}", params={"room": str(room.id), "lang": "en", **choices})

        assert resp.status_code == 200
        for key, value in choices.items():
            assert f'<input type="hidden" name="{key}" value="{value}">'.encode() in resp.content

    @pytest.mark.anyio
    async def test_join_form_escapes_room_and_language_from_link(self, seed_event):
        event, _, _ = seed_event

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}", params={"room": '"><script>', "lang": "en"})

        assert resp.status_code == 200
        assert b'"><script>' not in resp.content
        assert b"&#34;&gt;&lt;script&gt;" in resp.content

    @pytest.mark.anyio
    async def test_invalid_join_code_shows_error(self, seed_event):
        event, _, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}?code=WRONG")

        assert resp.status_code == 200
        assert b"Invalid join code." in resp.content

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("expected_code", "submitted_code"),
        [
            ("ROOM42", "ROOM42"),
            ("ROOM42", "room42"),
            ("ROOM42", " Room42 "),
            ("EVENT99", "event99"),
            ("ABC123", "aBc123"),
            ("TECH2026", " tech2026 "),
        ],
    )
    async def test_valid_join_code_sets_cookie(self, seed_event, expected_code, submitted_code):
        event, _, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = expected_code

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}", params={"code": submitted_code})

        assert resp.status_code == 200
        assert resp.cookies.get(f"listener_code_{event.slug}") == expected_code

    @pytest.mark.anyio
    @pytest.mark.parametrize("forwarded_proto, secure", [("https", True), (None, False)])
    async def test_join_code_cookie_secure_flag_follows_scheme(self, seed_event, monkeypatch, forwarded_proto, secure):
        from portal.config import settings
        from portal.database import get_session

        monkeypatch.setattr(settings, "public_base_url", "http://localhost:8000")
        event, _, _ = seed_event
        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        headers = {"x-forwarded-proto": forwarded_proto} if forwarded_proto else {}
        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}", params={"code": "ROOM42"}, headers=headers)

        cookie = resp.headers["set-cookie"]
        assert ("Secure" in cookie) is secure
        assert "HttpOnly" in cookie
        assert "samesite=lax" in cookie.lower()

    @pytest.mark.anyio
    async def test_listener_status_is_announced(self, seed_event):
        """Screen reader users must hear when the stream goes live or drops."""
        event, _, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}?code=ROOM42")

        assert resp.status_code == 200
        assert '<div id="status" role="status">' in resp.text

    @pytest.mark.anyio
    async def test_listener_page_has_share_button(self, seed_event):
        event, _, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}?code=ROOM42")

        assert resp.status_code == 200
        assert b'id="share-event-btn"' in resp.content

    @pytest.mark.anyio
    async def test_listener_page_share_url_is_canonical_without_join_code(self, seed_event):
        event, _, _ = seed_event

        from portal.config import settings
        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}?code=ROOM42")

        assert resp.status_code == 200
        expected_url = f"{settings.public_base_url}/listener/{event.slug}"
        assert f'"shareUrl": "{expected_url}"'.encode() in resp.content
        assert b"?code=" not in resp.content.split(b'"shareUrl"')[1].split(b"\n")[0]

    @pytest.mark.anyio
    async def test_audio_delay_requires_listener_access(self, seed_event):
        event, room, _ = seed_event

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}/rooms/{room.id}/audio-delay")

        assert resp.status_code == 403

    @pytest.mark.anyio
    async def test_audio_delay_unknown_room_returns_404(self, seed_event):
        event, _, _ = seed_event

        from portal.database import get_session

        async with get_session() as s:
            db_event = await s.get(type(event), event.id)
            db_event.listener_join_code = "ROOM42"

        async with _client() as c:
            resp = await c.get(f"/listener/{event.slug}/rooms/9999/audio-delay?code=ROOM42")

        assert resp.status_code == 404


class ListenerBooth(TypedDict):
    language_code: str
    language_name: str
    translation_enabled: bool
    translation_languages: list[dict[str, str | bool]]


def _listener_booths(html: str) -> list[ListenerBooth]:
    """The booth list the listener page hands to listener-event.js."""
    match = re.search(r'<script id="listener-data" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))["booths"]


async def _floor_entries(seed_event, **room_fields) -> list[ListenerBooth]:
    """The floor entries a listener page carries after setting these room fields."""
    event, room, _ = seed_event

    async with get_session() as s:
        db_event = await s.get(type(event), event.id)
        db_event.listener_join_code = "ROOM42"
        db_room = await s.get(Room, room.id)
        for name, value in room_fields.items():
            setattr(db_room, name, value)
        await s.commit()

    async with _client() as c:
        resp = await c.get(f"/listener/{event.slug}?code=ROOM42")

    assert resp.status_code == 200
    return [b for b in _listener_booths(resp.text) if b["language_code"] == "floor"]


async def _floor_names(seed_event, **room_fields) -> list[str]:
    return [b["language_name"] for b in await _floor_entries(seed_event, **room_fields)]


class TestListenerFloorAudio:
    """The original floor audio is offered when the room has a floor feed, with or without captions (#1082)."""

    @pytest.fixture(autouse=True)
    @staticmethod
    def enable_ingest(monkeypatch):
        monkeypatch.setattr(settings, "program_ingest_enabled", True)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "room_fields",
        [
            pytest.param({"floor_source": "jitsi_bot", "meeting_agent_enabled": True}, id="meeting-agent"),
            pytest.param({"floor_source": "program_ingest", "program_key_hash": "a" * 64}, id="encoder"),
            pytest.param({"floor_source": "program_ingest", "program_session_secret_hash": "b" * 64}, id="audio-desk"),
        ],
    )
    async def test_floor_audio_offered_without_captions(self, seed_event, room_fields):
        expiry = datetime.now(UTC) + timedelta(hours=1)
        names = await _floor_names(
            seed_event,
            floor_transcription_enabled=False,
            program_key_expires_at=expiry,
            program_session_secret_expires_at=expiry,
            **room_fields,
        )
        assert names == ["Floor Audio (Original)"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("session_id", [None, "connected-sender"])
    async def test_expiry_only_blocks_new_publishers(self, seed_event, session_id):
        expired = datetime.now(UTC) - timedelta(hours=1)
        names = await _floor_names(
            seed_event,
            floor_source="program_ingest",
            floor_transcription_enabled=False,
            program_key_hash="a" * 64,
            program_key_expires_at=expired,
            program_session_secret_hash="b" * 64,
            program_session_secret_expires_at=expired,
            program_session_id=session_id,
        )
        assert names == (["Floor Audio (Original)"] if session_id else [])

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", [WHIP_MODE, RTMPS_MODE, RELAY_MODE])
    async def test_disabled_ingest_hides_saved_feed(self, seed_event, monkeypatch, mode):
        monkeypatch.setattr(settings, "program_ingest_enabled", mode != WHIP_MODE)
        monkeypatch.setattr(settings, "program_rtmps_enabled", False)
        monkeypatch.setattr(settings, "program_relay_enabled", False)
        assert not await _floor_names(
            seed_event,
            program_ingest_mode=mode,
            floor_source="program_ingest",
            floor_transcription_enabled=False,
            program_key_hash="a" * 64,
            program_key_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

    @pytest.mark.anyio
    async def test_disabling_relay_preserves_connected_floor_audio(self, seed_event, monkeypatch):
        monkeypatch.setattr(settings, "program_relay_enabled", False)
        names = await _floor_names(
            seed_event,
            floor_source="program_ingest",
            floor_transcription_enabled=False,
            program_ingest_mode=RELAY_MODE,
            program_session_id="connected-encoder",
        )
        assert names == ["Floor Audio (Original)"]

    @pytest.mark.anyio
    async def test_floor_audio_offers_no_translation_without_captions(self, seed_event):
        """Floor translations are made from floor captions, so a captions-off room must not offer them."""
        entries = await _floor_entries(
            seed_event,
            floor_source="jitsi_bot",
            meeting_agent_enabled=True,
            floor_transcription_enabled=False,
            floor_translation_enabled=True,
        )

        assert entries[0]["translation_enabled"] is False
        assert entries[0]["translation_languages"] == []

    @pytest.mark.anyio
    async def test_floor_audio_still_offered_with_captions_and_no_feed(self, seed_event):
        names = await _floor_names(
            seed_event, floor_source="jitsi_bot", meeting_agent_enabled=False, floor_transcription_enabled=True
        )

        assert names == ["Floor Audio (Original)"]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "room_fields",
        [
            pytest.param({"floor_source": "jitsi_bot", "meeting_agent_enabled": False}, id="meeting-agent-off"),
            pytest.param({"floor_source": "program_ingest"}, id="program-ingest-without-credentials"),
        ],
    )
    async def test_floor_audio_hidden_without_feed_or_captions(self, seed_event, room_fields):
        names = await _floor_names(seed_event, floor_transcription_enabled=False, **room_fields)

        assert names == []
