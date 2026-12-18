from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator

from sqlalchemy import event as sa_event

from portal import usage
from portal.crypto import decrypt_val
from portal.database import get_session
from portal.models import Event, Room
from portal.tts.providers.base import TTSProviderEnum, get_tts_provider

logger = logging.getLogger(__name__)

_config_cache: dict[int, tuple[float, dict | None]] = {}
_room_events: dict[int, int] = {}
_cache_epoch = 0
# Every provider produces 16-bit mono PCM at 24 kHz (see portal.tts.providers.base).
PCM_BYTES_PER_SECOND = 24000 * 2
_CONFIG_TTL_SECONDS = 300.0
_ERROR_TTL_SECONDS = 30.0


def invalidate_config(room_id: int) -> None:
    """Forget a room's cached voice settings so the next synthesis reads the saved ones."""
    global _cache_epoch
    _cache_epoch += 1
    _config_cache.pop(room_id, None)
    _room_events.pop(room_id, None)


def invalidate_event_configs(event_id: int) -> None:
    """Forget cached voice settings for every room belonging to ``event_id``."""
    global _cache_epoch
    _cache_epoch += 1
    for rid in [rid for rid, eid in _room_events.items() if eid == event_id]:
        _config_cache.pop(rid, None)
        _room_events.pop(rid, None)


def schedule_room_invalidation(session, room_id: int) -> None:
    """Invalidate ``room_id``'s cached TTS config once ``session``'s transaction commits."""
    sa_event.listen(session.sync_session, "after_commit", lambda _sess: invalidate_config(room_id), once=True)


def schedule_event_invalidation(session, event_id: int) -> None:
    """Invalidate cached TTS configs for ``event_id`` once ``session``'s transaction commits."""
    sa_event.listen(
        session.sync_session, "after_commit", lambda _sess: invalidate_event_configs(event_id), once=True
    )


async def _load_config_cached(room_id: int) -> dict | None:
    now = time.monotonic()
    entry = _config_cache.get(room_id)
    if entry is not None and entry[0] > now:
        return entry[1]
    for _ in range(2):
        epoch = _cache_epoch
        cfg, ttl = await _load_config_with_ttl(room_id)
        if _cache_epoch == epoch:
            _config_cache[room_id] = (time.monotonic() + ttl, cfg)
            return cfg
    return cfg


async def _load_config(room_id: int) -> dict | None:
    cfg, _ = await _load_config_with_ttl(room_id)
    return cfg


async def _load_config_with_ttl(room_id: int) -> tuple[dict | None, float]:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    async with get_session() as session:
        room = await session.scalar(
            select(Room).options(selectinload(Room.translation_languages)).where(Room.id == room_id)
        )
        if not room:
            return None, _CONFIG_TTL_SECONDS
        _room_events[room.id] = room.event_id
        if not room.floor_tts_enabled or not room.floor_translation_enabled:
            return None, _CONFIG_TTL_SECONDS

        event = await session.scalar(
            select(Event).where(Event.id == room.event_id, Event.deleted_at.is_(None))
        )
        if not event:
            return None, _CONFIG_TTL_SECONDS

        tts_provider_name = room.floor_tts_provider or TTSProviderEnum.DEEPGRAM.value
        tts_voice = room.floor_tts_voice or ""

        dg_api_key = None
        if tts_provider_name == TTSProviderEnum.DEEPGRAM.value:
            try:
                dg_api_key = decrypt_val(event.encrypted_deepgram_api_key) if event.encrypted_deepgram_api_key else None
            except (ValueError, RuntimeError):
                logger.error(
                    "[TTS] Could not decrypt Deepgram API key for Event %s; re-save it on API keys", event.id
                )
                return None, _ERROR_TTL_SECONDS
            if not dg_api_key:
                logger.error("[TTS] Deepgram API key not found for Event %s", event.id)
                return None, _CONFIG_TTL_SECONDS

        el_api_key = None
        if tts_provider_name == TTSProviderEnum.ELEVENLABS.value:
            try:
                el_api_key = (
                    decrypt_val(event.encrypted_elevenlabs_api_key) if event.encrypted_elevenlabs_api_key else None
                )
            except (ValueError, RuntimeError):
                logger.error(
                    "[TTS] Could not decrypt ElevenLabs API key for Event %s; re-save it on API keys", event.id
                )
                return None, _ERROR_TTL_SECONDS
            if not el_api_key:
                logger.error("[TTS] ElevenLabs API key not found for Event %s", event.id)
                return None, _CONFIG_TTL_SECONDS

        try:
            tts_provider = get_tts_provider(
                tts_provider_name, deepgram_api_key=dg_api_key, elevenlabs_api_key=el_api_key
            )
        except (ValueError, RuntimeError, OSError) as e:
            logger.error("[TTS] Failed to initialise TTS provider '%s': %s", tts_provider_name, e)
            return None, _ERROR_TTL_SECONDS

        # Languages set to AI text are translated but never spoken.
        voice_languages = {
            lang.language_code for lang in room.translation_languages if lang.enabled and lang.tts_enabled
        }

    return {
        "tts_provider": tts_provider,
        "provider_name": tts_provider_name,
        "event_id": event.id,
        "voice": tts_voice,
        "voice_languages": voice_languages,
    }, _CONFIG_TTL_SECONDS


async def synthesize(room_id: int, text: str, language_code: str) -> bytes | None:
    """Atomic TTS synthesis for the Server-Side Sync pipeline."""
    cfg = await _load_config_cached(room_id)
    if not cfg or language_code not in cfg["voice_languages"]:
        return None

    tts_provider = cfg["tts_provider"]
    voice = cfg["voice"]

    chunks = []

    async def _on_audio(chunk: bytes) -> None:
        chunks.append(chunk)

    async def _text_iterator() -> AsyncIterator[str]:
        yield text

    try:
        await tts_provider.synthesize_stream(
            text_chunks=_text_iterator(), language_code=language_code, voice=voice, on_audio=_on_audio
        )
    finally:
        # Counted even when the stream fails part way: the provider already made that audio.
        usage.record(
            usage.SPEECH,
            sum(len(chunk) for chunk in chunks) / PCM_BYTES_PER_SECOND,
            event_id=cfg.get("event_id"),
            room_id=room_id,
            provider=cfg.get("provider_name", ""),
            model=tts_provider.voice_for(voice, language_code),
            language_code=language_code,
        )
    return b"".join(chunks)
