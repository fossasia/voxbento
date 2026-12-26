"""The voice worker's cached room settings and ElevenLabs model choice (#1419)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from portal.crypto import encrypt_val
from portal.database import configure, create_event, create_room, dispose, get_session, init_db
from portal.models import Event, Room, RoomTranslationLanguage
from portal.tts import worker
from portal.tts.providers import elevenlabs
from portal.tts.providers.elevenlabs import ElevenLabsTTSProvider


@pytest.fixture(autouse=True)
def _no_remembered_refusals():
    elevenlabs._refused_by_key.clear()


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
async def test_an_unrelated_edit_keeps_the_cached_settings(room):
    cached = await worker._load_config_cached(room.id)
    await _change(Room, room.id, display_name="Side Hall")
    await _change(Event, room.event_id, display_name="VoiceCon 2")
    assert await worker._load_config_cached(room.id) is cached


@pytest.mark.anyio
async def test_a_language_change_is_used_at_once(room):
    async with get_session() as session:
        language = RoomTranslationLanguage(
            room_id=room.id, language_code="fr", language_name="French", enabled=True, tts_enabled=True
        )
        session.add(language)
    assert (await worker._load_config_cached(room.id))["voice_languages"] == {"fr"}
    await _change(RoomTranslationLanguage, language.id, tts_enabled=False)
    assert (await worker._load_config_cached(room.id))["voice_languages"] == set()


@pytest.mark.anyio
async def test_a_deleted_event_is_not_spoken(room):
    await worker._load_config_cached(room.id)
    await _change(Event, room.event_id, deleted_at=datetime.now(timezone.utc))
    assert await worker._load_config_cached(room.id) is None


@pytest.mark.anyio
async def test_an_unreadable_key_gives_no_voice(room):
    await _change(Event, room.event_id, encrypted_deepgram_api_key="not-a-token")
    assert await worker.synthesize(room.id, "Bonjour", "fr") is None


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


@pytest.mark.anyio
async def test_a_savepoint_does_not_use_up_the_invalidation(room):
    async with get_session() as session:
        async with session.begin_nested():
            (await session.get(Room, room.id)).floor_tts_enabled = False
        # Another request reloads before the outer commit, and still sees the old settings.
        worker._config_cache[room.id] = (float("inf"), {"voice": "old"})
    assert room.id not in worker._config_cache


@pytest.mark.anyio
async def test_a_rolled_back_change_leaves_nothing_to_invalidate(room):
    with pytest.raises(RuntimeError):
        async with get_session() as session:
            (await session.get(Room, room.id)).floor_tts_enabled = False
            await session.flush()
            raise RuntimeError
    assert not session.sync_session.info.get(worker._STALE)


@pytest.mark.anyio
async def test_a_rolled_back_savepoint_keeps_the_outer_change(room):
    async with get_session() as session:
        (await session.get(Room, room.id)).floor_tts_enabled = False
        await session.flush()
        savepoint = await session.begin_nested()
        await savepoint.rollback()
        worker._config_cache[room.id] = (float("inf"), {"voice": "old"})
    assert room.id not in worker._config_cache


@pytest.mark.anyio
async def test_a_load_overtaken_by_a_change_is_not_used(monkeypatch):
    answers = ["old", "new"]

    async def load(room_id):
        answer = answers.pop(0)
        if answer == "old":
            worker.invalidate_config(room_id)
        return {"voice": answer}

    monkeypatch.setattr(worker, "_load_config", load)
    assert await worker._load_config_cached(1) == {"voice": "new"}


@pytest.mark.anyio
async def test_a_failed_fallback_does_not_drop_the_fast_model(monkeypatch):
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["model_id"])
        return httpx.Response(422 if asked[-1] == "eleven_v4_turbo" else 503, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(elevenlabs, "get_http_client", lambda: client)
    provider = ElevenLabsTTSProvider(api_key="a")
    await _speak(provider)
    asked.clear()
    await _speak(provider)
    assert asked[0] == "eleven_v4_turbo"


@pytest.mark.anyio
async def test_a_refusal_is_remembered_when_the_settings_reload(monkeypatch):
    asked = _fake_api(monkeypatch, lambda key, model: model == "eleven_v4_turbo")
    await _speak(ElevenLabsTTSProvider(api_key="a"))
    asked.clear()
    await _speak(ElevenLabsTTSProvider(api_key="a"))
    assert asked == ["eleven_v4"]
