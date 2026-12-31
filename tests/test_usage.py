"""Usage per event: transcription, translation, AI voice and listening (#1166)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import csv
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, OperationalError

from fastapi_app import app
from portal import usage
from portal.auth import create_user_token
from portal.database import (
    configure,
    create_event,
    create_room,
    create_user,
    dispose,
    get_session,
    init_db,
    set_event_membership,
)
from portal.models import Event, Room, UsageRecord
from portal.roles import EVENT_OWNER, ROOM_COORDINATOR
from portal.transcription import worker as transcription_worker
from portal.transcription.process import FfmpegProcess
from portal.transcription.providers.base import ProviderConfig, TranscriptionProvider
from portal.translations import worker as translation_worker
from portal.translations.engine import EngineKind, TranslationEngine
from portal.translations.worker import TranslationWorker, _ResolvedTranslation
from portal.tts import worker as tts_worker
from portal.tts.constants import get_deepgram_voice_for_language
from portal.tts.providers.base import TTSProvider
from portal.tts.providers.deepgram import DeepgramTTSProvider
from portal.tts.providers.elevenlabs import ElevenLabsTTSProvider
from portal.websockets.manager import TTSConnectionManager
from portal.workspace_routing import workspace_to_admin_path

os.environ["BOOTH_ACCESS_TOKEN"] = ""

T0 = datetime(2026, 11, 10, 9, 15, tzinfo=timezone.utc)
HOUR = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def meter(clock, monkeypatch):
    fresh = usage.UsageMeter(clock=clock)
    monkeypatch.setattr(usage, "meter", fresh)
    return fresh


def counts(meter: usage.UsageMeter) -> dict[tuple, float]:
    return {
        (key.service, key.provider, key.model, key.language_code, key.room_id): amount
        for key, amount in meter.pending().items()
    }


# ── Meter (memory only) ───────────────────────────────────────────────────────


def test_counts_add_up_per_hour_and_ignore_what_cannot_be_reported(meter, clock):
    where = {"event_slug": "conf", "room_id": 1, "provider": "local", "model": "tiny", "language_code": "en"}
    meter.record(usage.TRANSCRIPTION, 1.5, **where)
    meter.record(usage.TRANSCRIPTION, 2.5, **where)
    clock.advance(3600)
    meter.record(usage.TRANSCRIPTION, 4.0, **where)
    for bad in (0, -1, float("nan"), float("inf")):
        meter.record(usage.TRANSCRIPTION, bad, **where)
    meter.record(usage.TRANSCRIPTION, 9.0, room_id=1)  # no event named: nothing to report under

    pending = meter.pending()
    assert sorted((key.period_start, amount) for key, amount in pending.items()) == [
        (HOUR, 4.0),
        (HOUR + timedelta(hours=1), 4.0),
    ]


def test_an_event_id_wins_over_a_slug_and_long_values_are_cut_to_the_column(meter):
    meter.record(
        usage.TRANSLATION,
        5,
        event_id=3,
        event_slug="ignored",
        provider="p" * 50,
        model="m" * 150,
        language_code="x" * 20,
    )
    (key,) = meter.pending()
    assert (key.event_id, key.event_slug) == (3, None)
    assert (len(key.provider), len(key.model), len(key.language_code)) == (32, 100, 10)


def test_a_room_id_no_room_can_have_is_not_counted(meter):
    # A listener's AI translation URL carries any number; on Postgres a too-big id would fail every save.
    for room_id in (0, -4, 2**31, 10**20):
        meter.record(usage.LISTENING, 15, event_slug="conf", room_id=room_id, provider=usage.AI_TRANSLATION)
    meter.record(usage.LISTENING, 15, event_slug="conf", room_id=2**31 - 1, provider=usage.AI_TRANSLATION)
    assert [key.room_id for key in meter.pending()] == [2**31 - 1]


def test_recording_never_touches_the_database(meter, monkeypatch):
    def no_database(*args, **kwargs):
        raise AssertionError("record() opened a database session")

    monkeypatch.setattr(usage, "get_session", no_database)
    for _ in range(1000):
        meter.record(usage.TRANSCRIPTION, 0.128, event_slug="conf", room_id=1)
    assert sum(meter.pending().values()) == pytest.approx(128.0)


def test_counters_are_capped_while_they_cannot_be_saved(meter, monkeypatch, caplog):
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 2)
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        for code in ("de", "fr", "es", "it"):
            meter.record(usage.TRANSLATION, 10, event_id=1, language_code=code)
        meter.record(usage.TRANSLATION, 10, event_id=1, language_code="de")  # an existing counter still adds up
    assert sorted((key.language_code, amount) for key, amount in meter.pending().items()) == [("de", 20), ("fr", 10)]
    assert caplog.text.count("usage_counters_full") == 1


# ── Saving ────────────────────────────────────────────────────────────────────


@pytest.fixture
async def db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


@pytest.fixture
async def event_setup(db):
    async with get_session() as session:
        event = await create_event(session, slug="conf", display_name="Conf 2026")
        other = await create_event(session, slug="other", display_name="Other")
        room = await create_room(session, event_id=event.id, display_name="Main hall")
        side = await create_room(session, event_id=event.id, display_name="=SUM(A1:A9)")
        owner = await create_user(session, email="owner@example.com", display_name="Owner", can_host=True)
        coordinator = await create_user(session, email="coord@example.com", display_name="Coord")
        stranger = await create_user(session, email="stranger@example.com", display_name="Stranger")
        admin = await create_user(session, email="admin@example.com", display_name="Admin", is_admin=True)
        await set_event_membership(session, user_id=owner.id, event_id=event.id, role=EVENT_OWNER)
        await set_event_membership(session, user_id=coordinator.id, event_id=event.id, role=ROOM_COORDINATOR)
        return {
            "event": event.id,
            "other": other.id,
            "room": room.id,
            "side": side.id,
            "owner": owner.id,
            "coord": coordinator.id,
            "stranger": stranger.id,
            "admin": admin.id,
        }


async def saved() -> list[tuple]:
    async with get_session() as session:
        rows = (await session.execute(select(UsageRecord).order_by(UsageRecord.id))).scalars()
        return [
            (
                row.event_id,
                row.room_id,
                row.service,
                row.provider,
                row.model,
                row.language_code,
                row.unit,
                row.quantity,
                row.period_start.replace(tzinfo=timezone.utc),
            )
            for row in rows
        ]


@pytest.mark.anyio
async def test_flush_adds_to_one_row_per_hour(event_setup, meter, clock):
    e, room = event_setup["event"], event_setup["room"]
    where = {"event_slug": "conf", "room_id": room, "provider": "local", "model": "tiny", "language_code": "floor"}
    meter.record(usage.TRANSCRIPTION, 30, **where)
    assert await meter.flush() == 1
    meter.record(usage.TRANSCRIPTION, 12.5, **where)
    meter.record(usage.TRANSLATION, 40, event_id=e, room_id=room, provider="local", model="nllb", language_code="de")
    assert await meter.flush() == 2
    clock.advance(3600)
    meter.record(usage.TRANSCRIPTION, 5, **where)
    assert await meter.flush() == 1
    assert await meter.flush() == 0  # nothing new

    assert await saved() == [
        (e, room, "transcription", "local", "tiny", "floor", "seconds", 42.5, HOUR),
        (e, room, "translation", "local", "nllb", "de", "characters", 40.0, HOUR),
        (e, room, "transcription", "local", "tiny", "floor", "seconds", 5.0, HOUR + timedelta(hours=1)),
    ]


@pytest.mark.anyio
async def test_usage_without_a_room_or_for_a_deleted_event_is_handled(event_setup, meter):
    meter.record(usage.SPEECH, 3, event_id=event_setup["event"])
    meter.record(usage.SPEECH, 2, event_id=event_setup["event"])
    meter.record(usage.SPEECH, 7, event_id=9999)
    meter.record(usage.SPEECH, 7, event_slug="gone")
    assert await meter.flush() == 1
    meter.record(usage.SPEECH, 1, event_id=event_setup["event"])
    await meter.flush()
    rows = await saved()
    assert [(row[0], row[1], row[7]) for row in rows] == [(event_setup["event"], None, 6.0)]
    assert meter.pending() == {}, "usage of deleted events is dropped, not retried forever"


@pytest.mark.anyio
async def test_another_events_room_is_not_counted_for_this_event(event_setup, meter):
    async with get_session() as session:
        foreign = await create_room(session, event_id=event_setup["other"], display_name="Elsewhere")
    where = {"event_slug": "conf", "provider": usage.AI_TRANSLATION, "language_code": "de"}
    meter.record(usage.LISTENING, 30, room_id=foreign.id, **where)  # this event's link, another event's room
    meter.record(usage.LISTENING, 20, room_id=event_setup["room"], **where)
    meter.record(usage.LISTENING, 10, room_id=4321, **where)  # a room id that no room has, made up in the URL
    assert await meter.flush() == 1
    assert [(row[1], row[7]) for row in await saved()] == [(event_setup["room"], 20.0)]


@pytest.mark.anyio
async def test_saved_usage_of_a_room_stays_after_the_room_is_deleted(event_setup, meter):
    where = {"event_slug": "conf", "room_id": event_setup["side"], "provider": usage.WEBRTC, "language_code": "de"}
    meter.record(usage.LISTENING, 30, **where)
    assert await meter.flush() == 1
    async with get_session() as session:
        await session.execute(delete(Room).where(Room.id == event_setup["side"]))
    meter.record(usage.LISTENING, 5, **where)  # counted after the room went: no room to report it under
    assert await meter.flush() == 0
    assert [(row[1], row[7]) for row in await saved()] == [(event_setup["side"], 30.0)]


@pytest.mark.anyio
async def test_usage_without_a_room_has_one_row_per_bucket(event_setup):
    """Two NULL room ids are never equal in a unique index, so roomless rows need their own."""
    row = {
        "event_id": event_setup["event"],
        "room_id": None,
        "service": usage.SPEECH,
        "provider": "",
        "model": "",
        "language_code": "",
        "unit": "seconds",
        "quantity": 1.0,
        "period_start": HOUR,
        "updated_at": HOUR,
    }
    async with get_session() as session:
        session.add(UsageRecord(**row))
    with pytest.raises(IntegrityError):
        async with get_session() as session:
            session.add(UsageRecord(**row))
    async with get_session() as session:
        session.add(UsageRecord(**{**row, "room_id": event_setup["room"]}))
    assert len(await saved()) == 2


@pytest.mark.anyio
async def test_a_failed_save_is_logged_once_and_its_counts_are_kept(event_setup, meter, monkeypatch, caplog):
    real_save = usage.save_usage
    failures = 2

    async def flaky(batch, now):
        nonlocal failures
        if failures:
            failures -= 1
            # Something is counted while the failing save runs.
            meter.record(usage.LISTENERS, 1, event_slug="conf", room_id=1, provider=usage.WEBRTC)
            raise OperationalError("insert", {}, Exception("database is locked"))
        return await real_save(batch, now)

    monkeypatch.setattr(usage, "save_usage", flaky)
    meter.record(usage.LISTENERS, 1, event_slug="conf", room_id=1, provider=usage.WEBRTC)
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        assert await meter.flush() == 0
        assert await meter.flush() == 0
        assert await meter.flush() == 1
    assert [record.getMessage() for record in caplog.records].count("usage_flush_failed") == 1
    assert "usage_flush_failed recovered failures=2" in caplog.text
    assert [row[7] for row in await saved()] == [1.0]
    assert sum(meter.pending().values()) == 2
    assert await meter.flush() == 1
    assert [row[7] for row in await saved()] == [3.0]


@pytest.mark.anyio
async def test_a_stopped_worker_gets_its_usage_saved_soon_and_shutdown_saves_the_rest(event_setup, meter, monkeypatch):
    monkeypatch.setattr(usage, "FLUSH_SOON_SECS", 0)
    task = asyncio.create_task(meter.run(interval=3600))
    await asyncio.sleep(0)
    meter.record(usage.TRANSCRIPTION, 10, event_slug="conf")
    meter.request_flush()
    for _ in range(100):
        if await saved():
            break
        await asyncio.sleep(0.01)
    assert [row[7] for row in await saved()] == [10.0]

    meter.record(usage.TRANSCRIPTION, 5, event_slug="conf")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert [row[7] for row in await saved()] == [15.0]


@pytest.mark.anyio
async def test_shutdown_retries_a_failed_save(event_setup, meter, monkeypatch, caplog):
    monkeypatch.setattr(usage, "SHUTDOWN_RETRY_DELAY_SECS", 0)
    real_save = usage.save_usage
    calls = 0

    async def fails_once(batch, now):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("connection refused")
        return await real_save(batch, now)

    monkeypatch.setattr(usage, "save_usage", fails_once)
    task = asyncio.create_task(meter.run(interval=3600))
    await asyncio.sleep(0)
    meter.record(usage.SPEECH, 4, event_slug="conf")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls == 2
    assert [row[7] for row in await saved()] == [4.0]

    # A database that stays down is reported, with what could not be saved.
    monkeypatch.setattr(usage, "save_usage", AsyncMock(side_effect=OSError("down")))
    task = asyncio.create_task(meter.run(interval=3600))
    await asyncio.sleep(0)
    meter.record(usage.SPEECH, 4, event_slug="conf")
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert "usage_shutdown_flush_failed unsaved=1" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_shutdown_during_a_save_saves_that_batch_once(event_setup, meter, monkeypatch, save_fails):
    """The app stops while a save is under way: it finishes, so the batch is neither lost nor saved twice."""
    real_save = usage.save_usage
    started = asyncio.Event()

    async def save_then_wait(batch, now):
        if save_fails and not started.is_set():
            started.set()
            await asyncio.sleep(0.05)
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))
        written = await real_save(batch, now)
        started.set()
        await asyncio.sleep(0.05)  # committed; the reply is still on its way
        return written

    monkeypatch.setattr(usage, "save_usage", save_then_wait)
    task = asyncio.create_task(meter.run(interval=0.01))
    meter.record(usage.TRANSCRIPTION, 10, event_slug="conf")
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [row[7] for row in await saved()] == [10.0]


@pytest.mark.anyio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_a_report_counts_a_batch_being_saved_exactly_once(event_setup, meter, monkeypatch, save_fails):
    """While a save runs its batch is out of memory and not committed yet; a report waits for it."""
    real_save = usage.save_usage
    started = asyncio.Event()

    async def slow_save(batch, now):
        started.set()
        await asyncio.sleep(0.05)
        if save_fails:
            raise OperationalError("insert", {}, Exception("database is locked"))
        return await real_save(batch, now)

    monkeypatch.setattr(usage, "save_usage", slow_save)
    meter.record(usage.TRANSCRIPTION, 10, event_slug="conf")
    flush = asyncio.create_task(meter.flush())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with meter.settled():
            stored = sum(row[7] for row in await saved())
            unsaved = sum(meter.pending().values())
    finally:
        await flush
    assert stored + unsaved == 10.0
    assert (stored, unsaved) == ((0.0, 10.0) if save_fails else (10.0, 0.0))


@pytest.mark.anyio
async def test_the_loop_saves_every_interval(event_setup, meter):
    task = asyncio.create_task(meter.run(interval=0.01))
    meter.record(usage.TRANSCRIPTION, 10, event_slug="conf")
    try:
        for _ in range(100):
            if await saved():
                break
            await asyncio.sleep(0.01)
        assert [row[7] for row in await saved()] == [10.0], "saved by the loop, not the shutdown save"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_failed_save_keeps_one_retry_batch_and_one_pending_batch(meter, monkeypatch):
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)

    async def fails(batch, now):
        meter.record(usage.SPEECH, 1, event_id=1, language_code="fr")  # takes the only free place
        raise OSError("down")

    monkeypatch.setattr(usage, "save_usage", fails)
    meter.record(usage.SPEECH, 1, event_id=1, language_code="de")
    for _ in range(3):
        assert await meter.flush() == 0
    assert [(key.language_code, amount) for key, amount in meter.pending().items()] == [("de", 1), ("fr", 3)]


@pytest.mark.anyio
async def test_failed_flush_keeps_accepted_listening_when_another_service_records(meter, monkeypatch):
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    meter.record(usage.LISTENING, 10, event_id=1)

    async def fails(batch, now):
        meter.record(usage.SPEECH, 1, event_id=1)
        raise OSError("down")

    monkeypatch.setattr(usage, "save_usage", fails)
    assert await meter.flush() == 0
    assert [(key.service, amount) for key, amount in meter.pending().items()] == [
        (usage.LISTENING, 10),
        (usage.SPEECH, 1),
    ]


def test_record_repr():
    record = UsageRecord(event_id=1, service="speech", quantity=1.5)
    assert repr(record) == "<UsageRecord event=1 service='speech' quantity=1.5>"


@pytest.mark.anyio
async def test_the_app_starts_and_stops_the_usage_tasks(monkeypatch):
    import fastapi_app
    from portal import globals as portal_globals
    from portal import meeting_source, notifications, youtube_caption_sync
    from portal.globals import booths
    from portal.tts import demo_gen
    from portal.webhooks import worker as webhook_worker
    from portal.websockets import reaper
    from portal.websockets.manager import manager

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    for target, name in (
        (reaper, "session_reaper_loop"),
        (webhook_worker, "webhook_worker_loop"),
        (notifications, "notification_worker_loop"),
        (meeting_source, "reconcile_loop"),
        (booths.attendance, "run"),
    ):
        monkeypatch.setattr(target, name, idle)
    monkeypatch.setattr(demo_gen, "ensure_demo_generated", AsyncMock())
    # Startup wires these into shared objects; keep them out of the tests that run after this one.
    monkeypatch.setattr(manager, "set_membership_checker", MagicMock())
    monkeypatch.setattr(manager, "set_token_checker", MagicMock())
    monkeypatch.setattr(portal_globals, "shared_http_client", None)
    monkeypatch.setattr(youtube_caption_sync, "shutdown", AsyncMock())
    monkeypatch.setattr(fastapi_app.settings, "booth_state_recovery_enabled", False)
    monkeypatch.setattr(fastapi_app.settings, "program_ingest_enabled", False)
    monkeypatch.setattr(fastapi_app.settings, "youtube_oauth_client_id", "")
    monkeypatch.setattr(fastapi_app.settings, "debug", True)

    running = {}
    stopped = []

    def tracked(name):
        async def run(*args, **kwargs):
            running[name] = "running"
            try:
                await asyncio.Event().wait()
            finally:
                if name == "listening":
                    await asyncio.sleep(0)  # draining can suspend before the meter's final save
                stopped.append(name)
                running[name] = "stopped"

        return run

    monkeypatch.setattr(usage.meter, "run", tracked("meter"))
    monkeypatch.setattr(usage.ListeningSampler, "run", tracked("listening"))
    async with fastapi_app.app.router.lifespan_context(fastapi_app.app):
        await asyncio.sleep(0)
        assert running == {"meter": "running", "listening": "running"}
    assert running == {"meter": "stopped", "listening": "stopped"}
    assert stopped == ["listening", "meter"]


def test_request_flush_before_the_loop_starts_is_harmless():
    usage.UsageMeter().request_flush()


# ── Transcription ─────────────────────────────────────────────────────────────


def _reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


@pytest.mark.anyio
async def test_metered_process_counts_every_byte_read_as_audio():
    heard: list[float] = []
    process = SimpleNamespace(stdout=_reader(b"\0" * 40000), returncode=None, pid=42)
    metered = usage.MeteredProcess(process, 16000, heard.append)

    assert len(await metered.stdout.read(8000)) == 8000
    assert len(await metered.stdout.readexactly(16000)) == 16000
    with pytest.raises(asyncio.IncompleteReadError):
        await metered.stdout.readexactly(32000)  # only 16000 left: the last words still count
    assert await metered.stdout.read(10) == b""
    assert heard == [0.25, 0.5, 0.5]
    assert metered.pid == 42 and metered.returncode is None
    process.returncode = 0
    assert metered.returncode == 0, "the provider sees the process end"
    assert metered.stdout.at_eof()
    # Making the wrapper never touches the output: a process stand-in without one still works.
    bare = usage.MeteredProcess(SimpleNamespace(returncode=None), 16000, heard.append)
    assert bare.returncode is None


class _SilentProvider(TranscriptionProvider):
    sample_rate = 16000

    async def process_chunk(self, chunk, language_code, model_variant, config, booth_state=None):
        return ""


@pytest.mark.anyio
async def test_a_transcription_worker_counts_the_audio_its_provider_reads(meter, monkeypatch):
    monkeypatch.setitem(transcription_worker.PROVIDERS, "silent", _SilentProvider())
    monkeypatch.setattr(transcription_worker._wh_worker, "enqueue_webhook", AsyncMock())
    flushes = MagicMock()
    monkeypatch.setattr(meter, "request_flush", flushes)
    spawned = 0

    async def fake_aenter(self):
        nonlocal spawned
        spawned += 1
        # First run: 2 s of 16 kHz audio, then the stream ends. Later retries get nothing.
        # It closes its output but stays up until the worker stops it: a reader that checks
        # the exit code before its first read would find the process gone and read nothing.
        size = 64000 if spawned == 1 else 0
        self.process = await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            'head -c "$1" /dev/zero; exec sleep 30 >&-',
            "sh",
            str(size),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # as ffmpeg is started, so stopping the worker ends it
        )
        return self.process

    monkeypatch.setattr(FfmpegProcess, "__aenter__", fake_aenter)
    session = transcription_worker.TranscriptionWorkerSession(
        "conf", "floor", "conf-4-floor", AsyncMock(), "silent", "v1", ProviderConfig(api_key=None), room_id=4
    )
    session.start()
    for _ in range(300):
        if spawned >= 2:
            break
        await asyncio.sleep(0.01)
    session.stop()
    await session.wait_until_stopped()

    assert counts(meter) == {("transcription", "silent", "v1", "floor", 4): pytest.approx(2.0)}
    flushes.assert_called_once_with()


class _ProviderSocket:
    """A cloud provider's streaming connection: keeps the audio it is sent, ends when the stream does."""

    def __init__(self):
        self.audio = bytearray()
        self.closed = asyncio.Event()

    def connect(self, url, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, data):
        if isinstance(data, bytes):
            self.audio += data  # Deepgram: raw PCM
            return
        message = json.loads(data)
        if message.get("type") == "CloseStream":
            self.closed.set()
        encoded = message.get("audio") if message.get("type") == "input_audio_buffer.append" else None
        encoded = encoded or message.get("audio_base_64")  # OpenAI realtime, ElevenLabs
        if encoded:
            self.audio += base64.b64decode(encoded)

    async def recv(self):
        return json.dumps({"message_type": "session_started"})  # ElevenLabs opens a session first

    def __aiter__(self):
        return self._replies()

    async def _replies(self):
        await self.closed.wait()
        return
        yield


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["deepgram", "openai", "elevenlabs", "atlascloud"])
async def test_cloud_providers_are_counted_exactly_the_audio_they_are_sent(name, monkeypatch):
    """Each provider's real streaming code reads through the meter; what it sends is what is counted."""
    from portal.live_demo import AudioPipe
    from portal.transcription.providers import elevenlabs, openai

    provider = transcription_worker.PROVIDERS[name]
    socket = _ProviderSocket()
    monkeypatch.setattr(websockets, "connect", socket.connect)
    monkeypatch.setattr(openai, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(elevenlabs, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01)
    if name == "atlascloud":

        async def transcribe(chunk, *args, **kwargs):
            socket.audio += chunk  # one HTTP request per chunk
            return ""

        monkeypatch.setattr(provider, "process_chunk", transcribe)

    seconds = 3
    pipe = AudioPipe()
    pipe.write(b"\x10\x27" * provider.sample_rate * seconds)  # loud enough to count as speech
    pipe.close()
    heard: list[float] = []
    metered = usage.MeteredProcess(pipe, provider.sample_rate, heard.append)

    async def broadcast(*args):
        pass

    await asyncio.wait_for(
        provider.run_stream(metered, "en", "model", ProviderConfig(api_key="key"), broadcast, "conf-4-en", None), 5
    )
    assert len(socket.audio) == provider.sample_rate * 2 * seconds, "the provider was sent all the audio"
    assert sum(heard) == pytest.approx(seconds), "and exactly that much was counted"


def test_an_unknown_provider_is_counted_as_the_local_whisper_that_runs(meter):
    session = transcription_worker.TranscriptionWorkerSession(
        "conf", "en", "conf-4-en", AsyncMock(), "retired", "small", ProviderConfig(api_key=None), room_id=4
    )
    session._count_audio(3.0)
    assert counts(meter) == {("transcription", "local", "small", "en", 4): 3.0}


@pytest.mark.parametrize(
    ("provider", "saved_model", "streamed"),
    [
        ("openai", "gpt-4o-realtime-preview", "gpt-live-transcribe"),
        ("openai", "gpt-live-transcribe", "gpt-live-transcribe"),
        ("openai", "whisper-1", "whisper-1"),
        ("elevenlabs", "scribe_v2", "scribe_v2_realtime"),
        ("elevenlabs", "scribe_v2_realtime", "scribe_v2_realtime"),
        ("nvidia", "parakeet-ctc", "fn-parakeet"),
        ("nvidia", "parakeet-rnnt", "fn-parakeet"),
    ],
)
def test_audio_is_counted_under_the_model_that_streams_it(meter, monkeypatch, provider, saved_model, streamed):
    """A booth's saved model is not always what streams: a retired OpenAI model is replaced, ElevenLabs
    only streams its realtime model, and NVIDIA runs the server's function whatever the booth has saved."""
    monkeypatch.setattr(transcription_worker.settings, "nvidia_function_id", "fn-parakeet")
    session = transcription_worker.TranscriptionWorkerSession(
        "conf", "en", "conf-4-en", AsyncMock(), provider, saved_model, ProviderConfig(api_key=None), room_id=4
    )
    session._count_audio(3.0)
    assert counts(meter) == {("transcription", provider, streamed, "en", 4): 3.0}


# ── Translation ───────────────────────────────────────────────────────────────


class _Engine(TranslationEngine):
    kind = EngineKind.OPENAI_COMPATIBLE_LLM
    max_concurrency = 1

    def __init__(self):
        self.result: object = "Hallo"

    async def translate_text(self, source, target, text, context, *, model, api_key=None):
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == "slow":
            await asyncio.sleep(5)
        return self.result

    async def translate_batch(self, source, targets, texts, context, *, model, api_key=None):
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == "slow":
            await asyncio.sleep(5)
        if self.result == "fr fails":
            return [[None if target.code == "fr" else f"{text}:{target.code}" for target in targets] for text in texts]
        return [[f"{text}:{target.code}" for target in targets] for text in texts]


@pytest.fixture
def translation_env(meter, monkeypatch):
    engine = _Engine()
    monkeypatch.setitem(translation_worker.ENGINES, "openai", engine)
    monkeypatch.setattr(translation_worker, "SCHEDULERS", {})
    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: 0.05)
    monkeypatch.setattr("portal.websockets.manager.tts_manager.broadcast_bundle", AsyncMock())
    monkeypatch.setattr("portal.websockets.manager.tts_manager.has_listeners", lambda *args: False)
    monkeypatch.setattr("portal.websockets.manager.listener_manager.has_listeners", lambda *args: True)
    monkeypatch.setattr("portal.websockets.manager.listener_manager.broadcast", AsyncMock())
    worker = TranslationWorker(MagicMock())
    monkeypatch.setattr(worker, "_deliver_translation", AsyncMock())
    event = SimpleNamespace(id=5, slug="conf")
    room = SimpleNamespace(
        id=7, floor_ai_vocabulary_enabled=False, floor_ai_interpreter_persona=None, floor_ai_interpretation_style=None
    )
    return worker, engine, event, room


async def _translate(worker, event, room, provider="openai", text="Guten Morgen"):
    await worker._translate_and_broadcast(
        event,
        room,
        provider,
        "gpt-x",
        "key",
        "de",
        "German",
        "en",
        "English",
        1,
        text,
        "conf-7-floor",
        "u",
        1,
        target_booth_id="conf-7-de",
        recheck_audience=True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("result", ["Hallo", "", "slow"])
async def test_translation_counts_characters_the_engine_was_given(translation_env, result):
    worker, engine, event, room = translation_env
    engine.result = result  # answered, empty or timed out: the engine had the text each time
    await _translate(worker, event, room)
    assert counts(usage.meter) == {("translation", "openai", "gpt-x", "de", 7): 12}
    (key,) = usage.meter.pending()
    assert key.event_id == 5


@pytest.mark.anyio
async def test_failed_or_skipped_translations_are_not_counted(translation_env, monkeypatch):
    worker, engine, event, room = translation_env
    engine.result = RuntimeError("401 Unauthorized")
    await _translate(worker, event, room)
    # Providers catch their own errors (a 401, a missing key, a model the server no longer
    # offers) and return None, so None is a failed call too.
    engine.result = None
    await _translate(worker, event, room)
    await _translate(worker, event, room, provider="retired")

    monkeypatch.setattr("portal.websockets.manager.listener_manager.has_listeners", lambda *args: False)
    engine.result = "Hallo"
    await _translate(worker, event, room)  # nobody listens any more

    monkeypatch.setattr("portal.websockets.manager.listener_manager.has_listeners", lambda *args: True)
    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: None)
    await _translate(worker, event, room)  # the local model is still downloading
    assert usage.meter.pending() == {}


@pytest.mark.anyio
async def test_a_batch_counts_the_segment_once_per_target_language(translation_env, monkeypatch):
    worker, engine, event, room = translation_env
    langs = [SimpleNamespace(language_code=code, language_name=code) for code in ("en", "fr", "de")]
    job = _ResolvedTranslation(event, room, "openai", "gpt-x", "key", langs, "en", "English")
    targets = [
        translation_worker._BatchTarget("fr", "French", "conf-7-fr", True),
        translation_worker._BatchTarget("de", "German", "conf-7-de", True),
    ]
    await worker._translate_batch_and_broadcast(job, targets, 1, "Hello", "conf-7-floor", "u", 1)
    assert counts(usage.meter) == {
        ("translation", "openai", "gpt-x", "fr", 7): 5,
        ("translation", "openai", "gpt-x", "de", 7): 5,
    }

    usage.meter._pending.clear()
    engine.result = RuntimeError("boom")
    await worker._translate_batch_and_broadcast(job, targets, 1, "Hello", "conf-7-floor", "u", 1)
    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: None)
    engine.result = "Hallo"
    await worker._translate_batch_and_broadcast(job, targets, 1, "Hello", "conf-7-floor", "u", 1)
    assert usage.meter.pending() == {}, "failed and downloading batches are not counted"

    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: 12.0)
    engine.result = "fr fails"
    await worker._translate_batch_and_broadcast(job, targets, 1, "Hello", "conf-7-floor", "u", 1)
    assert counts(usage.meter) == {("translation", "openai", "gpt-x", "de", 7): 5}, "only targets that came back"


@pytest.mark.anyio
async def test_a_timed_out_local_batch_skips_languages_the_model_cannot_translate(translation_env, monkeypatch):
    """A room saved before #1186 can keep a language the local model lacks; the model never gets that one."""
    worker, engine, event, room = translation_env
    monkeypatch.setitem(translation_worker.ENGINES, "local", engine)
    engine.result = "slow"
    langs = [SimpleNamespace(language_code=code, language_name=code) for code in ("en", "fr", "la")]
    job = _ResolvedTranslation(event, room, "local", "gpt-x", None, langs, "en", "English")
    targets = [
        translation_worker._BatchTarget("fr", "French", "conf-7-fr", True),
        translation_worker._BatchTarget("la", "Latin", "conf-7-la", True),
    ]
    await worker._translate_batch_and_broadcast(job, targets, 1, "Hello", "conf-7-floor", "u", 1)
    assert counts(usage.meter) == {("translation", "local", "gpt-x", "fr", 7): 5}


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
async def test_a_translation_cancelled_while_the_engine_has_it_is_counted(translation_env, monkeypatch, batch):
    """The booth stops mid-call: the engine already had the text, as when the call times out."""
    worker, engine, event, room = translation_env
    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: 10.0)
    engine.result = "slow"
    if batch:
        langs = [SimpleNamespace(language_code=code, language_name=code) for code in ("en", "de")]
        job = _ResolvedTranslation(event, room, "openai", "gpt-x", "key", langs, "en", "English")
        target = translation_worker._BatchTarget("de", "German", "conf-7-de", True)
        call = worker._translate_batch_and_broadcast(job, [target], 1, "Guten Morgen", "conf-7-floor", "u", 1)
    else:
        call = _translate(worker, event, room)
    task = asyncio.create_task(call)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert counts(usage.meter) == {("translation", "openai", "gpt-x", "de", 7): 12}


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("outcome", ["answered", "failed", "raised"])
async def test_a_translation_cancelled_after_its_call_ended_is_counted_by_its_result(
    translation_env, monkeypatch, batch, outcome
):
    """The call has already ended when the booth stops: what it returned decides what is counted."""
    worker, engine, event, room = translation_env
    monkeypatch.setattr(translation_worker, "_inference_timeout", lambda *args: 10.0)
    task: asyncio.Task | None = None

    def end_call(answer: object) -> object:
        # The cancel runs before the worker resumes, so it lands once the call is done.
        asyncio.get_running_loop().call_soon(task.cancel)
        if outcome == "raised":
            raise RuntimeError("provider error")
        return answer if outcome == "answered" else None

    if batch:

        async def translate_batch(source, targets, texts, context, *, model, api_key=None):
            # French fails even when the call answers.
            return [[None if target.code == "fr" else end_call("x") for target in targets] for _ in texts]

        monkeypatch.setattr(engine, "translate_batch", translate_batch)
        langs = [SimpleNamespace(language_code=code, language_name=code) for code in ("en", "de", "fr")]
        job = _ResolvedTranslation(event, room, "openai", "gpt-x", "key", langs, "en", "English")
        targets = [
            translation_worker._BatchTarget("de", "German", "conf-7-de", True),
            translation_worker._BatchTarget("fr", "French", "conf-7-fr", True),
        ]
        call = worker._translate_batch_and_broadcast(job, targets, 1, "Guten Morgen", "conf-7-floor", "u", 1)
    else:

        async def call_llm(*args, **kwargs):
            return end_call("Hallo")

        monkeypatch.setattr(worker, "_call_llm", call_llm)
        call = _translate(worker, event, room)
    task = asyncio.create_task(call)
    with pytest.raises(asyncio.CancelledError):
        await task
    expected = {("translation", "openai", "gpt-x", "de", 7): 12} if outcome == "answered" else {}
    assert counts(usage.meter) == expected


# ── AI voice ──────────────────────────────────────────────────────────────────


class _Voice(TTSProvider):
    def __init__(self, audio: bytes):
        self.audio = audio

    async def synthesize_stream(self, text_chunks, language_code, voice, on_audio):
        async for _ in text_chunks:
            if self.audio:
                await on_audio(self.audio[: len(self.audio) // 2])
                await on_audio(self.audio[len(self.audio) // 2 :])


@pytest.mark.anyio
async def test_ai_voice_counts_seconds_of_audio_made(meter, monkeypatch):
    config = {
        "tts_provider": _Voice(b"\0" * 72000),
        "provider_name": "deepgram",
        "event_id": 5,
        "voice": "aura-2-thalia-en",
        "voice_languages": {"de"},
    }
    monkeypatch.setattr(tts_worker, "_load_config_cached", AsyncMock(return_value=config))
    audio = await tts_worker.synthesize(7, "Hallo", "de")
    assert len(audio) == 72000
    assert counts(meter) == {("speech", "deepgram", "aura-2-thalia-en", "de", 7): 1.5}

    usage.meter._pending.clear()
    assert await tts_worker.synthesize(7, "Hallo", "fr") is None  # a language that is not voiced
    config["tts_provider"] = _Voice(b"")
    assert await tts_worker.synthesize(7, "Hallo", "de") == b""
    assert meter.pending() == {}


class _BrokenVoice(TTSProvider):
    async def synthesize_stream(self, text_chunks, language_code, voice, on_audio):
        await on_audio(b"\0" * 48000)
        raise RuntimeError("stream closed")


@pytest.mark.anyio
async def test_ai_voice_made_before_a_stream_error_is_counted(meter, monkeypatch):
    config = {
        "tts_provider": _BrokenVoice(),
        "provider_name": "elevenlabs",
        "event_id": 5,
        "voice": "v1",
        "voice_languages": {"de"},
    }
    monkeypatch.setattr(tts_worker, "_load_config_cached", AsyncMock(return_value=config))
    with pytest.raises(RuntimeError, match="stream closed"):
        await tts_worker.synthesize(7, "Hallo", "de")
    assert counts(meter) == {("speech", "elevenlabs", "v1", "de", 7): 1.0}


@pytest.mark.anyio
async def test_ai_voice_is_counted_under_the_voice_the_provider_speaks_with(meter, monkeypatch):
    """The room's voice field is shared: Deepgram swaps a Supertonic preset for its own voice, ElevenLabs uses its id."""
    for provider in (DeepgramTTSProvider("key"), ElevenLabsTTSProvider("key", voice_id="v9")):
        monkeypatch.setattr(provider, "synthesize_stream", _Voice(b"\0" * 48000).synthesize_stream)
        config = {
            "tts_provider": provider,
            "provider_name": "x",
            "event_id": 5,
            "voice": "M1",
            "voice_languages": {"en"},
        }
        monkeypatch.setattr(tts_worker, "_load_config_cached", AsyncMock(return_value=config))
        await tts_worker.synthesize(7, "Hello", "en")
    assert counts(meter) == {
        ("speech", "x", get_deepgram_voice_for_language("en"), "en", 7): 1.0,
        ("speech", "x", "v9", "en", 7): 1.0,
    }


@pytest.mark.anyio
async def test_voice_settings_carry_the_event_and_provider_for_usage(db):
    async with get_session() as session:
        event = await create_event(session, slug="conf", display_name="Conf")
        room = await create_room(session, event_id=event.id, display_name="Main")
        room = await session.get(Room, room.id)
        room.floor_translation_enabled = True
        room.floor_tts_enabled = True
        room.floor_tts_provider = "supertonic"
    config = await tts_worker._load_config(room.id)
    assert (config["event_id"], config["provider_name"]) == (event.id, "supertonic")


# ── Listening ─────────────────────────────────────────────────────────────────


def _session(**overrides):
    item = {
        "id": "8f0f7a6e-0000-4000-8000-000000000001",
        "created": "2026-11-10T09:15:00.123456789Z",
        "state": "read",
        "path": "conf/4/de",
        "query": "",
        "peerConnectionEstablished": True,
    }
    item.update(overrides)
    return item


def test_only_listeners_on_booth_channels_are_counted():
    session_id, created, channel = usage.listener_session(_session())
    assert session_id == "8f0f7a6e-0000-4000-8000-000000000001"
    assert created == datetime(2026, 11, 10, 9, 15, 0, 123456, tzinfo=timezone.utc)
    assert channel == usage._Channel("conf", 4, "de", usage.WEBRTC)
    assert usage.listener_session(_session(path="conf-2026/12/floor"))[2].language_code == "floor"
    assert usage.listener_session(_session(created="2026-11-10T14:45:00+05:30"))[1] == T0

    not_listeners = [
        _session(state="publish"),  # the interpreter's own microphone
        _session(peerConnectionEstablished=False),  # still connecting
        _session(query="monitor=1"),  # interpreter or Mission Control listening in
        _session(query="token=abc&monitor=1"),
        _session(path="conf/4/de/extra"),
        _session(path="conf/abc/de"),
        _session(path="conf/4/english"),
        _session(path="Conf/4/de"),
        _session(path=None),
        _session(created="yesterday"),
        _session(created=None),
        _session(id=""),
        _session(id=7),
        "not a session",
        None,
    ]
    assert [usage.listener_session(item) for item in not_listeners] == [None] * len(not_listeners)
    assert usage.listener_session(_session(query="monitor=0")) is not None
    assert usage.listener_session(_session(query="monitoring=1")) is not None
    assert usage.listener_session(_session(query=123)) is not None, "a malformed query is no monitor mark"


def _whep(session_id: str, created: datetime, path: str = "conf/4/de") -> dict:
    return _session(id=session_id, created=created.isoformat(), path=path)


@pytest.fixture
def sampler(meter, clock, monkeypatch):
    monkeypatch.setattr(usage.settings, "mediamtx_api_base", "http://mediamtx:9997")
    live: list = []
    monkeypatch.setattr(usage, "whep_sessions", AsyncMock(side_effect=lambda: list(live)))
    return usage.ListeningSampler(meter, clock=clock), live


def listening(meter) -> dict[tuple, float]:
    return {
        (key.service, key.provider, key.language_code, key.room_id): round(amount, 3)
        for key, amount in meter.pending().items()
    }


@pytest.mark.anyio
async def test_listening_time_is_credited_between_samples(sampler, clock, meter):
    sampler, live = sampler
    before = _whep("old", T0 - timedelta(minutes=30))  # connected before this portal started
    live.append(before)
    clock.advance(10)
    live.append(_whep("new", T0 + timedelta(seconds=4), path="conf/4/floor"))
    await sampler.sample()
    assert listening(meter) == {
        ("listening", "webrtc", "de", 4): 10.0,  # from when sampling started, not from 30 minutes ago
        ("listening", "webrtc", "floor", 4): 6.0,
        ("listeners", "webrtc", "floor", 4): 1,  # the earlier connection was counted by the last run
    }

    clock.advance(15)
    live.remove(before)
    await sampler.sample()
    clock.advance(15)
    await sampler.sample()
    assert listening(meter) == {
        ("listening", "webrtc", "de", 4): 10.0,
        ("listening", "webrtc", "floor", 4): 36.0,
        ("listeners", "webrtc", "floor", 4): 1,
    }
    (key,) = {key for key in meter.pending() if key.language_code == "floor"} - {
        key for key in meter.pending() if key.service == usage.LISTENERS
    }
    assert key.event_slug == "conf"


@pytest.mark.anyio
async def test_a_session_listed_twice_in_one_sample_is_credited_once(sampler, clock, meter):
    """MediaMTX pages its list with separate requests, so a session can show up on two pages."""
    sampler, live = sampler
    session = _whep("a", T0 + timedelta(seconds=4))
    live.extend([session, session])
    clock.advance(10)
    await sampler.sample()
    assert listening(meter) == {("listening", "webrtc", "de", 4): 6.0, ("listeners", "webrtc", "de", 4): 1}


@pytest.mark.anyio
async def test_a_session_missing_from_one_sample_is_not_credited_twice(sampler, clock, meter):
    """Pages are separate requests: when others leave, a session can move onto a page already read."""
    sampler, live = sampler
    session = _whep("a", T0 + timedelta(seconds=4))
    live.append(session)
    clock.advance(10)
    await sampler.sample()
    clock.advance(15)
    live.clear()
    await sampler.sample()  # missed this time
    clock.advance(15)
    live.append(session)
    await sampler.sample()
    assert listening(meter) == {("listening", "webrtc", "de", 4): 36.0, ("listeners", "webrtc", "de", 4): 1}

    live.clear()
    for _ in range(2):  # gone for two samples: it ended, and is forgotten
        clock.advance(15)
        await sampler.sample()
    assert sampler._webrtc == {}


@pytest.mark.anyio
async def test_a_failed_sample_is_logged_once_and_the_gap_is_credited_after(sampler, clock, meter, caplog):
    sampler, live = sampler
    live.append(_whep("a", T0))
    await sampler.sample()
    usage.whep_sessions.side_effect = httpx.ConnectError("refused")
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        for _ in range(3):
            clock.advance(15)
            await sampler.sample()
        usage.whep_sessions.side_effect = lambda: list(live)
        clock.advance(15)
        await sampler.sample()
    assert caplog.text.count("usage_listening_sample_failed") == 2  # the outage and its recovery
    assert listening(meter)[("listening", "webrtc", "de", 4)] == 60.0, "the session stayed connected throughout"


@pytest.mark.anyio
@pytest.mark.parametrize("seconds_after_boundary", [0, 5])
async def test_listening_sample_splits_at_utc_hour(sampler, clock, meter, seconds_after_boundary):
    tracker, live = sampler
    boundary = HOUR + timedelta(hours=1)
    clock.now = boundary - timedelta(seconds=10)
    live.append(_whep("listener", clock.now))
    await tracker.sample()
    clock.now = boundary + timedelta(seconds=seconds_after_boundary)
    await tracker.sample()

    actual = {key.period_start: value for key, value in meter.pending().items() if key.service == usage.LISTENING}
    expected = {HOUR: 10}
    if seconds_after_boundary:
        expected[boundary] = seconds_after_boundary
    assert actual == expected
    assert sum(actual.values()) == 10 + seconds_after_boundary


@pytest.mark.anyio
@pytest.mark.parametrize("persisted", [False, True], ids=["pending", "flushed"])
async def test_listening_usage_csv_splits_poll_recovery_at_utc_midnight(event_setup, sampler, clock, meter, persisted):
    tracker, live = sampler
    midnight = datetime(2026, 11, 11, tzinfo=timezone.utc)
    clock.now = midnight - timedelta(minutes=2)
    live.append(_whep("listener", clock.now, f"conf/{event_setup['room']}/de"))
    await tracker.sample()

    usage.whep_sessions.side_effect = httpx.ConnectError("MediaMTX unavailable")
    for _ in range(8):
        clock.advance(15)
        await tracker.sample()
    assert not any(key.service == usage.LISTENING for key in meter.pending())

    usage.whep_sessions.side_effect = lambda: list(live)
    clock.advance(15)
    await tracker.sample()
    assert sum(value for key, value in meter.pending().items() if key.service == usage.LISTENING) == 135
    assert sum(value for key, value in meter.pending().items() if key.service == usage.LISTENERS) == 1
    if persisted:
        await meter.flush()
        assert not meter.pending()

    async with client() as http:
        response = await http.get(
            f"/workspace/events/{event_setup['event']}/usage/export",
            params={"start": "2026-11-10", "end": "2026-11-11"},
            cookies=cookies(event_setup["owner"], "owner@example.com"),
        )
    assert response.status_code == 200
    rows = csv.DictReader(response.text.lstrip("\ufeff").splitlines())
    actual = [(row["Date (UTC)"], row["Amount"]) for row in rows if row["Service"] == "Listening"]
    assert actual == [("2026-11-10", "2.00"), ("2026-11-11", "0.25")]


@pytest.mark.anyio
async def test_mediamtx_clock_ahead_of_the_portal_never_credits_negative_time(sampler, clock, meter):
    sampler, live = sampler
    live.append(_whep("a", T0 + timedelta(seconds=30)))
    await sampler.sample()
    assert listening(meter) == {("listeners", "webrtc", "de", 4): 1}
    clock.advance(45)
    await sampler.sample()
    assert listening(meter)[("listening", "webrtc", "de", 4)] == 15.0


@pytest.mark.anyio
async def test_ai_translation_listeners_are_counted_from_their_sockets(sampler, clock, meter, monkeypatch):
    sampler, _ = sampler
    monkeypatch.setattr(usage.settings, "mediamtx_api_base", "")
    ws = object()
    subscribed = [(ws, 4, "DE", "conf-4-floor", T0 + timedelta(seconds=5))]
    clock.advance(20)
    await sampler.sample(subscribed)
    clock.advance(15)
    await sampler.sample(subscribed)
    await sampler.sample([(object(), 4, "fr", "not a booth", T0)])
    assert listening(meter) == {
        ("listening", "ai_translation", "de", 4): 30.0,
        ("listeners", "ai_translation", "de", 4): 1,
    }
    usage.whep_sessions.assert_not_awaited()  # no MediaMTX configured


@pytest.mark.anyio
async def test_whep_sessions_reads_every_page(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"pageCount": 2, "itemCount": 3, "items": [{"id": str(page)}] * (2 - page)})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(usage, "get_http_client", lambda: client)
    monkeypatch.setattr(usage.settings, "mediamtx_api_base", "http://mediamtx:9997")
    assert await usage.whep_sessions() == [{"id": "0"}, {"id": "0"}, {"id": "1"}]
    assert seen == [{"itemsPerPage": "1000", "page": "0"}, {"itemsPerPage": "1000", "page": "1"}]

    for body in ({"items": "nope"}, ["items"], {"pageCount": "x", "items": []}):
        monkeypatch.setattr(
            usage,
            "get_http_client",
            lambda body=body: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
            ),
        )
        with pytest.raises(ValueError):
            await usage.whep_sessions()
    monkeypatch.setattr(
        usage,
        "get_http_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"pageCount": 0, "items": []}))
        ),
    )
    assert await usage.whep_sessions() == []


@pytest.mark.anyio
async def test_a_mediamtx_error_does_not_stop_sampling(meter, clock, monkeypatch, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(usage, "get_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(usage.settings, "mediamtx_api_base", "http://mediamtx:9997")
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        await usage.ListeningSampler(meter, clock=clock).sample()
    assert "usage_listening_sample_failed" in caplog.text


@pytest.mark.anyio
async def test_a_malformed_mediamtx_url_does_not_stop_sampling(meter, clock, monkeypatch, caplog):
    # httpx raises InvalidURL, which is not an httpx.HTTPError, while building the request.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"pageCount": 0, "items": []})

    monkeypatch.setattr(usage, "get_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(usage.settings, "mediamtx_api_base", "http://mediamtx:abc")
    with caplog.at_level(logging.WARNING, logger="portal.usage"):
        await usage.ListeningSampler(meter, clock=clock).sample()
    assert "usage_listening_sample_failed" in caplog.text


@pytest.mark.anyio
async def test_the_sampler_loop_reads_the_ai_translation_sockets(meter, monkeypatch):
    calls = []
    sampler = usage.ListeningSampler(meter)

    async def sample(subscriptions):
        calls.append(subscriptions)
        raise asyncio.CancelledError

    monkeypatch.setattr(sampler, "sample", sample)
    monkeypatch.setattr("portal.websockets.manager.tts_manager.subscriptions", lambda: ["socket"])
    with pytest.raises(asyncio.CancelledError):
        await sampler.run(interval=0)
    assert calls == [["socket"]]


def test_tts_sockets_remember_what_they_listen_to_and_since_when():
    manager = TTSConnectionManager()
    ws, other = object(), object()
    manager.add(ws, 4, "de", "conf-4-floor")
    manager.add(other, 4, "fr", "conf-4-floor")
    (first, room, code, booth, since), _ = manager.subscriptions()
    assert (first, room, code, booth) == (ws, 4, "de", "conf-4-floor")
    assert abs((datetime.now(tz=timezone.utc) - since).total_seconds()) < 5
    manager.remove(ws, 4, "de", "conf-4-floor")
    assert [entry[0] for entry in manager.subscriptions()] == [other]


# ── Page and CSV ──────────────────────────────────────────────────────────────


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def cookies(user_id, email):
    return {"user_token": create_user_token(user_id=user_id, email=email)}


async def _seed(event_setup):
    """Two days of saved usage, plus counters from this hour not saved yet."""
    e, room, side = event_setup["event"], event_setup["room"], event_setup["side"]
    day1 = datetime(2026, 11, 10, 9, tzinfo=timezone.utc)
    day2 = datetime(2026, 11, 11, 23, tzinfo=timezone.utc)
    rows = [
        (room, "transcription", "local", "tiny", "floor", "seconds", 1800.0, day1),
        (room, "transcription", "local", "tiny", "floor", "seconds", 1200.0, day2),
        (room, "translation", "local", "nllb-200-distilled-600M", "de", "characters", 12345.0, day1),
        (side, "speech", "deepgram", "aura-2-thalia-en", "en", "seconds", 90.0, day2),
        (9999, "listening", "webrtc", "", "de", "seconds", 600.0, day2),
        (room, "listeners", "webrtc", "", "de", "connections", 3.0, day1),
    ]
    async with get_session() as session:
        for room_id, service, provider, model, code, unit, quantity, start in rows:
            session.add(
                UsageRecord(
                    event_id=e,
                    room_id=room_id,
                    service=service,
                    provider=provider,
                    model=model,
                    language_code=code,
                    unit=unit,
                    quantity=quantity,
                    period_start=start,
                    updated_at=start,
                )
            )
        session.add(
            UsageRecord(
                event_id=event_setup["other"],
                room_id=None,
                service="transcription",
                provider="x",
                model="",
                language_code="",
                unit="seconds",
                quantity=999999.0,
                period_start=day1,
                updated_at=day1,
            )
        )


@pytest.mark.anyio
async def test_owner_sees_saved_and_unsaved_usage_per_room_and_provider(event_setup, meter, clock):
    await _seed(event_setup)
    clock.now = datetime(2026, 11, 11, 23, 30, tzinfo=timezone.utc)
    meter.record(
        usage.TRANSCRIPTION,
        600,
        event_slug="conf",
        room_id=event_setup["room"],
        provider="local",
        model="tiny",
        language_code="floor",
    )
    meter.record(usage.LISTENING, 60, event_slug="other", room_id=1, provider=usage.WEBRTC)
    # A room id no room of the event has: the save drops it, so the page leaves it out too.
    meter.record(usage.LISTENING, 120, event_slug="conf", room_id=4321, provider=usage.WEBRTC, language_code="de")
    owner = cookies(event_setup["owner"], "owner@example.com")
    async with client() as http:
        page = await http.get(f"/workspace/events/{event_setup['event']}/usage/", cookies=owner)
        export = await http.get(f"/workspace/events/{event_setup['event']}/usage/export", cookies=owner)
        event_page = await http.get(f"/workspace/events/{event_setup['event']}/", cookies=owner)

    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    text = page.text
    assert "1h 00m" in text, "30 + 20 saved minutes and 10 not saved yet"
    assert "12,345" in text
    assert "1m" in text  # 90 s of AI voice
    assert "10m" in text  # listening in a room deleted since
    assert "Deleted room" in text and "Main hall" in text and "Audio stream" in text
    assert "Floor" in text and "German" in text
    assert "999999" not in text and "16666" not in text, "another event's usage stays out"
    assert "Download CSV" in text

    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/csv")
    assert 'filename="conf-usage.csv"' in export.headers["content-disposition"]
    lines = export.text.lstrip("\ufeff").splitlines()
    assert lines[0] == "Date (UTC),Room,Service,Provider,Model,Language,Amount,Unit"
    assert "2026-11-10,Main hall,Transcription,local,tiny,Floor,30.00,minutes" in lines
    assert "2026-11-11,Main hall,Transcription,local,tiny,Floor,30.00,minutes" in lines, "20 saved + 10 not saved"
    assert "2026-11-10,Main hall,Translation,local,nllb-200-distilled-600M,German,12345,characters" in lines
    assert "2026-11-10,Main hall,Listener connections,Audio stream,,German,3,connections" in lines
    assert "2026-11-11,'=SUM(A1:A9),AI voice,deepgram,aura-2-thalia-en,English,1.50,minutes" in lines
    assert "2026-11-11,Deleted room,Listening,Audio stream,,German,10.00,minutes" in lines
    assert len(lines) == 7

    assert f"/workspace/events/{event_setup['event']}/usage/" in event_page.text


@pytest.mark.anyio
async def test_usage_being_saved_is_on_the_page_once(event_setup, meter, monkeypatch):
    """A save takes the counters out of memory before it commits; the page waits for it to end."""
    real_save = usage.save_usage
    started, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held_save(batch, now):
        started.set()
        await release.wait()
        return await real_save(batch, now)

    real_settled = meter.settled

    @contextlib.asynccontextmanager
    async def watched_settled():
        waiting.set()
        async with real_settled():
            yield

    monkeypatch.setattr(usage, "save_usage", held_save)
    monkeypatch.setattr(meter, "settled", watched_settled)
    where = {"event_slug": "conf", "room_id": event_setup["room"], "provider": "local", "model": "tiny"}
    meter.record(usage.TRANSCRIPTION, 600, language_code="floor", **where)
    flush = asyncio.create_task(meter.flush())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with client() as http:
            export = asyncio.create_task(
                http.get(
                    f"/workspace/events/{event_setup['event']}/usage/export",
                    cookies=cookies(event_setup["owner"], "owner@example.com"),
                )
            )
            # The export reaches the wait while the save is still held, and can't finish until it ends.
            await asyncio.wait_for(waiting.wait(), timeout=5)
            await asyncio.sleep(0.05)
            assert not export.done()
            release.set()
            response = await asyncio.wait_for(export, timeout=5)
    finally:
        release.set()
        await flush
    assert response.text.lstrip("\ufeff").splitlines()[1:] == [
        "2026-11-10,Main hall,Transcription,local,tiny,Floor,10.00,minutes"
    ]


@pytest.mark.anyio
async def test_dates_narrow_the_page_and_the_csv(event_setup, meter):
    await _seed(event_setup)
    # Not saved yet, on the first day (the meter's clock): left out when that day is not chosen.
    meter.record(usage.SPEECH, 30, event_id=event_setup["event"], room_id=event_setup["room"], language_code="de")
    owner = cookies(event_setup["owner"], "owner@example.com")
    base = f"/workspace/events/{event_setup['event']}/usage/"
    async with client() as http:
        one_day = await http.get(f"{base}export?start=2026-11-11&end=2026-11-11", cookies=owner)
        swapped = await http.get(f"{base}export?start=2026-11-11&end=2026-11-10", cookies=owner)
        open_end = await http.get(f"{base}export?start=2026-11-11", cookies=owner)
        bad = await http.get(f"{base}export?start=11/10/2026&end=never", cookies=owner)
        far = await http.get(f"{base}export?start=0001-01-01&end=9999-12-31", cookies=owner)
        page = await http.get(f"{base}?start=2026-11-11", cookies=owner)
        both = await http.get(f"{base}?start=2026-11-10&end=2026-11-10", cookies=owner)
        empty = await http.get(f"{base}?start=2027-01-01&end=2027-01-31", cookies=owner)

    def days(response):
        return {line.split(",")[0] for line in response.text.lstrip("\ufeff").splitlines()[1:]}

    assert days(one_day) == {"2026-11-11"}
    assert 'filename="conf-usage-2026-11-11-2026-11-11.csv"' in one_day.headers["content-disposition"]
    assert days(swapped) == {"2026-11-10", "2026-11-11"}
    assert days(open_end) == {"2026-11-11"}
    assert days(bad) == {"2026-11-10", "2026-11-11"}, "unreadable dates are ignored"
    assert far.status_code == 200 and days(far) == {"2026-11-10", "2026-11-11"}, "the widest dates still work"
    assert "value='2026-11-11'" in page.text and "12,345" not in page.text and "All dates" in page.text
    assert "30s" not in page.text, "unsaved usage from another day stays out"
    assert "30s" in both.text and "12,345" in both.text
    assert f"{base}export?start=2026-11-10&amp;end=2026-11-10" in both.text, "the CSV keeps the chosen dates"
    assert "Nothing used on these dates" in empty.text and "Download CSV" not in empty.text


@pytest.mark.anyio
async def test_empty_usage_explains_what_will_appear(event_setup, meter):
    owner = cookies(event_setup["owner"], "owner@example.com")
    async with client() as http:
        page = await http.get(f"/workspace/events/{event_setup['event']}/usage/", cookies=owner)
    assert page.status_code == 200
    assert "Nothing used yet" in page.text
    assert "Download CSV" not in page.text


@pytest.mark.anyio
async def test_only_the_event_owner_and_admins_see_usage(event_setup, meter):
    e = event_setup["event"]
    async with client() as http:
        for who, email in (("coord", "coord@example.com"), ("stranger", "stranger@example.com")):
            for path in ("usage/", "usage/export"):
                response = await http.get(f"/admin/events/{e}/{path}", cookies=cookies(event_setup[who], email))
                assert response.status_code in (302, 303, 403), (who, path)
        anonymous = await http.get(f"/admin/events/{e}/usage/export")
        admin = await http.get(f"/admin/events/{e}/usage/", cookies=cookies(event_setup["admin"], "admin@example.com"))
        coordinator_event_page = await http.get(
            f"/admin/events/{e}/", cookies=cookies(event_setup["coord"], "coord@example.com")
        )
    assert anonymous.status_code in (302, 303, 401, 403)
    assert admin.status_code == 200
    # The coordinator gets the event page itself, with the tiles they may use, just not Usage.
    assert coordinator_event_page.status_code == 200
    assert f"/events/{e}/setup/rooms" in coordinator_event_page.text
    assert "/usage/" not in coordinator_event_page.text


@pytest.mark.anyio
async def test_a_deleted_event_has_no_usage_page(event_setup, meter):
    async with get_session() as session:
        event = await session.get(Event, event_setup["event"])
        event.deleted_at = datetime.now(tz=timezone.utc)
    async with client() as http:
        response = await http.get(
            f"/admin/events/{event_setup['event']}/usage/", cookies=cookies(event_setup["admin"], "admin@example.com")
        )
    assert response.status_code == 404


@pytest.mark.anyio
async def test_deleting_an_event_deletes_its_usage(event_setup, meter):
    meter.record(usage.SPEECH, 3, event_id=event_setup["event"])
    await meter.flush()
    async with get_session() as session:
        await session.execute(delete(Event).where(Event.id == event_setup["event"]))
    assert await saved() == []


def test_workspace_paths_map_to_usage_handlers():
    assert workspace_to_admin_path("/workspace/events/4/usage/") == "/admin/events/4/usage/"
    assert workspace_to_admin_path("/workspace/events/4/usage/export") == "/admin/events/4/usage/export"
    assert workspace_to_admin_path("/workspace/events/4/usage/other") is None


@pytest.mark.anyio
async def test_recovered_listening_survives_pending_capacity_after_listener_leaves(
    event_setup, sampler, clock, meter, monkeypatch
):
    tracker, live = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 2)
    clock.now = HOUR + timedelta(minutes=59, seconds=55)
    live.append(_whep("listener", clock.now, f"conf/{event_setup['room']}/de"))
    await tracker.sample()
    usage.whep_sessions.side_effect = httpx.ConnectError("outage")
    clock.advance(5)
    await tracker.sample()
    usage.whep_sessions.side_effect = lambda: list(live)
    clock.advance(5)
    await tracker.sample()

    await meter.flush()
    live.clear()
    await tracker.sample()
    await meter.flush()
    rows = await saved()
    assert sum(row[7] for row in rows if row[2] == usage.LISTENING) == 10
    assert sum(row[7] for row in rows if row[2] == usage.LISTENERS) == 1


@pytest.mark.anyio
async def test_long_listening_recovery_yields_while_splitting(sampler, clock, meter, monkeypatch):
    tracker, live = sampler
    live.append(_whep("listener", clock.now))
    await tracker.sample()
    usage.whep_sessions.side_effect = httpx.ConnectError("outage")
    clock.advance(100 * 3600)
    await tracker.sample()
    usage.whep_sessions.side_effect = lambda: list(live)
    clock.advance(300 * 3600)

    original_record = meter.record
    writes = 0
    observed = []

    def record(service, amount, **kwargs):
        nonlocal writes
        if service == usage.LISTENING:
            writes += 1
            if writes == 1:
                asyncio.get_running_loop().call_soon(lambda: observed.append(writes))
        return original_record(service, amount, **kwargs)

    monkeypatch.setattr(meter, "record", record)
    await tracker.sample()
    await asyncio.sleep(0)
    assert sum(value for key, value in meter.pending().items() if key.service == usage.LISTENING) == 400 * 3600
    # Upstream records a single bucket and has no split work during which to yield.
    if writes > 1:
        assert observed and observed[0] < writes


@pytest.mark.anyio
async def test_review_retained_intervals_are_bounded_during_usage_outage(sampler, clock, meter, monkeypatch, caplog):
    tracker, live = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    monkeypatch.setattr(usage, "MAX_UNRECORDED_INTERVALS", 3, raising=False)
    monkeypatch.setattr(usage, "save_usage", AsyncMock(side_effect=OSError("database unavailable")))
    meter.record(usage.SPEECH, 1, event_id=1)
    for index in range(10):
        live[:] = [_whep(str(index), clock.now)]
        clock.advance(1)
        await tracker.sample()
        await meter.flush()
    assert len(tracker._unrecorded) == 3
    monkeypatch.setattr(usage, "save_usage", AsyncMock(return_value=1))
    await meter.flush()
    await meter.flush()
    live.clear()
    await tracker.sample()
    assert listening(meter)[("listening", "webrtc", "de", 4)] == 3
    assert "usage_listening_rejected seconds=7.0" in caplog.text


@pytest.mark.anyio
async def test_review_successful_listening_save_leaves_room_for_other_services(meter, monkeypatch):
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    batches = []

    async def save(batch, now):
        batches.append(batch)
        if len(batches) == 1:
            meter.record(usage.SPEECH, 7, event_id=1)
        return len(batch)

    monkeypatch.setattr(usage, "save_usage", save)
    meter.record(usage.LISTENING, 10, event_id=1)
    await meter.flush()
    await meter.flush()
    actual = [(key.service, amount) for batch in batches for key, amount in batch.items()]
    assert actual == [(usage.LISTENING, 10), (usage.SPEECH, 7)]


@pytest.mark.anyio
@pytest.mark.parametrize("capacity", [1, 10])
async def test_review_shutdown_saves_sampled_voice_while_mediamtx_poll_is_pending(
    sampler, clock, meter, monkeypatch, capacity
):
    tracker, _ = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", capacity)
    polling = asyncio.Event()
    batches = []

    async def poll():
        polling.set()
        await asyncio.Future()

    async def save(batch, now):
        batches.append(batch)
        return len(batch)

    monkeypatch.setattr(usage, "whep_sessions", poll)
    monkeypatch.setattr(usage, "save_usage", save)
    subscribed = [(object(), 4, "de", "conf-4-floor", clock.now)]
    monkeypatch.setattr(usage.tts_manager, "subscriptions", lambda: subscribed)
    clock.advance(15)
    meter_task = asyncio.create_task(meter.run(interval=3600))
    sampler_task = asyncio.create_task(tracker.run(interval=0))
    try:
        await asyncio.wait_for(polling.wait(), timeout=2)
    finally:
        sampler_task.cancel()
        await asyncio.gather(sampler_task, return_exceptions=True)
        meter_task.cancel()
        await asyncio.gather(meter_task, return_exceptions=True)
    actual = {key.service: amount for batch in batches for key, amount in batch.items()}
    assert actual == {usage.LISTENERS: 1, usage.LISTENING: 15}


@pytest.mark.anyio
async def test_shutdown_drains_valid_listening_after_zero_row_saves(event_setup, sampler, clock, meter, monkeypatch):
    tracker, _ = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    monkeypatch.setattr(usage, "SHUTDOWN_RETRY_DELAY_SECS", 0)
    # Each missing room fills a batch but successfully saves zero rows.
    for room_id in [4321, 4322, 4323, event_setup["room"]]:
        channel = usage._Channel("conf", room_id, "de", usage.WEBRTC)
        tracker._unrecorded[channel, clock.now, clock.now + timedelta(seconds=15)] = 1

    await tracker._drain_on_shutdown()
    await meter.flush()
    assert [(row[1], row[7]) for row in await saved()] == [(event_setup["room"], 15.0)]


@pytest.mark.anyio
async def test_shutdown_listening_limits_database_failures(sampler, clock, monkeypatch, caplog):
    tracker, _ = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    monkeypatch.setattr(usage, "SHUTDOWN_RETRY_DELAY_SECS", 0)
    save = AsyncMock(side_effect=OSError("database unavailable"))
    monkeypatch.setattr(usage, "save_usage", save)
    for room_id in (1, 2, 3):
        channel = usage._Channel("conf", room_id, "de", usage.WEBRTC)
        tracker._unrecorded[channel, clock.now, clock.now + timedelta(seconds=15)] = 1

    await asyncio.wait_for(tracker._drain_on_shutdown(), timeout=2)
    assert save.await_count == usage.SHUTDOWN_FLUSH_ATTEMPTS
    assert "usage_listening_shutdown_unrecorded" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("hours", [1, 15], ids=["hour", "midnight"])
async def test_new_connection_after_split_fills_meter(event_setup, sampler, clock, meter, monkeypatch, hours):
    tracker, live = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 2)
    boundary = HOUR + timedelta(hours=hours)
    path = f"conf/{event_setup['room']}/de"
    clock.now = boundary - timedelta(seconds=5)
    live.append(_whep("active", clock.now, path))
    await tracker.sample()
    await meter.flush()
    clock.advance(10)
    await tracker.sample()  # The active listener now occupies both hourly keys.
    live.append(_whep("new", clock.now, path))
    for _ in range(2):
        clock.advance(1)
        await tracker.sample()
    await meter.flush()
    for _ in range(2):
        clock.advance(1)
        await tracker.sample()
    await meter.flush()

    rows = await saved()
    assert sum(row[7] for row in rows if row[2] == usage.LISTENING) == 18
    assert [(row[8], row[7]) for row in rows if row[2] == usage.LISTENERS] == [
        (boundary - timedelta(hours=1), 1),
        (boundary, 1),
    ]
    assert {row[8]: row[7] for row in rows if row[2] == usage.LISTENING} == {
        boundary - timedelta(hours=1): 5,
        boundary: 13,
    }


@pytest.mark.anyio
async def test_deferred_connections_survive_departure_and_reconnect(event_setup, sampler, clock, meter, monkeypatch):
    tracker, live = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    meter.record(usage.SPEECH, 1, event_id=event_setup["event"])
    midnight = HOUR + timedelta(hours=15)
    clock.now = midnight - timedelta(seconds=5)
    path = f"conf/{event_setup['room']}/de"
    live.extend(_whep(name, clock.now, path) for name in ("first", "second"))
    for _ in range(3):
        clock.advance(1)
        await tracker.sample()
    live.clear()
    await tracker.sample()
    await tracker.sample()
    clock.advance(3)
    await meter.flush()
    await tracker.sample()
    await meter.flush()
    live.append(_whep("reconnected", clock.now, path))
    clock.advance(2)
    await tracker.sample()
    await tracker._drain_on_shutdown()
    await meter.flush()

    rows = await saved()
    assert {(row[2], row[8]): row[7] for row in rows if row[2] != usage.SPEECH} == {
        (usage.LISTENERS, midnight - timedelta(hours=1)): 2,
        (usage.LISTENING, midnight - timedelta(hours=1)): 6,
        (usage.LISTENERS, midnight): 1,
        (usage.LISTENING, midnight): 2,
    }


@pytest.mark.anyio
async def test_shutdown_retries_bounded_voice_connections(sampler, clock, meter, monkeypatch, caplog):
    tracker, _ = sampler
    monkeypatch.setattr(usage, "MAX_PENDING_KEYS", 1)
    monkeypatch.setattr(usage, "save_usage", AsyncMock(return_value=1))
    meter.record(usage.SPEECH, 1, event_id=1)
    await tracker.sample([(object(), room, "de", f"conf-{room}-floor", clock.now) for room in (4, 5, 4)])
    assert "usage_listener_connections_retry_full" in caplog.text
    await tracker._drain_on_shutdown()
    assert [(key.room_id, value) for key, value in meter.pending().items()] == [(4, 2)]


@pytest.mark.anyio
async def test_shutdown_stops_when_meter_keeps_rejecting_connections(sampler, clock, meter, monkeypatch, caplog):
    tracker, live = sampler
    monkeypatch.setattr(usage, "SHUTDOWN_RETRY_DELAY_SECS", 0)
    monkeypatch.setattr(meter, "record", lambda *args, **kwargs: False)
    live.append(_whep("blocked", clock.now))
    await tracker.sample()
    # A finite side effect also catches a tight loop that never yields to asyncio.
    flush = AsyncMock(side_effect=[0] * usage.SHUTDOWN_FLUSH_ATTEMPTS)
    monkeypatch.setattr(meter, "flush", flush)
    await tracker._drain_on_shutdown()
    assert flush.await_count == usage.SHUTDOWN_FLUSH_ATTEMPTS
    assert "usage_listening_shutdown_unrecorded seconds=0 connections=1" in caplog.text
