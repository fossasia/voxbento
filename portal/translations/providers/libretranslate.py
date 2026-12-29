"""LibreTranslate provider.

LibreTranslate is a self-hosted machine-translation server (https://libretranslate.com)
that speaks a small JSON API: ``POST /translate`` takes ``q``, ``source``, ``target``, and
returns ``{"translatedText": "..."}``. The operator sets the server URL (and, when the
instance requires it, the API key) in the environment, so an event owner never points
the server at a different address.

Like the built-in models, LibreTranslate takes no persona or style instructions.
Glossary matches are protected locally with numbered placeholders.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, NotRequired, TypedDict

import httpx

import portal.globals as pg
from portal.config import settings
from portal.translations.providers.base import TranslationProvider
from portal.translations.vocabulary import protect_terms, restore_terms

logger = logging.getLogger(__name__)


def libretranslate_endpoint() -> str | None:
    """The operator's ``/translate`` URL, or None when LibreTranslate isn't configured."""
    if not settings.libretranslate_enabled:
        return None
    return f"{settings.libretranslate_base_url}/translate"


def language_to_iso(language_name: str) -> str | None:
    """Best-effort ISO 639-1 code for a human-readable language name, or None.

    LibreTranslate takes ISO 639-1 (``en``, ``fr``, ``zh``). A caller that already has
    a two-letter code can pass that through here, as can a regional tag such as
    ``pt-BR`` or ``zh_Hans``: the primary subtag is used. Everything else is resolved
    with pycountry.
    """
    if not language_name:
        return None
    import pycountry

    lookup = language_name.strip()
    # Normalise regional/script tags (pt-BR, zh_Hans, en_US) to their primary subtag.
    primary = lookup.split("-", 1)[0].split("_", 1)[0]
    if len(primary) == 2 and primary.isalpha():
        return primary.lower()
    try:
        lang = pycountry.languages.lookup(primary)
    except LookupError:
        return None
    return getattr(lang, "alpha_2", None)


class _LibreTranslateRequest(TypedDict):
    q: str
    source: str
    target: str
    format: str
    api_key: NotRequired[str]


class LibreTranslateProvider(TranslationProvider):
    """Translate through a self-hosted LibreTranslate server."""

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
        source_lang_code: str = "",
    ) -> str | None:
        endpoint = libretranslate_endpoint()
        if not endpoint:
            logger.error("LibreTranslate translation is not configured")
            return None

        target = (target_lang_code or "").strip().lower()
        if not target:
            logger.error("LibreTranslate: missing target language code for %r", target_lang_name)
            return None
        # Prefer the caller's ISO code when it sends one; otherwise resolve the name. Unknown
        # sources use LibreTranslate's "auto" detection rather than silently claiming the text
        # is English; the server guesses and returns detectedLanguage.
        source = language_to_iso(source_lang_code) or language_to_iso(source_lang_name) or "auto"

        segment = protect_terms(text, vocabulary_entries)
        payload: _LibreTranslateRequest = {
            "q": segment.text,
            "source": source,
            "target": target,
            "format": "text",
        }
        if api_key:
            payload["api_key"] = api_key

        translated = await request_translation(endpoint, payload, target_lang_name)
        if translated is None or not segment.target_terms:
            return translated
        restored = restore_terms(translated, segment)
        if restored is not None:
            return restored

        # A missing, damaged or duplicated placeholder makes the whole response unsafe to display.
        payload["q"] = text
        return await request_translation(endpoint, payload, target_lang_name)


async def request_translation(endpoint: str, payload: _LibreTranslateRequest, target_lang_name: str) -> str | None:
    timeout = httpx.Timeout(10.0)
    try:
        client = pg.get_http_client()
        res = await client.post(endpoint, json=payload, timeout=timeout)
        res.raise_for_status()
        body = res.json()
    # httpx.HTTPError covers network failures, timeouts and raise_for_status; ValueError
    # covers a body that isn't JSON. Anything else is a bug and should surface.
    except (httpx.HTTPError, ValueError) as e:
        logger.error("Translation via LibreTranslate failed for %s: %r", target_lang_name, e)
        return None

    translated = body.get("translatedText") if isinstance(body, dict) else None
    if not isinstance(translated, str) or not translated.strip():
        logger.error("LibreTranslate returned no translatedText for %s", target_lang_name)
        return None
    return translated.strip()
