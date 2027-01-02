from __future__ import annotations

import asyncio
import csv
import io
import itertools
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

import pycountry
from sqlalchemy import ColumnElement, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from portal.models import AIVocabularyEntry, DBBooth, Room
from portal.translations.prompts import MAX_DESCRIPTION_CHARS, MAX_TERM_CHARS

REQUIRED_COLUMNS = {"source_term", "target_language", "target_term"}
MAX_ROWS = 5000
SUPPORTED_MATCH_TYPES = {"exact", "phrase"}
HIGH_PRIORITY_THRESHOLD = 90
_RESOLVER_YIELD_EVERY = 500
_TRUE_VALUES = {"true", "yes", "1"}
_FALSE_VALUES = {"false", "no", "0", ""}
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


@dataclass(frozen=True)
class VocabularyEntryInput:
    source_term: str
    target_language: str
    target_term: str
    description: str | None = None
    case_sensitive: bool = False
    match_type: str = "phrase"
    priority: int = 0


def vocabulary_terms_overlap(
    left: VocabularyEntryInput | AIVocabularyEntry,
    right: VocabularyEntryInput | AIVocabularyEntry,
) -> bool:
    if left.case_sensitive and right.case_sensitive:
        return left.source_term == right.source_term
    return left.source_term.casefold() == right.source_term.casefold()


class VocabularyOverlapIndex:
    """Constant-time equivalent of vocabulary_terms_overlap over a growing set of entries."""

    def __init__(self, per_language: bool = True) -> None:
        self._per_language = per_language
        self._case_sensitive_terms: set[tuple[str, str]] = set()
        self._case_sensitive_folded: set[tuple[str, str]] = set()
        self._case_insensitive_folded: set[tuple[str, str]] = set()

    def _lang(self, entry: VocabularyEntryInput | AIVocabularyEntry) -> str:
        return entry.target_language if self._per_language else ""

    def conflicts(self, entry: VocabularyEntryInput | AIVocabularyEntry) -> bool:
        lang = self._lang(entry)
        exact = (lang, entry.source_term)
        folded = (lang, entry.source_term.casefold())
        if folded in self._case_insensitive_folded:
            return True
        if entry.case_sensitive:
            return exact in self._case_sensitive_terms
        return folded in self._case_sensitive_folded

    def add(self, entry: VocabularyEntryInput | AIVocabularyEntry) -> None:
        lang = self._lang(entry)
        folded = (lang, entry.source_term.casefold())
        if entry.case_sensitive:
            self._case_sensitive_terms.add((lang, entry.source_term))
            self._case_sensitive_folded.add(folded)
        else:
            self._case_insensitive_folded.add(folded)


class VocabularyRowError(ValueError):
    pass


class VocabularyScopeError(ValueError):
    pass


async def validate_vocabulary_scope(
    session: AsyncSession, event_id: int, room_id: int | None = None, booth_id: int | None = None
) -> None:
    from portal.models import DBBooth, Room

    if room_id is not None:
        room = await session.get(Room, room_id)
        if room is None or room.event_id != event_id:
            raise VocabularyScopeError("Room does not belong to this event.")
    if booth_id is not None:
        booth = await session.get(DBBooth, booth_id)
        if booth is None or booth.event_id != event_id or (room_id is not None and booth.room_id != room_id):
            raise VocabularyScopeError("Booth does not belong to this room/event.")


def _required_text(row: dict[str, str], key: str) -> str:
    value = (row.get(key) or "").strip()
    if not value:
        raise VocabularyRowError(f"{key} is required")
    return value


def _safe_csv_text(value: str, field: str) -> str:
    if value.lstrip().startswith(_CSV_FORMULA_PREFIXES):
        raise VocabularyRowError(f"{field} starts with a spreadsheet formula character")
    return value


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise VocabularyRowError("case_sensitive must be true, false, yes, no, 1, or 0")


def _bounded(value: str, field: str, limit: int) -> str:
    if len(value) > limit:
        raise VocabularyRowError(f"{field} is longer than {limit} characters")
    return value


def validate_vocabulary_entry(row: dict[str, str], row_number: int) -> VocabularyEntryInput:
    try:
        source_term = _bounded(
            _safe_csv_text(_required_text(row, "source_term"), "source_term"), "source_term", MAX_TERM_CHARS
        )
        target_language = _required_text(row, "target_language").lower()
        target_term = _bounded(
            _safe_csv_text(_required_text(row, "target_term"), "target_term"), "target_term", MAX_TERM_CHARS
        )
        description = (row.get("description") or row.get("notes") or "").strip() or None
        if description:
            description = _bounded(
                _safe_csv_text(description, "description"), "description", MAX_DESCRIPTION_CHARS
            )
        if target_language != "all" and pycountry.languages.get(alpha_2=target_language) is None:
            raise VocabularyRowError(f"unsupported target_language '{target_language}'")
        match_type = (row.get("match_type") or "phrase").strip().lower()
        if match_type not in SUPPORTED_MATCH_TYPES:
            raise VocabularyRowError(f"unsupported match_type '{match_type}'")
        try:
            priority = int((row.get("priority") or "0").strip())
        except ValueError as exc:
            raise VocabularyRowError("priority must be an integer") from exc
        return VocabularyEntryInput(
            source_term=source_term,
            target_language=target_language,
            target_term=target_term,
            description=description,
            case_sensitive=_parse_bool(row.get("case_sensitive") or ""),
            match_type=match_type,
            priority=priority,
        )
    except VocabularyRowError as exc:
        raise VocabularyRowError(f"Row {row_number}: {exc}") from exc


def parse_vocabulary_csv(file_content: str) -> tuple[list[VocabularyEntryInput], list[str]]:
    reader = csv.DictReader(io.StringIO(file_content.lstrip("\ufeff")))
    headers = set(reader.fieldnames or ())
    missing = sorted(REQUIRED_COLUMNS - headers)
    if missing:
        return [], [f"Missing required columns: {', '.join(missing)}"]

    entries: list[VocabularyEntryInput] = []
    warnings: list[str] = []
    seen = VocabularyOverlapIndex()
    for row_number, row in enumerate(reader, start=2):
        if len(entries) >= MAX_ROWS:
            warnings.append(f"Stopped after {MAX_ROWS} entries; the rest of the file was ignored.")
            break
        try:
            entry = validate_vocabulary_entry(row, row_number)
        except VocabularyRowError as exc:
            warnings.append(str(exc))
            continue
        if seen.conflicts(entry):
            warnings.append(
                f"Row {row_number}: duplicate term '{entry.source_term}' for target language '{entry.target_language}'"
            )
            continue
        seen.add(entry)
        entries.append(entry)
    return entries, warnings


@lru_cache(maxsize=32)
def _marks_in(text: str) -> str:
    """The combining marks in ``text``, escaped for use inside a regex character class."""
    return re.escape("".join(sorted({char for char in text if unicodedata.category(char).startswith("M")})))


def _term_matches(entry: AIVocabularyEntry, transcript_text: str, folded_text: str | None = None) -> bool:
    if entry.priority >= HIGH_PRIORITY_THRESHOLD:
        return True
    return _mentions(entry, transcript_text, folded_text)


def _mentions(entry: AIVocabularyEntry, transcript_text: str, folded_text: str | None = None) -> bool:
    """Whether the entry's source term occurs in the text, whatever its priority.

    ``folded_text`` is ``transcript_text.casefold()``, for callers that match many entries against a long text.
    """
    haystack = transcript_text
    if not entry.case_sensitive:
        haystack = folded_text if folded_text is not None else transcript_text.casefold()
    term = entry.source_term if entry.case_sensitive else entry.source_term.casefold()
    if entry.match_type == "exact":
        if term not in haystack:
            return False
        # Word boundaries, so "US" does not match inside "USB" or "status".
        # Case folding rather than re.IGNORECASE, to stay consistent with the
        # phrase branch and the overlap rules (so "Straße" matches "STRASSE").
        # \w alone leaves out the vowel signs that "कमी" and "কমা" are spelled with, so add the marks in the text.
        # One regex search, rather than checking each occurrence in Python, keeps long transcripts fast.
        edge = rf"[\w{_marks_in(haystack)}]"
        return re.search(rf"(?<!{edge}){re.escape(term)}(?!{edge})", haystack) is not None
    return term in haystack


# NLLB keeps "[1]" to "[15]" as single tokens and copies them through unchanged in about
# 95% of segments; "⟦1⟧" is not in its vocabulary and never survives. Matched loosely, so a
# mangled copy such as "[ 1]", "[01]", "［1］" or "【1】" is caught instead of shown to listeners.
TERM_PLACEHOLDER = re.compile(r"[\[［【]\s*\d+\s*[\]］】]")
_SPACED_PLACEHOLDER = re.compile(rf"(\s?)({TERM_PLACEHOLDER.pattern})(\s?)")
# Chinese and Japanese, which never put a space between two of their characters.
_CJK_SCRIPTS = ("CJK", "HIRAGANA", "KATAKANA")
# Scripts written without spaces between words, where a term can start or end anywhere.
_UNSPACED_SCRIPTS = (*_CJK_SCRIPTS, "THAI", "LAO", "KHMER", "MYANMAR")


@dataclass(frozen=True)
class ProtectedSegment:
    text: str
    target_terms: tuple[str, ...]
    # Placeholder numbers whose target term keeps the glossary's casing, even when it opens a sentence.
    exact_case: frozenset[int] = frozenset()


def _in_word(char: str) -> bool:
    # Combining marks (accents, Indic vowel signs) are part of the letter they follow.
    return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")


def _in_scripts(char: str, scripts: tuple[str, ...]) -> bool:
    return bool(char) and unicodedata.name(char, "").startswith(scripts)


def _cuts_word(edge: str, neighbour: str) -> bool:
    """Whether a match would cut a word apart between its ``edge`` character and the ``neighbour`` outside it."""
    return _in_word(neighbour) and not any(_in_scripts(char, _UNSPACED_SCRIPTS) for char in (edge, neighbour))


def has_term_boundaries(text: str, start: int, end: int) -> bool:
    """Check a nonempty span without splitting words or detaching a combining mark."""
    if start > 0 and _cuts_word(text[start], text[start - 1]):
        return False
    return end == len(text) or (
        not unicodedata.category(text[end]).startswith("M") and not _cuts_word(text[end - 1], text[end])
    )


def _has_whole_mention(entry: AIVocabularyEntry, text: str, folded_text: str, folded_edges: set[int] | None) -> bool:
    """Check for a span usable by term protection without collecting every occurrence."""
    haystack = text if entry.case_sensitive else folded_text
    term = entry.source_term if entry.case_sensitive else entry.source_term.casefold()
    if not term:
        return False
    start = haystack.find(term)
    while start >= 0:
        end = start + len(term)
        if has_term_boundaries(haystack, start, end) and (
            entry.case_sensitive or folded_edges is None or (start in folded_edges and end in folded_edges)
        ):
            return True
        start = haystack.find(term, end)
    return False


def _keeps_case(entry: VocabularyEntryInput | AIVocabularyEntry) -> bool:
    # "Keep as is" entries (npm -> npm) and case-sensitive ones are written exactly as the glossary says.
    return entry.case_sensitive or entry.target_term.casefold() == entry.source_term.casefold()


# Abbreviations that end in a full stop but rarely end a sentence: titles and "for example" forms.
# Words such as "etc." that often close a sentence are left out.
_ABBREVIATIONS = frozenset("dr mr mrs ms prof m mme mlle sr sra srta hr nr ex vs cf vgl bzw".split())


def _opens_sentence(before: str) -> bool:
    """Whether a placeholder that follows ``before`` starts a sentence of the translation."""
    # Opening quotes and marks such as "«" or "¿" are not words.
    words = [word for word in before.split() if any(char.isalnum() for char in word) or word[-1] in ".!?"]
    if not words:
        return True
    last = words[-1].rstrip("\"'»”’)")
    if last.endswith(("!", "?")):
        return True
    if not last.endswith("."):
        return False
    stem = last[:-1]
    # Dotted ("e.g.") and common title or "for example" abbreviations ("Dr.", "par ex.") do not end a sentence.
    if "." in stem or stem.casefold() in _ABBREVIATIONS:
        return False
    previous = words[-2] if len(words) > 1 else ""
    # The second part of a spaced abbreviation such as "z. B." or "p. ex.".
    if len(previous) == 2 and previous[0].isalpha() and previous[1] == "." and (stem.islower() or len(stem) == 1):
        return False
    if len(stem) == 1 and stem.isalpha():
        # An initial follows a capitalised name ("John F."); "plan B." ends its sentence.
        return not previous[:1].isupper()
    return True


def find_term_spans(entry: VocabularyEntryInput | AIVocabularyEntry, text: str) -> list[tuple[int, int]]:
    """Where ``entry`` occurs in ``text`` as whole words, folded as in ``_term_matches``.

    Phrase entries are matched inside words when picking glossary lines for a prompt, but
    replacing such a match would cut the surrounding word apart ("AI" in "said"). Chinese,
    Japanese and other scripts written without spaces have no word boundaries to keep.
    """
    term = entry.source_term if entry.case_sensitive else entry.source_term.casefold()
    if not term:
        return []
    pieces = [char if entry.case_sensitive else char.casefold() for char in text]
    folded = "".join(pieces)
    # Case folding can lengthen the text ("ß" -> "ss"), so map folded offsets back to the original ones.
    offsets = dict(zip(itertools.accumulate(map(len, pieces), initial=0), range(len(text) + 1)))
    spans = []
    for match in re.finditer(re.escape(term), folded):
        start, end = match.span()
        # A match that starts or ends inside a folded character cannot be cut out without taking letters
        # the term did not match; that occurrence is translated as usual.
        if start not in offsets or end not in offsets:
            continue
        if has_term_boundaries(folded, start, end):
            spans.append((offsets[start], offsets[end]))
    return spans


def protect_terms(text: str, entries: Iterable[VocabularyEntryInput | AIVocabularyEntry]) -> ProtectedSegment:
    """Replace glossary matches with numbered placeholders for a model that takes no instructions."""
    # Numbers already in brackets could not be told apart from the placeholders.
    if TERM_PLACEHOLDER.search(text):
        return ProtectedSegment(text, ())
    spans = sorted(
        (
            (start, end, rank, entry.target_term, _keeps_case(entry))
            for rank, entry in enumerate(entries)
            for start, end in find_term_spans(entry, text)
        ),
        # The longest match wins an overlap; ties go to the entry the resolver ranked first.
        key=lambda span: (span[0] - span[1], span[2], span[0]),
    )
    chosen: list[tuple[int, int, int, str, bool]] = []
    for span in spans:
        if all(span[1] <= other[0] or span[0] >= other[1] for other in chosen):
            chosen.append(span)
    chosen.sort()
    parts: list[str] = []
    cursor = 0
    for number, (start, end, _, _, _) in enumerate(chosen, 1):
        # A placeholder only touches a letter in text written without spaces. Spacing it there keeps NLLB
        # from gluing it to a word of the translation ("We met at[1]").
        before = " " if start > 0 and _in_word(text[start - 1]) else ""
        after = " " if end < len(text) and _in_word(text[end]) else ""
        parts += (text[cursor:start], f"{before}[{number}]{after}")
        cursor = end
    parts.append(text[cursor:])
    return ProtectedSegment(
        "".join(parts),
        tuple(span[3] for span in chosen),
        frozenset(number for number, span in enumerate(chosen, 1) if span[4]),
    )


def restore_terms(translated: str, segment: ProtectedSegment) -> str | None:
    """Swap placeholders for target terms, or return None unless each one came back intact, exactly once."""
    numbers = {f"[{number}]": number for number in range(1, len(segment.target_terms) + 1)}
    if sorted(TERM_PLACEHOLDER.findall(translated)) != sorted(numbers):
        return None

    def target_term(match: re.Match[str]) -> str:
        space_before, placeholder, space_after = match.groups()
        number = numbers[placeholder]
        term = segment.target_terms[number - 1]
        # A lowercase term that opens a sentence ("[1] ouvre…") takes a capital, unless the glossary fixes its
        # casing ("npm"); "iPhone" is not lowercase, so it always stays as written.
        if term.islower() and number not in segment.exact_case and _opens_sentence(translated[: match.start(2)]):
            term = term.capitalize()
        # NLLB can keep the spaces around a placeholder, which do not belong between two Chinese or Japanese
        # characters ("我们在 展台 见面"). Thai and the like do use spaces, between phrases.
        char_before = translated[match.start() - 1 : match.start()]
        char_after = translated[match.end() : match.end() + 1]
        if _in_scripts(term[:1], _CJK_SCRIPTS) and _in_scripts(char_before, _CJK_SCRIPTS):
            space_before = ""
        if _in_scripts(term[-1:], _CJK_SCRIPTS) and _in_scripts(char_after, _CJK_SCRIPTS):
            space_after = ""
        return space_before + term + space_after

    return _SPACED_PLACEHOLDER.sub(target_term, translated)


def vocabulary_scope_filter(room_id: int | None, booth_id: int | None) -> ColumnElement[bool]:
    """The event-wide, room and booth scopes that apply to one booth (or to the floor when booth_id is None)."""
    # Each scope is matched exactly: an entry pinned to one booth must not be
    # selected for its siblings just because they share a room.
    scope_filters = [
        (AIVocabularyEntry.room_id.is_(None) & AIVocabularyEntry.booth_id.is_(None)),
    ]
    if room_id is not None:
        scope_filters.append((AIVocabularyEntry.room_id == room_id) & AIVocabularyEntry.booth_id.is_(None))
    if booth_id is not None:
        booth_filter = AIVocabularyEntry.booth_id == booth_id
        if room_id is not None:
            # Guard against rows whose room and booth disagree.
            booth_filter = booth_filter & (
                AIVocabularyEntry.room_id.is_(None) | (AIVocabularyEntry.room_id == room_id)
            )
        scope_filters.append(booth_filter)
    return or_(*scope_filters)


def vocabulary_scope_rank(entry: AIVocabularyEntry, room_id: int | None, booth_id: int | None) -> int:
    """2 for a booth-pinned entry, 1 for a room entry, 0 for an event-wide one."""
    if booth_id is not None and entry.booth_id == booth_id:
        return 2
    if room_id is not None and entry.booth_id is None and entry.room_id == room_id:
        return 1
    return 0


def _scoped_entries_query(event_id: int, room_id: int | None, booth_id: int | None, target_language: str):
    """Entries of the event for ``target_language`` (or ``all``) that apply to this room and booth."""
    return select(AIVocabularyEntry).where(
        AIVocabularyEntry.event_id == event_id,
        AIVocabularyEntry.target_language.in_(("all", target_language)),
        vocabulary_scope_filter(room_id, booth_id),
    )


def _deduplicate_by_scope(
    candidates: list[AIVocabularyEntry], room_id: int | None, booth_id: int | None
) -> tuple[list[AIVocabularyEntry], Callable[[AIVocabularyEntry], int]]:
    """Keep one entry per source term: the narrowest scope, then the highest priority, wins."""

    def scope_rank(entry: AIVocabularyEntry) -> int:
        return vocabulary_scope_rank(entry, room_id, booth_id)

    # "all" and target-specific rows compete for the same source term; scope then
    # priority decides which translation wins, before any cap is applied.
    candidates.sort(key=lambda entry: (scope_rank(entry), entry.priority, entry.id), reverse=True)
    deduplicated: list[AIVocabularyEntry] = []
    seen = VocabularyOverlapIndex(per_language=False)
    for entry in candidates:
        if seen.conflicts(entry):
            continue
        seen.add(entry)
        deduplicated.append(entry)
    return deduplicated, scope_rank


async def booth_glossary_entries(
    session: AsyncSession,
    event_id: int,
    room_id: int | None,
    booth_id: int | None,
    target_language: str,
) -> list[AIVocabularyEntry]:
    """The whole glossary an interpreter of this booth works with, one entry per source term."""
    stream = await session.stream_scalars(_scoped_entries_query(event_id, room_id, booth_id, target_language))
    candidates: list[AIVocabularyEntry] = []
    async for entry in stream:
        candidates.append(entry)
        if len(candidates) % _RESOLVER_YIELD_EVERY == 0:
            await asyncio.sleep(0)
    deduplicated, _ = _deduplicate_by_scope(candidates, room_id, booth_id)
    # Read by people: highest priority first, then alphabetical.
    deduplicated.sort(key=lambda entry: (-entry.priority, entry.source_term.casefold(), entry.id))
    return deduplicated


async def resolve_vocabulary_entries(
    session: AsyncSession,
    event_id: int,
    room_id: int | None,
    booth_id: int | None,
    target_language: str,
    transcript_text: str,
    max_entries: int = 80,
) -> list[AIVocabularyEntry]:
    stream = await session.stream_scalars(_scoped_entries_query(event_id, room_id, booth_id, target_language))
    candidates: list[AIVocabularyEntry] = []
    folded_text = transcript_text.casefold()
    processed = 0
    async for entry in stream:
        if _term_matches(entry, transcript_text, folded_text):
            candidates.append(entry)
        processed += 1
        if processed % _RESOLVER_YIELD_EVERY == 0:
            await asyncio.sleep(0)

    deduplicated, scope_rank = _deduplicate_by_scope(candidates, room_id, booth_id)

    # High-priority entries take the first slots even if the segment doesn't mention them.
    deduplicated.sort(
        key=lambda entry: (
            entry.priority >= HIGH_PRIORITY_THRESHOLD,
            scope_rank(entry),
            entry.priority,
            entry.id,
        ),
        reverse=True,
    )
    selected = deduplicated[:max_entries]
    if not 0 < max_entries < len(deduplicated):
        return selected

    cutoff = selected[-1]
    cutoff_scope = scope_rank(cutoff)

    def tied(entry: AIVocabularyEntry) -> bool:
        return entry.priority == cutoff.priority and scope_rank(entry) == cutoff_scope

    if cutoff.priority < HIGH_PRIORITY_THRESHOLD or not tied(deduplicated[max_entries]):
        return selected

    # Only reorder the split tie. Whole matches can be protected locally and should
    # reach the LLM before long descriptions exhaust its separate character budget.
    while selected and tied(selected[-1]):
        selected.pop()
    slots = max_entries - len(selected)
    # As in find_term_spans, don't split a folded character (e.g. ß -> ss).
    folded_edges = None
    if len(folded_text) != len(transcript_text):
        folded_edges = set(itertools.accumulate((len(c.casefold()) for c in transcript_text), initial=0))

    prompt_only: list[AIVocabularyEntry] = []
    absent: list[AIVocabularyEntry] = []
    for index in range(len(selected), len(deduplicated)):
        entry = deduplicated[index]
        if not tied(entry):
            break
        if _has_whole_mention(entry, transcript_text, folded_text, folded_edges):
            selected.append(entry)
            if len(selected) == max_entries:
                return selected
        else:
            fallback = prompt_only if _mentions(entry, transcript_text, folded_text) else absent
            if len(fallback) < slots:
                fallback.append(entry)
        if (index + 1) % _RESOLVER_YIELD_EVERY == 0:
            await asyncio.sleep(0)
    return (selected + prompt_only + absent)[:max_entries]


async def mentioned_glossary_terms(
    session: AsyncSession,
    event_id: int,
    room_id: int,
    booth_id: int | None,
    transcript_text: str,
    target_language: str | None = None,
) -> list[str]:
    """Glossary terms for notes written from a transcript (meeting reports, #1080), the most important first.

    Only entries whose source term occurs in ``transcript_text`` (the spoken transcript) count.
    Without ``target_language`` the notes are written from that transcript, so its source terms
    are returned, from entries for any target language. With one, the notes are written from the
    translation into it, so the target terms of the entries for that language (or ``all``) are.
    Scopes as in ``resolve_vocabulary_entries``: event-wide, this room, and this booth only.
    """
    scope_filters = [
        AIVocabularyEntry.room_id.is_(None) & AIVocabularyEntry.booth_id.is_(None),
        (AIVocabularyEntry.room_id == room_id) & AIVocabularyEntry.booth_id.is_(None),
    ]
    if booth_id is not None:
        scope_filters.append(
            (AIVocabularyEntry.booth_id == booth_id)
            & (AIVocabularyEntry.room_id.is_(None) | (AIVocabularyEntry.room_id == room_id))
        )
    query = select(AIVocabularyEntry).where(AIVocabularyEntry.event_id == event_id, or_(*scope_filters))
    if target_language is not None:
        query = query.where(AIVocabularyEntry.target_language.in_(("all", target_language)))
    stream = await session.stream_scalars(
        query.order_by(
            case(
                (AIVocabularyEntry.booth_id.is_not(None), 2),
                (AIVocabularyEntry.room_id.is_not(None), 1),
                else_=0,
            ).desc(),
            AIVocabularyEntry.priority.desc(),
            AIVocabularyEntry.id,
        )
    )
    folded_text = transcript_text.casefold()
    terms: list[str] = []
    seen: set[str] = set()
    processed = 0
    async for entry in stream:
        processed += 1
        if processed % _RESOLVER_YIELD_EVERY == 0:
            await asyncio.sleep(0)
        source = entry.source_term.casefold()
        if source in seen or not _mentions(entry, transcript_text, folded_text):
            continue
        seen.add(source)
        terms.append(entry.source_term if target_language is None else entry.target_term)
    return terms


def _neutralize_csv_text(value: str) -> str:
    """Prefix a leading formula character so spreadsheets treat the cell as text."""
    if value.lstrip().startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


def serialize_vocabulary_csv(entries: list[AIVocabularyEntry]) -> str:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        ("source_term", "target_language", "target_term", "description", "case_sensitive", "match_type", "priority")
    )
    for entry in entries:
        writer.writerow(
            (
                _neutralize_csv_text(entry.source_term),
                entry.target_language,
                _neutralize_csv_text(entry.target_term),
                _neutralize_csv_text(entry.description or ""),
                str(entry.case_sensitive).lower(),
                entry.match_type,
                entry.priority,
            )
        )
    return output.getvalue()


# Deepgram allows 500 keyterm tokens per request; the estimate below is deliberately pessimistic,
# so a glossary near the limit still connects instead of being rejected.
MAX_KEYTERM_TOKENS = 450
MAX_KEYTERMS = 100


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")


def clean_speech_term(term: str) -> str:
    """One line of plain text with single spaces, as a recogniser expects a term."""
    return " ".join(_CONTROL_CHARS.sub(" ", term).split())


def estimated_keyterm_tokens(term: str) -> int:
    # Roughly three characters a token, rounded up; no tokenizer is shared with Deepgram.
    return max(1, -(-len(term) // 3))


def fit_speech_terms(
    source_terms: Iterable[str],
    *,
    max_terms: int = MAX_KEYTERMS,
    budget: int = MAX_KEYTERM_TOKENS,
    cost: Callable[[str], int] = estimated_keyterm_tokens,
) -> list[str]:
    """Each term once, cleaned, in the given order, while ``cost`` stays within ``budget``.

    A term that does not fit is skipped, so a shorter one after it can still take the room
    left. The defaults are Deepgram's limits.
    """
    keyterms: list[str] = []
    seen: set[str] = set()
    for source_term in source_terms:
        if len(keyterms) >= max_terms:
            break
        term = clean_speech_term(source_term)
        folded = term.casefold()
        if not term or folded in seen:
            continue
        term_cost = cost(term)
        if term_cost > budget:
            continue
        seen.add(folded)
        keyterms.append(term)
        budget -= term_cost
    return keyterms


async def speech_keyterms(
    session: AsyncSession,
    room_id: int,
    *,
    max_terms: int = MAX_KEYTERMS,
    budget: int = MAX_KEYTERM_TOKENS,
    cost: Callable[[str], int] = estimated_keyterm_tokens,
) -> list[str]:
    """The glossary's source terms for a room, to help speech recognition hear them.

    The source terms are what the floor speaker says, whatever language they are translated
    into, so every event-wide entry and every entry of this room or one of its booths counts.
    Each term is listed once, the most important first, until the provider's budget is used up
    (Deepgram's by default; see ``fit_speech_terms``). Empty when the room has switched its
    glossary off.
    """
    room = (
        await session.execute(select(Room.event_id, Room.floor_ai_vocabulary_enabled).where(Room.id == room_id))
    ).first()
    if room is None or not room.floor_ai_vocabulary_enabled:
        return []
    event_id = room.event_id
    source_terms = await session.scalars(
        select(AIVocabularyEntry.source_term)
        .where(
            AIVocabularyEntry.event_id == event_id,
            or_(
                AIVocabularyEntry.room_id == room_id,
                AIVocabularyEntry.room_id.is_(None) & AIVocabularyEntry.booth_id.is_(None),
                # A booth entry saved without its room still belongs to the room its booth is in.
                AIVocabularyEntry.room_id.is_(None)
                & AIVocabularyEntry.booth_id.in_(select(DBBooth.id).where(DBBooth.room_id == room_id)),
            ),
        )
        # Room entries before event-wide ones of the same priority; oldest first after that.
        .order_by(
            AIVocabularyEntry.priority.desc(),
            AIVocabularyEntry.room_id.is_(None),
            AIVocabularyEntry.id,
        )
    )
    return fit_speech_terms(source_terms, max_terms=max_terms, budget=budget, cost=cost)
