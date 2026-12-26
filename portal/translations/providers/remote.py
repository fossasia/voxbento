"""The built-in models behind a separate translator service (#1205).

``RemoteTranslationEngine`` sends each ``translate_batch`` call to ``portal.translations.service``,
which runs ``LocalProvider`` outside the portal process. Texts and glossary terms are never logged,
and never part of an error message.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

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
from portal.translations.providers.local import CT2_INTER_THREADS, LocalProvider
from portal.translations.vocabulary import VocabularyEntryInput

#: Longer than the worker's own limit for a local model (60 s), so that one ends the wait first. A
#: service that never answers holds its scheduler slot for this long at most.
REQUEST_TIMEOUT = httpx.Timeout(120.0, connect=5.0)


class TranslateRequest(BaseModel):
    # A validation error would otherwise quote the transcript or glossary value it rejects.
    model_config = ConfigDict(hide_input_in_errors=True)

    model: str
    source: Language
    targets: list[Language]
    texts: list[str]
    persona: str | None = None
    style: str | None = None
    #: Glossary entries by target language code, best match first.
    vocabulary: dict[str, list[VocabularyEntryInput]] = {}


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
            texts=list(texts),
            persona=context.persona,
            style=context.style,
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


def local_engine() -> TranslationEngine:
    """The engine for the built-in models: the translator service when one is set, else this process."""
    return RemoteTranslationEngine() if settings.translator_base_url else LocalProvider()
