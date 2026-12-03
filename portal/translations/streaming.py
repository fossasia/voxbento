"""Bounded translation-to-speech pipeline; provider output reaches the socket immediately."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing

import httpx

from portal.translations.engine import TranslationEngineError
from portal.translations.scheduler import StaleTranslationJob
from portal.tts.worker import synthesize_stream
from portal.websockets.manager import tts_manager

logger = logging.getLogger(__name__)
MAX_TRANSLATION_CHARS = 16384
MAX_LEGACY_AUDIO_BYTES = 8 * 1024 * 1024
SPEECH_TIMEOUT_SECONDS = 60.0


async def deliver_stream(
    chunks: AsyncGenerator[str, None],
    *,
    room_id: int,
    language_code: str,
    booth_id: str,
    segment_id: str,
    seq: int,
    caption: str,
    completed: Callable[[str], Awaitable[None]],
    speech_required: Callable[[], bool] | None = None,
) -> None:
    """Run translation and synthesis concurrently with bounded token backpressure.

    Old tabs receive one atomic audio bundle; clients that advertised streaming
    receive numbered PCM chunks and an explicit terminal marker instead.
    """
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=8)
    parts: list[str] = []
    legacy_audio = bytearray()
    leftover = b""
    audio_index = 0
    error: str | None = None
    drained = False
    production_completed = False
    text_ready = asyncio.Event()

    async def send(audio: bytes = b"", *, final: bool = False) -> None:
        await tts_manager.broadcast_bundle(
            room_id,
            language_code,
            booth_id,
            audio,
            segment_id,
            seq,
            caption,
            "".join(parts),
            error,
            audio_pending=not final,
            audio_chunk_index=audio_index,
            audio_final=final,
            streaming_only=True,
        )

    async def on_audio(chunk: bytes) -> None:
        nonlocal leftover, audio_index
        # HTTP chunk boundaries need not align with 16-bit PCM samples.
        data = leftover + chunk
        usable = len(data) - len(data) % 2
        leftover = data[usable:]
        if not usable:
            return
        audio = data[:usable]
        if len(legacy_audio) + len(audio) > MAX_LEGACY_AUDIO_BYTES:
            raise RuntimeError("Speech output exceeds the segment limit")
        legacy_audio.extend(audio)
        await send(audio)
        audio_index += 1

    async def produce() -> None:
        nonlocal production_completed
        length = 0
        published_length = 0
        try:
            async with aclosing(chunks):
                async for delta in chunks:
                    if not isinstance(delta, str):
                        raise TranslationEngineError("Translation delta must be text")
                    length += len(delta)
                    if length > MAX_TRANSLATION_CHARS:
                        raise TranslationEngineError("Translation exceeds the segment limit")
                    parts.append(delta)
                    await queue.put(delta)
                    text_ready.set()
                    if error is None and (published_length == 0 or length - published_length >= 32):
                        await send()
                        published_length = length
            queue.shutdown()
            text_ready.set()
            await completed("".join(parts).strip())
            production_completed = True
            await tts_manager.broadcast_bundle(
                room_id,
                language_code,
                booth_id,
                b"",
                segment_id,
                seq,
                caption,
                "".join(parts).strip(),
                None,
                audio_pending=True,
                streaming_only=False,
            )
        finally:
            # Unlike a single sentinel, shutdown wakes every current/future reader
            # after the queued text drains, including recovery after cancellation.
            queue.shutdown()
            text_ready.set()

    async def text() -> AsyncIterator[str]:
        nonlocal drained
        while True:
            try:
                delta = await queue.get()
            except asyncio.QueueShutDown:
                drained = True
                return
            yield delta

    async def consume() -> None:
        nonlocal error
        try:
            await text_ready.wait()
            if not parts:
                return
            async with asyncio.timeout(SPEECH_TIMEOUT_SECONDS):
                if speech_required is None or speech_required():
                    available = await synthesize_stream(room_id, text(), language_code, on_audio)
                    if not available:
                        error = "tts_unavailable"
                    elif not drained:
                        error = "tts_error" if audio_index else "tts_unavailable"
        except TimeoutError:
            error = "tts_timeout"
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            logger.exception("Streamed speech failed for room %s, language %s", room_id, language_code)
            error = "tts_error"
        if error is not None:
            # Let the voice queue recover now. Translation can still finish and
            # publish its full text; a later terminal update never replays audio.
            await send(final=True)
        # A provider can return before consuming all text (missing voice, refused
        # model, closed socket). Drain it so inference cannot deadlock on a full queue.
        async for _ in text():
            pass

    try:
        await tts_manager.broadcast_bundle(
            room_id, language_code, booth_id, b"", segment_id, seq, caption, "", None, audio_pending=True
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(produce())
            group.create_task(consume())
        if not production_completed:
            error = "pipeline_failed"
            raise TranslationEngineError("Translation producer stopped before completion")
        if leftover:
            error = "tts_error"
        if (
            not audio_index
            and "".join(parts).strip()
            and error is None
            and (speech_required is None or speech_required())
        ):
            error = "tts_unavailable"
    except ExceptionGroup as exc:
        if len(exc.exceptions) == 1 and isinstance(exc.exceptions[0], StaleTranslationJob):
            error = "stale"
            raise exc.exceptions[0] from exc
        error = "pipeline_failed"
        raise
    except asyncio.CancelledError:
        # Cancellation must stop both producers and still terminate any chunks
        # already sent. Re-raise so the scheduler retains its normal failure policy.
        error = "pipeline_failed"
        raise
    finally:
        # A cancellation raised inside TaskGroup has already joined its children.
        await send(final=True)
        await tts_manager.broadcast_bundle(
            room_id,
            language_code,
            booth_id,
            bytes(legacy_audio) if error is None else b"",
            segment_id,
            seq,
            caption,
            "".join(parts).strip(),
            error,
            audio_pending=False,
            streaming_only=False,
        )
