from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator

import httpx

from portal.globals import get_http_client
from portal.tts.constants import ELEVENLABS_DEFAULT_VOICE_ID
from portal.tts.providers.base import AudioCallback, TTSProvider

logger = logging.getLogger(__name__)

# Eleven v4 is served through the Text to Dialogue API; a single input with one voice is plain speech.
STREAM_URL = "https://api.elevenlabs.io/v1/text-to-dialogue/stream"
# The same 16-bit, 24 kHz mono PCM every other voice produces, so listeners need no change.
OUTPUT_FORMAT = "pcm_24000"
# Fastest first. v4 Turbo is documented for the dialogue WebSocket; when this endpoint refuses it,
# v4 (same voices, same 90+ languages including Thai) speaks instead.
MODELS = ("eleven_v4_turbo", "eleven_v4")
# Refused by the API: a validation error names the request, not a passing outage.
_REJECTED_STATUSES = {400, 422}
# Synthesis of one translated phrase; the translation worker sets its own, shorter deadline.
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=5.0)

_MAX_REFUSED_KEY_ENTRIES = 256
_DIGEST_KEY = secrets.token_bytes(32)
# Keyed by a short per-process HMAC-SHA256 digest of the API key, mapping to refused model IDs.
_refused_models: OrderedDict[str, set[str]] = OrderedDict()


def _key_digest(api_key: str) -> str:
    return hmac.new(_DIGEST_KEY, api_key.encode(), hashlib.sha256).hexdigest()[:16]


def _get_refused_models(key_digest: str) -> set[str]:
    models = _refused_models.get(key_digest)
    if models is not None:
        _refused_models.move_to_end(key_digest)
        return models
    return set()


def _mark_model_refused(key_digest: str, model: str) -> None:
    models = _refused_models.get(key_digest)
    if models is None:
        if len(_refused_models) >= _MAX_REFUSED_KEY_ENTRIES:
            _refused_models.popitem(last=False)
        models = set()
        _refused_models[key_digest] = models
    else:
        _refused_models.move_to_end(key_digest)
    models.add(model)


class ElevenLabsTTSProvider(TTSProvider):
    """ElevenLabs Eleven v4 over HTTP streaming: one request per translated phrase.

    The translation worker hands over a whole translated phrase, so it is sent in one request:
    the model hears the full sentence and its intonation, and audio streams back as it is made.
    """

    def __init__(self, api_key: str, voice_id: str = ELEVENLABS_DEFAULT_VOICE_ID):
        self.api_key = api_key
        self.voice_id = voice_id

    async def synthesize_stream(
        self,
        *,
        text_chunks: AsyncIterator[str],
        language_code: str,
        voice: str,
        on_audio: AudioCallback,
    ) -> None:
        text = "".join([chunk async for chunk in text_chunks]).strip()
        if not text:
            return
        language = language_code.split("-")[0].lower()
        key_digest = _key_digest(self.api_key)
        refused_for_key = _get_refused_models(key_digest)
        pending_refusal: str | None = None
        for model in MODELS:
            if model in refused_for_key and model != MODELS[-1]:
                continue
            succeeded, refused = await self._stream(model, text, language, on_audio)
            if succeeded:
                if pending_refusal is not None:
                    _mark_model_refused(key_digest, pending_refusal)
                return
            if refused:
                pending_refusal = model
            else:
                return

    async def _stream(self, model: str, text: str, language: str, on_audio: AudioCallback) -> tuple[bool, bool]:
        """Stream one phrase's audio. Returns ``(succeeded, refused)``.

        Raises ``httpx.HTTPError`` when the stream breaks after audio was sent.
        """
        body = {
            "inputs": [{"text": text, "voice_id": self.voice_id}],
            "model_id": model,
            "language_code": language,
        }
        leftover = b""
        emitted = False
        try:
            async with get_http_client().stream(
                "POST",
                STREAM_URL,
                params={"output_format": OUTPUT_FORMAT},
                headers={"xi-api-key": self.api_key},
                json=body,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status_code in _REJECTED_STATUSES:
                    detail = (await response.aread())[:300]
                    logger.warning(
                        "[TTS] ElevenLabs refused %s for lang %s (HTTP %s): %r",
                        model,
                        language,
                        response.status_code,
                        detail,
                    )
                    return False, True
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    # Keep whole 16-bit samples: a split sample would shift every later one into noise.
                    data = leftover + chunk
                    usable = len(data) - len(data) % 2
                    leftover = data[usable:]
                    if usable:
                        emitted = True
                        await on_audio(data[:usable])
                return True, False
        except httpx.HTTPStatusError as e:
            logger.error("[TTS] ElevenLabs error for lang %s: HTTP %s", language, e.response.status_code)
        except httpx.HTTPError as e:
            if emitted:
                # Part of the phrase is already out: report the failure so the caller drops the
                # partial audio, instead of playing half a sentence as if it were complete.
                raise
            logger.error("[TTS] ElevenLabs request failed for lang %s: %s", language, type(e).__name__)
        return False, False
