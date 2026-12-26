from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator

from sqlalchemy import event as sa_event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select

from portal import usage
from portal.crypto import decrypt_val
from portal.database import get_session
from portal.models import Event, Room, RoomTranslationLanguage
from portal.tts.providers import supertonic
from portal.tts.providers.base import TTSProviderEnum, get_tts_provider
from portal.webhooks.room_changes import ChangeTrackingSession

logger = logging.getLogger(__name__)

_config_cache: dict[int, tuple[float, dict | None]] = {}
# Every provider produces 16-bit mono PCM at 24 kHz (see portal.tts.providers.base).
PCM_BYTES_PER_SECOND = 24000 * 2
_CONFIG_TTL_SECONDS = 300.0


# Counts invalidations, so a load that one overtakes reads again instead of using what it read before.
_generation = 0
_STALE = "tts_stale_rooms"
# What _load_config reads: an edit to anything else keeps the cached settings.
_VOICE_FIELDS = {
    Event: ("encrypted_deepgram_api_key", "encrypted_elevenlabs_api_key", "deleted_at"),
    Room: ("event_id", "floor_tts_enabled", "floor_translation_enabled", "floor_tts_provider", "floor_tts_voice"),
    RoomTranslationLanguage: ("room_id", "language_code", "enabled", "tts_enabled"),
}


async def warm_up_local_voice() -> None:
    """Build the built-in Supertonic voice at startup when a room speaks with it (#1698).

    Otherwise the first segment after a restart builds it inside its speech timeout. Loading the model
    takes seconds, so that segment's speech times out. Skipped when the model is not on disk yet (the
    warm-up never starts a download) and when no room can speak with it (no model in memory for nothing).
    A failure only logs: the first segment then builds the engine as before.
    """
    engine = supertonic.SupertonicTTSProvider
    try:
        if engine.engine_loaded() or not await asyncio.to_thread(supertonic.model_downloaded):
            return
        async with get_session() as session:
            room_id = await session.scalar(
                select(Room.id)
                .join(Event, Event.id == Room.event_id)
                .where(
                    Event.deleted_at.is_(None),
                    Room.floor_translation_enabled.is_(True),
                    Room.floor_tts_enabled.is_(True),
                    Room.floor_tts_provider == TTSProviderEnum.SUPERTONIC.value,
                    # Languages set to AI text are never spoken (see _load_config).
                    Room.translation_languages.any(
                        RoomTranslationLanguage.enabled.is_(True) & RoomTranslationLanguage.tts_enabled.is_(True)
                    ),
                )
                .limit(1)
            )
        if room_id is None:
            return
        started = time.monotonic()
        await asyncio.to_thread(engine._get_engine)
        logger.info("[TTS] Supertonic engine warmed up in %.1fs", time.monotonic() - started)
    except Exception:
        logger.warning("[TTS] Supertonic warm-up failed; the first segment will load it", exc_info=True)


def invalidate_config(room_id: int | None = None) -> None:
    """Forget a room's cached voice settings, or every room's, so the next synthesis reads the saved ones."""
    global _generation
    _generation += 1
    if room_id is None:
        _config_cache.clear()
    else:
        _config_cache.pop(room_id, None)


@sa_event.listens_for(ChangeTrackingSession, "after_flush")
def _note_voice_changes(session: ChangeTrackingSession, _flush_context) -> None:
    for obj in (*session.new, *session.dirty, *session.deleted):
        fields = _VOICE_FIELDS.get(type(obj))
        if fields is None:
            continue
        if obj in session.dirty and not any(sa_inspect(obj).attrs[f].history.has_changes() for f in fields):
            continue
        if isinstance(obj, Event):
            room_id = None  # its keys and deletion affect all of its rooms
        else:
            room_id = obj.id if isinstance(obj, Room) else obj.room_id
        session.info.setdefault(_STALE, set()).add(room_id)


@sa_event.listens_for(ChangeTrackingSession, "after_commit")
def _forget_changed_rooms(session: ChangeTrackingSession) -> None:
    # After the commit, not before: an earlier reload would cache the old values again.
    # Releasing a savepoint also lands here, but other sessions cannot see the change yet.
    if session.in_nested_transaction():
        return
    for room_id in session.info.pop(_STALE, ()):
        invalidate_config(room_id)


@sa_event.listens_for(ChangeTrackingSession, "after_rollback")
def _drop_rolled_back_rooms(session: ChangeTrackingSession) -> None:
    # A rolled-back savepoint keeps the list: the outer transaction may still commit its own changes.
    if not session.in_nested_transaction():
        session.info.pop(_STALE, None)


async def _load_config_cached(room_id: int) -> dict | None:
    now = time.monotonic()
    entry = _config_cache.get(room_id)
    if entry is not None and entry[0] > now:
        return entry[1]
    generation = None
    while generation != _generation:
        generation = _generation
        cfg = await _load_config(room_id)
    _config_cache[room_id] = (now + _CONFIG_TTL_SECONDS, cfg)
    return cfg


async def _load_config(room_id: int) -> dict | None:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    async with get_session() as session:
        room = await session.scalar(
            select(Room).options(selectinload(Room.translation_languages)).where(Room.id == room_id)
        )
        if not room or not room.floor_tts_enabled or not room.floor_translation_enabled:
            return None

        event = await session.scalar(select(Event).where(Event.id == room.event_id, Event.deleted_at.is_(None)))
        if not event:
            return None

        tts_provider_name = room.floor_tts_provider or TTSProviderEnum.DEEPGRAM.value
        tts_voice = room.floor_tts_voice or ""

        try:
            dg_api_key = None
            if tts_provider_name == TTSProviderEnum.DEEPGRAM.value:
                dg_api_key = decrypt_val(event.encrypted_deepgram_api_key) if event.encrypted_deepgram_api_key else None
                if not dg_api_key:
                    logger.error("[TTS] Deepgram API key not found for Event %s", event.id)
                    return None

            el_api_key = None
            if tts_provider_name == TTSProviderEnum.ELEVENLABS.value:
                el_api_key = (
                    decrypt_val(event.encrypted_elevenlabs_api_key) if event.encrypted_elevenlabs_api_key else None
                )
                if not el_api_key:
                    logger.error("[TTS] ElevenLabs API key not found for Event %s", event.id)
                    return None
        except ValueError:
            logger.error("[TTS] API key for Event %s cannot be decrypted", event.id)
            return None

        try:
            tts_provider = get_tts_provider(
                tts_provider_name, deepgram_api_key=dg_api_key, elevenlabs_api_key=el_api_key
            )
        except Exception as e:
            logger.error(f"[TTS] Failed to initialise TTS provider '{tts_provider_name}': {e}")
            return None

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
    }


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
