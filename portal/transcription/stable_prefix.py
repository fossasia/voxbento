"""Monotonic commits from cumulative, revisable recognition hypotheses."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from difflib import SequenceMatcher

MAX_HYPOTHESIS_CHARS = 16384
MAX_HYPOTHESIS_UNITS = 4096


@dataclass(frozen=True, slots=True)
class RecognitionUnit:
    value: str
    begin: int
    stop: int

    def group(self) -> str:
        return self.value

    def start(self) -> int:
        return self.begin

    def end(self) -> int:
        return self.stop


def is_cjk(char: str) -> bool:
    return any(
        low <= char <= high
        for low, high in (
            ("\u3040", "\u30ff"),
            ("\u3400", "\u9fff"),
            ("\uf900", "\ufaff"),
        )
    )


def recognition_units(text: str) -> Iterator[RecognitionUnit]:
    """Keep Unicode combining marks attached to words, with unspaced CJK units.

    Python's word regex excludes combining marks, splitting Arabic vowelled words and
    Indic syllables into fragments. Such fragments must not become speech commits.
    """
    index = 0
    while index < len(text):
        if not text[index].isalnum():
            index += 1
            continue
        start = index
        cjk = is_cjk(text[index])
        index += 1
        while index < len(text):
            char = text[index]
            if unicodedata.category(char).startswith("M"):
                index += 1
            elif cjk or is_cjk(char):
                break
            elif char.isalnum() or (char in "'’-" and index + 1 < len(text) and text[index + 1].isalnum()):
                index += 1
            else:
                break
        yield RecognitionUnit(text[start:index], start, index)


@dataclass(frozen=True, slots=True)
class SourceCommit:
    text: str
    lookahead: str


def normalized_units(text: str) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", match.group()).casefold() for match in recognition_units(text))


def revised_boundary(before: tuple[str, ...], after: tuple[str, ...], committed: int) -> int:
    """Map a spoken boundary through recognition edits, leaving boundary insertions unspoken.

    Already spoken words cannot be retracted. Mapping the boundary through the
    previous complete hypothesis keeps its unspoken suffix available without
    retranslating the committed prefix after a correction, insertion or deletion.
    """
    if committed == 0:
        return 0
    if before[:committed] == after[:committed]:
        return committed
    for tag, start, end, new_start, new_end in SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if start >= committed:
            return new_start
        if start < committed <= end:
            if tag == "equal":
                return new_start + committed - start
            if tag == "replace":
                return new_start + min(committed - start, new_end - new_start)
            return new_start
    return len(after)


class StablePrefixBuffer:
    """Two successive hypotheses must agree before a prefix is eligible for speech.

    A configurable tail stays uncommitted for lookahead and incomplete last words.
    The final provider result reconciles that tail exactly once. A revision to a
    spoken prefix moves the boundary but never causes that prefix to be replayed.
    """

    def __init__(self, *, holdback: int = 2, minimum: int = 4, maximum: int = 12) -> None:
        self.holdback = holdback
        self.minimum = minimum
        self.maximum = maximum
        self.text = ""
        self.units: tuple[str, ...] = ()
        self.committed = 0
        self._spoken_hypothesis: tuple[str, ...] = ()
        self._spoken_boundary = 0
        self.stable_end = 0
        self.pending_since: float | None = None
        self.revisions = 0
        self.overflow = False

    @property
    def available(self) -> int:
        return max(0, self.stable_end - self.committed)

    @property
    def remaining(self) -> str:
        if self.overflow:
            return ""
        if self.committed == 0:
            return self.text
        matches = list(recognition_units(self.text))
        if self.committed >= len(matches):
            return ""
        return self.text[matches[self.committed].start() :].strip()

    def observe(self, text: str, now: float) -> None:
        text = unicodedata.normalize("NFC", text.strip())
        if len(text) > MAX_HYPOTHESIS_CHARS:
            # Stop speculation rather than retain an unbounded recognition turn.
            # finish() still reconciles the provider's full authoritative result.
            self.overflow = True
            self.stable_end = self.committed
            return
        units = normalized_units(text)
        if len(units) > MAX_HYPOTHESIS_UNITS:
            self.overflow = True
            self.stable_end = self.committed
            return
        boundary = revised_boundary(self._spoken_hypothesis, units, self._spoken_boundary)
        if self.units[: self.committed] != units[:boundary]:
            self.revisions += 1
        common = 0
        for previous, current in zip(self.units, units):
            if previous != current:
                break
            common += 1
        self.text = text
        self.units = units
        self.committed = boundary
        self.stable_end = max(boundary, min(common, max(0, len(units) - self.holdback)))
        if self.available and self.pending_since is None:
            self.pending_since = now
        elif not self.available:
            self.pending_since = None

    def pop(self, *, force: bool = False) -> SourceCommit | None:
        if self.overflow or not self.available or (not force and self.available < self.minimum):
            return None
        matches = list(recognition_units(self.text))
        end_word = self.committed + min(self.available, self.maximum)
        start = matches[self.committed].start() if self.committed else 0
        end = matches[end_word].start() if end_word < len(matches) else len(self.text)
        result = SourceCommit(self.text[start:end].strip(), self.text[end:].strip())
        self.committed = end_word
        # Keep the last spoken alignment through temporary recognition retractions.
        # Mapping only from the latest hypothesis can forget a spoken suffix.
        self._spoken_hypothesis = self.units
        self._spoken_boundary = end_word
        if not self.available:
            self.pending_since = None
        return result

    def finish(self, text: str | None = None) -> str:
        """Return the unspoken tail; the caller discards this buffer after finalization."""
        if text is None and self.overflow:
            return ""
        final = self.text if text is None else unicodedata.normalize("NFC", text.strip())
        matches = list(recognition_units(final))
        units = tuple(unicodedata.normalize("NFC", match.group()).casefold() for match in matches)
        boundary = revised_boundary(self._spoken_hypothesis, units, self._spoken_boundary)
        if boundary == 0:
            return final
        if boundary >= len(matches):
            return ""
        return final[matches[boundary].start() :].strip()
