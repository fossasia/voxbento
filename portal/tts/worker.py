from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator

from portal import usage
from portal.crypto import decrypt_val
from portal.database import get_session
from portal.models import Event, Room
from portal.tts.providers.base import AudioCallback, TTSProviderEnum, get_tts_provider

logger = logging.getLogger(__name__)

_config_cache: dict[int, tuple[float, dict | None]] = {}
# Every provider produces 16-bit mono PCM at 24 kHz (see portal.tts.providers.base).
PCM_BYTES_PER_SECOND = 24000 * 2
_CONFIG_TTL_SECONDS = 300.0


def invalidate_config(room_id: int) -> None:
    """Forget a room's cached voice settings so the next synthesis reads the saved ones."""
    _config_cache.pop(room_id, None)


async def _load_config_cached(room_id: int) -> dict | None:
    now = time.monotonic()
    entry = _config_cache.get(room_id)
    if entry is not None and entry[0] > now:
        return entry[1]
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

        event = await session.scalar(select(Event).where(Event.id == room.event_id))
        if not event:
            return None

        tts_provider_name = room.floor_tts_provider or TTSProviderEnum.DEEPGRAM.value
        tts_voice = room.floor_tts_voice or ""

        dg_api_key = None
        if tts_provider_name == TTSProviderEnum.DEEPGRAM.value:
            dg_api_key = decrypt_val(event.encrypted_deepgram_api_key) if event.encrypted_deepgram_api_key else None
            if not dg_api_key:
                logger.error("[TTS] Deepgram API key not found for Event %s", event.id)
                return None

        el_api_key = None
        if tts_provider_name == TTSProviderEnum.ELEVENLABS.value:
            el_api_key = decrypt_val(event.encrypted_elevenlabs_api_key) if event.encrypted_elevenlabs_api_key else None
            if not el_api_key:
                logger.error("[TTS] ElevenLabs API key not found for Event %s", event.id)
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


async def synthesize_stream(
    room_id: int, text_chunks: AsyncIterator[str], language_code: str, on_audio: AudioCallback
) -> bool:
    """Forward each provider PCM chunk immediately; False means speech isn't configured."""
    cfg = await _load_config_cached(room_id)
    if not cfg or language_code not in cfg["voice_languages"]:
        return False
    provider = cfg["tts_provider"]
    audio_bytes = 0

    async def counted_audio(chunk: bytes) -> None:
        nonlocal audio_bytes
        # The provider made these bytes even if downstream delivery fails or is cancelled.
        audio_bytes += len(chunk)
        await on_audio(chunk)

    try:
        await provider.synthesize_stream(
            text_chunks=text_chunks, language_code=language_code, voice=cfg["voice"], on_audio=counted_audio
        )
    finally:
        usage.record(
            usage.SPEECH,
            audio_bytes / PCM_BYTES_PER_SECOND,
            event_id=cfg.get("event_id"),
            room_id=room_id,
            provider=cfg.get("provider_name", ""),
            model=provider.voice_for(cfg["voice"], language_code),
            language_code=language_code,
        )
    return True
