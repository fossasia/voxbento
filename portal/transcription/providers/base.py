from __future__ import annotations

import asyncio
import io
import logging
import time
import wave
from dataclasses import dataclass
from typing import AsyncGenerator, AsyncIterator, Awaitable, Callable

import httpx
from sqlalchemy.exc import SQLAlchemyError

from portal.config import settings
from portal.database import get_session
from portal.models import Event
from portal.transcription.constants import ProviderEnum
from portal.transcription.vocabulary import SpeechVocabulary
from portal.translations.vocabulary import speech_keyterms

logger = logging.getLogger(__name__)

# Statuses worth retrying; everything else (401/403/400/500…) is surfaced, not swallowed.
TRANSIENT_STATUS_CODES = (429, 502, 503, 504)


def is_retryable_transcription_error(exc: BaseException) -> bool:
    """Retry transient network/HTTP failures; let auth, quota and client errors propagate."""
    if isinstance(exc, (httpx.ReadTimeout, httpx.ConnectError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in TRANSIENT_STATUS_CODES
    return False


def pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def get_api_key(event: Event, provider: ProviderEnum) -> str | None:
    from portal.crypto import decrypt_val

    key_map = {
        ProviderEnum.OPENAI: event.encrypted_openai_api_key,
        ProviderEnum.DEEPGRAM: event.encrypted_deepgram_api_key,
        ProviderEnum.NVIDIA: event.encrypted_nvidia_api_key,
        ProviderEnum.ELEVENLABS: event.encrypted_elevenlabs_api_key,
        ProviderEnum.ATLASCLOUD: event.encrypted_atlascloud_api_key,
    }
    encrypted = key_map.get(provider)
    return decrypt_val(encrypted) if encrypted else None


@dataclass
class ProviderConfig:
    api_key: str | None
    # The event glossary's source terms, most important first, for providers that can bias recognition
    # (#1164). Filled once when the worker starts; empty means no biasing.
    terms: tuple[str, ...] = ()
    #: Text local Whisper reads as preceding speech, e.g. glossary terms to spell as written.
    prompt: str | None = None
    #: Glossary terms for the recogniser to listen for. Empty: the room's glossary is looked up as before.
    keyterms: tuple[str, ...] = ()

    vocabulary: SpeechVocabulary | None = None

    def get_key(self) -> str | None:
        return self.api_key


@dataclass
class BoothTranscriptionState:
    booth_id: str
    overlap_buffer: bytes = b""
    chunks_dropped_total: int = 0
    consecutive_drops: int = 0
    inference_latency_avg_ms: float = 0.0


class TranscriptionProvider:
    # PCM rate ffmpeg outputs for this provider
    sample_rate = 16000

    async def process_chunk(
        self,
        chunk: bytes,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_state: BoothTranscriptionState | None = None,
    ) -> str:
        raise NotImplementedError

    async def run_stream(
        self,
        process: asyncio.subprocess.Process,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        broadcast_callback,
        booth_id: str,
        room_id: int | None = None,
    ) -> None:
        from portal.transcription.aggregator import CaptionAggregator

        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id, vocabulary=config.vocabulary)
        chunk_seconds = min(3.0, settings.streaming_caption_max_seconds) if aggregator.streaming else 3.0
        chunk_size_bytes = int(self.sample_rate * chunk_seconds) * 2

        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)
        drain_requested = asyncio.Event()
        booth_state = BoothTranscriptionState(booth_id=booth_id)

        async def audio_reader_task() -> bool:
            """Report whether stdout reached EOF. FFmpeg can exit with audio still buffered."""
            while True:
                try:
                    chunk = await process.stdout.readexactly(chunk_size_bytes)
                except asyncio.IncompleteReadError as e:
                    if e.partial:
                        # Wake paused inference before waiting for space for the last words.
                        drain_requested.set()
                        await queue.put(e.partial)
                    return True
                except Exception as e:
                    logger.error("[%s] Reader error: %s", booth_id, e)
                    return False

                if not chunk:
                    return True

                # Drop old audio only to keep up with a live source. Drain an exited process in order.
                if process.returncode is not None:
                    drain_requested.set()
                elif queue.full():
                    queue.get_nowait()
                    booth_state.chunks_dropped_total += 1
                    booth_state.consecutive_drops += 1
                    logger.warning(
                        "[%s] Inference lagging: dropped oldest audio chunk. Total dropped: %s",
                        booth_id,
                        booth_state.chunks_dropped_total,
                    )
                await queue.put(chunk)

        def reader_finished(_: asyncio.Task[bool]) -> None:
            drain_requested.set()
            # Shut down only once all the buffered audio has been queued.
            queue.shutdown()

        reader = asyncio.create_task(audio_reader_task())
        reader.add_done_callback(reader_finished)
        try:
            consecutive_errors = 0
            while True:
                try:
                    chunk = await queue.get()
                except asyncio.QueueShutDown:
                    reached_eof = reader.result()
                    if reached_eof:
                        await aggregator.handle_clear(booth_id, broadcast_if_empty=False)
                    break

                if booth_state.consecutive_drops > 3:
                    logger.error("[%s] Overload protection triggered. Pausing inference for up to 10s.", booth_id)
                    while not queue.empty():
                        queue.get_nowait()
                    await broadcast_callback(booth_id, "[Server overloaded - transcription temporarily paused]")
                    try:
                        async with asyncio.timeout(10):
                            await drain_requested.wait()
                    except TimeoutError:
                        pass
                    booth_state.consecutive_drops = 0
                    consecutive_errors = 0
                    continue

                t0 = time.time()
                try:
                    text = await self.process_chunk(
                        chunk, language_code, model_variant, config, booth_state=booth_state
                    )
                    consecutive_errors = 0
                    booth_state.consecutive_drops = 0

                    if text:
                        logger.debug(f"[{booth_id}] Transcribed: {text}")
                        await aggregator.handle_chunk(booth_id, text)
                    else:
                        await aggregator.handle_clear(booth_id)
                except Exception as e:
                    consecutive_errors += 1
                    logger.error(f"[{booth_id}] Provider error ({consecutive_errors}/3): {e}")
                    if consecutive_errors >= 3:
                        await broadcast_callback(booth_id, "[Transcription provider failed. Check logs.]")
                        break
                finally:
                    latency = (time.time() - t0) * 1000
                    if booth_state.inference_latency_avg_ms == 0:
                        booth_state.inference_latency_avg_ms = latency
                    else:
                        booth_state.inference_latency_avg_ms = (
                            0.8 * booth_state.inference_latency_avg_ms + 0.2 * latency
                        )

                    if latency > 3000:
                        logger.warning(f"[{booth_id}] Inference slow: {latency:.0f}ms")
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await aggregator.close()


@dataclass(frozen=True)
class AudioFrame:
    """
    Represents a discrete chunk of audio data.
    `start_timestamp` is audio-relative (derived strictly from bytes read / sample rate),
    NOT monotonic wall-clock, ensuring it strictly aligns with the audio stream's true duration.
    """

    data: bytes
    start_timestamp: float
    duration: float
    seq: int


class AudioIngester:
    def __init__(
        self, process: asyncio.subprocess.Process, sample_rate: int = 16000, channels: int = 1, sample_width: int = 2
    ):
        self.process = process
        self.sample_rate = sample_rate
        self.channels = channels
        self.sample_width = sample_width
        self.bytes_per_second = sample_rate * channels * sample_width

    async def stream(self, chunk_size: int = 4096) -> AsyncGenerator[AudioFrame, None]:
        seq = 0
        total_bytes = 0
        while self.process.returncode is None:
            try:
                chunk = await self.process.stdout.read(chunk_size)
                if not chunk:
                    break
                duration = len(chunk) / self.bytes_per_second
                start_timestamp = total_bytes / self.bytes_per_second
                yield AudioFrame(data=chunk, start_timestamp=start_timestamp, duration=duration, seq=seq)
                seq += 1
                total_bytes += len(chunk)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"AudioIngester error: {e}")
                break


class StreamingProvider:
    async def process_stream(
        self,
        audio_generator: AsyncIterator[AudioFrame],
        aggregator,
        notify_gap: Callable[[float, float], Awaitable[None]],
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_id: str,
    ) -> None:
        raise NotImplementedError


#: Glossary terms are optional: a slow lookup must not hold up captions.
GLOSSARY_LOOKUP_TIMEOUT = 2.0


async def _read_glossary_terms(room_id: int, max_terms: int, budget: int, cost: Callable[[str], int]) -> list[str]:
    async with get_session() as session:
        return await speech_keyterms(session, room_id, max_terms=max_terms, budget=budget, cost=cost)


async def load_glossary_terms(
    room_id: int | None, *, max_terms: int, budget: int, cost: Callable[[str], int]
) -> list[str]:
    """The room's glossary source terms within a provider's limits (see ``speech_keyterms``).

    Empty when there is no room or the terms cannot be read in time: captions without them beat none.
    """
    if room_id is None:
        return []
    try:
        return await asyncio.wait_for(
            _read_glossary_terms(room_id, max_terms, budget, cost), timeout=GLOSSARY_LOOKUP_TIMEOUT
        )
    # Before OSError, which TimeoutError is a kind of.
    except TimeoutError:
        logger.warning(
            "Glossary lookup for room %s took over %ss; captions start without it", room_id, GLOSSARY_LOOKUP_TIMEOUT
        )
    # A refused or dropped database connection is an OSError, not a SQLAlchemyError.
    except (SQLAlchemyError, OSError):
        logger.exception("Could not load glossary terms for room %s", room_id)
    return []
