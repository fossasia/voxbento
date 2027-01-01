from __future__ import annotations

import asyncio
import json
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import select
from websockets.exceptions import ConnectionClosedError

import portal.globals as pg
from portal.config import settings
from portal.database import configure, dispose, get_session, init_db
from portal.models import Event, Room, TranscriptSegment, TranscriptTranslation
from portal.transcription.aggregator import CaptionAggregator, CaptionAllocation
from portal.translations import streaming
from portal.translations import worker as wm
from portal.translations.engine import (
    EngineKind,
    Language,
    TranslationContext,
    TranslationEngine,
    TranslationEngineError,
)
from portal.translations.stream_http import sse_events, stream_text
from portal.translations.worker import ENGINES
from portal.tts import worker as tts_worker
from portal.tts.providers import deepgram, elevenlabs, supertonic
from portal.tts.text_stream import spoken_phrases
from portal.websockets import manager as manager_module
from portal.websockets.manager import TTSConnectionManager


class Socket:
    def __init__(self):
        self.frames = []
        self.closed = False

    async def close(self, code):
        self.closed = True

    async def send_bytes(self, frame):
        length = struct.unpack(">I", frame[1:5])[0]
        self.frames.append((json.loads(frame[5 : 5 + length]), frame[5 + length :]))


class TerminalSocket(Socket):
    def __init__(self):
        super().__init__()
        self.terminal = asyncio.Event()

    async def send_bytes(self, frame):
        await super().send_bytes(frame)
        if self.frames[-1][0].get("audio_final"):
            self.terminal.set()


class StalledLegacySocket(Socket):
    def __init__(self):
        super().__init__()
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.stopped = asyncio.Event()

    async def send_bytes(self, frame):
        length = struct.unpack(">I", frame[1:5])[0]
        header = json.loads(frame[5 : 5 + length])
        if header.get("translation") and header.get("audio_pending"):
            self.waiting.set()
            try:
                await self.release.wait()
            finally:
                self.stopped.set()
        await super().send_bytes(frame)


@pytest.fixture
def slow_legacy(monkeypatch):
    manager = TTSConnectionManager()
    monkeypatch.setattr(streaming, "CANCELLATION_GRACE_SECONDS", 0.05)
    modern, legacy = TerminalSocket(), StalledLegacySocket()
    manager.add(modern, 1, "fr", "floor", streaming=True)
    manager.add(legacy, 1, "fr", "floor")
    monkeypatch.setattr(streaming, "tts_manager", manager)
    return modern, legacy


@pytest.fixture
def audience(monkeypatch):
    manager = TTSConnectionManager()
    modern, legacy = Socket(), Socket()
    manager.add(modern, 1, "fr", "floor", streaming=True)
    manager.add(legacy, 1, "fr", "floor")
    monkeypatch.setattr(streaming, "tts_manager", manager)
    return manager, modern, legacy


async def run_delivery(chunks, completed=None):
    await streaming.deliver_stream(
        chunks,
        room_id=1,
        language_code="fr",
        booth_id="floor",
        segment_id="s1",
        seq=1,
        caption="Hello everyone",
        completed=completed or AsyncMock(),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("speech_fails", [False, True])
async def test_legacy_text_stall_cannot_hold_streaming_terminal(monkeypatch, slow_legacy, speech_fails):
    modern, legacy = slow_legacy
    completed = AsyncMock()

    async def tokens():
        yield "Bonjour."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        await on_audio(b"\x01\x00")
        if speech_fails:
            raise OSError("speech failed after partial PCM")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(tokens(), completed))
    try:
        await asyncio.wait_for(legacy.waiting.wait(), 1)
        completed.assert_awaited_once_with("Bonjour.")
        await asyncio.wait_for(modern.terminal.wait(), 1)
        assert not task.done() and not legacy.release.is_set()
        terminal = [header for header, _ in modern.frames if header.get("audio_final")][-1]
        assert terminal["translation"] == "Bonjour."
        assert terminal["audio_chunk_index"] == 1
        assert terminal["error"] == ("tts_error" if speech_fails else None)
        legacy.release.set()
        await asyncio.wait_for(task, 1)
        assert [header["audio_pending"] for header, _ in legacy.frames] == [True, True, False]
        assert legacy.frames[-1][1] == (b"" if speech_fails else b"\x01\x00")
        assert legacy.frames[-1][0]["error"] == terminal["error"]
    finally:
        legacy.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_legacy_text_still_arrives_before_speech_finishes(monkeypatch, slow_legacy):
    modern, legacy = slow_legacy
    legacy.release.set()
    finish_speech = asyncio.Event()

    async def tokens():
        yield "Bonjour."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        await finish_speech.wait()
        await on_audio(b"\x01\x00")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(tokens()))
    try:
        await asyncio.wait_for(legacy.stopped.wait(), 1)
        assert legacy.frames[-1][0]["translation"] == "Bonjour."
        assert legacy.frames[-1][0]["audio_pending"] is True
        assert not modern.terminal.is_set() and not task.done()
        finish_speech.set()
        await asyncio.wait_for(task, 1)
        assert legacy.frames[-1][0]["audio_pending"] is False
        assert legacy.frames[-1][1] == b"\x01\x00"
    finally:
        finish_speech.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("after_terminal", [False, True])
async def test_cancellation_joins_the_stalled_legacy_text_send(monkeypatch, slow_legacy, after_terminal):
    modern, legacy = slow_legacy
    finish_speech = asyncio.Event()
    terminal_sent = asyncio.Event()
    broadcast = streaming.tts_manager.broadcast_bundle

    async def send(*args, **kwargs):
        await broadcast(*args, **kwargs)
        if kwargs.get("audio_final"):
            terminal_sent.set()

    monkeypatch.setattr(streaming.tts_manager, "broadcast_bundle", send)
    if after_terminal:
        finish_speech.set()

    async def tokens():
        yield "Bonjour."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        await finish_speech.wait()
        await on_audio(b"\x01\x00")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(tokens()))
    try:
        await asyncio.wait_for(legacy.waiting.wait(), 1)
        if after_terminal:
            await asyncio.wait_for(terminal_sent.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert legacy.stopped.is_set(), "the owned legacy send must be joined on cancellation"
        assert legacy.closed or legacy.frames[-1][0]["audio_pending"] is False
        assert modern.terminal.is_set()
    finally:
        finish_speech.set()
        legacy.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_cancellation_during_streaming_terminal_joins_legacy_send(monkeypatch, slow_legacy):
    modern, legacy = slow_legacy
    terminal_sending = asyncio.Event()
    send = modern.send_bytes

    async def hold_terminal(frame):
        length = struct.unpack(">I", frame[1:5])[0]
        if json.loads(frame[5 : 5 + length]).get("audio_final"):
            terminal_sending.set()
            await asyncio.Event().wait()
        await send(frame)

    async def tokens():
        yield "Bonjour."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        await on_audio(b"\x01\x00")
        return True

    monkeypatch.setattr(modern, "send_bytes", hold_terminal)
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(tokens()))
    try:
        await asyncio.wait_for(legacy.waiting.wait(), 1)
        await asyncio.wait_for(terminal_sending.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert legacy.stopped.is_set()
    finally:
        legacy.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("blocked", ["speech", "socket"])
@pytest.mark.parametrize("competitor", ["room", "language"])
async def test_streaming_delivery_does_not_retain_an_engine_slot(monkeypatch, audience, blocked, competitor):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    monkeypatch.setattr(settings, "translation_max_lag_seconds", 2.0)
    first_started, first_finished, second_started = (asyncio.Event() for _ in range(3))
    release_tokens, release_delivery, delivery_blocked = (asyncio.Event() for _ in range(3))
    active = 0

    class Engine(TranslationEngine):
        kind = EngineKind.LLM_API
        max_concurrency = 1

        async def translate_batch(self, *args, **kwargs):
            raise AssertionError("streaming inference must be used")

        async def translate_stream(self, source, target, text, context, **kwargs):
            nonlocal active
            active += 1
            assert active == 1, "another stream cannot take the slot while inference is active"
            try:
                if text == "slow":
                    first_started.set()
                    yield "premier "
                    await release_tokens.wait()
                    for _ in range(64):
                        yield "mot "
                else:
                    second_started.set()
                    yield "autre."
            finally:
                active -= 1
                if text == "slow":
                    first_finished.set()

    async def speak(room, chunks, language, on_audio):
        if blocked == "speech" and room == 1 and language == "fr":
            delivery_blocked.set()
            await release_delivery.wait()
        async for _ in chunks:
            await on_audio(b"\0\0")
        return True

    manager = audience[0]
    broadcast = manager.broadcast_bundle

    async def send(*args, **kwargs):
        if (
            blocked == "socket"
            and args[:2] == (1, "fr")
            and args[7]
            and kwargs.get("streaming_only") is True
            and kwargs.get("audio_pending")
        ):
            delivery_blocked.set()
            await release_delivery.wait()
        await broadcast(*args, **kwargs)

    saved = AsyncMock()
    monkeypatch.setattr(manager, "broadcast_bundle", send)
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    monkeypatch.setattr(wm, "save_streamed_translation", saved)
    monkeypatch.setitem(wm.ENGINES, "groq", Engine())
    wm.reset_worker_state()
    worker = wm.TranslationWorker(AsyncMock())

    async def translate(room_id, language, text):
        await worker._translate_and_broadcast(
            SimpleNamespace(id=1),
            SimpleNamespace(
                id=room_id,
                floor_ai_vocabulary_enabled=False,
                floor_ai_interpreter_persona=None,
                floor_ai_interpretation_style=None,
            ),
            "groq",
            "test",
            "unused",
            language,
            language,
            "en",
            "English",
            1,
            text,
            "floor",
            text,
            1,
        )

    first = asyncio.create_task(translate(1, "fr", "slow"))
    second = None
    try:
        await asyncio.wait_for(first_started.wait(), 1)
        await asyncio.wait_for(delivery_blocked.wait(), 1)
        second = asyncio.create_task(
            translate(2 if competitor == "room" else 1, "fr" if competitor == "room" else "de", "other")
        )
        await asyncio.sleep(0)
        assert wm.scheduler_for("groq", "test", 1).running == 1
        assert not second_started.is_set()
        release_tokens.set()
        await asyncio.wait_for(first_finished.wait(), 1)
        await asyncio.wait_for(second_started.wait(), 1)
        assert not release_delivery.is_set()
        assert not first.done(), "delivery is still waiting after the engine slot is released"
        release_delivery.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert sorted(call.args[0] for call in saved.await_args_list) == ["autre.", ("premier " + "mot " * 64).strip()]
        assert wm.scheduler_for("groq", "test", 1).idle()
    finally:
        release_tokens.set()
        release_delivery.set()
        first.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        wm.reset_worker_state()


@pytest.mark.anyio
async def test_stalled_speech_cannot_prevent_the_translation_limit_from_terminating_inference(monkeypatch, audience):
    stopped = asyncio.Event()

    async def tokens():
        try:
            for _ in range(streaming.MAX_TRANSLATION_CHARS + 1):
                yield "x"
        finally:
            stopped.set()

    async def speak(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    completed = AsyncMock()
    with pytest.raises(ExceptionGroup) as failure:
        await asyncio.wait_for(run_delivery(tokens(), completed), 1)
    assert any(isinstance(exc, TranslationEngineError) for exc in failure.value.exceptions)
    assert stopped.is_set()
    completed.assert_not_awaited()
    assert audience[1].frames[-1][0]["error"] == "pipeline_failed"


@pytest.mark.anyio
async def test_exact_limit_text_is_preserved_while_speech_is_stalled(monkeypatch, audience):
    reading, release, generated, saved = (asyncio.Event() for _ in range(4))
    heard = []
    expected = "A" + "x" * (streaming.MAX_TRANSLATION_CHARS - 1)

    async def tokens():
        yield "A"
        await reading.wait()
        for char in expected[1:]:
            yield ""
            yield char
        generated.set()

    async def speak(room, chunks, language, on_audio):
        reading.set()
        await release.wait()
        async for chunk in chunks:
            heard.append(chunk)
        await on_audio(b"\0\0")
        return True

    async def completed(text):
        assert text == expected
        saved.set()

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(tokens(), completed))
    try:
        await asyncio.wait_for(generated.wait(), 1)
        await asyncio.wait_for(saved.wait(), 1)
        assert not task.done() and not release.is_set()
        release.set()
        await asyncio.wait_for(task, 1)
        assert "".join(heard) == expected
        assert audience[2].frames[-1][0]["translation"] == expected
        assert audience[1].frames[-1][0]["error"] is None
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_completed_oversized_translation_keeps_its_database_row_and_caption(monkeypatch, audience):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    monkeypatch.setattr(manager_module, "tts_manager", audience[0])
    monkeypatch.setattr(tts_worker, "synthesize", AsyncMock(return_value=b"\0\0"))
    configure("sqlite+aiosqlite://")
    await init_db()
    try:
        async with get_session() as session:
            event = Event(slug="oversized", display_name="Oversized")
            session.add(event)
            await session.flush()
            room = Room(event_id=event.id, display_name="Room")
            session.add(room)
            await session.flush()
            segment = TranscriptSegment(room_id=room.id, language_code="en", text="Hello")
            session.add(segment)
            await session.flush()
        text = "x" * (streaming.MAX_TRANSLATION_CHARS + 1)
        delivered = Mock()
        await wm.TranslationWorker(AsyncMock())._deliver_translation(
            text, room, "fr", segment.id, "Hello", "floor", "s1", 1, None, True, delivered
        )
        delivered.assert_called_once_with()
        async with get_session() as session:
            saved = await session.scalar(select(TranscriptTranslation))
            assert saved.text == text
        assert audience[2].frames[-1][0]["translation"] == text
        assert audience[2].frames[-1][1] == b"\0\0"
    finally:
        await dispose()


@pytest.mark.anyio
async def test_legacy_audio_is_not_subject_to_the_streaming_send_deadline(monkeypatch, audience):
    manager, modern, legacy = audience
    monkeypatch.setattr(manager_module, "TTS_STREAM_SEND_SECONDS", 0.01)
    entered, release = asyncio.Event(), asyncio.Event()
    send = legacy.send_bytes

    async def slow_legacy(frame):
        entered.set()
        await release.wait()
        await send(frame)

    monkeypatch.setattr(legacy, "send_bytes", slow_legacy)
    pending = asyncio.create_task(
        manager.broadcast_bundle(1, "fr", "floor", b"\0\0" * 100000, "s1", 1, "Hi", "Salut", None, streaming_only=False)
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0.03)
        assert not pending.done() and not legacy.closed
        release.set()
        await asyncio.wait_for(pending, 1)
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert legacy.frames[-1][1] == b"\0\0" * 100000

    async def stalled_modern(frame):
        await asyncio.Event().wait()

    monkeypatch.setattr(modern, "send_bytes", stalled_modern)
    await manager.broadcast_bundle(1, "fr", "floor", b"\0\0", "s1", 1, "Hi", "Salut", None, streaming_only=True)
    assert not modern.frames and modern.closed


@pytest.mark.anyio
@pytest.mark.parametrize("chunks", [[b"\x01\x00\xff"], [b"\x01", b"\x00\xff"]])
async def test_elevenlabs_rejects_an_incomplete_sample_at_each_phrase_eof(monkeypatch, chunks):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Body()))) as client:
        monkeypatch.setattr(pg, "shared_http_client", client)
        pcm = AsyncMock()
        provider = elevenlabs.ElevenLabsTTSProvider("unused")
        for _ in range(2):
            with pytest.raises(RuntimeError, match="PCM sample"):
                await provider._stream("test", "Bonjour", "fr", pcm)
        assert [call.args[0] for call in pcm.await_args_list] == [b"\x01\x00"] * 2


@pytest.mark.anyio
async def test_inference_deadline_does_not_run_while_the_consumer_is_paused():
    async def chunks():
        yield "Bonjour "
        yield "monde."

    stream = wm.inference_deltas(chunks(), 0.01)
    try:
        assert await anext(stream) == "Bonjour "
        await asyncio.sleep(0.03)
        assert await anext(stream) == "monde."
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()


@pytest.mark.anyio
async def test_inference_read_timeout_terminates_the_pipeline(monkeypatch, audience):
    closed = asyncio.Event()

    async def chunks():
        try:
            yield "Bonjour "
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            await on_audio(b"\0\0")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    with pytest.raises(ExceptionGroup) as failure:
        await asyncio.wait_for(run_delivery(wm.inference_deltas(chunks(), 0.01)), 1)
    assert any(isinstance(exc, TimeoutError) for exc in failure.value.exceptions)
    assert closed.is_set()
    assert audience[1].frames[-1][0]["error"] == "pipeline_failed"


@pytest.mark.anyio
async def test_audio_arrives_before_translation_or_synthesis_completes(monkeypatch, audience):
    _, modern, legacy = audience
    first_audio, finish_translation, finish_speech, saved = (asyncio.Event() for _ in range(4))

    async def deltas():
        yield "Bonjour, "
        await finish_translation.wait()
        yield "tout le monde."

    async def speak(room, chunks, language, on_audio):
        async for chunk in chunks:
            await on_audio(b"\x01\x00")
            first_audio.set()
        await finish_speech.wait()
        return True

    async def completed(text):
        assert text == "Bonjour, tout le monde."
        saved.set()

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(deltas(), completed))
    try:
        await asyncio.wait_for(first_audio.wait(), 1)
        assert not task.done() and not saved.is_set()
        assert [audio for _, audio in modern.frames if audio] == [b"\x01\x00"]
        assert not any(audio for _, audio in legacy.frames)
        finish_translation.set()
        await asyncio.wait_for(saved.wait(), 1)
        assert not task.done(), "saving the translation must not wait for speech completion"
        finish_speech.set()
        await asyncio.wait_for(task, 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    audio_frames = [header for header, audio in modern.frames if audio]
    assert [header["audio_chunk_index"] for header in audio_frames] == [0, 1]
    assert modern.frames[-1][0]["audio_final"] is True
    assert modern.frames[-1][0]["audio_chunk_index"] == 2
    assert [audio for _, audio in legacy.frames if audio] == [b"\x01\x00" * 2]
    assert "audio_chunk_index" not in legacy.frames[-1][0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure,expected",
    [("unavailable", "tts_unavailable"), ("error", "tts_error"), ("early_return", "tts_unavailable")],
)
async def test_unavailable_or_failed_tts_does_not_deadlock_translation(monkeypatch, audience, failure, expected):
    async def deltas():
        for _ in range(100):
            yield "mot "

    async def speak(*args):
        if failure == "error":
            raise OSError("disconnected")
        return failure != "unavailable"

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    completed = AsyncMock()
    await asyncio.wait_for(run_delivery(deltas(), completed), 1)
    completed.assert_awaited_once_with(("mot " * 100).strip())
    assert audience[1].frames[-1][0]["error"] == expected
    assert audience[1].frames[-1][0]["audio_final"] is True


@pytest.mark.anyio
async def test_cancelled_producer_terminates_the_speech_queue(monkeypatch, audience):
    async def deltas():
        yield "Bonjour "
        raise asyncio.CancelledError

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            await on_audio(b"\0\0")
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    completed = AsyncMock()
    with pytest.raises(TranslationEngineError):
        await asyncio.wait_for(run_delivery(deltas(), completed), 0.5)
    completed.assert_not_awaited()
    assert audience[1].frames[-1][0]["error"] == "pipeline_failed"


@pytest.mark.anyio
async def test_cancellation_during_initial_broadcast_still_sends_terminal_frames(monkeypatch, audience):
    manager, modern, legacy = audience
    monkeypatch.setattr(streaming, "synthesize_stream", AsyncMock(return_value=False))
    announced = asyncio.Event()
    broadcast = manager.broadcast_bundle

    async def interrupted(*args, **kwargs):
        await broadcast(*args, **kwargs)
        if kwargs.get("streaming_only") is True and "audio_chunk_index" not in kwargs:
            announced.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(manager, "broadcast_bundle", interrupted)

    async def deltas():
        yield "Bonjour."

    task = asyncio.create_task(run_delivery(deltas()))
    await asyncio.wait_for(announced.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert modern.frames[-1][0].get("audio_final") is True
    assert legacy.frames[-1][0]["error"] == "pipeline_failed"


@pytest.mark.anyio
@pytest.mark.parametrize("provider_name", ["elevenlabs", "supertonic"])
async def test_failed_phrase_provider_closes_its_pending_token_read(monkeypatch, audience, provider_name):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    release = asyncio.Event()
    input_closed = asyncio.Event()

    async def tokens():
        try:
            yield "Bonjour le "
            await release.wait()
        finally:
            input_closed.set()

    if provider_name == "elevenlabs":
        provider = elevenlabs.ElevenLabsTTSProvider("unused")
        monkeypatch.setattr(provider, "_speak_phrase", AsyncMock(side_effect=OSError("failed")))
    else:
        provider = supertonic.SupertonicTTSProvider()

        def fail(*args):
            raise OSError("failed")

        monkeypatch.setattr(provider, "_synthesize_sync", fail)
    with pytest.raises(OSError):
        await asyncio.wait_for(
            provider.synthesize_stream(text_chunks=tokens(), language_code="fr", voice="F1", on_audio=AsyncMock()), 1
        )
    assert input_closed.is_set(), "the provider must join the shielded token read before recovery"


@pytest.mark.anyio
async def test_odd_network_chunks_preserve_pcm_samples(monkeypatch, audience):
    async def deltas():
        yield "Bonjour."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            pass
        for chunk in (b"\x01", b"\x02\x03", b"\x04"):
            await on_audio(chunk)
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    await run_delivery(deltas())
    assert b"".join(audio for _, audio in audience[1].frames) == b"\x01\x02\x03\x04"
    assert audience[1].frames[-1][0]["error"] is None


@pytest.mark.anyio
async def test_cancelled_pipeline_stops_the_speech_consumer(monkeypatch, audience):
    stopped = asyncio.Event()
    started = asyncio.Event()

    async def deltas():
        yield "Bonjour, "
        await asyncio.Event().wait()

    async def speak(room, chunks, language, on_audio):
        try:
            async for _ in chunks:
                await on_audio(b"\0\0")
                started.set()
        finally:
            stopped.set()

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(deltas()))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert audience[1].frames[-1][0]["error"] == "pipeline_failed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "text", ["Bonjour le monde sans ponctuation " * 5, "你好世界。下一句。", "A, B. C?", "https://example.test/path"]
)
async def test_spoken_phrases_preserve_every_character(text):
    async def tokens():
        for char in text:
            yield char

    phrases = [phrase async for phrase in spoken_phrases(tokens())]
    assert "".join(phrases) == text


@pytest.mark.anyio
async def test_phrase_deadline_does_not_cancel_a_stalled_token_read():
    release = asyncio.Event()
    cancelled = False

    async def tokens():
        nonlocal cancelled
        yield "Bonjour le "
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        yield "monde."

    phrases = spoken_phrases(tokens(), max_wait=0.01)
    assert await asyncio.wait_for(anext(phrases), 1) == "Bonjour le "
    assert not cancelled
    release.set()
    assert [phrase async for phrase in phrases] == ["monde."]


@pytest.mark.anyio
async def test_committed_chunks_translate_before_sentence_end(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    aggregator = CaptionAggregator(AsyncMock(), room_id=1)
    aggregator._allocate_floor_sequence = AsyncMock(side_effect=[CaptionAllocation(1), CaptionAllocation(2)])
    aggregator.partial_timing = AsyncMock(return_value={})
    aggregator.publish_final = AsyncMock()
    words = [f"word{i}" for i in range(16)]
    await aggregator.handle_chunk("demo-1-floor", " ".join(words))
    first = aggregator.publish_final.await_args.args[1]
    assert first == " ".join(words[:12])
    assert aggregator.states["demo-1-floor"].current_utterance == " ".join(words[12:])
    await aggregator.handle_clear("demo-1-floor")
    emitted = [call.args[1] for call in aggregator.publish_final.await_args_list]
    assert " ".join(emitted) == " ".join(words)


@pytest.mark.anyio
async def test_source_time_budget_releases_committed_words(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    aggregator = CaptionAggregator(AsyncMock(), room_id=1)
    aggregator._allocate_floor_sequence = AsyncMock(return_value=CaptionAllocation(1))
    aggregator.partial_timing = AsyncMock(return_value={})
    aggregator.publish_final = AsyncMock()
    await aggregator.handle_chunk("demo-1-floor", "We are discussing")
    aggregator.states["demo-1-floor"].buffered_since = time.monotonic() - 3
    await aggregator.handle_chunk("demo-1-floor", "live translation today")
    assert aggregator.publish_final.await_args.args[1] == "We are discussing live translation today"


STREAMS = {
    "openai": [
        {"choices": [{"delta": {"content": "Bonjour "}}]},
        {"choices": [{"delta": {"content": "monde."}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ],
    "anthropic": [
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Bonjour "}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "monde."}},
        {"type": "message_stop"},
    ],
    "gemini": [
        {"candidates": [{"content": {"parts": [{"text": "Bonjour "}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "monde."}]}, "finishReason": "STOP"}]},
    ],
}


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", STREAMS)
async def test_http_provider_streams_text_and_requires_completion(protocol):
    events = STREAMS[protocol]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    ) as client:
        result = [
            delta
            async for delta in stream_text(
                client, "https://provider.invalid", headers={}, payload={}, protocol=protocol
            )
        ]
    assert result == ["Bonjour ", "monde."]
    body = f"data: {json.dumps(events[0])}\n\n"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    ) as client:
        with pytest.raises(TranslationEngineError, match="completion"):
            _ = [
                delta
                async for delta in stream_text(
                    client, "https://provider.invalid", headers={}, payload={}, protocol=protocol
                )
            ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    ["data: []\n\n", "data: invalid\n\n", 'data: {"error": {}}\n\n', "data: {}", "data: " + "x" * 65537 + "\n\n"],
)
async def test_sse_rejects_malformed_or_truncated_events(body):
    response = httpx.Response(200, text=body)
    with pytest.raises(TranslationEngineError):
        _ = [event async for event in sse_events(response)]


@pytest.mark.anyio
async def test_worker_releases_engine_slot_and_saves_text_before_speech_finishes(monkeypatch, audience):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    finish_translation, finish_speech, audio = (asyncio.Event() for _ in range(3))

    class Engine(TranslationEngine):
        kind = EngineKind.LLM_API
        max_concurrency = 1

        async def translate_batch(self, *args, **kwargs):
            raise AssertionError("the worker must use streaming inference")

        async def translate_stream(self, *args, **kwargs):
            yield "Bonjour, "
            await finish_translation.wait()
            yield "tout le monde."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            await on_audio(b"\0\0")
            audio.set()
        await finish_speech.wait()
        return True

    configure("sqlite+aiosqlite://")
    await init_db()
    monkeypatch.setitem(wm.ENGINES, "groq", Engine())
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    wm.reset_worker_state()
    task = None
    try:
        async with get_session() as session:
            event = Event(slug="stream-test", display_name="Streaming")
            session.add(event)
            await session.flush()
            room = Room(event_id=event.id, display_name="Room")
            session.add(room)
            await session.flush()
            segment = TranscriptSegment(room_id=room.id, language_code="en", text="Hello everyone")
            session.add(segment)
            await session.flush()
        worker = wm.TranslationWorker(AsyncMock())
        task = asyncio.create_task(
            worker._translate_and_broadcast(
                event,
                room,
                "groq",
                "test",
                "unused",
                "fr",
                "French",
                "en",
                "English",
                segment.id,
                segment.text,
                "floor",
                "s1",
                1,
            )
        )
        await asyncio.wait_for(audio.wait(), 1)
        assert wm.scheduler_for("groq", "test", event.id).running == 1
        finish_translation.set()

        async def saved():
            while True:
                async with get_session() as session:
                    result = await session.scalar(select(TranscriptTranslation))
                    if result:
                        assert result.text == "Bonjour, tout le monde."
                        return
                await asyncio.sleep(0)

        await asyncio.wait_for(saved(), 1)
        assert not task.done()
        assert wm.scheduler_for("groq", "test", event.id).running == 0
        finish_speech.set()
        await asyncio.wait_for(task, 1)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        wm.reset_worker_state()
        await dispose()


class DeepgramSocket:
    def __init__(self):
        self.messages = []
        self.responses = asyncio.Queue()
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.responses.get()

    async def send(self, data):
        message = json.loads(data)
        self.messages.append(message)
        if message["type"] == "Flush":
            await self.responses.put(b"\x01\x00")
            await self.responses.put('{"type":"Flushed"}')


@pytest.mark.anyio
async def test_deepgram_ignores_non_object_control_messages(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    socket = DeepgramSocket()
    await socket.responses.put("[]")
    await socket.responses.put("null")
    monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))

    async def tokens():
        yield "Bonjour."

    pcm = AsyncMock()
    await asyncio.wait_for(
        deepgram.DeepgramTTSProvider("unused").synthesize_stream(
            text_chunks=tokens(), language_code="fr", voice="", on_audio=pcm
        ),
        1,
    )
    pcm.assert_awaited_once()


@pytest.mark.anyio
async def test_deepgram_socket_failure_does_not_cancel_caption_completion(monkeypatch, audience):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)

    class FailedSocket(DeepgramSocket):
        async def __anext__(self):
            item = await self.responses.get()
            if isinstance(item, ConnectionClosedError):
                raise item
            return item

    socket = FailedSocket()
    monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))
    provider = deepgram.DeepgramTTSProvider("unused")
    ready, release = asyncio.Event(), asyncio.Event()

    async def tokens():
        yield "Bonjour, "
        ready.set()
        await release.wait()
        yield "monde."

    async def speak(room, chunks, language, on_audio):
        await provider.synthesize_stream(text_chunks=chunks, language_code=language, voice="", on_audio=on_audio)
        return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    completed = AsyncMock()
    task = asyncio.create_task(run_delivery(tokens(), completed))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        await socket.responses.put(ConnectionClosedError(None, None))

        async def terminal_received():
            while not any(header.get("audio_final") for header, _ in audience[1].frames):
                await asyncio.sleep(0)

        await asyncio.wait_for(terminal_received(), 1)
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 1)
        completed.assert_awaited_once_with("Bonjour, monde.")
        assert audience[1].frames[-1][0]["error"] == "tts_error"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("provider_name", ["deepgram", "elevenlabs", "supertonic"])
async def test_real_tts_provider_consumes_phrases_before_token_stream_ends(monkeypatch, provider_name):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    ready, finish = asyncio.Event(), asyncio.Event()
    pcm = []
    socket = DeepgramSocket()
    if provider_name == "deepgram":
        monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))
        provider = deepgram.DeepgramTTSProvider("unused")
    elif provider_name == "elevenlabs":
        provider = elevenlabs.ElevenLabsTTSProvider("unused")

        async def request(model, text, language, on_audio, **context):
            await on_audio(b"\x01\x00")
            return False

        monkeypatch.setattr(provider, "_stream", request)
    else:
        provider = supertonic.SupertonicTTSProvider()
        monkeypatch.setattr(provider, "_synthesize_sync", lambda *args: b"\x01\x00")

    async def tokens():
        yield "Bonjour à tous, "
        await finish.wait()
        yield "la suite."

    async def on_audio(chunk):
        pcm.append(chunk)
        ready.set()

    task = asyncio.create_task(
        provider.synthesize_stream(
            text_chunks=tokens(),
            language_code="fr",
            voice="",
            on_audio=on_audio,
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), 1)
        assert not task.done() and not finish.is_set()
        finish.set()
        await asyncio.wait_for(task, 1)
        assert len(pcm) == 2
        if provider_name == "deepgram":
            assert socket.closed
            assert [msg["text"].strip() for msg in socket.messages if msg["type"] == "Speak"] == [
                "Bonjour à tous,",
                "la suite.",
            ]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("name,protocol", [("groq", "openai"), ("anthropic", "anthropic"), ("gemini", "gemini")])
async def test_real_engine_adapter_yields_before_http_stream_finishes(monkeypatch, name, protocol):
    release = asyncio.Event()
    requests = []
    events = STREAMS[protocol]

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(events[0])}\n\n".encode()
            await release.wait()
            for event in events[1:]:
                yield f"data: {json.dumps(event)}\n\n".encode()

    def request(req):
        requests.append(req)
        return httpx.Response(200, stream=Body(), headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
        monkeypatch.setattr(pg, "shared_http_client", client)
        result = ENGINES[name].translate_stream(
            Language("en", "English"),
            Language("fr", "French"),
            "Hello world",
            TranslationContext(persona="Conference interpreter", style="Formal"),
            model="test",
            api_key="unused",
        )
        assert await asyncio.wait_for(anext(result), 1) == "Bonjour "
        assert not release.is_set()
        payload = json.loads(requests[0].content)
        if name == "gemini":
            assert requests[0].url.params["alt"] == "sse"
            assert requests[0].url.path.endswith(":streamGenerateContent")
            prompt = payload["systemInstruction"]["parts"][0]["text"]
        elif name == "anthropic":
            assert payload["stream"] is True
            prompt = payload["system"]
        else:
            assert payload["stream"] is True
            prompt = payload["messages"][0]["content"]
        assert "Conference interpreter" in prompt and "Formal" in prompt
        release.set()
        assert [chunk async for chunk in result] == ["monde."]


@pytest.mark.anyio
async def test_caption_only_audience_does_not_synthesize_or_report_failure(monkeypatch, audience):
    async def chunks():
        yield "Bonjour."

    speak, completed = AsyncMock(), AsyncMock()
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    await streaming.deliver_stream(
        chunks(),
        room_id=1,
        language_code="fr",
        booth_id="floor",
        segment_id="s1",
        seq=1,
        caption="Hello",
        completed=completed,
        speech_required=lambda: False,
    )
    speak.assert_not_awaited()
    completed.assert_awaited_once_with("Bonjour.")
    assert audience[1].frames[-1][0]["error"] is None


@pytest.mark.anyio
async def test_stale_streaming_job_keeps_the_stale_status(monkeypatch, audience):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    monkeypatch.setattr(settings, "translation_max_lag_seconds", 0.001)
    monkeypatch.setitem(wm.ENGINES, "groq", SimpleNamespace(kind=EngineKind.LLM_API, max_concurrency=1))
    monkeypatch.setattr("portal.websockets.manager.tts_manager", audience[0])
    speak = AsyncMock()
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    wm.reset_worker_state()
    try:
        await wm.TranslationWorker(AsyncMock())._translate_and_broadcast(
            SimpleNamespace(id=1),
            SimpleNamespace(id=1, floor_ai_vocabulary_enabled=False),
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
            arrived_at=time.monotonic() - 1,
        )
        terminal = [header for header, _ in audience[1].frames if header.get("error")]
        assert terminal and all(header["error"] == "stale" for header in terminal)
        speak.assert_not_awaited()
    finally:
        wm.reset_worker_state()


@pytest.mark.anyio
async def test_deepgram_flush_budget_coalesces_tail_without_losing_text(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    socket = DeepgramSocket()
    monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))

    async def tokens():
        for i in range(25):
            yield f"clause{i}, "

    await deepgram.DeepgramTTSProvider("unused").synthesize_stream(
        text_chunks=tokens(),
        language_code="fr",
        voice="",
        on_audio=AsyncMock(),
    )
    assert sum(message["type"] == "Flush" for message in socket.messages) == 20
    assert "".join(message["text"] for message in socket.messages if message["type"] == "Speak") == "".join(
        f"clause{i}, " for i in range(25)
    )


@pytest.mark.anyio
async def test_speech_failure_releases_queue_while_translation_still_runs(monkeypatch, audience):
    release, failed = asyncio.Event(), asyncio.Event()
    completed = AsyncMock()

    async def chunks():
        yield "Bonjour "
        await release.wait()
        yield "le monde."

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            failed.set()
            raise OSError("speech socket disconnected")

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    task = asyncio.create_task(run_delivery(chunks(), completed))
    try:
        await asyncio.wait_for(failed.wait(), 1)

        async def terminal():
            while not any(header.get("audio_final") for header, _ in audience[1].frames):
                await asyncio.sleep(0)

        await asyncio.wait_for(terminal(), 1)
        assert not task.done() and completed.await_count == 0
        assert audience[1].frames[-1][0]["error"] == "tts_error"
        release.set()
        await asyncio.wait_for(task, 1)
        completed.assert_awaited_once_with("Bonjour le monde.")
        assert audience[1].frames[-1][0]["translation"] == "Bonjour le monde."
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_provider_returning_after_partial_audio_is_not_a_success(monkeypatch, audience):
    async def tokens():
        for _ in range(100):
            yield "word "

    async def speak(room, chunks, language, on_audio):
        async for _ in chunks:
            await on_audio(b"\0\0")
            return True

    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    await asyncio.wait_for(run_delivery(tokens()), 1)
    assert audience[1].frames[-1][0]["error"] == "tts_error"
    assert not any(audio for _, audio in audience[2].frames)


@pytest.mark.anyio
async def test_deepgram_failure_interrupts_a_wait_for_more_translation(monkeypatch):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    socket = DeepgramSocket()
    monkeypatch.setattr(deepgram, "websockets", SimpleNamespace(connect=lambda *args, **kwargs: socket))
    received = asyncio.Event()

    async def tokens():
        yield "Bonjour à tous, "
        await asyncio.Event().wait()

    async def audio(chunk):
        received.set()

    task = asyncio.create_task(
        deepgram.DeepgramTTSProvider("unused").synthesize_stream(
            text_chunks=tokens(),
            language_code="fr",
            voice="",
            on_audio=audio,
        )
    )
    try:
        await asyncio.wait_for(received.wait(), 1)
        await socket.responses.put('{"type":"Error"}')
        with pytest.raises(RuntimeError, match="rejected"):
            await asyncio.wait_for(task, 1)
        assert socket.closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_last_listener_leaving_skips_inference_and_speech(monkeypatch, audience):
    monkeypatch.setattr(settings, "streaming_interpretation_enabled", True)
    monkeypatch.setitem(wm.ENGINES, "groq", SimpleNamespace(kind=EngineKind.LLM_API, max_concurrency=1))
    monkeypatch.setattr(wm, "_audience", lambda *args: None)
    speak = AsyncMock()
    monkeypatch.setattr(streaming, "synthesize_stream", speak)
    wm.reset_worker_state()
    try:
        await wm.TranslationWorker(AsyncMock())._translate_and_broadcast(
            SimpleNamespace(id=1),
            SimpleNamespace(id=1, floor_ai_vocabulary_enabled=False),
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
            target_booth_id="demo-1-fr",
            recheck_audience=True,
        )
        speak.assert_not_awaited()
        assert all(header["error"] is None for header, _ in audience[1].frames)
    finally:
        wm.reset_worker_state()
