from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from sqlalchemy import String, cast, select, update
from sqlalchemy.exc import SQLAlchemyError

from portal import youtube_captions
from portal.booth_identity import parse_booth_id
from portal.database import get_session
from portal.models import DBBooth, Event, Room
from portal.tasks import track_task
from portal.transcription.timing import (
    SegmentCounter,
    SegmentTiming,
    new_segment_counter,
    segment_counter,
    segment_timing,
    timing_metadata,
)
from portal.transcription.vocabulary import CaptionSpelling, SpeechVocabulary

logger = logging.getLogger(__name__)

# Scripts written without spaces between words: Thai, Lao, Myanmar, Khmer, CJK punctuation, kana and CJK.
_UNSPACED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
# Sentence ends: ".?!", the danda "।" and double danda "॥" of Hindi, Bengali and other Indic scripts,
# and the Arabic question mark "؟" and Urdu full stop "۔".
_SENTENCE_END = ".?!\u0964\u0965\u061f\u06d4"
_SENTENCE = re.compile(rf"([^{_SENTENCE_END}]*[{_SENTENCE_END}]+)(?:\s+|$)")
_floor_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_booth_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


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
            words = transcript.split()
            new = self._unpublished(words)
            if new and await self.aggregator.handle_partial(self.booth_id, " ".join(new)):
                self.published = words

    async def final(self, transcript: str) -> None:
        async with self.lock:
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

    def _get_state(self, booth_id: str) -> CaptionState:
        if booth_id not in self.states:
            self.states[booth_id] = CaptionState(booth_id=booth_id)
        return self.states[booth_id]

    async def handle_partial(self, booth_id: str, text: str, *, finalize_on_limit: bool = True) -> bool:
        """Broadcast live partial text, finalizing utterances that exceed the size/time limits.

        Returns True when the limits made ``text`` final.
        """
        if not text.strip():
            return False

        state = self._get_state(booth_id)

        if not state.current_utterance:
            state.utterance_start_time = time.time()

        state.current_utterance = text
        state.current_word_count = len(text.split())

        # Check forced finalization rules (15s or 50 words)
        if finalize_on_limit and (
            state.current_word_count >= 50 or (time.time() - state.utterance_start_time) >= 15.0
        ):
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

    async def handle_interim(self, booth_id: str, text: str):
        """Show words still being recognised after the ones already settled, without keeping them.

        Used by streaming providers that settle audio in chunks (Deepgram): the next interim
        result replaces this one, and only settled chunks reach ``handle_chunk``.
        """
        if not text.strip():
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

    async def handle_chunk(self, booth_id: str, text: str):
        """Used by Local Whisper and Deepgram. Appends finalized chunks and splits on punctuation."""
        if not text.strip():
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

    async def handle_final(self, booth_id: str, text: str):
        """Publish final room captions in allocation order across concurrent aggregators."""
        if self.room_id is None:
            await self._finalize(booth_id, text, stream=None)
        elif booth_id.endswith("-floor"):
            async with floor_caption_lock(self.room_id):
                await self._finalize(booth_id, text, stream="floor")
        else:
            async with booth_caption_lock(booth_id):
                await self._finalize(booth_id, text, stream="booth")

    async def _finalize(self, booth_id: str, text: str, *, stream: str | None):
        """Finalize one utterance, dropping deleted floors/booths and degrading DB outages to text."""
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
        timing_token = segment_timing.set(allocation.timing)
        counter_token = segment_counter.set(allocation.counter)
        try:
            await self.publish_final(booth_id, final_text, segment_id, allocation.seq)
        finally:
            segment_counter.reset(counter_token)
            segment_timing.reset(timing_token)
        state.current_utterance = ""
        state.utterance_start_time = 0.0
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
            from portal.translations.delivery import RESOLUTION_ORDER

            resolution_turn = RESOLUTION_ORDER.reserve(
                (self.room_id, booth_id, "resolution"), enabled=True, rejected=True
            )

            async def _save_and_translate():
                """Persist a sequenced caption and pass its identity to asynchronous translation."""
                try:
                    db_segment_id = await save_transcript_segment(booth_id, final_text, self.room_id)
                    if db_segment_id is not None:
                        from portal.translations.worker import TranslationWorker

                        worker = TranslationWorker(self.broadcast_callback)
                        await worker.handle_translation(
                            self.room_id,
                            db_segment_id,
                            final_text,
                            booth_id,
                            segment_id,
                            seq,
                            resolution_turn=resolution_turn,
                        )
                except Exception as e:
                    logger.error(f"[{booth_id}] _save_and_translate failed: {e}", exc_info=True)
                finally:
                    if resolution_turn is not None:
                        resolution_turn.close()

            task = asyncio.create_task(_save_and_translate())
            if resolution_turn is not None:
                # A task cancelled before it starts never reaches its own finally block.
                task.add_done_callback(lambda _: resolution_turn.close())
            track_task(task)

    async def handle_clear(self, booth_id: str, *, broadcast_if_empty: bool = True):
        """Called when silence is explicitly detected or a turn ends."""
        state = self._get_state(booth_id)
        if state.current_utterance:
            # If we have a pending partial, finalize it instead of losing it.
            await self.handle_final(booth_id, state.current_utterance)
        elif broadcast_if_empty:
            await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})
