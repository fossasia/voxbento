from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from weakref import WeakValueDictionary

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from portal import youtube_captions
from portal.booth_identity import parse_booth_id
from portal.database import get_session
from portal.models import DBBooth, Event, Room
from portal.tasks import track_task
from portal.transcription.caption_stream import CaptionEvent, CaptionStream, FinalCaption, PartialCaption
from portal.transcription.timing import SegmentTiming, segment_timing, timing_metadata

logger = logging.getLogger(__name__)

# Scripts written without spaces between words: Thai, Lao, Myanmar, Khmer, CJK punctuation, kana and CJK.
_UNSPACED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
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
            if not new:
                return
            stream = self.aggregator._get_state(self.booth_id)
            finished_before = stream.finished_count
            try:
                await self.aggregator.handle_partial(self.booth_id, " ".join(new))
            finally:
                # A forced cut is recorded as soon as its final is queued, even if delivery then
                # fails: the queue retries it, so the provider's own final must not queue it again.
                if stream.finished_count != finished_before:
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
                # so words it dropped are not published from the pending partial. Finished
                # captions still waiting for delivery are kept.
                if (stream := self.aggregator.states.get(self.booth_id)) is not None:
                    stream.reset()
            await self.aggregator.handle_clear(self.booth_id)


class CaptionAggregator:
    """Run each booth's ``CaptionStream`` and carry out what its caption events require.

    ``CaptionStream`` decides where captions split; this class owns every side effect:
    WebSocket broadcast, caption sequence allocation, YouTube captions, persistence, and the
    hand-off to translation and TTS.
    """

    def __init__(self, broadcast_callback, room_id: int | None = None):
        logger.info("CaptionAggregator initialized with room_id=%s", room_id)
        self.broadcast_callback = broadcast_callback
        self.room_id = room_id
        self.states: dict[str, CaptionStream] = {}
        self._seq_counter = 0
        # One delivery at a time per booth, so queued finals always leave in order.
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        # Bumped on every batch of events, so a batch that waited can tell a newer one has run.
        self._batch_counters: dict[str, int] = {}
        # Sequence allocated to a final whose publication has not completed, by segment ID, so a
        # retry reuses it: listeners key finals by sequence and would otherwise show it twice.
        self._allocations: dict[str, tuple[int | None, SegmentTiming | None]] = {}

    def _get_state(self, booth_id: str) -> CaptionStream:
        if booth_id not in self.states:
            self.states[booth_id] = CaptionStream()
        return self.states[booth_id]

    async def _emit(self, booth_id: str, events: list[CaptionEvent]) -> None:
        """Carry out caption events in the order the stream produced them.

        Every final in the batch is queued before any is published, so a failure part-way
        through keeps all of them, in order. Finals left over from an earlier failure are
        delivered first, ahead of this batch.
        """
        stream = self._get_state(booth_id)
        batch = self._batch_counters[booth_id] = self._batch_counters.get(booth_id, 0) + 1
        has_finals = False
        for event in events:
            if isinstance(event, FinalCaption):
                stream.queue_final(event)
                has_finals = True
        delivered = await self._deliver_pending(booth_id)
        superseded = self._batch_counters[booth_id] != batch
        for event in events:
            if isinstance(event, FinalCaption):
                continue
            if has_finals or (delivered and superseded):
                # A final cleared the partial line on screen, and other handlers for this booth may
                # have moved the stream on meanwhile: show it as it is now, not this older snapshot.
                await self._broadcast_current(booth_id)
            elif superseded:
                # A newer batch ran while this one waited for queued finals; it shows newer text.
                continue
            elif isinstance(event, PartialCaption):
                await self._broadcast_partial(booth_id, event.text, event.segment_id)
            else:
                await self._broadcast_clear(booth_id)

    async def _broadcast_partial(self, booth_id: str, text: str, segment_id: str) -> None:
        await self.broadcast_callback(
            booth_id,
            {
                "type": "caption",
                "status": "partial",
                "text": text,
                "segment_id": segment_id,
                **await self.partial_timing(booth_id),
            },
        )

    async def _broadcast_clear(self, booth_id: str) -> None:
        await self.broadcast_callback(booth_id, {"type": "caption", "status": "clear", "text": ""})

    async def _broadcast_current(self, booth_id: str) -> None:
        """Show the booth's pending words as they are now, or clear the line if there are none."""
        stream = self._get_state(booth_id)
        if stream.current_utterance:
            await self._broadcast_partial(booth_id, stream.current_utterance, stream.segment_id)
        else:
            await self._broadcast_clear(booth_id)

    async def _deliver_pending(self, booth_id: str) -> bool:
        """Publish the booth's queued finals, oldest first. Returns True if this call published any.

        If a publication fails or is cancelled, that final goes back to the front of the queue,
        unchanged, and the error propagates. It and every later final are retried, in order, the
        next time this booth produces caption events.
        """
        stream = self._get_state(booth_id)
        if not stream.pending_finals:
            # Nothing to deliver: never wait behind another handler's slow publication.
            return False
        lock = self._delivery_locks.setdefault(booth_id, asyncio.Lock())
        delivered = False
        async with lock:
            while (event := stream.next_final()) is not None:
                try:
                    await self._publish_final_event(booth_id, event)
                except BaseException:
                    # The floor or booth may have been deleted meanwhile (``discard()``): then the
                    # caption is meant to be dropped, so only requeue into a stream still in use.
                    if self.states.get(booth_id) is stream:
                        stream.restore(event)
                    raise
                delivered = True
        return delivered

    async def handle_partial(self, booth_id: str, text: str, *, finalize_on_limit: bool = True) -> bool:
        """Broadcast live partial text, finalizing utterances that exceed the size/time limits.

        Returns True when the limits made ``text`` final.
        """
        events = self._get_state(booth_id).partial(text, finalize_on_limit=finalize_on_limit)
        forced = bool(events) and isinstance(events[0], FinalCaption)
        if forced:
            logger.info("[%s] Forced utterance finalization triggered (words: %s)", booth_id, len(text.split()))
        await self._emit(booth_id, events)
        return forced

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
        await self._emit(booth_id, self._get_state(booth_id).interim(text))

    async def handle_chunk(self, booth_id: str, text: str):
        """Used by Local Whisper and Deepgram. Appends finalized chunks and splits on punctuation."""
        await self._emit(booth_id, self._get_state(booth_id).chunk(text))

    async def handle_final(self, booth_id: str, text: str):
        """Finish the booth's open caption with ``text`` (or its pending words) and publish it."""
        await self._emit(booth_id, [event] if (event := self._get_state(booth_id).finish(text)) else [])

    async def _publish_final_event(self, booth_id: str, event: FinalCaption):
        """Publish final room captions in allocation order across concurrent aggregators."""
        if self.room_id is None:
            await self._finalize(booth_id, event, stream=None)
        elif booth_id.endswith("-floor"):
            async with floor_caption_lock(self.room_id):
                await self._finalize(booth_id, event, stream="floor")
        else:
            async with booth_caption_lock(booth_id):
                await self._finalize(booth_id, event, stream="booth")

    async def _finalize(self, booth_id: str, event: FinalCaption, *, stream: str | None):
        """Sequence and publish one caption, dropping deleted floors/booths and degrading DB outages to text."""
        if (allocation := self._allocations.get(event.segment_id)) is not None:
            # A retry: keep the sequence the first attempt was given.
            pass
        elif stream is None:
            # Room-less streams (the home-page demo) have no stored counter.
            self._seq_counter += 1
            allocation = (self._seq_counter, None)
        else:
            try:
                if stream == "floor":
                    allocation = await self._allocate_floor_sequence(event)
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
                # The floor or booth was deleted: drop this caption and anything still pending.
                self._get_state(booth_id).discard()
                return
        self._allocations[event.segment_id] = allocation
        seq, timing = allocation
        context_token = segment_timing.set(timing)
        try:
            await self.publish_final(booth_id, event.text, event.segment_id, seq)
        finally:
            segment_timing.reset(context_token)
        del self._allocations[event.segment_id]

    async def _allocate_floor_sequence(self, event: FinalCaption) -> tuple[int, SegmentTiming | None] | None:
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
                timing = SegmentTiming(int((event.started_at or time.time()) * 1000), room.program_sync_offset_ms)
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
                    logger.error("[%s] _save_and_translate failed: %s", booth_id, e, exc_info=True)

            track_task(asyncio.create_task(_save_and_translate()))

    async def handle_clear(self, booth_id: str, *, broadcast_if_empty: bool = True):
        """Called when silence is explicitly detected or a turn ends."""
        await self._emit(booth_id, self._get_state(booth_id).clear(emit_clear=broadcast_if_empty))
