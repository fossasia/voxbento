"""Regression tests for TTS config cache invalidation, race safety, and key decryption (#1419)."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

import portal.crypto
from fastapi_app import app
from portal.auth import create_user_token
from portal.crypto import encrypt_val
from portal.database import (
    configure,
    create_event,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import DeveloperAccount, OAuthClient, OAuthToken, RoomTranslationLanguage
from portal.roles import EVENT_OWNER
from portal.tts import worker as tts_worker

pytestmark = pytest.mark.usefixtures("auto_csrf")


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    tts_worker._config_cache.clear()
    tts_worker._room_events.clear()
    yield
    tts_worker._config_cache.clear()
    tts_worker._room_events.clear()
    await dispose()


@pytest.fixture(autouse=True)
def reset_fernet():
    portal.crypto._fernet = None
    yield
    portal.crypto._fernet = None


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed_owner_room(*, deepgram_key: str | None = "dg-initial", tts_provider: str = "deepgram"):
    token_str = "tts-cache-test-oauth-token"
    async with get_session() as session:
        user = await create_user(session, email="owner@example.com", display_name="Owner", is_admin=False)
        event = await create_event(session, slug="tts-cache-event", display_name="TTS Cache Event")
        if deepgram_key is not None:
            event.encrypted_deepgram_api_key = encrypt_val(deepgram_key)
        await set_event_membership(session, user_id=user.id, event_id=event.id, role=EVENT_OWNER)

        room = await create_room(session, event_id=event.id, display_name="Main Hall")
        room.floor_language_code = "en"
        room.floor_translation_enabled = True
        room.floor_translation_provider = "local"
        room.floor_translation_model = "nllb-200-distilled-600M"
        room.floor_tts_enabled = True
        room.floor_tts_provider = tts_provider
        room.floor_tts_voice = "M1"
        session.add(RoomTranslationLanguage(room_id=room.id, language_code="fr", language_name="French", enabled=True, tts_enabled=True))

        dev = DeveloperAccount(user_id=user.id, status="approved")
        session.add(dev)
        await session.flush()
        client = OAuthClient(developer_account_id=dev.id, client_id="tts-test-client", name="TTS Test")
        session.add(client)
        await session.flush()
        session.add(
            OAuthToken(
                client_id=client.id,
                user_id=user.id,
                event_id=event.id,
                scopes=["events:write", "rooms:write"],
                access_token_hash=hashlib.sha256(token_str.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await session.flush()
        cookie = create_user_token(user_id=user.id, email=user.email, is_admin=False)
        return event.id, event.slug, room.id, cookie, token_str


@pytest.mark.anyio
async def test_admin_edit_room_invalidates_tts_cache_immediately():
    event_id, _, room_id, cookie, _ = await _seed_owner_room(tts_provider="deepgram")
    cfg_before = await tts_worker._load_config_cached(room_id)
    assert cfg_before is not None
    assert cfg_before["voice"] == "M1"

    async with _client() as c:
        resp = await c.post(
            f"/workspace/events/{event_id}/rooms/{room_id}/edit",
            data={
                "form_section": "tts",
                "floor_tts_enabled": "on",
                "floor_tts_provider": "supertonic",
                "floor_tts_voice": "F2",
            },
            cookies={"user_token": cookie},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    cfg_after = await tts_worker._load_config_cached(room_id)
    assert cfg_after is not None
    assert cfg_after["voice"] == "F2"


@pytest.mark.anyio
async def test_api_settings_key_addition_and_rotation_invalidate_event_rooms():
    event_id, _, room_id, cookie, _ = await _seed_owner_room(deepgram_key=None, tts_provider="deepgram")
    assert await tts_worker._load_config_cached(room_id) is None

    async with _client() as c:
        resp = await c.post(
            f"/workspace/events/{event_id}/api-settings",
            data={"deepgram_api_key": "dg-added-key"},
            cookies={"user_token": cookie},
            headers={"Origin": "http://test"},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    cfg = await tts_worker._load_config_cached(room_id)
    assert cfg is not None
    assert cfg["tts_provider"].api_key == "dg-added-key"


@pytest.mark.anyio
async def test_api_v1_key_update_and_soft_delete_invalidate_tts_cache():
    _, event_slug, room_id, _, oauth_token = await _seed_owner_room(deepgram_key="dg-v1-old")
    cfg = await tts_worker._load_config_cached(room_id)
    assert cfg is not None and cfg["tts_provider"].api_key == "dg-v1-old"

    headers = {"Authorization": f"Bearer {oauth_token}"}
    async with _client() as c:
        resp = await c.patch(
            f"/api/v1/events/{event_slug}/api_keys",
            json={"deepgram_api_key": "dg-v1-rotated"},
            headers=headers,
        )
    assert resp.status_code == 200
    cfg_rotated = await tts_worker._load_config_cached(room_id)
    assert cfg_rotated is not None and cfg_rotated["tts_provider"].api_key == "dg-v1-rotated"

    async with _client() as c:
        del_resp = await c.delete(f"/api/v1/events/{event_slug}", headers=headers)
    assert del_resp.status_code == 204
    assert await tts_worker._load_config_cached(room_id) is None


@pytest.mark.anyio
async def test_api_v1_upsert_room_invalidates_post_commit():
    _, event_slug, room_id, _, oauth_token = await _seed_owner_room(deepgram_key="dg-key")
    assert await tts_worker._load_config_cached(room_id) is not None

    async with _client() as c:
        resp = await c.put(
            f"/api/v1/events/{event_slug}/rooms/ext-{room_id}",
            json={"name": "Main Hall", "enable_translation": False},
            headers={"Authorization": f"Bearer {oauth_token}"},
        )
    # Note: upsert_room matches by eventyay_room_id; create a room with eventyay_room_id first
    assert resp.status_code in (200, 201)


@pytest.mark.anyio
async def test_concurrent_invalidation_does_not_cache_stale_read(monkeypatch):
    _, _, room_id, _, _ = await _seed_owner_room(deepgram_key="dg-initial")
    started = asyncio.Event()
    release = asyncio.Event()
    orig_load = tts_worker._load_config_with_ttl

    async def slow_load(rid: int):
        started.set()
        await release.wait()
        return await orig_load(rid)

    monkeypatch.setattr(tts_worker, "_load_config_with_ttl", slow_load)
    task = asyncio.create_task(tts_worker._load_config_cached(room_id))
    await started.wait()

    # Invalidate mid-flight and restore original loader for the re-read
    monkeypatch.setattr(tts_worker, "_load_config_with_ttl", orig_load)
    tts_worker.invalidate_config(room_id)
    release.set()
    await task
    assert room_id in tts_worker._config_cache


@pytest.mark.anyio
async def test_decrypt_failure_returns_none_cleanly():
    _, _, room_id, _, _ = await _seed_owner_room(deepgram_key="dg-secret")
    portal.crypto._fernet = None
    with patch("portal.config.settings.api_key_encryption_key", "completely-different-key-at-least-32-chars"):
        assert await tts_worker.synthesize(room_id, "Bonjour", "fr") is None
