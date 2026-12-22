"""The voice worker's cached room settings and ElevenLabs model choice (#1419)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from portal.crypto import encrypt_val
from portal.database import configure, create_event, create_room, dispose, get_session, init_db
from portal.models import Event, Room
from portal.tts import worker
from portal.tts.providers import elevenlabs
from portal.tts.providers.elevenlabs import ElevenLabsTTSProvider


@pytest.fixture
async def room():
    configure("sqlite+aiosqlite://")
    await init_db()
    async with get_session() as session:
        event = await create_event(session, slug="voicecon", display_name="VoiceCon")
        created = await create_room(session, event_id=event.id, display_name="Main Hall")
        event.encrypted_deepgram_api_key = encrypt_val("old-key")
        created.floor_tts_enabled = created.floor_translation_enabled = True
    worker._config_cache.clear()
    yield created
    worker._config_cache.clear()
    await dispose()


async def _change(model, row_id: int, **values) -> None:
    async with get_session() as session:
        row = await session.get(model, row_id)
        for name, value in values.items():
            setattr(row, name, value)


@pytest.mark.anyio
async def test_a_new_api_key_is_used_at_once(room):
    assert (await worker._load_config_cached(room.id))["tts_provider"].api_key == "old-key"
    await _change(Event, room.event_id, encrypted_deepgram_api_key=encrypt_val("new-key"))
    assert (await worker._load_config_cached(room.id))["tts_provider"].api_key == "new-key"


@pytest.mark.anyio
async def test_a_voice_change_is_used_at_once(room):
    await worker._load_config_cached(room.id)
    await _change(Room, room.id, floor_tts_enabled=False)
    assert await worker._load_config_cached(room.id) is None


@pytest.mark.anyio
async def test_a_deleted_event_is_not_spoken(room):
    await worker._load_config_cached(room.id)
    await _change(Event, room.event_id, deleted_at=datetime.now(timezone.utc))
    assert await worker._load_config_cached(room.id) is None


@pytest.mark.anyio
async def test_an_unreadable_key_gives_no_voice(room):
    await _change(Event, room.event_id, encrypted_deepgram_api_key="not-a-token")
    assert await worker.synthesize(room.id, "Bonjour", "fr") is None


@pytest.mark.anyio
async def test_a_load_overtaken_by_a_change_is_not_cached(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_load(room_id):
        started.set()
        await release.wait()
        return {"voice": "old"}

    monkeypatch.setattr(worker, "_load_config", slow_load)
    loading = asyncio.create_task(worker._load_config_cached(1))
    await started.wait()
    worker.invalidate_config(1)
    release.set()
    await loading
    assert 1 not in worker._config_cache


def _fake_api(monkeypatch, refuses) -> list[str]:
    """ElevenLabs that answers 422 when ``refuses(key, model)``; returns the models asked for."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model_id"]
        asked.append(model)
        if refuses(request.headers["xi-api-key"], model):
            return httpx.Response(422, json={})
        return httpx.Response(200, content=b"\x00\x01")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(elevenlabs, "get_http_client", lambda: client)
    return asked


async def _speak(provider: ElevenLabsTTSProvider) -> None:
    async def text():
        yield "hello"

    async def on_audio(chunk: bytes):
        pass

    await provider.synthesize_stream(text_chunks=text(), language_code="en", voice="", on_audio=on_audio)


@pytest.mark.anyio
async def test_one_keys_refused_model_does_not_affect_another_key(monkeypatch):
    asked = _fake_api(monkeypatch, lambda key, model: key == "a" and model == "eleven_v4_turbo")
    await _speak(ElevenLabsTTSProvider(api_key="a"))
    asked.clear()
    await _speak(ElevenLabsTTSProvider(api_key="b"))
    assert asked == ["eleven_v4_turbo"]


@pytest.mark.anyio
async def test_a_phrase_every_model_refuses_does_not_drop_the_fast_model(monkeypatch):
    refusing = True
    asked = _fake_api(monkeypatch, lambda key, model: refusing)
    provider = ElevenLabsTTSProvider(api_key="a")
    await _speak(provider)
    refusing = False
    asked.clear()
    await _speak(provider)
    assert asked == ["eleven_v4_turbo"]
