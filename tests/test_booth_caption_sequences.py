from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import OperationalError

import portal.database as db
import portal.tasks as tasks
import portal.transcription.aggregator as aggregation
from portal.models import BoothTranslationLanguage, DBBooth, Event, Room, TranscriptSegment
from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.timing import timing_metadata
from portal.translations.engine import EngineKind, TranslationEngine
from portal.translations.worker import ENGINES, TranslationWorker
from portal.websockets.manager import listener_manager, tts_manager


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

    async def record(self, room_id, segment_id, text, booth_id_str, uuid_segment_id="", seq=0, *, resolution_turn=None):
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
    assert {payload["counter_id"] for payload in payloads} == {str(UUID(payloads[0]["counter_id"]))}
    assert timing_metadata() == {}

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
    assert len({call.args[1]["counter_id"] for call in callback.await_args_list}) == 3
    async with db.get_session() as session:
        saved_room = await session.get(Room, room.id)
    assert saved_room.floor_caption_seq == 102


@pytest.mark.anyio
async def test_restored_sqlite_timestamps_keep_counter_identity(sequence_db, translations):
    """Equivalent SQL timestamp representations must identify the same row and still match the update."""
    event, room = await make_booths("restored-sqlite")
    callback = AsyncMock()
    aggregator = CaptionAggregator(callback, room.id)
    floor, booth = (f"{event.slug}-{room.id}-{suffix}" for suffix in ("floor", "fr"))
    for timestamp in ("2026-03-02 12:14:24.000000", "2026-03-02 12:14:24", "2026-03-02T12:14:24.000000+00:00"):
        async with db.get_session() as session:
            await session.execute(text("UPDATE rooms SET created_at = :stamp"), {"stamp": timestamp})
            await session.execute(text("UPDATE booths SET created_at = :stamp"), {"stamp": timestamp})
        await aggregator.handle_final(floor, "Floor")
        await aggregator.handle_final(booth, "Booth")
        await drain_pipeline()
    for source in (floor, booth):
        payloads = finals(callback, source)
        assert [item["seq"] for item in payloads] == [1, 2, 3]
        assert len({item["counter_id"] for item in payloads}) == 1
    assert finals(callback, floor)[0]["counter_id"] != finals(callback, booth)[0]["counter_id"]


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
    payloads = finals(callback, booth_id)
    assert [payload["seq"] for payload in payloads] == [1, 2, 3, 4, 5]
    assert len({payload["counter_id"] for payload in payloads}) == 1
    orders = [payload["source_order_us"] for payload in payloads]
    assert orders == sorted(set(orders))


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
            session.execute = AsyncMock(side_effect=OperationalError("counter", {}, ConnectionError("DB offline")))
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
    assert {"counter_id", "source_order_us"}.isdisjoint(payloads[0])
    assert payloads[1]["counter_id"] and payloads[1]["source_order_us"] > 0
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
    assert all({"counter_id", "source_order_us"}.isdisjoint(call.args[1]) for call in callback.await_args_list)


@pytest.mark.anyio
async def test_booth_renamed_during_allocation_does_not_advance_its_counter(sequence_db, monkeypatch):
    event, room = await make_booths("renamed-booth")
    callback = AsyncMock()

    @asynccontextmanager
    async def renaming_session():
        async with db.get_session() as session:
            execute = session.execute

            async def rename_before_update(statement):
                if statement.is_update:
                    await execute(update(DBBooth).where(DBBooth.language_code == "fr").values(language_code="it"))
                return await execute(statement)

            session.execute = rename_before_update
            yield session

    monkeypatch.setattr(aggregation, "get_session", renaming_session)
    await CaptionAggregator(callback, room.id).handle_final(f"{event.slug}-{room.id}-fr", "Too late")
    callback.assert_not_awaited()
    async with db.get_session() as session:
        assert await session.scalar(select(DBBooth.caption_seq).where(DBBooth.language_code == "it")) == 0


@pytest.mark.anyio
async def test_delayed_batch_retains_original_counter_after_booth_recreation(sequence_db, monkeypatch):
    """An old translation may finish after the replacement's audio, even with the same SQLite key and seq."""
    event, room = await make_booths("late-batch")
    booth_id = f"{event.slug}-{room.id}-de"
    callback = AsyncMock()
    old_started, new_audio = asyncio.Event(), asyncio.Event()

    async def create_source():
        async with db.get_session() as session:
            booth = DBBooth(
                room_id=room.id,
                event_id=event.id,
                language_code="de",
                language_name="German",
                translation_enabled=True,
                translation_provider="local",
                translation_model="nllb-200-distilled-600M",
                translation_languages=[
                    BoothTranslationLanguage(language_code=code, language_name=name)
                    for code, name in (("en", "English"), ("it", "Italian"), ("nl", "Dutch"))
                ],
            )
            session.add(booth)
        return booth.id

    class Batch(TranslationEngine):
        kind = EngineKind.CT2_SEQ2SEQ

        async def translate_batch(self, source, targets, texts, context, **kwargs):
            if texts == ["old"]:
                old_started.set()
                await new_audio.wait()
            translations = {"en": texts[0], "it": None, "nl": ""}
            return [[translations[target.code] for target in targets]]

    headers = []

    class Listener:
        async def send_bytes(self, frame):
            end = 5 + int.from_bytes(frame[1:5], "big")
            header = json.loads(frame[5:end])
            headers.append(header)
            if header["caption"] == "new" and frame[end:]:
                new_audio.set()

    monkeypatch.setitem(ENGINES, "local", Batch())
    monkeypatch.setattr("portal.translations.worker._inference_timeout", lambda *args: 5)
    monkeypatch.setattr("portal.tts.worker.synthesize", AsyncMock(return_value=b"pcm"))
    translated = AsyncMock()
    monkeypatch.setattr(listener_manager, "broadcast", translated)
    listeners = {code: Listener() for code in ("en", "it", "nl")}
    for code, listener in listeners.items():
        tts_manager.add(listener, room.id, code, booth_id)
    try:
        old_id = await create_source()
        await CaptionAggregator(callback, room.id).handle_final(booth_id, "old")
        await asyncio.wait_for(old_started.wait(), 5)
        async with db.get_session() as session:
            await session.execute(delete(DBBooth).where(DBBooth.id == old_id))
        assert await create_source() == old_id
        await CaptionAggregator(callback, room.id).handle_final(booth_id, "new")
        await asyncio.wait_for(drain_pipeline(), 5)
    finally:
        new_audio.set()
        for code, listener in listeners.items():
            tts_manager.remove(listener, room.id, code, booth_id)

    old, new = finals(callback, booth_id)
    assert old["seq"] == new["seq"] == 1
    assert old["counter_id"] != new["counter_id"]
    assert old["source_order_us"] < new["source_order_us"]
    captions = [call.args[1] for call in translated.await_args_list]
    assert [caption["text"] for caption in captions] == ["new", "old"]
    for original in (old, new):
        frames = [header for header in headers if header["caption"] == original["text"]]
        assert len(frames) == 4  # Pending, PCM, failed target and empty terminal target.
        assert sum(header["audio_pending"] for header in frames) == 1
        assert sum(header["error"] == "pipeline_failed" for header in frames) == 1
        caption = next(item for item in captions if item["text"] == original["text"])
        for message in [caption, *frames]:
            for key in ("segment_id", "seq", "counter_id", "source_order_us"):
                assert message[key] == original[key]
            assert "source_received_at_ms" not in message
