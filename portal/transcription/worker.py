from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from enum import Enum
from typing import Dict

import portal.webhooks.worker as _wh_worker
from portal import usage
from portal.config import settings
from portal.transcription.constants import RETIRED_OPENAI_REALTIME_MODELS
from portal.transcription.process import FfmpegProcess
from portal.transcription.providers.atlascloud import AtlasCloudProvider
from portal.transcription.providers.base import ProviderConfig
from portal.transcription.providers.deepgram import DeepgramProvider
from portal.transcription.providers.elevenlabs import ElevenLabsProvider
from portal.transcription.providers.local import LocalProvider
from portal.transcription.providers.nvidia import NVIDIAProvider
from portal.transcription.providers.openai import OpenAIProvider
from portal.transcription.vocabulary import VOCABULARY_LOOKUP_TIMEOUT, load_speech_vocabulary
from portal.webhooks.events import BOOTH_TRANSCRIPTION_STARTED, BOOTH_TRANSCRIPTION_STOPPED
from portal.webhooks.payloads import booth_payload

logger = logging.getLogger(__name__)

PROVIDERS = {
    "atlascloud": AtlasCloudProvider(),
    "local": LocalProvider(),
    "openai": OpenAIProvider(),
    "deepgram": DeepgramProvider(),
    "nvidia": NVIDIAProvider(),
    "elevenlabs": ElevenLabsProvider(),
}

active_workers_lock = asyncio.Lock()
# Backward-compatibility alias; live capacity checks read settings.max_transcription_workers
MAX_TOTAL_WORKERS = settings.max_transcription_workers


class WorkerCapacityError(ValueError):
    """Raised when starting a worker would exceed max_transcription_workers."""


class State(Enum):
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"


class TranscriptionWorkerSession:
    def __init__(
        self,
        event_slug: str,
        language_code: str,
        booth_id: str,
        broadcast_callback,
        provider_name: str,
        model_size: str,
        config: ProviderConfig,
        transcription_language: str | None = None,
        room_id: int | None = None,
    ):
        self.session_id = str(uuid.uuid4())
        self.event_slug = event_slug
        self.language_code = language_code
        self.booth_id = booth_id
        self.broadcast_callback = broadcast_callback
        self.provider_name = provider_name
        self.model_size = model_size
        self.config = config
        self.transcription_language = transcription_language
        self.room_id = room_id

        self.state = State.STARTING
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.loop_entered = False
        # Set once the first ffmpeg process is up, or once the loop ends without ever getting one.
        self.ready = asyncio.Event()
        self.start_error: BaseException | None = None

        from portal.booth_identity import make_mediamtx_path

        channel_path = make_mediamtx_path(self.event_slug, self.room_id, self.language_code)
        self.rtsp_url = f"{settings.mediamtx_rtsp_base}/{channel_path}"
        self.provider = PROVIDERS.get(self.provider_name, PROVIDERS["local"])
        self.sample_rate = str(self.provider.sample_rate)

    def start(self):
        if self.task:
            return
        logger.info(f"[{self.booth_id}][{self.session_id}] Session started in state STARTING")
        self.task = asyncio.create_task(self._run_loop())
        self.task.add_done_callback(self._on_finished)

    def _on_finished(self, task: asyncio.Task) -> None:
        if active_workers.get(self.booth_id) is self:
            active_workers.pop(self.booth_id)
        if not task.cancelled():
            exception = task.exception()
            if exception is not None:
                logger.error(
                    "[%s][%s] Transcription worker ended unexpectedly",
                    self.booth_id,
                    self.session_id,
                    exc_info=(type(exception), exception, exception.__traceback__),
                )
        if self.room_id is not None:
            from portal.meeting_analysis.auto import schedule_auto_report

            schedule_auto_report(self.room_id, self.language_code, lambda: self.booth_id in active_workers)

    def stop(self):
        if self.state in (State.STOPPING, State.STOPPED):
            return
        logger.info(f"[{self.booth_id}][{self.session_id}] Session stopping")
        self.state = State.STOPPING
        self.stop_event.set()
        if self.task and self.loop_entered:
            self.task.cancel()

    async def wait_until_stopped(self):
        """Wait for the session task to finish without letting a cancelled caller cut its cleanup short."""
        if self.task:
            # wait() neither cancels the task nor raises its outcome, so only the caller's own cancellation propagates.
            await asyncio.wait([self.task])
            if not self.task.cancelled() and (e := self.task.exception()):
                logger.error(f"[{self.booth_id}][{self.session_id}] Task ended with exception: {e}")

    def _count_audio(self, seconds: float) -> None:
        # The provider and model that actually run: an unknown name falls back to local Whisper, OpenAI
        # streams a retired realtime model with its replacement, ElevenLabs only streams its realtime
        # model, and NVIDIA runs the function set for the server, not the booth's model setting.
        provider = self.provider_name if self.provider_name in PROVIDERS else "local"
        if provider == "openai":
            model = RETIRED_OPENAI_REALTIME_MODELS.get(self.model_size, self.model_size)
        elif provider == "elevenlabs":
            model = "scribe_v2_realtime"
        elif provider == "nvidia":
            model = settings.nvidia_function_id or ""
        else:
            model = self.model_size
        usage.record(
            usage.TRANSCRIPTION,
            seconds,
            event_slug=self.event_slug,
            room_id=self.room_id,
            provider=provider,
            model=model,
            language_code=self.language_code,
        )

    async def _run_loop(self):
        """Run provider retries, audio capture, and webhook/model cleanup on exit."""
        self.loop_entered = True
        retry_count = 0
        try:
            # Looked up once for the whole session: ffmpeg retries below reuse the same terms.
            if self.state != State.STOPPING:
                vocabulary = await load_speech_vocabulary(self.event_slug, self.room_id, self.language_code)
                if vocabulary.keyterms or isinstance(self.provider, (DeepgramProvider, ElevenLabsProvider)):
                    # Even an empty snapshot prevents a second, room-wide lookup by streaming providers.
                    self.config = dataclasses.replace(
                        self.config, terms=vocabulary.terms, vocabulary=vocabulary
                    )
            while self.state != State.STOPPING:
                # Narrow the race window: check STOPPING immediately before spawning ffmpeg
                if self.state == State.STOPPING:
                    break

                self.state = State.RUNNING
                # Once per session: while the booth has no audio, ffmpeg is started again every second.
                if retry_count == 0:
                    await _wh_worker.enqueue_webhook(
                        BOOTH_TRANSCRIPTION_STARTED, booth_payload(self.booth_id, session_id=self.session_id)
                    )

                # The context manager entirely encapsulates ffmpeg process lifecycle and cleanup.
                async with FfmpegProcess(self.rtsp_url, self.sample_rate, self.booth_id) as process:
                    self.ready.set()
                    process = usage.MeteredProcess(process, self.provider.sample_rate, self._count_audio)
                    try:
                        actual_language = self.transcription_language or self.language_code
                        if actual_language == "floor":
                            actual_language = ""

                        from portal.transcription.providers.base import AudioIngester, StreamingProvider

                        if isinstance(self.provider, StreamingProvider):
                            ingester = AudioIngester(process, sample_rate=self.sample_rate)
                            from portal.transcription.aggregator import CaptionAggregator

                            aggregator = CaptionAggregator(
                                self.broadcast_callback, room_id=self.room_id, vocabulary=self.config.vocabulary
                            )

                            async def notify_gap(start: float, end: float):
                                logger.warning(f"[{self.booth_id}] Audio gap: {start:.1f}s - {end:.1f}s")
                                await self.broadcast_callback(
                                    self.booth_id, f"[Audio gap: {end - start:.1f}s skipped to catch up]"
                                )

                            await self.provider.process_stream(
                                ingester.stream(),
                                aggregator,
                                notify_gap,
                                language_code=actual_language,
                                model_variant=self.model_size,
                                config=self.config,
                                booth_id=self.booth_id,
                            )
                        else:
                            await self.provider.run_stream(
                                process,
                                actual_language,
                                self.model_size,
                                self.config,
                                self.broadcast_callback,
                                self.booth_id,
                                self.room_id,
                            )
                    except asyncio.IncompleteReadError:
                        logger.error(f"[{self.booth_id}][{self.session_id}] ffmpeg stream ended abruptly. Retrying...")
                    except asyncio.CancelledError:
                        logger.info(f"[{self.booth_id}][{self.session_id}] Transcription worker cancelled.")
                        raise
                    except Exception as e:
                        logger.error(f"[{self.booth_id}][{self.session_id}] Transcription error: {e}. Retrying...")

                if self.state == State.STOPPING:
                    break

                retry_count += 1
                logger.info(f"[{self.booth_id}][{self.session_id}] Retry scheduled (count={retry_count})")

                # Interruptible retry wait
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
        except Exception as exc:
            # ffmpeg could not even be started: remember why, for whoever is waiting in wait_for_worker_start.
            if not self.ready.is_set():
                self.start_error = exc
            raise
        finally:
            self.ready.set()
            self.state = State.STOPPED
            await _wh_worker.enqueue_webhook(
                BOOTH_TRANSCRIPTION_STOPPED, booth_payload(self.booth_id, session_id=self.session_id)
            )
            if self.provider_name == "local":
                from portal.transcription.providers.local import decrement_model_ref

                decrement_model_ref(self.model_size)
            usage.meter.request_flush()
            logger.info(f"[{self.booth_id}][{self.session_id}] Transcription worker exited and cleaned up cleanly.")


active_workers: Dict[str, TranscriptionWorkerSession] = {}


async def start_transcription_worker(
    event_slug: str,
    language_code: str,
    booth_id: str,
    broadcast_callback,
    provider: str,
    model_size: str,
    config: ProviderConfig,
    transcription_language: str | None = None,
    room_id: int | None = None,
    *,
    restart_on_key_change: bool = False,
) -> bool:
    """Return whether a new worker was started, optionally replacing changed credentials."""
    while True:
        async with active_workers_lock:
            existing_session = active_workers.get(booth_id)
            if not existing_session:
                limit = settings.max_transcription_workers
                if len(active_workers) >= limit:
                    raise WorkerCapacityError(f"System at maximum capacity ({limit} concurrent transcription booths).")

                if provider == "local":
                    from portal.transcription.providers.local import increment_model_ref, start_eviction_loop

                    increment_model_ref(model_size)
                    start_eviction_loop()

                new_session = TranscriptionWorkerSession(
                    event_slug,
                    language_code,
                    booth_id,
                    broadcast_callback,
                    provider,
                    model_size,
                    config,
                    transcription_language,
                    room_id,
                )
                active_workers[booth_id] = new_session
                new_session.start()
                return True

            if existing_session.state in (State.STOPPING, State.STOPPED):
                if existing_session.state == State.STOPPED and (
                    existing_session.task is None or existing_session.task.done()
                ):
                    # STOPPED precedes async cleanup; remove only after the task finishes.
                    active_workers.pop(booth_id)
                    continue
                # Session is tearing down in the background. We must strictly serialize.
                # Drop lock, actively await the old session's death, then loop around and re-check registry.
                pass
            elif restart_on_key_change and existing_session.config.get_key() != config.get_key():
                existing_session.stop()
            else:
                logger.info(f"Transcription worker for {booth_id} is already running.")
                return False

        # We dropped the lock and the session is STOPPING. Wait for it to die completely.
        logger.info(
            f"[{booth_id}] start_transcription_worker actively waiting for old session [{existing_session.session_id}] to STOP."
        )
        await existing_session.wait_until_stopped()


async def wait_for_worker_start(booth_id: str, timeout: float = 3.0) -> bool:
    """False when the worker for this booth is known to have failed to start its ffmpeg process.

    ``start_transcription_worker`` returns as soon as the session task is scheduled, so a failure to launch
    ffmpeg happens afterwards. This waits (briefly) for that first launch. A worker that is still starting
    when the timeout ends, or that is not in the registry, counts as fine: only a known failure is reported.
    """
    session = active_workers.get(booth_id)
    if session is None:
        return True
    if session.room_id is not None:
        # Leave ffmpeg its full startup timeout after the bounded glossary read.
        timeout += VOCABULARY_LOOKUP_TIMEOUT
    try:
        await asyncio.wait_for(session.ready.wait(), timeout=timeout)
    except TimeoutError:
        return True
    return session.start_error is None


async def stop_transcription_worker(booth_id: str):
    def forget(_task=None):
        # Only if it hasn't been replaced
        if active_workers.get(booth_id) is session:
            active_workers.pop(booth_id)

    session = None
    async with active_workers_lock:
        session = active_workers.get(booth_id)
        if session:
            session.stop()
            # Tied to the task, not to this caller, which may be cancelled while it waits.
            if session.task:
                session.task.add_done_callback(forget)
            else:
                forget()

    # We dropped the lock so we don't hold it across an await.
    if session:
        await session.wait_until_stopped()
        if session.room_id is not None:
            # Imported here: meeting analysis reads room setup, which imports this package.
            from portal.meeting_analysis.auto import schedule_auto_report

            # The session may have ended: its event can ask for a meeting report on it. Captions that
            # start again within the wait carry on the same session, so no report is written then.
            schedule_auto_report(session.room_id, session.language_code, lambda: booth_id in active_workers)
        # Clean up only if it hasn't been replaced
        async with active_workers_lock:
            if active_workers.get(booth_id) is session:
                active_workers.pop(booth_id)
