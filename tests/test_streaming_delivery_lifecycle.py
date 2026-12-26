"""Fault injection at every owned send boundary, without cloud/model execution."""

from __future__ import annotations

import asyncio
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from onnxruntime.capi.onnxruntime_pybind11_state import Fail, InvalidArgument, RuntimeException
from sqlalchemy.exc import OperationalError

from portal.config import settings
from portal.translations import streaming
from portal.translations import worker as wm
from portal.translations.engine import EngineKind, TranslationEngine
from portal.tts.providers import supertonic
from portal.websockets import manager as manager_module
from portal.websockets.manager import TTSConnectionManager

pytestmark = pytest.mark.anyio


def unpack(frame):
    length = struct.unpack(">I", frame[1:5])[0]
    return json.loads(frame[5 : 5 + length]), frame[5 + length :]


class Socket:
    def __init__(self, block=None):
        self.block = block
        self.frames = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.terminal = asyncio.Event()
        self.closed = asyncio.Event()
        self.active = 0
        self.max_active = 0
        self.code = None

    async def send_bytes(self, frame):
        header, audio = unpack(frame)
        self.active += 1
        self.max_active = max(self.active, self.max_active)
        try:
            if (
                self.block == "initial"
                and not header["translation"]
                and header["audio_pending"]
                or self.block == "text"
                and header["translation"]
                and header["audio_pending"]
                and not audio
                or self.block == "pcm"
                and audio
                or self.block == "terminal"
                and header.get("audio_final")
                or self.block == "legacy_final"
                and header["audio_pending"] is False
            ):
                self.entered.set()
                await self.release.wait()
            self.frames.append((header, audio))
            if header.get("audio_final"):
                self.terminal.set()
        finally:
            self.active -= 1

    async def close(self, code):
        self.code = code
        self.closed.set()


@pytest.fixture
def setup(monkeypatch):
    manager = TTSConnectionManager()
    monkeypatch.setattr(streaming, "tts_manager", manager)
    monkeypatch.setattr(streaming, "CANCELLATION_GRACE_SECONDS", 0.04, raising=False)
    monkeypatch.setattr(manager_module, "TTS_STREAM_SEND_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(manager_module, "TTS_CLOSE_SECONDS", 0.02, raising=False)

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        await on_audio(b"\x01\x00")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    return manager


async def tokens():
    yield "Bonjour."


async def deliver(completed=None, chunks=None):
    await streaming.deliver_stream(
        chunks or tokens(),
        room_id=1,
        language_code="fr",
        booth_id="floor",
        segment_id="s1",
        seq=1,
        caption="Hello",
        completed=completed or AsyncMock(),
    )


async def stop(task):
    if not task.done():
        task.cancel()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)


async def test_stalled_initial_legacy_write_does_not_prevent_inference_or_streaming(
    setup, monkeypatch
):
    monkeypatch.setattr(manager_module, "TTS_STREAM_SEND_SECONDS", 1.0)
    modern, legacy = Socket(), Socket("initial")
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    completed = AsyncMock()
    task = asyncio.create_task(deliver(completed))
    try:
        await asyncio.wait_for(legacy.entered.wait(), 1)
        await asyncio.wait_for(modern.terminal.wait(), 0.5)
        completed.assert_awaited_once_with("Bonjour.")
        assert b"".join(audio for _, audio in modern.frames) == b"\x01\x00"
        assert not task.done()
        legacy.release.set()
        await asyncio.wait_for(task, 1)
        assert [header["audio_pending"] for header, _ in legacy.frames] == [True, True, False]
        assert legacy.frames[-1][1] == b"\x01\x00"
        assert sum(bool(h.get("audio_final")) for h, _ in modern.frames) == 1
    finally:
        legacy.release.set()
        await stop(task)


async def test_stalled_initial_modern_write_does_not_hold_translation_production(setup, monkeypatch):
    monkeypatch.setattr(manager_module, "TTS_STREAM_SEND_SECONDS", 1.0)
    modern, legacy = Socket("initial"), Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    completed = AsyncMock()
    saved = asyncio.Event()

    async def persist(text):
        await completed(text)
        saved.set()

    task = asyncio.create_task(deliver(persist))
    try:
        await asyncio.wait_for(modern.entered.wait(), 1)
        await asyncio.wait_for(saved.wait(), 0.5)
        assert not modern.release.is_set() and not modern.frames and not modern.closed.is_set()
        completed.assert_awaited_once_with("Bonjour.")
        modern.release.set()
        await asyncio.wait_for(task, 1)
        assert modern.frames[0][0]["translation"] == ""
        assert modern.frames[-1][0]["audio_final"] is True
        assert legacy.frames[-1][1] == b"\x01\x00"
    finally:
        modern.release.set()
        await stop(task)


@pytest.mark.parametrize(
    "blocked_audience,phase",
    [
        ("modern", "initial"),
        ("modern", "pcm"),
        ("modern", "terminal"),
        ("legacy", "initial"),
        ("legacy", "text"),
        ("legacy", "legacy_final"),
    ],
)
async def test_cancellation_resolves_both_audiences_and_joins_every_send(setup, blocked_audience, phase):
    before = asyncio.all_tasks()
    modern = Socket(phase if blocked_audience == "modern" else None)
    legacy = Socket(phase if blocked_audience == "legacy" else None)
    other_legacy = Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    setup.add(other_legacy, 1, "fr", "floor")
    blocked = modern if blocked_audience == "modern" else legacy
    task = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(blocked.entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert modern.terminal.is_set() or modern.closed.is_set()
        assert legacy.closed.is_set() or legacy.frames[-1][0]["audio_pending"] is False
        assert other_legacy.frames[-1][0]["audio_pending"] is False
        if phase == "terminal":
            assert other_legacy.frames[-1][1] == b"\x01\x00"
            assert modern.closed.is_set() and modern not in setup._streaming_clients
        for socket in (modern, legacy, other_legacy):
            assert socket.active == 0
        assert not (asyncio.all_tasks() - before - {asyncio.current_task()})
    finally:
        blocked.release.set()
        await stop(task)


async def test_cancellation_allows_the_inflight_terminal_to_finish_once(setup):
    modern, legacy = Socket("terminal"), Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    task = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(modern.entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        modern.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert not modern.closed.is_set()
        assert sum(bool(h.get("audio_final")) for h, _ in modern.frames) == 1
        assert legacy.frames[-1][0]["audio_pending"] is False
        assert legacy.frames[-1][1] == b"\x01\x00"
    finally:
        modern.release.set()
        await stop(task)


async def test_repeated_cancellation_does_not_restart_cleanup_or_orphan_sends(setup):
    before = asyncio.all_tasks()
    modern, legacy = Socket("terminal"), Socket("legacy_final")
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    task = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(modern.entered.wait(), 1)
        for _ in range(10):
            task.cancel()
            await asyncio.sleep(0.001)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert modern.closed.is_set() and legacy.closed.is_set()
        assert modern not in setup._streaming_clients
        assert not setup.has_listeners(1, "fr", "floor")
        assert not (asyncio.all_tasks() - before - {asyncio.current_task()})
    finally:
        modern.release.set()
        legacy.release.set()
        await stop(task)



async def test_stalled_legacy_final_audio_is_bounded_and_does_not_block_streaming(
    setup, monkeypatch
):
    monkeypatch.setattr(
        manager_module, "TTS_STREAM_SEND_SECONDS", 0.01, raising=False
    )

    modern, legacy = Socket(), Socket("legacy_final")
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")

    task = asyncio.create_task(deliver())

    try:
        await asyncio.wait_for(legacy.entered.wait(), 1)
        await asyncio.wait_for(modern.terminal.wait(), 1)
        await asyncio.wait_for(task, 1)

        assert legacy.closed.is_set()
        assert legacy.active == 0

        assert modern.terminal.is_set()
        assert sum(
            bool(header.get("audio_final"))
            for header, _ in modern.frames
        ) == 1

    finally:
        legacy.release.set()
        await stop(task)


async def test_stalled_streaming_authorization_is_bounded_and_does_not_cancel_translation(setup):
    modern, legacy = Socket(), Socket()

    async def authorize():
        await asyncio.Event().wait()

    setup.add(modern, 1, "fr", "floor", streaming=True, authorize=authorize)
    setup.add(legacy, 1, "fr", "floor")
    completed = AsyncMock()
    await asyncio.wait_for(deliver(completed), 1)
    assert modern.closed.is_set() and modern not in setup._streaming_clients
    completed.assert_awaited_once_with("Bonjour.")
    assert legacy.frames[-1][1] == b"\x01\x00"


@pytest.mark.parametrize("failure", ["source", "cancelled_source", "persistence"])
async def test_pipeline_failure_bounds_legacy_cleanup_without_external_cancellation(setup, failure):
    before = asyncio.all_tasks()
    modern, legacy, responsive = Socket(), Socket("initial"), Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    setup.add(responsive, 1, "fr", "floor")

    async def source():
        yield "Bonjour."
        await asyncio.wait_for(legacy.entered.wait(), 1)
        if failure == "source":
            raise streaming.TranslationEngineError("inference failed")
        if failure == "cancelled_source":
            raise asyncio.CancelledError

    completed = AsyncMock(side_effect=OSError("save failed") if failure == "persistence" else None)
    task = asyncio.create_task(deliver(completed, source()))
    try:
        with pytest.raises((ExceptionGroup, streaming.TranslationEngineError)):
            await asyncio.wait_for(task, 1)
        assert modern.terminal.is_set() and modern.frames[-1][0]["error"] == "pipeline_failed"
        assert legacy.closed.is_set()
        assert responsive.frames[-1][0]["audio_pending"] is False
        assert responsive.frames[-1][0]["error"] == "pipeline_failed"
        assert not (asyncio.all_tasks() - before - {asyncio.current_task()})
    finally:
        legacy.release.set()
        await stop(task)


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("chunked", [False, True])
async def test_authorization_database_failure_closes_only_unresolvable_terminal(setup, terminal, chunked):
    socket = Socket()
    authorize = AsyncMock(side_effect=OperationalError("select", {}, OSError("db unavailable")))
    setup.add(socket, 1, "fr", "floor", streaming=chunked, authorize=authorize)
    await setup.broadcast_bundle(
        1,
        "fr",
        "floor",
        b"",
        "s1",
        1,
        audio_pending=not terminal,
        audio_chunk_index=0 if chunked else None,
        audio_final=terminal if chunked else None,
        streaming_only=chunked,
    )
    assert not socket.frames
    assert socket.closed.is_set() is (terminal and chunked)
    assert setup.has_listeners(1, "fr", "floor") is not (terminal and chunked)


@pytest.mark.parametrize("close_failure", ["blocked", "runtime", "io"])
async def test_cancelled_writes_are_removed_even_when_close_fails_or_stalls(setup, monkeypatch, close_failure):
    before = asyncio.all_tasks()
    socket = Socket("pcm")
    setup.add(socket, 1, "fr", "floor", streaming=True)

    async def close(code):
        socket.closed.set()
        if close_failure == "blocked":
            await asyncio.Event().wait()
        elif close_failure == "runtime":
            raise RuntimeError("already closed")
        else:
            raise OSError("connection lost")

    monkeypatch.setattr(socket, "close", close)
    task = asyncio.create_task(setup.broadcast_bundle(1, "fr", "floor", b"\0\0", "s1", 1, streaming_only=True))
    try:
        await asyncio.wait_for(socket.entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert socket.closed.is_set() and socket.active == 0
        assert not setup.has_listeners(1, "fr", "floor")
        assert not (asyncio.all_tasks() - before - {asyncio.current_task()})
    finally:
        socket.release.set()
        await stop(task)


@pytest.mark.parametrize(
    "failure",
    [
        KeyError,
        IndexError,
        TypeError,
        ZeroDivisionError,
        AssertionError,
        ImportError,
        Fail,
        InvalidArgument,
        RuntimeException,
    ],
)
async def test_supertonic_engine_failures_preserve_full_translation(setup, monkeypatch, failure):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    modern, legacy = Socket(), Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    failed = asyncio.Event()
    finished = AsyncMock()
    provider = supertonic.SupertonicTTSProvider()

    def synthesize(*args):
        raise failure("controlled synthesis failure")

    async def speak(room, chunks, language, on_audio):
        try:
            await provider.synthesize_stream(text_chunks=chunks, language_code=language, voice="F1", on_audio=on_audio)
        except RuntimeError:
            failed.set()
            raise
        return True

    async def source():
        yield "Bonjour. "
        await asyncio.wait_for(failed.wait(), 1)
        yield "La traduction continue."

    monkeypatch.setattr(provider, "_synthesize_sync", synthesize)
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    await asyncio.wait_for(deliver(finished, source()), 2)
    finished.assert_awaited_once_with("Bonjour. La traduction continue.")
    assert modern.frames[-1][0]["error"] == "tts_error"
    assert legacy.frames[-1][0]["translation"] == "Bonjour. La traduction continue."
    assert legacy.frames[-1][0]["error"] == "tts_error"


async def test_supertonic_does_not_mislabel_a_callback_programming_error(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    provider = supertonic.SupertonicTTSProvider()
    monkeypatch.setattr(provider, "_synthesize_sync", lambda *args: b"\0\0")
    callback = AsyncMock(side_effect=TypeError("callback bug"))
    with pytest.raises(TypeError, match="callback bug"):
        await provider.synthesize_stream(text_chunks=tokens(), language_code="fr", voice="F1", on_audio=callback)


@pytest.mark.parametrize("tokenized", [False, True])
async def test_stalled_legacy_delivery_retains_channel_admission_without_holding_engine(setup, monkeypatch, tokenized):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)

    class Engine(TranslationEngine):
        kind = EngineKind.LLM_API if tokenized else EngineKind.MT_API
        max_concurrency = 1

        async def translate_batch(self, *args, **kwargs):
            return [["Bonjour."]]

        async def translate_stream(self, *args, **kwargs):
            yield "Bonjour."

    modern, legacy = Socket(), Socket("initial")
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    monkeypatch.setitem(wm.ENGINES, "groq", Engine())
    monkeypatch.setattr(wm, "save_streamed_translation", AsyncMock())
    wm.reset_worker_state()
    worker = wm.TranslationWorker(AsyncMock())
    task = asyncio.create_task(
        worker._translate_and_broadcast(
            SimpleNamespace(id=1),
            SimpleNamespace(
                id=1,
                floor_ai_vocabulary_enabled=False,
                floor_ai_interpreter_persona=None,
                floor_ai_interpretation_style=None,
            ),
            "groq",
            "test",
            "unused",
            "fr",
            "French",
            "en",
            "English",
            1,
            "Hello",
            "floor",
            "s1",
            1,
        )
    )
    reservations = []
    try:
        await asyncio.wait_for(modern.terminal.wait(), 1)
        scheduler = wm.scheduler_for("groq", "test", 1)
        assert scheduler.running == 0, "legacy delivery must never retain an engine slot"
        assert scheduler.admitted(1, "floor:fr") == 1, "the segment remains bounded by its channel until delivery"
        for _ in range(14):
            reservation = scheduler.admit(1, "floor:fr")
            assert reservation is not None
            reservations.append(reservation)
        assert scheduler.admit(1, "floor:fr") is None, "a stalled subscriber cannot admit unlimited full segments"
        # The stalled listener must time out without manual intervention.
        await asyncio.wait_for(task, 1)

        assert legacy.closed.is_set()
        assert legacy.active == 0

        # Only the 14 deliberate test reservations should remain.
        assert scheduler.admitted(1, "floor:fr") == 14

        for reservation in reservations:
            reservation.close()
        assert scheduler.idle()
    finally:
        legacy.release.set()
        await stop(task)
        for reservation in reservations:
            reservation.close()
        wm.reset_worker_state()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("selection", [None, False])
@pytest.mark.parametrize("terminal", [{"audio_pending": False}, {"error": "tts_error"}, {"audio_final": True}])
async def test_legacy_audience_survives_terminal_authorization_database_blip(
    setup, monkeypatch, enabled, selection, terminal
):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", enabled)
    sockets = [Socket() for _ in range(3)]
    authorizers = [AsyncMock(side_effect=OperationalError("select", {}, OSError("db unavailable"))) for _ in sockets]
    for socket, authorize in zip(sockets, authorizers):
        setup.add(socket, 1, "fr", "floor", authorize=authorize)
    await setup.broadcast_bundle(1, "fr", "floor", b"", "s1", 1, streaming_only=selection, **terminal)
    assert all(not socket.closed.is_set() and not socket.frames for socket in sockets)
    assert len(setup.subscriptions()) == 3
    for authorize in authorizers:
        authorize.side_effect = None
    await setup.broadcast_bundle(1, "fr", "floor", b"\x01\x00", "s2", 2, audio_pending=False)
    assert all(len(socket.frames) == 1 and socket.frames[0][0]["seq"] == 2 for socket in sockets)
    assert all(authorize.await_count == 2 for authorize in authorizers)


@pytest.mark.parametrize("header", [{"audio_final": True}, {"error": "tts_error"}])
async def test_streaming_terminal_database_failure_closes_only_selected_audience(setup, header):
    modern, legacy = Socket(), Socket()
    for socket, chunked in [(modern, True), (legacy, False)]:
        setup.add(
            socket,
            1,
            "fr",
            "floor",
            streaming=chunked,
            authorize=AsyncMock(side_effect=OperationalError("select", {}, OSError("db unavailable"))),
        )
    await setup.broadcast_bundle(1, "fr", "floor", b"", "s1", 1, streaming_only=True, **header)
    assert modern.closed.is_set() and modern.code == 1011
    assert not legacy.closed.is_set()


@pytest.mark.parametrize("failure", ["unavailable", "error", "timeout"])
async def test_speech_failure_finishes_early_and_retains_later_caption_update(setup, monkeypatch, failure):
    modern, legacy = Socket(), Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")
    release = asyncio.Event()

    async def source():
        yield "Bonjour "
        await release.wait()
        yield "à tous."

    async def speak(*args):
        if failure == "error":
            raise OSError("speech unavailable")
        if failure == "timeout":
            raise TimeoutError
        return False

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    completed = AsyncMock()
    task = asyncio.create_task(deliver(completed, source()))
    try:
        await asyncio.wait_for(modern.terminal.wait(), 1)
        assert not task.done()
        assert sum(bool(header.get("audio_final")) for header, _ in modern.frames) == 1
        release.set()
        await asyncio.wait_for(task, 1)
        completed.assert_awaited_once_with("Bonjour à tous.")
        terminals = [header for header, _ in modern.frames if header.get("audio_final")]
        assert [header["translation"] for header in terminals] == ["Bonjour ", "Bonjour à tous."]
        assert legacy.frames[-1][0]["translation"] == "Bonjour à tous."
        assert legacy.frames[-1][0]["audio_pending"] is False
    finally:
        release.set()
        await stop(task)


@pytest.mark.parametrize("failure", ["unavailable", "error", "timeout"])
async def test_identical_speech_failure_terminal_is_not_broadcast_twice(setup, monkeypatch, failure):
    modern = Socket()
    setup.add(modern, 1, "fr", "floor", streaming=True)

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        if failure == "error":
            raise OSError("speech unavailable")
        if failure == "timeout":
            raise TimeoutError
        return False

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    await deliver()
    assert sum(bool(header.get("audio_final")) for header, _ in modern.frames) == 1

async def test_stalled_legacy_listener_does_not_block_later_segments(
    setup, monkeypatch
):
    monkeypatch.setattr(
        manager_module, "TTS_STREAM_SEND_SECONDS", 0.01, raising=False
    )

    modern, legacy = Socket(), Socket("legacy_final")
    setup.add(modern, 1, "fr", "floor", streaming=True)
    setup.add(legacy, 1, "fr", "floor")

    async def deliver_segment(segment_id, seq):
        await streaming.deliver_stream(
            tokens(),
            room_id=1,
            language_code="fr",
            booth_id="floor",
            segment_id=segment_id,
            seq=seq,
            caption="Hello",
            completed=AsyncMock(),
        )

    await asyncio.wait_for(deliver_segment("s1", 1), 1)

    assert legacy.entered.is_set()
    assert legacy.closed.is_set()
    assert legacy.active == 0

    await asyncio.wait_for(deliver_segment("s2", 2), 1)

    terminals = [
        header
        for header, _ in modern.frames
        if header.get("audio_final")
    ]

    assert [header["seq"] for header in terminals] == [1, 2]


async def test_stalled_large_legacy_bundle_releases_listener_even_if_close_fails(setup, monkeypatch):
    monkeypatch.setattr(manager_module, "TTS_STREAM_SEND_SECONDS", 0.01)
    monkeypatch.setattr(manager_module, "TTS_LEGACY_AUDIO_SEND_SECONDS", 0.05)
    stalled, healthy = Socket("legacy_final"), Socket()
    stalled.close = AsyncMock(side_effect=ValueError("failed close handshake"))
    setup.add(stalled, 1, "fr", "floor")
    setup.add(healthy, 1, "fr", "floor")

    audio = bytes(manager_module.TTS_LEGACY_AUDIO_LARGE_BYTES)
    await asyncio.wait_for(setup.broadcast_bundle(1, "fr", "floor", audio, "s1", 1, streaming_only=False), 1)
    assert stalled.entered.is_set() and stalled.active == 0
    stalled.close.assert_awaited_once_with(code=1011)
    assert [ws for ws, *_ in setup.subscriptions()] == [healthy]

    await asyncio.wait_for(setup.broadcast_bundle(1, "fr", "floor", b"\x01\x00", "s2", 2, streaming_only=False), 1)
    assert [(header["seq"], data) for header, data in healthy.frames] == [(1, audio), (2, b"\x01\x00")]
