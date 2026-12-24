"""Pure caption segmentation: raw speech-to-text text in, caption events out.

``CaptionStream`` decides where one caption ends and the next begins. It does no I/O: it
never touches the database, WebSockets, translation, TTS or YouTube. ``CaptionAggregator``
feeds it text and turns the events it returns into those side effects, so a change to how
subtitles are split cannot break the translation pipeline, and the splitting rules can be
tested without a database or an event loop.
"""

from __future__ import annotations

import re
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

#: A sentence end is split off only once the caption holds at least this many words.
MIN_SENTENCE_WORDS = 5
#: A caption is finished without punctuation once it reaches this many words ...
MAX_CAPTION_WORDS = 50
#: ... or has been open this long.
MAX_CAPTION_SECONDS = 15.0

_SENTENCE_END = re.compile(r"([^.?!]*[.?!]+)(?:\s+|$)")


@dataclass(frozen=True)
class PartialCaption:
    """Words heard so far in the open caption; the next partial replaces it on screen."""

    text: str
    segment_id: str


@dataclass(frozen=True)
class FinalCaption:
    """A finished caption, ready for persistence, translation and TTS."""

    text: str
    segment_id: str
    #: Wall-clock time the caption opened, or 0.0 if it was finished with nothing pending.
    started_at: float


@dataclass(frozen=True)
class ClearCaption:
    """Nothing is pending: clear the partial-caption line."""


CaptionEvent = PartialCaption | FinalCaption | ClearCaption


def _new_segment_id() -> str:
    return str(uuid.uuid4())


class CaptionStream:
    """Caption state for one booth, advanced synchronously by each piece of incoming text.

    Every method returns the events the text produced, in order. State changes are applied
    before the events are returned, so text that arrives while a caller is still publishing
    an earlier event always lands in the right caption.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        new_segment_id: Callable[[], str] = _new_segment_id,
        min_sentence_words: int = MIN_SENTENCE_WORDS,
        max_words: int = MAX_CAPTION_WORDS,
        max_seconds: float = MAX_CAPTION_SECONDS,
    ) -> None:
        # Looked up on each call rather than bound once, so tests that patch time.time still apply.
        self._clock = clock or (lambda: time.time())
        self._new_segment_id = new_segment_id
        self.min_sentence_words = min_sentence_words
        self.max_words = max_words
        self.max_seconds = max_seconds
        self.current_utterance = ""
        self.utterance_start_time = 0.0
        self.segment_id = new_segment_id()
        #: Finished captions whose publication has not completed, oldest first. They are kept
        #: apart from the open caption, so later partials can never overwrite them, and each
        #: keeps its own text, segment ID and start time until it is delivered.
        self.pending_finals: deque[FinalCaption] = deque()
        #: How many captions this stream has finished, delivered or not.
        self.finished_count = 0

    @property
    def current_word_count(self) -> int:
        return len(self.current_utterance.split())

    def _start_if_empty(self) -> None:
        if not self.current_utterance:
            self.utterance_start_time = self._clock()

    def _is_over_limit(self) -> bool:
        return (
            self.current_word_count >= self.max_words or (self._clock() - self.utterance_start_time) >= self.max_seconds
        )

    def _partial(self, text: str | None = None) -> PartialCaption:
        return PartialCaption(self.current_utterance if text is None else text, self.segment_id)

    def reset(self) -> None:
        """Drop the open caption's words and open a new, empty caption.

        Finished captions still waiting in ``pending_finals`` are kept.
        """
        self.current_utterance = ""
        self.utterance_start_time = 0.0
        self.segment_id = self._new_segment_id()

    def discard(self) -> None:
        """Drop everything: the open caption and every finished caption not yet delivered."""
        self.reset()
        self.pending_finals.clear()

    def finish(self, text: str = "") -> FinalCaption | None:
        """Close the open caption with ``text``, or with the pending words if ``text`` is blank."""
        final_text = text.strip() or self.current_utterance.strip()
        if not final_text:
            return None
        event = FinalCaption(final_text, self.segment_id, self.utterance_start_time)
        self.finished_count += 1
        self.reset()
        return event

    def queue_final(self, event: FinalCaption) -> None:
        """Add a finished caption to the back of the delivery queue."""
        self.pending_finals.append(event)

    def next_final(self) -> FinalCaption | None:
        """Take the oldest finished caption still to be delivered, if any."""
        return self.pending_finals.popleft() if self.pending_finals else None

    def restore(self, event: FinalCaption) -> None:
        """Put back a finished caption whose delivery did not complete, so it is not lost.

        It returns to the front of the delivery queue unchanged, ahead of every later final,
        with its own text, segment ID and start time. The open caption is not touched, so new
        partials neither overwrite it nor merge with it.
        """
        self.pending_finals.appendleft(event)

    def partial(self, text: str, *, finalize_on_limit: bool = True) -> list[CaptionEvent]:
        """Replace the open caption with a provider's full running hypothesis.

        With ``finalize_on_limit`` False the caption stays open past the size and time limits,
        for providers that decide segment ends themselves.
        """
        if not text.strip():
            return []
        self._start_if_empty()
        self.current_utterance = text
        if finalize_on_limit and self._is_over_limit():
            final = self.finish(text)
            return [final] if final else []
        return [self._partial()]

    def interim(self, text: str) -> list[CaptionEvent]:
        """Preview words still being recognised after the settled ones, without keeping them."""
        if not text.strip():
            return []
        preview = f"{self.current_utterance} {text.strip()}".strip()
        return [self._partial(preview)]

    def chunk(self, text: str) -> list[CaptionEvent]:
        """Append settled words and finish a caption at the first sentence end long enough to stand alone."""
        if not text.strip():
            return []
        self._start_if_empty()
        self.current_utterance = f"{self.current_utterance} {text.strip()}".strip()

        events: list[CaptionEvent] = []
        split_point = self._sentence_split_point()
        if split_point is not None:
            sentence = self.current_utterance[:split_point].strip()
            remainder = self.current_utterance[split_point:].strip()
            final = self.finish(sentence)
            if final:
                events.append(final)
            # The remainder opens a new caption, so it does not inherit the finished sentence's age.
            # With no remainder the caption stays empty, so a later finish() reports no start time.
            self.current_utterance = remainder
            self.utterance_start_time = self._clock() if remainder else 0.0

        if self.current_utterance:
            if self._is_over_limit():
                final = self.finish()
                if final:
                    events.append(final)
                return events
            events.append(self._partial())
        elif events:
            # A sentence was finished and nothing is left: clear the partial line on screen.
            events.append(ClearCaption())
        return events

    def clear(self, *, emit_clear: bool = True) -> list[CaptionEvent]:
        """The speaker paused: finish any pending words rather than lose them.

        With nothing pending, returns a ``ClearCaption`` unless ``emit_clear`` is False.
        """
        final = self.finish()
        if final:
            return [final]
        return [ClearCaption()] if emit_clear else []

    def _sentence_split_point(self) -> int | None:
        for match in _SENTENCE_END.finditer(self.current_utterance):
            if len(self.current_utterance[: match.end()].split()) >= self.min_sentence_words:
                return match.end()
        return None
