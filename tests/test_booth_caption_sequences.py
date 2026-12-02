from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

import portal.database as db
import portal.tasks as tasks
import portal.transcription.aggregator as aggregation
from portal.models import DBBooth, Event, Room, TranscriptSegment
from portal.transcription.aggregator import CaptionAggregator
from portal.translations.worker import TranslationWorker


async def drain_pipeline():
    """Wait for caption persistence and translation tasks before checking their output."""
    while tasks._tasks:
        await asyncio.gather(*list(tasks._tasks))


@pytest.fixture
async def sequence_db(tmp_path, monkeypatch):
    """Isolate each booth's persistent counter and finish its background work on teardown."""
    monkeypatch.setattr("portal.meeting_analysis.auto.schedule_auto_report", lambda *args: None)
    url = f"sqlite+aiosqlite:///{(tmp_path / 'booth-sequence.db').as_posix()}"
    db.configure(url)
    await db.init_db()
    try:
        yield url
    finally:
        await drain_pipeline()
        await db.dispose()


@pytest.fixture
def translations(monkeypatch):
    """Record the (transcript row, seq, segment UUID) each caption hands to translation."""
    calls: list[tuple[int, int, str]] = []

    async def record(
        self,
        room_id,
        segment_id,
        text,
        booth_id_str,
        uuid_segment_id="",
        seq=0,
        detected_language=None,
    ):
        calls.append((segment_id, seq, uuid_segment_id))

    monkeypatch.setattr(TranslationWorker, "handle_translation", record)
    return calls


async def make_booths(slug: str, *, caption_seq: int = 0, floor_caption_seq: int = 0):
    """Create one room with French and Spanish interpreter booths."""
    async with db.get_session() as session:
        event = Event(slug=slug, display_name=slug)
        session.add(event)
        await session.flush()
        room = Room(event_id=event.id, display_name="Hall", floor_caption_seq=floor_caption_seq)
        session.add(room)
        await session.flush()
        session.add_all(
            [
                DBBooth(
                    event_id=event.id,
                    room_id=room.id,
                    language_code="fr",
                    language_name="French",
                    caption_seq=caption_seq,
                ),
                DBBooth(event_id=event.id, room_id=room.id, language_code="es", language_name="Spanish"),
            ]
        )
    return event, room


def finals(callback: AsyncMock, booth_id: str) -> list[dict]:
    return [
        call.args[1]
        for call in callback.await_args_list
        if call.args[0] == booth_id and call.args[1].get("status") == "final"
    ]


@pytest.mark.anyio
async def test_booth_sequence_continues_after_handover_and_reconnect(sequence_db, translations):
    """A new aggregator for the same booth (handover, WHIP reconnect, restart) continues the sequence."""
    event, room = await make_booths("handover-seq")
    booth_id = f"{event.slug}-{room.id}-fr"
    callback = AsyncMock()

    first = CaptionAggregator(callback, room.id)
    await first.handle_final(booth_id, "Interpreter one, sentence one.")
    await first.handle_final(booth_id, "Interpreter one, sentence two.")
    await drain_pipeline()

    # Handover: the next interpreter's worker builds a fresh aggregator.
    second = CaptionAggregator(callback, room.id)
    await second.handle_final(booth_id, "Interpreter two, sentence one.")
    await drain_pipeline()

    # Portal restart: a new DB connection and another fresh aggregator.
    await db.dispose()
    db.configure(sequence_db)
    third = CaptionAggregator(callback, room.id)
    await third.handle_final(booth_id, "After restart.")
    await drain_pipeline()

    payloads = finals(callback, booth_id)
    assert [payload["seq"] for payload in payloads] == [1, 2, 3, 4]
    assert len({payload["segment_id"] for payload in payloads}) == 4

    # Persistence and translation key on seq: each caption gets its own row and a distinct seq.
    # Translation tasks run concurrently, so match them to captions by seq rather than by call order.
    assert {seq: caption for _, seq, caption in translations} == {
        payload["seq"]: payload["segment_id"] for payload in payloads
    }
    assert len(translations) == 4
    assert len({row for row, _, _ in translations}) == 4
    async with db.get_session() as session:
        rows = list(await session.scalars(select(TranscriptSegment).order_by(TranscriptSegment.id)))
        saved = await session.scalar(select(DBBooth).where(DBBooth.room_id == room.id, DBBooth.language_code == "fr"))
    assert sorted(row.text for row in rows) == sorted(payload["text"] for payload in payloads)
    assert all(row.booth_id == saved.id for row in rows)
    assert saved.caption_seq == 4


@pytest.mark.anyio
async def test_booth_sequence_continues_from_stored_counter(sequence_db, translations):
    """A booth whose counter already advanced resumes after it, never restarting at 1."""
    event, room = await make_booths("stored-seq", caption_seq=40)
    booth_id = f"{event.slug}-{room.id}-fr"
    callback = AsyncMock()
    await CaptionAggregator(callback, room.id).handle_final(booth_id, "Resumed sentence.")
    await drain_pipeline()
    assert [payload["seq"] for payload in finals(callback, booth_id)] == [41]


@pytest.mark.anyio
async def test_booths_and_floor_keep_independent_counters(sequence_db, translations):
    """Each booth advances its own counter; the floor keeps using the room counter."""
    event, room = await make_booths("independent-seq", caption_seq=10, floor_caption_seq=100)
    french, spanish, floor = (f"{event.slug}-{room.id}-{suffix}" for suffix in ("fr", "es", "floor"))
    callback = AsyncMock()
    aggregator = CaptionAggregator(callback, room.id)
    await aggregator.handle_final(french, "Premiere phrase.")
    await aggregator.handle_final(spanish, "Primera frase.")
    await aggregator.handle_final(floor, "First floor sentence.")
    await CaptionAggregator(callback, room.id).handle_final(french, "Deuxieme phrase.")
    await CaptionAggregator(callback, room.id).handle_final(floor, "Second floor sentence.")
    await drain_pipeline()

    assert [payload["seq"] for payload in finals(callback, french)] == [11, 12]
    assert [payload["seq"] for payload in finals(callback, spanish)] == [1]
    assert [payload["seq"] for payload in finals(callback, floor)] == [101, 102]
    async with db.get_session() as session:
        saved_room = await session.get(Room, room.id)
    assert saved_room.floor_caption_seq == 102


@pytest.mark.anyio
async def test_concurrent_booth_aggregators_publish_in_allocation_order(sequence_db, translations):
    """Overlapping workers for one booth during a handover never reuse or reorder a sequence."""
    event, room = await make_booths("concurrent-booth")
    booth_id = f"{event.slug}-{room.id}-fr"
    callback = AsyncMock()
    await asyncio.gather(
        *(CaptionAggregator(callback, room.id).handle_final(booth_id, f"Sentence {n}.") for n in range(5))
    )
    await drain_pipeline()
    assert [payload["seq"] for payload in finals(callback, booth_id)] == [1, 2, 3, 4, 5]


@pytest.mark.anyio
async def test_booth_counter_outage_delivers_original_text_and_recovers(sequence_db, monkeypatch, translations):
    """During a DB failure the caption still shows, but without a seq that could collide later."""
    event, room = await make_booths("outage-booth", caption_seq=20)
    booth_id = f"{event.slug}-{room.id}-fr"
    callback = AsyncMock()
    aggregator = CaptionAggregator(callback, room.id)
    original_get_session = aggregation.get_session

    @asynccontextmanager
    async def failing_session():
        async with original_get_session() as session:
            session.scalar = AsyncMock(side_effect=OperationalError("counter", {}, ConnectionError("DB offline")))
            yield session

    with monkeypatch.context() as context:
        context.setattr(aggregation, "get_session", failing_session)
        await aggregator.handle_final(booth_id, "Still readable.")
    assert not tasks._tasks
    await aggregator.handle_final(booth_id, "Recovered.")
    await drain_pipeline()
    payloads = finals(callback, booth_id)
    assert [payload.get("seq") for payload in payloads] == [None, 21]
    assert payloads[0]["text"] == "Still readable."
    assert [seq for _, seq, _ in translations] == [21]


@pytest.mark.anyio
async def test_deleted_booth_does_not_publish_a_late_final(sequence_db, translations):
    """Pending text for a booth that no longer exists is discarded, like a deleted floor room."""
    event, room = await make_booths("deleted-booth")
    booth_id = f"{event.slug}-{room.id}-fr"
    callback = AsyncMock()
    aggregator = CaptionAggregator(callback, room.id)
    await aggregator.handle_partial(booth_id, "Pending text")
    callback.reset_mock()
    async with db.get_session() as session:
        await session.execute(delete(DBBooth).where(DBBooth.room_id == room.id, DBBooth.language_code == "fr"))
    await aggregator.handle_final(booth_id, "Late final.")
    callback.assert_not_awaited()
    assert not tasks._tasks
    assert aggregator.states[booth_id].current_utterance == ""


@pytest.mark.anyio
async def test_aggregator_without_room_keeps_local_sequence():
    """Room-less streams (the home-page live demo) still number captions locally."""
    callback = AsyncMock()
    aggregator = CaptionAggregator(callback)
    await aggregator.handle_final("demo", "One.")
    await aggregator.handle_final("demo", "Two.")
    assert [call.args[1]["seq"] for call in callback.await_args_list] == [1, 2]
