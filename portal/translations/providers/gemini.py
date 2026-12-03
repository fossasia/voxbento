from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any, Unpack

import httpx

from portal.globals import get_http_client
from portal.translations.engine import TranslationEngineError
from portal.translations.prompts import build_interpretation_messages
from portal.translations.providers.base import TranslationProvider, TranslationRequest
from portal.translations.stream_http import stream_text

logger = logging.getLogger(__name__)


class GeminiProvider(TranslationProvider):
    async def translate_stream(self, **kwargs: Unpack[TranslationRequest]) -> AsyncIterator[str]:
        if not kwargs["api_key"]:
            raise TranslationEngineError("Translation provider is not configured")
        messages = build_interpretation_messages(
            source_language_name=kwargs["source_lang_name"],
            target_language_name=kwargs["target_lang_name"],
            text=kwargs["text"],
            persona=kwargs.get("persona"),
            style=kwargs.get("style"),
            vocabulary_entries=kwargs.get("vocabulary_entries", ()),
            previous_source=kwargs.get("previous_source", ""),
            source_lookahead=kwargs.get("source_lookahead", ""),
        )
        async for text in stream_text(
            get_http_client(),
            f"https://generativelanguage.googleapis.com/v1beta/models/{kwargs['model']}:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": kwargs["api_key"]},
            payload={
                "systemInstruction": {"parts": [{"text": messages[0]["content"]}]},
                "contents": [{"parts": [{"text": messages[1]["content"]}]}],
            },
            protocol="gemini",
        ):
            yield text

    async def translate(
        self,
        provider_name: str,
        text: str,
        target_lang_name: str,
        target_lang_code: str,
        source_lang_name: str,
        model: str,
        api_key: str | None,
        persona: str | None = None,
        style: str | None = None,
        vocabulary_entries: Sequence[Any] = (),
        previous_source: str = "",
        source_lookahead: str = "",
    ) -> str | None:
        if not api_key:
            return None

        messages = build_interpretation_messages(
            source_language_name=source_lang_name,
            target_language_name=target_lang_name,
            text=text,
            persona=persona,
            style=style,
            vocabulary_entries=vocabulary_entries,
            previous_source=previous_source,
            source_lookahead=source_lookahead,
        )
        timeout = httpx.Timeout(10.0)

        import portal.globals as pg

        try:
            client = pg.get_http_client()
            res = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": api_key},
                json={
                    "systemInstruction": {"parts": [{"text": messages[0]["content"]}]},
                    "contents": [{"parts": [{"text": messages[1]["content"]}]}],
                },
                timeout=timeout,
            )
            res.raise_for_status()
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            logger.error(f"Gemini translation failed for {target_lang_name}: {e}")
            return None
