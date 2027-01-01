from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import Concatenate, ParamSpec, TypeVar
from weakref import WeakValueDictionary

from sqlalchemy import String, cast, select, update
from sqlalchemy.exc import SQLAlchemyError

from portal import youtube_captions
from portal.booth_identity import parse_booth_id
from portal.config import settings
from portal.database import get_session
from portal.models import DBBooth, Event, Room
from portal.tasks import track_task
from portal.transcription.stable_prefix import StablePrefixBuffer, recognition_units
from portal.transcription.timing import (
    SegmentCounter,
    SegmentTiming,
    new_segment_counter,
    segment_counter,
    segment_timing,
    timing_metadata,
)
from portal.transcription.vocabulary import CaptionSpelling, SpeechVocabulary
from portal.translations.rolling_context import MAX_CONTEXT_CHARS, MAX_LOOKAHEAD_CHARS, SourceWindow, source_window

logger = logging.getLogger(__name__)

# Scripts written without spaces between words: Thai, Lao, Myanmar, Khmer, CJK punctuation, kana and CJK.
_UNSPACED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
# Sentence ends: ".?!", the danda "।" and double danda "॥" of Hindi, Bengali and other Indic scripts,
# and the Arabic question mark "؟" and Urdu full stop "۔".
_SENTENCE_END = ".?!\u0964\u0965\u061f\u06d4"
_SENTENCE = re.compile(rf"([^{_SENTENCE_END}]*[{_SENTENCE_END}]+)(?:\s+|$)")
_floor_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_booth_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
P = ParamSpec("P")
R = TypeVar("R")


def caption_handler(
    method: Callable[Concatenate[CaptionAggregator, P], Awaitable[R]],
) -> Callable[Concatenate[CaptionAggregator, P], Awaitable[R | None]]:
    """Let shutdown join handlers, including those still waiting for a caption lock."""

    @wraps(method)
    async def handle(self: CaptionAggregator, *args: P.args, **kwargs: P.kwargs) -> R | None:
        if self._closed:
            return
        task = asyncio.current_task()
        self._handlers[task] = self._handlers.get(task, 0) + 1
        try:
            return await method(self, *args, **kwargs)
        finally:
            self._handlers[task] -= 1
            if not self._handlers[task]:
                del self._handlers[task]

    return handle


def floor_caption_lock(room_id: int) -> asyncio.Lock:
    """Serialize floor allocation and publication without retaining idle room locks."""
    lock = _floor_locks.get(room_id)
    if lock is None:
        lock = asyncio.Lock()
        _floor_locks[room_id] = lock
    return lock


def booth_caption_lock(booth_id: str) -> asyncio.Lock:
    """Serialize a booth's allocation and publication across aggregators that overlap during a handover."""
    lock = _booth_locks.get(booth_id)
    if lock is None:
        lock = asyncio.Lock()
        _booth_locks[booth_id] = lock
    return lock


@dataclass
class CaptionState:
    booth_id: str
    current_utterance: str = ""
    utterance_start_time: float = 0.0
    buffered_since: float | None = None
    current_word_count: int = 0
    segment_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass(frozen=True)
class CaptionAllocation:
    seq: int | None
    timing: SegmentTiming | None = None
    counter: SegmentCounter | None = None


class RunningTranscript:
    """Feeds the aggregator from a provider whose interim text is the whole segment so far.

    NVIDIA Riva and ElevenLabs send the full text of the current segment on every interim
    result, then the full segment again when it ends. Passing that straight to
    ``handle_partial`` and ``handle_final`` publishes a long segment many times: once the size or
    time limit is reached, every later interim is finalized again. Only the words not yet
    published go to the aggregator here. The lock keeps results in order across its awaits, as
    NVIDIA hands them over from its recognition thread. Use one per provider connection.
    """

    def __init__(self, aggregator: CaptionAggregator, booth_id: str) -> None:
        self.aggregator = aggregator
        self.booth_id = booth_id
        self.published: list[str] = []
        self.lock = asyncio.Lock()

    def _unpublished(self, words: list[str]) -> list[str]:
        new = words[len(self.published) :]
        if not self.published or len(words) < len(self.published):
            return new
        # Without spaces the cut can fall inside one token, so what grew onto it is new text.
        sent, now = self.published[-1], words[len(self.published) - 1]
        if len(now) > len(sent) and now.startswith(sent) and _UNSPACED.search(now):
            grown = now[len(sent) :]
            # Punctuation alone, like the "。" a final adds, would be a caption of its own.
            if not all(unicodedata.category(char).startswith("P") for char in grown):
                return [grown, *new]
        return new

    async def interim(self, transcript: str) -> None:
        async with self.lock:
            if self.aggregator.streaming:
                await self.aggregator.handle_partial(self.booth_id, transcript)
                return
            words = transcript.split()
            new = self._unpublished(words)
            if new and await self.aggregator.handle_partial(self.booth_id, " ".join(new)):
                self.published = words

    async def final(self, transcript: str) -> None:
        async with self.lock:
            if self.aggregator.streaming:
                if transcript:
                    await self.aggregator.handle_final(self.booth_id, transcript)
                else:
                    await self.aggregator.handle_clear(self.booth_id, confirmed_only=True)
                return
            words = transcript.split()
            new = self._unpublished(words)
            cut, self.published = bool(self.published), []
            if new:
                await self.aggregator.handle_final(self.booth_id, " ".join(new))
                return
            if cut and words:
                # Interim words can be revised: after a cut the final decides what follows it,
                # so words it dropped are not published from the pending partial.
                self.aggregator.states.pop(self.booth_id, None)
            await self.aggregator.handle_clear(self.booth_id)


class CaptionAggregator:
    def __init__(self, broadcast_callback, room_id: int | None = None, vocabulary: SpeechVocabulary | None = None):
        self.spelling = CaptionSpelling(vocabulary)
        logger.info(f"CaptionAggregator initialized with room_id={room_id}")
        self.broadcast_callback = broadcast_callback
        self.room_id = room_id
        self.states: dict[str, CaptionState] = {}
        self._seq_counter = 0
        self._hypotheses: dict[str, StablePrefixBuffer] = {}
        self._stream_locks: dict[str, asyncio.Lock] = {}
        self._stream_timers: dict[str, asyncio.Task] = {}
        self._source_history: dict[str, str] = {}
        self._closed = False
        self._handlers: dict[asyncio.Task, int] = {}
        self._deadline_tasks: set[asyncio.Task] = set()
        self._close_task: asyncio.Task | None = None

    @property
    def streaming(self) -> bool:
        return self.room_id is not None and settings.streaming_interpretation_enabled and not self._closed

    def _stream_lock(self, booth_id: str) -> asyncio.Lock:
        return self._stream_locks.setdefault(booth_id, asyncio.Lock())

    def _cancel_timer(self, booth_id: str) -> None:
        task = self._stream_timers.pop(booth_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def close(self) -> None:
        """Stop and join caption handlers; providers drain authoritative finals first."""
        if self._close_task is None:
            self._closed = True
            tasks = (set(self._handlers) | self._deadline_tasks) - {asyncio.current_task()}
            self._stream_timers.clear()
            for task in tasks:
                task.cancel()

            async def finish() -> None:
                await asyncio.gather(*tasks, return_exceptions=True)
                self._hypotheses.clear()

            self._close_task = asyncio.create_task(finish())
        await asyncio.shield(self._close_task)

    def _schedule_deadline(self, booth_id: str) -> None:
        if self._closed:
            return
        state = self._get_state(booth_id)
        hypothesis = self._hypotheses.get(booth_id)
        if not state.current_utterance and not (hypothesis and hypothesis.available):
            self._cancel_timer(booth_id)
            return
        if booth_id in self._stream_timers:
            return
        starts = [
            start
            for start in (state.buffered_since, hypothesis.pending_since if hypothesis else None)
            if start is not None
        ]
        deadline = min(starts, default=time.monotonic()) + settings.streaming_caption_max_seconds

        async def flush() -> None:
            try:
                await asyncio.sleep(max(0.0, deadline - time.monotonic()))
                async with self._stream_lock(booth_id):
                    if self._closed:
                        return
                    await self._commit_hypothesis(booth_id, force=True)
                    await self._emit_stream_buffer(booth_id, force=True)
                    await self._preview_hypothesis(booth_id)
            finally:
                if self._stream_timers.get(booth_id) is asyncio.current_task():
                    self._stream_timers.pop(booth_id, None)

        task = asyncio.create_task(flush(), name=f"caption-deadline-{booth_id}")
        self._stream_timers[booth_id] = task
        self._deadline_tasks.add(task)
        task.add_done_callback(self._deadline_tasks.discard)
        track_task(task)

    async def _preview_hypothesis(self, booth_id: str) -> None:
        state = self._get_state(booth_id)
        hypothesis = self._hypotheses.get(booth_id)
        pending = hypothesis.remaining if hypothesis else ""
        preview = " ".join(part for part in (state.current_utterance, pending) if part)
        if preview:
            await self.broadcast_callback(
                booth_id,
                {
                    "type": "caption",
                    "status": "partial",
                    "text": preview,
                    "segment_id": state.segment_id,
                    **await self.partial_timing(booth_id),
                },
            )

    async def _commit_hypothesis(self, booth_id: str, *, force: bool = False) -> None:
        hypothesis = self._hypotheses.get(booth_id)
        if hypothesis is None:
            return
        while commit := hypothesis.pop(force=force):
            state = self._get_state(booth_id)
            if state.buffered_since is None:
                state.buffered_since = time.monotonic()
            state.current_utterance = " ".join(part for part in (state.current_utterance, commit.text) if part)
            await self._emit_stream_buffer(booth_id, force=True, lookahead=commit.lookahead)

    async def _handle_hypothesis(self, booth_id: str, text: str) -> None:
        async with self._stream_lock(booth_id):
            if self._closed:
                return
            state = self._get_state(booth_id)
            if not state.utterance_start_time:
                state.utterance_start_time = time.time()
            hypothesis = self._hypotheses.setdefault(
                booth_id,
                StablePrefixBuffer(
                    holdback=settings.streaming_caption_holdback_words,
                    minimum=min(settings.streaming_caption_min_words, settings.streaming_caption_max_words),
                    maximum=settings.streaming_caption_max_words,
                ),
            )
            revisions = hypothesis.revisions
            hypothesis.observe(text, time.monotonic())
            if hypothesis.revisions != revisions:
                logger.info(
                    "[%s] Recognition revised an already committed source prefix; keeping speech monotonic.", booth_id
                )
            await self._commit_hypothesis(booth_id)
            await self._preview_hypothesis(booth_id)
            self._schedule_deadline(booth_id)

    async def _emit_stream_buffer(self, booth_id: str, *, force: bool, lookahead: str = "") -> None:
        state = self._get_state(booth_id)
        while state.current_utterance and not self._closed:
            text = state.current_utterance
            boundary = re.search(r"[。！？]|[.!?,，;；:：](?:\s+|$)", text)
            words = list(recognition_units(text))
            end = boundary.end() if boundary else None
            if len(words) >= settings.streaming_caption_max_words:
                maximum = settings.streaming_caption_max_words
                word_end = words[maximum - 1].end()
                if end is None or (len(words) > maximum and end > words[maximum].start()):
                    end = word_end
            if force or (
                state.buffered_since is not None
                and time.monotonic() - state.buffered_since >= settings.streaming_caption_max_seconds
            ):
                end = end if end is not None else len(text)
            if end is None:
                state.current_word_count = len(words)
                return
            remainder = text[end:].strip()
            context_tail = " ".join(part for part in (remainder, lookahead) if part)
            buffered_since = state.buffered_since
            await self._commit_final(booth_id, text[:end], lookahead=context_tail)
            if self.states.get(booth_id) is not state:
                return
            state.current_utterance = remainder
            state.utterance_start_time = time.time() if remainder else 0.0
            state.buffered_since = buffered_since if remainder else None

    def _get_state(self, booth_id: str) -> CaptionState:
        if booth_id not in self.states:
            self.states[booth_id] = CaptionState(booth_id=booth_id)
        return self.states[booth_id]

    @caption_handler
    async def handle_partial(self, booth_id: str, text: str, *, finalize_on_limit: bool = True) -> bool:
        """Broadcast live partial text, finalizing utterances that exceed the size/time limits.

        Returns True when the limits made ``text`` final.
        """
        if self._closed or not text.strip():
            return False
        if self.streaming:
            await self._handle_hypothesis(booth_id, text)
            return False

        state = self._get_state(booth_id)

        if not state.current_utterance:
            state.utterance_start_time = time.time()

        state.current_utterance = text
        state.current_word_count = len(text.split())

        # Check forced finalization rules (15s or 50 words)
        if finalize_on_limit and (state.current_word_count >= 50 or (time.time() - state.utterance_start_time) >= 15.0):
            logger.info(f"[{booth_id}] Forced utterance finalization triggered (words: {state.current_word_count})")
            await self.handle_final(booth_id, text)
            return True

        await self.broadcast_callback(
            booth_id,
            {
                "type": "caption",
                "status": "partial",
                "text": self.spelling.correct(state.current_utterance),
                "segment_id": state.segment_id,
                **await self.partial_timing(booth_id),
            },
        )
        return False

    async def partial_timing(self, booth_id: str) -> dict:
        """Return program presentation metadata when available, without blocking live text on DB errors."""
        if self.room_id is None or not booth_id.endswith("-floor"):
            return {}
        try:
            async with get_session() as session:
                room = await session.get(Room, self.room_id)
                if room and room.floor_source == "program_ingest":
                    now = int(time.time() * 1000)
                    return {
                        "source_received_at_ms": now,
                        "server_sent_at_ms": now,
                        "sync_offset_ms": room.program_sync_offset_ms,
                        "timestamp_basis": "stt_receive_wall_clock",
                    }
        except SQLAlchemyError:
            logger.debug("[%s] Partial-caption timing unavailable during database failure.", booth_id, exc_info=True)
        return {}

    @caption_handler
    async def handle_interim(self, booth_id: str, text: str):
        """Show words still being recognised after the ones already settled, without keeping them.

        Used by streaming providers that settle audio in chunks (Deepgram): the next interim
        result replaces this one, and only settled chunks reach ``handle_chunk``.
        """
        if self._closed or not text.strip():
            return
        if self.streaming:
            await self._handle_hypothesis(booth_id, text)
            return
        state = self._get_state(booth_id)
        preview = f"{state.current_utterance} {text.strip()}".strip()
        await self.broadcast_callback(
            booth_id,
            {
                "type": "caption",
                "status": "partial",
                "text": self.spelling.correct(preview),
                "segment_id": state.segment_id,
                **await self.partial_timing(booth_id),
            },
        )

    @caption_handler
    async def handle_chunk(self, booth_id: str, text: str):
        """Used by Local Whisper and Deepgram. Appends finalized chunks and splits on punctuation."""
        if self._closed or not text.strip():
            return
        if self.streaming:
            async with self._stream_lock(booth_id):
                if self._closed:
                    return
                self._cancel_timer(booth_id)
                hypothesis = self._hypotheses.pop(booth_id, None)
                tail = hypothesis.finish(text) if hypothesis else text.strip()
                state = self._get_state(booth_id)
                if tail:
                    if state.buffered_since is None:
                        state.buffered_since = time.monotonic()
                    if not state.utterance_start_time:
                        state.utterance_start_time = time.time()
                    state.current_utterance = " ".join(part for part in (state.current_utterance, tail) if part)
                    await self._emit_stream_buffer(booth_id, force=False)
                await self._preview_hypothesis(booth_id)
                self._schedule_deadline(booth_id)
            return

        state = self._get_state(booth_id)

        if not state.current_utterance:
            state.utterance_start_time = time.time()

        if state.current_utterance:
            state.current_utterance += " " + text.strip()
        else:
            state.current_utterance = text.strip()

        has_finalized = False

        # Find ALL sentence boundaries in the current utterance
        matches = list(_SENTENCE.finditer(state.current_utterance))
        if matches:
            split_point = None
            for match in matches:
                candidate_text = state.current_utterance[: match.end()].strip()
                if len(candidate_text.split()) >= 5:
                    split_point = match.end()
                    break

            if split_point is not None:
                sentence = state.current_utterance[:split_point].strip()
                remainder = state.current_utterance[split_point:].strip()

                if sentence:
                    await self.handle_final(booth_id, sentence)
                    has_finalized = True

                state.current_utterance = remainder
                state.utterance_start_time = time.time()

        state.current_word_count = len(state.current_utterance.split()) if state.current_utterance else 0

        if state.current_utterance:
            if state.current_word_count >= 50 or (time.time() - state.utterance_start_time) >= 15.0:
                logger.info(f"[{booth_id}] Forced chunk finalization triggered (words: {state.current_word_count})")
                await self.handle_final(booth_id, state.current_utterance)
                return

            await self.broadcast_callback(
                booth_id,
                {
                    "type": "caption",
                    "status": "partial",
                    "text": self.spelling.correct(state.current_utterance),
                    "segment_id": state.segment_id,
                    **await self.partial_timing(booth_id),
                },
            )
        elif has_finalized:
            # Only send clear if we just finalized something and have nothing left,
            # ensuring the frontend's partial box is cleared out.
            await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})

    @caption_handler
    async def handle_final(self, booth_id: str, text: str):
        if self._closed:
            return
        if self.streaming:
            async with self._stream_lock(booth_id):
                if self._closed:
                    return
                self._cancel_timer(booth_id)
                hypothesis = self._hypotheses.pop(booth_id, None)
                tail = hypothesis.finish(text) if hypothesis else text.strip()
                state = self._get_state(booth_id)
                if tail:
                    state.current_utterance = " ".join(part for part in (state.current_utterance, tail) if part)
                await self._emit_stream_buffer(booth_id, force=True)
                await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})
            return
        await self._commit_final(booth_id, text)

    @caption_handler
    async def _commit_final(self, booth_id: str, text: str, *, lookahead: str = "") -> None:
        """Publish final room captions in allocation order across concurrent aggregators."""
        if self._closed:
            return
        if self.room_id is None:
            await self._finalize(booth_id, text, stream=None, lookahead=lookahead)
        elif booth_id.endswith("-floor"):
            async with floor_caption_lock(self.room_id):
                await self._finalize(booth_id, text, stream="floor", lookahead=lookahead)
        else:
            async with booth_caption_lock(booth_id):
                await self._finalize(booth_id, text, stream="booth", lookahead=lookahead)

    async def _finalize(self, booth_id: str, text: str, *, stream: str | None, lookahead: str = ""):
        """Finalize one utterance, dropping deleted floors/booths and degrading DB outages to text."""
        if self._closed:
            return
        state = self._get_state(booth_id)
        final_text = self.spelling.correct(text.strip() or state.current_utterance)

        if not final_text:
            return

        segment_id = state.segment_id
        if stream is None:
            # Room-less streams (the home-page demo) have no stored counter.
            self._seq_counter += 1
            allocation = CaptionAllocation(self._seq_counter)
        else:
            try:
                if stream == "floor":
                    allocation = await self._allocate_floor_sequence(state)
                else:
                    allocation = await self._allocate_booth_sequence(booth_id)
            except SQLAlchemyError:
                logger.warning(
                    "[%s] Caption sequence allocation failed; delivering original captions without translation or audio.",
                    booth_id,
                    exc_info=True,
                )
                allocation = CaptionAllocation(None)
            if allocation is None:
                self.states[booth_id] = CaptionState(booth_id=booth_id)
                return
        if self._closed:
            return
        timing_token = segment_timing.set(allocation.timing)
        counter_token = segment_counter.set(allocation.counter)
        window_token = source_window.set(
            SourceWindow(self._source_history.get(booth_id, ""), lookahead[:MAX_LOOKAHEAD_CHARS])
            if self.streaming
            else None
        )
        try:
            await self.publish_final(booth_id, final_text, segment_id, allocation.seq)
        finally:
            source_window.reset(window_token)
            segment_counter.reset(counter_token)
            segment_timing.reset(timing_token)
        if self.streaming:
            previous = self._source_history.get(booth_id, "")
            self._source_history[booth_id] = " ".join(part for part in (previous, final_text) if part)[
                -MAX_CONTEXT_CHARS:
            ]
        state.current_utterance = ""
        state.utterance_start_time = 0.0
        state.buffered_since = None
        state.current_word_count = 0
        state.segment_id = str(uuid.uuid4())

    async def _allocate_floor_sequence(self, state: CaptionState) -> CaptionAllocation | None:
        """Commit a room sequence, returning no allocation if the floor room was deleted."""
        async with get_session() as session:
            # Match the database's own representation on UPDATE. Restored SQLite timestamps
            # may differ from the format SQLAlchemy writes for the same Python datetime.
            stored_created_at = cast(Room.created_at, String)
            lookup = await session.execute(
                select(
                    Room.id,
                    Room.event_id,
                    Room.floor_source,
                    Room.program_sync_offset_ms,
                    Room.created_at,
                    stored_created_at.label("stored_created_at"),
                ).where(Room.id == self.room_id)
            )
            room = lookup.one_or_none()
            if room is None:
                return None
            updated = await session.execute(
                update(Room)
                .where(Room.id == room.id, Room.event_id == room.event_id, stored_created_at == room.stored_created_at)
                .values(floor_caption_seq=Room.floor_caption_seq + 1)
                .returning(Room.floor_caption_seq)
            )
            seq = updated.scalar_one_or_none()
            if seq is None:
                return None
            timing = None
            if room.floor_source == "program_ingest":
                timing = SegmentTiming(
                    int((state.utterance_start_time or time.time()) * 1000), room.program_sync_offset_ms
                )
        return CaptionAllocation(seq, timing, new_segment_counter("floor", room.id, room.created_at))

    async def _allocate_booth_sequence(self, booth_id: str) -> CaptionAllocation | None:
        """Commit the interpreter booth's next sequence, returning no allocation if the booth was deleted."""
        try:
            event_slug, room_id, language_code = parse_booth_id(booth_id)
        except ValueError:
            logger.warning("[%s] Final caption for an unrecognised booth ID was discarded.", booth_id)
            return None
        async with get_session() as session:
            stored_created_at = cast(DBBooth.created_at, String)
            lookup = await session.execute(
                select(DBBooth.id, DBBooth.event_id, DBBooth.created_at, stored_created_at.label("stored_created_at"))
                .join(Event)
                .where(Event.slug == event_slug, DBBooth.room_id == room_id, DBBooth.language_code == language_code)
            )
            booth = lookup.one_or_none()
            if booth is None:
                return None
            updated = await session.execute(
                update(DBBooth)
                .where(
                    DBBooth.id == booth.id,
                    stored_created_at == booth.stored_created_at,
                    DBBooth.event_id == booth.event_id,
                    DBBooth.room_id == room_id,
                    DBBooth.language_code == language_code,
                )
                .values(caption_seq=DBBooth.caption_seq + 1)
                .returning(DBBooth.caption_seq)
            )
            seq = updated.scalar_one_or_none()
            if seq is None:
                return None
        return CaptionAllocation(seq, counter=new_segment_counter("booth", booth.id, booth.created_at))

    async def publish_final(self, booth_id: str, final_text: str, segment_id: str, seq: int | None):
        """Broadcast UUID-identified text; only sequenced captions enter persistence/translation."""
        payload = {
            "type": "caption",
            "status": "final",
            "text": final_text,
            "segment_id": segment_id,
            **timing_metadata(),
        }
        if seq is not None:
            payload["seq"] = seq
        await self.broadcast_callback(booth_id, payload)

        if self.room_id is not None and booth_id.endswith("-floor"):
            # Non-blocking: queues the caption for the room's YouTube caption track, if one is set up.
            # YouTube numbers its own posts, so original text is offered even without a room sequence.
            timing = segment_timing.get()
            youtube_captions.offer(self.room_id, "floor", final_text, timing.source_received_at_ms if timing else None)

        if self.room_id is not None and seq is not None:
            from portal.database import save_transcript_segment

            async def _save_and_translate():
                """Persist a sequenced caption and pass its identity to asynchronous translation."""
                try:
                    db_segment_id = await save_transcript_segment(booth_id, final_text, self.room_id)
                    if db_segment_id is not None:
                        from portal.translations.worker import TranslationWorker

                        worker = TranslationWorker(self.broadcast_callback)
                        await worker.handle_translation(
                            self.room_id, db_segment_id, final_text, booth_id, segment_id, seq
                        )
                except Exception as e:
                    logger.error(f"[{booth_id}] _save_and_translate failed: {e}", exc_info=True)

            track_task(asyncio.create_task(_save_and_translate()))

    @caption_handler
    async def handle_clear(self, booth_id: str, *, broadcast_if_empty: bool = True, confirmed_only: bool = False):
        """Called when silence is explicitly detected or a turn ends."""
        if self._closed:
            return
        if self.streaming:
            async with self._stream_lock(booth_id):
                if self._closed:
                    return
                self._cancel_timer(booth_id)
                hypothesis = self._hypotheses.pop(booth_id, None)
                state = self._get_state(booth_id)
                tail = hypothesis.finish() if hypothesis and not confirmed_only else ""
                if tail:
                    state.current_utterance = " ".join(part for part in (state.current_utterance, tail) if part)
                had_text = bool(state.current_utterance)
                await self._emit_stream_buffer(booth_id, force=True)
                if not self._closed and (had_text or hypothesis or broadcast_if_empty):
                    await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})
            return
        state = self._get_state(booth_id)
        if state.current_utterance:
            # If we have a pending partial, finalize it instead of losing it.
            await self.handle_final(booth_id, state.current_utterance)
        elif broadcast_if_empty:
            await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})
