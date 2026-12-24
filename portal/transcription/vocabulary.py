"""Glossary terms that bias speech recognition (#1164).

The event glossary (``ai_vocabulary_entries``) is written for translation, but its source terms are
exactly the words a recogniser tends to mishear: product names, people's names and jargon. A term
spelled wrongly in the transcript can no longer be matched by the glossary downstream, so the error
reaches captions, translation and TTS. This module turns the glossary into a short list of source
terms that a transcription provider can use to bias recognition.

Workers use one scoped snapshot for prompt hints, provider keyterms and caption spelling.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate

from sqlalchemy import ColumnElement, case, false, select
from sqlalchemy.exc import SQLAlchemyError

from portal.database import get_event_by_slug, get_room_by_id, get_session
from portal.models import AIVocabularyEntry, DBBooth
from portal.translations.vocabulary import (
    HIGH_PRIORITY_THRESHOLD,
    clean_speech_term,
    fit_speech_terms,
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
    return prompt_terms(select_entries(entries, room_id, booth_id), max_chars)


def select_entries(
    entries: Iterable[AIVocabularyEntry], room_id: int | None, booth_id: int | None
) -> list[AIVocabularyEntry]:
    """Resolve scoped spellings before spending any provider's budget."""
    by_scope = sorted(
        entries,
        key=lambda entry: (vocabulary_scope_rank(entry, room_id, booth_id), entry.priority, entry.id),
        reverse=True,
    )
    winners: list[AIVocabularyEntry] = []
    seen: set[str] = set()
    for entry in by_scope:
        term = clean_speech_term(entry.source_term)
        key = term.casefold()
        if not term or key in seen:
            continue
        seen.add(key)
        winners.append(entry)
    winners.sort(
        key=lambda item: (
            item.priority >= HIGH_PRIORITY_THRESHOLD,
            vocabulary_scope_rank(item, room_id, booth_id),
            item.priority,
            item.id,
        ),
        reverse=True,
    )
    return winners


def prompt_terms(entries: Iterable[AIVocabularyEntry], max_chars: int = MAX_TERMS_CHARS) -> tuple[str, ...]:
    terms: list[str] = []
    used = 0
    for entry in entries:
        term = clean_term(entry.source_term)
        if not term or term in terms:
            continue
        cost = len(term) + (len(_SEPARATOR) if terms else 0)
        if used + cost > max_chars:
            continue
        terms.append(term)
        used += cost
    return tuple(terms)


@dataclass(frozen=True)
class SpeechVocabulary:
    terms: tuple[str, ...] = ()
    keyterms: tuple[str, ...] = ()
    spellings: tuple[str, ...] = ()
    sensitive: frozenset[str] = frozenset()


def speech_vocabulary(
    entries: Sequence[AIVocabularyEntry],
    room_id: int | None = None,
    booth_id: int | None = None,
    *,
    sensitive_terms: Sequence[str] = (),
) -> SpeechVocabulary:
    """Only allow case corrections for names with explicit capitals and no exact-case requirement."""
    # One caption feeds all target languages. A losing hint can still require exact case in translation.
    exact = {clean_speech_term(row.source_term).casefold() for row in entries if row.case_sensitive}
    exact.update(clean_speech_term(term).casefold() for term in sensitive_terms)
    winners = select_entries(entries, room_id, booth_id)
    names = (
        entry.source_term
        for entry in winners
        if clean_speech_term(entry.source_term).casefold() not in exact and any(c.isupper() for c in entry.source_term)
    )
    return SpeechVocabulary(
        sensitive=frozenset(exact - {""}),
        terms=prompt_terms(winners),
        keyterms=tuple(clean_speech_term(entry.source_term) for entry in winners),
        # Bound both the number and the size of alternatives compiled for live partial captions.
        spellings=tuple(fit_speech_terms(names, max_terms=100, budget=2000, cost=len)),
    )


def _word_char(char: str) -> bool:
    """Match Python's Unicode regex word characters without compiling a pattern per guard."""
    return char.isalnum() or char == "_"


class CaptionSpelling:
    """Restore whole source terms, longest first. Never guess at similar-sounding words."""

    def __init__(self, vocabulary: SpeechVocabulary | None):
        terms = vocabulary.spellings if vocabulary else ()
        self.sensitive = vocabulary.sensitive if vocabulary else frozenset()
        self.spellings = {term.casefold(): term for term in terms}
        alternatives = "|".join(map(re.escape, sorted(terms, key=len, reverse=True)))
        self.pattern = re.compile(r"(?<!\w)(?:" + alternatives + r")(?!\w)", re.IGNORECASE) if terms else None

    def correct(self, text: str) -> str:
        if not self.pattern:
            return text

        # Mark all occurrences, including overlapping phrases. Case folding may expand a character
        # (ß to ss), so use folded offsets for both the protected spans and the proposed edits.
        if self.sensitive:
            folded = text.casefold()
            offsets = list(accumulate((len(c.casefold()) for c in text), initial=0))
            protected = bytearray(len(folded))
            for term in self.sensitive:
                start = folded.find(term)
                while start >= 0:
                    end = start + len(term)
                    # Match the spelling pattern's boundaries: US protects "US Open", not "Bus Stop".
                    if (start == 0 or not _word_char(folded[start - 1])) and (
                        end == len(folded) or not _word_char(folded[end])
                    ):
                        protected[start:end] = b"\x01" * len(term)
                    start = folded.find(term, start + 1)

        def replace(match: re.Match[str]) -> str:
            if self.sensitive and any(protected[offsets[match.start()] : offsets[match.end()]]):
                return match[0]
            # Python's \w excludes combining marks, which can still belong to the same word.
            if any(
                unicodedata.category(text[i]).startswith("M")
                for i in (match.start() - 1, match.end())
                if 0 <= i < len(text)
            ):
                return match[0]
            return self.spellings.get(match[0].casefold(), match[0])

        return self.pattern.sub(replace, text)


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


async def _lookup_terms(event_slug: str, room_id: int, language_code: str) -> SpeechVocabulary:
    async with get_session() as session:
        event = await get_event_by_slug(session, event_slug)
        room = await get_room_by_id(session, room_id)
        if event is None or room is None or room.event_id != event.id or not room.floor_ai_vocabulary_enabled:
            return SpeechVocabulary()
        # The floor has no booth row, so it only sees the event-wide and room entries.
        booth_id = await session.scalar(
            select(DBBooth.id).where(DBBooth.room_id == room_id, DBBooth.language_code == language_code)
        )
        scope = (AIVocabularyEntry.event_id == event.id, vocabulary_scope_filter(room_id, booth_id))
        entries = await session.scalars(
            select(AIVocabularyEntry)
            .where(*scope)
            .order_by(*_scan_order(room_id, booth_id))
            .limit(MAX_ENTRIES_SCANNED + 1)
        )
        rows = entries.all()
        if len(rows) <= MAX_ENTRIES_SCANNED:
            return speech_vocabulary(rows, room_id, booth_id)

        # Lower-ranked translations may still depend on the original case. Bound this read too.
        guards = await session.scalars(
            select(AIVocabularyEntry.source_term)
            .where(*scope, AIVocabularyEntry.case_sensitive.is_(True))
            .distinct()
            .limit(MAX_ENTRIES_SCANNED + 1)
        )
        sensitive = guards.all()
        hints = rows[:MAX_ENTRIES_SCANNED]
        if len(sensitive) > MAX_ENTRIES_SCANNED:
            # Keep provider hints, but never rewrite captions with incomplete case information.
            return replace(speech_vocabulary(hints, room_id, booth_id), spellings=(), sensitive=frozenset())
        return speech_vocabulary(hints, room_id, booth_id, sensitive_terms=sensitive)


async def load_speech_vocabulary(event_slug: str, room_id: int | None, language_code: str) -> SpeechVocabulary:
    """The glossary's source terms for one transcription worker, or an empty snapshot.

    This also covers a room that has switched the glossary off and a lookup that failed or timed out.
    Cancellation is not swallowed: it is not an ``Exception``, so a stopping worker still stops.
    """
    if room_id is None:
        return SpeechVocabulary()
    try:
        async with asyncio.timeout(VOCABULARY_LOOKUP_TIMEOUT):
            return await _lookup_terms(event_slug, room_id, language_code)
    except (SQLAlchemyError, TimeoutError) as exc:
        logger.warning(
            "Glossary lookup for transcription failed for room %s (%s). Transcribing without glossary terms.",
            room_id,
            exc,
        )
        return SpeechVocabulary()
    except Exception:
        # The glossary is optional context: whatever goes wrong while reading it must not cost the worker its captions.
        logger.exception(
            "Unexpected error reading the glossary for room %s. Transcribing without glossary terms.", room_id
        )
        return SpeechVocabulary()


async def load_vocabulary_terms(event_slug: str, room_id: int | None, language_code: str) -> tuple[str, ...]:
    return (await load_speech_vocabulary(event_slug, room_id, language_code)).terms
