from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from portal import youtube_captions
from portal.booth_identity import parse_booth_id
from portal.database import get_session
from portal.models import DBBooth, Event, Room
from portal.tasks import track_task
from portal.transcription.timing import SegmentTiming, segment_timing, timing_metadata

logger = logging.getLogger(__name__)

# Scripts written without spaces between words: Thai, Lao, Myanmar, Khmer, CJK punctuation, kana and CJK.
_UNSPACED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
_floor_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_booth_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
CLEAR_CAPTION = {"type": "caption", "status": "clear", "text": ""}


@dataclass(eq=False)
class CaptionSource:
    """The transcription worker session a caption comes from, and the language it transcribes in (#1397)."""

    language: str | None
    # Set once a floor language switch has cleared this session's captions off listeners' screens.
    superseded: bool = False


# Set by the worker's session task. The aggregators are built inside each provider, so they read it
# from the task context, and so do helper tasks a provider leaves running after the session stops.
caption_source: ContextVar[CaptionSource | None] = ContextVar("caption_source", default=None)
_sources: WeakValueDictionary[str, CaptionSource] = WeakValueDictionary()


def new_caption_source(booth_id: str, language: str | None) -> CaptionSource:
    """Start the captions of a new worker session on the booth."""
    source = CaptionSource(language)
    _sources[booth_id] = source
    return source


def supersede_captions(booth_id: str) -> None:
    """Keep the booth's stopped worker session off listeners' screens: call before clearing them."""
    source = _sources.get(booth_id)
    if source is not None:
        source.superseded = True


async def retire_floor_captions(booth_id: str, room_id: int) -> None:
    """``supersede_captions`` for a room's floor, once a final already taking its number has been sent.

    A final that read "not superseded" and then waits for its number would otherwise use one that
    listeners never get, and their AI voice queue would wait for it.
    """
    async with floor_caption_lock(room_id):
        supersede_captions(booth_id)


def floor_caption_lock(room_id: int) -> asyncio.Lock:
    """Serialize floor allocation and publication without retaining idle room locks."""
    lock = _floor_locks.get(room_id)
    if lock is None:
        lock = asyncio.Lock()
        _floor_locks[room_id] = lock
    return lock


def language_tag() -> dict:
    """``source_language`` for a caption payload, when the worker's language is known."""
    source = caption_source.get()
    return {"source_language": source.language} if source and source.language else {}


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
    def __init__(self, broadcast_callback, room_id: int | None = None):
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
                "text": state.current_utterance,
                "segment_id": state.segment_id,
                **language_tag(),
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
            booth_id, {"type": "caption", "status": "partial", "text": preview,
                       "segment_id": state.segment_id, **language_tag(), **await self.partial_timing(booth_id)}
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

        import re

        has_finalized = False

        # Find ALL sentence boundaries in the current utterance
        matches = list(re.finditer(r"([^.?!]*[.?!]+)(?:\s+|$)", state.current_utterance))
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
                    "text": state.current_utterance,
                    "segment_id": state.segment_id,
                    **language_tag(),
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
        final_text = text.strip() or state.current_utterance

        if not final_text:
            return

        segment_id = state.segment_id
        source = caption_source.get()
        if source is not None and source.superseded:
            # Listeners never get this caption, so it takes no sequence: a number with nothing sent
            # for it would hold every listener's AI voice queue until it gave up waiting.
            allocation = (None, None)
        elif stream is None:
            # Room-less streams (the home-page demo) have no stored counter.
            self._seq_counter += 1
            allocation = (self._seq_counter, None)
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
                allocation = (None, None)
            if allocation is None:
                self.states[booth_id] = CaptionState(booth_id=booth_id)
                return
        seq, timing = allocation
        context_token = segment_timing.set(timing)

        try:
            await self.publish_final(booth_id, final_text, segment_id, seq)
        finally:
            segment_timing.reset(context_token)
        state.current_utterance = ""
        state.utterance_start_time = 0.0
        state.current_word_count = 0
        state.segment_id = str(uuid.uuid4())

    async def _allocate_floor_sequence(self, state: CaptionState) -> tuple[int, SegmentTiming | None] | None:
        """Commit a room sequence, returning no allocation if the floor room was deleted."""
        async with get_session() as session:
            room = await session.scalar(select(Room).where(Room.id == self.room_id))
            if room is None:
                return None
            seq = await session.scalar(
                update(Room)
                .where(Room.id == room.id)
                .values(floor_caption_seq=Room.floor_caption_seq + 1)
                .returning(Room.floor_caption_seq)
            )
            if seq is None:
                return None
            timing = None
            if room.floor_source == "program_ingest":
                timing = SegmentTiming(
                    int((state.utterance_start_time or time.time()) * 1000), room.program_sync_offset_ms
                )
        return seq, timing

    async def _allocate_booth_sequence(self, booth_id: str) -> tuple[int, None] | None:
        """Commit the interpreter booth's next sequence, returning no allocation if the booth was deleted."""
        try:
            event_slug, room_id, language_code = parse_booth_id(booth_id)
        except ValueError:
            logger.warning("[%s] Final caption for an unrecognised booth ID was discarded.", booth_id)
            return None
        async with get_session() as session:
            db_booth_id = await session.scalar(
                select(DBBooth.id)
                .join(Event)
                .where(Event.slug == event_slug, DBBooth.room_id == room_id, DBBooth.language_code == language_code)
            )
            if db_booth_id is None:
                return None
            seq = await session.scalar(
                update(DBBooth)
                .where(DBBooth.id == db_booth_id)
                .values(caption_seq=DBBooth.caption_seq + 1)
                .returning(DBBooth.caption_seq)
            )
            if seq is None:
                return None
        return seq, None

    async def publish_final(self, booth_id: str, final_text: str, segment_id: str, seq: int | None):
        """Broadcast UUID-identified text; only sequenced captions enter persistence/translation.

        A superseded session's final has no sequence and is only stored, in its own language, so the
        transcript keeps the speech. Its session drops the broadcast, and it is not translated or sent
        to YouTube.
        """
        source = caption_source.get()
        superseded = source is not None and source.superseded
        payload = {
            "type": "caption",
            "status": "final",
            "text": final_text,
            "segment_id": segment_id,
            **language_tag(),
            **timing_metadata(),
        }
        if seq is not None:
            payload["seq"] = seq
        await self.broadcast_callback(booth_id, payload)

        if self.room_id is not None and booth_id.endswith("-floor") and not superseded:
            # Non-blocking: queues the caption for the room's YouTube caption track, if one is set up.
            # YouTube numbers its own posts, so original text is offered even without a room sequence.
            timing = segment_timing.get()
            youtube_captions.offer(self.room_id, "floor", final_text, timing.source_received_at_ms if timing else None)

        if self.room_id is not None and (seq is not None or superseded):
            from portal.database import save_transcript_segment

            async def _save_and_translate():
                """Persist a sequenced caption and pass its identity to asynchronous translation."""
                try:
                    db_segment_id = await save_transcript_segment(
                        booth_id, final_text, self.room_id, source.language if source else None
                    )
                    if db_segment_id is not None and not superseded:
                        from portal.translations.worker import TranslationWorker

                        worker = TranslationWorker(self.broadcast_callback)
                        await worker.handle_translation(
                            self.room_id, db_segment_id, final_text, booth_id, segment_id, seq
                        )
                except Exception as e:
                    logger.error(f"[{booth_id}] _save_and_translate failed: {e}", exc_info=True)

            track_task(asyncio.create_task(_save_and_translate()))

    async def handle_clear(self, booth_id: str, *, broadcast_if_empty: bool = True):
        """Called when silence is explicitly detected or a turn ends."""
        state = self._get_state(booth_id)
        if state.current_utterance:
            # If we have a pending partial, finalize it instead of losing it.
            await self.handle_final(booth_id, state.current_utterance)
        elif broadcast_if_empty:
            await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})
