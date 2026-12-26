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
CANCELLATION_GRACE_SECONDS = 5.0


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
    delivered: Callable[[], None] | None = None,
) -> None:
    """Run inference independently of delivery, bounded by the segment character cap.

    Old tabs receive one atomic audio bundle; clients that advertised streaming
    receive numbered PCM chunks and an explicit terminal marker instead.
    """
    parts: list[str] = []
    pending_text = ""
    text_length = 0
    text_finished = False
    text_changed = asyncio.Event()
    announce_changed = asyncio.Event()
    legacy_audio = bytearray()
    leftover = b""
    audio_index = 0
    error: str | None = None
    drained = False
    production_completed = False
    legacy_ready = asyncio.Event()
    initial_ready = asyncio.Event()
    aborting = False
    text_ready = asyncio.Event()
    last_final: tuple[str, str | None] | None = None

    async def send(audio: bytes = b"", *, final: bool = False) -> None:
        nonlocal last_final
        await initial_ready.wait()
        translation = "".join(parts)
        final_state = (translation, error)
        if final and last_final == final_state:
            return
        await tts_manager.broadcast_bundle(
            room_id,
            language_code,
            booth_id,
            audio,
            segment_id,
            seq,
            caption,
            translation,
            error,
            audio_pending=not final,
            audio_chunk_index=audio_index,
            audio_final=final,
            streaming_only=True,
        )
        if final:
            # A later completed translation still updates history after speech failed.
            last_final = final_state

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
        nonlocal production_completed, pending_text, text_length, text_finished
        try:
            async with aclosing(chunks):
                async for delta in chunks:
                    if not isinstance(delta, str):
                        raise TranslationEngineError("Translation delta must be text")
                    if not delta:
                        continue
                    if text_length + len(delta) > MAX_TRANSLATION_CHARS:
                        raise TranslationEngineError("Translation exceeds the segment limit")
                    text_length += len(delta)
                    parts.append(delta)
                    # Coalesce unread text rather than await speech's queue capacity.
                    # Both this mailbox and the full transcript share the hard cap.
                    pending_text += delta
                    text_ready.set()
                    text_changed.set()
                    announce_changed.set()
        finally:
            text_finished = True
            text_ready.set()
            text_changed.set()
            announce_changed.set()
        await completed("".join(parts).strip())
        production_completed = True
        legacy_ready.set()

    async def legacy_updates() -> None:
        # One owned task preserves initial/text-ready order without putting any
        # legacy write in the inference or streaming-audio task group.
        await tts_manager.broadcast_bundle(
            room_id,
            language_code,
            booth_id,
            b"",
            segment_id,
            seq,
            caption,
            "",
            None,
            audio_pending=True,
            streaming_only=False,
        )
        await legacy_ready.wait()
        if production_completed:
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
            if delivered is not None:
                delivered()

    async def initial() -> None:
        try:
            await tts_manager.broadcast_bundle(
                room_id,
                language_code,
                booth_id,
                b"",
                segment_id,
                seq,
                caption,
                "",
                None,
                audio_pending=True,
                streaming_only=True,
            )
        finally:
            initial_ready.set()

    async def announce() -> None:
        published_length = 0
        while True:
            await announce_changed.wait()
            announce_changed.clear()
            if (
                error is None
                and text_length > published_length
                and (published_length == 0 or text_length - published_length >= 32 or text_finished)
            ):
                published_length = text_length
                await send()
            if text_finished:
                return

    async def text() -> AsyncIterator[str]:
        nonlocal drained, pending_text
        while True:
            if pending_text:
                delta, pending_text = pending_text, ""
                yield delta
            elif text_finished:
                drained = True
                return
            else:
                text_changed.clear()
                await text_changed.wait()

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
        # A provider can stop consuming early. Join the remaining text without
        # opening another speech request or affecting inference's engine slot.
        async for _ in text():
            pass

    legacy_task = asyncio.create_task(legacy_updates())
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(initial())
            group.create_task(produce())
            group.create_task(consume())
            group.create_task(announce())
        if not production_completed:
            aborting = True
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
        aborting = True
        if len(exc.exceptions) == 1 and isinstance(exc.exceptions[0], StaleTranslationJob):
            error = "stale"
            raise exc.exceptions[0] from exc
        error = "pipeline_failed"
        raise
    except asyncio.CancelledError:
        # Cancellation must stop both producers and still terminate any chunks
        # already sent. Re-raise so the scheduler retains its normal failure policy.
        error = "pipeline_failed"
        aborting = True
        raise
    finally:
        # A child cancelled before its first instruction cannot set its own event.
        initial_ready.set()
        legacy_ready.set()

        async def finish_legacy() -> None:
            try:
                await legacy_task
            except asyncio.CancelledError:
                if not aborting:
                    raise
            finally:
                # A cancellation may interrupt an initial/text-ready write. Its
                # socket is removed by the manager; other legacy tabs still end.
                async with asyncio.timeout(CANCELLATION_GRACE_SECONDS if aborting else None):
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

        async def finalize() -> None:
            # Neither audience's finalization is a prerequisite for the other's.
            async with asyncio.TaskGroup() as group:
                group.create_task(send(final=True))
                group.create_task(finish_legacy())

        finalizer = asyncio.create_task(finalize())
        loop = asyncio.get_running_loop()
        deadline = None
        expired = False
        interrupted: asyncio.CancelledError | None = None
        while not finalizer.done():
            if aborting and deadline is None and not expired:
                legacy_task.cancel()
                deadline = loop.time() + CANCELLATION_GRACE_SECONDS
            try:
                done, _ = await asyncio.wait(
                    (finalizer,), timeout=max(0.0, deadline - loop.time()) if deadline is not None else None
                )
            except asyncio.CancelledError as exc:
                # Repeated parent cancellation must not orphan final sends or
                # restart their grace period. Socket cancellation closes in the manager.
                aborting = True
                interrupted = exc
                continue
            if not done:
                finalizer.cancel()
                expired = True
                deadline = None
        # Retrieve every owned task's result, including cancellation and errors.
        if not finalizer.cancelled():
            failure = finalizer.exception()
            if failure is not None:
                if not aborting:
                    raise failure
                logger.error("Streaming finalization failed during cancellation: %s", failure)
        if interrupted is not None:
            raise interrupted
