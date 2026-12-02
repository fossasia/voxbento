"""Glossary terms that bias speech recognition (#1164).

The event glossary (``ai_vocabulary_entries``) is written for translation, but its source terms are
exactly the words a recogniser tends to mishear: product names, people's names and jargon. A term
spelled wrongly in the transcript can no longer be matched by the glossary downstream, so the error
reaches captions, translation and TTS. This module turns the glossary into a short list of source
terms that a transcription provider can use to bias recognition.

The terms are looked up once when a transcription worker starts (never per audio chunk) and carried
to the provider in ``ProviderConfig.terms``. A failed lookup means "no terms", never a failed worker.

Deepgram has its own lookup, ``speech_keyterms`` in ``portal.translations.vocabulary``. The two stay
separate on purpose: that one reads every booth of the room and spends a token budget, this one reads
the scope of the worker's own booth and spends a character budget sized for Whisper's prompt window.
They share the text cleaning (``clean_speech_term``) and the scope helpers of the translation resolver.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from sqlalchemy import ColumnElement, case, false, select
from sqlalchemy.exc import SQLAlchemyError

from portal.database import get_event_by_slug, get_room_by_id, get_session
from portal.models import AIVocabularyEntry, DBBooth
from portal.translations.vocabulary import (
    HIGH_PRIORITY_THRESHOLD,
    clean_speech_term,
    vocabulary_scope_filter,
    vocabulary_scope_rank,
)

logger = logging.getLogger(__name__)

# A first bound on the joined terms; local Whisper then fits them to its token limit (``local._hotwords``).
MAX_TERMS_CHARS = 400
# Terms are optional context: a slow lookup must not delay the caption worker for long.
VOCABULARY_LOOKUP_TIMEOUT = 2.0
# A bound on how many glossary rows one lookup reads, most important first (same order as select_terms).
MAX_ENTRIES_SCANNED = 1000

_SEPARATOR = ", "


def clean_term(term: str) -> str:
    """One line of plain text: no control characters or newlines, no commas, single spaces.

    Cleans like ``clean_speech_term`` (the Deepgram keyterm rule) and also drops commas, because
    faster-whisper takes ``hotwords`` as one comma-joined string.
    """
    return clean_speech_term(term.replace(",", " "))


def select_terms(
    entries: Iterable[AIVocabularyEntry],
    room_id: int | None,
    booth_id: int | None,
    max_chars: int = MAX_TERMS_CHARS,
) -> tuple[str, ...]:
    """The source terms to bias recognition with, most important first, within ``max_chars`` once joined.

    Ordered like the translation glossary. A term that appears more than once (for example once per
    target language, or at several scopes) is kept once, whatever its case, and the entry that wins
    is the one the translation resolver would pick: booth over room over event-wide, then priority.
    The survivors are then ordered with high-priority entries first (they are documented as always
    included), then by scope and priority. A term too long for what is left of ``max_chars`` is
    skipped, not the end of the list, so shorter terms after it still fit.
    """
    by_scope = sorted(
        entries,
        key=lambda entry: (vocabulary_scope_rank(entry, room_id, booth_id), entry.priority, entry.id),
        reverse=True,
    )
    winners: list[tuple[str, AIVocabularyEntry]] = []
    seen: set[str] = set()
    for entry in by_scope:
        term = clean_term(entry.source_term)
        key = term.casefold()
        if not term or key in seen:
            continue
        seen.add(key)
        winners.append((term, entry))
    winners.sort(
        key=lambda item: (
            item[1].priority >= HIGH_PRIORITY_THRESHOLD,
            vocabulary_scope_rank(item[1], room_id, booth_id),
            item[1].priority,
            item[1].id,
        ),
        reverse=True,
    )
    terms: list[str] = []
    used = 0
    for term, _entry in winners:
        cost = len(term) + (len(_SEPARATOR) if terms else 0)
        if used + cost > max_chars:
            continue
        terms.append(term)
        used += cost
    return tuple(terms)


def _scan_order(room_id: int, booth_id: int | None) -> tuple[ColumnElement, ...]:
    """SQL ordering that mirrors how ``select_terms`` picks the winner of a repeated term.

    Booth entries come before room entries, and those before event-wide ones; priority and id break
    ties. That is the order in which ``select_terms`` de-duplicates, so a row the scan limit drops can
    never be the entry that should have overridden one that was kept. Ordering by high priority first
    would let a large number of high-priority event-wide entries push a booth or room override out of
    the scan. A high-priority event-wide entry is only dropped when the booth and room have more than
    ``MAX_ENTRIES_SCANNED`` entries of their own.
    """
    scope = case(
        (AIVocabularyEntry.booth_id == booth_id, 2) if booth_id is not None else (false(), 2),
        (AIVocabularyEntry.booth_id.is_(None) & (AIVocabularyEntry.room_id == room_id), 1),
        else_=0,
    )
    return (
        scope.desc(),
        AIVocabularyEntry.priority.desc(),
        AIVocabularyEntry.id.desc(),
    )


async def _lookup_terms(event_slug: str, room_id: int, language_code: str) -> tuple[str, ...]:
    async with get_session() as session:
        event = await get_event_by_slug(session, event_slug)
        room = await get_room_by_id(session, room_id)
        if event is None or room is None or room.event_id != event.id or not room.floor_ai_vocabulary_enabled:
            return ()
        # The floor has no booth row, so it only sees the event-wide and room entries.
        booth_id = await session.scalar(
            select(DBBooth.id).where(DBBooth.room_id == room_id, DBBooth.language_code == language_code)
        )
        entries = await session.scalars(
            select(AIVocabularyEntry)
            .where(AIVocabularyEntry.event_id == event.id, vocabulary_scope_filter(room_id, booth_id))
            .order_by(*_scan_order(room_id, booth_id))
            .limit(MAX_ENTRIES_SCANNED)
        )
        return select_terms(entries.all(), room_id, booth_id)


async def load_vocabulary_terms(event_slug: str, room_id: int | None, language_code: str) -> tuple[str, ...]:
    """The glossary's source terms for one transcription worker, or ``()`` when there are none.

    ``()`` also covers a room that has switched the glossary off and a lookup that failed or timed out.
    Cancellation is not swallowed: it is not an ``Exception``, so a stopping worker still stops.
    """
    if room_id is None:
        return ()
    try:
        async with asyncio.timeout(VOCABULARY_LOOKUP_TIMEOUT):
            return await _lookup_terms(event_slug, room_id, language_code)
    except (SQLAlchemyError, TimeoutError) as exc:
        logger.warning(
            "Glossary lookup for transcription failed for room %s (%s). Transcribing without glossary terms.",
            room_id,
            exc,
        )
        return ()
    except Exception:
        # The glossary is optional context: whatever goes wrong while reading it must not cost the worker its captions.
        logger.exception(
            "Unexpected error reading the glossary for room %s. Transcribing without glossary terms.", room_id
        )
        return ()
