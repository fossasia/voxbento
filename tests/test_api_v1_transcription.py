"""Tests for the /api/v1 room transcription stop and status routes.

Both routes used to call make_booth_id without room_id and raised TypeError on
every request. The status route additionally called a BoothRegistry method that
does not exist, and read transcription state from an attribute nothing sets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import portal.routers.api_v1 as api_v1
from portal.database import create_booth, create_event, create_room
from portal.models import Base, TranscriptSegment, TranscriptTranslation
from portal.transcription.worker import State, WorkerCapacityError, active_workers

EVENT_SLUG = "pycon2026"
ROOM_ID = 3


def _result(first=None, all_=()):
    """Mimic the SQLAlchemy result shape these routes read from."""
    result = MagicMock()
    result.scalars.return_value.first.return_value = first
    result.scalars.return_value.all.return_value = list(all_)
    result.all.return_value = list(all_)
    return result


def _db(*results):
    """Construct a mock AsyncSession executing predefined results sequentially."""
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


@pytest.fixture
def event():
    """Fixture providing a mock Event namespace."""
    return SimpleNamespace(id=1, slug=EVENT_SLUG)


@pytest.fixture(autouse=True)
def _skip_rbac():
    """Bypass token RBAC validation during endpoint unit tests."""
    with patch.object(api_v1, "_verify_token_rbac", AsyncMock()):
        yield


@pytest.fixture
def running_worker():
    """Register a transcription worker for one booth, as start would."""
    registered = []

    def _register(booth_id):
        active_workers[booth_id] = object()
        registered.append(booth_id)

    yield _register
    for booth_id in registered:
        active_workers.pop(booth_id, None)


# ── stop ──────────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_stop_uses_the_room_scoped_booth_id(event):
    """Verify stop_transcription derives the room-scoped booth id correctly."""
    stop = AsyncMock()
    with patch.object(api_v1, "stop_transcription_worker", stop):
        response = await api_v1.stop_transcription(
            EVENT_SLUG, ROOM_ID, "en", db=_db(_result(first=event)), token=object()
        )

    assert response == {"status": "stopped", "booth_id": "pycon2026-3-en"}
    stop.assert_awaited_once_with("pycon2026-3-en")


@pytest.mark.anyio
async def test_stop_for_an_unknown_event_is_a_404():
    """Verify stop_transcription raises 404 when the event is not found."""
    with pytest.raises(api_v1.HTTPException) as exc_info:
        await api_v1.stop_transcription(EVENT_SLUG, ROOM_ID, "en", db=_db(_result(first=None)), token=object())

    assert exc_info.value.status_code == 404


# ── status ────────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_status_reports_every_booth_in_the_room(event):
    """Verify get_transcription_status reports all booths configured in the room."""
    booths_in_room = [SimpleNamespace(language_code="en"), SimpleNamespace(language_code="fr")]
    db = _db(_result(first=event), _result(all_=booths_in_room))

    response = await api_v1.get_transcription_status(EVENT_SLUG, ROOM_ID, db=db, token=object())

    assert response["room_id"] == ROOM_ID
    assert set(response["statuses"]) == {"en", "fr"}


@pytest.mark.anyio
async def test_status_reports_transcription_running_from_the_worker_registry(event, running_worker):
    """Verify running status is sourced directly from active_workers registry."""
    running_worker("pycon2026-3-en")
    booths_in_room = [SimpleNamespace(language_code="en"), SimpleNamespace(language_code="fr")]
    db = _db(_result(first=event), _result(all_=booths_in_room))

    response = await api_v1.get_transcription_status(EVENT_SLUG, ROOM_ID, db=db, token=object())

    # This was always False before: it read an attribute Booth does not have.
    assert response["statuses"]["en"]["transcription_running"] is True
    assert response["statuses"]["fr"]["transcription_running"] is False


@pytest.mark.anyio
async def test_status_does_not_count_a_worker_in_another_room(event, running_worker):
    """Verify worker status is scoped strictly to the requested room."""
    running_worker("pycon2026-4-en")
    db = _db(_result(first=event), _result(all_=[SimpleNamespace(language_code="en")]))

    response = await api_v1.get_transcription_status(EVENT_SLUG, ROOM_ID, db=db, token=object())

    assert response["statuses"]["en"]["transcription_running"] is False


@pytest.mark.anyio
async def test_status_reports_whether_the_booth_is_live_in_memory(event):
    """Verify is_active indicates whether the booth is live in memory."""
    db = _db(_result(first=event), _result(all_=[SimpleNamespace(language_code="en")]))
    live = SimpleNamespace(booth_id="pycon2026-3-en")

    with patch.object(
        api_v1.booths, "get_booth_sync", side_effect=lambda bid: live if bid == "pycon2026-3-en" else None
    ):
        response = await api_v1.get_transcription_status(EVENT_SLUG, ROOM_ID, db=db, token=object())

    assert response["statuses"]["en"]["is_active"] is True


@pytest.mark.anyio
async def test_status_for_a_room_with_no_booths_is_empty(event):
    """Verify get_transcription_status returns empty status map when no booths exist."""
    db = _db(_result(first=event), _result(all_=[]))

    response = await api_v1.get_transcription_status(EVENT_SLUG, ROOM_ID, db=db, token=object())

    assert response == {"room_id": ROOM_ID, "statuses": {}}


# ── status against a real database ────────────────────────────────────────


@pytest.fixture
async def real_db():
    """An in-memory SQLite session, as in test_database.py."""
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        async with session.begin():
            yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.anyio
async def test_status_reports_only_the_requested_rooms_booths(real_db, running_worker):
    """The mocked tests above hand the route preselected rows, so they cannot
    catch a missing or wrong room filter. Two rooms with overlapping languages
    do: only the requested room's booths may appear, and only its worker may
    count as running."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026")
    room_a = await create_room(real_db, event_id=event.id, display_name="Hall A")
    room_b = await create_room(real_db, event_id=event.id, display_name="Hall B")
    await create_booth(real_db, event_id=event.id, room_id=room_a.id, language_code="en", language_name="English")
    await create_booth(real_db, event_id=event.id, room_id=room_b.id, language_code="en", language_name="English")
    await create_booth(real_db, event_id=event.id, room_id=room_b.id, language_code="de", language_name="German")
    running_worker(f"{EVENT_SLUG}-{room_b.id}-en")

    response = await api_v1.get_transcription_status(EVENT_SLUG, room_a.id, db=real_db, token=object())

    assert response["room_id"] == room_a.id
    assert set(response["statuses"]) == {"en"}
    assert response["statuses"]["en"]["transcription_running"] is False


# ── export ────────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_export_returns_segments_for_a_booth(event):
    """Source segments are returned chronologically in a structured envelope."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="Hello world", created_at=now),
        SimpleNamespace(id=2, text="Second segment", created_at=now),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", db=db, token=object())

    assert response == {
        "event_slug": EVENT_SLUG,
        "room_id": ROOM_ID,
        "language_code": "en",
        "target_lang": None,
        "segments": [
            {"id": 1, "text": "Hello world", "created_at": now.isoformat()},
            {"id": 2, "text": "Second segment", "created_at": now.isoformat()},
        ],
        "has_more": False,
        "next_cursor": None,
    }


@pytest.mark.anyio
async def test_export_returns_empty_list_when_no_segments(event):
    """An empty segment list is returned when no transcript rows exist."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    db = _db(_result(first=event), _result(first=booth), _result(all_=[]))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", db=db, token=object())

    assert response["segments"] == []


@pytest.mark.anyio
async def test_export_404_for_unknown_event():
    """Missing event raises HTTP 404."""
    with pytest.raises(api_v1.HTTPException) as exc_info:
        await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", db=_db(_result(first=None)), token=object())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Event not found"


@pytest.mark.anyio
async def test_export_404_for_soft_deleted_event(real_db):
    """Soft-deleted event is excluded by deleted_at filter and raises HTTP 404."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026")
    event.deleted_at = datetime.now(timezone.utc)
    await real_db.flush()

    with pytest.raises(api_v1.HTTPException) as exc_info:
        await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", db=real_db, token=object())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Event not found"


@pytest.mark.anyio
async def test_export_404_for_unknown_booth(event):
    """A language with no booth and no kept transcript in the event/room raises HTTP 404."""
    with pytest.raises(api_v1.HTTPException) as exc_info:
        await api_v1.export_transcript(
            EVENT_SLUG,
            ROOM_ID,
            "en",
            db=_db(_result(first=event), _result(first=None), _result(first=None)),
            token=object(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Booth not found"


@pytest.mark.anyio
async def test_export_returns_translations_when_target_lang_given(event):
    """Target language query returns translation text with source segment id and created_at."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)
    segment = SimpleNamespace(id=5, created_at=now)
    translation = SimpleNamespace(id=101, text="Bonjour le monde")
    result_mock = MagicMock()
    result_mock.all.return_value = [(segment, translation)]
    db = _db(_result(first=event), _result(first=booth), result_mock)

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", target_lang="fr", db=db, token=object())

    assert response == {
        "event_slug": EVENT_SLUG,
        "room_id": ROOM_ID,
        "language_code": "en",
        "target_lang": "fr",
        "segments": [
            {"id": 5, "text": "Bonjour le monde", "created_at": now.isoformat()},
        ],
        "has_more": False,
        "next_cursor": None,
    }


@pytest.mark.anyio
async def test_export_returns_empty_when_no_translations_for_target_lang(event):
    """Target language query returns empty segments when no translations match."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    result_mock = MagicMock()
    result_mock.all.return_value = []
    db = _db(_result(first=event), _result(first=booth), result_mock)

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", target_lang="fr", db=db, token=object())

    assert response["segments"] == []


@pytest.mark.anyio
async def test_export_segments_ordered_by_created_at(real_db):
    """Segments and translations are ordered chronologically and tie-broken by id."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026")
    room = await create_room(real_db, event_id=event.id, display_name="Hall A")
    await create_booth(real_db, event_id=event.id, room_id=room.id, language_code="en", language_name="English")

    t1 = datetime(2026, 8, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 8, 1, 10, 1, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 8, 1, 10, 2, 0, tzinfo=timezone.utc)

    # Insert out of chronological order so insertion order (seg1, seg2, seg3, seg4)
    # differs from expected chronological order (seg2, seg3, seg1, seg4).
    seg1 = TranscriptSegment(room_id=room.id, language_code="en", text="Later timestamp, inserted first", created_at=t2)
    seg2 = TranscriptSegment(
        room_id=room.id, language_code="en", text="Earlier timestamp, inserted second", created_at=t1
    )
    seg3 = TranscriptSegment(
        room_id=room.id, language_code="en", text="Earlier timestamp tie, inserted third", created_at=t1
    )
    seg4 = TranscriptSegment(
        room_id=room.id, language_code="en", text="Latest timestamp, inserted fourth", created_at=t3
    )
    real_db.add_all([seg1, seg2, seg3, seg4])
    await real_db.flush()

    response = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    # Verified ordered by (created_at, id), NOT insertion/id order [seg1, seg2, seg3, seg4]
    assert [s["id"] for s in response["segments"]] == [seg2.id, seg3.id, seg1.id, seg4.id]
    assert [s["text"] for s in response["segments"]] == [
        "Earlier timestamp, inserted second",
        "Earlier timestamp tie, inserted third",
        "Later timestamp, inserted first",
        "Latest timestamp, inserted fourth",
    ]

    # Add translations out of order with varying translation timestamps
    trans1 = TranscriptTranslation(segment_id=seg1.id, language_code="es", text="Medio", created_at=t3)
    trans2 = TranscriptTranslation(segment_id=seg2.id, language_code="es", text="Primero", created_at=t2)
    trans3 = TranscriptTranslation(segment_id=seg3.id, language_code="es", text="Primero-atado", created_at=t1)
    real_db.add_all([trans1, trans2, trans3])
    await real_db.flush()

    response_es = await api_v1.export_transcript(
        EVENT_SLUG, room.id, "en", target_lang="es", db=real_db, token=object()
    )
    assert [s["id"] for s in response_es["segments"]] == [seg2.id, seg3.id, seg1.id]
    assert [s["text"] for s in response_es["segments"]] == ["Primero", "Primero-atado", "Medio"]
    assert [s["created_at"] for s in response_es["segments"]] == [t1.isoformat(), t1.isoformat(), t2.isoformat()]


@pytest.mark.anyio
async def test_export_normalizes_naive_timestamps_to_utc(event):
    """Naive created_at timestamps are normalized to UTC while aware timestamps preserve offsets."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    naive_dt = datetime(2026, 8, 1, 12, 0, 0)
    aware_dt = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    segments = [
        SimpleNamespace(id=1, text="Naive", created_at=naive_dt),
        SimpleNamespace(id=2, text="Aware", created_at=aware_dt),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", db=db, token=object())

    assert response["segments"][0]["created_at"] == "2026-08-01T12:00:00+00:00"
    assert response["segments"][1]["created_at"] == "2026-08-01T12:00:00+05:30"


@pytest.mark.anyio
async def test_export_normalizes_naive_timestamps_in_translations(event):
    """Naive segment timestamps in translation export are normalized to UTC."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    naive_dt = datetime(2026, 8, 1, 12, 0, 0)
    seg = SimpleNamespace(id=5, created_at=naive_dt)
    trans = SimpleNamespace(id=101, text="Traduction")

    result_mock = MagicMock()
    result_mock.all.return_value = [(seg, trans)]
    db = _db(_result(first=event), _result(first=booth), result_mock)

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", target_lang="fr", db=db, token=object())

    assert response["segments"][0]["created_at"] == "2026-08-01T12:00:00+00:00"


def test_export_rejects_empty_target_lang():
    """Empty target_lang query param fails validation with HTTP 422."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(api_v1.router)
    route = next(r for r in api_v1.router.routes if getattr(r, "path", "").endswith("/transcripts/export"))
    auth_dep = route.dependant.dependencies[1].call
    app.dependency_overrides[auth_dep] = lambda: None

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"/api/v1/events/{EVENT_SLUG}/rooms/{ROOM_ID}/booths/en/transcripts/export?target_lang=")
    assert response.status_code == 422
    errors = response.json().get("detail", [])
    assert any(err.get("loc") == ["query", "target_lang"] for err in errors)


@pytest.mark.anyio
async def test_export_vtt_format(event):
    """Test exporting transcript as WebVTT with playback elapsed timestamps."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="Hello world", language_code="en", created_at=now),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="vtt", db=db, token=object())

    assert response.media_type == "text/vtt"
    body = response.body.decode("utf-8")
    assert body.startswith("WEBVTT\n")
    assert "00:00:00.000 --> 00:00:05.000" in body
    assert "Hello world" in body


@pytest.mark.anyio
async def test_export_vtt_empty_format(event):
    """Test exporting empty transcript as WebVTT terminates header with two newlines."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    db = _db(_result(first=event), _result(first=booth), _result(all_=[]))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="vtt", db=db, token=object())

    assert response.media_type == "text/vtt"
    assert response.body.decode("utf-8") == "WEBVTT\n\n"


@pytest.mark.anyio
async def test_export_srt_format(event):
    """Test exporting transcript as SubRip (SRT) format with playback timestamps."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="Hello world", language_code="en", created_at=now),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="srt", db=db, token=object())

    assert response.media_type == "text/plain"
    body = response.body.decode("utf-8")
    assert "1\n00:00:00,000 --> 00:00:05,000\nHello world" in body


@pytest.mark.anyio
async def test_export_subtitle_cues_do_not_overlap(event):
    """Test that consecutive cues shorter than 5s do not overlap in subtitles."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    t0 = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=2)
    segments = [
        SimpleNamespace(id=1, text="Short utterance", language_code="en", created_at=t0),
        SimpleNamespace(id=2, text="Next utterance", language_code="en", created_at=t1),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="vtt", db=db, token=object())
    body = response.body.decode("utf-8")
    assert "00:00:00.000 --> 00:00:02.000" in body
    assert "00:00:02.000 --> 00:00:07.000" in body


@pytest.mark.anyio
async def test_export_accept_header_content_negotiation(event):
    """Test content negotiation via Accept header."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="Header test", language_code="en", created_at=now),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", accept="text/vtt", db=db, token=object())

    assert response.media_type == "text/vtt"
    body = response.body.decode("utf-8")
    assert body.startswith("WEBVTT\n")
    assert "Header test" in body


@pytest.mark.anyio
async def test_export_accept_header_srt_media_types(event):
    """Test content negotiation via Accept header for SRT formats."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="SRT test", language_code="en", created_at=now),
    ]
    db1 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res1 = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", accept="text/srt", db=db1, token=object())
    assert res1.media_type == "text/srt"

    db2 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res2 = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="application/x-subrip", db=db2, token=object()
    )
    assert res2.media_type == "application/x-subrip"


@pytest.mark.anyio
async def test_export_real_db_queries_and_filters(real_db):
    """Test real SQLite database integration with filters, translations, and non-UTC offsets."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026")
    room_a = await create_room(real_db, event_id=event.id, display_name="Hall A")
    room_b = await create_room(real_db, event_id=event.id, display_name="Hall B")
    await create_booth(real_db, event_id=event.id, room_id=room_a.id, language_code="en", language_name="English")

    t1 = datetime(2026, 10, 24, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 24, 10, 5, 0, tzinfo=timezone.utc)

    seg_a1 = TranscriptSegment(room_id=room_a.id, language_code="en", text="Welcome to room A", created_at=t1)
    seg_a2 = TranscriptSegment(room_id=room_a.id, language_code="en", text="Room A ongoing", created_at=t2)
    seg_a_fr = TranscriptSegment(room_id=room_a.id, language_code="fr", text="Bienvenue", created_at=t1)
    seg_b = TranscriptSegment(room_id=room_b.id, language_code="en", text="Room B text", created_at=t1)

    real_db.add_all([seg_a1, seg_a2, seg_a_fr, seg_b])
    await real_db.flush()

    # Translation stored later than speech
    t_stored = datetime(2026, 10, 24, 10, 1, 0, tzinfo=timezone.utc)
    trans_a1_es = TranscriptTranslation(
        segment_id=seg_a1.id, language_code="es", text="Bienvenido a la sala A", created_at=t_stored
    )
    real_db.add(trans_a1_es)
    await real_db.flush()

    # 1. Base JSON export: only room_a and language "en"
    result = await api_v1.export_transcript(EVENT_SLUG, room_a.id, "en", db=real_db, token=object())
    assert [r["text"] for r in result["segments"]] == ["Welcome to room A", "Room A ongoing"]

    # 2. Filter after T1 with non-UTC offset (+05:30)
    t1_offset = datetime(2026, 10, 24, 15, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    result_after = await api_v1.export_transcript(
        EVENT_SLUG, room_a.id, "en", after=t1_offset, db=real_db, token=object()
    )
    assert [r["text"] for r in result_after["segments"]] == ["Room A ongoing"]

    # 3. Filter before T2
    result_before = await api_v1.export_transcript(EVENT_SLUG, room_a.id, "en", before=t2, db=real_db, token=object())
    assert [r["text"] for r in result_before["segments"]] == ["Welcome to room A"]

    # 4. Translations target_lang uses source segment timestamp (t1, not t_stored)
    result_trans = await api_v1.export_transcript(
        EVENT_SLUG, room_a.id, "en", target_lang="es", db=real_db, token=object()
    )
    assert len(result_trans["segments"]) == 1
    assert result_trans["segments"][0]["text"] == "Bienvenido a la sala A"
    assert result_trans["segments"][0]["created_at"] == t1.isoformat()

    # 5. VTT format output with playback offset
    vtt_res = await api_v1.export_transcript(EVENT_SLUG, room_a.id, "en", format="vtt", db=real_db, token=object())
    vtt_text = vtt_res.body.decode("utf-8")
    assert vtt_text.startswith("WEBVTT\n")
    assert "00:00:00.000 --> 00:00:05.000" in vtt_text
    assert "Welcome to room A" in vtt_text
    assert "00:05:00.000 --> 00:05:05.000" in vtt_text
    assert "Room A ongoing" in vtt_text

    # 6. Limit parameter caps returned segments
    result_limited = await api_v1.export_transcript(EVENT_SLUG, room_a.id, "en", limit=1, db=real_db, token=object())
    assert len(result_limited["segments"]) == 1
    assert result_limited["segments"][0]["text"] == "Welcome to room A"


@pytest.mark.anyio
async def test_export_vtt_sanitizes_cue_text(event):
    """WebVTT export collapses blank lines, escapes ampersands/angle brackets, and neutralizes arrows."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(
            id=1,
            text="Line 1\n\n\nLine 2 & <tag> --> arrow",
            language_code="en",
            created_at=now,
        ),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="vtt", db=db, token=object())
    body = response.body.decode("utf-8")

    # Blank lines collapsed to single newline
    assert "Line 1\nLine 2" in body
    # Ampersand escaped
    assert "&amp;" in body
    # Angle brackets escaped
    assert "&lt;tag&gt;" in body
    # Arrow marker neutralized
    assert "--> arrow" not in body
    assert "--&gt; arrow" in body


@pytest.mark.anyio
async def test_export_srt_sanitizes_blank_lines_without_html_escaping(event):
    """SRT export collapses blank lines but does not escape ampersands, brackets, or arrows."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(
            id=1,
            text="First line\n\nSecond line & <tag> --> test",
            language_code="en",
            created_at=now,
        ),
    ]
    db = _db(_result(first=event), _result(first=booth), _result(all_=segments))

    response = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", format="srt", db=db, token=object())
    body = response.body.decode("utf-8")

    # Blank lines collapsed to single newline
    assert "First line\nSecond line & <tag> --> test" in body
    # No WebVTT escaping in SRT
    assert "&amp;" not in body
    assert "&lt;" not in body


@pytest.mark.anyio
async def test_export_accept_header_case_insensitive(event):
    """Accept header content negotiation matches media-types case-insensitively."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [
        SimpleNamespace(id=1, text="Case test", language_code="en", created_at=now),
    ]

    db_vtt = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res_vtt = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="TEXT/VTT; charset=utf-8", db=db_vtt, token=object()
    )
    assert res_vtt.media_type == "text/vtt"
    assert "WEBVTT" in res_vtt.body.decode("utf-8")

    db_srt = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res_srt = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="APPLICATION/X-SUBRIP", db=db_srt, token=object()
    )
    assert res_srt.media_type == "application/x-subrip"


def test_parse_accept_header_helper():
    """Verify _parse_accept_header orders by q-factor, discards q=0, and strips parameters."""
    assert api_v1._parse_accept_header(None) == []
    assert api_v1._parse_accept_header("") == []
    assert api_v1._parse_accept_header("   ") == []

    parsed = api_v1._parse_accept_header("text/vtt;q=0.5, text/srt;q=0.9")
    assert parsed == ["text/srt", "text/vtt"]

    parsed_q0 = api_v1._parse_accept_header("text/vtt;q=0, text/srt;q=0.8, application/json;q=0.0")
    assert parsed_q0 == ["text/srt"]

    parsed_params = api_v1._parse_accept_header("text/vtt; charset=utf-8; q=0.7, application/x-subrip; q=0.8")
    assert parsed_params == ["application/x-subrip", "text/vtt"]

    parsed_ties = api_v1._parse_accept_header("text/srt;q=0.8, application/x-subrip;q=0.8")
    assert parsed_ties == ["text/srt", "application/x-subrip"]


@pytest.mark.anyio
async def test_export_accept_header_qvalue_priority(event):
    """Test Accept header negotiation selects format with highest quality value."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [SimpleNamespace(id=1, text="Q test", language_code="en", created_at=now)]

    # SRT has higher q than VTT
    db1 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res1 = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="text/vtt;q=0.5, text/srt;q=0.9", db=db1, token=object()
    )
    assert res1.media_type == "text/srt"
    assert "00:00:00,000" in res1.body.decode("utf-8")

    # VTT has higher q than SRT
    db2 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res2 = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="text/srt;q=0.5, text/vtt;q=0.9", db=db2, token=object()
    )
    assert res2.media_type == "text/vtt"
    assert "WEBVTT" in res2.body.decode("utf-8")

    # application/json has higher q than text/vtt
    db3 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res3 = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="application/json;q=0.9, text/vtt;q=0.5", db=db3, token=object()
    )
    assert isinstance(res3, dict)
    assert "segments" in res3


@pytest.mark.anyio
async def test_export_accept_header_qzero_unacceptable(event):
    """Test Accept header treats q=0 as unacceptable for format and SRT media type."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [SimpleNamespace(id=1, text="Q0 test", language_code="en", created_at=now)]

    # text/vtt has q=0, falls back to text/srt
    db1 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res1 = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", accept="text/vtt;q=0, text/srt;q=0.8", db=db1, token=object()
    )
    assert res1.media_type == "text/srt"

    # text/vtt has q=0, no other format offered, falls back to JSON
    db2 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res2 = await api_v1.export_transcript(EVENT_SLUG, ROOM_ID, "en", accept="text/vtt;q=0", db=db2, token=object())
    assert isinstance(res2, dict)
    assert "segments" in res2

    # application/x-subrip has q=0, picks text/srt for SRT Content-Type
    db3 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res3 = await api_v1.export_transcript(
        EVENT_SLUG,
        ROOM_ID,
        "en",
        format="srt",
        accept="application/x-subrip;q=0, text/srt;q=0.7",
        db=db3,
        token=object(),
    )
    assert res3.media_type == "text/srt"


@pytest.mark.anyio
async def test_export_explicit_format_preserves_behavior_with_accept(event):
    """Test explicit format query parameter preserves format behavior regardless of Accept."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    now = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    segments = [SimpleNamespace(id=1, text="Format param test", language_code="en", created_at=now)]

    # Explicit format=srt preserves SRT format even when Accept prefers text/vtt
    db1 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res1 = await api_v1.export_transcript(
        EVENT_SLUG,
        ROOM_ID,
        "en",
        format="srt",
        accept="text/vtt;q=1.0, application/x-subrip;q=0.8",
        db=db1,
        token=object(),
    )
    assert res1.media_type == "application/x-subrip"
    assert "00:00:00,000" in res1.body.decode("utf-8")

    # Explicit format=vtt preserves VTT format even when Accept prefers text/srt
    db2 = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res2 = await api_v1.export_transcript(
        EVENT_SLUG,
        ROOM_ID,
        "en",
        format="vtt",
        accept="text/srt;q=1.0",
        db=db2,
        token=object(),
    )
    assert res2.media_type == "text/vtt"
    assert "WEBVTT" in res2.body.decode("utf-8")


@pytest.mark.anyio
async def test_export_more_than_1000_segments_without_truncation(real_db):
    """Verify default export returns >1,000 segments completely without silent truncation."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026 Large")
    room = await create_room(real_db, event_id=event.id, display_name="Large Hall")
    await create_booth(real_db, event_id=event.id, room_id=room.id, language_code="en", language_name="English")

    t0 = datetime(2026, 10, 24, 10, 0, 0, tzinfo=timezone.utc)
    total_count = 1005
    segments = [
        TranscriptSegment(
            room_id=room.id,
            language_code="en",
            text=f"Utterance {i}",
            created_at=t0 + timedelta(seconds=i),
        )
        for i in range(total_count)
    ]
    real_db.add_all(segments)
    await real_db.flush()

    # 1. JSON complete export returns all 1,005 rows with has_more=False
    res_json = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", db=real_db, token=object())
    assert len(res_json["segments"]) == total_count
    assert res_json["has_more"] is False
    assert res_json["next_cursor"] is None
    assert res_json["segments"][0]["text"] == "Utterance 0"
    assert res_json["segments"][-1]["text"] == f"Utterance {total_count - 1}"

    # 2. WebVTT complete export includes first and last cues
    res_vtt = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", format="vtt", db=real_db, token=object())
    vtt_body = res_vtt.body.decode("utf-8")
    assert "Utterance 0" in vtt_body
    assert f"Utterance {total_count - 1}" in vtt_body
    assert res_vtt.headers.get("X-Has-More") is None


@pytest.mark.anyio
async def test_export_continuation_with_equal_timestamps(real_db):
    """Verify cursor and after_id continuation uses ID tie-breaker when created_at timestamps collide."""
    event = await create_event(real_db, slug=EVENT_SLUG, display_name="PyCon 2026 Ties")
    room = await create_room(real_db, event_id=event.id, display_name="Tie Hall")
    await create_booth(real_db, event_id=event.id, room_id=room.id, language_code="en", language_name="English")

    t0 = datetime(2026, 10, 24, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 10, 24, 10, 1, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 24, 10, 2, 0, tzinfo=timezone.utc)

    s1 = TranscriptSegment(room_id=room.id, language_code="en", text="Segment 1", created_at=t0)
    s2 = TranscriptSegment(room_id=room.id, language_code="en", text="Segment 2 tied", created_at=t1)
    s3 = TranscriptSegment(room_id=room.id, language_code="en", text="Segment 3 tied", created_at=t1)
    s4 = TranscriptSegment(room_id=room.id, language_code="en", text="Segment 4", created_at=t2)
    real_db.add_all([s1, s2, s3, s4])
    await real_db.flush()

    # Page 1: limit=2 returns s1 and s2, has_more=True, cursor bound to s2
    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", limit=2, db=real_db, token=object())
    assert [s["text"] for s in p1["segments"]] == ["Segment 1", "Segment 2 tied"]
    assert p1["has_more"] is True
    expected_cursor = f"{t1.isoformat()}_{s2.id}"
    assert p1["next_cursor"] == expected_cursor

    # Page 2 via next_cursor: continues after (t1, s2.id), returning s3 and s4 without dropping s3
    p2 = await api_v1.export_transcript(
        EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], limit=2, db=real_db, token=object()
    )
    assert [s["text"] for s in p2["segments"]] == ["Segment 3 tied", "Segment 4"]
    assert p2["has_more"] is False
    assert p2["next_cursor"] is None

    # Page 2 via explicit after and after_id yields identical continuation
    p2_explicit = await api_v1.export_transcript(
        EVENT_SLUG, room.id, "en", after=t1, after_id=s2.id, db=real_db, token=object()
    )
    assert [s["text"] for s in p2_explicit["segments"]] == ["Segment 3 tied", "Segment 4"]


async def _seed_minute_segments(db, count=4, *, translate_to=None):
    """One booth with `count` segments a minute apart, optionally translated."""
    event = await create_event(db, slug=EVENT_SLUG, display_name="Paged export")
    room = await create_room(db, event_id=event.id, display_name="Hall")
    await create_booth(db, event_id=event.id, room_id=room.id, language_code="en", language_name="English")
    start = datetime(2026, 10, 24, 9, 0, tzinfo=timezone.utc)
    segments = [
        TranscriptSegment(
            room_id=room.id, language_code="en", text=f"Segment {i}", created_at=start + timedelta(minutes=i)
        )
        for i in range(1, count + 1)
    ]
    db.add_all(segments)
    await db.flush()
    if translate_to:
        db.add_all(
            [
                TranscriptTranslation(
                    segment_id=segment.id,
                    language_code=translate_to,
                    text=f"Segmento {i}",
                    created_at=segment.created_at,
                )
                for i, segment in enumerate(segments, start=1)
            ]
        )
        await db.flush()
    return room, start


def _texts(page):
    return [segment["text"] for segment in page["segments"]]


@pytest.mark.anyio
@pytest.mark.parametrize("window", ["after", "start_time"])
async def test_export_cursor_continues_when_the_time_filter_is_repeated(real_db, window):
    """A client that keeps after/start_time while following next_cursor gets the next page (#1451)."""
    room, start = await _seed_minute_segments(real_db)
    query = {window: start, "limit": 2, "db": real_db, "token": object()}

    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", **query)
    p2 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], **query)

    assert _texts(p1) == ["Segment 1", "Segment 2"]
    assert _texts(p2) == ["Segment 3", "Segment 4"]
    assert p2["has_more"] is False
    assert p2["next_cursor"] is None


@pytest.mark.anyio
async def test_export_translation_cursor_continues_when_the_time_filter_is_repeated(real_db):
    room, start = await _seed_minute_segments(real_db, translate_to="es")
    query = {"after": start, "target_lang": "es", "limit": 2, "db": real_db, "token": object()}

    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", **query)
    p2 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], **query)

    assert _texts(p1) == ["Segmento 1", "Segmento 2"]
    assert _texts(p2) == ["Segmento 3", "Segmento 4"]
    assert p2["has_more"] is False


@pytest.mark.anyio
async def test_export_cursor_stays_inside_the_before_bound(real_db):
    room, start = await _seed_minute_segments(real_db, count=5)
    query = {"after": start, "before": start + timedelta(minutes=4), "limit": 2, "db": real_db, "token": object()}

    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", **query)
    p2 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], **query)

    assert _texts(p1) == ["Segment 1", "Segment 2"]
    assert _texts(p2) == ["Segment 3"]
    assert p2["has_more"] is False


@pytest.mark.anyio
async def test_export_ignores_a_cursor_from_before_the_window(real_db):
    """A stale cursor cannot move the start of the window back before after/start_time."""
    room, start = await _seed_minute_segments(real_db)
    first = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", limit=1, db=real_db, token=object())

    page = await api_v1.export_transcript(
        EVENT_SLUG,
        room.id,
        "en",
        after=start + timedelta(minutes=2),
        cursor=first["next_cursor"],
        db=real_db,
        token=object(),
    )

    assert _texts(page) == ["Segment 3", "Segment 4"]


@pytest.mark.anyio
async def test_export_cursor_continues_when_after_and_after_id_are_repeated(real_db):
    """after, after_id and the cursor can all be sent together, and paging still moves forward."""
    room, start = await _seed_minute_segments(real_db)
    query = {"after": start, "after_id": 1, "limit": 2, "db": real_db, "token": object()}

    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", **query)
    p2 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], **query)

    assert _texts(p1) == ["Segment 1", "Segment 2"]
    assert _texts(p2) == ["Segment 3", "Segment 4"]
    assert p2["has_more"] is False


@pytest.mark.anyio
async def test_export_stale_cursor_keeps_after_and_after_id_in_effect(real_db):
    """With a cursor from before the window, after and its after_id tie-break still decide the first row."""
    room, start = await _seed_minute_segments(real_db)
    every = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", db=real_db, token=object())
    second = every["segments"][1]
    first = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", limit=1, db=real_db, token=object())

    page = await api_v1.export_transcript(
        EVENT_SLUG,
        room.id,
        "en",
        after=start + timedelta(minutes=2),
        after_id=second["id"],
        cursor=first["next_cursor"],
        db=real_db,
        token=object(),
    )

    assert _texts(page) == ["Segment 3", "Segment 4"]


async def _seed_tied_segments(db):
    """s1 at t1; s2, s3 and s4 tied at t2; s5 at t3. Returns the room, the times and the segment ids."""
    event = await create_event(db, slug=EVENT_SLUG, display_name="Tied export")
    room = await create_room(db, event_id=event.id, display_name="Hall")
    await create_booth(db, event_id=event.id, room_id=room.id, language_code="en", language_name="English")
    t1, t2, t3 = (datetime(2026, 10, 24, 9, minute, tzinfo=timezone.utc) for minute in (1, 2, 3))
    rows = [
        TranscriptSegment(room_id=room.id, language_code="en", text=f"S{n}", created_at=at)
        for n, at in enumerate((t1, t2, t2, t2, t3), start=1)
    ]
    db.add_all(rows)
    await db.flush()
    return room, (t1, t2, t3), [row.id for row in rows]


@pytest.mark.anyio
async def test_export_cursor_id_breaks_the_tie_when_after_is_repeated(real_db):
    """A page that ends inside a group of tied rows continues inside that group (cursor id applied)."""
    room, (t1, t2, t3), ids = await _seed_tied_segments(real_db)
    query = {"after": t1 - timedelta(minutes=1), "limit": 2, "db": real_db, "token": object()}

    p1 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", **query)
    p2 = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=p1["next_cursor"], **query)

    assert _texts(p1) == ["S1", "S2"]
    assert _texts(p2) == ["S3", "S4"]


@pytest.mark.anyio
async def test_export_after_id_breaks_the_tie_at_the_start_of_the_window(real_db):
    room, (t1, t2, t3), ids = await _seed_tied_segments(real_db)

    page = await api_v1.export_transcript(
        EVENT_SLUG, room.id, "en", after=t2, after_id=ids[1], db=real_db, token=object()
    )

    assert _texts(page) == ["S3", "S4", "S5"]


@pytest.mark.anyio
@pytest.mark.parametrize("window", ["after", "start_time"])
@pytest.mark.parametrize("cursor_format", ["timestamp", "id-only"])
async def test_export_cursor_at_exclusive_start_does_not_include_tied_rows(real_db, window, cursor_format):
    room, (_, t2, _), ids = await _seed_tied_segments(real_db)
    cursor = f"{t2.isoformat()}_{ids[1]}" if cursor_format == "timestamp" else str(ids[1])

    page = await api_v1.export_transcript(
        EVENT_SLUG,
        room.id,
        "en",
        cursor=cursor,
        db=real_db,
        token=object(),
        **{window: t2},
    )

    assert _texts(page) == ["S5"]


@pytest.mark.anyio
@pytest.mark.parametrize(("after_row", "cursor_row"), [(2, 1), (1, 2)], ids=["cursor-behind", "cursor-ahead"])
async def test_export_cursor_at_the_start_instant_keeps_the_stricter_tie_break(real_db, after_row, cursor_row):
    """At the same instant as after, the later of after_id and the cursor id decides where the page starts."""
    room, (t1, t2, t3), ids = await _seed_tied_segments(real_db)

    page = await api_v1.export_transcript(
        EVENT_SLUG,
        room.id,
        "en",
        after=t2,
        after_id=ids[after_row],
        cursor=f"{t2.isoformat()}_{ids[cursor_row]}",
        db=real_db,
        token=object(),
    )

    # Rows 1 and 2 (S2 and S3) are both at t2, so the stricter tie-break is S3 in both cases.
    assert _texts(page) == ["S4", "S5"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_id",
    ["", "abc", "\u00b2", "\u2460", "0", "99999999999999999999", pytest.param("9" * 4301, id="4301-digits")],
)
async def test_export_ignores_a_cursor_whose_id_is_not_a_row_id(real_db, bad_id):
    """A cursor without a usable row id is ignored instead of skipping rows or failing the request."""
    room, (t1, t2, t3), ids = await _seed_tied_segments(real_db)

    page = await api_v1.export_transcript(
        EVENT_SLUG, room.id, "en", after=t1, cursor=f"{t2.isoformat()}_{bad_id}", db=real_db, token=object()
    )

    assert _texts(page) == ["S2", "S3", "S4", "S5"]


@pytest.mark.anyio
@pytest.mark.parametrize("bad_cursor", ["\u00b2", "99999999999999999999"])
async def test_export_ignores_an_id_only_cursor_that_is_not_a_row_id(real_db, bad_cursor):
    room, (t1, t2, t3), ids = await _seed_tied_segments(real_db)

    page = await api_v1.export_transcript(EVENT_SLUG, room.id, "en", cursor=bad_cursor, db=real_db, token=object())

    assert _texts(page) == ["S1", "S2", "S3", "S4", "S5"]


@pytest.mark.anyio
async def test_export_vtt_and_srt_headers_when_truncated(event):
    """Verify WebVTT and SRT responses expose X-Has-More and X-Next-Cursor headers when limited."""
    booth = SimpleNamespace(id=10, room_id=ROOM_ID, language_code="en")
    t0 = datetime(2026, 10, 24, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=5)
    segments = [
        SimpleNamespace(id=1, text="First cue", language_code="en", created_at=t0),
        SimpleNamespace(id=2, text="Second cue", language_code="en", created_at=t1),
    ]

    db_vtt = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res_vtt = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", format="vtt", limit=1, db=db_vtt, token=object()
    )
    assert res_vtt.headers.get("X-Has-More") == "true"
    assert res_vtt.headers.get("X-Next-Cursor") == f"{t0.isoformat()}_1"
    assert "First cue" in res_vtt.body.decode("utf-8")
    assert "Second cue" not in res_vtt.body.decode("utf-8")

    db_srt = _db(_result(first=event), _result(first=booth), _result(all_=segments))
    res_srt = await api_v1.export_transcript(
        EVENT_SLUG, ROOM_ID, "en", format="srt", limit=1, db=db_srt, token=object()
    )
    assert res_srt.headers.get("X-Has-More") == "true"
    assert res_srt.headers.get("X-Next-Cursor") == f"{t0.isoformat()}_1"
    assert "First cue" in res_srt.body.decode("utf-8")
    assert "Second cue" not in res_srt.body.decode("utf-8")


# ── start ─────────────────────────────────────────────────────────────────────


async def _booth_for_start(session, *, provider="local", enabled=True):
    """Create an event, a room and an English booth with transcription settings."""
    event = await create_event(session, slug=EVENT_SLUG, display_name="PyCon 2026")
    room = await create_room(session, event_id=event.id, display_name="Hall A")
    booth = await create_booth(session, event_id=event.id, room_id=room.id, language_code="en", language_name="English")
    booth.transcription_enabled = enabled
    booth.transcription_provider = provider
    booth.transcription_model = "tiny"
    await session.flush()
    return event, room


@pytest.mark.anyio
async def test_start_runs_the_worker_with_the_booth_settings(real_db):
    """Start used to look the booth id up in the in-memory registry and call the
    worker with two of its arguments, so every request was a 500."""
    _, room = await _booth_for_start(real_db)
    worker = AsyncMock(return_value=True)

    with patch.object(api_v1, "start_transcription_worker", worker):
        response = await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    booth_id = f"{EVENT_SLUG}-{room.id}-en"
    assert response == {"status": "started", "booth_id": booth_id, "provider": "local", "model": "tiny"}
    worker.assert_awaited_once()
    args, kwargs = worker.call_args
    assert len(args) == 7
    assert args[:3] == (EVENT_SLUG, "en", booth_id)
    assert args[3] is api_v1.broadcast_transcription
    assert args[4:6] == ("local", "tiny")
    # Local Whisper needs no key.
    assert args[6].get_key() is None
    assert kwargs == {"room_id": room.id}


@pytest.mark.anyio
async def test_start_for_a_booth_in_another_room_is_a_404(real_db):
    event, _ = await _booth_for_start(real_db)
    other_room = await create_room(real_db, event_id=event.id, display_name="Hall B")
    worker = AsyncMock(return_value=True)

    with patch.object(api_v1, "start_transcription_worker", worker):
        with pytest.raises(HTTPException) as exc:
            await api_v1.start_transcription(EVENT_SLUG, other_room.id, "en", db=real_db, token=object())

    assert exc.value.status_code == 404
    worker.assert_not_awaited()


@pytest.mark.anyio
async def test_start_does_not_run_a_worker_when_transcription_is_disabled(real_db):
    _, room = await _booth_for_start(real_db, enabled=False)
    worker = AsyncMock(return_value=True)

    with patch.object(api_v1, "start_transcription_worker", worker):
        response = await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    assert response["status"] == "disabled"
    worker.assert_not_awaited()


@pytest.mark.anyio
async def test_start_does_not_run_a_worker_for_the_provider_none(real_db):
    """The worker would run local Whisper for "none", the provider of a booth without captions."""
    _, room = await _booth_for_start(real_db, provider="none")
    worker = AsyncMock(return_value=True)

    with patch.object(api_v1, "start_transcription_worker", worker):
        response = await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    assert response["status"] == "disabled"
    worker.assert_not_awaited()


@pytest.mark.anyio
async def test_start_reports_the_settings_of_a_worker_already_running(real_db):
    """A running worker keeps its settings, so the answer gives those, not the saved ones."""
    _, room = await _booth_for_start(real_db)
    booth_id = f"{EVENT_SLUG}-{room.id}-en"
    active_workers[booth_id] = SimpleNamespace(state=State.RUNNING, provider_name="local", model_size="base")
    worker = AsyncMock(return_value=False)

    try:
        with patch.object(api_v1, "start_transcription_worker", worker):
            response = await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())
    finally:
        active_workers.pop(booth_id, None)

    assert response == {"status": "already_running", "booth_id": booth_id, "provider": "local", "model": "base"}


@pytest.mark.anyio
async def test_start_does_not_wait_for_a_worker_that_is_stopping(real_db):
    """Waiting would hold the event's write lock while the old worker's cleanup needs it."""
    _, room = await _booth_for_start(real_db)
    booth_id = f"{EVENT_SLUG}-{room.id}-en"
    still_running = MagicMock()
    still_running.done.return_value = False
    active_workers[booth_id] = SimpleNamespace(state=State.STOPPING, task=still_running)
    worker = AsyncMock(return_value=True)

    try:
        with patch.object(api_v1, "start_transcription_worker", worker), pytest.raises(HTTPException) as exc:
            await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())
    finally:
        active_workers.pop(booth_id, None)

    assert exc.value.status_code == 409
    worker.assert_not_awaited()


@pytest.mark.anyio
async def test_start_with_an_external_provider_needs_the_event_to_allow_it(real_db):
    _, room = await _booth_for_start(real_db, provider="openai")
    worker = AsyncMock(return_value=True)

    with patch.object(api_v1, "start_transcription_worker", worker):
        with pytest.raises(HTTPException) as exc:
            await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    assert exc.value.status_code == 400
    assert exc.value.detail == "External API transcription is disabled for this event."
    worker.assert_not_awaited()


@pytest.mark.anyio
async def test_start_at_worker_capacity_is_a_429(real_db):
    _, room = await _booth_for_start(real_db)
    worker = AsyncMock(
        side_effect=WorkerCapacityError("System at maximum capacity (1 concurrent transcription booths).")
    )

    with patch.object(api_v1, "start_transcription_worker", worker):
        with pytest.raises(HTTPException) as exc:
            await api_v1.start_transcription(EVENT_SLUG, room.id, "en", db=real_db, token=object())

    assert exc.value.status_code == 429


def _cue_spans_ms(body: str) -> list[tuple[int, int]]:
    """Return (start_ms, end_ms) for every "start --> end" line in a VTT or SRT body."""

    def to_ms(stamp: str) -> int:
        hms, ms = stamp.replace(",", ".").split(".")
        h, m, sec = (int(x) for x in hms.split(":"))
        return ((h * 60 + m) * 60 + sec) * 1000 + int(ms)

    spans = []
    for line in body.splitlines():
        if " --> " in line:
            start, end = line.split(" --> ")
            spans.append((to_ms(start), to_ms(end)))
    return spans


@pytest.mark.parametrize("serialize", [api_v1._to_vtt, api_v1._to_srt])
@pytest.mark.parametrize(
    "offsets",
    [
        [0.0, 0.0004],  # next line starts less than 1 ms later: both ends round to 0 ms
        [0.0004, 0.0009],  # sub-millisecond gap that straddles a rounding boundary
        [0.0, 0.0],  # two lines with the same timestamp
        [0.0, 0.0004, 0.0005, 7.0],  # a run of tiny gaps followed by a normal one
    ],
)
def test_export_cues_always_end_after_they_start(serialize, offsets):
    """Strict subtitle players drop a cue whose end is not after its start."""
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
    items = [
        SimpleNamespace(created_at=origin + timedelta(seconds=offset), text=f"line {i}")
        for i, offset in enumerate(offsets)
    ]

    spans = _cue_spans_ms(serialize(items, origin))

    assert len(spans) == len(items)
    assert all(end > start for start, end in spans), spans


@pytest.mark.parametrize(
    ("offsets", "expected"),
    [
        # 100 us apart: the earlier cue gets 1 ms, the next keeps its own start and the usual 5 s
        ([0.0, 0.0001], ["00:00:00.000 --> 00:00:00.001", "00:00:00.000 --> 00:00:05.000"]),
        # 600 us and 1400 us both round to 1 ms; only the earlier cue's end moves, and by 1 ms
        (
            [0.0, 0.0006, 0.0014],
            [
                "00:00:00.000 --> 00:00:00.001",
                "00:00:00.001 --> 00:00:00.002",
                "00:00:00.001 --> 00:00:05.001",
            ],
        ),
        # identical timestamps already had a positive duration (5 s), and that stays as it was
        ([0.0, 0.0], ["00:00:00.000 --> 00:00:05.000", "00:00:00.000 --> 00:00:05.000"]),
        # segments 1 ms or more apart keep the existing timing
        ([0.0, 2.0], ["00:00:00.000 --> 00:00:02.000", "00:00:02.000 --> 00:00:07.000"]),
    ],
)
def test_export_cue_times_match_the_issue_examples(offsets, expected):
    """Exact VTT and SRT cue times, so a change to the timing rules shows up in review."""
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
    items = [
        SimpleNamespace(created_at=origin + timedelta(seconds=offset), text=f"line {i}")
        for i, offset in enumerate(offsets)
    ]

    vtt = [line for line in api_v1._to_vtt(items, origin).splitlines() if "-->" in line]
    srt = [line for line in api_v1._to_srt(items, origin).splitlines() if "-->" in line]

    assert vtt == expected
    assert srt == [line.replace(".", ",") for line in expected]
