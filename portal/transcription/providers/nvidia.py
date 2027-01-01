from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Iterator

from portal.transcription.aggregator import CaptionAggregator, RunningTranscript
from portal.transcription.providers.base import BoothTranscriptionState, ProviderConfig, TranscriptionProvider

logger = logging.getLogger(__name__)


def audio_chunks(source: queue.Queue[bytes]) -> Iterator[bytes]:
    while True:
        try:
            chunk = source.get()
        except queue.ShutDown:
            return
        yield chunk


async def finish_audio(audio: queue.Queue[bytes], worker: asyncio.Future) -> None:
    """Drain admitted audio without blocking the event loop on a full queue."""
    audio.shutdown()
    await worker


class NVIDIAProvider(TranscriptionProvider):
    async def process_chunk(
        self,
        chunk: bytes,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_state: BoothTranscriptionState | None = None,
    ) -> str:
        return ""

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
        try:
            import riva.client as rc
        except ImportError:
            raise RuntimeError("nvidia-riva-client is not installed. Please install the [nvidia] extra.")

        api_key = config.get_key()
        if not api_key:
            logger.error("NVIDIA API key missing")
            return

        riva_lang = "en-US" if language_code == "en" else language_code

        from portal.config import settings

        function_id = settings.nvidia_function_id
        if not function_id:
            logger.error("NVIDIA_FUNCTION_ID is not configured in the environment.")
            return

        auth = rc.Auth(
            use_ssl=True,
            uri="grpc.nvcf.nvidia.com:443",
            metadata_args=[["function-id", function_id], ["authorization", f"Bearer {api_key}"]],
        )
        asr_service = rc.ASRService(auth)

        config_rc = rc.RecognitionConfig(
            encoding=rc.AudioEncoding.LINEAR_PCM,
            sample_rate_hertz=16000,
            audio_channel_count=1,
            language_code=riva_lang,
            max_alternatives=1,
            enable_automatic_punctuation=True,
        )

        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id, vocabulary=config.vocabulary)

        try:
            streaming_config = rc.StreamingRecognitionConfig(config=config_rc, interim_results=True)

            owner = asyncio.current_task()
            cancelled = False
            publishing = set()

            async def deliver(publish, transcript: str) -> None:
                # A queued handover can start after the caller has already handled cancellation.
                if cancelled or owner.cancelling():
                    return
                task = asyncio.current_task()
                publishing.add(task)
                try:
                    await publish(transcript)
                finally:
                    publishing.discard(task)

            consecutive_errors = 0
            while process.returncode is None:
                if aggregator.streaming:
                    await aggregator.handle_clear(booth_id, broadcast_if_empty=False, confirmed_only=True)
                try:
                    q: queue.Queue[bytes] = queue.Queue(maxsize=100)
                    # Each connection is a new recognition stream, counting its words from zero.
                    running = RunningTranscript(aggregator, booth_id)
                    # Captions handed over from the recognition thread and not yet published. The thread adds
                    # to it while the loop removes from it, hence the lock. Once the stream ends nothing more is
                    # handed over, so a late result can't come out after the next stream's captions.
                    pending = set()
                    pending_lock = threading.Lock()
                    ended = threading.Event()

                    def hand_over(publish, transcript, pending=pending, pending_lock=pending_lock, ended=ended):
                        def published(done):
                            with pending_lock:
                                pending.discard(done)
                            if not done.cancelled() and done.exception() is not None:
                                logger.error(f"[{booth_id}] NVIDIA caption failed: {done.exception()}")

                        with pending_lock:
                            if ended.is_set():
                                return
                            future = asyncio.run_coroutine_threadsafe(deliver(publish, transcript), loop)
                            pending.add(future)
                        future.add_done_callback(published)

                    stop_event = threading.Event()

                    loop = asyncio.get_running_loop()

                    def run_riva_sync(stop_ev, running, hand_over, audio):
                        try:
                            responses = asr_service.streaming_response_generator(audio, streaming_config)
                            for response in responses:
                                if stop_ev.is_set():
                                    break
                                if not response.results:
                                    continue
                                for result in response.results:
                                    if not result.alternatives:
                                        continue
                                    transcript = result.alternatives[0].transcript.strip()
                                    # An empty final still ends the segment, so the next one counts its words from zero.
                                    if not transcript and not result.is_final:
                                        continue

                                    publish = running.final if result.is_final else running.interim
                                    hand_over(publish, transcript)
                        except Exception as e:
                            logger.error(f"[{booth_id}] NVIDIA streaming error: {e}")

                    thread_task = loop.run_in_executor(
                        None, run_riva_sync, stop_event, running, hand_over, audio_chunks(q)
                    )

                    try:
                        consecutive_errors = 0
                        while True:
                            try:
                                chunk = await process.stdout.read(4096)
                            except Exception as e:
                                logger.error("[%s] Error reading stdout: %s", booth_id, e)
                                chunk = b""

                            if not chunk:
                                # A sentinel can block the event loop if Riva stopped reading a full queue.
                                # A graceful shutdown lets a healthy reader finish every admitted chunk.
                                await finish_audio(q, thread_task)
                                return

                            try:
                                q.put_nowait(chunk)
                            except queue.Full:
                                # Queue is full because thread died or froze, break to reconnect
                                break
                    finally:
                        stop_event.set()
                        q.shutdown(immediate=True)
                        # Publish what this stream recognised before it returns or the next one starts. A stop
                        # doesn't wait for it: a listener that stopped reading would hold the booth's stop up.
                        with pending_lock:
                            ended.set()
                            unpublished = list(pending)
                        if unpublished and not owner.cancelling():
                            # Stop must reach the owner immediately even during the final drain.
                            await asyncio.shield(
                                asyncio.gather(*map(asyncio.wrap_future, unpublished), return_exceptions=True)
                            )

                except asyncio.CancelledError:
                    cancelled = True
                    # Cancelling the thread-safe futures alone schedules task cancellation a turn too late.
                    for task in publishing:
                        task.cancel()
                    raise
                except Exception as e:
                    consecutive_errors += 1
                    logger.error(f"[{booth_id}] NVIDIA streaming loop failed ({consecutive_errors}): {e}")
                    if consecutive_errors >= 5:
                        logger.error(f"[{booth_id}] NVIDIA Realtime connection repeatedly failed. Giving up.")
                        break
                    await asyncio.sleep(2)
        finally:
            await aggregator.close()
