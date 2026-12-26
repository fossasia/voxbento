from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass

from portal import usage, youtube_captions
from portal.config import settings
from portal.database import get_session
from portal.models import DBBooth, Event, Room, TranscriptTranslation
from portal.transcription.timing import segment_timing, timing_metadata
from portal.translations.constants import OPENAI_COMPATIBLE_ENDPOINTS, TranslationProviderEnum
from portal.translations.engine import EngineKind, Language, TranslationContext, TranslationEngine, TranslationRows
from portal.translations.keys import get_translation_api_key
from portal.translations.metrics import FAILED, STALE, TRANSLATED, translation_metrics
from portal.translations.model_languages import unsupported_languages
from portal.translations.providers import local as local_provider
from portal.translations.providers.anthropic import AnthropicProvider
from portal.translations.providers.base import ProviderEngine
from portal.translations.providers.gemini import GeminiProvider
from portal.translations.providers.libretranslate import LibreTranslateProvider
from portal.translations.providers.local import LocalProvider
from portal.translations.providers.openai import OpenAIProvider
from portal.translations.registry import get_translation_model
from portal.translations.rolling_context import SourceWindow, source_window
from portal.translations.scheduler import StaleTranslationJob, TranslationJob, TranslationScheduler
from portal.translations.streaming import MAX_TRANSLATION_CHARS, deliver_stream
from portal.translations.vocabulary import VocabularyEntryInput, resolve_vocabulary_entries

logger = logging.getLogger(__name__)

#: The glossary is optional context, so its lookup must never eat into the inference budget.
VOCABULARY_LOOKUP_TIMEOUT = 2.0

# A stalled WebSocket must not retain a shared batch admission indefinitely.
BATCH_DELIVERY_TIMEOUT = 5.0

openai_provider = OpenAIProvider()


async def inference_deltas(chunks: AsyncGenerator[str, None], timeout: float) -> AsyncGenerator[str, None]:
    """Charge only inference reads to its deadline, never downstream backpressure."""
    remaining = timeout
    loop = asyncio.get_running_loop()
    async with aclosing(chunks):
        while True:
            started = loop.time()
            try:
                async with asyncio.timeout(remaining):
                    delta = await anext(chunks)
            except StopAsyncIteration:
                return
            remaining -= loop.time() - started
            yield delta


def _api_concurrency() -> int:
    return settings.translation_api_concurrency


def _self_hosted_concurrency() -> int:
    return settings.self_hosted_llm_concurrency


def _lag_budget() -> float | None:
    """Seconds a segment may wait for the engine before it is dropped as stale; None never drops it."""
    return settings.translation_max_lag_seconds or None


#: The engine behind each translation provider a room or booth can select.
ENGINES: dict[str, TranslationEngine] = {
    TranslationProviderEnum.GEMINI.value: ProviderEngine(
        TranslationProviderEnum.GEMINI.value, GeminiProvider(), EngineKind.LLM_API, max_concurrency=_api_concurrency
    ),
    TranslationProviderEnum.ANTHROPIC.value: ProviderEngine(
        TranslationProviderEnum.ANTHROPIC.value,
        AnthropicProvider(),
        EngineKind.LLM_API,
        max_concurrency=_api_concurrency,
    ),
    TranslationProviderEnum.LOCAL.value: LocalProvider(),
}
for p in OPENAI_COMPATIBLE_ENDPOINTS.keys():
    ENGINES[p] = ProviderEngine(p, openai_provider, EngineKind.OPENAI_COMPATIBLE_LLM, max_concurrency=_api_concurrency)
# The operator's self-hosted server speaks the same protocol; the provider picks its endpoint by name.
ENGINES[TranslationProviderEnum.SELF_HOSTED.value] = ProviderEngine(
    TranslationProviderEnum.SELF_HOSTED.value,
    openai_provider,
    EngineKind.OPENAI_COMPATIBLE_LLM,
    max_concurrency=_self_hosted_concurrency,
)
# LibreTranslate runs its own small HTTP API, separate from the OpenAI-compatible protocol.
ENGINES[TranslationProviderEnum.LIBRETRANSLATE.value] = ProviderEngine(
    TranslationProviderEnum.LIBRETRANSLATE.value, LibreTranslateProvider(), EngineKind.MT_API
)

# Providers that run without a per-event API key. LibreTranslate's key is server-wide and
# optional, so event owners never need to set one.
KEYLESS_PROVIDERS = {
    TranslationProviderEnum.LOCAL.value,
    TranslationProviderEnum.SELF_HOSTED.value,
    TranslationProviderEnum.LIBRETRANSLATE.value,
}

#: Schedulers made on first use, by what each one limits (#1188); see ``scheduler_for``.
SCHEDULERS: dict[tuple[str, str], TranslationScheduler] = {}


def reset_worker_state(prefix: str | None = None) -> None:
    """Clear cached translation schedulers.

    If ``prefix`` is given, only schedulers whose provider (or key string) starts with ``prefix`` are removed.
    Otherwise, all schedulers are cleared.
    """
    if prefix is None:
        SCHEDULERS.clear()
    else:
        for key in [
            k
            for k in SCHEDULERS
            if (k[0].startswith(prefix) if isinstance(k, tuple) else str(k).startswith(prefix))
        ]:
            del SCHEDULERS[key]


def _scheduler_key(provider: str, model: str, event_id: int | None) -> tuple[str, str]:
    """What one scheduler covers: whatever runs out first when it is overloaded.

    - Local: one model. Each loaded model has its own CTranslate2 threads, so rooms on
      different models never wait for each other, and loading one model blocks only its rooms.
    - Self-hosted: the operator's one server, shared by every room.
    - Hosted: one event. A hosted provider's key always comes from the event, and each key has
      its own quota, so an event whose key is slow, rate-limited or failing only holds up its
      own rooms. Keyed by the event rather than the key, so no secret is handled here.
    """
    if provider == TranslationProviderEnum.LOCAL.value:
        return provider, model
    if provider in KEYLESS_PROVIDERS or event_id is None:
        return provider, ""
    return provider, f"event-{event_id}"


def scheduler_for(provider: str, model: str = "", event_id: int | None = None) -> TranslationScheduler:
    """The scheduler shared by every room translating with ``provider`` (and its model or event).

    When the engine's limit changes (its setting did), the same scheduler takes the new limit,
    so calls already running still count against it. The lag budget follows its setting too.
    """
    engine = ENGINES.get(provider)
    capacity = engine.max_concurrency if engine is not None else TranslationEngine.max_concurrency
    key = _scheduler_key(provider, model, event_id)
    scheduler = SCHEDULERS.get(key)
    if scheduler is None:
        # Drop the ones with nothing in them, so keys and models no longer used do not pile up.
        for idle in [k for k, s in SCHEDULERS.items() if s.idle()]:
            del SCHEDULERS[idle]
        scheduler = SCHEDULERS[key] = TranslationScheduler(capacity)
    elif scheduler.capacity != capacity:
        scheduler.set_capacity(capacity)
    scheduler.lag_budget = _lag_budget()
    return scheduler


def _inference_timeout(provider: str, model: str) -> float | None:
    """Seconds an engine call may take, or None while the local model is still downloading."""
    if provider != TranslationProviderEnum.LOCAL.value:
        return 12.0
    # If the local CPU is pegged, NLLB can take 30+ seconds.
    if local_provider.is_model_loaded(model):
        # In memory already, so it translates even while an Admin downloads it again; and the
        # usual case skips the cache lookup on disk below.
        return 60.0
    try:
        prog = local_provider.get_download_progress(model)
        if prog and prog.get("status") == "downloading":
            return None
    except Exception as exc:
        # Download status is advisory; inference keeps its normal timeout.
        logger.warning(
            "Local model download status unavailable (%s); using standard inference timeout",
            type(exc).__name__,
        )
    return 60.0


#: Who a translation is for: someone listening to it (speech or text), or only YouTube's caption track.
LISTENERS = "listeners"
YOUTUBE_ONLY = "youtube"


def _audience(room_id: int, lang_code: str, booth_id_str: str, target_booth_id: str) -> str | None:
    """Who a translation into ``lang_code`` is for right now, or None when nobody takes it."""
    from portal.websockets.manager import listener_manager, tts_manager

    if tts_manager.has_listeners(room_id, lang_code, booth_id_str) or listener_manager.has_listeners(target_booth_id):
        return LISTENERS
    # A language posted to YouTube's caption track is translated even with no listeners. Only the
    # floor's translations are posted there, so a booth's segments keep the listener rule.
    if booth_id_str.endswith("-floor") and youtube_captions.wants(room_id, lang_code):
        return YOUTUBE_ONLY
    return None


@dataclass
class _ResolvedTranslation:
    """Resolved provider/model/room/language state for a single translation segment."""

    event: Event
    room: Room
    provider: str
    model: str
    api_key: str | None
    enabled_langs: list
    source_lang_code: str | None
    source_lang_name: str
    source_booth_id: int | None = None


@dataclass
class _JobContext:
    """Resolved room, provider, model, enabled languages and source language code."""

    room: Room
    provider: str
    model: str
    enabled_langs: list
    source_lang_code: str | None


@dataclass(frozen=True)
class _BatchTarget:
    code: str
    name: str
    booth_id: str
    synthesize_audio: bool


def _enabled_translation_langs(owner) -> list:
    """Enabled translation languages for a room or booth.

    Centralised so the floor and booth paths cannot drift apart.
    """
    return [lang for lang in owner.translation_languages if lang.enabled]


def _resolve_source_lang_name(source_lang_code: str | None) -> str:
    """Human-readable source language name, falling back to the code (or English)."""
    import pycountry

    source_lang_obj = pycountry.languages.get(alpha_2=source_lang_code) if source_lang_code else None
    return source_lang_obj.name if source_lang_obj else (source_lang_code or "English")


async def _broadcast_source_language(
    room_id: int,
    language_code: str,
    booth_id_str: str,
    uuid_segment_id: str,
    seq: int,
    text: str,
    target_booth_id: str,
) -> None:
    """Broadcast the source-language bundle instantly (translation == original text)."""
    from portal.transcription.timing import timing_metadata
    from portal.websockets.manager import listener_manager, tts_manager

    await tts_manager.broadcast_bundle(
        room_id, language_code, booth_id_str, b"", uuid_segment_id, seq, text, text, None, audio_pending=False
    )
    if target_booth_id:
        await listener_manager.broadcast(
            target_booth_id,
            {
                "type": "translated_caption",
                "status": "final",
                "text": text,
                "segment_id": uuid_segment_id,
                "seq": seq,
                **timing_metadata(),
            },
        )
    if booth_id_str.endswith("-floor") and youtube_captions.wants(room_id, language_code):
        # The floor's own text is offered as "floor"; a YouTube track set to this
        # language code needs it offered under that code too.
        timing = segment_timing.get()
        youtube_captions.offer(room_id, language_code, text, timing.source_received_at_ms if timing else None)


async def save_streamed_translation(
    translation: str,
    room: Room,
    lang_code: str,
    segment_id: int,
    booth_id: str,
    uuid_segment_id: str,
    seq: int,
    target_booth_id: str | None,
) -> None:
    """Persist and publish one completed translation, independent of speech completion."""
    if not translation:
        return
    async with get_session() as session:
        session.add(TranscriptTranslation(segment_id=segment_id, language_code=lang_code, text=translation))
        await session.flush()
    if target_booth_id:
        from portal.websockets.manager import listener_manager

        await listener_manager.broadcast(
            target_booth_id,
            {
                "type": "translated_caption",
                "status": "final",
                "text": translation,
                "segment_id": uuid_segment_id,
                "seq": seq,
                **timing_metadata(),
            },
        )
    if booth_id.endswith("-floor"):
        timing = segment_timing.get()
        youtube_captions.offer(room.id, lang_code, translation, timing.source_received_at_ms if timing else None)


def _count_translation(
    event_id: int, room_id: int, provider: str, model: str, language_codes: Sequence[str], text: str
) -> None:
    """Characters the engine was asked to translate, once per target language (#1166)."""
    if provider not in ENGINES:
        return  # nothing was called
    for code in language_codes:
        usage.record(
            usage.TRANSLATION,
            len(text),
            event_id=event_id,
            room_id=room_id,
            provider=provider,
            model=model,
            language_code=code,
        )


def _count_batch_translation(
    resolved: _ResolvedTranslation, targets: Sequence[_BatchTarget], rows: TranslationRows | None, text: str
) -> None:
    """Count a batch call (#1166). Without rows (timed out or stopped) every target the model can
    translate was sent. Otherwise a target whose cell is None failed.
    """
    if rows is None:
        skipped = set(unsupported_languages(resolved.provider, resolved.model, [t.code for t in targets]))
        cells = [None if target.code in skipped else "" for target in targets]
    else:
        cells = rows[0] if rows else []
    sent = [target.code for target, cell in zip(targets, cells) if cell is not None]
    _count_translation(resolved.event.id, resolved.room.id, resolved.provider, resolved.model, sent, text)


class TranslationWorker:
    """
    Handles fetching translations asynchronously for a given canonical segment.
    """

    def __init__(self, broadcast_callback):
        self.broadcast_callback = broadcast_callback

    def _accumulate_sentence(self, current: str | None, chunk: str = "") -> str:
        """Accumulate sentence fragments or normalize text for completed-sentence processing."""
        if not current:
            return chunk.strip() if chunk else ""
        if not chunk:
            return current.strip()
        c = current.strip()
        k = chunk.strip()
        if k in {".", ",", "!", "?", ";", ":", "..."}:
            return f"{c}{k}"
        return f"{c} {k}"

    async def _process_completed_sentence(
        self,
        job: _ResolvedTranslation,
        segment_id: int,
        text: str,
        booth_id_str: str,
        uuid_segment_id: str = "",
        seq: int = 0,
        *,
        arrived_at: float | None = None,
    ) -> list:
        """Translate active languages, batching targets when the model supports it."""
        tasks = self._build_language_tasks(
            job, segment_id, text, booth_id_str, uuid_segment_id, seq, arrived_at=arrived_at
        )
        if tasks:
            logger.debug("[%s] Spawning %d translation tasks for active listeners", booth_id_str, len(tasks))
            await asyncio.gather(*tasks)
        return tasks

    async def handle_translation(
        self, room_id: int, segment_id: int, text: str, booth_id_str: str, uuid_segment_id: str = "", seq: int = 0
    ):
        """Called when a finalized STT segment is saved. Fires off LLM requests for enabled target languages."""
        from sqlalchemy import select

        from portal.models import TranscriptSegment

        # The lag budget counts from here, so resolving the job below counts against it (#1189).
        arrived_at = time.monotonic()
        async with get_session() as session:
            segment = await session.scalar(select(TranscriptSegment).where(TranscriptSegment.id == segment_id))
            if not segment:
                logger.error("[%s] handle_translation abort: segment %s not found", booth_id_str, segment_id)
                return

            logger.debug(
                "[%s] handle_translation triggered for segment %s (len=%s)", booth_id_str, segment_id, len(text)
            )

            job = await self._resolve_translation_job(session, room_id, segment, booth_id_str)

        # The connection goes back to the pool before translating: a segment can wait a while for
        # the engine, and each translation needs a connection of its own to save its result.
        # Holding this one meanwhile let busy rooms empty the pool. The job's rows stay readable
        # (sessions do not expire them).
        if job is None:
            return
        sentence = self._accumulate_sentence(text)
        await self._process_completed_sentence(
            job, segment_id, sentence, booth_id_str, uuid_segment_id, seq, arrived_at=arrived_at
        )

    async def _resolve_translation_job(
        self, session, room_id: int, segment, booth_id_str: str
    ) -> _ResolvedTranslation | None:
        """Resolve the room, provider, model, enabled languages and source language for a segment.

        Returns ``None`` (after logging, where applicable) when the segment cannot be translated.
        """
        from sqlalchemy import select

        context = await self._resolve_job_context(session, room_id, segment, booth_id_str)
        if not context:
            return None

        event = await session.scalar(select(Event).where(Event.id == context.room.event_id))
        if not event:
            return None

        api_key = self._get_translation_api_key(event, context.provider)
        if not api_key and context.provider not in KEYLESS_PROVIDERS:
            logger.error(f"[{booth_id_str}] Translation API key not found for provider {context.provider}")
            return None

        return _ResolvedTranslation(
            event=event,
            room=context.room,
            provider=context.provider,
            model=context.model,
            api_key=api_key,
            enabled_langs=context.enabled_langs,
            source_lang_code=context.source_lang_code,
            source_lang_name=_resolve_source_lang_name(context.source_lang_code),
            source_booth_id=segment.booth_id,
        )

    async def _resolve_job_context(self, session, room_id: int, segment, booth_id_str: str) -> _JobContext | None:
        """Fetch the room/booth config and validate that all required settings exist."""
        if segment.booth_id is None:
            context = await self._resolve_floor_context(session, room_id, booth_id_str)
        else:
            context = await self._resolve_booth_context(session, room_id, segment)

        if not context:
            return None

        if not context.provider or not context.model or not context.enabled_langs:
            logger.error(
                f"[{booth_id_str}] handle_translation abort: missing config. "
                f"provider={context.provider}, model={context.model}, langs={context.enabled_langs}"
            )
            return None

        return context

    async def _resolve_floor_context(self, session, room_id: int, booth_id_str: str) -> _JobContext | None:
        """Floor translation configuration from the room."""
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        room = await session.scalar(
            select(Room).options(selectinload(Room.translation_languages)).where(Room.id == room_id)
        )
        if not room or not room.floor_translation_enabled:
            logger.error(
                f"[{booth_id_str}] handle_translation abort: floor_translation_enabled is false for room {room_id}"
            )
            return None

        return _JobContext(
            room=room,
            provider=room.floor_translation_provider,
            model=room.floor_translation_model,
            enabled_langs=_enabled_translation_langs(room),
            source_lang_code=room.floor_language_code,
        )

    async def _resolve_booth_context(self, session, room_id: int, segment) -> _JobContext | None:
        """Booth translation configuration from the booth."""
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        booth = await session.scalar(
            select(DBBooth).options(selectinload(DBBooth.translation_languages)).where(DBBooth.id == segment.booth_id)
        )
        if not booth or not booth.translation_enabled:
            return None

        room = await session.scalar(select(Room).where(Room.id == room_id))
        if not room:
            return None

        return _JobContext(
            room=room,
            provider=booth.translation_provider,
            model=booth.translation_model,
            enabled_langs=_enabled_translation_langs(booth),
            source_lang_code=booth.language_code,
        )

    def _build_language_tasks(
        self,
        job: _ResolvedTranslation,
        segment_id: int,
        text: str,
        booth_id_str: str,
        uuid_segment_id: str,
        seq: int,
        *,
        arrived_at: float | None = None,
    ) -> list:
        """Construct the async translation and broadcast tasks for a resolved job."""
        tasks = []
        batch_targets = []
        entry = get_translation_model(job.model)
        engine = ENGINES.get(job.provider)
        use_batch = (
            entry is not None
            and entry.supports_multi_target_batch
            and engine is not None
            and engine.kind is EngineKind.CT2_SEQ2SEQ
        )
        for lang in job.enabled_langs:
            target_booth_id = f"{job.event.slug}-{job.room.id}-{lang.language_code}"

            if lang.language_code == job.source_lang_code:
                tasks.append(
                    _broadcast_source_language(
                        job.room.id,
                        lang.language_code,
                        booth_id_str,
                        uuid_segment_id,
                        seq,
                        text,
                        target_booth_id,
                    )
                )
            else:
                audience = _audience(job.room.id, lang.language_code, booth_id_str, target_booth_id)
                if audience is None:
                    continue

                if use_batch:
                    batch_targets.append(
                        _BatchTarget(lang.language_code, lang.language_name, target_booth_id, audience == LISTENERS)
                    )
                    continue
                tasks.append(
                    self._translate_and_broadcast(
                        job.event,
                        job.room,
                        job.provider,
                        job.model,
                        job.api_key,
                        lang.language_code,
                        lang.language_name,
                        job.source_lang_code,
                        job.source_lang_name,
                        segment_id,
                        text,
                        booth_id_str,
                        uuid_segment_id,
                        seq,
                        target_booth_id,
                        job.source_booth_id,
                        synthesize_audio=audience == LISTENERS,
                        recheck_audience=True,
                        arrived_at=arrived_at,
                    )
                )

        if batch_targets:
            tasks.append(
                self._translate_batch_and_broadcast(
                    job, batch_targets, segment_id, text, booth_id_str, uuid_segment_id, seq, arrived_at=arrived_at
                )
            )
        return tasks

    def _get_translation_api_key(self, event: Event, provider: str) -> str | None:
        """Resolve the API key for the given event and translation provider."""
        return get_translation_api_key(event, provider)

    async def _translate_and_broadcast(
        self,
        event: Event,
        room: Room,
        provider: str,
        model: str,
        api_key: str,
        lang_code: str,
        lang_name: str,
        source_lang_code: str | None,
        source_lang_name: str,
        segment_id: int,
        text: str,
        booth_id_str: str,
        uuid_segment_id: str,
        seq: int,
        target_booth_id: str | None = None,
        source_booth_id: int | None = None,
        synthesize_audio: bool = True,
        recheck_audience: bool = False,
        arrived_at: float | None = None,
    ):
        """Translate and deliver a segment, keeping advisory status failures outside inference.

        ``synthesize_audio`` is False when nobody listens to this language (it is only translated for the
        YouTube caption track), so no speech is generated for it. With ``recheck_audience``, who takes
        the translation is checked again when the segment gets its engine slot (#1189): the last
        listener may have left while it waited. ``arrived_at`` (``time.monotonic()``) is when the
        segment arrived; the lag budget counts from it, or from now when it is not given.
        """
        from portal.websockets.manager import tts_manager

        queue_key = f"{booth_id_str}:{lang_code}"
        # Rooms take turns for the engine, and so do the languages within a room.
        job = scheduler_for(provider, model, event.id).admit(room.id, queue_key, arrived_at=arrived_at)

        if job is None:
            logger.warning("[%s] Queue full for %s. Dropping segment %s as stale.", booth_id_str, lang_code, seq)
            translation_metrics.record(provider, model, room.id, STALE)
            await tts_manager.broadcast_bundle(
                room.id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", "stale"
            )
            return

        recorded = False
        start_lag = latency = None

        def record(kind: str) -> None:
            nonlocal recorded
            translation_metrics.record(provider, model, room.id, kind, start_lag=start_lag, latency=latency)
            recorded = True

        try:
            # Resolved before waiting for an engine slot: the glossary is optional context, and a
            # slow lookup must not hold a slot while other rooms wait.
            vocabulary_entries = []
            if room.floor_ai_vocabulary_enabled:
                try:
                    async with asyncio.timeout(VOCABULARY_LOOKUP_TIMEOUT):
                        async with get_session() as vocabulary_session:
                            vocabulary_entries = await resolve_vocabulary_entries(
                                vocabulary_session,
                                event_id=event.id,
                                room_id=room.id,
                                booth_id=source_booth_id,
                                target_language=lang_code,
                                transcript_text=text,
                            )
                except (Exception, asyncio.TimeoutError) as e:
                    logger.warning(
                        f"[{booth_id_str}] Vocabulary lookup failed for {lang_code}: {e!r}. "
                        "Translating without glossary entries."
                    )
                    vocabulary_entries = []

            # The slot covers inference only. Streaming delivery runs independently
            # of token production; persistence follows the engine's completion.
            engine = ENGINES.get(provider)
            if (
                settings.streaming_interpretation_enabled
                and synthesize_audio
                and engine is not None
                and engine.kind in (EngineKind.LLM_API, EngineKind.OPENAI_COMPATIBLE_LLM)
            ):
                speech_required = True
                inference_started = False

                async def deltas() -> AsyncGenerator[str, None]:
                    nonlocal speech_required, inference_started, start_lag, latency
                    async with job:
                        start_lag = job.waited
                        if recheck_audience and target_booth_id:
                            audience = _audience(room.id, lang_code, booth_id_str, target_booth_id)
                            speech_required = audience == LISTENERS
                            if audience is None:
                                return
                        timeout = _inference_timeout(provider, model)
                        if timeout is None:
                            record(FAILED)
                            return
                        inference_started = True
                        started = time.monotonic()
                        try:
                            async with aclosing(
                                inference_deltas(
                                    engine.translate_stream(
                                        Language(source_lang_code or "", source_lang_name),
                                        Language(lang_code, lang_name),
                                        text,
                                        TranslationContext(
                                            previous_source=(source_window.get() or SourceWindow()).previous,
                                            source_lookahead=(source_window.get() or SourceWindow()).lookahead,
                                            persona=room.floor_ai_interpreter_persona,
                                            style=room.floor_ai_interpretation_style,
                                            vocabulary={lang_code: vocabulary_entries} if vocabulary_entries else {},
                                        ),
                                        model=model,
                                        api_key=api_key,
                                    ),
                                    timeout,
                                )
                            ) as stream:
                                async for delta in stream:
                                    yield delta
                        except (TimeoutError, asyncio.CancelledError):
                            # Inference received the source even when its deadline or a booth stop wins.
                            _count_translation(event.id, room.id, provider, model, [lang_code], text)
                            raise
                        else:
                            _count_translation(event.id, room.id, provider, model, [lang_code], text)
                        finally:
                            latency = time.monotonic() - started

                async def completed(translation: str) -> None:
                    if not inference_started:
                        return
                    await save_streamed_translation(
                        translation, room, lang_code, segment_id, booth_id_str, uuid_segment_id, seq, target_booth_id
                    )
                    record(TRANSLATED)

                await deliver_stream(
                    deltas(),
                    room_id=room.id,
                    language_code=lang_code,
                    booth_id=booth_id_str,
                    segment_id=uuid_segment_id,
                    seq=seq,
                    caption=text,
                    completed=completed,
                    speech_required=lambda: speech_required,
                    delivered=job.close,
                )
                return

            translated_text = None
            nobody_listens = False
            async with job:
                start_lag = job.waited
                # Enforce a strict timeout on inference (12s for cloud, 60s for local). Checked once
                # the segment has its turn, so a download that started while it waited still counts.
                # A download runs in its own thread and holds no slot, so nothing queues behind it.
                timeout_val = _inference_timeout(provider, model)
                downloading = timeout_val is None
                if recheck_audience and target_booth_id:
                    # Checked again now that the segment has its turn: the last listener may have
                    # left while it waited, and then nothing runs or is sent for it (#1189).
                    audience = _audience(room.id, lang_code, booth_id_str, target_booth_id)
                    nobody_listens = audience is None
                    synthesize_audio = audience == LISTENERS
                if not downloading and not nobody_listens:
                    started = time.monotonic()
                    try:
                        translated_text = await self._infer_holding_slot(
                            job,
                            timeout_val,
                            booth_id_str,
                            provider,
                            model,
                            api_key,
                            text,
                            lang_code,
                            lang_name,
                            source_lang_code,
                            source_lang_name,
                            room,
                            vocabulary_entries,
                            event_id=event.id,
                        )
                    finally:
                        latency = time.monotonic() - started

            if nobody_listens:
                logger.info("[%s] Nobody listens to %s any more. Skipping segment %s.", booth_id_str, lang_code, seq)
                return

            if downloading:
                record(FAILED)
                # Told after the slot is free, so the next segment does not wait for this broadcast.
                await self._drop_while_downloading(room.id, lang_code, booth_id_str, model, uuid_segment_id, seq, text)
                return

            await self._deliver_translation(
                translated_text,
                room,
                lang_code,
                segment_id,
                text,
                booth_id_str,
                uuid_segment_id,
                seq,
                target_booth_id,
                synthesize_audio,
                lambda: (record(FAILED if translated_text is None else TRANSLATED), job.close()),
            )

        except StaleTranslationJob as stale:
            translation_metrics.record(provider, model, room.id, STALE, start_lag=stale.waited)
            await self._drop_stale(room.id, lang_code, booth_id_str, uuid_segment_id, seq, text, stale.waited)
        except Exception as e:
            logger.error(
                f"[{booth_id_str}] Translation failed for {lang_code}: {e} (api_key is None? {api_key is None})"
            )
            if not recorded:
                record(FAILED)
            await tts_manager.broadcast_bundle(
                room.id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", "pipeline_failed"
            )
        finally:
            # A job that stopped before its result was delivered (dropped, failed or cancelled) leaves its
            # channel here; for the others this does nothing.
            job.close()

    async def _deliver_translation(
        self,
        translated_text: str | None,
        room: Room,
        lang_code: str,
        segment_id: int,
        text: str,
        booth_id_str: str,
        uuid_segment_id: str,
        seq: int,
        target_booth_id: str | None,
        synthesize_audio: bool,
        delivered: Callable[[], None],
    ) -> None:
        from portal.websockets.manager import tts_manager

        if translated_text is None:
            await tts_manager.broadcast_bundle(
                room.id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", "pipeline_failed"
            )
            delivered()
            return

        if not translated_text.strip():
            # The engine ran and had nothing to say for this segment, which is not a failure.
            # Close the segment (no error, no audio to wait for) so listeners move on without
            # a message; there is nothing to store or speak.
            await tts_manager.broadcast_bundle(
                room.id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", None, audio_pending=False
            )
            delivered()
            return

        if (
            settings.streaming_interpretation_enabled
            and synthesize_audio
            and len(translated_text) <= MAX_TRANSLATION_CHARS
        ):

            async def one_result() -> AsyncGenerator[str, None]:
                yield translated_text

            async def completed(translation: str) -> None:
                await save_streamed_translation(
                    translation, room, lang_code, segment_id, booth_id_str, uuid_segment_id, seq, target_booth_id
                )

            await deliver_stream(
                one_result(),
                room_id=room.id,
                language_code=lang_code,
                booth_id=booth_id_str,
                segment_id=uuid_segment_id,
                seq=seq,
                caption=text,
                completed=completed,
                delivered=delivered,
            )
            return

        # Save to DB using an independent session to avoid concurrent transaction crashes
        async with get_session() as local_session:
            translation = TranscriptTranslation(segment_id=segment_id, language_code=lang_code, text=translated_text)
            local_session.add(translation)
            await local_session.flush()

        # Broadcast Stage 1 (Text Ready) immediately with empty audio
        await tts_manager.broadcast_bundle(
            room.id,
            lang_code,
            booth_id_str,
            b"",
            uuid_segment_id,
            seq,
            text,
            translated_text,
            None,
            audio_pending=synthesize_audio,
        )
        if target_booth_id:
            from portal.websockets.manager import listener_manager

            await listener_manager.broadcast(
                target_booth_id,
                {
                    "type": "translated_caption",
                    "status": "final",
                    "text": translated_text,
                    "segment_id": uuid_segment_id,
                    "seq": seq,
                    **timing_metadata(),
                },
            )
        if booth_id_str.endswith("-floor"):
            # Non-blocking: queues the translation for the room's YouTube caption track, if it asks for this language.
            timing = segment_timing.get()
            youtube_captions.offer(
                room.id, lang_code, translated_text, timing.source_received_at_ms if timing else None
            )

        # Saved and delivered: the segment leaves its language's queue, so slow speech
        # synthesis below does not hold back new segments.
        delivered()

        if not synthesize_audio:
            return

        from portal.tts.worker import synthesize

        timeout_s = max(2.0, 0.3 * len(translated_text))
        error = None
        audio_bytes = b""

        try:
            synth_bytes = await asyncio.wait_for(synthesize(room.id, translated_text, lang_code), timeout=timeout_s)
            if synth_bytes:
                audio_bytes = synth_bytes
            else:
                error = "tts_unavailable"
        except asyncio.TimeoutError:
            logger.warning(f"[{booth_id_str}] TTS timeout for {lang_code} after {timeout_s}s.")
            error = "tts_timeout"
        except Exception as e:
            logger.error(f"[{booth_id_str}] TTS error for {lang_code}: {e}")
            error = "tts_error"

        # Broadcast Stage 2 (Audio Ready)
        await tts_manager.broadcast_bundle(
            room.id, lang_code, booth_id_str, audio_bytes, uuid_segment_id, seq, text, translated_text, error
        )

    async def _translate_batch_and_broadcast(
        self,
        resolved: _ResolvedTranslation,
        targets: Sequence[_BatchTarget],
        segment_id: int,
        text: str,
        booth_id_str: str,
        uuid_segment_id: str,
        seq: int,
        *,
        arrived_at: float | None = None,
    ) -> None:
        from portal.websockets.manager import tts_manager

        async def notify_target(
            target: _BatchTarget, *, downloading: bool = False, error: str = "pipeline_failed"
        ) -> None:
            try:
                async with asyncio.timeout(BATCH_DELIVERY_TIMEOUT):
                    if downloading:
                        await self._drop_while_downloading(
                            resolved.room.id, target.code, booth_id_str, resolved.model, uuid_segment_id, seq, text
                        )
                    else:
                        await tts_manager.broadcast_bundle(
                            resolved.room.id,
                            target.code,
                            booth_id_str,
                            b"",
                            uuid_segment_id,
                            seq,
                            text,
                            "",
                            error,
                        )
            except Exception as exc:
                logger.warning("Batch status notification failed for %s (%s)", target.code, type(exc).__name__)

        # Every local segment (even with one listener) uses this source-stream queue. A batch
        # takes one engine slot, and all its languages share the same bounded segment budget.
        recorded: set[str] = set()
        start_lag = latency = None

        def record(code: str, kind: str, waited: float | None = None) -> None:
            if code in recorded:
                return
            recorded.add(code)
            translation_metrics.record(
                resolved.provider,
                resolved.model,
                resolved.room.id,
                kind,
                start_lag=start_lag if waited is None else waited,
                latency=None if kind == STALE else latency,
            )

        job = scheduler_for(resolved.provider, resolved.model, resolved.event.id).admit(
            resolved.room.id, f"{booth_id_str}:batch", arrived_at=arrived_at
        )
        if job is None:
            logger.warning("[%s] Queue full for a batched segment %s. Dropping it as stale.", booth_id_str, seq)
            for target in targets:
                record(target.code, STALE)
            await asyncio.gather(*(notify_target(target, error="stale") for target in targets))
            return
        try:
            vocabulary = {}
            if resolved.room.floor_ai_vocabulary_enabled:
                try:
                    async with asyncio.timeout(VOCABULARY_LOOKUP_TIMEOUT):
                        async with get_session() as session:
                            for target in targets:
                                entries = await resolve_vocabulary_entries(
                                    session,
                                    event_id=resolved.event.id,
                                    room_id=resolved.room.id,
                                    booth_id=resolved.source_booth_id,
                                    target_language=target.code,
                                    transcript_text=text,
                                )
                                vocabulary[target.code] = [
                                    VocabularyEntryInput(
                                        entry.source_term,
                                        entry.target_language,
                                        entry.target_term,
                                        entry.description,
                                        entry.case_sensitive,
                                        entry.match_type,
                                        entry.priority,
                                    )
                                    for entry in entries
                                ]
                except Exception as exc:
                    logger.warning("Batch glossary lookup failed (%s)", type(exc).__name__)

            rows = None
            async with job:
                start_lag = job.waited
                # A listener may have left while this batch waited for the engine.
                targets = [
                    _BatchTarget(t.code, t.name, t.booth_id, audience == LISTENERS)
                    for t in targets
                    if (audience := _audience(resolved.room.id, t.code, booth_id_str, t.booth_id)) is not None
                ]
                if not targets:
                    return
                timeout = _inference_timeout(resolved.provider, resolved.model)
                if timeout is not None:
                    call = asyncio.ensure_future(
                        ENGINES[resolved.provider].translate_batch(
                            Language(resolved.source_lang_code or "", resolved.source_lang_name),
                            [Language(target.code, target.name) for target in targets],
                            [text],
                            TranslationContext(
                                previous_source=(source_window.get() or SourceWindow()).previous,
                                source_lookahead=(source_window.get() or SourceWindow()).lookahead,
                                persona=resolved.room.floor_ai_interpreter_persona,
                                style=resolved.room.floor_ai_interpretation_style,
                                vocabulary=vocabulary,
                            ),
                            model=resolved.model,
                            api_key=resolved.api_key,
                        )
                    )
                    started = time.monotonic()
                    try:
                        rows = await asyncio.wait_for(asyncio.shield(call), timeout)
                    except asyncio.TimeoutError:
                        logger.warning("Batch translation timed out for room %s", resolved.room.id)
                    except asyncio.CancelledError:
                        # The booth stopped while the engine had the text: billed as when it times out,
                        # unless the call had already ended and its result says what ran.
                        if not call.done():
                            _count_batch_translation(resolved, targets, None, text)
                        elif not call.cancelled() and call.exception() is None:
                            _count_batch_translation(resolved, targets, call.result(), text)
                        raise
                    finally:
                        latency = time.monotonic() - started
                        if not call.done():
                            call.cancel()
                            job.keep_slot_until(call)
                    _count_batch_translation(resolved, targets, rows, text)
            if timeout is None:
                for target in targets:
                    record(target.code, FAILED)
                await asyncio.gather(*(notify_target(target, downloading=True) for target in targets))
                return
            if rows is not None and (len(rows) != 1 or len(rows[0]) != len(targets)):
                raise ValueError("Translation engine returned an invalid batch shape")
            pending = {target.code for target in targets}

            def delivered(code: str) -> None:
                pending.discard(code)
                if not pending:
                    job.close()

            async def deliver_target(index: int, target: _BatchTarget) -> None:
                ready = asyncio.get_running_loop().create_future()

                def delivered_target() -> None:
                    record(target.code, FAILED if rows is None or rows[0][index] is None else TRANSLATED)
                    delivered(target.code)
                    if not ready.done():
                        ready.set_result(None)

                delivery = asyncio.create_task(
                    self._deliver_translation(
                        rows[0][index] if rows is not None else None,
                        resolved.room,
                        target.code,
                        segment_id,
                        text,
                        booth_id_str,
                        uuid_segment_id,
                        seq,
                        target.booth_id,
                        target.synthesize_audio,
                        delivered_target,
                    )
                )
                try:
                    done, _ = await asyncio.wait(
                        {delivery, ready}, timeout=BATCH_DELIVERY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
                    )
                    if not done:
                        delivery.cancel()
                        await asyncio.gather(delivery, return_exceptions=True)
                        raise TimeoutError("caption delivery timed out")
                    await delivery
                except Exception as exc:
                    logger.warning("Batch delivery failed for %s (%s)", target.code, type(exc).__name__)
                    record(target.code, FAILED)
                    delivered(target.code)
                    # Once the caption was delivered, an audio failure must not relabel it.
                    if not ready.done():
                        await notify_target(target)
                finally:
                    if not delivery.done():
                        delivery.cancel()
                        await asyncio.gather(delivery, return_exceptions=True)
                    if not ready.done():
                        ready.cancel()
                    delivered(target.code)

            await asyncio.gather(*(deliver_target(i, target) for i, target in enumerate(targets)))

        except StaleTranslationJob as stale:
            for target in targets:
                record(target.code, STALE, stale.waited)
            await asyncio.gather(
                *(
                    self._drop_stale(resolved.room.id, t.code, booth_id_str, uuid_segment_id, seq, text, stale.waited)
                    for t in targets
                ),
                return_exceptions=True,
            )
        except Exception as exc:
            logger.warning("Batch translation failed for room %s (%s)", resolved.room.id, type(exc).__name__)
            for target in targets:
                record(target.code, FAILED)
            await asyncio.gather(*(notify_target(target) for target in targets))
        finally:
            job.close()

    async def _infer_holding_slot(
        self,
        job: TranslationJob,
        timeout_val: float,
        booth_id_str: str,
        provider: str,
        model: str,
        api_key: str | None,
        text: str,
        lang_code: str,
        lang_name: str,
        source_lang_code: str | None,
        source_lang_name: str,
        room: Room,
        vocabulary_entries: list,
        *,
        event_id: int,
    ) -> str | None:
        """Run the engine call within the job's slot and its timeout, and count what the engine was given.

        None when it timed out or failed.
        """
        call = asyncio.ensure_future(
            self._call_llm(
                provider,
                model,
                api_key,
                text,
                lang_name,
                source_lang_name,
                target_lang_code=lang_code,
                source_language_code=source_lang_code,
                persona=room.floor_ai_interpreter_persona,
                style=room.floor_ai_interpretation_style,
                vocabulary_entries=vocabulary_entries,
            )
        )
        try:
            translated = await asyncio.wait_for(asyncio.shield(call), timeout=timeout_val)
        except asyncio.TimeoutError:
            logger.error(f"[{booth_id_str}] Translation LLM timed out after {timeout_val}s for {lang_code}.")
            # The engine already had the text, so a hosted provider bills it.
            _count_translation(event_id, room.id, provider, model, [lang_code], text)
            return None
        except asyncio.CancelledError:
            # The booth stopped while the engine had the text: billed as when it times out,
            # unless the call had already ended and its result says whether it ran.
            if not call.done() or (not call.cancelled() and call.exception() is None and call.result() is not None):
                _count_translation(event_id, room.id, provider, model, [lang_code], text)
            raise
        finally:
            if not call.done():
                # Stop the call, but keep its slot until it has ended: a local model runs in a
                # thread that cannot be stopped, and the next call must not start beside it.
                call.cancel()
                job.keep_slot_until(call)
        # None is a failed call (an error, no key, a model no longer offered). Empty text still ran.
        if translated is not None:
            _count_translation(event_id, room.id, provider, model, [lang_code], text)
        return translated

    async def _drop_while_downloading(
        self, room_id: int, lang_code: str, booth_id_str: str, model: str, uuid_segment_id: str, seq: int, text: str
    ) -> None:
        """Drop a segment because its local model is still downloading, and tell listeners why."""
        from portal.websockets.manager import tts_manager

        logger.info("[%s] Local model %s is downloading. Dropping segment for %s.", booth_id_str, model, lang_code)
        await tts_manager.broadcast_bundle(
            room_id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", "model_downloading"
        )

    async def _drop_stale(
        self, room_id: int, lang_code: str, booth_id_str: str, uuid_segment_id: str, seq: int, text: str, waited: float
    ) -> None:
        """Drop a segment that could not start within the lag budget, so its language catches up.

        Not a failure: the engine is busy, and the next segment is translated instead. Listeners
        skip it without a message.
        """
        from portal.websockets.manager import tts_manager

        logger.warning(
            "[%s] Segment %s for %s waited %.1f s for the engine. Dropping it as stale.",
            booth_id_str,
            seq,
            lang_code,
            waited,
        )
        await tts_manager.broadcast_bundle(
            room_id, lang_code, booth_id_str, b"", uuid_segment_id, seq, text, "", "stale"
        )

    async def _call_llm(
        self,
        provider: str,
        model: str,
        api_key: str | None,
        text: str,
        target_lang_name: str,
        source_lang_name: str = "English",
        *,
        target_lang_code: str = "",
        source_language_code: str | None = None,
        persona: str | None = None,
        style: str | None = None,
        vocabulary_entries: list | None = None,
    ) -> str | None:
        engine = ENGINES.get(provider)
        if not engine:
            logger.error(f"Translation provider {provider} not supported.")
            return None

        translated = await engine.translate_text(
            Language(code=source_language_code or "", name=source_lang_name),
            Language(code=target_lang_code, name=target_lang_name),
            text,
            TranslationContext(
                previous_source=(source_window.get() or SourceWindow()).previous,
                source_lookahead=(source_window.get() or SourceWindow()).lookahead,
                persona=persona,
                style=style,
                vocabulary={target_lang_code: vocabulary_entries} if vocabulary_entries else {},
            ),
            model=model,
            api_key=api_key,
        )
        if not translated:
            logger.warning(f"Provider {provider} returned empty translation for text: '{text}'")
        return translated
