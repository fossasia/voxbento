"""The built-in models behind a separate translator service (#1205).

``RemoteTranslationEngine`` sends each ``translate_batch`` call to ``portal.translations.service``,
which runs ``LocalProvider`` outside the portal process. Texts and glossary terms are never logged,
and never part of an error message.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import portal.globals as pg
from portal.config import settings
from portal.translations.engine import (
    EngineKind,
    Language,
    TranslationContext,
    TranslationEngine,
    TranslationEngineError,
    TranslationRows,
)
from portal.translations.prompts import MAX_PERSONA_CHARS, MAX_STYLE_CHARS
from portal.translations.providers.local import CT2_INTER_THREADS, LocalProvider
from portal.translations.vocabulary import VocabularyEntryInput

#: Longer than the worker's own limit for a local model (60 s), so that one ends the wait first. It
#: applies to each step (a free connection, sending, each read), not to the whole request, so a
#: service that never answers can hold its scheduler slot for longer than this.
REQUEST_TIMEOUT = httpx.Timeout(120.0, connect=5.0)

# Limits on one request. Apart from a very long text, each is above the most the worker or the live demo sends.
#: Both send one text per call.
MAX_TEXTS = 8
#: Nothing bounds a caption's length, so a longer one is cut to this before it is sent. The models
#: read only the first 1024 tokens (CTranslate2's default), which end well before this.
MAX_TEXT_CHARS = 20_000
#: A room has each language once, and ISO 639-1 has 184.
MAX_TARGETS = 200
#: Per language: the worker sends up to 80, the demo up to 122 (site, visitor and spoken names).
MAX_GLOSSARY_ENTRIES = 200
#: Any other value: model names, language names and glossary fields are at most 160 characters.
MAX_FIELD_CHARS = 1000


class TranslateRequest(BaseModel):
    # A validation error would otherwise quote the transcript or glossary value it rejects.
    # The length limit also covers the strings inside languages and glossary entries.
    model_config = ConfigDict(hide_input_in_errors=True, str_max_length=MAX_FIELD_CHARS)

    model: str
    source: Language
    targets: list[Language] = Field(max_length=MAX_TARGETS)
    texts: list[Annotated[str, Field(max_length=MAX_TEXT_CHARS)]] = Field(max_length=MAX_TEXTS)
    persona: str | None = Field(default=None, max_length=MAX_PERSONA_CHARS)
    style: str | None = Field(default=None, max_length=MAX_STYLE_CHARS)
    #: Glossary entries by target language code, best match first.
    vocabulary: dict[str, Annotated[list[VocabularyEntryInput], Field(max_length=MAX_GLOSSARY_ENTRIES)]] = Field(
        default={}, max_length=MAX_TARGETS
    )


class TranslateReply(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    rows: list[list[str | None]]


class RemoteTranslationEngine(TranslationEngine):
    """The built-in models, run by the translator service at ``settings.translator_base_url``."""

    kind = EngineKind.CT2_SEQ2SEQ
    #: The service runs the same models with the same threads as ``LocalProvider``.
    max_concurrency = CT2_INTER_THREADS

    async def translate_batch(
        self,
        source: Language,
        targets: Sequence[Language],
        texts: Sequence[str],
        context: TranslationContext,
        *,
        model: str,
        api_key: str | None = None,
    ) -> TranslationRows:
        request = TranslateRequest(
            model=model,
            source=source,
            targets=list(targets),
            texts=[text[:MAX_TEXT_CHARS] if len(text) > MAX_TEXT_CHARS else text for text in texts],
            # Rooms can save longer ones. Prompts cut them to the same length, and these models use neither.
            persona=context.persona and context.persona[:MAX_PERSONA_CHARS],
            style=context.style and context.style[:MAX_STYLE_CHARS],
            vocabulary={
                code: [
                    VocabularyEntryInput(
                        entry.source_term,
                        entry.target_language,
                        entry.target_term,
                        entry.description,
                        entry.case_sensitive,
                        entry.match_type,
                        entry.priority,
                    )
                    for entry in entries
                ]
                for code, entries in context.vocabulary.items()
            },
        )
        work = asyncio.ensure_future(request_translation(request))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # The service cannot stop a running model, so the call ends, and frees its scheduler
            # slot, only once the service has answered (as LocalProvider waits for its thread).
            await asyncio.wait([work])
            if not work.cancelled():
                work.exception()  # Read it, or asyncio reports a failed request as never retrieved.
            raise


async def request_translation(request: TranslateRequest) -> TranslationRows:
    try:
        response = await pg.get_http_client().post(
            f"{settings.translator_base_url}/translate",
            content=request.model_dump_json(),
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise TranslationEngineError(f"The translator service request failed: {exc!r}") from exc
    try:
        rows = TranslateReply.model_validate_json(response.content).rows
    except ValidationError:
        raise TranslationEngineError("The translator service sent an invalid reply") from None
    if len(rows) != len(request.texts) or any(len(row) != len(request.targets) for row in rows):
        raise TranslationEngineError("The translator service returned rows of the wrong shape")
    return rows


async def check_service() -> None:
    """Raise ``TranslationEngineError`` unless the translator service answers its health check."""
    try:
        response = await pg.get_http_client().get(f"{settings.translator_base_url}/healthz", timeout=5.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise TranslationEngineError(f"The translator service is not available: {exc!r}") from exc


def local_engine() -> TranslationEngine:
    """The engine for the built-in models: the translator service when one is set, else this process."""
    return RemoteTranslationEngine() if settings.translator_base_url else LocalProvider()
