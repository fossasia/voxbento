"""Tests for the api_v1 room sync endpoint (PUT /api/v1/events/{slug}/rooms/{id}).

Covers room creation, updates, partial-update semantics, language and booth reconciliation,
active session deletion protection, and concurrent creation conflict recovery.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("BOOTH_ACCESS_TOKEN", "")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")

import pytest
from sqlalchemy.exc import IntegrityError

from portal import database, models

ACCESS_TOKEN = "test-room-sync-token"


@pytest.fixture(autouse=True)
async def setup_db():
    from portal.database import configure, dispose, init_db

    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def _client():
    from httpx import ASGITransport, AsyncClient

    from fastapi_app import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed():
    """Create an event whose owner holds a rooms:write token."""
    from portal.auth import hash_password
    from portal.database import create_event, create_user, get_session, set_event_membership
    from portal.models import DeveloperAccount, OAuthClient, OAuthToken
    from portal.roles import EVENT_OWNER

    async with get_session() as s:
        user = await create_user(
            s,
            email="owner@example.com",
            display_name="Owner",
            password_hash=hash_password("password123"),
        )
        event = await create_event(s, slug="synccon", display_name="SyncCon 2026")
        await set_event_membership(s, user_id=user.id, event_id=event.id, role=EVENT_OWNER)

        dev_account = DeveloperAccount(user_id=user.id, status="approved")
        s.add(dev_account)
        await s.flush()
        client = OAuthClient(developer_account_id=dev_account.id, client_id="sync-client", name="Sync")
        s.add(client)
        await s.flush()
        s.add(
            OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=[
                    "rooms:write",
                    "booths:read",
                    "booths:write",
                    "sessions:manage",
                    "transcripts:read",
                    "listeners:provision",
                ],
                access_token_hash=hashlib.sha256(ACCESS_TOKEN.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
    return event


def _auth():
    return {"Authorization": f"Bearer {ACCESS_TOKEN}"}


async def _languages_and_booths(room_id: int):
    from sqlalchemy import select

    from portal.database import get_session
    from portal.models import DBBooth, RoomTranslationLanguage

    async with get_session() as s:
        langs = (
            (await s.execute(select(RoomTranslationLanguage).where(RoomTranslationLanguage.room_id == room_id)))
            .scalars()
            .all()
        )
        booths = (await s.execute(select(DBBooth).where(DBBooth.room_id == room_id))).scalars().all()
    return sorted(rl.language_code for rl in langs), sorted(b.language_code for b in booths)


@pytest.mark.anyio
async def test_create_room_success():
    """Verify creating a new room persists the room, returns canonical booths, and logs audit."""
    from sqlalchemy import select

    from portal.database import get_session
    from portal.models import OAuthAuditLog, Room

    event = await _seed()

    async with _client() as c:
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-create-1",
            json={
                "name": "Keynote Room",
                "target_languages": ["fr", "de"],
                "enable_transcription": True,
                "transcription_provider": "local",
                "transcription_model": "base",
                "source_language": "en",
                "enable_translation": True,
                "translation_provider": "openai",
                "translation_model": "gpt-4o-mini",
            },
            headers=_auth(),
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    room_id = data["room_id"]
    assert len(data["booths"]) == 2

    # Verify WHEP and WHIP URLs
    languages = [b["language"] for b in data["booths"]]
    assert sorted(languages) == ["de", "fr"]
    for b in data["booths"]:
        assert b["whip_path"] == f"{event.slug}/{room_id}/{b['language']}"
        assert b["whep_url"].endswith(f"/{event.slug}/{room_id}/{b['language']}/whep")

    # Verify persistence
    async with get_session() as s:
        room = await s.get(Room, room_id)
        assert room is not None
        assert room.display_name == "Keynote Room"
        assert room.eventyay_room_id == "room-create-1"
        assert room.floor_transcription_enabled is True
        assert room.floor_transcription_provider == "local"
        assert room.floor_transcription_model == "base"
        assert room.floor_language_code == "en"
        assert room.floor_translation_enabled is True
        assert room.floor_translation_provider == "openai"
        assert room.floor_translation_model == "gpt-4o-mini"

        # Verify audit log
        audit_res = await s.execute(
            select(OAuthAuditLog).where(
                OAuthAuditLog.action == "room.created",
                OAuthAuditLog.request_path == f"/api/v1/events/{event.slug}/rooms/room-create-1",
            )
        )
        audit = audit_res.scalar_one_or_none()
        assert audit is not None
        assert audit.status_code == 201


@pytest.mark.anyio
async def test_create_without_name_is_rejected():
    """Verify room creation fails with 400 when name is missing or empty."""
    event = await _seed()

    async with _client() as c:
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-new",
            json={"target_languages": ["fr"]},
            headers=_auth(),
        )

    assert resp.status_code == 400
    assert "name" in resp.text


@pytest.mark.anyio
async def test_new_rooms_whose_names_leave_no_ascii_letters_get_a_meeting_each():
    """A room the API adds is saved with a meeting link of its own (#1485)."""
    from portal.database import get_session
    from portal.meeting_source import agent_url
    from portal.models import Room
    from portal.room_setup import default_jitsi_url

    event = await _seed()

    room_ids = []
    async with _client() as c:
        for key, name in (("hall-a", "主会场"), ("hall-b", "会议室")):
            resp = await c.put(f"/api/v1/events/{event.slug}/rooms/{key}", json={"name": name}, headers=_auth())
            assert resp.status_code == 200, resp.text
            room_ids.append(resp.json()["room_id"])

    async with get_session() as s:
        first, second = [await s.get(Room, room_id) for room_id in room_ids]
    assert first.jitsi_url == default_jitsi_url(event.slug, first.id, "主会场")
    assert second.jitsi_url == default_jitsi_url(event.slug, second.id, "会议室")
    assert agent_url(first, event) != agent_url(second, event)


@pytest.mark.anyio
async def test_updating_a_room_that_has_no_saved_meeting_does_not_give_it_one():
    """A room added before #1485 keeps the meeting its name resolves to."""
    from portal.database import create_room, get_session
    from portal.models import Room

    event = await _seed()
    async with get_session() as s:
        room = await create_room(s, event_id=event.id, display_name="Old Hall", eventyay_room_id="old-hall")
        room_id = room.id

    async with _client() as c:
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/old-hall", json={"target_languages": ["fr"]}, headers=_auth()
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["room_id"] == room_id
    async with get_session() as s:
        assert (await s.get(Room, room_id)).jitsi_url is None


@pytest.mark.anyio
async def test_update_existing_room():
    """Verify updating an existing room preserves room ID and records room.updated audit log."""
    from sqlalchemy import select

    from portal.database import get_session
    from portal.models import OAuthAuditLog, Room

    event = await _seed()

    async with _client() as c:
        create_resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-update-1",
            json={"name": "Initial Name", "target_languages": ["es"]},
            headers=_auth(),
        )
        assert create_resp.status_code == 200
        room_id = create_resp.json()["room_id"]

        update_resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-update-1",
            json={
                "name": "Updated Name",
                "enable_transcription": True,
                "transcription_provider": "local",
            },
            headers=_auth(),
        )

    assert update_resp.status_code == 200
    assert update_resp.json()["room_id"] == room_id

    async with get_session() as s:
        room = await s.get(Room, room_id)
        assert room.display_name == "Updated Name"
        assert room.floor_transcription_enabled is True

        audit_res = await s.execute(
            select(OAuthAuditLog).where(
                OAuthAuditLog.action == "room.updated",
                OAuthAuditLog.request_path == f"/api/v1/events/{event.slug}/rooms/room-update-1",
            )
        )
        audit = audit_res.scalar_one_or_none()
        assert audit is not None
        assert audit.status_code == 200


@pytest.mark.anyio
async def test_partial_update_keeps_languages_and_booths():
    """Verify omitting target_languages leaves existing translation languages and booths unchanged."""
    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr", "de"]},
            headers=_auth(),
        )
        assert created.status_code == 200
        room_id = created.json()["room_id"]
        assert await _languages_and_booths(room_id) == (["de", "fr"], ["de", "fr"])

        # A payload without target_languages must not remove anything.
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall Renamed"},
            headers=_auth(),
        )

    assert resp.status_code == 200
    assert await _languages_and_booths(room_id) == (["de", "fr"], ["de", "fr"])


async def _room_with_disabled_spanish(*, translation_enabled: bool = False, tts_enabled: bool = False):
    """A deselected language still has a translation row, but no interpreter booth."""
    event = await _seed()
    async with database.get_session() as s:
        room = await database.create_room(s, event_id=event.id, display_name="Hall", eventyay_room_id="hall")
        room.floor_language_code = "en"
        room.floor_transcription_enabled = True
        room.floor_translation_enabled = translation_enabled
        room.floor_translation_provider = "local"
        room.floor_translation_model = "nllb-200-distilled-600M"
        room.floor_tts_enabled = tts_enabled
        room.floor_tts_provider = "supertonic"
        room.floor_tts_voice = "F2"
        spanish = models.RoomTranslationLanguage(
            room_id=room.id, language_code="es", language_name="Spanish", enabled=False, tts_enabled=tts_enabled
        )
        s.add(spanish)
        await s.flush()
        return f"/api/v1/events/{event.slug}/rooms/hall", room.id, spanish.id


@pytest.mark.anyio
@pytest.mark.parametrize(("targets", "tts_enabled"), [(["es"], False), (["es", "fr"], True)])
async def test_room_sync_restores_requested_targets_in_place(targets, tts_enabled):
    url, room_id, spanish_id = await _room_with_disabled_spanish(tts_enabled=tts_enabled)
    payload = {"enable_translation": True, "target_languages": targets}

    async with _client() as c:
        for _ in range(2):  # The retry must preserve both the restored and newly created targets.
            resp = await c.put(url, json=payload, headers=_auth())
            assert resp.status_code == 200, resp.text
            assert await _languages_and_booths(room_id) == (targets, targets)
            async with database.get_session() as s:
                room = await database.get_room_by_id(s, room_id)
                assert room.floor_translation_enabled
                assert room.floor_tts_enabled is tts_enabled
                assert (room.floor_tts_provider, room.floor_tts_voice) == ("supertonic", "F2")
                spanish = await s.get(models.RoomTranslationLanguage, spanish_id)
                assert (spanish.language_code, spanish.language_name) == ("es", "Spanish")
                assert spanish.tts_enabled is tts_enabled
                assert sorted(lang.language_code for lang in room.translation_languages if lang.enabled) == targets


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "expected_booths", "room_enabled"),
    [
        ({"enable_translation": True}, [], True),
        ({"enable_translation": True, "target_languages": None}, [], True),
        ({"enable_translation": False, "target_languages": ["es"]}, ["es"], False),
        ({"target_languages": ["es"]}, ["es"], True),
        ({"enable_translation": None, "target_languages": ["es"]}, ["es"], True),
    ],
)
async def test_room_sync_keeps_spanish_disabled_without_both_fields(payload, expected_booths, room_enabled):
    url, room_id, spanish_id = await _room_with_disabled_spanish(translation_enabled=True)
    async with _client() as c:
        resp = await c.put(url, json=payload, headers=_auth())

    assert resp.status_code == 200, resp.text
    assert await _languages_and_booths(room_id) == (["es"], expected_booths)
    async with database.get_session() as s:
        assert not (await s.get(models.RoomTranslationLanguage, spanish_id)).enabled
        assert (await s.get(models.Room, room_id)).floor_translation_enabled is room_enabled


@pytest.mark.anyio
async def test_room_sync_restores_captions_after_a_booth_only_update():
    url, room_id, spanish_id = await _room_with_disabled_spanish(tts_enabled=True)
    async with _client() as c:
        partial = await c.put(url, json={"target_languages": ["es"]}, headers=_auth())
        assert partial.status_code == 200, partial.text
        assert await _languages_and_booths(room_id) == (["es"], ["es"])
        async with database.get_session() as s:
            assert not (await s.get(models.RoomTranslationLanguage, spanish_id)).enabled

        explicit = await c.put(url, json={"enable_translation": True, "target_languages": ["es"]}, headers=_auth())
        assert explicit.status_code == 200, explicit.text
        async with database.get_session() as s:
            spanish = await s.get(models.RoomTranslationLanguage, spanish_id)
            assert spanish.enabled and spanish.tts_enabled
        assert await _languages_and_booths(room_id) == (["es"], ["es"])


@pytest.mark.anyio
async def test_room_round_trip_keeps_interpreter_only_language_disabled():
    """GET includes booth languages even when their AI captions have been turned off."""
    url, room_id, spanish_id = await _room_with_disabled_spanish(translation_enabled=True)
    async with database.get_session() as s:
        room = await s.get(models.Room, room_id)
        await database.create_booth(
            s, event_id=room.event_id, room_id=room_id, language_code="es", language_name="Spanish"
        )
        s.add(models.RoomTranslationLanguage(room_id=room_id, language_code="fr", language_name="French", enabled=True))

    async with _client() as c:
        result = await c.get(url, headers=_auth())
        assert result.status_code == 200
        payload = result.json()
        assert payload["target_languages"] == ["es", "fr"]
        assert payload["interpreter_only_languages"] == ["es"]
        assert payload["enable_translation"] is True
        response = await c.put(url, json={**payload, "name": "Main Hall"}, headers=_auth())
        assert response.status_code == 200, response.text

    async with database.get_session() as s:
        room = await database.get_room_by_id(s, room_id)
        assert room.display_name == "Main Hall"
        assert not (await s.get(models.RoomTranslationLanguage, spanish_id)).enabled
        assert [lang.language_code for lang in room.translation_languages if lang.enabled] == ["fr"]


@pytest.mark.anyio
async def test_interpreter_only_booth_needs_no_model_support_until_captions_are_requested():
    url, room_id, _ = await _room_with_disabled_spanish(translation_enabled=True)
    async with _client() as c:
        payload = {"enable_translation": True, "target_languages": ["br"], "interpreter_only_languages": ["br"]}
        response = await c.put(url, json=payload, headers=_auth())
        assert response.status_code == 200, response.text
        assert await _languages_and_booths(room_id) == ([], ["br"])
        saved = (await c.get(url, headers=_auth())).json()
        assert saved["interpreter_only_languages"] == ["br"]
        assert (await c.put(url, json=saved, headers=_auth())).status_code == 200
        response = await c.put(url, json={**payload, "interpreter_only_languages": []}, headers=_auth())
        assert response.status_code == 422
        assert await _languages_and_booths(room_id) == ([], ["br"])


@pytest.mark.anyio
async def test_room_sync_rejects_unsupported_target_before_restoring_spanish():
    url, room_id, spanish_id = await _room_with_disabled_spanish()
    async with _client() as c:
        resp = await c.put(url, json={"enable_translation": True, "target_languages": ["es", "br"]}, headers=_auth())

    assert resp.status_code == 422
    assert "Breton" in resp.json()["detail"]
    assert await _languages_and_booths(room_id) == (["es"], [])
    async with database.get_session() as s:
        assert not (await s.get(models.Room, room_id)).floor_translation_enabled
        assert not (await s.get(models.RoomTranslationLanguage, spanish_id)).enabled


@pytest.mark.anyio
async def test_explicit_language_list_still_reconciles():
    """Verify explicitly providing target_languages reconciles list by removing omitted languages."""
    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr", "de"]},
            headers=_auth(),
        )
        room_id = created.json()["room_id"]

        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr"]},
            headers=_auth(),
        )

    assert resp.status_code == 200
    assert await _languages_and_booths(room_id) == (["fr"], ["fr"])


@pytest.mark.anyio
async def test_explicit_language_list_reconciles_languages_and_booths():
    """Verify explicitly providing target_languages adds missing and deletes unrequested booths/languages."""
    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr", "de"]},
            headers=_auth(),
        )
        room_id = created.json()["room_id"]

        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr", "es"]},
            headers=_auth(),
        )

    assert resp.status_code == 200
    assert await _languages_and_booths(room_id) == (["es", "fr"], ["es", "fr"])


@pytest.mark.anyio
async def test_empty_language_list_clears_languages():
    """Verify target_languages: [] clears all existing languages and booths."""
    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": ["fr"]},
            headers=_auth(),
        )
        room_id = created.json()["room_id"]

        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall", "target_languages": []},
            headers=_auth(),
        )

    assert resp.status_code == 200
    assert await _languages_and_booths(room_id) == ([], [])


@pytest.mark.anyio
async def test_update_without_name_keeps_the_existing_name():
    """Verify partial update without name preserves the existing room display name."""
    from portal.database import get_session
    from portal.models import Room

    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall"},
            headers=_auth(),
        )
        room_id = created.json()["room_id"]

        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"target_languages": ["fr"]},
            headers=_auth(),
        )

    assert resp.status_code == 200
    async with get_session() as s:
        room = await s.get(Room, room_id)
        assert room.display_name == "Main Hall"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        {"name": ""},
        {"name": "x" * 201},
        {"name": "Main Hall", "description": "d" * 1001},
        {"name": "Main Hall", "target_languages": ["français"]},
        {"name": "Main Hall", "target_languages": ["x" * 40]},
        {"name": "Main Hall", "target_languages": ["zz"]},
        {"name": "Main Hall", "target_languages": ["floor"]},
    ],
)
async def test_invalid_values_are_rejected(payload):
    """Verify invalid payloads fail schema validation with 422."""
    event = await _seed()

    async with _client() as c:
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json=payload,
            headers=_auth(),
        )

    assert resp.status_code == 422


@pytest.mark.anyio
async def test_room_endpoints_resolve_by_eventyay_room_id():
    """Eventyay routes specify eventyay_room_id (e.g. '24'), not internal primary key."""
    event = await _seed()

    async with _client() as c:
        # Create a room with eventyay_room_id="24"
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/24",
            json={"name": "Main Stage", "target_languages": ["fr", "es"]},
            headers=_auth(),
        )
        assert created.status_code == 200
        internal_room_id = created.json()["room_id"]
        # Verify internal room ID is numeric and different from string '24' if autoincrement started at 1
        assert isinstance(internal_room_id, int)

        # 1. Fetch listener token using Eventyay room ID "24"
        token_resp = await c.post(
            f"/api/v1/events/{event.slug}/rooms/24/listener-token",
            headers=_auth(),
        )
        assert token_resp.status_code == 200
        data = token_resp.json()
        assert "listener_token" in data and len(data["listener_token"]) > 20

        # 2. List booths using Eventyay room ID "24"
        booths_resp = await c.get(
            f"/api/v1/events/{event.slug}/rooms/24/booths",
            headers=_auth(),
        )
        assert booths_resp.status_code == 200
        booths_data = booths_resp.json()
        assert len(booths_data) == 2
        assert {b["language_code"] for b in booths_data} == {"fr", "es"}

        # 3. Both endpoints also work with internal numeric room ID
        token_resp_internal = await c.post(
            f"/api/v1/events/{event.slug}/rooms/{internal_room_id}/listener-token",
            headers=_auth(),
        )
        assert token_resp_internal.status_code == 200


@pytest.mark.anyio
async def test_room_endpoints_prioritize_eventyay_id_over_internal_id_collision():
    """When an Eventyay room ID numerically matches another room's internal ID, Eventyay ID takes priority."""
    event = await _seed()

    async with _client() as c:
        # Create Room 1 with eventyay_room_id="2"
        res1 = await c.put(
            f"/api/v1/events/{event.slug}/rooms/2",
            json={"name": "Room A", "target_languages": ["fr"]},
            headers=_auth(),
        )
        assert res1.status_code == 200
        room_a_internal_id = res1.json()["room_id"]  # typically 1 in fresh SQLite

        # Create Room 2 with eventyay_room_id=str(room_a_internal_id) (e.g. "1")
        res2 = await c.put(
            f"/api/v1/events/{event.slug}/rooms/{room_a_internal_id}",
            json={"name": "Room B", "target_languages": ["es"]},
            headers=_auth(),
        )
        assert res2.status_code == 200

        # Querying with room_id=str(room_a_internal_id) must resolve to Room B (matching eventyay_room_id),
        # NOT Room A (whose internal PK happens to match)
        booths_resp = await c.get(
            f"/api/v1/events/{event.slug}/rooms/{room_a_internal_id}/booths",
            headers=_auth(),
        )
        assert booths_resp.status_code == 200
        booths_data = booths_resp.json()
        assert len(booths_data) == 1
        assert booths_data[0]["language_code"] == "es"  # Room B's booth, not Room A's "fr"


@pytest.mark.anyio
async def test_room_endpoint_handles_non_ascii_digit_without_server_error():
    """Non-ASCII digits like '²' (where isdigit() is True but int() raises ValueError) return 404, not 500."""
    event = await _seed()

    async with _client() as c:
        res = await c.get(
            f"/api/v1/events/{event.slug}/rooms/²/booths",
            headers=_auth(),
        )
        assert res.status_code == 404
        assert res.json()["detail"] == "Room not found"


@pytest.mark.anyio
async def test_active_session_deletion_guard():
    """Verify removing a target language with an active session raises 409 Conflict."""
    from portal.booth_identity import make_booth_id
    from portal.globals import booths

    event = await _seed()

    async with _client() as c:
        created = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-active-guard",
            json={"name": "Active Session Room", "target_languages": ["fr", "de"]},
            headers=_auth(),
        )
        room_id = created.json()["room_id"]

        # Simulate an active connected stream on the 'fr' booth
        booth_id = make_booth_id(event.slug, room_id, "fr")
        booth = booths._get_or_create_booth(booth_id, "French", "fr", room_id=room_id)
        booth.ingest_status = "connected"

        # Attempt to remove 'fr'
        resp = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-active-guard",
            json={"name": "Active Session Room", "target_languages": ["de"]},
            headers=_auth(),
        )

        assert resp.status_code == 409
        assert "Cannot remove language 'fr' while it has an active session running." in resp.json()["detail"]

        # Clean up in-memory booth status
        booth.ingest_status = "idle"


@pytest.mark.anyio
async def test_integrity_error_concurrent_creation_retry_path(tmp_path: Path):
    """Verify _create_or_update_base_room recovers from a real SQLite UNIQUE constraint violation.

    Uses a temporary file-backed SQLite database in WAL mode to model a true concurrent race
    where a competing session inserts and commits a room with (event_id, eventyay_room_id)
    before the endpoint's pending insert flushes. The endpoint hits SQLite's real UNIQUE constraint,
    rolls back the savepoint, and recovers by re-querying and updating the winner row.
    """
    from sqlalchemy import event as sa_event
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from fastapi_app import app
    from portal.auth import hash_password
    from portal.database import create_event, create_user, get_db_session, set_event_membership
    from portal.models import Base, DeveloperAccount, OAuthClient, OAuthToken, Room
    from portal.routers.api_v1 import _get_event_for_request, _lock_event_for_request

    # 1. Isolated temporary file-backed SQLite database with WAL mode
    db_file = tmp_path / "test_concurrent_rooms.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    file_engine = create_async_engine(db_url, poolclass=NullPool)

    @sa_event.listens_for(file_engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    file_session_factory = async_sessionmaker(file_engine, expire_on_commit=False)

    # 2. Seed event and OAuth credentials into the file-backed database
    async with file_session_factory() as s:
        async with s.begin():
            user = await create_user(
                s,
                email="owner@example.com",
                display_name="Owner",
                password_hash=hash_password("password123"),
            )
            event = await create_event(s, slug="synccon", display_name="SyncCon 2026")
            await set_event_membership(s, user_id=user.id, event_id=event.id, role="event_owner")

            dev_account = DeveloperAccount(user_id=user.id, status="approved")
            s.add(dev_account)
            await s.flush()
            client = OAuthClient(developer_account_id=dev_account.id, client_id="sync-client", name="Sync")
            s.add(client)
            await s.flush()
            s.add(
                OAuthToken(
                    client_id=client.id,
                    user_id=user.id,
                    event_id=event.id,
                    scopes=["rooms:write"],
                    access_token_hash=hashlib.sha256(ACCESS_TOKEN.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                )
            )

    # 3. Inject file-backed session into the endpoint
    async def _override_get_db_session():
        async with file_session_factory() as session:
            async with session.begin():
                yield session

    app.dependency_overrides[get_db_session] = _override_get_db_session

    original_flush = AsyncSession.flush

    # 4. Competing session commits before the endpoint's flush reaches SQLite
    async def _concurrent_insert_and_real_flush(session_self, *args, **kwargs):
        if not getattr(session_self, "_tested_collision", False):
            session_self._tested_collision = True
            async with file_session_factory() as competing_session:
                async with competing_session.begin():
                    competing_session.add(
                        Room(
                            event_id=event.id,
                            display_name="Concurrent Winner",
                            eventyay_room_id="room-concurrent-1",
                        )
                    )
        # Call the REAL flush so SQLite enforces UNIQUE(event_id, eventyay_room_id)
        return await original_flush(session_self, *args, **kwargs)

    # In PostgreSQL, write_lock=True uses row-level with_for_update() which permits concurrent room inserts.
    # In SQLite, PR #860 serializes event mutations via update(Event), which locks the entire file.
    # We bypass SQLite's artificial table lock to exercise the real UNIQUE constraint and savepoint rollback.
    async def _unlocked_get_event(db, slug, *, write_lock=True):
        return await _get_event_for_request(db, slug, write_lock=False)

    async def _unlocked_lock_event(db, evt, *, write_lock=True):
        return await _lock_event_for_request(db, evt, write_lock=False)

    try:
        with (
            patch("sqlalchemy.ext.asyncio.AsyncSession.flush", new=_concurrent_insert_and_real_flush),
            patch("portal.routers.api_v1._get_event_for_request", new=_unlocked_get_event),
            patch("portal.routers.api_v1._lock_event_for_request", new=_unlocked_lock_event),
        ):
            async with _client() as c:
                resp = await c.put(
                    f"/api/v1/events/{event.slug}/rooms/room-concurrent-1",
                    json={"name": "Updated After Collision", "enable_transcription": True},
                    headers=_auth(),
                )

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"

        # 5. Verify the existing recovery branch re-queried and updated the room
        async with file_session_factory() as s:
            room = await s.get(Room, data["room_id"])
            assert room is not None
            assert room.display_name == "Updated After Collision"
            assert room.floor_transcription_enabled is True
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        await file_engine.dispose()


@pytest.mark.anyio
async def test_integrity_error_when_room_still_missing_raises_500():
    """Verify _create_or_update_base_room raises 500 if IntegrityError occurs and room is still not found."""
    event = await _seed()

    async def _failing_flush(session_self, *args, **kwargs):
        raise IntegrityError("mock statement", "mock params", "mock orig")

    with patch("sqlalchemy.ext.asyncio.AsyncSession.flush", new=_failing_flush):
        async with _client() as c:
            resp = await c.put(
                f"/api/v1/events/{event.slug}/rooms/room-error-1",
                json={"name": "Will Fail"},
                headers=_auth(),
            )

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Failed to upsert room"


@pytest.mark.anyio
async def test_booth_endpoints_reject_invalid_language_code_with_400():
    """Invalid language_code in path parameters must return 400 Bad Request, not 500."""
    event = await _seed()

    async with _client() as c:
        # Create a room first
        put_room = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall"},
            headers=_auth(),
        )
        assert put_room.status_code == 200
        room_id = put_room.json()["room_id"]

        endpoints = [
            ("get", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang"),
            ("post", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang"),
            ("delete", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang"),
            ("post", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang/transcription/start"),
            ("post", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang/transcription/stop"),
            ("get", f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/invalid_lang/transcripts/export"),
        ]

        for method, url in endpoints:
            req = getattr(c, method)
            res = await req(url, headers=_auth())
            assert res.status_code == 400, f"Expected 400 for {method.upper()} {url}, got {res.status_code}: {res.text}"
            assert "Language code must be exactly two lowercase ASCII letters" in res.json()["detail"]


@pytest.mark.anyio
async def test_booth_endpoints_preserve_cross_event_404_with_invalid_language_code():
    """A token scoped to Event A must receive 404 Event not found for Event B even with invalid language_code."""
    from portal.database import create_event, create_room, get_session

    await _seed()

    async with get_session() as s:
        event_b = await create_event(s, slug="othercon", display_name="OtherCon 2026")
        room_b = await create_room(s, event_id=event_b.id, display_name="Other Hall")

    async with _client() as c:
        endpoints = [
            ("get", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang"),
            ("post", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang"),
            ("delete", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang"),
            ("post", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang/transcription/start"),
            ("post", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang/transcription/stop"),
            ("get", f"/api/v1/events/{event_b.slug}/rooms/{room_b.id}/booths/invalid_lang/transcripts/export"),
        ]

        for method, url in endpoints:
            req = getattr(c, method)
            res = await req(url, headers=_auth())
            assert res.status_code == 404, f"Expected 404 for {method.upper()} {url}, got {res.status_code}: {res.text}"
            assert res.json()["detail"] == "Event not found"


@pytest.mark.anyio
async def test_booth_endpoints_normalise_language_code():
    """Uppercase or padded language codes are normalised before use downstream."""
    event = await _seed()

    async with _client() as c:
        put_room = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall"},
            headers=_auth(),
        )
        assert put_room.status_code == 200
        room_id = put_room.json()["room_id"]
        base = f"/api/v1/events/{event.slug}/rooms/{room_id}/booths"

        created = await c.post(f"{base}/EN", headers=_auth())
        assert created.status_code == 200, created.text
        assert created.json()["whip_path"] == f"{event.slug}/{room_id}/en"

        duplicate = await c.post(f"{base}/%20en%20", headers=_auth())
        assert duplicate.status_code == 409

        fetched = await c.get(f"{base}/En", headers=_auth())
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["language_code"] == "en"

        deleted = await c.delete(f"{base}/EN", headers=_auth())
        assert deleted.status_code == 200, deleted.text
        assert (await c.get(f"{base}/en", headers=_auth())).status_code == 404


@pytest.mark.anyio
async def test_create_booth_rejects_floor_language():
    """'floor' is reserved for the floor channel and cannot be created as a booth."""
    event = await _seed()

    async with _client() as c:
        put_room = await c.put(
            f"/api/v1/events/{event.slug}/rooms/room-1",
            json={"name": "Main Hall"},
            headers=_auth(),
        )
        room_id = put_room.json()["room_id"]

        res = await c.post(
            f"/api/v1/events/{event.slug}/rooms/{room_id}/booths/FLOOR",
            headers=_auth(),
        )
        assert res.status_code == 400
        assert res.json()["detail"] == "'floor' is not a valid booth language for a room."
